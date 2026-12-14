"""网络模式的生命周期。切换和健康检查在同一后台任务中串行执行。"""
import asyncio
import queue
import threading
import sys
import time
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from clash_link import ClashLink, ClashError, recover_selector
from net_relay import Relay, MODES, LABELS

if sys.platform == "win32":
    from net_guard import Guard, start_watchdog, TRIAL_SECONDS
    from winproxy import ProxyLease, current_upstream
else:
    from unix_guard import Guard, TRIAL_SECONDS
    from unix_proxy import ProxyLease, current_upstream, start_watchdog

OFF = None


@dataclass(frozen=True)
class State:
    mode: str | None = None
    via: str = ""
    deadline: float = 0
    message: str = ""


class Network(threading.Thread):
    def __init__(self, out):
        super().__init__(daemon=True, name="IPGW Network")
        self.out = out
        self.commands = queue.Queue()
        self.lease = ProxyLease()
        self.guard = Guard()
        self.relay = None
        self.clash = None
        self.watchdog = None
        self.port = None
        self.mode = OFF
        self.deadline = 0
        self.last_check = 0
        self.retry_at = 0
        self.changes = []
        self.last_failure = ""
        self.healthy = True
        self.guard_warning = False

    async def _call(self, fn, *args, **kwargs):
        # 系统 DNS 偶尔会长时间阻塞默认线程池。控制与撤销命令单独排队。
        return await asyncio.get_running_loop().run_in_executor(self.worker, partial(fn, *args, **kwargs))

    def request(self, command):
        self.commands.put(command)

    def _report(self, message=""):
        via = ""
        if self.mode:
            if self.guard_warning:
                via = "串联中断 · 整机过滤仍生效"
            elif self.clash:
                family = "IPv6" if self.clash.family() == "v6" else "IPv4"
                via = family
                if not self.healthy:
                    via = "网络未通过检测"
            elif self.lease.upstream:
                via = "系统代理"
            elif self.mode == "smart":
                via = "直连 · IPv6 优先"
            else:
                via = "直连 · 整机过滤"
        self.out.put(("network", State(self.mode, via, self.deadline, message)))

    async def _start(self):
        # 同一托盘进程只启动一个监听器和一个恢复进程。未接管时监听器直接拒绝请求。
        if not self.port:
            self.relay = Relay()
            self.port = await self.relay.start()
        if not self.watchdog or self.watchdog.poll() is not None:
            self.watchdog = start_watchdog(self.port)
        try:
            await self._call(recover_selector)
        except (OSError, ClashError):
            pass  # 原线路已离线时也能使用新的系统配置。
        upstream = await self._call(current_upstream)
        if upstream == self.port:
            raise RuntimeError("本地代理端口冲突")
        if upstream:
            await self._detect(upstream)
        return upstream

    async def _detect(self, upstream):
        self.last_check = time.monotonic()
        try:
            self.clash = await self._call(ClashLink, upstream)
        except (OSError, ClashError):
            # 普通本地 HTTP 代理也可以串联，控制端不可用时由其自身选择出站。
            self.clash = None

    async def _route(self, mode, upstream, acquire):
        self.healthy = True
        if self.clash:
            self.healthy = await self._call(self.clash.apply, mode)
        # 所有串联请求一律交给同一个上游，绝不因其故障悄悄改走直连。
        await self.relay.switch(mode, upstream)
        if acquire:
            await self._call(self.lease.acquire, self.port, require_supported=True)
            if self.lease.upstream != upstream:
                raise RuntimeError("原代理已变化，已撤回切换")
        if not await self._call(self.lease.owned):
            raise RuntimeError("系统代理已被其他程序修改")
        self.last_check = time.monotonic()

    async def _follow_system(self, now):
        # 外部代理开关变化时更新恢复快照，不重启监听器或解开整机过滤。
        if now < self.retry_at:
            return
        self.changes = [t for t in self.changes if now - t < 15]
        if len(self.changes) >= 3:
            self.retry_at = now + 30
            raise RuntimeError("系统代理频繁变更，已暂停接管")
        self.changes.append(now)
        self.retry_at = now + 3
        await self._call(self.lease.restore)
        if self.clash:
            try:
                await self._call(self.clash.restore)
            except (OSError, ClashError):
                pass
            self.clash = None
        upstream = await self._start()
        await self._route(self.mode, upstream, True)
        self.guard_warning = False
        self.retry_at = 0
        self._report()

    async def _switch(self, mode, message=""):
        if mode not in MODES:
            raise ValueError("模式无效")
        first = self.mode is OFF
        upstream = await self._start() if first else self.lease.upstream
        if not first and not await self._call(self.lease.owned):
            raise RuntimeError("系统代理已由其他程序接管")
        if mode != "smart":
            await self._call(self.guard.apply, mode)
            self.deadline = time.monotonic() + TRIAL_SECONDS - 5
        elif self.mode in ("v6", "v4"):
            await self._call(self.guard.close)
            self.deadline = 0
        await self._route(mode, upstream, first)
        self.retry_at = 0
        self.last_failure = ""
        self.mode = mode
        self.guard_warning = False
        self.last_check = time.monotonic()
        if mode != "smart" and (self.deadline <= self.last_check or not await self._call(self.guard.alive)):
            raise RuntimeError("强制模式未生效，已撤回")
        self._report(message or "已切换至" + LABELS[mode])

    async def _deactivate(self, msg=""):
        self.deadline = 0
        warnings = []
        if self.clash:
            try:
                await self._call(self.clash.restore)
            except (OSError, RuntimeError):
                warnings.append("请检查原线路")
            self.clash = None
        try:
            await self._call(self.lease.restore)
        except (OSError, RuntimeError):
            warnings.append("系统代理恢复失败，请检查 系统代理设置")
        try:
            await self._call(self.guard.close)
        except (OSError, RuntimeError):
            warnings.append("未能确认过滤已解除，请退出本程序")
        if self.relay:
            await self.relay.switch(None)
        self.mode = OFF
        self.guard_warning = False
        self._report(" · ".join(filter(None, [msg, *warnings])))

    async def _tick(self):
        now = time.monotonic()
        if self.mode is OFF:
            if now >= self.retry_at:
                await self._switch("smart")
            return
        if self.deadline and now >= self.deadline:
            await self._switch("smart", "未确认，已恢复智能选择")
            return
        if self.mode != "smart" and not await self._call(self.guard.alive):
            raise RuntimeError("网络过滤进程已退出，强制模式已失效")
        if self.watchdog.poll() is not None:
            self.watchdog = start_watchdog(self.port)
        if not await self._call(self.lease.owned):
            await self._follow_system(now)
            return
        if self.lease.upstream and not self.clash and now - self.last_check >= 30:
            await self._detect(self.lease.upstream)
            if self.clash:
                self.healthy = await self._call(self.clash.apply, self.mode)
                self._report()
        if self.clash:
            try:
                await self._call(self.clash.check)
            except (OSError, ClashError):
                # 控制通道重启或手动换组时保持原有串联，稍后重新识别。
                self.clash = None
                self.last_check = now
                return
            if self.mode == "smart" and (now - self.last_check >= 60 or
                    (self.relay.failed_at > self.last_check and now - self.last_check >= 8)):
                previous = self.clash.family(), self.healthy
                self.healthy = await self._call(self.clash.apply, "smart")
                self.last_check = time.monotonic()
                if previous != (self.clash.family(), self.healthy):
                    self._report("线路状态已更新")
        if self.guard_warning:
            self.guard_warning = False
            self._report("已恢复代理连接")
        self.out.put(("traffic", dict(self.relay.stats)))

    async def _command(self, command):
        if command == "quit":
            await self._deactivate()
            return False
        if command == "keep":
            if not self.deadline or time.monotonic() >= self.deadline:
                raise RuntimeError("确认已超时，已撤回")
            if not await self._call(self.lease.owned) or not await self._call(self.guard.alive):
                raise RuntimeError("代理或过滤已失效，已撤回")
            if self.clash:
                await self._call(self.clash.check)
            if time.monotonic() >= self.deadline:
                raise RuntimeError("确认已超时，已撤回")
            await self._call(self.guard.confirm)
            self.deadline = 0
            self._report("已确认整机强制模式")
        elif command == "tick":
            await self._tick()
        else:
            await self._switch(command)
        return True

    async def _run(self):
        try:
            if await self._call(self.lease.recover):
                await self._call(recover_selector)
                self._report("已恢复上次未正常退出前的代理")
        except (OSError, RuntimeError):
            self._report("未能确认上次的代理状态，请检查系统代理")
        while True:
            try:
                try:
                    command = await self._call(self.commands.get, True, 1.5)
                except queue.Empty:
                    command = "tick"
                if not await self._command(command):
                    break
            except Exception as exc:
                # 已确认的硬限制绝不能因 Clash 重启、超时或代理被改写而放开。
                if (command == "tick" and self.mode in ("v4", "v6") and not self.deadline
                        and await self._call(self.guard.alive)):
                    if not self.guard_warning:
                        self.guard_warning = True
                        self._report("网络状态异常，整机过滤仍生效")
                    continue
                detail = str(exc) if isinstance(exc, (RuntimeError, ClashError)) else "请检查网络或管理员授权"
                self.retry_at = max(self.retry_at, time.monotonic() + (15 if self.mode is OFF else 1))
                await self._deactivate("" if detail == self.last_failure else detail)
                self.last_failure = detail
        if self.relay:
            await self.relay.close()

    def run(self):
        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="IPGW control") as self.worker:
                asyncio.run(self._run())
        finally:
            self.out.put(("net_closed", None))
