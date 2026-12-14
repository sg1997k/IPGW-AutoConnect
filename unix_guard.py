"""临时整机过滤。仅在 apply 时授权，系统 shell 只从匿名管道接收单字节指令。"""
import ctypes
import os
import secrets
import select
import subprocess
import sys

TRIAL_SECONDS = 30
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
_SHELL = ("/bin/bash", "--noprofile", "--norc", "-p", "-c")
_AUTH_ERROR = "未获得系统管理员授权，无法启用强制模式"
_CLEANUP_ERROR = "未能确认临时过滤已解除，请检查系统防火墙"

# 不从磁盘加载辅助脚本、用户配置或 shell 启动文件。创建、切换分别是一次 nft 事务。
_NFT = r"""
nft=/usr/sbin/nft
[[ -x $nft ]] || nft=/sbin/nft
table=ipgw_$id
install_filter() {
    local family=ipv4
    [[ $cmd == 6 ]] || family=ipv6
    if [[ -z $owned ]]; then
        tables=$("$nft" list tables) || return 1
        [[ $tables != *"table inet ipgw_"* ]] || return 1
    fi
    {
        if [[ -z $owned ]]; then
            echo "create table inet $table"
            for hook in input output forward; do
                echo "add chain inet $table $hook { type filter hook $hook priority -150; }"
            done
        else
            echo "flush table inet $table"
        fi
        echo "add rule inet $table input iiftype != loopback meta nfproto $family drop"
        echo "add rule inet $table output oiftype != loopback meta nfproto $family drop"
        echo "add rule inet $table forward meta nfproto $family drop"
    } | "$nft" -f - >/dev/null || return 1
    owned=1
    snapshot=$("$nft" list table inet "$table") || return 1
    [[ $snapshot == *drop*drop*drop* ]]
}
verify() {
    local rules
    rules=$("$nft" list table inet "$table") && [[ $rules == "$snapshot" ]]
}
remove_filter() {
    [[ -z $owned ]] || "$nft" delete table inet "$table" >/dev/null
}
"""

# macOS 的 PF 对已有状态不再评估规则。保守地拒绝非默认入口、跳过过滤的
# 外部接口或残留状态。绝不重载主规则、删除连接状态或关闭他人启用的 PF。
_PF = r"""
anchor=com.apple/000.ipgw_$id
token=
pf() { /sbin/pfctl "$@"; }
compatible() {
    local rules interfaces states
    rules=$(pf -sr) || return 1
    [[ $rules == 'anchor "com.apple/*" all' ||
       $rules == $'scrub-anchor "com.apple/*" all fragment reassemble\nanchor "com.apple/*" all' ||
       $rules == $'scrub-anchor "com.apple/*" all\nanchor "com.apple/*" all' ]] || return 1
    interfaces=$(pf -v -s Interfaces) || return 1
    [[ -n $interfaces && $interfaces != *skip* ]] || return 1
    states=$(pf -ss) && [[ -z $states ]]
}
install_filter() {
    local family=inet status result anchors
    [[ $cmd == 6 ]] || family=inet6
    compatible || return 1
    if [[ -z $owned ]]; then
        anchors=$(pf -a com.apple -s Anchors) || return 1
        [[ $anchors != *000.ipgw_* ]] || return 1
        status=$(pf -si) || return 1
        if [[ $status == *"Status: Disabled"* ]]; then
            result=$(pf -E 2>&1) || return 1
            token=unknown
            [[ $result =~ Token[[:space:]]*:[[:space:]]*([0-9]+) ]] || return 1
            token=${BASH_REMATCH[1]}
        fi
    fi
    owned=1
    echo "block drop quick on ! lo0 $family all" | pf -a "$anchor" -R -f - >/dev/null || return 1
    snapshot=$(pf -a "$anchor" -sr) || return 1
    [[ $snapshot == block*quick*"lo0 $family all" ]]
}
verify() {
    local status rules anchors
    status=$(pf -si) && [[ $status == *"Status: Enabled"* ]] || return 1
    compatible || return 1
    anchors=$(pf -a com.apple -s Anchors) || return 1
    # 通配锚点按名称排序。拒绝排在本规则之前、可能提前放行的子锚点。
    [[ ${anchors%%$'\n'*} == *"000.ipgw_$id" ]] || return 1
    rules=$(pf -a "$anchor" -sr) && [[ $rules == "$snapshot" ]]
}
remove_filter() {
    local failed=0
    [[ -z $owned ]] || pf -a "$anchor" -F rules >/dev/null || failed=1
    if [[ -n $token ]]; then
        [[ $token != unknown ]] && pf -X "$token" >/dev/null || failed=1
    fi
    return "$failed"
}
"""

_LOOP = r"""
cleanup() {
    trap '' INT TERM HUP PIPE
    if remove_filter; then printf '.'; else printf '!'; fi
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP PIPE
owned=
deadline=$((SECONDS + 20))
printf '+' || exit 1
while :; do
    if (( deadline )); then
        left=$((deadline - SECONDS))
        (( left > 0 )) && IFS= read -r -n 1 -t "$left" cmd || exit
    else
        IFS= read -r -n 1 cmd || exit
    fi
    case "$cmd" in
        4|6)
            # 只在记下表或 PF 令牌后执行信号清理，避免留下无主规则。
            deadline=$((SECONDS + trial))
            interrupted=
            trap 'interrupted=1' INT TERM HUP
            install_filter || exit 1
            trap 'exit 1' INT TERM HUP
            [[ -z $interrupted ]] || exit 1 ;;
        k) [[ -n $owned ]] && (( deadline > SECONDS )) || exit 1 ;;
        p) [[ -n $owned ]] || exit 1 ;;
        *) exit ;;
    esac
    verify || exit 1
    (( deadline == 0 || deadline > SECONDS )) || exit 1
    if [[ $cmd == k ]]; then deadline=0; fi
    printf '%s' "$cmd" || exit 1
done
"""


def _script(backend):
    # 唯一的可变部分为内部生成的十六进制标识和整数，模式不拼入命令。
    return (f"set -o pipefail\ncd / || exit 1\nid={secrets.token_hex(10)}\n"
            f"trial={TRIAL_SECONDS}\n" + backend + _LOOP)


def _mac_pipe():
    """使用系统授权的双向管道，不通过磁盘或本地端口传递指令。"""
    from ctypes import c_void_p, c_char_p, c_uint32, byref, POINTER
    try:
        security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        execute = security.AuthorizationExecuteWithPrivileges
    except (AttributeError, OSError) as exc:
        raise RuntimeError("此版本 macOS 无法提供系统授权，请使用智能选择") from exc
    security.AuthorizationCreate.argtypes = [c_void_p, c_void_p, c_uint32, POINTER(c_void_p)]
    security.AuthorizationFree.argtypes = [c_void_p, c_uint32]
    execute.argtypes = [c_void_p, c_char_p, c_uint32, POINTER(c_char_p), POINTER(c_void_p)]
    libc.fileno.argtypes = libc.fclose.argtypes = [c_void_p]
    auth, stream = c_void_p(), c_void_p()
    if security.AuthorizationCreate(None, None, 0, byref(auth)):
        raise RuntimeError(_AUTH_ERROR)
    try:
        argv = ["-i", *(k + "=" + v for k, v in _ENV.items()), *_SHELL, _script(_PF)]
        args = (c_char_p * (len(argv) + 1))(*(arg.encode() for arg in argv))
        if execute(auth, b"/usr/bin/env", 0, args, byref(stream)) or not stream:
            raise RuntimeError(_AUTH_ERROR)
        try:
            return os.fdopen(os.dup(libc.fileno(stream)), "r+b", buffering=0)
        finally:
            libc.fclose(stream)
    finally:
        security.AuthorizationFree(auth, 0)


class Guard:
    def __init__(self):
        self.reader = self.writer = self.process = None
        self.active = False

    def _launch(self):
        if sys.platform not in ("linux", "darwin"):
            raise RuntimeError("当前平台无法启用强制模式")
        if os.geteuid() == 0:
            raise RuntimeError("请使用普通用户运行程序")
        if sys.platform == "darwin":
            self.reader = self.writer = _mac_pipe()
        else:
            if not any(os.access(p, os.X_OK) for p in ("/usr/sbin/nft", "/sbin/nft")):
                raise RuntimeError("强制模式需要系统 nftables，请使用智能选择")
            try:
                self.process = subprocess.Popen(
                    ["/usr/bin/pkexec", "--disable-internal-agent", *_SHELL, _script(_NFT)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    bufsize=0, cwd="/", env=_ENV, start_new_session=True)
            except OSError as exc:
                raise RuntimeError("无法启动 pkexec，请检查系统授权组件") from exc
            self.reader, self.writer = self.process.stdout, self.process.stdin
        # 授权完成再请求安装，避免用户超时后批准导致意外断网。
        if self._read(90) != b"+":
            raise RuntimeError(_AUTH_ERROR)

    def _read(self, timeout):
        if not select.select([self.reader], [], [], timeout)[0]:
            raise RuntimeError("等待系统过滤响应超时")
        data = self.reader.read(1)
        if data == b".":
            self.active = False
        return data

    def _request(self, command):
        if not self.active:
            raise RuntimeError("系统过滤已失效")
        self.writer.write(command)
        if self._read(5) != command:
            backend = "PF 规则或连接状态不兼容" if sys.platform == "darwin" else "nftables 过滤未就绪"
            raise RuntimeError(f"{backend}，请使用智能选择")

    def apply(self, mode):
        if mode not in ("v4", "v6"):
            raise ValueError("无效的过滤模式")
        try:
            if self.reader is None:
                self._launch()
            self.active = True
            self._request(b"4" if mode == "v4" else b"6")
        except Exception:
            self.close()
            raise

    def confirm(self):
        self._request(b"k")

    def alive(self):
        try:
            self._request(b"p")
            return True
        except (OSError, RuntimeError):
            return False

    def close(self):
        if self.reader is None:
            return
        try:
            if self.active:
                try:
                    self.writer.write(b"x")
                except OSError:
                    pass  # 试用超时后，管道可能只剩清理回执。
                if self._read(6) != b".":
                    raise RuntimeError(_CLEANUP_ERROR)
        finally:
            self.writer.close()
            self.reader.close()
            if self.process:
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass  # 授权窗口可能尚未关闭。管道已断开，不再接受任何切换。
            self.__init__()
