"""Rack-level integration using synthetic management data and a non-networking transport."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gb300 import acceptance, cabinet, readonly, report_gen, session, targets
from gb300.worker import Context
from tests import test_rack

BASE = "/redfish/v1/"
FEED = BASE + "PowerEquipment/RackPDUs/rack/Mains/"
GOOD = dict(Health="OK", State="Enabled")
PSUS = BASE + "Chassis/shelf/PowerSubsystem/PowerSupplies"
ASIC = BASE + "Fabrics/nv/Switches/"
SENSOR = BASE + "Chassis/rack/Sensors/Total"


def config():
    lines = []
    for prefix, path in (("NV", BASE + "Chassis/NVSwitch"), ("OOB", BASE + "Fabrics/net/Switches/1"),
                         ("BF", BASE + "Systems/Bluefield")):
        lines.extend(f"{name} https://{name.lower()}{path}" for name in targets.FIXED[prefix])
    lines.extend(f"PS{i:02d} https://shelf{i}{PSUS}" for i in range(1, 9))
    return lines + [f"A https://meter{FEED}A", f"B https://meter{FEED}B"]


class Controller(readonly.Client):
    requests = []
    fault = ""

    def __init__(self, url, *args, **kw):
        self.origin, self.path = readonly.location(url)
        self._stop = None

    def _request(self, path):
        host = self.origin[0]
        self.requests.append((host, path))
        row = {"@odata.id": path, "Status": GOOD.copy(), "Id": path.split("/")[-1]}
        if self.fault == "denied" and host == "nv01":
            raise readonly.ReadError("认证未通过（HTTP 401）", "permission")
        if self.fault == "broken" and host == "oob01":
            raise ValueError("secret-marker")
        if host.startswith("nv"):
            if path.startswith(ASIC):
                row.update(SwitchType="NVLink")
                if self.fault == "chip" and host == "nv04" and path.endswith("/1"):
                    row["Status"]["Health"] = "Critical"
            else:
                row.update(Model="NVSwitch", SerialNumber=host, FirmwareVersion="2",
                           Switches=[{"@odata.id": ASIC+str(i)} for i in (0, 1)])
        elif host.startswith("bf"):
            row.update(Model="BlueField-3", SerialNumber="bf3"+str(int(host[2:])),
                       BootProgress=dict(OemLastState="OsIsRunning"))
            if host == "bf02" and self.fault == "swapped":
                row["SerialNumber"] = "different"
        elif host.startswith("oob"):
            row.update(Model="Ethernet switch", SwitchType="Ethernet", SerialNumber=host)
            if self.fault == "reflect":
                row.update(Model='secret-"marker')
        elif path == PSUS:
            row.update(Members=[dict(Model="rectifier", SerialNumber=f"{host}.{i}", Status=GOOD,
                                     LineInputStatus="Normal") for i in range(6)])
            if self.fault == "duplicate" and host == "shelf3":
                row["Members"][0]["SerialNumber"] = "shelf2.0"
        elif path == SENSOR:
            row.update(Reading=11.5, ReadingType="Power", ReadingUnits="kW")
        elif path.startswith(FEED):
            row.update(PowerWatts={"Reading": 5000 if path.endswith("A") else 6000}, PowerState="On")
            if self.fault == "tripped" and path.endswith("B"):
                row.update(BreakerState="Tripped")
        else:
            raise AssertionError(path)
        return row

    def close(self):
        pass


class Cabinet(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "management.txt"
        self.out = io.StringIO()
        for p in (patch.object(readonly, "Client", Controller), patch.object(Controller, "requests", []),
                  patch.object(Controller, "fault", ""), patch("socket.create_connection", side_effect=AssertionError),
                  patch.object(targets, "credentials", side_effect=lambda plan: {"default": ("reader", 'secret-"marker')})):
            p.start()
            self.addCleanup(p.stop)

    def read(self, lines=None, fault="", modules=cabinet.MODULES):
        self.file.write_text("\n".join(config() if lines is None else lines))
        Controller.fault = fault
        ctx = Context("RACK", "", [])
        with redirect_stdout(self.out):
            cabinet.collect(ctx, cabinet.prepare(self.root, modules), modules, [])
        self.assertNotIn("secret-", json.dumps(ctx.raw))
        self.assertNotIn("secret-", self.out.getvalue())
        self.assertEqual(len(ctx.raw), len(ctx.rows))
        return {r["device"]: r for r in ctx.rows}

    def test_whole_rack_with_independent_evidence_and_replay(self):
        r = test_rack.RackRun()
        r.setUp()
        self.addCleanup(r.doCleanups)
        (r.root / "management.txt").write_text("\n".join(config()))
        r.use_hosts_only()
        self.assertEqual(r.invoke(), 0)
        self.assertEqual(len(r.transfers), 90)
        self.assertEqual(session.replay(r.folder, True), "PASS")
        data = json.loads((r.folder / "run_data.json").read_text())
        rows = report_gen.cabinet_summary(data)
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(row["status"] == "PASS" for row in rows))
        self.assertIn("48/48", r.stdout)
        self.assertIn("11000 W", r.stdout)
        md = (r.folder / report_gen.output_names(r.folder)[0]).read_text()
        self.assertIn("交换 ASIC通过 18/18", md)
        self.assertNotIn("secret-", (r.folder / "raw/RACK.json").read_text())

    def test_separate_login_groups_wrong_addresses_and_unknown_labels(self):
        lines = ["BF01 https://user:pass@host", "NV01 https://example.invalid", "OOB01 ssh://mgmt-a",
                 "OOB02 ssh://mgmt-b", "BF02 https://bf02 dpu", "NV10 https://nv10", "A http://meter",
                 "B https://same", "W https://same:443/redfish/v1/"]
        self.file.write_text("\n".join(lines))
        plan = targets.parse(self.root)
        self.assertEqual(set(plan.endpoints), {"OOB01","OOB02","BF02"})
        self.assertEqual(plan.endpoints["BF02"][1], "dpu")
        self.assertEqual(set(plan.errors), {"A","B","W","BF01","NV01"})
        self.assertTrue(plan.issues)
        self.assertNotIn("user:pass", str(plan))

    def test_bad_ca_does_not_block_ssh(self):
        os.mkfifo(self.root/"management-ca.pem")
        self.file.write_text("BF01 https://bf01\nOOB01 ssh://mgmt")
        plan = targets.parse(self.root)
        self.assertIn("BF01", plan.errors)
        self.assertIn("OOB01", plan.endpoints)

    def test_isolation_denials_and_faults(self):
        for fault, device, expected in [("denied", "NV01/1", "SKIP"), ("chip", "nvlink_asics", "FAIL"),
                                        ("broken", "OOB01", "UNKNOWN"), ("reflect", "OOB02", "UNKNOWN"),
                                        ("tripped", "power", "FAIL"), ("duplicate", "psu", "UNKNOWN")]:
            with self.subTest(fault=fault):
                rows = self.read(fault=fault)
                self.assertEqual(rows[device]["status"], expected)
                self.assertEqual(rows["bf3"]["status"], "PASS")
                self.assertEqual(rows["NV09/2"]["status"], "PASS")

    def test_duplicate_modules_also_update_shelf_totals(self):
        rows = self.read(fault="duplicate")
        for name in ("PS02", "PS03"):
            self.assertEqual(rows[name]["status"], "UNKNOWN")
            self.assertEqual(rows[name]["details"]["passed"], 5)
            self.assertIn("通过 5 个", rows[name]["summary"])
            self.assertNotIn("通过 6 个", rows[name]["summary"])
        self.assertEqual(rows["PS01"]["status"], "PASS")
        self.assertEqual(rows["psu"]["details"]["passed"], 46)

    def test_distinct_total_not_double_counted_and_one_feed_is_not_two(self):
        rows = self.read(config()+[f"W https://total{SENSOR}"])
        self.assertEqual(rows["rack_w"]["details"]["value"], 11500)
        rows = self.read(config()[:-1])
        self.assertNotEqual(rows["power"]["status"], "PASS")
        self.assertIsNone(rows["rack_w"]["details"]["value"])
        rows = self.read(config()[:-1]+[f"W https://total{SENSOR}"])
        self.assertEqual(rows["rack_w"]["status"], "PASS")
        self.assertNotEqual(rows["power"]["status"], "PASS")

    def test_same_ipv6_circuit_cannot_count_twice(self):
        lines = config()[:-2] + [f"A https://[fd00::1]{FEED}A", f"B https://[FD00:0:0:0:0:0:0:1]:443{FEED}A"]
        rows = self.read(lines)
        self.assertNotEqual(rows["power"]["status"], "PASS")
        self.assertIsNone(rows["rack_w"]["details"]["value"])
        for label in ("A", "B"):
            self.assertIn("地址重复", rows[label]["summary"])

    def test_same_asic_cannot_count_twice_by_controller_alias(self):
        for hosts in (("Unit", "unit:443"), ("[fd00::1]", "[FD00:0:0:0:0:0:0:1]:443")):
            with self.subTest(hosts=hosts):
                records = {name: dict(device=name, status="PASS", summary="OK",
                                      details=dict(host=host, source=ASIC+"1"))
                           for name, host in zip(("NV01/1", "NV02/1", "NV03/1"), (*hosts, hosts[0]+":8443"))}
                cabinet._identities(records, [])
                self.assertEqual([row["status"] for row in records.values()], ["UNKNOWN", "UNKNOWN", "PASS"])

    def test_duplicate_circuits_and_inventory_holes(self):
        rows = self.read(config()[:-1]+[f"B https://meter:443{FEED}A/"])
        self.assertNotEqual(rows["power"]["status"], "PASS")
        self.assertIsNone(rows["rack_w"]["details"]["value"])
        short = [s for s in config() if not s.startswith("PS08")]
        self.assertEqual(self.read(short)["psu"]["status"], "UNKNOWN")
        self.assertEqual(self.read(short+["PSU_COUNT 42"])["psu"]["status"], "PASS")
        self.assertEqual(self.read(short+["PSU_COUNT -1"])["psu"]["status"], "UNKNOWN")
        self.assertEqual(self.read(config()+["NV01 https://nv-other"])["nvlink"]["status"], "UNKNOWN")

    def test_swapped_card_and_auth_failure_do_not_stop_functional_run(self):
        for fault, device in (("swapped", "BF02"), ("denied", "NV01")):
            r = test_rack.RackRun()
            r.setUp()
            self.addCleanup(r.doCleanups)
            (r.root / "management.txt").write_text("\n".join(config()))
            r.use_hosts_only()
            Controller.fault = fault
            self.assertEqual(r.invoke(), 1)
            self.assertEqual(len(r.transfers), 90)
            self.assertNotEqual(next(x for x in r.result if x["device"] == device)["status"], "PASS")
            self.assertIn("--rack-status", (r.folder/report_gen.output_names(r.folder)[5]).read_text())

    def test_read_only_command_never_invokes_computing(self):
        self.file.write_text("\n".join(config()))
        with patch.object(acceptance, "REPO_ROOT", self.root.parent), patch.object(cabinet, "prepare",
            return_value=cabinet.prepare(self.root, cabinet.MODULES)), patch.object(acceptance.deploy, "fetch",
            side_effect=AssertionError), patch.object(acceptance, "_active", side_effect=AssertionError), \
                redirect_stdout(self.out):
            self.assertEqual(acceptance.collect(acceptance.parse(["--rack-status", "--output", str(self.root)])), 1)
        folder = next(self.root.glob("session_*"))
        self.assertEqual([p.name for p in (folder / "raw").glob("*")], ["RACK.json"])
        status = session.replay(folder, True)
        self.assertEqual(status, "INCOMPLETE")
        self.assertIn("双路供电通过 2/2", self.out.getvalue())

    def test_tripped_feed_preserves_inventory_but_no_active_operations(self):
        r = test_rack.RackRun()
        r.setUp()
        self.addCleanup(r.doCleanups)
        (r.root / "management.txt").write_text("\n".join(config()))
        r.use_hosts_only()
        Controller.fault = "tripped"
        self.assertEqual(r.invoke(), 2)
        self.assertEqual((r.transfers, r.actions, r.active), ([], [], []))
        self.assertIn("供电管理接口报告故障", r.stdout)
        self.assertIn("交换 ASIC通过 18/18", r.stdout)

    def test_scoped_commands_do_not_contact_other_management_devices(self):
        rows = self.read(modules=["03_power"])
        self.assertNotIn("BF01", rows)
        self.assertTrue(all(host.startswith(("meter", "shelf")) for host, path in Controller.requests))
        Controller.requests.clear()
        self.read(["BF01 https://bf01.invalid", "OOB01 https://oob01.invalid"])
        self.assertFalse(Controller.requests)

    def test_read_only_rejects_active_or_device_override_options(self):
        for flags in (["--start"], ["--trays", "T03"], ["--hosts", "fake"], ["--powered-safe"], ["--install-tools"]):
            from contextlib import redirect_stderr
            with self.assertRaises(SystemExit), redirect_stderr(self.out):
                acceptance.parse(["--rack-status", *flags])


class Login(unittest.TestCase):
    def test_prompt_once_per_group_and_no_password_on_stdout(self):
        plan = targets.Plan(endpoints={"BF01": ("https://bf01", "bf"), "BF02": ("https://bf02", "bf"),
                                        "A": ("https://a", "pdu"), "OOB01": ("ssh://alias", None)})
        out = io.StringIO()
        with patch.object(targets.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", side_effect=["readonly", ""]) as ask, \
                patch.object(targets.getpass, "getpass", return_value="synthetic-login") as secret, redirect_stdout(out):
            self.assertEqual(set(targets.credentials(plan)), {"bf"})
            self.assertEqual(ask.call_count, 2)
            secret.assert_called_once()
        self.assertNotIn("synthetic-login", out.getvalue())
        self.assertNotIn("alias", out.getvalue())
        with patch.object(targets.sys.stdin, "isatty", return_value=False), patch("builtins.input") as ask:
            self.assertEqual(targets.credentials(plan), {})
            ask.assert_not_called()
