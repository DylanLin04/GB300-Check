"""Mocked two-process CUDA Fabric exchange, with no driver or network access."""
import ctypes as c
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from tools import gpu_fabric_once as probe, gpu_gemm_bench as local


IDS = [f"GPU-00000000-0000-0000-0000-{i:012d}" for i in (1, 2, 3)]
SIZE = 2 << 20
SECRET = bytes(range(64))


def plan(role, **delta):
    data = dict(role=role, uuid=IDS[role], peer_uuid=IDS[1-role], token="7a" * 16)
    return dict(data, **delta)


def write(out, value, dtype=c.c_int):
    c.cast(out, c.POINTER(dtype))[0] = value


def driver(uid):
    cu = Mock(spec=list(probe.DRIVER))
    cu.cuDeviceGetCount.side_effect = lambda out: write(out, 2)
    cu.cuDeviceGet.side_effect = lambda out, i: write(out, i)
    cu.cuDeviceGetUuid_v2.side_effect = lambda out, i: c.memmove(out, UUID((uid if i else IDS[2])[4:]).bytes, 16)
    cu.cuDeviceGetAttribute.side_effect = lambda out, attr, dev: write(out, 1)
    cu.cuMemGetAllocationGranularity.side_effect = lambda out, prop, flag: write(out, SIZE, c.c_size_t)
    cu.cuMemCreate.side_effect = lambda out, *_: write(out, 101, c.c_uint64)
    cu.cuMemExportToShareableHandle.side_effect = lambda out, *_: c.memmove(out, SECRET, 64)
    cu.cuMemImportFromShareableHandle.side_effect = lambda out, *_: write(out, 202, c.c_uint64)
    cu.cuMemAddressReserve.side_effect = lambda out, *_: write(out, 303, c.c_uint64)
    cu.cuMemAlloc_v2.side_effect = lambda out, size: write(out, 404, c.c_uint64)
    return cu


class TestFabric(unittest.TestCase):
    def setUp(self):
        self.src, self.dst = driver(IDS[0]), driver(IDS[1])
        self.buffer = bytearray(4096)
        self.src.cuMemcpyHtoD_v2.side_effect = lambda ptr, buf, n: self.buffer.__setitem__(slice(None), buf[:n])

        def copy(local, remote, size):
            self.assertEqual((local, remote, size), (404, 303, 4096))
            self.src.cuMemUnmap.assert_not_called()
            self.result = bytes(self.buffer)

        self.dst.cuMemcpyDtoD_v2.side_effect = copy
        self.dst.cuMemcpyDtoH_v2.side_effect = lambda out, local, n: c.memmove(out, self.result, n)
        self.exchange = []

    def pair(self, modify=None):
        def send(data):
            self.exchange.append(data)
            if len(self.exchange) == 1:
                return dict(uuid=IDS[1], size=SIZE)
            if modify:
                modify()
            replies = []

            def receive(message):
                replies.append(message)
                return self.exchange[len(replies)-1]

            self.peer = probe.run(plan(1), receive)
            self.assertEqual(len(replies), 2)
            return replies[-1]

        with patch.object(probe, "_load", side_effect=[self.src, self.dst]):
            return probe.run(plan(0), send)

    def test_one_transfer_and_two_confirmations(self):
        self.assertEqual((c.sizeof(probe.FabricHandle), c.sizeof(probe.Allocation), c.sizeof(probe.Access)),
                         (64, 32, 12))
        result = self.pair()
        self.assertEqual(len(self.exchange), 2)
        self.assertEqual(self.exchange[0], dict(uuid=IDS[0], size=SIZE, handle=SECRET.hex()))
        self.src.cuMemCreate.assert_called_once()
        self.assertEqual(self.src.cuMemCreate.call_args.args[1], SIZE)
        self.src.cuMemcpyDtoD_v2.assert_not_called()
        self.dst.cuMemcpyDtoD_v2.assert_called_once()
        self.dst.cuMemcpyDtoH_v2.assert_called_once()
        self.src.cuMemcpyHtoD_v2.assert_called_once()
        self.dst.cuMemcpyHtoD_v2.assert_not_called()
        self.dst.cuMemImportFromShareableHandle.assert_called_once()
        raw = self.dst.cuMemImportFromShareableHandle.call_args.args
        self.assertEqual((c.string_at(raw[1], 64), raw[2]), (SECRET, 8))
        for role, (side, cu) in enumerate(((result, self.src), (self.peer, self.dst))):
            self.assertEqual(side, dict(mode="cuda_fabric", bytes=4096, verified=True,
                                        uuid=IDS[role], peer_uuid=IDS[1-role], role=role, device_index=1))
            cu.cuDeviceGetAttribute.assert_called_once()
            self.assertEqual(cu.cuDeviceGetAttribute.call_args.args[1:], (128, 1))
            cu.cuMemUnmap.assert_called_once_with(303, SIZE)
            cu.cuMemAddressFree.assert_called_once_with(303, SIZE)
            cu.cuMemRelease.assert_called_once()
            cu.cuDevicePrimaryCtxRelease_v2.assert_called_once_with(1)
        self.dst.cuMemFree_v2.assert_called_once_with(404)

    def test_last_byte_mismatch_and_cleanup(self):
        with self.assertRaisesRegex(RuntimeError, "4095"):
            self.pair(lambda: self.buffer.__setitem__(4095, self.buffer[4095] ^ 1))
        self.dst.cuMemcpyDtoD_v2.assert_called_once()
        for cu in [self.src, self.dst]:
            cu.cuMemUnmap.assert_called_once()
            cu.cuMemRelease.assert_called_once()
            cu.cuDevicePrimaryCtxRelease_v2.assert_called_once()
        self.dst.cuMemFree_v2.assert_called_once()

    def test_unconfirmed_transfer_or_spoofed_peer(self):
        with patch.object(probe, "_load", return_value=self.src):
            for message in (dict(uuid=IDS[0], size=SIZE), dict(uuid=IDS[1], size=SIZE*2)):
                with self.assertRaisesRegex(RuntimeError, "对端身份"):
                    probe.run(plan(0), lambda _, expected=message: expected)
            with self.assertRaisesRegex(RuntimeError, "校验确认"):
                probe.run(plan(0), Mock(side_effect=[dict(uuid=IDS[1], size=SIZE), {}]))
        with patch.object(probe, "_load", return_value=self.dst):
            with self.assertRaisesRegex(RuntimeError, "句柄格式"):
                probe.run(plan(1), lambda _: dict(uuid=IDS[0], size=SIZE, handle="aa"))
        self.dst.cuMemImportFromShareableHandle.assert_not_called()

    def test_bad_plan_and_missing_device_do_not_allocate(self):
        with patch.object(probe, "_load", return_value=self.src) as load:
            for delta in (dict(role=True), dict(role=-1), dict(token="short"), dict(uuid="GPU0"),
                          dict(peer_uuid=IDS[0]), dict(peer_uuid="GPU-" + str(UUID(int=0)))):
                with self.assertRaises(RuntimeError):
                    probe.run(dict(plan(0), **delta), Mock())
            load.assert_not_called()
            with self.assertRaises(probe.Skip):
                probe.run(plan(1), Mock())
            self.src.cuDeviceGetAttribute.side_effect = lambda out, *_: write(out, 0)
            with self.assertRaises(probe.Skip) as error:
                probe.run(plan(0), Mock())
            self.assertEqual(error.exception.reason, "unsupported")
        self.src.cuDevicePrimaryCtxRetain.assert_not_called()

    def test_no_driver_and_imex_permission(self):
        for error, reason in ((FileNotFoundError(), "missing_tool"), (PermissionError(), "permission")):
            with patch.object(c, "CDLL", side_effect=error), self.assertRaises(probe.Skip) as caught:
                probe.run(plan(0), Mock())
            self.assertEqual(caught.exception.reason, reason)
        for code, reason in ((800, "permission"), (801, "unsupported")):
            with self.assertRaises(probe.Skip) as caught:
                probe._check(code, Mock(__name__="cuMemImportFromShareableHandle"), ())
            self.assertEqual(caught.exception.reason, reason)
        with self.assertRaises(RuntimeError):
            probe._check(700, Mock(__name__="cuMemcpyDtoD_v2"), ())

    def test_local_cuda_permission_denial_after_initialization(self):
        for name, scope in (("cuDevicePrimaryCtxRetain", "cuda"), ("cuLaunchKernel", "matrix")):
            with self.assertRaises(local.MissingCapability) as error:
                local._check(800, Mock(__name__=name), ())
            self.assertEqual((error.exception.scope, error.exception.reason), (scope, "permission"))
