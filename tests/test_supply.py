"""Synthetic DMTF resources. The test transport never opens a socket."""
import unittest

from gb300 import supply
from gb300.readonly import Client, ROOT, ReadError

EQUIP = ROOT + "PowerEquipment"
SHELVES = EQUIP + "/PowerShelves"
PDU = EQUIP + "/RackPDUs/1"
MAIN = PDU + "/Mains/1"
SENSOR = ROOT + "Chassis/Rack/Sensors/Input"
PSUS = ROOT + "Chassis/Shelf/PowerSubsystem/PowerSupplies"
GOOD = {"Health": "OK", "State": "Enabled"}


def link(path):
    return {"@odata.id": path}


def collection(*paths):
    return {"Members": [link(p) for p in paths], "Members@odata.count": len(paths)}


def module(serial, **attributes):
    return dict(dict(Model="AC-DC", SerialNumber=serial, FirmwareVersion="2.1",
                     Status=GOOD, LineInputStatus="Normal"), **attributes)


class Fake(Client):
    def __init__(self, path, docs):
        self.path, self.docs = path, docs
        self.origin = ("controller", 443)
        self._stop = None
        self.seen = []

    def _request(self, path):
        self.seen.append(path)
        doc = self.docs[path]
        if isinstance(doc, Exception):
            raise doc
        return {**link(path), **doc}


class Shelves(unittest.TestCase):
    def test_power_equipment_shelves_and_chassis_links(self):
        frame = SHELVES + "/1"
        chassis, subsystem = ROOT + "Chassis/Shelf", PSUS.rsplit("/", 1)[0]
        meter = PSUS + "/2/Metrics"
        client = Fake(ROOT, {
            ROOT: {"PowerEquipment": link(EQUIP)},
            EQUIP: {"PowerShelves": link(SHELVES)},
            SHELVES: collection(frame, SHELVES + "/2"),
            frame: dict(EquipmentType="PowerShelf", Links={"Chassis": [link(chassis)]}),
            chassis: dict(PowerSubsystem=link(subsystem)),
            subsystem: dict(PowerSupplies=link(PSUS)),
            PSUS: collection(PSUS + "/1", PSUS + "/2"),
            PSUS + "/1": module("sn1"),
            PSUS + "/2": module("sn2", LineInputStatus=None, Metrics=link(meter)),
            meter: {"InputPowerWatts": {"Reading": 544}, "OutputPowerWatts": {"Reading": 491}},
            SHELVES + "/2": {"PowerSupplies": link(SHELVES + "/2/PowerSupplies")},
            SHELVES + "/2/PowerSupplies": {"Members": [module("sn3")]},
        })
        head, first, second, third = supply.probe(client, "PS01")
        self.assertEqual(head["status"], "PASS")
        self.assertEqual(head["details"]["shelves"], 2)
        self.assertEqual(head["details"]["expected"], 3)
        self.assertEqual(first["device"], "PS01/01")
        self.assertEqual(first["details"]["shelf"], frame)
        self.assertEqual(second["details"]["input_w"], 544)
        self.assertEqual(second["details"]["output_w"], 491)
        self.assertEqual(third["details"]["serial"], "sn3")
        self.assertEqual(sorted(client.docs), sorted(client.seen))

    def test_legacy_embedded_and_missing_input(self):
        path = ROOT + "Chassis/1/Power"
        first = module("first", LineInputStatus=None, LineInputVoltage=220)
        first.update(link(path + "#/PowerSupplies/0"))
        other = module("second", LineInputStatus=None, PowerOutputWatts=500, PowerCapacityWatts=2000)
        client = Fake(path, {path: {"PowerSupplies": [first, other]}})
        rows = supply.probe(client, "PS02")
        self.assertEqual([r["status"] for r in rows], ["UNKNOWN", "PASS", "UNKNOWN"])
        self.assertEqual(client.seen, [path])

    def test_partial_or_wrong_count_cannot_pass(self):
        path = PSUS + "/2"
        client = Fake(PSUS, {PSUS: collection(PSUS + "/1", path, PSUS + "/3"),
                             PSUS + "/1": module("first"), path: ReadError("读取超时", ""),
                             PSUS + "/3": module("last")})
        head, first, last = supply.probe(client, "PS01")
        self.assertEqual(head["status"], "UNKNOWN")
        self.assertIsNone(head["details"]["expected"])
        self.assertEqual(head["details"]["observed"], 2)
        self.assertEqual(last["details"]["serial"], "last")
        client.docs[path] = module("middle")
        client.docs[PSUS]["Members@odata.count"] = 4
        self.assertEqual(supply.probe(client, "PS01")[0]["status"], "UNKNOWN")

    def test_distinct_input_and_health_states(self):
        for attrs, status in (
            ({"LineInputStatus": "LossOfInput"}, "FAIL"),
            ({"LineInputStatus": "OutOfRange"}, "FAIL"),
            ({"Status": {"State": "Absent"}}, "UNKNOWN"),
            ({"Status": dict(GOOD, HealthRollup="Critical")}, "FAIL"),
            ({"Status": dict(GOOD, Health="Warning")}, "WARN"),
            ({"Status": dict(GOOD, State="StandbySpare")}, "PASS"),
            ({"SerialNumber": None}, "UNKNOWN"),
        ):
            with self.subTest(attrs=attrs):
                client = Fake(PSUS, {PSUS: {"Members": [module("1", **attrs)]}})
                self.assertEqual([r["status"] for r in supply.probe(client, "PS04")], [status, status])

    def test_empty_duplicate_or_non_rectifier_never_passes(self):
        for members in ([], [module("x"), module("x")], [module("x", PowerSupplyType="DCRegulator")]):
            with self.subTest(members=members):
                client = Fake(PSUS, {PSUS: {"Members": members}})
                self.assertEqual(supply.probe(client, "PS01")[0]["status"], "UNKNOWN")


class Meter(unittest.TestCase):
    def test_no_ambiguous_mains_or_first_member_guessing(self):
        client = Fake(ROOT, {
            ROOT: {"PowerEquipment": link(EQUIP)},
            EQUIP: {"RackPDUs": link(EQUIP + "/RackPDUs")},
            EQUIP + "/RackPDUs": collection(PDU),
            PDU: {"Mains": link(PDU + "/Mains")},
            PDU + "/Mains": collection(MAIN),
            MAIN: dict(CircuitType="Mains", Status=GOOD, PowerState="On", PowerWatts={"Reading": 1234}),
        })
        result, = supply.probe(client, "A")
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["details"]["source"], MAIN)
        self.assertEqual(result["details"]["watts"], 1234)
        client.docs[PDU + "/Mains"] = collection(MAIN, PDU + "/Mains/2")
        client.docs[PDU + "/Mains/2"] = dict(CircuitType="Mains", Status=GOOD, PowerState="On")
        with self.assertRaisesRegex(ReadError, "Mains"):
            supply.probe(client, "A")

    def test_measurement_is_independent_from_live_feed(self):
        for attrs, state in (({"PowerState": "On"}, "PASS"), ({"PowerState": "Off"}, "FAIL"),
                             ({"BreakerState": "Tripped"}, "FAIL"), ({"PowerEnabled": False}, "FAIL"),
                             ({"Voltage": {"Reading": 220}}, "PASS"),
                             ({"PowerWatts": {"Reading": 0}}, "UNKNOWN"), ({}, "UNKNOWN")):
            with self.subTest(attrs=attrs):
                client = Fake(MAIN, {MAIN: dict(Status=GOOD, **attrs)})
                row, = supply.probe(client, "B")
                self.assertEqual(row["status"], state)
                self.assertNotEqual(supply.probe(client, "W")[0]["status"], "PASS")

    def test_mains_direction_and_breaker_do_not_replace_voltage_evidence(self):
        # Circuit v1.10 describes Source as flow into the PDU and Load as an output.
        doc = dict(CircuitType="Mains", PowerFlowDirection="Source", BreakerState="Normal", Status=GOOD)
        client = Fake(MAIN, {MAIN: doc})
        self.assertEqual(supply.probe(client, "A")[0]["status"], "UNKNOWN")
        doc.update(Voltage={"Reading": 0, "ReadingUnits": "V"})
        self.assertEqual(supply.probe(client, "A")[0]["status"], "UNKNOWN")
        doc.update(PowerState="On")
        self.assertEqual(supply.probe(client, "A")[0]["status"], "UNKNOWN")
        doc.update(Voltage={"Reading": 237, "ReadingUnits": "V"})
        self.assertEqual(supply.probe(client, "A")[0]["status"], "PASS")
        for direction in ("Load", "Bidirectional", "Input"):
            doc.update(PowerFlowDirection=direction)
            with self.assertRaisesRegex(ReadError, "Mains"):
                supply.probe(client, "A")

    def test_never_substitute_power_capacity_or_apparent_power(self):
        for amount in (-10, True, "12", float("nan"), 2**5000, {"ReadingUnits": "VA", "Reading": 1200}):
            row, = supply.probe(Fake(MAIN, {MAIN: dict(PowerCapacityWatts=5000,
                                                       PowerOutputWatts=400, PowerWatts=amount)}), "W")
            self.assertEqual(row["status"], "UNKNOWN")
            self.assertIsNone(row["details"]["watts"])
        for attrs in ({"PowerFlowDirection": "Load"}, {"CircuitType": "Branch"}):
            with self.assertRaises(ReadError):
                supply.probe(Fake(MAIN, {MAIN: dict(PowerWatts=22, **attrs)}), "W")

    def test_explicit_total_sensor_and_unit_conversion(self):
        doc = dict(ReadingType="Power", ReadingUnits="kW", Reading=25.75, Status=GOOD)
        client = Fake(SENSOR, {SENSOR: doc})
        row, = supply.probe(client, "W")
        self.assertEqual(row["details"]["watts"], 25750)
        self.assertEqual(row["status"], "PASS")
        for attr in (dict(ReadingType="Voltage"), dict(ReadingUnits="VA"),
                     dict(ElectricalContext="Line1"), dict(Name="OutputPower")):
            client.docs[SENSOR] = dict(doc, **attr)
            with self.assertRaises(ReadError):
                supply.probe(client, "W")
