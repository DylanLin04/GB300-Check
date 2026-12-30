"""Synthetic Redfish records only. Exercise the production collection/link handling."""
import unittest
from unittest.mock import Mock

from gb300 import readonly, switches

BASE = readonly.ROOT
TRAY = BASE + "Chassis/NVSwitchTray"
FAB = BASE + "Fabrics/NVLink"
SYS = BASE + "Systems/Bluefield"
CARD = BASE + "Chassis/Card1"
STATUS = {"State": "Enabled", "Health": "OK", "HealthRollup": "OK"}


def resource(path, **data):
    return {"@odata.id": path, "Id": path.split("/")[-1], "Status": STATUS.copy(), **data}


def ref(path):
    return {"@odata.id": path}


def chip(i, chassis=TRAY):
    return resource(FAB + "/Switches/" + str(i), SwitchType="NVLink", Links={"Chassis": ref(chassis)})


class Switches(unittest.TestCase):
    def setUp(self):
        self.client = readonly.Client.__new__(readonly.Client)
        self.client.origin = ("example.invalid", 443)
        self.client.path = BASE
        self.client._stop = None
        self.docs = {}
        self.client._request = Mock(side_effect=self.get)

    def get(self, path):
        if path not in self.docs:
            raise readonly.ReadError("此接口不支持 GET")
        return self.docs[path]

    def members(self, path, *items):
        self.docs[path] = {"@odata.id": path, "Members": [ref(doc["@odata.id"]) for doc in items]}
        for item in items:
            self.docs[item["@odata.id"]] = item

    def run_probe(self, name="NV01", path=BASE):
        self.client.path = path
        return switches.probe(self.client, name)

    def tray(self, **fields):
        tray = resource(TRAY, Model="NVLink Switch Tray", SerialNumber="TR01", **fields)
        self.members(BASE + "Chassis", tray)
        return tray

    def fabric(self, *items):
        self.members(BASE + "Fabrics", resource(FAB, FabricType="NVLink", Switches=ref(FAB + "/Switches")))
        self.members(FAB + "/Switches", *items)

    def test_tray_and_two_linked_switches(self):
        self.tray()
        self.fabric(chip(1), chip(0))
        rows = self.run_probe()
        self.assertEqual([r["device"] for r in rows], ["NV01", "NV01/1", "NV01/2"])
        self.assertEqual([r["status"] for r in rows], ["PASS"] * 3)
        self.assertEqual(rows[0]["details"]["asic_count"], 2)
        self.assertEqual(rows[1]["details"]["id"], "0")
        self.assertEqual(rows[2]["details"]["switch_type"], "NVLink")

    def test_shared_fabric_uses_exact_chassis_links(self):
        self.tray()
        self.fabric(chip(0), chip(1), chip(2, TRAY + "2"))
        rows = self.run_probe(path=TRAY)
        self.assertEqual([r["status"] for r in rows], ["PASS"] * 3)
        del self.docs[FAB + "/Switches/1"]["Links"]
        rows = self.run_probe(path=TRAY)
        self.assertEqual([r["status"] for r in rows], ["PASS", "PASS", "UNKNOWN"])

    def test_ambiguous_tray(self):
        self.tray()
        self.members(BASE + "Chassis", self.docs[TRAY], resource(TRAY + "2", Model="NVSwitch Tray"))
        with self.assertRaisesRegex(readonly.ReadError, "2 项"):
            self.run_probe()

    def test_asic_health_independent_of_tray(self):
        c1, c2 = chip(1), chip(2)
        c1["Status"]["HealthRollup"] = "Critical"
        c2["Status"]["Health"] = "Warning"
        self.tray(Links={"Switches": [c1, c2]})
        self.assertEqual([r["status"] for r in self.run_probe()], ["PASS", "FAIL", "WARN"])

    def test_unreadable_asic_does_not_pass(self):
        self.tray()
        self.fabric(chip(1), chip(2))
        del self.docs[FAB + "/Switches/2"]
        rows = self.run_probe()
        self.assertEqual(rows[0]["status"], "PASS")
        self.assertFalse(any(r["status"] == "PASS" for r in rows[1:]))
        self.assertIn("不支持 GET", rows[2]["summary"])

    def test_extra_or_duplicate_chips(self):
        for items in ([chip(1), chip(2), chip(3)], [chip(1), dict(chip(2), Id="1")]):
            self.tray(Links={"Switches": items})
            self.assertEqual([r["status"] for r in self.run_probe()[1:]], ["UNKNOWN"] * 2)

    def test_ambiguous_slots_preserve_confirmed_asic_alarms(self):
        critical = chip(3)
        critical["Status"]["Health"] = "Critical"
        for items in ([chip(1), chip(2), critical], [chip(1), dict(critical, Id="1")],
                      [chip(1), dict(chip(1), PowerState="Off")]):
            with self.subTest(items=items):
                self.tray(Links={"Switches": items})
                rows = self.run_probe()
                self.assertEqual([r["status"] for r in rows], ["FAIL", "UNKNOWN", "UNKNOWN"])
                self.assertIn("槽位归属待核实", rows[0]["summary"])
                alarm, = rows[0]["details"]["asic_alarms"]
                self.assertEqual(alarm["source"], items[-1]["@odata.id"])
        self.tray()
        self.fabric(chip(1), dict(critical, Id="1"))
        rows = self.run_probe()
        self.assertEqual([r["status"] for r in rows], ["FAIL", "UNKNOWN", "UNKNOWN"])
        self.assertEqual(rows[0]["details"]["asic_alarms"][0]["health"], "Critical")

    def test_shared_fabric_does_not_attribute_other_or_unlinked_faults_to_tray(self):
        self.tray()
        other = dict(chip(3, TRAY+"2"), PowerState="Off")
        foreign = dict(chip(4, "https://other.invalid"+TRAY), PowerState="Off")
        self.fabric(chip(1), chip(2), other, foreign)
        self.assertEqual([r["status"] for r in self.run_probe()], ["PASS"] * 3)
        del other["Links"]
        self.assertEqual([r["status"] for r in self.run_probe()], ["PASS", "UNKNOWN", "UNKNOWN"])

    def test_no_chip_records(self):
        self.tray()
        self.assertEqual([r["status"] for r in self.run_probe()], ["PASS", "SKIP", "SKIP"])

    def test_only_nvlink_processors(self):
        processors = [
            dict(Id="GPU0", ProcessorType="GPU", Model="GPU with NVLink", Status=STATUS),
            dict(Id="PCI", SwitchType="PCIe", Model="NVLink", Status=STATUS),
            dict(Id=0, Model="NVSwitch", Status=STATUS), dict(Id=1, Model="NVSwitch", Status=STATUS)]
        self.tray(Processors=processors)
        rows = self.run_probe()
        self.assertEqual([r["details"]["id"] for r in rows[1:]], ["0", "1"])

    def test_oob_ethernet_fabric(self):
        fabric = BASE + "Fabrics/Ethernet"
        url = fabric + "/Switches/ToR"
        switch = resource(url, SwitchType="Ethernet", Model="SN2201", SerialNumber="S01",
                          FirmwareVersion="1", TotalSwitchPorts=48)
        self.members(BASE + "Fabrics", resource(fabric, FabricType="Ethernet", Switches=ref(fabric + "/Switches")))
        self.members(fabric + "/Switches", switch)
        self.assertEqual(self.run_probe("OOB01")[0]["status"], "PASS")
        switch["Status"]["Health"] = "Critical"
        row = self.run_probe("OOB01", url)[0]
        self.assertEqual(row["status"], "FAIL")
        self.assertEqual(row["details"]["firmware"], "1")
        self.assertEqual(row["details"]["port_count"], 48)
        switch["SwitchType"] = "NVLink"
        with self.assertRaises(readonly.ReadError):
            self.run_probe("OOB01", url)

    def test_oob_chassis_no_serial(self):
        doc = resource(BASE + "Chassis/SW", ChassisType="NetworkingSwitch", Model="SN2201")
        self.members(BASE + "Chassis", doc)
        self.assertEqual(self.run_probe("OOB01")[0]["status"], "UNKNOWN")
        doc["SerialNumber"] = "T01"
        self.assertEqual(self.run_probe("OOB01")[0]["status"], "PASS")

    def setup_dpu(self):
        dpu = resource(SYS, Links={"Chassis": [ref(CARD)]}, BootProgress={"OemLastState": "OsIsRunning"})
        card = resource(CARD, Model="Bluefield 3 SmartNIC Main Card", SerialNumber="C01  ", PowerState="On",
                        ChassisType="Card", Links={"ComputerSystems": [ref(SYS)]})
        self.members(BASE + "Systems", dpu)
        self.members(BASE + "Chassis", card)
        return dpu, card

    def test_dpu_system_and_card(self):
        dpu, card = self.setup_dpu()
        for target in (BASE, SYS, CARD):
            row = self.run_probe("BF18", target)[0]
            self.assertEqual(row["status"], "PASS")
            self.assertEqual(row["details"]["arm"], "OsIsRunning")
            self.assertEqual(row["details"]["serial"], "C01")
        del dpu["Status"]
        self.assertEqual(self.run_probe("BF18")[0]["status"], "PASS")
        card["Status"]["Health"] = "Critical"
        self.assertEqual(self.run_probe("BF18")[0]["status"], "FAIL")

    def test_linked_card_failure_is_visible_even_with_complete_system_identity(self):
        dpu, card = self.setup_dpu()
        dpu.update(Model="BlueField-3", SerialNumber="C01")
        del self.docs[CARD]
        row, = self.run_probe("BF01")
        self.assertEqual(row["status"], "UNKNOWN")
        self.assertIn("不支持 GET", row["summary"])
        self.assertEqual(row["details"]["serial"], "C01")
        self.assertEqual(row["details"]["arm"], "OsIsRunning")
        dpu["Status"]["Health"] = "Critical"
        self.assertEqual(self.run_probe("BF01")[0]["status"], "FAIL")

    def test_dpu_boot_and_power(self):
        dpu, card = self.setup_dpu()
        for arm, state in (("OsStarting", "UNKNOWN"), ("OsCrashDumpInProgress", "FAIL"),
                           ("FWFaultCrashDumpIsComplete", "FAIL")):
            dpu["BootProgress"]["OemLastState"] = arm
            self.assertEqual(self.run_probe("BF03")[0]["status"], state)
        dpu["BootProgress"] = {}
        card["PowerState"] = "Off"
        self.assertEqual(self.run_probe("BF03")[0]["status"], "FAIL")

    def test_bmc_or_host_is_not_dpu(self):
        self.members(BASE + "Systems", resource(BASE + "Systems/Host", Model="GB300", SerialNumber="H01"))
        for path in (BASE, BASE + "Systems/Host", BASE + "Managers/BMC", BASE + "Chassis/Host/NetworkAdapters/BF3"):
            with self.assertRaises(readonly.ReadError):
                self.run_probe("BF09", path)

    def test_single_chassis_link_and_single_system_link(self):
        dpu, card = self.setup_dpu()
        dpu["Links"]["Chassis"] = ref(CARD)
        card["Links"]["ComputerSystems"] = ref(SYS)
        self.assertEqual(self.run_probe("BF01", CARD)[0]["status"], "PASS")
        self.assertEqual(self.run_probe("BF01", SYS)[0]["status"], "PASS")

    def test_nvlink_fabric_without_optional_processor_inventory(self):
        self.tray(Links={"ComputerSystems": [ref(BASE + "Systems/NVSwitch")]})
        self.fabric(chip(0), chip(1))
        self.assertEqual([r["status"] for r in self.run_probe()], ["PASS"] * 3)

    def test_network_card_is_not_an_oob_switch(self):
        self.members(BASE + "Chassis", resource(CARD, Model="Ethernet controller", SerialNumber="C01",
                                               ChassisType="Card"))
        with self.assertRaises(readonly.ReadError):
            self.run_probe("OOB01")

    def test_bmc_is_not_the_dpu_arm_system(self):
        self.members(BASE + "Systems", resource(BASE + "Systems/Bluefield_BMC", Model="BMC", SerialNumber="M01"))
        with self.assertRaises(readonly.ReadError):
            self.run_probe("BF01")

    def test_dpu_reports_card_alarm(self):
        _, card = self.setup_dpu()
        card["Status"]["HealthRollup"] = "Warning"
        self.assertEqual(self.run_probe("BF04")[0]["status"], "WARN")
        card.update(Model="BlueField-2")
        self.assertEqual(self.run_probe("BF04")[0]["status"], "FAIL")

    def test_unsupported_and_untrusted_link(self):
        self.tray(Switches=[ref("https://other.invalid" + FAB + "/Switches/1")])
        rows = self.run_probe()
        self.assertEqual([r["status"] for r in rows], ["PASS", "UNKNOWN", "UNKNOWN"])
        self.assertEqual(self.client._request.call_count, 2)
        self.assertNotIn("other.invalid", str(rows))
        for label, path in (("NV01", SYS), ("OOB01", SYS), ("PS01", BASE)):
            with self.assertRaises(readonly.ReadError):
                self.run_probe(label, path)


if __name__ == "__main__":
    unittest.main()
