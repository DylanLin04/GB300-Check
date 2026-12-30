"""一次跨托盘 GPU 拷贝。控制端只转发不透明的 Fabric 句柄和握手消息。"""
import ctypes as c
from contextlib import ExitStack
from hashlib import shake_256
import re
from uuid import UUID


BYTES = 4096
FABRIC = 8  # CU_MEM_HANDLE_TYPE_FABRIC
FABRIC_ATTR = 128  # CU_DEVICE_ATTRIBUTE_HANDLE_TYPE_FABRIC_SUPPORTED
FabricHandle = c.c_ubyte * 64  # CUmemFabricHandle_v1 (CU_IPC_HANDLE_SIZE)
P, I, U, Z, Q = c.c_void_p, c.c_int, c.c_uint, c.c_size_t, c.c_uint64


class Location(c.Structure):
    _fields_ = [("type", I), ("id", I)]


class Allocation(c.Structure):
    # CUmemAllocationProp_v1. All unused flags and Windows metadata stay zero.
    _fields_ = [("type", I), ("requestedHandleTypes", I), ("location", Location),
                ("win32HandleMetaData", P), ("allocFlags", c.c_ubyte * 8)]


class Access(c.Structure):
    _fields_ = [("location", Location), ("flags", I)]


DRIVER = {
    "cuInit": (U,), "cuDeviceGetCount": (P,), "cuDeviceGet": (P, I),
    "cuDeviceGetUuid_v2": (P, I), "cuDeviceGetAttribute": (P, I, I),
    "cuDevicePrimaryCtxRetain": (P, I), "cuDevicePrimaryCtxRelease_v2": (I,),
    "cuCtxSetCurrent": (P,), "cuCtxSynchronize": (),
    "cuMemGetAllocationGranularity": (P, P, I), "cuMemCreate": (P, Z, P, Q),
    "cuMemExportToShareableHandle": (P, Q, I, Q), "cuMemImportFromShareableHandle": (P, P, I),
    "cuMemAddressReserve": (P, Z, Z, Q, Q), "cuMemMap": (Q, Z, Z, Q, Q),
    "cuMemSetAccess": (Q, Z, P, Z), "cuMemUnmap": (Q, Z),
    "cuMemAddressFree": (Q, Z), "cuMemRelease": (Q,),
    "cuMemAlloc_v2": (P, Z), "cuMemFree_v2": (Q,), "cuMemsetD8_v2": (Q, c.c_ubyte, Z),
    "cuMemcpyHtoD_v2": (Q, P, Z), "cuMemcpyDtoD_v2": (Q, Q, Z), "cuMemcpyDtoH_v2": (P, Q, Z),
}


class Skip(Exception):
    def __init__(self, reason, note):
        super().__init__(note)
        self.reason, self.note = reason, note


def _check(rc, fn, args):
    if rc:
        note = f"{fn.__name__} 返回 {rc}"
        if rc == 800:
            raise Skip("permission", f"权限不足，请核对两端的 IMEX 通道访问权限，{note}")
        if (rc == 801 or (fn.__name__ == "cuDeviceGetAttribute" and rc == 1)
                or (fn.__name__ == "cuInit" and rc in (34, 35, 803, 804))):
            raise Skip("unsupported", f"驱动或设备不支持 CUDA Fabric，{note}")
        raise RuntimeError(f"跨托盘 GPU 操作失败，{note}")
    return rc


def _load():
    try:
        cuda = c.CDLL("libcuda.so.1")
    except OSError as exc:
        if isinstance(exc, PermissionError) or "Permission denied" in str(exc):
            raise Skip("permission", "无权加载 libcuda.so.1 或其依赖库") from exc
        if isinstance(exc, FileNotFoundError) or "No such file" in str(exc):
            raise Skip("missing_tool", "缺少 libcuda.so.1 或其依赖库") from exc
        raise RuntimeError("加载 CUDA 驱动失败") from exc
    for name, signature in DRIVER.items():
        try:
            fn = getattr(cuda, name)
        except AttributeError as exc:
            raise Skip("unsupported", f"当前驱动缺少 CUDA 接口 {name}") from exc
        fn.argtypes, fn.restype, fn.errcheck = signature, I, _check
    return cuda


def _device(cuda, uid):
    # CUDA ordinal may differ from the nvidia-smi index. Keep existing visibility restrictions.
    cuda.cuInit(0)
    count, matches = I(), []
    cuda.cuDeviceGetCount(c.byref(count))
    for i in range(count.value):
        device, raw = I(), (c.c_ubyte * 16)()
        cuda.cuDeviceGet(c.byref(device), i)
        cuda.cuDeviceGetUuid_v2(raw, device.value)
        if UUID(bytes=bytes(raw)) == UUID(uid[4:]):
            matches.append(device.value)
    if len(matches) != 1:
        raise Skip("prerequisite", "可见设备中无法唯一匹配指定 GPU 的 UUID")
    device, supported = matches[0], I()
    cuda.cuDeviceGetAttribute(c.byref(supported), FABRIC_ATTR, device)
    if supported.value != 1:
        raise Skip("unsupported", "该 GPU 不支持 CUDA Fabric 共享句柄")
    return device


def _map(cuda, stack, prop, size, shared=None):
    handle, ptr = Q(), Q()
    if shared is None:
        cuda.cuMemCreate(c.byref(handle), size, c.byref(prop), 0)
    else:
        cuda.cuMemImportFromShareableHandle(c.byref(handle), c.byref(shared), FABRIC)
    stack.callback(cuda.cuMemRelease, handle.value)
    cuda.cuMemAddressReserve(c.byref(ptr), size, 0, 0, 0)
    stack.callback(cuda.cuMemAddressFree, ptr.value, size)
    cuda.cuMemMap(ptr.value, size, 0, handle.value, 0)
    stack.callback(cuda.cuMemUnmap, ptr.value, size)
    access = Access(prop.location, 3 if shared is None else 1)  # local RW, remote read-only
    cuda.cuMemSetAccess(ptr.value, size, c.byref(access), 1)
    return ptr.value, handle.value


def _export(cuda, stack, prop, size, payload):
    ptr, handle = _map(cuda, stack, prop, size)
    cuda.cuMemcpyHtoD_v2(ptr, payload, BYTES)
    cuda.cuCtxSynchronize()
    shared = FabricHandle()
    cuda.cuMemExportToShareableHandle(c.byref(shared), handle, FABRIC, 0)
    return bytes(shared).hex()


def _receive(cuda, stack, prop, size, payload, encoded):
    if not isinstance(encoded, str) or not re.fullmatch(r"[0-9a-f]{128}", encoded):
        raise RuntimeError("跨托盘 GPU 共享句柄格式错误")
    shared = FabricHandle.from_buffer_copy(bytes.fromhex(encoded))
    remote, _ = _map(cuda, stack, prop, size, shared)
    local = Q()
    cuda.cuMemAlloc_v2(c.byref(local), BYTES)
    stack.callback(cuda.cuMemFree_v2, local.value)
    cuda.cuMemsetD8_v2(local.value, 0, BYTES)
    # Only the receiving GPU pulls data. There is no IP or host-staging alternative.
    cuda.cuMemcpyDtoD_v2(local.value, remote, BYTES)
    cuda.cuCtxSynchronize()
    result = (c.c_ubyte * BYTES)()
    cuda.cuMemcpyDtoH_v2(result, local.value, BYTES)
    if bytes(result) != payload:
        offset = next(i for i, byte in enumerate(result) if byte != payload[i])
        raise RuntimeError(f"跨托盘 GPU 传输数据不符，首个差异在字节偏移 {offset}")


def run(plan, exchange):
    """Role 0 exports a fresh allocation. Role 1 reads and checks it before either unmaps."""
    role, uid, peer, token = (plan.get(k) for k in ("role", "uuid", "peer_uuid", "token"))
    if (type(role) is not int or role not in (0, 1)
            or not isinstance(token, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", token)
            or any(not isinstance(s, str) or not re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", s)
                   or not UUID(s[4:]).int for s in (uid, peer)) or uid.lower() == peer.lower()):
        raise RuntimeError("跨托盘 GPU 目标或本次传输标识无效")
    src, dst = (uid, peer) if role == 0 else (peer, uid)
    payload = shake_256((token + src + dst).encode("ascii")).digest(BYTES)
    cuda = _load()
    device = _device(cuda, uid)
    with ExitStack() as stack:
        ctx, granularity = P(), Z()
        cuda.cuDevicePrimaryCtxRetain(c.byref(ctx), device)
        stack.callback(cuda.cuDevicePrimaryCtxRelease_v2, device)
        cuda.cuCtxSetCurrent(ctx)
        stack.callback(cuda.cuCtxSetCurrent, None)
        prop = Allocation(1, FABRIC, Location(1, device))  # device-local pinned allocation
        cuda.cuMemGetAllocationGranularity(c.byref(granularity), c.byref(prop), 0)
        size = granularity.value
        if not BYTES <= size <= 64 * 1024 * 1024:
            raise Skip("unsupported", "CUDA Fabric 最小分配粒度不在本次验证范围内")
        offer = dict(uuid=uid, size=size)
        if role == 0:
            offer["handle"] = _export(cuda, stack, prop, size, payload)
        other = exchange(offer)
        if not isinstance(other, dict) or other.get("uuid") != peer or other.get("size") != size:
            raise RuntimeError("跨托盘 GPU 对端身份或显存分配粒度不符")
        if role == 1:
            _receive(cuda, stack, prop, size, payload, other.get("handle"))
        elif "handle" in other:
            raise RuntimeError("跨托盘 GPU 两端角色冲突")
        if exchange(dict(uuid=uid, phase="verified" if role else "sent")) != dict(
                uuid=peer, phase="sent" if role else "verified"):
            raise RuntimeError("跨托盘 GPU 未收到对端校验确认")
    return dict(mode="cuda_fabric", bytes=BYTES, verified=True, uuid=uid,
                peer_uuid=peer, role=role, device_index=device)
