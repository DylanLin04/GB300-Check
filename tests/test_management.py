"""Synthetic offline management snapshots, no external commands or network."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from gb300 import preflight, rack as management


class Snapshot(unittest.TestCase):
    def setUp(self):
        self.hosts = [f"tray{i:02d}" for i in range(1, 19)]
        self.rows = {}
        self.doc = dict(rack_id="rack-1", captured_at="2026-01-01T04:30:00+08:00",
                        feeds="OK", redundancy="N+N", rack_w=1000,
                        interlocks_ok=True, operation_permitted=True)
        self.base = dict(rack_id="rack-1", power_modules=["psu1", "psu2"],
                         firmware=dict.fromkeys(management.ROLES, "1.0"),
                         manual_evidence=dict.fromkeys(management.MANUAL_KEYS, "ref-123"),
                         ranges={"rack_w": [1, 2000]})
        for role, total in (("nvlink", 9), ("oob", 2), ("bf3", 18), ("psu", 2), ("bmc", 18)):
            self.doc[role] = []
            for i in range(total):
                item = dict.fromkeys(management.ROLES[role][1], "OK")
                item.update(serial=f"{role}{i+1}", model="unit", firmware="1.0")
                if role == "nvlink":
                    item["asics"] = [dict(id=j, ports="OK", health="OK") for j in (0, 1)]
                if role == "bf3":
                    item.update(host=self.hosts[i], mode="DPU", port_count=2, model="B3240")
                if role == "bmc":
                    item.update(host=self.hosts[i], power_state="OFF",
                                fru=[dict(serial=f"fru{i}", health="OK", model="board")])
                self.doc[role].append(item)

    def add(self, section, device, status, summary, details, evidence):
        self.assertEqual((section, evidence), ("management", "management"))
        self.assertNotIn(device, self.rows)
        self.rows[device] = status, summary, details

    def inspect(self):
        self.rows.clear()
        management.collect(self, self.doc, self.base)
        return {item: data[0] for item, data in self.rows.items()}

    def test_complete_and_powered_off(self):
        results = self.inspect()
        self.assertEqual(set(results.values()), {"PASS"})
        self.assertEqual(len([k for k in results if "/asics" in k]), 18)
        self.assertEqual(len([k for k in results if "/fru1" in k]), 18)
        self.assertEqual(self.rows["bmc02"][2]["power_state"], "OFF")
        self.assertEqual(self.rows["bf302"][2]["model"], "B3240")

    def test_independent_identity_failures(self):
        self.doc["bf3"][3]["host"] = self.hosts[5]
        self.doc["psu"][0]["serial"] = "psu2"
        self.doc["oob"][0]["firmware"] = "2"
        self.doc["nvlink"][-1]["asics"][1]["id"] = 0
        self.doc["bmc"][1]["fru"][0]["health"] = "FAULT"
        self.doc["feeds"] = "FAULT"
        results = self.inspect()
        for name in ("bf304", "bf306", "psu01", "psu", "oob01", "nvlink09/asics2",
                     "nvlink09", "bmc02/fru1", "bmc", "power"):
            self.assertEqual(results[name], "FAIL", name)
        self.assertEqual(results["nvlink01"], "PASS")

    def test_missing_or_wrong_reference(self):
        self.hosts = []
        del self.base["firmware"]["oob"]
        del self.base["power_modules"]
        del self.doc["bmc"]
        results = self.inspect()
        self.assertEqual(results["bmc"], "SKIP")
        for key in ("bf3", "oob01", "psu"):
            self.assertEqual(results[key], "UNKNOWN", key)
        self.base = {}
        self.assertNotIn("PASS", self.inspect().values())
        self.base = {"rack_id": "another"}
        self.assertEqual(self.inspect()["rack"], "FAIL")

    def test_interlocks_and_permit(self):
        self.base["manual_evidence"] = {}
        for state, permitted, expected in (
            (True, True, "PASS"), (False, False, "FAIL"), (False, True, "FAIL"),
            (True, False, "SKIP"), (True, None, "UNKNOWN"), (None, True, "UNKNOWN"),
            (1, True, "UNKNOWN"), (True, 1, "UNKNOWN"), ("true", True, "UNKNOWN"),
        ):
            with self.subTest(state=state, permitted=permitted):
                self.doc.update(interlocks_ok=state, operation_permitted=permitted)
                results = self.inspect()
                self.assertEqual(results["interlocks"], expected)
                self.assertEqual(results["manual/boards"], "UNKNOWN")
        del self.doc["interlocks_ok"]
        self.assertEqual(self.inspect()["interlocks"], "UNKNOWN")

    def test_ranges_and_unknowns(self):
        for value, limits, expected in (
            (9000, [1, 2000], "FAIL"), (-1, [0, 2000], "FAIL"),
            (None, [1, 2000], "UNKNOWN"), (1000, [True, 2000], "UNKNOWN"),
            (True, [1, 2000], "UNKNOWN"), (1000, [-1, 2000], "UNKNOWN"),
            (1000, None, "UNKNOWN"), (1000, [1], "UNKNOWN"), (1000, [2, 1], "UNKNOWN"),
            (0, [1, 2000], "FAIL"), (2000, [1, 2000], "PASS"),
        ):
            with self.subTest(value=value, limits=limits):
                self.doc["rack_w"] = value
                self.base["ranges"]["rack_w"] = limits
                self.assertEqual(self.inspect()["rack_w"], expected)

    def test_power_reading_without_limits(self):
        del self.base["ranges"]
        for limits in ({}, {"ranges": {}}, {"ranges": {"rack_w": []}}):
            with self.subTest(limits=limits), patch.dict(self.base, limits):
                self.assertEqual(self.inspect()["rack_w"], "PASS")
                _, summary, details = self.rows["rack_w"]
                self.assertIn("未比对限值", summary)
                self.assertEqual(details, {"value": 1000, "range": None})
        for value in (None, True, "1000", float("inf"), float("nan"), 0, -1):
            with self.subTest(value=value):
                self.doc["rack_w"] = value
                self.assertEqual(self.inspect()["rack_w"], "FAIL" if value == -1 else "UNKNOWN")

    def test_imex_firmware_evidence(self):
        for packages, expected in (
            ({"nvidia-imex": "580.1-1"}, "PASS"),
            ({"nvidia-imex-580": "580.1-1"}, "PASS"),
            ({"nvidia-imex-580-server": "580.1-1"}, "PASS"),
            ({"nvidia-imex": "580.2-1"}, "FAIL"),
            ({"nvidia-imex": "580.1-1", "nvidia-imex-590": "590.1-1"}, "FAIL"),
            ({"nvidia-imex-dev": "580.1-1"}, "UNKNOWN"),
            ({}, "UNKNOWN"),
        ):
            with self.subTest(packages=packages):
                rows = [dict(section="software", device="packages", details={"packages": packages},
                             evidence=["host_packages"])]
                preflight.compare(rows, {"firmware": {"imex": "580.1-1"}}, "T01")
                self.assertEqual(rows[-1]["status"], expected)
                self.assertEqual(rows[-1]["evidence"], ["host_packages"])

    def test_incomplete_and_invalid_data(self):
        self.doc["nvlink"][1]["asics"] = [None, {}]
        self.doc["psu"] = None
        self.doc["bmc"] = {}
        self.base["power_modules"] = [None, []]
        self.doc["oob"][1]["model"] = "TODO"
        results = self.inspect()
        for key in ("nvlink02", "oob02", "bmc", "psu"):
            self.assertEqual(results[key], "UNKNOWN", key)
        self.doc = {}
        self.assertNotIn("PASS", self.inspect().values())

    def test_sample_and_undated_input(self):
        del self.doc["captured_at"]
        self.assertNotIn("PASS", self.inspect().values())
        path = Path(__file__).resolve().parents[1] / "configs" / "rack_devices.example.json"
        self.doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(self.doc["example"])
        self.assertNotIn("PASS", self.inspect().values())
