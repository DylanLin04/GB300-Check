"""Offline end-to-end rack runs. All commands, boot IDs and transport are synthetic."""
from contextlib import redirect_stderr, redirect_stdout
import csv
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from gb300 import acceptance as app, pair_transport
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
        self.automatic = False
        self.after_tray = None
        self.exclude = set()
        self.scoped = False
        self.split_export = False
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
        if self.fault == "read_error" and i == 2:
            raise RuntimeError("模拟独立只读进程异常")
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
        if i == 1 and self.fault == "imex_query":
            ctx.add("fabric", "IMEX", "UNKNOWN", "IMEX 查询退出码 1", dict(query_failed=True))
        elif i == 1 and self.fault == "missing_imex":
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
        if i == 2 and self.fault in ("topo", "counter", "link"):
            by = app.preflight.index_rows(ctx.rows)
            if self.fault == "topo":
                by["fabric", "拓扑"].update(status="SKIP", summary="不支持拓扑查询")
            else:
                link = by["nvlink", "GPU0"]
                link.update(status="UNKNOWN", summary="缺少链路计数")
                if self.fault == "link":
                    link["details"]["active_links"] = 17
        if issue == "disk_temperature":
            ctx.rows[-1].update(status="FAIL", summary="SMART 温度告警")
            ctx.rows[-1]["details"]["critical_warning"] = 3
        add("network", "inventory", "FAIL" if issue == "ports" else "PASS")
        for j in range(6):
            add("network", f"mlx5_{j}:1", interface=f"net{j}", role="cx8" if j < 4 else "bf3",
                serial=f"cx{i}-{j}" if j < 4 else f"bf3{i+1}", firmware="1.0",
                state="4: ACTIVE", physical_state="5: LinkUp", link_layer="Ethernet",
                pci=f"0000:2{j}:00.0", interface_pci=f"0000:2{j}:00.0",
                ipv4_cidrs=[f"10.10.{j}.{i+1}/24"])
        if self.fault == "duplicate_ip" and i == 2:
            ctx.rows[-6]["details"]["ipv4_cidrs"] = ["10.10.0.2/24"]
        if self.fault == "missing_hbm" and i == 1:
            app.preflight.index_rows(ctx.rows)["gpu", "GPU1"]["details"]["hbm_temperature_c"] = None
        if self.fault == "missing_cpu_temp" and i == 1:
            app.preflight.index_rows(ctx.rows)["cpu", "temperature"].update(status="UNKNOWN", details={})
        if self.fault == "ambiguous" and i == 0:
            ctx.rows[-5]["details"]["ipv4_cidrs"] = ["10.10.0.38/24"]
        if self.fault == "missing_smi" and i == 1:
            ctx.rows = [r for r in ctx.rows if r["section"] not in ("gpu", "nvlink", "fabric")]
            add("gpu", "GPU清单", "SKIP", skip_reason="missing_tool", skip_note="缺少 nvidia-smi")
        if i == 2 and self.fault in ("bad_disk", "bad_controller", "bad_port", "no_lscpu"):
            by = app.preflight.index_rows(ctx.rows)
            if self.fault == "bad_disk":
                by["disk", "nvme1"].update(status="UNKNOWN", summary="nvme 查询超时")
            if self.fault == "bad_controller":
                by["disk", "inventory"].update(status="SKIP", summary="缺少 lsblk")
                by["disk", "nvme0"]["details"]["serial"] = ""
            if self.fault == "bad_port":
                by["network", "mlx5_1:1"].update(status="FAIL", summary="物理链路异常")
            if self.fault == "no_lscpu":
                by["cpu", "online"].update(status="SKIP", summary="缺少 lscpu", details={})
        return ctx.finish()

    def fetch(self, i, hosts, local=False, active=None, **opts):
        self.assertEqual(hosts, self.hosts)
        self.assertFalse(local)
        if active is None:
            self.reads.append(i)
            self.options[i] = opts
            return self.inventory(i)
        self.assertCountEqual(self.reads, set(range(18)) - self.exclude)
        self.assertTrue(active["authorized"])
        self.assertEqual(active["boot"], boot(i))
        if self.fault == "missing_smi" and i == 1:
            self.assertNotIn("01_gpu", active["modules"])
            self.assertNotIn("02_comm_nvlink", active["modules"])
        else:
            self.assertEqual(active["uuids"], cards(i))
        self.assertEqual(len(active["facts"]["disks"]), 3)
        self.assertEqual(len(active["facts"]["ports"]), 6)
        if not self.automatic and not self.scoped and self.fault not in ("ports", "bad_port") and "08_network" in active["modules"]:
            self.assertEqual(len(active["peers"]), 6)
            self.assertEqual(active["peers"]["net0"]["dst"], f"10.10.0.{(i ^ 1)+1}")
        self.plans[i] = active
        self.active.append(i)
        ctx = Context(f"T{i+1:02d}", hosts[i], hosts)
        if i == 2 and self.fault == "transport":
            ctx.add("function", "transport", "UNKNOWN", "模拟主动 SSH 超时")
            return ctx.finish()
        result = gate.run(ctx, SimpleNamespace(run=self.simulate_host), "", active)
        if self.after_tray:
            self.after_tray(i, self.root / "snapshot.json")
        return result

    def simulate_host(self, facts, peers, modules):
        names = []
        if "05_cpu" in modules:
            names.extend(f"cpu/core{j}" for j in range(144))
        if "06_memory" in modules:
            names.extend(["memory/node0", "memory/node1"])
        rows = [dict(item=name, status="PASS", detail="模拟记录") for name in names]
        for module, kind, prefix, key in (("07_storage", "disks", "nvme/", "device"),
                                          ("08_network", "ports", "icmp/", "interface")):
            if module not in modules:
                continue
            for dev in facts[kind]:
                reason = dev.get("skip_note")
                if kind == "ports" and dev[key] not in peers:
                    reason = reason or "没有可用对端"
                rows.append(dict(item=prefix+dev[key], status="SKIP" if reason else "PASS",
                                 detail=reason or "模拟记录"))
        if self.fault == "host_error" and self.active[-1] == 2:
            rows[-1].update(status="UNKNOWN", detail="ping 执行异常，退出码 2")
        return rows

    def gpu(self, ctx, source, mode, ids, key):
        self.actions.append((ctx.tray, mode, ids))
        ctx.raw[key] = {"simulated": True}
        if self.fault == "math" and key == "once_GPU1" and ctx.tray == "T01":
            return "FAIL", "计算错误", {}
        if self.fault == "missing_library" and mode == "nccl" and ctx.tray == "T02":
            return "SKIP", "缺少 libnccl.so.2，不支持此项", dict(unavailable="nccl", skip_reason="missing_tool")
        return "PASS", "模拟结果", {}

    def pair(self, hosts, plans):
        self.transfers.append(plans)
        self.assertNotEqual(*hosts)
        self.assertEqual([p["role"] for p in plans], [0, 1])
        self.assertEqual(plans[0]["token"], plans[1]["token"])
        return dict(status="PASS", note="模拟两端完成 4096 字节验证", endpoints=[{}, {}])

    def invoke(self, active=True, blocked=False):
        self.transfers = []
        self.reads, self.active, self.actions = [], [], []
        self.options, self.plans = {}, {}
        (self.root / "hosts").write_text("\n".join(self.hosts))
        if not self.automatic:
            (self.root / "site.json").write_text(json.dumps(self.site))
        if self.automatic:
            self.assertFalse((self.root / "snapshot.json").exists() or (self.root / "site.json").exists())
        elif self.split_export:
            data = dict(self.snapshot)
            folder = self.root / "snapshot.json"
            folder.mkdir(exist_ok=True)
            for role in app.management.ROLES:
                (folder / (role + ".json")).write_text(json.dumps({
                    "rack_id": data["rack_id"], "captured_at": data["captured_at"], role: data.pop(role)}))
            (folder / "rack.json").write_text(json.dumps(data))
        else:
            (self.root / "snapshot.json").write_text(json.dumps(self.snapshot))
        out = self.root / ("output-" + str(len(list(self.root.glob("output-*")))))
        with patch.dict("os.environ", {"RACK_DEVICES": str(self.root / "absent"),
                                      "HOSTS_FILE": str(self.root / "hosts")}):
            args = app.parse(self.args + (self.flags if active else []) + ["--output", str(out)])
        if self.automatic:
            self.assertTrue(args.automatic and args.rack and args.functional)
            self.assertFalse(args.site or args.snapshot)

        def read(ctx, path):
            self.assertEqual(path, "/proc/sys/kernel/random/boot_id")
            if ctx.tray == "RACK":
                return boot(1 if self.fault == "wrong_head" else 0)
            return boot(int(ctx.tray[1:]) - 1)

        def command(ctx, key, argv, seconds=4):
            self.assertEqual(argv[0], "nvidia-smi")
            ctx.raw[key] = {"simulated": True}
            if key.endswith("_busy"):
                return 0, "GPU-active" if self.fault == "busy" or (self.fault == "busy_one" and ctx.tray == "T03") else ""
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

        with patch.object(app.deploy, "authorize", return_value=({}, True)), \
             patch.object(app.sys, "platform", "linux"), patch.object(app.deploy, "fetch", self.fetch), \
             patch.object(Context, "read", read), patch.object(Context, "cmd", command), \
             patch.object(gate, "tiny_once", self.gpu), patch("subprocess.Popen", side_effect=AssertionError("设备操作")), \
             patch.object(pair_transport, "transfer", self.pair), \
             redirect_stdout(io.StringIO()) as output:
            rc = app.collect(args)
        self.stdout = output.getvalue()
        folder, = out.glob("session_*")
        doc = json.loads((folder / "run_data.json").read_text(encoding="utf-8"))
        self.assertCountEqual(self.reads, [] if blocked else set(range(18)) - self.exclude)
        self.assertEqual(len(list((folder / "raw").glob("*.json"))), 1 if blocked else 19)
        self.assertTrue(list(folder.glob("GB300_NVL72_软硬件配置与版本清册_*.csv")))
        self.result = doc["rows"]
        self.folder = folder
        return rc

    def use_hosts_only(self, *command):
        self.args = list(command or ["--start"])
        self.flags = []
        self.automatic = True

    def test_hosts_only_all_actions_once_and_no_invented_management_health(self):
        self.use_hosts_only()
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.active, list(range(18)))
        self.assertEqual(len(self.actions), 90)
        for i in range(18):
            self.assertEqual([(mode, ids) for slot, mode, ids in self.actions if slot == f"T{i+1:02d}"],
                             [("matrix", [uid]) for uid in cards(i)] + [("nccl", cards(i))])
            peers = self.plans[i]["peers"]
            self.assertEqual(len(peers), 6)
            self.assertEqual(peers["net0"]["dst"], f"10.10.0.{(i^1)+1}")
        self.assertEqual({r["device"]: r["status"] for r in self.result if r["section"] == "management"},
                         {k: "SKIP" for k in ("nvlink", "nvlink_asics", "psu", "oob", "bf3", "rack_w", "power")})
        self.assertIn("矩阵校验 72/72", self.stdout)
        self.assertIn("NCCL 18/18", self.stdout)
        self.assertIn("36/36 对", self.stdout)
        self.assertIn("54/54 对", self.stdout)
        self.assertEqual(len(self.transfers), 90)
        self.assertEqual(len({p[0]["token"] for p in self.transfers}), 90)
        self.assertEqual(len({(x["tray"], x["device"]) for pair in self.transfers for x in pair}), 180)
        self.assertFalse(any(r["section"] == "baseline" for r in self.result))
        self.assertEqual(session.replay(self.folder, True), "INCOMPLETE")
        self.assertTrue(session.delivery_path(self.folder).exists())

    def test_hosts_only_one_problem_does_not_hide_later_devices(self):
        self.use_hosts_only()
        for issue in ("offline", "read_error", "alarm", "hot", "busy_one", "missing_smi"):
            with self.subTest(issue=issue):
                self.fault = issue
                self.assertNotEqual(self.invoke(), 0)
                self.assertEqual(len(self.actions), 17*5)
                self.assertIn(("T15", "nccl", cards(14)), self.actions)
                self.assertTrue(any(r["section"] == "function" and r["status"] == "SKIP" for r in self.result))
                if issue == "missing_smi":
                    self.assertTrue(any(r["tray"] == "T02" and r["device"] == "cpu/core0"
                                        and r["status"] == "PASS" for r in self.result))

    def test_hosts_only_unresolved_peer_is_not_a_target_in_either_direction(self):
        self.use_hosts_only("--run", "08", "--trays", "T01,T02")
        self.fault = "ambiguous"
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.active, [0, 1])
        self.assertFalse(self.actions)
        for plan in self.plans.values():
            self.assertEqual(set(plan["peers"]), {"net2", "net3", "net4", "net5"})

    def test_hosts_only_duplicate_ip_on_another_tray_excluded_even_for_partial_run(self):
        self.use_hosts_only("--run", "08", "--trays", "T01,T02")
        self.fault = "duplicate_ip"
        self.invoke()
        for plan in self.plans.values():
            self.assertEqual(set(plan["peers"]), {f"net{i}" for i in range(1, 6)})
        self.assertTrue(any(r["device"] == "重复 IPv4" for r in self.result))

    def test_unavailable_sensor_skips_only_dependent_actions(self):
        self.use_hosts_only()
        self.fault = "missing_hbm"
        self.invoke()
        self.assertIn("05_cpu", self.plans[1]["modules"])
        self.assertNotIn("01_gpu", self.plans[1]["modules"])
        self.fault = "missing_cpu_temp"
        self.invoke()
        self.assertIn("01_gpu", self.plans[1]["modules"])
        self.assertNotIn("05_cpu", self.plans[1]["modules"])
        self.assertNotIn("06_memory", self.plans[1]["modules"])
        self.fault = "trip"
        self.invoke()
        self.assertEqual(self.active, list(range(18)))
        self.assertEqual([(m, ids) for t, m, ids in self.actions if t == "T03"], [("matrix", [cards(2)[0]])])

    def test_hosts_only_does_not_repeat_or_overlap_actions(self):
        self.use_hosts_only()
        self.fault = "duplicate"
        self.invoke()
        self.assertEqual(self.active, list(range(1, 17)))
        self.fault = "transport"
        self.invoke()
        self.assertEqual(self.active, [0, 1, 2])
        self.fault = "wrong_head"
        self.invoke()
        self.assertFalse(self.actions)

    def test_hosts_only_targeted_gpu_check_needs_no_network_or_switch_data(self):
        self.use_hosts_only("--run", "01,02", "--trays", "T03")
        self.fault = "topo"
        self.invoke()
        self.assertEqual(self.active, [2])
        self.assertEqual([mode for _, mode, _ in self.actions], ["matrix"]*4)
        self.assertTrue(any(r["device"] == "NCCL" and r["tray"] == "T03" and r["status"] == "SKIP"
                            for r in self.result))

    def test_explicit_subset_retains_all_rack_interlocks(self):
        self.scoped = True
        self.flags += ["--trays", "T03"]
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.active, [2])
        self.assertEqual(self.plans[2]["peers"], {})
        self.assertEqual(session.replay(self.folder), "INCOMPLETE")
        for fault in ("alarm", "hot", "duplicate", "bad_imex", "offline"):
            self.fault = fault
            self.assertNotEqual(self.invoke(), 0)
            self.assertFalse(self.actions)

    def test_offline_slot_must_be_unselected_and_confirmed_off(self):
        self.scoped = True
        self.flags += ["--trays", "T01-T17"]
        self.fault = "offline"
        self.assertEqual(self.invoke(), 1)
        self.assertFalse(self.active)
        self.snapshot["bmc"][-1]["power_state"] = "OFF"
        self.exclude = {17}
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.active, list(range(17)))
        self.assertEqual(len(self.actions), 85)
        self.assertEqual(self.options[0]["imex_off"], self.hosts[-1:])
        self.assertEqual(self.options[0]["imex_hosts"], self.hosts[:-1])
        self.assertFalse(self.plans[16]["peers"])
        self.assertEqual(session.replay(self.folder), "INCOMPLETE")
        self.assertTrue(any(r["device"] == "maintenance" and r["tray"] == "T18" for r in self.result))

    def test_network_inventory_fault_affects_only_its_network_and_peer(self):
        self.fault = "ports"
        self.assertEqual(self.invoke(), 2)
        self.assertEqual(self.active, list(range(18)))
        self.assertEqual(len(self.actions), 90)
        self.assertNotIn("08_network", self.plans[17]["modules"])
        self.assertEqual(self.plans[16]["peers"], {})
        self.assertIn("network/inventory", self.stdout)
        self.args[:1] = ["--run", "01,02"]
        self.assertEqual(self.invoke(), 2)
        self.assertEqual(len(self.actions), 90)
        self.assertEqual(session.replay(self.folder), "FAIL")
        self.assertTrue(any(r["section"] == "network" and r["status"] == "FAIL" for r in self.result))

    def test_imex_and_port_settings_preserve_ssh_identity(self):
        self.site["imex_hosts"] = [f"10.31.8.{i}" for i in range(1, 19)]
        self.site["port_rules"] = [dict(role="cx8", rate_gbps=400),
                                   dict(role="bf3", tray="T03", device="mlx5_5:1", standby=True)]
        self.assertEqual(self.invoke(False), 1)
        self.assertEqual(self.options[2]["port_rules"], self.site["port_rules"])
        self.assertEqual(self.options[17]["port_rules"], self.site["port_rules"][:1])
        self.assertEqual(self.options[0]["imex_hosts"], self.site["imex_hosts"])

    def test_split_export_preserves_earliest_time_and_checks_power(self):
        self.split_export = True
        start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)
        self.snapshot["captured_at"] = start.isoformat()

        def update(i, directory):
            path = directory / "rack.json"
            row = json.loads(path.read_text())
            row.update(captured_at=(start + dt.timedelta(seconds=i+1)).isoformat(), rack_w=1200+i)
            path.write_text(json.dumps(row))
        self.after_tray = update
        self.assertEqual(self.invoke(), 0)
        gates = json.loads((self.folder / "raw/RACK.json").read_text())["active_snapshots"]
        self.assertEqual(gates["T18"]["rack_w"], 1216)
        self.assertEqual(gates["T18"]["captured_at"], start.isoformat())
        self.assertNotEqual(gates["T18"]["source_times"]["rack"], start.isoformat())

        def revoke(i, directory):
            path = directory / "rack.json"
            row = json.loads(path.read_text())
            row["operation_permitted"] = False
            path.write_text(json.dumps(row))
        self.after_tray = revoke
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.active, [0])

    def test_flags_and_read_only(self):
        for args in (self.args[2:] + ["--rack"], self.args + self.flags[:1], self.args + self.flags[1:]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                app.parse(args)
        self.assertEqual(self.invoke(False), 1)
        self.assertFalse(self.active)
        self.assertFalse(self.actions)
        self.assertNotIn("active_snapshots", json.loads((self.folder / "raw/RACK.json").read_text()))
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
        gates = json.loads((self.folder / "raw/RACK.json").read_text())["active_snapshots"]
        self.assertEqual(list(gates), list(app.preflight.TRAYS))
        self.assertTrue(all(g["status"] == "PASS" and not g["changed"] for g in gates.values()))
        self.assertEqual(session.replay(self.folder), "PASS")
        raw = self.folder / "raw" / "T18.json"
        self.assertIn("once_NCCL", json.loads(raw.read_text())["functional"])
        raw.write_text("{}")
        with self.assertRaises(ValueError):
            session.replay(self.folder)

    def test_rolling_export_preserves_original_and_rechecks_each_tray(self):
        start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)
        self.snapshot["captured_at"] = start.isoformat()

        def refresh(i, path):
            if i % 2 == 0:
                next_time = (start + dt.timedelta(seconds=i+1)).isoformat()
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(dict(self.snapshot, rack_w=1001+i, captured_at=next_time)))
                tmp.replace(path)

        self.after_tray = refresh
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.active, list(range(18)))
        raw = json.loads((self.folder / "raw/RACK.json").read_text())
        self.assertEqual(raw["management"], self.snapshot)
        gates = raw["active_snapshots"]
        self.assertEqual(gates["T01"]["rack_w"], 1000)
        self.assertEqual(gates["T02"]["changed"], ["captured_at", "rack_w"])
        self.assertEqual(gates["T03"]["changed"], [])
        self.assertEqual(gates["T18"]["rack_w"], 1017)
        self.assertEqual(session.replay(self.folder), "PASS")

    def test_power_reading_still_required_without_site_limits(self):
        del self.site["ranges"]
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.active, list(range(18)))
        self.assertEqual(session.replay(self.folder), "PASS")

        for value in (None, False, 0):
            with self.subTest(initial=value), patch.dict(self.snapshot, rack_w=value):
                self.assertEqual(self.invoke(), 1)
                self.assertFalse(self.active)
        with patch.dict(self.site, ranges={"rack_w": [2000, 1]}):
            self.assertEqual(self.invoke(), 1)
            self.assertFalse(self.active)

        start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)
        self.snapshot["captured_at"] = start.isoformat()
        for value in (None, 0, -1):
            with self.subTest(refreshed=value):
                new = dict(self.snapshot, rack_w=value, captured_at=(start + dt.timedelta(seconds=1)).isoformat())
                self.after_tray = lambda i, path, new=new: path.write_text(json.dumps(new))
                self.assertEqual(self.invoke(), 2 if value == -1 else 1)
                self.assertEqual(self.active, [0])
                gates = json.loads((self.folder / "raw/RACK.json").read_text())["active_snapshots"]
                self.assertEqual(gates["T02"]["status"], "FAIL" if value == -1 else "UNKNOWN")

    def test_changed_export_stops_before_next_action(self):
        start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)
        self.snapshot["captured_at"] = start.isoformat()
        bmc = self.snapshot["bmc"]
        for change, expected in (
                (dict(operation_permitted=False), 1), (dict(interlocks_ok=False), 2),
                (dict(operation_permitted=1), 1), (dict(rack_w=2100), 2), (dict(rack_w=None), 1),
                (dict(rack_id="other"), 2), (dict(bmc=[dict(bmc[0], serial="new"), *bmc[1:]]), 1),
                (dict(bmc=[dict(bmc[0], health="FAULT"), *bmc[1:]]), 2),
                (dict(rack_w=1020, captured_at=start.isoformat()), 1),
                (dict(captured_at=(start - dt.timedelta(seconds=1)).isoformat()), 1),
                (dict(captured_at=(start + dt.timedelta(seconds=300)).isoformat()), 1),
                (dict(captured_at=start.replace(tzinfo=None).isoformat()), 1)):
            with self.subTest(fields=list(change), expected=expected):
                new = dict(self.snapshot, captured_at=(start + dt.timedelta(seconds=1)).isoformat())
                new.update(change)
                self.after_tray = lambda i, path, new=new: path.write_text(json.dumps(new))
                self.assertEqual(self.invoke(), expected)
                self.assertEqual(self.active, [0])
                self.assertEqual(len(self.actions), 5)
                gates = json.loads((self.folder / "raw/RACK.json").read_text())["active_snapshots"]
                self.assertEqual(list(gates), ["T01", "T02"])
                self.assertTrue(gates["T02"]["reason"])
                if expected == 2:
                    self.assertEqual(gates["T02"]["status"], "FAIL")
                    self.assertTrue(gates["T02"]["faults"])
                self.assertTrue(any(r["tray"] == "T18" and r["status"] == "SKIP" for r in self.result))

    def test_bad_export_does_not_leak_or_resume(self):
        for bad in (None, "{", '{"token": "do-not-save"}'):
            with self.subTest(bad=bad):
                self.after_tray = lambda i, path, bad=bad: path.unlink() if bad is None else path.write_text(bad)
                self.assertEqual(self.invoke(), 1)
                self.assertEqual(self.active, [0])
                raw = (self.folder / "raw/RACK.json").read_text()
                self.assertNotIn("do-not-save", raw)
                self.assertEqual(json.loads(raw)["active_snapshots"]["T02"]["status"], "UNKNOWN")

    def test_snapshot_older_than_latest_is_rejected_even_if_newer_than_start(self):
        start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)
        self.snapshot["captured_at"] = start.isoformat()

        def refresh(i, path):
            moment = (start + dt.timedelta(seconds=10-i)).isoformat()
            path.write_text(json.dumps(dict(self.snapshot, captured_at=moment)))

        self.after_tray = refresh
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.active, [0, 1])
        self.assertEqual(session.replay(self.folder), "INCOMPLETE")

    def test_elapsed_time_still_limits_static_and_refreshed_exports(self):
        start = dt.datetime.now(dt.timezone.utc)
        self.snapshot["captured_at"] = start.isoformat()

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.astimezone(tz)

        for refresh, limit in ((False, 13), (True, 18)):
            moment = start

            def advance(i, path, refresh=refresh):
                nonlocal moment
                moment += dt.timedelta(seconds=20)
                if refresh:
                    path.write_text(json.dumps(dict(self.snapshot, captured_at=moment.isoformat())))

            self.after_tray = advance
            with self.subTest(refresh=refresh), patch.object(app.preflight, "dt", SimpleNamespace(
                    datetime=Clock, timezone=dt.timezone)):
                self.assertEqual(self.invoke(), 0 if refresh else 1)
                self.assertEqual(self.active, list(range(limit)))

    def test_faults_before_active_phase(self):
        for fault, expected in (("offline", 1), ("first_offline", 1), ("bad_imex", 1),
                                ("duplicate", 2), ("uuid", 2), ("domain", 2),
                                ("driver", 2), ("wrong_head", 2), ("hot", 1), ("alarm", 2), ("disk_temperature", 2)):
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

    def test_one_matrix_failure_preserves_failure_and_other_actions(self):
        self.fault = "math"
        self.assertEqual(self.invoke(), 2)
        self.assertEqual(self.active, list(range(18)))
        self.assertEqual(len(self.actions), 89)
        self.assertNotIn(("T01", "nccl", cards(0)), self.actions)
        self.assertIn(("T01", "matrix", [cards(0)[3]]), self.actions)
        self.assertEqual(self.actions[-1], ("T18", "nccl", cards(17)))
        self.assertEqual(session.replay(self.folder), "FAIL")
        self.assertIn("计算错误", self.stdout)
        with next(self.folder.glob("*补测清单*.csv")).open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertTrue(any(r["部件"] == "GPU1" and r["状态"] == "FAIL" for r in rows))
        self.assertTrue(any(r["部件"] == "NCCL" and r["状态"] == "SKIP" for r in rows))

    def test_local_gaps_do_not_cancel_downstream_modules_or_rack(self):
        for fault, reason in (("bad_disk", "nvme 查询超时"), ("bad_controller", "缺少 lsblk"),
                              ("bad_port", "物理链路异常"), ("no_lscpu", "缺少 lscpu"),
                              ("host_error", "ping 执行异常"), ("imex_query", "IMEX 查询退出码")):
            with self.subTest(fault=fault):
                self.fault = fault
                self.assertEqual(self.invoke(), 2 if fault == "bad_port" else 1)
                self.assertEqual(self.active, list(range(18)))
                self.assertEqual(len(self.actions), 89 if fault == "imex_query" else 90)
                self.assertIn(reason, self.stdout)
                self.assertIn("补测清单", self.stdout)
                if fault == "bad_controller":
                    self.assertNotIn("07_storage", self.plans[2]["modules"])
                    self.assertIn("07_storage", self.plans[3]["modules"])
                if fault == "no_lscpu":
                    self.assertFalse({"05_cpu", "06_memory"}.intersection(self.plans[2]["modules"]))
                if fault == "bad_disk":
                    records = self.plans[2]["facts"]["disks"]
                    self.assertEqual([d.get("skip_reason") for d in records], [None, "prerequisite", None])
                if fault == "bad_port":
                    for i in (2, 3):
                        self.assertNotIn("net1", self.plans[i]["peers"])
                        self.assertEqual(len(self.plans[i]["peers"]), 5)

    def test_missing_link_counters_and_topology_differ_from_unverified_links(self):
        for self.fault in ("topo", "counter"):
            with self.subTest(fault=self.fault):
                self.assertEqual(self.invoke(), 1)
                self.assertEqual(len(self.actions), 85)
                self.assertNotIn("01_gpu", self.plans[2]["modules"])
                self.assertNotIn("02_comm_nvlink", self.plans[2]["modules"])
                self.assertIn("07_storage", self.plans[2]["modules"])
                self.assertEqual(self.actions[-1], ("T18", "nccl", cards(17)))
        self.fault = "link"
        self.assertEqual(self.invoke(), 1)
        self.assertFalse(self.active)

    def test_read_error_does_not_lose_other_trays_or_defeat_identity_checks(self):
        self.fault = "read_error"
        self.assertEqual(self.invoke(), 1)
        self.assertIn("只读采集异常 RuntimeError", self.stdout)
        self.assertFalse(self.actions)
        self.assertTrue(any(r["tray"] == "T18" and r["device"] == "GPU3" and r["status"] == "PASS"
                            for r in self.result))

    def test_unconfirmed_active_transport_stops_and_distinguishes_unknown(self):
        self.fault = "transport"
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.active, [0, 1, 2])
        self.assertEqual(len(self.actions), 10)
        nccl = {r["tray"]:r for r in self.result if r["device"] == "NCCL"}
        self.assertEqual(nccl["T03"]["status"], "UNKNOWN")
        self.assertEqual(nccl["T04"]["status"], "SKIP")
        self.assertIn("模拟主动 SSH 超时", nccl["T18"]["summary"])
