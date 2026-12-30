"""Offline end-to-end rack runs. All commands, boot IDs and transport are synthetic."""
from contextlib import redirect_stderr, redirect_stdout
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from gb300 import acceptance as app
from gb300 import power as gate, session
from gb300.worker import Context
from tests import test_management


def boot(index):
    return str(UUID(int=index + 1))


def cards(index):
    return [f"GPU-{UUID(int=4 * index + i + 1)}" for i in range(4)]


class RackRun(unittest.TestCase):
    def setUp(self):
        fixture = test_management.Snapshot()
        fixture.setUp()
        self.hosts, self.site, self.snapshot = fixture.hosts, fixture.base, fixture.doc
        for bmc in self.snapshot["bmc"]:
            bmc["power_state"] = "ON"
        self.site["network"] = [
            dict(kind="rdma" if i < 4 else "tcp", interface=f"net{i}",
                 addresses=[f"10.10.{i}.{n}" for n in range(1, 19)])
            for i in range(6)]
        self.snapshot["captured_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        self.fault = ""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.args = ["--rack", "--powered-safe", "--site", str(self.root / "site.json"),
                     "--snapshot", str(self.root / "snapshot.json"), "--hosts", str(self.root / "hosts")]
        self.flags = ["--functional", "--attended"]

    def inventory(self, i):
        ctx = Context(f"T{i+1:02d}", self.hosts[i], self.hosts)
        if (i == 17 and self.fault == "offline") or (i == 0 and self.fault == "first_offline"):
            ctx.add("host", "transport", "UNKNOWN", "模拟失联")
            return ctx.finish()

        def add(section, device, status="PASS", **kwargs):
            ctx.add(section, device, status, "模拟记录", kwargs)

        issue = self.fault if i == 17 else ""
        add("host", "boot_id", boot=boot(0 if issue == "duplicate" else i))
        add("host", "system", serial=f"tray{i}", firmware="1.0", model="GB300")
        add("software", "OS", kernel="test", page_size=65536)
        add("bmc", "controller", firmware="1.0")
        add("bmc", "SDR", "FAIL" if issue == "alarm" else "PASS")
        add("cpu", "Grace", model="Grace")
        add("cpu", "online", online_ids=list(range(144)))
        add("cpu", "temperature", temperature_c=75 if issue == "hot" else 44)
        add("memory", "RAM", memory_gib=900)
        for socket in range(2):
            add("cpu", f"CPU{socket}", model="Grace")
            add("memory", f"NUMA{socket}", memory_gib=450)
        add("gpu", "GPU清单", count=4)
        if i == 1 and self.fault == "missing_imex":
            ctx.add("fabric", "IMEX", "SKIP", "缺少 nvidia-imex-ctl",
                    dict(skip_reason="missing_tool", skip_note="缺少 nvidia-imex-ctl"))
        else:
            add("fabric", "IMEX", "UNKNOWN" if issue == "bad_imex" else "PASS")
        add("fabric", "拓扑")
        for j, uid in enumerate(cards(0 if issue == "uuid" else i)):
            add("gpu", f"GPU{j}", uuid=uid, model="GB300", serial=f"gpu{i}-{j}",
                temperature_c=38, hbm_temperature_c=44, power_w=120,
                driver="590" if issue == "driver" else "580", vbios="1.0")
            add("fabric", f"GPU{j}", cluster_uuid=str(UUID(int=999)), clique_id="1" if issue == "domain" else "0")
            add("nvlink", f"GPU{j}", active_links=18)
        add("disk", "inventory")
        for j in range(3):
            add("disk", f"nvme{j}", model="disk", namespace=f"nvme{j}n1", serial=f"disk{i}-{j}", firmware="1.0")
        add("network", "inventory")
        for j in range(6):
            add("network", f"mlx5_{j}:1", interface=f"net{j}", role="cx8" if j < 4 else "bf3",
                serial=f"cx{i}-{j}" if j < 4 else f"bf3{i+1}", firmware="1.0")
        return ctx.finish()

    def fetch(self, i, hosts, local=False, active=None):
        self.assertEqual(hosts, self.hosts)
        self.assertFalse(local)
        if active is None:
            self.reads.append(i)
            return self.inventory(i)
        self.assertCountEqual(self.reads, range(18))
        self.assertTrue(active["authorized"])
        self.assertEqual(active["boot"], boot(i))
        self.assertEqual(active["uuids"], cards(i))
        self.assertEqual(len(active["facts"]["disks"]), 3)
        self.assertEqual(len(active["facts"]["ports"]), 6)
        self.assertEqual(len(active["peers"]), 6)
        self.assertEqual(active["peers"]["net0"]["dst"], f"10.10.0.{(i ^ 1)+1}")
        self.active.append(i)
        ctx = Context(f"T{i+1:02d}", hosts[i], hosts)
        return gate.run(ctx, SimpleNamespace(run=self.simulate_host), "", active)

    @staticmethod
    def simulate_host(facts, peers, modules):
        names = [f"cpu/core{j}" for j in range(144)] + ["memory/node0", "memory/node1"]
        names.extend("nvme/" + d["device"] for d in facts["disks"])
        names.extend("icmp/" + iface for iface in peers)
        return [dict(item=name, status="PASS", detail="模拟记录") for name in names]

    def gpu(self, ctx, source, mode, ids, key):
        self.actions.append((ctx.tray, mode, ids))
        ctx.raw[key] = {"simulated": True}
        if self.fault == "math" and key == "once_GPU1":
            return "FAIL", "计算错误", {}
        if self.fault == "missing_library" and mode == "nccl" and ctx.tray == "T02":
            return "SKIP", "缺少 libnccl.so.2，不支持此项", dict(unavailable="nccl", skip_reason="missing_tool")
        return "PASS", "模拟结果", {}

    def invoke(self, active=True, blocked=False):
        self.reads, self.active, self.actions = [], [], []
        (self.root / "hosts").write_text("\n".join(self.hosts))
        (self.root / "site.json").write_text(json.dumps(self.site))
        (self.root / "snapshot.json").write_text(json.dumps(self.snapshot))
        out = self.root / ("output-" + str(len(list(self.root.glob("output-*")))))
        args = app.parse(self.args + (self.flags if active else []) + ["--output", str(out)])

        def read(ctx, path):
            self.assertEqual(path, "/proc/sys/kernel/random/boot_id")
            if ctx.tray == "RACK":
                return boot(1 if self.fault == "wrong_head" else 0)
            return boot(int(ctx.tray[1:]) - 1)

        def command(ctx, key, argv, seconds=4):
            self.assertEqual(argv[0], "nvidia-smi")
            ctx.raw[key] = {"simulated": True}
            if key.endswith("_busy"):
                return 0, "GPU-active" if self.fault == "busy" else ""
            if key.endswith("_hbm"):
                ids = cards(int(ctx.tray[1:]) - 1)
                if self.fault == "unrelated":
                    ids[0] = "GPU-another"
                value = "75 C" if self.fault == "hbm" else "45 C"
                readings = [f"<gpu><uuid>{uid}</uuid><temperature><memory_temp>{value}</memory_temp></temperature></gpu>"
                            for uid in ids]
                return 0, "<root>" + "".join(readings) + "</root>"
            temp = 71 if self.fault == "trip" and ctx.tray == "T03" and key == "gate_GPU1" else 42
            return 0, "\n".join(f"{j},{uid},{temp},0" for j, uid in enumerate(cards(int(ctx.tray[1:])-1)))

        with patch.object(app.sys, "platform", "linux"), patch.object(app.deploy, "fetch", self.fetch), \
             patch.object(Context, "read", read), patch.object(Context, "cmd", command), \
             patch.object(gate, "tiny_once", self.gpu), patch("subprocess.Popen", side_effect=AssertionError("设备操作")), \
             redirect_stdout(io.StringIO()):
            rc = app.collect(args)
        folder, = out.glob("session_*")
        doc = json.loads((folder / "run_data.json").read_text(encoding="utf-8"))
        self.assertCountEqual(self.reads, [] if blocked else range(18))
        self.assertEqual(len(list((folder / "raw").glob("*.json"))), 1 if blocked else 19)
        self.assertTrue(list(folder.glob("GB300_NVL72_软硬件配置与版本清册_*.csv")))
        self.result = doc["rows"]
        self.folder = folder
        return rc

    def test_flags_and_read_only(self):
        for args in (self.args[2:] + ["--rack"], self.args + self.flags[:1], self.args + self.flags[1:]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                app.parse(args)
        self.assertEqual(self.invoke(False), 1)
        self.assertFalse(self.active)
        self.assertFalse(self.actions)
        self.assertEqual(session.replay(self.folder), "INCOMPLETE")

    def test_one_pass_and_evidence(self):
        rc = self.invoke()
        self.assertEqual(rc, 0, [r for r in self.result if r["status"] != "PASS"][:3])
        self.assertEqual(self.active, list(range(18)))
        expected = []
        for i in range(18):
            tray = f"T{i+1:02d}"
            expected.extend((tray, "matrix", [uid]) for uid in cards(i))
            expected.append((tray, "nccl", cards(i)))
        self.assertEqual(self.actions, expected)
        self.assertEqual(session.replay(self.folder), "PASS")
        raw = self.folder / "raw" / "T18.json"
        self.assertIn("once_NCCL", json.loads(raw.read_text())["functional"])
        raw.write_text("{}")
        with self.assertRaises(ValueError):
            session.replay(self.folder)

    def test_faults_before_active_phase(self):
        for fault, expected in (("offline", 1), ("first_offline", 1), ("bad_imex", 1),
                                ("duplicate", 2), ("uuid", 2), ("domain", 2),
                                ("driver", 2), ("wrong_head", 2), ("hot", 1), ("alarm", 2)):
            with self.subTest(fault=fault):
                self.fault = fault
                self.assertEqual(self.invoke(), expected)
                self.assertFalse(self.active)
                self.assertFalse(self.actions)

    def test_localized_skips_continue_and_survive_replay(self):
        for fault in ("missing_imex", "missing_library"):
            with self.subTest(fault=fault):
                self.fault = fault
                self.assertEqual(self.invoke(), 1)
                self.assertEqual(self.active, list(range(18)))
                self.assertEqual(self.actions[-1], ("T18", "nccl", cards(17)))
                self.assertIn(("T02", "matrix", [cards(1)[3]]), self.actions)
                if fault == "missing_imex":
                    self.assertNotIn(("T02", "nccl", cards(1)), self.actions)
                skipped = [r for r in self.result if r["device"] == "NCCL" and r["status"] == "SKIP"]
                self.assertEqual([r["tray"] for r in skipped], ["T02"])
                self.assertEqual(skipped[0]["details"]["skip_reason"], "missing_tool")
                self.assertFalse(any(r["device"] == "stop" for r in self.result))
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(session.replay(self.folder, True), "INCOMPLETE")
                report = next(self.folder.glob("*总结报告*.md")).read_text()
                self.assertIn("缺少工具", report)
                self.assertTrue(session.delivery_path(self.folder).is_file())

    def test_interlock_and_snapshot_age(self):
        for extra, expected in ((dict(operation_permitted=False), 1), (dict(operation_permitted=None), 1),
                                (dict(interlocks_ok=False), 2), (dict(rack_w=-1), 2)):
            with self.subTest(extra=extra), patch.dict(self.snapshot, extra):
                self.assertEqual(self.invoke(blocked=True), expected)
                self.assertEqual(self.invoke(active=False, blocked=True), expected)
                self.assertFalse(self.active)
        for seconds in (-400, 400):
            self.snapshot["captured_at"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)).isoformat()
            self.assertEqual(self.invoke(), 1)
            self.assertFalse(self.active)

    def test_bmc_must_cover_all_hosts(self):
        rows = self.snapshot["bmc"]
        for bmc in (None, [], rows[:-1], [*rows[:-1], rows[0]], [*rows[:-1], dict(rows[-1], power_state="OFF")]):
            with self.subTest(count=len(bmc or [])), patch.dict(self.snapshot):
                if bmc is None:
                    del self.snapshot["bmc"]
                else:
                    self.snapshot["bmc"] = bmc
                self.assertNotEqual(self.invoke(blocked=bool(bmc and (len(bmc) != 18 or bmc[0] == bmc[-1]))), 0)
                self.assertFalse(self.active)

    def test_guard_before_any_operation(self):
        for fault in ("busy", "hbm", "unrelated"):
            with self.subTest(fault=fault):
                self.fault = fault
                self.assertEqual(self.invoke(), 1)
                self.assertEqual(self.active, [0])
                self.assertFalse(self.actions)
                self.assertFalse(any("cpu/core" in r["device"] for r in self.result))

    def test_stop_during_active_phase(self):
        self.fault = "trip"
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.active, [0, 1, 2])
        self.assertEqual(len(self.actions), 11)
        self.assertEqual(self.actions[-1], ("T03", "matrix", [cards(2)[0]]))
        self.assertTrue(any(r["device"] == "stop" and r["tray"] == "T03" for r in self.result))
        self.fault = "math"
        self.assertEqual(self.invoke(), 2)
        self.assertEqual(self.active, [0])
        self.assertEqual(len(self.actions), 2)
