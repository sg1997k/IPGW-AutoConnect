"""Short-lived, machine-wide WFP filters owned by the elevated helper."""

import ctypes as C
import sys
from uuid import UUID


# Windows SDK fwpmtypes.h / fwptypes.h. Keep native alignment, including the
# unused arms that determine the size and alignment of each union.
_U32, _U64, _Ptr = C.c_uint32, C.c_uint64, C.c_void_p
_Address = C.c_ubyte * 16


class _Guid(C.Structure):
    _fields_ = [("data1", _U32), ("rest", C.c_ubyte * 12)]


def _guid(value):
    return _Guid.from_buffer_copy(UUID(value).bytes_le)


class _Display(C.Structure):
    _fields_ = [("name", C.c_wchar_p), ("description", C.c_wchar_p)]


class _Blob(C.Structure):
    _fields_ = [("size", _U32), ("data", _Ptr)]


class _Session(C.Structure):
    _fields_ = [("key", _Guid), ("display", _Display), ("flags", _U32),
                ("timeout", _U32), ("pid", _U32), ("sid", _Ptr),
                ("username", C.c_wchar_p), ("kernelMode", _U32)]


class _SubLayer(C.Structure):
    _fields_ = [("key", _Guid), ("display", _Display), ("flags", _U32),
                ("provider", _Ptr), ("data", _Blob), ("weight", C.c_uint16)]


class _Range(C.Structure):
    pass


class _Data(C.Union):
    _fields_ = [("uint32", _U32), ("address", C.POINTER(_Address)),
                ("interval", C.POINTER(_Range))]


class _Value(C.Structure):
    _fields_ = [("type", _U32), ("data", _Data)]


_Range._fields_ = [("low", _Value), ("high", _Value)]


class _Condition(C.Structure):
    _fields_ = [("key", _Guid), ("match", _U32), ("value", _Value)]


class _Action(C.Structure):
    _fields_ = [("type", _U32), ("key", _Guid)]


class _Context(C.Union):
    _fields_ = [("raw", _U64), ("key", _Guid)]


class _Filter(C.Structure):
    _fields_ = [("key", _Guid), ("display", _Display), ("flags", _U32),
                ("provider", _Ptr), ("data", _Blob), ("layer", _Guid),
                ("sublayer", _Guid), ("weight", _Value), ("count", _U32),
                ("conditions", C.POINTER(_Condition)), ("action", _Action),
                ("context", _Context), ("reserved", _Ptr), ("id", _U64),
                ("effectiveWeight", _Value)]


_NAME = "IPGW-AutoConnect"
# A second helper must not install the opposite policy in another session.
_SUBLAYER = _guid("01a27396-d4c0-7082-92ef-58f4f7bbadf5")

# fwpmu.h: INBOUND/OUTBOUND_IPPACKET, ALE_AUTH_RECV_ACCEPT/CONNECT.
_PACKET4 = (_guid("c86fd1bf-21cd-497e-a0bb-17425c885c58"),
            _guid("1e5c9fae-8a84-4135-a331-950b54229ecd"))
_PACKET6 = (_guid("f52032cb-991c-46e7-971d-2601459a91ca"),
            _guid("a3b3ab6b-3564-488c-9117-f34e82142763"))
_ALE4 = (_guid("e1cd9fe7-f4b5-4273-96c0-592e487b8650"),
         _guid("c38d57d1-05a7-4c33-904f-7fbceee60e82"))
_ALE6 = (_guid("a3b42c97-9f04-4672-b87e-cee9c483257f"),
         _guid("4a72393b-319f-44bc-84c3-ba54dcb3b6b4"))
_FLAGS = _guid("632ce23b-5167-435c-86d7-e903684aa80c")
_REMOTE_ADDRESS = _guid("b235ae9a-1d64-49b8-a44c-5ff3d9095045")
_FWP_UINT32, _FWP_BYTE_ARRAY16_TYPE, _FWP_RANGE_TYPE = 3, 11, 0x102
_MATCH_RANGE, _MATCH_FLAGS_NONE_SET = 5, 8
_IS_LOOPBACK = 1
_ACTION_BLOCK = 0x1001
_SESSION_DYNAMIC = 1
_RPC_C_AUTHN_WINNT = 10


def _address(number):
    raw = _Address.from_buffer_copy(number.to_bytes(16, "big"))
    return _Value(_FWP_BYTE_ARRAY16_TYPE, _Data(address=C.pointer(raw)))


def _rules(mode):
    # At IPPACKET, block every non-loopback packet of the unwanted family.
    # At ALE, reject early, including IPv4 sockets classified only at ALE V6.
    # https://learn.microsoft.com/windows/win32/fwp/application-layer-enforcement--ale-
    external = _Condition(_FLAGS, _MATCH_FLAGS_NONE_SET,
                          _Value(_FWP_UINT32, _Data(uint32=_IS_LOOPBACK)))
    first, last = 0xffff << 32, (1 << 48) - 1  # ::ffff:0:0/96
    if mode == "v6":
        layers, ranges = _PACKET4 + _ALE4, [(first, last)]
    elif mode == "v4":
        layers, ranges = _PACKET6, [(0, first - 1), (last + 1, (1 << 128) - 1)]
    else:
        raise ValueError("Unknown IP mode")
    for layer in layers:
        yield layer, (_Condition * 1)(external)
    for low, high in ranges:
        bounds = _Range(_address(low), _address(high))
        value = _Value(_FWP_RANGE_TYPE, _Data(interval=C.pointer(bounds)))
        remote = _Condition(_REMOTE_ADDRESS, _MATCH_RANGE, value)
        for layer in _ALE6:
            yield layer, (_Condition * 2)(external, remote)


def _api():
    if sys.platform != "win32" or C.sizeof(_Ptr) != 8:
        raise OSError("需要 64 位 Windows 和 64 位程序")
    api = C.WinDLL("fwpuclnt.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    for name, args in {
        "FwpmEngineOpen0": [C.c_wchar_p, _U32, _Ptr, C.POINTER(_Session), C.POINTER(_Ptr)],
        "FwpmEngineClose0": [_Ptr],
        "FwpmTransactionBegin0": [_Ptr, _U32],
        "FwpmTransactionCommit0": [_Ptr],
        "FwpmTransactionAbort0": [_Ptr],
        "FwpmSubLayerAdd0": [_Ptr, C.POINTER(_SubLayer), _Ptr],
        "FwpmFilterAdd0": [_Ptr, C.POINTER(_Filter), _Ptr, C.POINTER(_U64)],
        "FwpmFilterDeleteById0": [_Ptr, _U64],
    }.items():
        fn = getattr(api, name)
        fn.argtypes, fn.restype = args, _U32
    return api


def _check(code, operation):
    if code:
        raise OSError(f"WFP {operation} 失败 (0x{code:08X})")


def _stage(api, handle, mode, rules, old_ids):
    """Populate the caller's open write transaction without committing it."""
    if not old_ids:
        layer = _SubLayer(_SUBLAYER, _Display(_NAME), weight=0xffff)
        _check(api.FwpmSubLayerAdd0(handle, C.byref(layer), None), "创建子层")
    for old in old_ids:
        _check(api.FwpmFilterDeleteById0(handle, old), "移除旧规则")
    ids = []
    for key, conditions in rules:
        rule = _Filter(display=_Display(f"{_NAME} {mode}"), layer=key,
                       sublayer=_SUBLAYER, count=len(conditions),
                       conditions=conditions, action=_Action(_ACTION_BLOCK))
        ident = _U64()
        _check(api.FwpmFilterAdd0(handle, C.byref(rule), None, C.byref(ident)),
               f"添加规则 {mode} #{len(ids) + 1}")
        ids.append(ident.value)
    return ids


class FamilyFilter:
    """Use from one thread. Close on helper exit to drop the entire policy."""

    def __init__(self):
        self._api = _api()
        self._handle = _Ptr()
        self._ids = []
        session = _Session(display=_Display(_NAME), flags=_SESSION_DYNAMIC, timeout=3000)
        _check(self._api.FwpmEngineOpen0(None, _RPC_C_AUTHN_WINNT, None,
                                         C.byref(session), C.byref(self._handle)), "打开会话")

    def apply(self, mode):
        rules = list(_rules(mode))
        api, handle = self._api, self._handle
        if not handle:
            raise RuntimeError("WFP 会话已关闭")
        _check(api.FwpmTransactionBegin0(handle, 0), "开始事务")
        try:
            ids = _stage(api, handle, mode, rules, self._ids)
            _check(api.FwpmTransactionCommit0(handle), "提交事务")
        except BaseException:
            api.FwpmTransactionAbort0(handle)
            raise
        self._ids = ids

    def close(self):
        if self._handle:
            _check(self._api.FwpmEngineClose0(self._handle), "关闭会话")
            self._handle = None
            self._ids = []
