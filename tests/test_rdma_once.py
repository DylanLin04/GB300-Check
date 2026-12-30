"""Exercise both RC endpoints without pyverbs, RDMA devices, SSH, or real packets."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
import ipaddress
import json
from pathlib import Path
from queue import Queue
import socket
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch

from tools import rdma_once as rd


E = Obj(IBV_LINK_LAYER_INFINIBAND=1, IBV_LINK_LAYER_ETHERNET=2, IBV_PORT_ACTIVE=4,
        IBV_GID_TYPE_ROCE_V2=2, IBV_QPT_RC=2, IBV_ACCESS_LOCAL_WRITE=1, IBV_MTU_1024=3,
        IBV_WC_SUCCESS=0, IBV_WC_SEND=0, IBV_WC_RECV=128, IBV_WR_SEND=2, IBV_SEND_SIGNALED=2)


def plan(role, ib):
    return dict(role=role, token="a0" * 16, pci=f"0000:1{role}:00.0",
                rdma_port=f"mlx5_{role}:1", peer_port=f"mlx5_{1-role}:1",
                link_layer="InfiniBand" if ib else "Ethernet", interface="" if ib else f"net{role}",
                src="" if ib else f"10.0.0.{role+1}", dst="" if ib else f"10.0.0.{2-role}")


class VerbsError(Exception):
    pass


class Fabric:
    def __init__(self):
        self.rx = None
        self.ops = []
        self.cqs = [Queue(), Queue()]
        self.attrs = {}
        self.gids = {}

    def context(self, name):
        slot = int(name.split("_")[1])
        state = 4
        gid = ipaddress.IPv6Address(f"::ffff:10.0.0.{1+slot}").exploded
        match = Obj(gid_index=3, port_num=1, gid_type=2, ndev_ifindex=slot+10, gid_str=lambda: gid)
        v1 = Obj(**dict(vars(match), gid_index=2, gid_type=1))
        self.gids[slot] = [v1, match]
        return nullcontext(Obj(
            slot=slot,
            query_port=lambda port: Obj(state=state, link_layer=1 if self.ib else 2,
                                        active_mtu=5-slot, lid=0x51+slot),
            query_pkey=lambda port, index: socket.htons(0x8012),
            query_gid=lambda port, index: f"fe80::{slot+1}",
            query_gid_table=lambda n: self.gids[slot]))

    def cq(self, ctx, size):
        def poll(n):
            q = self.cqs[ctx.slot]
            return (0, []) if q.empty() else (1, [q.get_nowait()])
        return nullcontext(Obj(poll=poll))

    def qp(self, pd, init):
        slot = pd.slot
        assert init.qp_type == E.IBV_QPT_RC and init.scq is init.rcq
        assert init.cap.max_recv_wr == init.cap.max_send_wr == 1

        def post_recv(wr):
            assert slot == 1 and wr.wr_id == wr.num_sge == 1
            self.ops.append("recv")
            self.rx = wr.sg[0].addr

        def post_send(wr):
            assert slot == 0 and wr.wr_id == wr.num_sge == 1
            assert wr.opcode == E.IBV_WR_SEND and wr.send_flags == E.IBV_SEND_SIGNALED
            self.ops.append("send")
            self.rx[:] = wr.sg[0].addr
            for role, opcode in enumerate([0, 128]):
                self.cqs[role].put(Obj(wr_id=1, status=0, qp_num=30+role, opcode=opcode,
                                       byte_len=0 if role == 0 else 4096))

        return nullcontext(Obj(qp_num=30+slot, post_send=post_send, post_recv=post_recv,
                               to_rts=lambda attr: self.attrs.update({slot: attr})))

    @staticmethod
    def mr(pd, size, flags):
        assert size == 4096 and flags == E.IBV_ACCESS_LOCAL_WRITE
        buf = bytearray(size)
        return nullcontext(Obj(buf=buf, lkey=20, write=lambda data, n: buf.__setitem__(slice(n), data),
                               read=lambda n, offset: bytes(buf[offset:offset+n])))

    def bindings(self):
        return Obj(e=E, Context=self.context, CQ=self.cq, PD=nullcontext, QP=self.qp, MR=self.mr,
                   QPInitAttr=Obj, QPCap=Obj, QPAttr=Obj, AHAttr=Obj, GlobalRoute=Obj, GID=str,
                   SGE=lambda ptr, size, key: Obj(addr=ptr), SendWR=Obj, RecvWR=Obj, PyverbsError=VerbsError)


class TestRdmaOnce(unittest.TestCase):
    def setUp(self):
        self.fabric = Fabric()
        self.fabric.ib = True
        self.v = self.fabric.bindings()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(rd, "_verbs", return_value=self.v))
        self.check_pci = self.stack.enter_context(patch.object(rd, "_check_pci"))
        self.stack.enter_context(patch.object(rd.socket, "if_nametoindex", side_effect=lambda n: 10+int(n[-1])))
        self.ip = self.stack.enter_context(patch.object(rd.subprocess, "run", side_effect=self.route))

    @staticmethod
    def route(argv, **kwargs):
        assert argv[:4] == ["ip", "-j", "route", "get"]
        return Obj(returncode=0, stdout=json.dumps([dict(dev="net"+str(int(argv[-1][-1])-1))]))

    def exchange_pair(self, ib):
        self.fabric.ib = ib
        messages = [Queue(), Queue()]
        control = [[], []]

        def endpoint(role):
            def exchange(record):
                raw = json.dumps(record)
                self.assertLess(len(raw), 400)
                control[role].append(record.get("stage"))
                messages[role].put(raw)
                return json.loads(messages[1-role].get(timeout=2))
            return rd.run(plan(role, ib), exchange)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(endpoint, (0, 1)))
        self.assertEqual(control, [[None, "ready", "verified"]] * 2)
        self.assertEqual(self.fabric.ops, ["recv", "send"])
        for role, result in enumerate(results):
            self.assertEqual(result["mode"], "rdma_rc")
            self.assertEqual(result["transport"], "InfiniBand" if ib else "RoCEv2")
            self.assertEqual(result["gid_index"], 0 if ib else 3)
            self.assertEqual(result["peer_gid"], results[1-role]["gid"])
            self.assertEqual(result["opcode"], 128 * role)
            self.assertEqual(result["bytes"], 4096)
            self.assertTrue(result["verified"])
            a = self.fabric.attrs[role]
            self.assertEqual((a.dest_qp_num, a.rq_psn), (30+1-role, self.fabric.attrs[1-role].sq_psn))
            self.assertEqual((a.retry_cnt, a.rnr_retry, a.qp_access_flags), (0, 0, 0))
            self.assertEqual(a.ah_attr.is_global, 1)
            self.assertEqual(a.ah_attr.gr.dgid, result["peer_gid"])
            self.assertEqual(a.ah_attr.dlid, result["peer_lid"])

    def test_native_ib_without_netdev(self):
        self.exchange_pair(True)
        self.ip.assert_not_called()

    def test_roce_v2_uses_correct_port_gid_ip_and_provider(self):
        self.exchange_pair(False)
        self.assertEqual(self.ip.call_count, 2)

    def test_no_roce_without_direct_unambiguous_mapping(self):
        self.fabric.ib = False
        with self.v.Context(name="mlx5_0") as ctx:
            self.fabric.gids[0][1].ndev_ifindex = 20
            with self.assertRaisesRegex(rd.Skip, "GID"):
                rd._endpoint(self.v, ctx, 1, plan(0, False))
            self.fabric.gids[0][1].ndev_ifindex = 10
            self.fabric.gids[0].append(self.fabric.gids[0][1])
            with self.assertRaisesRegex(rd.Skip, "GID"):
                rd._endpoint(self.v, ctx, 1, plan(0, False))
            self.ip.side_effect = None
            self.ip.return_value = Obj(returncode=0, stdout='[{"dev":"net0","gateway":"10.0.0.254"}]')
            with self.assertRaisesRegex(rd.Skip, "直连"):
                rd._endpoint(self.v, ctx, 1, plan(0, False))

    def test_no_packet_on_peer_mismatch(self):
        with self.v.Context(name="mlx5_1") as ctx:
            peer = dict(rd._endpoint(self.v, ctx, 1, plan(1, True)), qpn=31)
        for bad in (dict(rdma_port="mlx5_0:1"), dict(qpn=1), dict(pkey=0x8013), dict(lid=0x51),
                    dict(gid=ipaddress.IPv6Address("fc00::1").exploded), dict(role=0),
                    dict(link_layer="Ethernet"), dict(mtu=0), dict(psn=-1)):
            with self.subTest(bad=bad), self.assertRaises(rd.Skip):
                rd.run(plan(0, True), lambda meta, bad=bad: dict(peer, **bad))
        with self.assertRaisesRegex(RuntimeError, "ready"):
            rd.run(plan(0, True), Mock(side_effect=[peer, {}]))
        self.assertEqual(self.fabric.ops, [])

    def test_short_bad_or_missing_completion_is_not_success(self):
        wc = dict(wr_id=1, qp_num=31, status=0, opcode=128, byte_len=4096, vendor_err=0)
        for bad in (dict(status=3), dict(qp_num=33), dict(wr_id=2), dict(opcode=0), dict(byte_len=4095)):
            cq = Obj(poll=lambda n, bad=bad: (1, [Obj(**dict(wc, **bad))]))
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                rd._completion(self.v, cq, 31, True)
        with patch.object(rd.time, "monotonic", side_effect=[0, 0.01, 2.01]), \
                patch.object(rd.time, "sleep"), self.assertRaisesRegex(RuntimeError, "超时"):
            rd._completion(self.v, Obj(poll=lambda n: (0, [])), 31, True)

    def test_corrupt_payload_never_acknowledged(self):
        with self.v.Context(name="mlx5_0") as ctx:
            peer = dict(rd._endpoint(self.v, ctx, 1, plan(0, True)), qpn=30)
        def exchange(meta):
            if meta.get("stage") == "ready":
                self.fabric.rx[:] = rd.hashlib.shake_128(bytes.fromhex("a0" * 16)).digest(4096)
                self.fabric.rx[-1] ^= 1
                self.fabric.cqs[1].put(Obj(wr_id=1, status=0, qp_num=31, opcode=128, byte_len=4096))
                return dict(stage="ready", role=0, qpn=30, dest=31)
            self.assertNotIn("stage", meta)
            return peer
        with self.assertRaisesRegex(RuntimeError, "内容不符"):
            rd.run(plan(1, True), exchange)

    def test_permissions_unsupported_and_bad_plans(self):
        for code, reason in ((-rd.errno.EACCES, "permission"), (-rd.errno.ENOSYS, "unsupported")):
            self.check_pci.side_effect = VerbsError("query_gid_table")
            self.check_pci.side_effect.error_code = code
            with self.assertRaises(rd.Skip) as got:
                rd.run(plan(0, False), Mock())
            self.assertEqual(got.exception.reason, reason)
        self.check_pci.side_effect = VerbsError("unspecified")
        self.check_pci.side_effect.error_code = -1
        with self.assertRaises(RuntimeError):
            rd.run(plan(0, False), Mock())
        for err, reason in ((PermissionError(13, "test"), "permission"),
                            (OSError(rd.errno.EOPNOTSUPP, "test"), "unsupported"),
                            (OSError(rd.errno.ENOMEM, "test"), "prerequisite")):
            self.check_pci.side_effect = err
            with self.assertRaises(rd.Skip) as got:
                rd.run(plan(0, True), Mock())
            self.assertEqual(got.exception.reason, reason)
        self.check_pci.reset_mock()
        for bad in (dict(token="bad"), dict(role=2), dict(rdma_port="../dev:1"),
                    dict(peer_port="mlx5_9:256"), dict(link_layer="other")):
            with self.assertRaises(rd.Skip):
                rd.run(dict(plan(0, True), **bad), Mock())
        self.check_pci.assert_not_called()


class TestBindings(unittest.TestCase):
    def test_pyverbs_import_permission_denied(self):
        with patch("builtins.__import__", side_effect=PermissionError()), self.assertRaises(rd.Skip) as got:
            rd._verbs()
        self.assertEqual(got.exception.reason, "permission")

    def test_absent_pyverbs(self):
        with patch.dict("sys.modules", {"pyverbs": None}), self.assertRaises(rd.Skip) as got:
            rd._verbs()
        self.assertEqual(got.exception.reason, "missing_tool")

    def test_pci_recheck_handles_auxiliary_device(self):
        device = Path("/sys/devices/pci0000:00/0000:61:00.0/mlx5_core.rdma.0")
        with patch.object(Path, "resolve", return_value=device):
            rd._check_pci("mlx5_0", "0000:61:00.0")
            with self.assertRaises(rd.Skip):
                rd._check_pci("mlx5_0", "0000:60:00.0")


class RouteAccess(unittest.TestCase):
    def test_denied_route_check_uses_fixed_read_only_command(self):
        refused = Obj(returncode=1, stderr=b"Cannot open netlink socket: Operation not permitted")
        reply = Obj(returncode=0, stderr=b"", stdout=b'[{"dev":"net0"}]')
        with patch.object(rd.subprocess, "run", return_value=refused), \
                patch.object(rd, "route_sudo", return_value=reply) as sudo, \
                patch.object(rd.socket, "if_nametoindex", return_value=7):
            self.assertEqual(rd._roce_route(plan(0, False))[0], 7)
            self.assertEqual(sudo.call_args.args[0], ["/usr/bin/ip", "-j", "route", "get", "10.0.0.2",
                                                     "from", "10.0.0.1"])
            self.assertLessEqual(sudo.call_args.args[1], 2)
            sudo.return_value = Obj(returncode=1, stderr=b"sudo: a password is required")
            with self.assertRaises(rd.Skip) as error:
                rd._roce_route(plan(0, False))
            self.assertEqual(error.exception.reason, "permission")
