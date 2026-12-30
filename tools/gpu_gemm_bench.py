"""受控子进程。一次 2×2 FP32 乘法，或同托盘四卡一次单整数归约。"""
import ctypes as c
from contextlib import ExitStack
import json
import math
import os
import re
import signal
import sys
import uuid


# One thread per output. The 48-byte buffer contains two input matrices
# followed by four output entries. All input and output values are exact.
PTX = b"""
.version 7.0
.target sm_80
.address_size 64
.visible .entry mat2(.param .u64 base)
{
    .reg .b32 %r<3>;
    .reg .b64 %p<5>;
    .reg .f32 %f<6>;
    ld.param.u64 %p0, [base];
    mov.u32 %r0, %tid.x;
    and.b32 %r1, %r0, 2;
    and.b32 %r2, %r0, 1;
    mul.wide.u32 %p1, %r1, 4;
    mul.wide.u32 %p2, %r2, 4;
    mul.wide.u32 %p3, %r0, 4;
    add.u64 %p1, %p0, %p1;
    add.u64 %p2, %p0, %p2;
    add.u64 %p3, %p0, %p3;
    ld.global.f32 %f0, [%p1];
    ld.global.f32 %f1, [%p1+4];
    ld.global.f32 %f2, [%p2+16];
    ld.global.f32 %f3, [%p2+24];
    mul.rn.f32 %f4, %f0, %f2;
    fma.rn.f32 %f5, %f1, %f3, %f4;
    st.global.f32 [%p3+32], %f5;
    ret;
}
"""

P, I, U, Z = c.c_void_p, c.c_int, c.c_uint, c.c_size_t
DRIVER = {
    "cuInit": (U,), "cuDeviceGetCount": (P,), "cuDeviceGet": (P, I),
    "cuDeviceGetUuid_v2": (P, I), "cuDevicePrimaryCtxRetain": (P, I),
    "cuDevicePrimaryCtxRelease_v2": (I,), "cuCtxSetCurrent": (P,),
    "cuMemAlloc_v2": (P, Z), "cuMemFree_v2": (P,),
    "cuMemcpyHtoD_v2": (P, P, Z), "cuMemcpyDtoH_v2": (P, P, Z),
    "cuCtxSynchronize": (),
}
MATRIX = {
    "cuModuleLoadData": (P, c.c_char_p), "cuModuleGetFunction": (P, P, c.c_char_p),
    "cuLaunchKernel": (P, U, U, U, U, U, U, U, P, P, P), "cuModuleUnload": (P,),
}
NCCL = {
    "ncclCommInitAll": (P, I, P), "ncclGroupStart": (), "ncclGroupEnd": (),
    "ncclAllReduce": (P, P, Z, I, I, P, P), "ncclCommDestroy": (P,), "ncclCommAbort": (P,),
}


class Unavailable(Exception):
    pass


class MissingCapability(Unavailable):
    """只标记可明确归因于环境的缺项，不能用来跳过身份或授权检查。"""

    def __init__(self, scope, reason, message):
        super().__init__(message)
        self.scope = scope
        self.reason = reason


def _check(rc, fn, args):
    if rc:
        msg = f"{fn.__name__} 返回 {rc}"
        if fn.__name__ in ("cuInit", "cuModuleLoadData"):
            scope = "cuda" if fn.__name__ == "cuInit" else "matrix"
            if rc == 800:
                raise MissingCapability(scope, "permission", f"权限不足，{msg}")
            if (rc == 801 or (scope == "cuda" and rc in (34, 35, 803, 804))
                    or (scope == "matrix" and rc in (209, 218, 221, 222))):
                raise MissingCapability(scope, "unsupported", f"当前 CUDA 环境不支持该操作，{msg}")
        if fn.__name__.startswith("cu") and rc in (34, 35, 100, 101, 209, 218, 221, 222, 801, 803, 804):
            raise Unavailable(msg)
        raise RuntimeError(msg)
    return rc


def _load(name, specs):
    scope = "cuda" if name == "libcuda.so.1" else "nccl"
    try:
        lib = c.CDLL(name)
    except OSError as exc:
        if isinstance(exc, PermissionError) or "Permission denied" in str(exc):
            raise MissingCapability(scope, "permission", f"权限不足，无法加载 {name} 或其依赖库") from exc
        if isinstance(exc, FileNotFoundError) or "No such file or directory" in str(exc):
            raise MissingCapability(scope, "missing_tool", f"未找到 {name} 或其依赖库，不支持该操作") from exc
        version_error = re.search(
            r"(?:^|: )version [`'][A-Za-z0-9_.+-]+' not found \(required by [^()\r\n]+\)\Z", str(exc))
        if version_error or any(issue in str(exc) for issue in ("invalid ELF header", "wrong ELF class", "undefined symbol")):
            raise MissingCapability(scope, "unsupported", f"{name} 格式不正确或依赖版本不兼容") from exc
        raise Unavailable(f"{name} 加载异常") from exc
    for func, signature in specs.items():
        try:
            fn = getattr(lib, func)
        except AttributeError as exc:
            missing = "matrix" if func in MATRIX else scope
            raise MissingCapability(missing, "unsupported", f"{name} 不支持 {func} 接口") from exc
        fn.argtypes, fn.restype, fn.errcheck = signature, I, _check
    return lib


def _devices(cuda, ids):
    cuda.cuInit(0)
    count = I()
    cuda.cuDeviceGetCount(c.byref(count))
    if count.value != len(ids):
        raise Unavailable("可见设备数量不匹配")
    devices = []
    for i, wanted in enumerate(ids):
        device, raw = I(), (c.c_ubyte * 16)()
        cuda.cuDeviceGet(c.byref(device), i)
        cuda.cuDeviceGetUuid_v2(raw, device.value)
        if uuid.UUID(bytes=bytes(raw)) != uuid.UUID(wanted[4:]):
            raise Unavailable("可见 GPU 身份或顺序不匹配")
        devices.append(device.value)
    return devices


def _prepare(cuda, stack, device, data):
    context, ptr = P(), P()
    cuda.cuDevicePrimaryCtxRetain(c.byref(context), device)
    stack.callback(cuda.cuDevicePrimaryCtxRelease_v2, device)
    cuda.cuCtxSetCurrent(context)
    cuda.cuMemAlloc_v2(c.byref(ptr), c.sizeof(data))
    stack.callback(cuda.cuMemFree_v2, ptr)
    stack.callback(cuda.cuCtxSetCurrent, context)
    cuda.cuMemcpyHtoD_v2(ptr, data, c.sizeof(data))
    return context, ptr


def _matrix(cuda, device):
    with ExitStack() as stack:
        buf = (c.c_float * 12)(1, 2, 3, 4, 5, 6, 7, 8)
        _, ptr = _prepare(cuda, stack, device, buf)
        module, kernel = P(), P()
        cuda.cuModuleLoadData(c.byref(module), PTX)
        stack.callback(cuda.cuModuleUnload, module)
        cuda.cuModuleGetFunction(c.byref(kernel), module, b"mat2")
        params = (P * 1)(c.addressof(ptr))
        cuda.cuLaunchKernel(kernel, 1, 1, 1, 4, 1, 1, 0, None, params, None)
        cuda.cuCtxSynchronize()
        cuda.cuMemcpyDtoH_v2(buf, ptr, c.sizeof(buf))
        return [19, 22, 43, 50], [x if math.isfinite(x) else None for x in buf[8:]]


def _nccl(cuda, nccl, devices):
    with ExitStack() as stack:
        buffers = [_prepare(cuda, stack, dev, (c.c_int32 * 1)(i + 1)) for i, dev in enumerate(devices)]
        comms = (P * 4)()
        nccl.ncclCommInitAll(comms, 4, (I * 4)(*devices))
        observed = []
        done = False
        try:
            nccl.ncclGroupStart()
            try:
                for (context, ptr), comm in zip(buffers, comms):
                    cuda.cuCtxSetCurrent(context)
                    nccl.ncclAllReduce(ptr, ptr, 1, 2, 0, comm, None)  # ncclInt32, ncclSum
            finally:
                nccl.ncclGroupEnd()
            for context, ptr in buffers:
                cuda.cuCtxSetCurrent(context)
                cuda.cuCtxSynchronize()
                value = c.c_int32()
                cuda.cuMemcpyDtoH_v2(c.byref(value), ptr, c.sizeof(value))
                observed.append(value.value)
            done = True
        finally:
            for comm in comms:
                (nccl.ncclCommDestroy if done else nccl.ncclCommAbort)(comm)
        return [10] * 4, observed


def _run(mode, ids):
    if os.environ.get("GB300_ONCE_AUTHORIZED") != "1":
        raise Unavailable("未获主动检查授权")
    if mode not in ("matrix", "nccl") or len(ids) != (1 if mode == "matrix" else 4):
        raise Unavailable("模式或目标数量不符")
    if (len(set(uid.lower() for uid in ids)) != len(ids) or
            any(not re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", uid)
                or uuid.UUID(uid[4:]).int == 0 for uid in ids)):
        raise Unavailable("仅接受不重复的完整 GPU UUID")
    prior = os.environ.get("CUDA_VISIBLE_DEVICES")
    if prior is not None and not set(ids).issubset(prior.split(",")):
        raise Unavailable("不覆盖已有 CUDA 设备限制")
    os.environ.update(CUDA_VISIBLE_DEVICES=",".join(ids), CUDA_CACHE_DISABLE="1", NCCL_DEBUG="WARN",
                      NCCL_DEBUG_FILE="/dev/stderr", NCCL_ALGO="Ring", NCCL_PROTO="Simple", NCCL_MIN_NCHANNELS="1",
                      NCCL_MAX_NCHANNELS="1", NCCL_IB_DISABLE="1", NCCL_SOCKET_IFNAME="=lo",
                      NCCL_MNNVL_ENABLE="0", NCCL_NVLS_ENABLE="0")
    cuda = _load("libcuda.so.1", DRIVER | MATRIX if mode == "matrix" else DRIVER)
    nccl = _load("libnccl.so.2", NCCL) if mode == "nccl" else None
    devices = _devices(cuda, ids)
    return _matrix(cuda, devices[0]) if mode == "matrix" else _nccl(cuda, nccl, devices)


def main(args):
    mode, ids = (args[0] if args else ""), args[1:]
    result = {"mode": mode, "uuids": ids}
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(8)  # The OS also enforces this during blocking native calls.
    try:
        expected, observed = _run(mode, ids)
        result.update(expected=expected, observed=observed)
        rc, message = (0, "一次计算结果一致") if observed == expected else (1, "计算结果不符")
    except MissingCapability as exc:
        result.update(unavailable=exc.scope, skip_reason=exc.reason)
        rc, message = 77, str(exc)
    except Unavailable as exc:
        rc, message = 77, str(exc)
    except Exception as exc:
        rc, message = 1, str(exc)
    result.update(status={0: "PASS", 1: "FAIL", 77: "SKIP"}[rc], message=message)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False), flush=True)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
