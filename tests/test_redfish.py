"""No real fetches. Exercise the TLS call boundary and immutable sample responses."""
import json
import ssl
import threading
import time
import unittest
from unittest.mock import patch

from gb300 import redfish


class Reply:
    def __init__(self, item):
        self.status = item if type(item) is int else 200
        self.payload = item if isinstance(item, bytes) else json.dumps(item).encode()

    def read1(self, limit):
        part, self.payload = self.payload[:limit], self.payload[limit:]
        return part

    def close(self):
        pass


def link(path):
    return {"@odata.id": "/redfish/v1/" + path}


class Offline(unittest.TestCase):
    def setUp(self):
        self.url = "https://bmc.example.invalid"
        self.docs = {}
        self.tls = []
        self.raw = {}
        self.calls = []
        self.rows = {}
        self.sock = None

        def endpoint(host, port, timeout, context):
            self.tls.append((host, port, timeout, context))
            return self
        fake = patch.object(redfish.http.client, "HTTPSConnection", endpoint)
        fake.start()
        self.addCleanup(fake.stop)
        for kind in ("Systems", "Managers", "Chassis"):
            self.docs[kind] = {"Members": [link(kind + "/1")]}
            self.docs[kind + "/1"] = self.info(kind)
        self.docs["Systems/1"].update(PowerState="Off", Oem={"Password": "private"},
                                       UserName="private", HostName="private")
        for kind in ("Memory", "Storage", "Processors", "NetworkInterfaces"):
            path = "Systems/1/" + kind
            self.docs["Systems/1"][kind] = link(path)
            self.docs[path] = {"Members": [link(path + "/2")]}
            self.docs[path + "/2"] = self.info(kind)
        self.docs["Systems/1/Storage/2"]["Drives"] = [link("Chassis/C/Drives/3")]
        self.docs["Chassis/C/Drives/3"] = self.info("Disk")
        self.docs["Systems/1"]["PCIeDevices"] = [link("Chassis/C/PCIeDevices/4")]
        self.docs["Chassis/C/PCIeDevices/4"] = self.info("Adapter")

    def info(self, model):
        return dict(Model=model, SerialNumber="SN-" + model, FirmwareVersion="1.0",
                    Status={"Health": "OK", "State": "Enabled"})

    def add(self, section, device, status, summary, details, evidence):
        self.assertEqual((section, evidence), ("redfish", "redfish"))
        self.rows[device] = status, summary, details

    def connect(self):
        self.sock = self

    def settimeout(self, timeout):
        self.timeout = timeout

    def close(self):
        self.sock = None

    def request(self, method, path, headers):
        self.calls.append((method, path))
        self.path = path.removeprefix(redfish.ROOT)

    def getresponse(self):
        return Reply(self.docs.get(self.path, 404))

    def inspect(self):
        redfish.collect(self, self.url, "reader", "synthetic-key")
        return {key: row[0] for key, row in self.rows.items()}

    def test_inventory_https_and_redaction(self):
        self.docs["Managers/1"]["Revision"] = "do-not-save-synthetic-key"
        results = self.inspect()
        self.assertEqual(set(results.values()), {"PASS"})
        self.assertEqual(len(results), 9)
        self.assertEqual(self.rows["Systems01"][2]["power_state"], "Off")
        self.assertEqual(self.rows["Drives01"][2]["model"], "Disk")
        self.assertEqual(self.rows["PCIeDevices01"][2]["model"], "Adapter")
        self.assertEqual(self.tls[0][:3], ("bmc.example.invalid", 443, 5))
        self.assertTrue(self.tls[0][3].check_hostname)
        self.assertEqual(self.tls[0][3].verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual({method for method, _ in self.calls}, {"GET"})
        for secret in ("reader", "synthetic-key", "private", "Authorization", "Basic "):
            self.assertNotIn(secret, str((self.raw, self.rows)))

    def test_ipv6_literals_have_one_origin_but_other_ports_and_hosts_are_rejected(self):
        origin = redfish._origin("https://[FD00:0:0:0:0:0:0:1]:443")
        self.assertEqual(origin, ("fd00::1", 443))
        path = redfish.ROOT + "Systems/1"
        ref = {"@odata.id": "https://[fd00::1]" + path}
        self.assertEqual(redfish._path(ref, origin, "Systems", True), path)
        for authority in ("[FD00::2]", "[fd00::1]:8443", "[fd00::1]other", "[fd00::1]:"):
            with self.subTest(authority=authority), self.assertRaises(ValueError):
                redfish._path({"@odata.id": "https://" + authority + path}, origin, "Systems", True)

    def test_only_fixed_paths_and_origin(self):
        for uri in ("http://bmc.example.invalid", "https://user@host", "https://host/x",
                    "https://host?query", "https://host#fragment", "https://host:99999",
                    "https://host:0", "https://host/ ", "https://host\\path"):
            self.url = uri
            self.assertEqual(self.inspect(), {"access": "UNKNOWN"})
        self.assertFalse(self.tls)
        self.url = "https://bmc.example.invalid"
        for address in ("https://other.example.invalid/redfish/v1/Systems/1",
                        "//other.invalid/redfish/v1/Systems/1",
                        "/redfish/v1/Systems/1/Actions/Reset", "/redfish/v1/Systems/..",
                        "/redfish/v1/Systems/%2e%2e", "/redfish/v1/Managers/2",
                        "/redfish/v1/Systems/1?access=secret", "/redfish/v1/Systems/2#x"):
            self.docs["Systems"] = {"Members": [{"@odata.id": address}]}
            self.calls.clear()
            self.assertIn("UNKNOWN", self.inspect().values())
            self.assertTrue(all(p in ("/redfish/v1/Managers", "/redfish/v1/Systems",
                                      "/redfish/v1/Managers/1") for _, p in self.calls))

    def test_denied_controller_is_not_retried(self):
        for code, note in ((401, "认证未通过"), (403, "只读权限不足")):
            with self.subTest(code=code):
                self.calls.clear()
                self.docs["Managers"] = code
                self.assertEqual(self.inspect(), {"access": "SKIP"})
                self.assertEqual(len(self.calls), 1)
                self.assertIn(note, self.rows["access"][1])
                self.assertEqual(self.raw["redfish"][0]["details"], {
                    "skip_reason": "permission", "http_status": code, "resource": "Managers"})
                self.assertNotIn("synthetic-key", str((self.raw, self.rows)))

    def test_denial_retains_prior_findings(self):
        self.docs["Systems/1"]["Status"]["Health"] = "Critical"
        self.docs["Systems/1/Memory"] = 403
        result = self.inspect()
        self.assertEqual(result["Managers01"], "PASS")
        self.assertEqual(result["Systems01"], "FAIL")
        self.assertEqual(result["access"], "SKIP")
        self.assertEqual(self.calls[-1], ("GET", "/redfish/v1/Systems/1/Memory"))

    def test_unsupported_queries_do_not_hide_other_devices(self):
        self.docs["Systems/1/Memory"] = 405
        self.docs["Systems/1/Processors/2"] = 501
        self.docs["Chassis/C/Drives/3"]["Status"]["Health"] = "Critical"
        result = self.inspect()
        self.assertEqual(result["NetworkInterfaces01"], "PASS")
        self.assertEqual(result["Drives01"], "FAIL")
        self.assertNotIn("UNKNOWN", result.values())
        skipped = [row for row in self.rows.values() if row[0] == "SKIP"]
        self.assertEqual(len(skipped), 2)
        self.assertEqual({row[2]["http_status"] for row in skipped}, {405, 501})
        for _, summary, details in skipped:
            self.assertIn("不支持", summary)
            self.assertEqual(details["skip_reason"], "unsupported")

    def test_missing_reference_and_controller_error_are_unknown(self):
        self.docs["Systems/1/Memory/2"] = 404
        self.docs["Systems/1/Processors"] = 503
        result = self.inspect()
        self.assertIn("UNKNOWN", result.values())
        self.assertNotIn("SKIP", result.values())
        self.assertEqual(result["Drives01"], "PASS")

    def test_redirect_and_response_limits(self):
        self.docs["Managers"] = 302
        self.docs["Systems"] = b" " * redfish.MAX_BYTES + b"{}"
        self.calls.clear()
        self.assertEqual(set(self.inspect().values()), {"UNKNOWN"})
        self.assertEqual(len(self.calls), 2)

    def test_duplicate_links_and_invalid_types(self):
        self.docs["Systems"]["Members"].append(link("Systems/1"))
        self.docs["Systems/1/Processors/2"]["Model"] = 25
        result = self.inspect()
        self.assertEqual(result["Systems/gap1"], "UNKNOWN")
        self.assertEqual(result["Processors01"], "UNKNOWN")
        self.assertEqual(self.calls.count(("GET", "/redfish/v1/Systems/1")), 1)

    def test_ambiguous_or_wrong_resource_cannot_supply_evidence(self):
        key = "Systems/1/Memory/2"
        info = self.docs[key]
        for reply in (dict(info, **link("Systems/1/Memory/3")), dict(info, error={}),
                      b'{"Model":"RAM","SerialNumber":"1","Status":{"Health":"Critical","Health":"OK","State":"Enabled"}}',
                      dict(info, reading=float("nan"))):
            with self.subTest(reply=reply):
                self.rows.clear()
                self.docs[key] = reply
                result = self.inspect()
                self.assertEqual(result["Memory/gap1"], "UNKNOWN")
                self.assertNotIn("Memory01", result)
                self.assertEqual(result["Drives01"], "PASS")

    def test_reject_member_of_different_collection(self):
        other = "Systems/2/Memory/1"
        self.docs["Systems/1/Memory"]["Members"] = [link(other)]
        self.docs[other] = self.info("Memory")
        result = self.inspect()
        self.assertEqual(result["Memory/gap1"], "UNKNOWN")
        self.assertNotIn(("GET", redfish.ROOT + other), self.calls)
        self.assertEqual(result["Storage01"], "PASS")

    def test_capped_walk(self):
        with patch.object(redfish, "MAX_REQUESTS", 4):
            result = self.inspect()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(result["access"], "UNKNOWN")

    def test_multi_board_inventory_with_pagination(self):
        def populate(path, size):
            entries = [link(f"{path}/{i}") for i in range(size)]
            for i in range(size):
                self.docs[f"{path}/{i}"] = self.info(f"Model-{i}")
            self.docs[path] = {"Members": entries, "Members@odata.count": size}
            return entries

        boards = populate("Chassis", 18)
        self.docs["Systems/1"]["Links"] = {"Chassis": boards[:1]}
        populate("Systems/1/Processors", 6)
        populate("Systems/1/Memory", 24)
        path = "Chassis/0/PCIeDevices"
        devices = populate(path, 48)
        self.docs["Chassis/0"]["PCIeDevices"] = link(path)
        self.docs["Systems/1"]["PCIeDevices"] = devices[:12]
        self.docs[path].update({"Members": devices[:16],
                                "Members@odata.nextLink": self.url + redfish.ROOT + path + "?$skip=16&$top=16"})
        self.docs[path + "?$skip=16&$top=16"] = {"Members": devices[16:32], "Members@odata.count": 48,
                                                "Members@odata.nextLink": "?%24skiptoken=cursor-2"}
        self.docs[path + "?%24skiptoken=cursor-2"] = {"Members": devices[32:]}
        result = self.inspect()
        self.assertEqual(set(result.values()), {"PASS"})
        self.assertGreater(len(self.calls), 100)
        self.assertEqual(len(set(self.calls)), len(self.calls))
        for kind, count in (("Chassis", 18), ("Processors", 6), ("Memory", 24), ("PCIeDevices", 48)):
            self.assertEqual(sum(d.startswith(kind) for d in result), count)

    def test_invalid_next_links_never_requested(self):
        for uri in ("https://other.invalid/redfish/v1/Chassis?$skip=1", "/redfish/v1/Systems?$skip=1",
                    "/redfish/v1/Chassis/1/Actions/Reset?$skip=1", "?$skip=1&foo=bar", "?$skip=abc",
                    "?$skip=1&$skip=2", "?$top=3", "?$skip=1\r\nBad: header", "?$skiptoken=..%2F..",
                    42):
            with self.subTest(uri=uri):
                self.calls.clear()
                self.rows.clear()
                self.docs["Chassis"]["Members@odata.nextLink"] = uri
                self.assertEqual(self.inspect()["Chassis/gap1"], "UNKNOWN")
                self.assertFalse(any("?" in p for _, p in self.calls))
                self.assertNotIn("Bad: header", str(self.rows))

    def test_empty_daughterboard_is_distinct_from_missing_device_class(self):
        self.docs["Chassis/1"]["Drives"] = link("Chassis/1/Drives")
        self.docs["Chassis/1/Drives"] = {"Members": [], "Members@odata.count": 0}
        self.assertEqual(set(self.inspect().values()), {"PASS"})
        del self.docs["Systems/1/Storage/2"]["Drives"]
        self.rows.clear()
        self.assertEqual(self.inspect()["Drives/gap1"], "UNKNOWN")

    def test_duplicate_pages_and_total_mismatch(self):
        page = "Chassis?$skip=1"
        self.docs["Chassis"]["Members@odata.nextLink"] = redfish.ROOT + page
        self.docs["Chassis"]["Members@odata.count"] = 3
        self.docs["Chassis/2"] = self.info("board2")
        for tail in ({"Members@odata.nextLink": "?$skip=1"}, {"Members": [link("Chassis/1")]}, {}):
            with self.subTest(tail=tail):
                self.calls.clear()
                self.rows.clear()
                self.docs[page] = {"Members": [link("Chassis/2")], **tail}
                self.assertEqual(self.inspect()["Chassis/gap1"], "UNKNOWN")
                self.assertEqual(self.calls.count(("GET", redfish.ROOT + page)), 1)

    def test_member_cap_spans_pages_and_retains_findings(self):
        self.docs["Chassis/1"]["Status"]["Health"] = "Critical"
        self.docs["Chassis"]["Members@odata.nextLink"] = "?$skip=1"
        self.docs["Chassis?$skip=1"] = {"Members": [link("Chassis/2"), link("Chassis/3")]}
        self.docs["Chassis/2"] = self.info("board2")
        with patch.dict(redfish.LIMITS, {"Chassis": 2}):
            result = self.inspect()
        self.assertEqual(result["Chassis/gap1"], "UNKNOWN")
        self.assertEqual(result["Chassis01"], "FAIL")
        self.assertEqual(result["Chassis02"], "PASS")
        self.assertNotIn(("GET", redfish.ROOT + "Chassis/3"), self.calls)

    def test_aggregate_byte_cap(self):
        with patch.object(redfish, "MAX_TOTAL_BYTES", len(Reply(self.docs["Managers"]).payload)):
            self.assertEqual(self.inspect(), {"access": "UNKNOWN"})
        self.assertEqual(len(self.calls), 2)

    def test_single_timeout_preserves_other_results(self):
        original = self.getresponse

        def slow_device():
            if self.path == "Systems/1/Memory/2":
                raise TimeoutError
            return original()

        with patch.object(self, "getresponse", slow_device):
            result = self.inspect()
        self.assertEqual(result["Memory/gap1"], "UNKNOWN")
        self.assertEqual(result["Drives01"], "PASS")
        self.assertEqual(self.calls.count(("GET", redfish.ROOT + "Systems/1/Memory/2")), 1)

    def test_timeout(self):
        wait = threading.Event()
        try:
            with patch.object(redfish, "TIME_LIMIT", 0.02), patch.object(self, "connect", lambda: wait.wait(2)):
                start = time.monotonic()
                self.assertIn("UNKNOWN", self.inspect().values())
                self.assertLess(time.monotonic() - start, 1)
        finally:
            wait.set()

    def test_status_unknown_and_faults(self):
        self.docs["Systems/1/Memory/2"]["Status"]["HealthRollup"] = "Critical"
        self.docs["Chassis/C/Drives/3"]["Status"]["Health"] = "Warning"
        del self.docs["Systems/1/Processors/2"]["Status"]
        self.docs["Systems/1/NetworkInterfaces/2"]["Status"]["State"] = "Disabled"
        del self.docs["Managers/1"]["FirmwareVersion"]
        result = self.inspect()
        self.assertEqual(result["Memory01"], "FAIL")
        self.assertEqual(result["Drives01"], "WARN")
        self.assertEqual(result["Processors01"], "UNKNOWN")
        self.assertEqual(result["Managers01"], "UNKNOWN")
        self.assertEqual(result["NetworkInterfaces01"], "UNKNOWN")
