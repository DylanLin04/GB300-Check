"""模拟驱动和通信库。测试中不加载驱动或访问硬件。"""
import contextlib
import ctypes as c
import io
import json
import math
import os
import unittest
import uuid
from unittest.mock import Mock, patch

from tools import gpu_gemm_bench as tiny


IDS = [f"GPU-00000000-0000-0000-0000-{i:012d}" for i in (10, 11, 12, 13)]


def write(out, value, dtype=c.c_int):
    c.cast(out, c.POINTER(dtype))[0] = value


class TestTiny(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"GB300_ONCE_AUTHORIZED": "1"}, clear=True))
        self.alarm = stack.enter_context(patch.object(tiny.signal, "alarm"))
        stack.enter_context(patch.object(tiny.signal, "signal"))
        self.cuda = Mock(spec=list(tiny.DRIVER) + list(tiny.MATRIX))
        self.nccl = Mock(spec=list(tiny.NCCL))
        self.real_load = tiny._load
        self.load = stack.enter_context(patch.object(tiny, "_load", side_effect=lambda name, specs:
            self.cuda if name == "libcuda.so.1" else self.nccl))
        self.cuda.cuDeviceGetCount.side_effect = lambda out: write(
            out, len(os.environ["CUDA_VISIBLE_DEVICES"].split(",")))
        self.cuda.cuDeviceGet.side_effect = lambda out, i: write(out, i)
        self.cuda.cuDeviceGetUuid_v2.side_effect = lambda out, i: c.memmove(out, uuid.UUID(IDS[i][4:]).bytes, 16)
        self.cuda.cuDevicePrimaryCtxRetain.side_effect = lambda out, i: write(out, 200 + i, c.c_void_p)
        self.cuda.cuMemAlloc_v2.side_effect = lambda out, size: write(out, 500, c.c_void_p)

    def invoke(self, args, expected):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            self.assertEqual(tiny.main(args), expected)
        self.alarm.assert_called_with(8)
        self.assertEqual(len(stream.getvalue().splitlines()), 1)
        result = json.loads(stream.getvalue())
        self.assertEqual(result["status"], {0: "PASS", 1: "FAIL", 77: "SKIP"}[expected])
        return result

    def test_guards_before_loading(self):
        for args in ([], ["other"], ["matrix", "0"], ["matrix", *IDS], ["nccl", *IDS[:3]],
                     ["nccl", *IDS, IDS[0]], ["nccl", *IDS[:3], IDS[0].upper()],
                     ["matrix", "GPU-00000000-0000-0000-0000-000000000000"]):
            self.invoke(args, 77)
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "0"}):
            self.assertNotIn("skip_reason", self.invoke(["matrix", IDS[0]], 77))
        del os.environ["GB300_ONCE_AUTHORIZED"]
        self.invoke(["matrix", IDS[0]], 77)
        self.load.assert_not_called()

    def test_uuid_mismatch_or_library_missing(self):
        self.assertNotIn("skip_reason", self.invoke(["matrix", IDS[1]], 77))
        self.cuda.cuDeviceGetCount.side_effect = lambda out: write(out, 2)
        self.assertNotIn("skip_reason", self.invoke(["matrix", IDS[0]], 77))
        self.cuda.cuDevicePrimaryCtxRetain.assert_not_called()
        self.load.side_effect = tiny.Unavailable("libcuda")
        self.assertNotIn("skip_reason", self.invoke(["matrix", IDS[1]], 77))

    def test_missing_and_damaged_libraries_are_distinct(self):
        self.load.side_effect = self.real_load
        for error, reason in ((FileNotFoundError(), "missing_tool"), (PermissionError(), "permission"),
                              (OSError("invalid ELF header"), "unsupported"),
                              (OSError("undefined symbol"), "unsupported"), (OSError("I/O error"), None),
                              (OSError("libc.so.6: version `GLIBC_2.39' not found (required by libcuda.so.1)"), "unsupported"),
                              (OSError("version 'GLIBC_2.39' not found"), None),
                              (OSError("version 'GLIBC_2.39' not found (required by libcuda.so.1) I/O error"), None)):
            with self.subTest(error=error), patch.object(tiny.c, "CDLL", side_effect=error):
                result = self.invoke(["matrix", IDS[0]], 77)
                self.assertEqual(result.get("skip_reason"), reason)
                self.assertEqual(result.get("unavailable"), "cuda" if reason else None)
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": ",".join(IDS)}), \
                patch.object(tiny.c, "CDLL", side_effect=[self.cuda, FileNotFoundError()]):
            result = self.invoke(["nccl", *IDS], 77)
            self.assertEqual(result["unavailable"], "nccl")
            self.assertEqual(result["skip_reason"], "missing_tool")
            self.cuda.cuInit.assert_not_called()

    def test_matrix_interface_missing_is_local(self):
        self.load.side_effect = self.real_load
        with patch.object(tiny.c, "CDLL", return_value=Mock(spec=list(tiny.DRIVER))):
            result = self.invoke(["matrix", IDS[0]], 77)
            self.assertEqual(result["unavailable"], "matrix")
            self.assertEqual(result["skip_reason"], "unsupported")
            self.assertIn("cuModuleLoadData", result["message"])

    def test_only_known_unsupported_driver_codes_are_skippable(self):
        for function, rc, scope in (("cuInit", 800, "cuda"), ("cuInit", 100, None),
                                    ("cuInit", 803, "cuda"), ("cuInit", 35, "cuda"),
                                    ("cuModuleLoadData", 222, "matrix"), ("cuCtxSynchronize", 801, None)):
            with self.subTest(function=function, rc=rc), self.assertRaises(tiny.Unavailable) as error:
                tiny._check(rc, Mock(__name__=function), ())
            self.assertEqual(getattr(error.exception, "scope", None), scope)

    def matrix_result(self, out, ptr, size):
        self.assertEqual(size, 3 * 64 * 64 * 4)
        self.assertEqual(out[:4096], list(range(1, 4097)))
        self.assertEqual(out[4096:4099], [-33, -32, -31])
        self.assertTrue(all(math.isnan(x) for x in out[8192:]))
        rows = [out[i:i+64] for i in range(0, 4096, 64)]
        cols = list(zip(*(out[i:i+64] for i in range(4096, 8192, 64))))
        out[8192:] = [sum(x*y for x, y in zip(row, col)) for row in rows for col in cols]

    def test_matrix_exactly_one_launch(self):
        self.cuda.cuMemcpyDtoH_v2.side_effect = self.matrix_result
        result = self.invoke(["matrix", IDS[0]], 0)
        self.assertEqual(result["expected"], {"shape": [64, 64], "checked": 4096, "mismatches": 0})
        self.assertEqual(result["observed"], result["expected"])
        self.cuda.cuMemcpyHtoD_v2.assert_called_once()
        self.cuda.cuMemcpyDtoH_v2.assert_called_once()
        self.cuda.cuLaunchKernel.assert_called_once()
        self.assertEqual(self.cuda.cuLaunchKernel.call_args.args[1:8], (64, 1, 1, 64, 1, 1, 0))
        self.cuda.cuMemFree_v2.assert_called_once()
        self.cuda.cuDevicePrimaryCtxRelease_v2.assert_called_once()
        self.nccl.ncclCommInitAll.assert_not_called()

    def test_matrix_rejects_numerical_error(self):
        def corrupt(out, ptr, size):
            self.matrix_result(out, ptr, size)
            out[8192 + 37 * 64 + 51] += 1
            out[-1] = math.inf
        self.cuda.cuMemcpyDtoH_v2.side_effect = corrupt
        observed = self.invoke(["matrix", IDS[0]], 1)["observed"]
        self.assertEqual(observed["checked"], 4096)
        self.assertEqual(observed["mismatches"], 2)
        first = observed["first_mismatch"]
        self.assertEqual((first["row"], first["col"]), (37, 51))
        self.assertEqual(first["observed"], first["expected"] + 1)
        self.cuda.cuLaunchKernel.assert_called_once()

    def test_unwritten_matrix_rejected(self):
        observed = self.invoke(["matrix", IDS[0]], 1)["observed"]
        self.assertEqual(observed["mismatches"], 4096)
        self.assertIsNone(observed["first_mismatch"]["observed"])
        self.cuda.cuLaunchKernel.assert_called_once()

    def test_collective(self):
        self.cuda.cuMemcpyDtoH_v2.side_effect = lambda out, ptr, size: write(out, 10)
        with patch.dict(os.environ, {"NCCL_DEBUG_FILE": "/dev/stdout"}):
            self.invoke(["nccl", *IDS], 0)
            self.assertEqual(os.environ["NCCL_DEBUG_FILE"], "/dev/stderr")
        self.assertEqual(self.nccl.ncclAllReduce.call_count, 4)
        self.nccl.ncclGroupStart.assert_called_once()
        self.nccl.ncclGroupEnd.assert_called_once()
        for call in self.nccl.ncclAllReduce.call_args_list:
            self.assertEqual(call.args[2:5], (1, 2, 0))
        self.assertEqual(self.nccl.ncclCommDestroy.call_count, 4)
        self.assertEqual(self.cuda.cuDevicePrimaryCtxRelease_v2.call_count, 4)
        self.cuda.cuLaunchKernel.assert_not_called()

    def test_collective_rejects_incomplete_result(self):
        values = iter([10, 10, 9, 10])
        self.cuda.cuMemcpyDtoH_v2.side_effect = lambda out, ptr, size: write(out, next(values))
        self.invoke(["nccl", *IDS], 1)

    def test_collective_cleanup_on_failure(self):
        self.nccl.ncclAllReduce.side_effect = RuntimeError("错误")
        self.invoke(["nccl", *IDS], 1)
        self.nccl.ncclGroupEnd.assert_called_once()
        self.assertEqual(self.nccl.ncclCommAbort.call_count, 4)
        self.assertEqual(self.cuda.cuMemFree_v2.call_count, 4)
