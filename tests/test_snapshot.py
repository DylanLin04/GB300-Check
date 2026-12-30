"""Synthetic site-export and Redfish projections. No controller or host access."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from gb300 import rack, redfish, snapshot
from gb300.acceptance import _safe_json
from gb300.worker import Context


EARLY = "2020-01-02T12:00:00+08:00"
LATE = "2020-01-02T05:00:00Z"
NEWER = "2020-01-02T05:01:00Z"
FUTURE = "9999-01-01T00:00:00Z"


class Exports(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.rack = dict(rack_id="rack-1", captured_at=LATE, rack_w=1200,
                         interlocks_ok=True, operation_permitted=False)
        self.write("rack", self.rack)
        self.part = dict(rack_id="rack-1", captured_at=EARLY, nvlink=[dict(serial="SN1")])
        self.write("nvlink", self.part)

    def write(self, name, data):
        path = self.root / (name + ".json")
        path.write_text(json.dumps(data))
        return path

    def test_earliest_source_and_partial_inventory(self):
        self.write("oob", dict(rack_id="rack-1", captured_at=LATE, oob=[dict(model="Switch")]))
        result = snapshot.read(self.root, _safe_json)
        self.assertEqual(result["captured_at"], EARLY)
        self.assertEqual(result["source_times"], {"rack": LATE, "nvlink": EARLY, "oob": LATE})
        snapshot.validate_times(None, result)
        self.assertEqual(result["rack_w"], 1200)
        self.assertIs(result["operation_permitted"], False)
        self.assertEqual(result["nvlink"], self.part["nvlink"])
        self.assertEqual(result["oob"], [dict(model="Switch")])
        self.assertEqual(result["bmc"], [])
        ctx = Context("RACK", "", [])
        rack.collect(ctx, result, {"rack_id": "rack-1"})
        state = {r["device"]: r["status"] for r in ctx.rows}
        for key in ("oob", "nvlink", "bmc", "psu", "bf3"):
            self.assertNotEqual(state[key], "PASS")

    def test_older_nested_record_is_not_renewed(self):
        self.write("nvlink", dict(self.part, captured_at=LATE, nvlink=[dict(captured_at=EARLY)]))
        doc = snapshot.read(self.root, _safe_json)
        self.assertEqual(doc["captured_at"], EARLY)
        self.assertEqual(doc["source_times"], {"rack": LATE, "nvlink": EARLY})
        doc.update(captured_at=LATE, source_times={"rack": LATE, "nvlink": LATE})
        with self.assertRaises(ValueError):
            snapshot.validate_times(None, doc)

    def test_meter_can_update_without_renewing_other_devices(self):
        initial = snapshot.read(self.root, _safe_json)
        self.write("rack", dict(self.rack, rack_w=1201, captured_at=NEWER))
        updated = snapshot.read(self.root, _safe_json)
        snapshot.validate_times(initial, updated)
        self.assertEqual(updated["captured_at"], EARLY)
        self.assertEqual(updated["source_times"], {"rack": NEWER, "nvlink": EARLY})
        self.write("nvlink", dict(self.part, captured_at=LATE))
        final = snapshot.read(self.root, _safe_json)
        snapshot.validate_times(updated, final)
        self.assertEqual(final["captured_at"], LATE)
        with self.assertRaises(ValueError):
            snapshot.validate_times(updated, dict(final, rack_w=1202))

    def test_invalid_component_clock_or_source(self):
        initial = snapshot.read(self.root, _safe_json)
        for changes in (dict(source_times=None), dict(source_times={"nvlink": EARLY}),
                        dict(source_times={"rack": EARLY}), dict(captured_at=LATE),
                        dict(source_times={"rack": FUTURE, "nvlink": EARLY}),
                        dict(source_times={"rack": "2020-01-01", "nvlink": EARLY}),
                        dict(source_times={"rack": LATE, "nvlink": EARLY, "other": LATE})):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                snapshot.validate_times(None, dict(initial, **changes))
        self.write("rack", dict(self.rack, source_times=initial["source_times"]))
        with self.assertRaises(ValueError):
            snapshot.read(self.root, _safe_json)

    def test_no_rollback_switching_or_reformatted_timestamps(self):
        initial = snapshot.read(self.root, _safe_json)
        self.write("oob", dict(rack_id="rack-1", captured_at=NEWER, oob=[]))
        added = snapshot.read(self.root, _safe_json)
        equivalent = dict(initial, source_times={"rack": LATE, "nvlink": "2020-01-02T04:00:00Z"})
        # The oldest time advances, but the rack meter goes backwards.
        middle = "2020-01-02T04:45:00Z"
        rollback = dict(initial, source_times={"rack": middle, "nvlink": LATE}, captured_at=middle)
        for old, new in ((initial, added), (added, initial), (initial, initial), (initial, equivalent),
                         (initial, rollback), (self.rack, initial), (initial, self.rack)):
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                snapshot.validate_times(old, new)

    def test_reject_mixed_unverified_or_malformed_sources(self):
        for extra in (dict(example=True), dict(rack_id="rack-2"), dict(captured_at=FUTURE),
                      dict(captured_at="2020-01-01T05:00:00"), dict(captured_at=None),
                      dict(operation_permitted=True), dict(nvlink={}), dict(nvlink=[None]),
                      dict(nvlink=[dict(example=True)]), dict(nvlink=[dict(rack_id="other")])):
            with self.subTest(extra=extra):
                self.write("nvlink", dict(self.part, **extra))
                with self.assertRaises(ValueError):
                    snapshot.read(self.root, _safe_json)
        for key in ("captured_at", "rack_id", "nvlink"):
            self.write("nvlink", {k: v for k, v in self.part.items() if k != key})
            with self.assertRaises(ValueError):
                snapshot.read(self.root, _safe_json)

    def test_no_default_permission_or_implicit_metadata(self):
        self.write("rack", {"rack_id": "rack-1", "captured_at": LATE})
        result = snapshot.read(self.root, _safe_json)
        for field in ("operation_permitted", "interlocks_ok", "rack_w"):
            self.assertNotIn(field, result)
        self.write("rack", dict(self.rack, bmc=[]))
        with self.assertRaises(ValueError):
            snapshot.read(self.root, _safe_json)
        (self.root / "rack.json").unlink()
        with self.assertRaises(ValueError):
            snapshot.read(self.root, _safe_json)

    def test_single_file_sample_and_credential_filter(self):
        self.assertEqual(snapshot.read(None, _safe_json), {})
        example = self.root / "single.json"
        self.write("single", dict(self.rack, example=True))
        self.assertEqual(snapshot.read(example, _safe_json), _safe_json(example))
        path = self.root / "nvlink.json"
        for invalid in ('{"rack_id":"x","rack_id":"y"}', '{"password":"synthetic"}', '{"rack_w":NaN}'):
            path.write_text(invalid)
            for source in (path, self.root):
                with self.assertRaises(ValueError):
                    snapshot.read(source, _safe_json)

    def test_reject_links(self):
        path = self.root / "bmc.json"
        for target in (self.root / "rack.json", self.root / "absent", self.root):
            path.symlink_to(target)
            for source in (path, self.root):
                with self.assertRaises(ValueError):
                    snapshot.read(source, _safe_json)
            path.unlink()
        os.link(self.root / "nvlink.json", path)
        with self.assertRaises(ValueError):
            snapshot.read(self.root, _safe_json)

    def test_source_changed_during_read(self):
        def changing(path):
            data = _safe_json(path)
            if path.name == "nvlink.json":
                self.write("next", self.rack).replace(self.root / "rack.json")
            return data

        with self.assertRaises(ValueError):
            snapshot.read(self.root, changing)

        def replacing(path):
            data = _safe_json(path)
            self.write("next", data).replace(path)
            return data

        with self.assertRaises(ValueError):
            snapshot.read(self.root / "rack.json", replacing)


class BMC(unittest.TestCase):
    def setUp(self):
        self.hosts = [f"tray{i:02d}" for i in range(1, 19)]
        self.trays = []
        for index, host in enumerate(self.hosts):
            ctx = Context(f"T{index+1:02d}", host, self.hosts)
            ctx.started = EARLY if index == 10 else LATE
            common = dict(state="Enabled", health="OK", firmware="1.0")
            for name, fields in (
                    ("Managers01", dict(manager_type="BMC", model="Controller", serial="M" + host)),
                    ("Systems01", dict(model="System", serial="S" + host, power_state="On")),
                    ("Chassis01", dict(model="Board", serial="C" + host, replaceable=True)),
                    ("Chassis02", dict(model="Enclosure", serial="E" + host))):
                ctx.add("redfish", name, "PASS", "模拟清单", dict(common, **fields), "redfish")
            self.trays.append(ctx.finish())

    def test_verified_fields_only_and_physical_order(self):
        doc = snapshot.bmc_export("rack-1", self.trays[::-1])
        self.assertEqual(set(doc), {"rack_id", "captured_at", "bmc"})
        self.assertEqual(doc["captured_at"], EARLY)
        self.assertEqual([row["host"] for row in doc["bmc"]], self.hosts)
        self.assertEqual(doc["bmc"][0]["serial"], "Mtray01")
        self.assertEqual(doc["bmc"][0]["power_state"], "ON")
        self.assertEqual([r["serial"] for r in doc["bmc"][0]["fru"]], ["Ctray01"])
        ctx = Context("RACK", "", self.hosts)
        rack.collect(ctx, doc, dict(rack_id="rack-1", firmware={"bmc": "1.0"}))
        states = {r["device"]: r["status"] for r in ctx.rows}
        self.assertEqual(states["bmc"], "PASS")
        self.assertEqual(states["interlocks"], "UNKNOWN")

    def test_no_invented_controller_fru_health_or_host(self):
        self.trays[0]["rows"][0]["details"].pop("manager_type")
        self.trays[1]["rows"][2]["details"].pop("replaceable")
        self.trays[2]["rows"][0]["details"].pop("serial")
        self.trays[3]["rows"][0]["details"]["rollup"] = "Critical"
        self.trays[4]["rows"][1]["status"] = "UNKNOWN"
        self.trays[5]["host"] = ""
        self.trays[6]["host"] = self.trays[7]["host"]
        self.trays[8]["rows"].append(dict(self.trays[8]["rows"][0], device="Managers02"))
        self.trays[9]["rows"].append(dict(self.trays[9]["rows"][1], device="Systems02"))
        self.trays[10]["rows"][1]["details"]["power_state"] = "Off"
        self.trays[11]["rows"] = []
        devices = snapshot.bmc_export("rack-1", self.trays)["bmc"]
        self.assertIsNone(devices[0]["model"])
        self.assertEqual(devices[1]["fru"], [])
        self.assertIsNone(devices[2]["serial"])
        self.assertEqual(devices[3]["health"], "Critical")
        self.assertIsNone(devices[4]["health"])
        for i in (5, 6, 7):
            self.assertIsNone(devices[i]["host"])
        self.assertIsNone(devices[8]["serial"])
        self.assertIsNone(devices[9]["power_state"])
        self.assertEqual(devices[10]["power_state"], "OFF")
        self.assertIsNone(devices[11]["health"])
        self.assertEqual(devices[11]["fru"], [])
        ctx = Context("RACK", "", self.hosts)
        rack.collect(ctx, {"rack_id": "rack-1", "captured_at": EARLY, "bmc": devices},
                     dict(rack_id="rack-1", firmware={"bmc": "1.0"}))
        self.assertNotIn("PASS", [r["status"] for r in ctx.rows if r["device"] == "bmc"])

    def test_invalid_scope_or_time_cannot_be_exported(self):
        for rack_id, trays in (("", self.trays), ("<柜号>", self.trays), ("rack-1", self.trays[:-1]),
                               ("rack-1", self.trays[:-1] + self.trays[:1])):
            with self.assertRaises(ValueError):
                snapshot.bmc_export(rack_id, trays)
        for stamp in (None, FUTURE, "2020-01-01"):
            self.trays[0]["started"] = stamp
            with self.assertRaises(ValueError):
                snapshot.bmc_export("rack-1", self.trays)

    def test_real_redfish_field_names_and_no_guessing_from_strings(self):
        manager = dict(ManagerType="BMC", Model="Controller", SerialNumber="SN-1",
                       FirmwareVersion="1.0", Status={"Health": "OK", "State": "Enabled"})
        board = dict(Model="Board", SerialNumber="Board-1", Status=manager["Status"], Replaceable=True)
        for index, kind, document in ((0, "Managers", manager), (2, "Chassis", board)):
            row = self.trays[0]["rows"][index]
            row["details"] = redfish._safe_fields(document, ())
            row["status"] = redfish._status(kind, row["details"])
        first = snapshot.bmc_export("rack-1", self.trays)["bmc"][0]
        self.assertEqual(first["health"], "OK")
        self.assertEqual(first["fru"][0]["serial"], "Board-1")
        self.trays[0]["rows"][2]["details"] = redfish._safe_fields(dict(board, Replaceable="true"), ())
        first = snapshot.bmc_export("rack-1", self.trays)["bmc"][0]
        self.assertIsNone(first["health"])
        self.assertEqual(first["fru"], [])
