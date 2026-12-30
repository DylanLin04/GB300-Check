"""Pair selection, real pipe framing, error isolation and evidence. No devices or network."""
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

from gb300 import deploy, pair_transport as wire, pairs, preflight
from tests import test_rack


class Schedule(unittest.TestCase):
    def setUp(self):
        r = self.rack = test_rack.RackRun()
        r.setUp()
        self.addCleanup(r.doCleanups)
        r.use_hosts_only("--run", "02,08", "--trays", "T01,T02")

    def test_adjacent_subset_runs_each_endpoint_once_and_retains_both_logs(self):
        r = self.rack
        r.invoke()
        self.assertEqual(len(r.transfers), 10)
        for i, (a, b) in enumerate(r.transfers):
            self.assertEqual([a["tray"], b["tray"]], ["T01", "T02"])
            if i < 4:
                self.assertEqual(a["peer_uuid"], b["uuid"])
                self.assertEqual(a["uuid"], b["peer_uuid"])
            else:
                self.assertEqual(a["peer_port"], b["rdma_port"])
                self.assertEqual(a["src"], b["dst"])
                self.assertEqual(a["dst"], b["src"])
        for tray in ("T01", "T02"):
            log = (r.folder/"raw"/(tray+".json")).read_text()
            self.assertTrue(all(p[0]["token"] not in log for p in r.transfers))
            evidence = json.loads(log)["functional"]
            self.assertEqual(sum(k.startswith("pair_") for k in evidence), 10)
        self.assertIn("4/36 对", r.stdout)
        self.assertIn("6/54 对", r.stdout)

    def test_never_infer_permission_for_an_unselected_peer(self):
        r = self.rack
        r.use_hosts_only("--run", "02,08", "--trays", "T02,T03")
        r.invoke()
        self.assertFalse(r.transfers)
        rows = [row for row in r.result if row["device"].startswith(("cross_gpu/", "rdma/"))]
        self.assertEqual(len(rows), 20)
        self.assertTrue(all(row["status"] == "SKIP" and "范围" in row["summary"] for row in rows))

    def test_access_denied_is_not_a_silent_pair_skip(self):
        group = [self.rack.inventory(i) for i in (0, 1)]
        ends = [dict(device="GPU0")] * 2
        pairs._record(group, {"T01", "T02"}, pairs.GPU, 0, ends,
                      dict(status="SKIP", note="IMEX 权限不足", skip_reason="permission"))
        for tray in group:
            self.assertEqual(tray["rows"][-1]["status"], "UNKNOWN")
            self.assertEqual(tray["rows"][-1]["details"]["skip_reason"], "permission")

    def test_both_failures_survive_and_only_denied_endpoint_needs_permissions(self):
        group = [self.rack.inventory(i) for i in (0, 1)]
        plans = [dict(tray=tray["tray"], role=i) for i, tray in enumerate(group)]
        result = wire._verdict(plans, [
            dict(plans[0], status="SKIP", note="缺少库", skip_reason="missing_tool"),
            dict(plans[1], status="SKIP", note="无权访问", skip_reason="permission"),
        ])
        pairs._record(group, {"T01", "T02"}, pairs.NET, 0, [dict(device="mlx5_0:1")] * 2, result)
        a, b = (t["rows"][-1] for t in group)
        self.assertEqual(a["details"]["skip_reason"], "missing_tool")
        self.assertEqual(b["details"]["skip_reason"], "permission")
        self.assertEqual(b["status"], "UNKNOWN")
        for row in (a, b):
            self.assertIn("T01 缺少库", row["summary"])
            self.assertIn("T02 无权访问", row["summary"])

    def test_one_failed_matrix_only_excludes_that_pair(self):
        r = self.rack
        r.use_hosts_only("--start", "--trays", "T01,T02")
        r.fault = "math"
        self.assertEqual(r.invoke(), 2)
        self.assertEqual(len(r.transfers), 9)
        self.assertNotIn("GPU1", [a["device"] for a, _ in r.transfers])
        self.assertEqual([x["status"] for x in r.result if x["device"] == "cross_gpu/GPU1"], ["SKIP"]*2)

    def test_link_evidence_and_gate_failures(self):
        r = self.rack
        for fault, count in (("missing_imex", 6), ("missing_hbm", 6), ("duplicate_ip", 9),
                             ("ambiguous", 8), ("busy_one", 10), ("wrong_head", 0)):
            with self.subTest(fault=fault):
                r.fault = fault
                r.invoke()
                self.assertEqual(len(r.transfers), count)
        r.use_hosts_only("--run", "02,08", "--trays", "T03,T04")
        for fault, count in (("busy_one", 0), ("transport", 0), ("link", 9), ("counter", 10),
                             ("bad_port", 9), ("read_error", 0)):
            with self.subTest(fault=fault):
                r.fault = fault
                r.invoke()
                self.assertEqual(len(r.transfers), count)

    def test_ib_without_ip_and_missing_bf3(self):
        r = self.rack
        original = r.inventory
        def ib(i):
            t = original(i)
            for row in t["rows"]:
                if row["section"] == "network" and row["details"].get("role") == "cx8":
                    row["details"].update(link_layer="InfiniBand", interface="", ipv4_cidrs=[])
            if i == 0:
                t["rows"].pop()
                preflight.index_rows(t["rows"])["network", "inventory"]["status"] = "UNKNOWN"
            return t
        r.use_hosts_only("--run", "08", "--trays", "T01,T02")
        with patch.object(r, "inventory", ib):
            r.invoke()
        self.assertEqual(len(r.transfers), 4)
        self.assertTrue(all(not x["src"] and x["link_layer"] == "InfiniBand"
                            for pair in r.transfers for x in pair))

    def test_port_association_uses_addresses_and_refuses_down_link(self):
        l, r = (self.rack.inventory(i) for i in range(2))
        a, b = r["rows"][-6]["details"], r["rows"][-5]["details"]
        a["ipv4_cidrs"], b["ipv4_cidrs"] = b["ipv4_cidrs"], a["ipv4_cidrs"]
        jobs = list(pairs._network(l, r, set(), []))
        self.assertEqual(jobs[0][0][0]["peer_port"], "mlx5_1:1")
        b.update(state="1: DOWN")
        jobs = list(pairs._network(l, r, set(), []))
        self.assertEqual(sum(not reason for _, reason in jobs), 5)
        self.assertEqual(sum(bool(end) for job, _ in jobs for end in job), 12)

    def test_confirmed_errors_continue_uncertain_exit_stops(self):
        r = self.rack
        normal = r.pair
        def mixed(hosts, plans):
            normal(hosts, plans)
            if len(r.transfers) == 1:
                return dict(status="FAIL", note="第 4095 字节错误")
            if len(r.transfers) == 5:
                return dict(status="UNKNOWN", note="失联", uncertain=True)
            return dict(status="SKIP", note="缺少库", skip_reason="missing_tool")
        with patch.object(r, "pair", mixed):
            self.assertEqual(r.invoke(), 2)
        self.assertEqual(len(r.transfers), 5)
        self.assertEqual(sum(row["status"] == "FAIL" for row in r.result), 2)
        self.assertTrue(any("停止后续" in row["summary"] for row in r.result))


# Synthetic helper in isolated Python children, not the CUDA/verbs implementation.
FAKE = """
class Skip(Exception):
    def __init__(self, reason, note):
        self.reason, self.note = reason, note
def run(p, exchange):
    role = p["role"]
    if p.get("missing"):
        raise Skip("missing_tool", "缺少工具")
    exchange(dict(handle="never_record_this"))
    if p.get("fail"):
        raise RuntimeError("内容不符")
    exchange(dict(verified=True))
    if p["mode"] == "rdma_rc":
        exchange(dict(complete=True))
    return dict(p, bytes=4096, verified=True, qpn=10+role, peer_qpn=11-role, gid=str(role),
                peer_gid=str(1-role), wc_status=0, opcode=role*128, handle="never_record_this")
"""


class Framing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        root = base/"gb300"
        root.mkdir()
        (base/"tools").mkdir()
        for file in ("gpu_fabric_once", "rdma_once"):
            (base/"tools"/(file+".py")).write_text(FAKE)
        (root/"power.py").write_text("def _guard_reason(*a): return ''")
        (root/"worker.py").write_text("from types import SimpleNamespace\ndef Context(*a, **k): return SimpleNamespace(allow_sudo=False)")
        boot = base/"id"
        boot.write_text("current")
        original = (deploy.ROOT/"pair_worker.py").read_text()
        (root/"pair_worker.py").write_text(original.replace('"/proc/sys/kernel/random/boot_id"', repr(str(boot))))
        for mock in (patch.object(deploy, "ROOT", root),
                     patch.object(deploy, "ssh_command", lambda host, cmd: [sys.executable, *shlex.split(cmd)[5:]])):
            mock.start()
            self.addCleanup(mock.stop)

    def plans(self, mode):
        return [dict(mode=mode, tray="T0"+str(i+1), role=i, boot="current", peer_tray="T0"+str(2-i),
                     token="fake-token", uuid=str(i), peer_uuid=str(1-i), uuids=[],
                     rdma_port="mlx5_0:1", peer_port="mlx5_0:1", pci="0000:01:00.0", link_layer="InfiniBand")
                for i in (0, 1)]

    def test_secret_frame_is_separate_from_plan_handshake_and_output(self):
        for name in ("cuda_fabric", "rdma_rc"):
            plans = self.plans(name)
            if name == "rdma_rc":
                for item in plans:
                    item["link_layer"] = "Ethernet"
            secret = b"test-token-with-spaces '"
            source, frame = wire._payload(plans[0], secret).split(b"\n", 1)
            self.assertNotIn(secret, source)
            self.assertEqual(frame, secret + b"\n")
            result = wire.transfer(["one", "two"], plans, credentials={"one": secret})
            self.assertEqual(result["status"], "PASS")
            self.assertNotIn(secret, json.dumps([plans, result]).encode())

    def test_relay_and_redaction(self):
        for name in ("cuda_fabric", "rdma_rc"):
            result = wire.transfer(["one", "two"], self.plans(name))
            self.assertEqual(result["status"], "PASS", result)
            self.assertNotIn("never_record_this", json.dumps(result))
            self.assertNotIn("fake-token", json.dumps(result))

    def test_mismatched_boot_missing_software_and_transfer_error_abort_peer(self):
        for key, expected in (("boot", "SKIP"), ("missing", "SKIP"), ("fail", "FAIL")):
            plans = self.plans("rdma_rc")
            plans[1][key] = "different"
            result = wire.transfer(["one", "two"], plans)
            self.assertEqual(result["status"], expected, result)
            self.assertFalse(result.get("uncertain"))

    def test_malformed_endpoint_evidence_cannot_pass(self):
        plans = self.plans("rdma_rc")
        results = [dict(tray=p["tray"], role=i, status="PASS",
                        data=dict(p, verified=True, bytes=4096, qpn=i+2, peer_qpn=3-i, gid=str(i),
                                  peer_gid=str(1-i), wc_status=0, opcode=128*i)) for i, p in enumerate(plans)]
        self.assertEqual(wire._verdict(plans, results)["status"], "PASS")
        with self.assertRaises(ValueError):
            wire._verdict(plans, results[:1])
        with patch.dict(results[0], role=False), self.assertRaises(ValueError):
            wire._verdict(plans, results)
        for key, value in (("bytes", 4096.0), ("wc_status", False), ("opcode", False), ("qpn", 2.0),
                           ("peer_qpn", 3.0)):
            with self.subTest(key=key), patch.dict(results[0]["data"], {key: value}), self.assertRaises(ValueError):
                wire._verdict(plans, results)
        for key in ("peer_gid", "bytes", "verified", "wc_status", "opcode", "peer_qpn", "rdma_port", "mode"):
            with self.subTest(key=key), patch.dict(results[0]["data"], {key: None}), self.assertRaises(ValueError):
                wire._verdict(plans, results)

    def test_timeout_bounded(self):
        with patch.object(wire.select, "select", side_effect=TimeoutError):
            result = wire.transfer(["one", "two"], self.plans("rdma_rc"))
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertFalse(result["uncertain"])
