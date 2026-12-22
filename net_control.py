"""网络模式的生命周期。切换和健康检查在同一后台任务中串行执行。"""
import asyncio
import queue
import threading
import sys
import time
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from clash_link import ClashLink, ClashError, ManualSelection, recover_selector
from net_relay import Relay, MODES, LABELS
from vpn_policy import tunnel_route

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
    def __init__(self, out, log=None):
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
        self.probe_failures = 0
        self.guard_warning = False
        self.log = log
        self.tunnel = "unknown"
        self.scan_at = 0
        self.yielded = None
        self.missing_since = None
        self.manual = False

    @property
    def upstream(self):
        return self.yielded or self.lease.upstream

    @property
    def tunnel_managed(self):
        return self.tunnel in ("v4", "v6", "dual")

    async def _scan(self):
        result = await self._call(tunnel_route)
        self.scan_at = time.monotonic() + 15
        if result == "unknown" and self.tunnel_managed:
            return False  # 暂时读不到路由表时，先保留上一次确认的隧道。
        changed = result != self.tunnel
        self.relay.tunnel = self.tunnel = result
        return changed

    def _record(self, event):
        if not self.log:
            return
        if not self.mode:
            strategy = "off"
        elif self.yielded:
            strategy = "yield"
        elif self.clash and not (self.mode == "smart" and self.tunnel_managed):
            strategy = "paired-" + self.clash.family()
        elif self.upstream:
            strategy = "chain"
        else:
            strategy = "tunnel" if self.tunnel_managed else "direct"
        self.log(模式=self.mode or "off", 隧道=self.tunnel, 策略=strategy, 事件=event)

    def _smart_hint(self):
        if self.yielded:
            return "沿用系统代理"
        if self.upstream:
            if self.tunnel_managed:
                return "检测到隧道，沿用代理选线"
            if self.clash and self.healthy:
                return "代理线路使用 " + ("IPv6" if self.clash.family() == "v6" else "IPv4")
            return "已串联系统代理"
        if self.tunnel == "v4":
            return "检测到 IPv4 隧道，新连接走 IPv4"
        if self.tunnel_managed:
            return "检测到隧道，优先 IPv6"
        return "直连优先 IPv6"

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
            elif self.yielded:
                via = "沿用系统代理"
            elif self.clash and not (self.mode == "smart" and self.tunnel_managed):
                family = "IPv6" if self.clash.family() == "v6" else "IPv4"
                via = family
                if not self.healthy:
                    via = "网络未通过检测"
            elif self.upstream:
                via = "系统代理"
            elif self.mode == "smart" and self.tunnel_managed:
                via = "系统隧道"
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
        await self._scan()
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

    async def _valid_route(self):
        if self.yielded:
            return self.yielded == await self._call(current_upstream)
        return await self._call(self.lease.owned)

    async def _apply_selector(self, mode):
        if mode == "smart" and self.tunnel_managed:
            return True
        try:
            healthy = await self._call(self.clash.apply, mode)
        except ManualSelection:
            if mode != "smart":
                raise
            self._manual_selection()
            return True
        except (OSError, ClashError):
            if mode != "smart":
                raise
            # 控制接口暂不可用时仍可走同一个数据端口，不重建转发连接。
            healthy = False
        self.probe_failures = 0 if healthy else self.probe_failures + 1
        return healthy

    def _manual_selection(self):
        self.manual = True
        self.clash = None
        self._record("manual")
        self._report("已沿用手动选择的线路")

    async def _route(self, mode, upstream, acquire):
        self.healthy = True
        self.probe_failures = 0
        if self.clash:
            self.healthy = await self._apply_selector(mode)
        # 所有串联请求一律交给同一个上游，绝不因其故障悄悄改走直连。
        await self.relay.switch(mode, upstream)
        if acquire:
            await self._call(self.lease.acquire, self.port, require_supported=True)
            if self.lease.upstream != upstream:
                raise RuntimeError("原代理已变化，已撤回切换")
        if not await self._valid_route():
            raise RuntimeError("系统代理已被其他程序修改")
        self.relay.paused = False
        self.last_check = time.monotonic()

    async def _follow_system(self, now, upstream):
        # 外部代理开关变化时更新恢复快照，不重启监听器或解开整机过滤。
        if now < self.retry_at:
            return
        if upstream == self.port:
            raise RuntimeError("本地代理端口冲突")
        if upstream and upstream == self.upstream:
            # 外部客户端正在维护同一端口。停止争写，已有连接和缓存本机端口的应用继续转发。
            await self._call(self.lease.restore)
            self.yielded = upstream
            self.missing_since = None
            self.relay.paused = False
            self._record("yield")
            self._report("已沿用系统代理，保留现有连接")
            return
        if self.upstream and not upstream:
            # 客户端重启常先清空再写回，上游未稳定前禁止回落直连。
            if self.missing_since is None:
                self.missing_since = now
            if now - self.missing_since < 3:
                return
        self.missing_since = None
        self.relay.paused = True
        self.changes = [t for t in self.changes if now - t < 15]
        if len(self.changes) >= 3:
            self.retry_at = now + 30
            raise RuntimeError("系统代理频繁变更，已暂停接管")
        self.changes.append(now)
        self.retry_at = now + 3
        await self._call(self.lease.restore)
        self.yielded = None
        self.manual = False
        if self.clash:
            try:
                await self._call(self.clash.restore)
            except (OSError, ClashError):
                pass
            self.clash = None
        await self._scan()
        if upstream:
            await self._detect(upstream)
        await self._route(self.mode, upstream, True)
        self.guard_warning = False
        self.retry_at = 0
        self._record("proxy-change")
        self._report(self._smart_hint() if self.mode == "smart" else "")

    async def _switch(self, mode, message=""):
        if mode not in MODES:
            raise ValueError("模式无效")
        first = self.mode is OFF
        upstream = await self._start() if first else self.upstream
        if not first and not await self._valid_route():
            raise RuntimeError("系统代理已由其他程序接管")
        if mode != "smart":
            await self._call(self.guard.apply, mode)
            self.deadline = time.monotonic() + TRIAL_SECONDS - 5
        elif self.mode in ("v6", "v4"):
            await self._call(self.guard.close)
            self.deadline = 0
            await self._scan()
            if self.tunnel_managed and self.clash:
                await self._call(self.clash.restore)
                self.clash = None
        if mode != "smart" and self.manual and upstream:
            self.manual = False
            await self._detect(upstream)
        await self._route(mode, upstream, first)
        self.retry_at = 0
        self.last_failure = ""
        self.mode = mode
        self.guard_warning = False
        self.last_check = time.monotonic()
        if mode != "smart" and (self.deadline <= self.last_check or not await self._call(self.guard.alive)):
            raise RuntimeError("强制模式未生效，已撤回")
        self._record("start" if first else "mode")
        hint = " · " + self._smart_hint() if mode == "smart" else ""
        self._report(message or "已切换至" + LABELS[mode] + hint)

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
        self.yielded = self.missing_since = None
        self.manual = False
        self.guard_warning = False
        self._record("error" if msg or warnings else "stop")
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
        if self.yielded:
            actual = await self._call(current_upstream)
            if actual != self.yielded:
                await self._follow_system(now, actual)
                return
        elif not await self._call(self.lease.owned):
            await self._follow_system(now, await self._call(current_upstream))
            return
        self.missing_since = None
        if self.mode == "smart" and now >= self.scan_at and await self._scan():
            self._record("route")
            self._report(self._smart_hint())
        delegated = self.mode == "smart" and self.tunnel_managed
        if self.upstream and not self.clash and not self.manual and not delegated and now - self.last_check >= 30:
            await self._detect(self.upstream)
            if self.clash:
                self.healthy = await self._apply_selector(self.mode)
                self._record("route")
                self._report()
        if self.clash:
            try:
                await self._call(self.clash.check)
            except ManualSelection:
                self._manual_selection()
                return
            except (OSError, ClashError):
                # 控制通道重启或手动换组时保持原有串联，稍后重新识别。
                self.clash = None
                self.last_check = now
                return
            # 第一次未通过时尽快验证。连续失败时避免持续探测。
            delay = 8 if self.probe_failures == 1 or (
                self.healthy and self.relay.failed_at > self.last_check) else 60
            if self.mode == "smart" and not delegated and now - self.last_check >= delay:
                previous = self.clash.family(), self.healthy
                self.healthy = await self._apply_selector("smart")
                self.last_check = time.monotonic()
                if self.clash and previous != (self.clash.family(), self.healthy):
                    self._record("recovered" if self.healthy else "unhealthy")
                    self._report(self._smart_hint() if self.healthy else "线路检测异常，保留当前连接")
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
            if not await self._valid_route() or not await self._call(self.guard.alive):
                raise RuntimeError("代理或过滤已失效，已撤回")
            if self.clash:
                await self._call(self.clash.check)
            if time.monotonic() >= self.deadline:
                raise RuntimeError("确认已超时，已撤回")
            await self._call(self.guard.confirm)
            self.deadline = 0
            self._record("keep")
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
                        self._record("guard-warning")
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
