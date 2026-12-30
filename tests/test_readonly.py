"""Simulated controller replies; no connection is made."""
import json
import ssl
import threading
import time
import unittest
from unittest.mock import patch

from gb300 import readonly as ro


URL = "https://rack.example.invalid:8443"
PATH = ro.ROOT + "PowerEquipment/PowerShelves/1/PowerSupplies"


def link(path):
    return {"@odata.id": path}


class Response:
    def __init__(self, value):
        self.status = value if type(value) is int else 200
        self.data = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.closed = False

    def read1(self, n):
        first, self.data = self.data[:n], self.data[n:]
        return first

    def close(self):
        self.closed = True


class ReadOnly(unittest.TestCase):
    def setUp(self):
        self.calls, self.replies, self.sock = [], {}, None
        self.endpoint = patch.object(ro.http.client, "HTTPSConnection", return_value=self)
        self.connection = self.endpoint.start()
        self.addCleanup(self.endpoint.stop)
        self.client = self.open_client()
        self.addCleanup(self.client.close)

    def open_client(self):
        return ro.Client(URL + PATH, "reader", "synthetic-test")

    def close(self):
        self.sock = None

    def connect(self):
        self.sock = self

    def settimeout(self, value):
        self.timeout = value

    def request(self, method, path, headers):
        self.calls.append((method, path, headers["Authorization"].startswith("Basic ")))
        self.path = path

    def getresponse(self):
        raw = self.replies.get(self.path, 404)
        if isinstance(raw, Exception):
            raise raw
        return Response(raw)

    def test_accepted_resources(self):
        for name in ("", "/", "/redfish/v1", ro.ROOT):
            self.assertEqual(ro.location(URL + name), (("rack.example.invalid", 8443), ro.ROOT))
        for branch in ("Chassis/NVSwitch_0", "Chassis/1/Power", "Chassis/1/PowerSubsystem/PowerSupplies/2/Metrics",
                       "Systems/BF3/Processors/ARM", "Chassis/2/NetworkAdapters/BF3", "Fabrics/1/Switches/S0/Ports",
                       "Chassis/1/Processors/1", "PowerEquipment/RackPDUs/1/Mains/AC1/Metrics",
                       "PowerEquipment/PowerShelves/2/PowerSupplies/1", "Chassis/1/Sensors/ACInput"):
            address = ro.ROOT + branch
            self.assertEqual(ro.location(URL + address)[1], address)
        self.assertEqual(ro.location("https://[2001:db8::1]")[0], ("2001:db8::1", 443))
        self.assertEqual(self.client.path, PATH)
        self.assertFalse(self.calls)

    def test_reject_invalid_origin_and_invalid_credentials(self):
        for ref in ("", None, "//device", "http://device", "https://device:70000", "https://a:b@device",
                    "https://device?user=1", "https://host/#", URL + "/other", URL + "/redfish/v1/AccountService"):
            with self.subTest(ref=ref), self.assertRaises(ro.ReadError):
                ro.location(ref)
        for user, password in (("bad:user", "abc"), ("", "abc"), ("reader", ""), ("u", "x\n"), (None, None)):
            with self.assertRaises(ro.ReadError):
                ro.Client(URL, user, password)
        self.assertEqual(self.connection.call_count, 1)

    def test_https_get_only_verified(self):
        self.assertEqual(self.connection.call_args.args, ("rack.example.invalid", 8443))
        context = self.connection.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.replies[PATH] = {"Members": [link(URL + PATH + "/1")], "Members@odata.count": 1}
        self.replies[PATH + "/1"] = {"Id": "1", "SerialNumber": "AC-1"}
        self.assertEqual(self.client.members(dict(link(PATH), Name="PSUs")), [self.replies[PATH + "/1"]])
        self.assertEqual(self.calls, [("GET", PATH, True), ("GET", PATH + "/1", True)])

    def test_never_follow_unsafe_links(self):
        for ref in ("https://other.invalid" + PATH, "https://rack.example.invalid" + PATH, "//other.invalid" + PATH,
                    PATH + "/../2", PATH + "/%2e%2e", PATH + "/1?x=1", PATH + "/1/Actions/Reset",
                    PATH + "/1/Oem", PATH + "/1#secret", PATH + "/1\r\n", PATH + "/Actions",
                    "/redfish/v1/SessionService/Sessions", "/redfish/v1/Systems/1/Arbitrary",
                    "/redfish/v1/Systems//Processors", "/redfish/v1/Systems/1//", "/redfish/v1//",
                    "https://reader@rack.example.invalid:8443" + PATH, ""):
            with self.subTest(ref=ref), self.assertRaises(ro.ReadError):
                self.client.get(link(ref))
        self.assertFalse(self.calls)

    def test_paginated_inline_and_linked(self):
        self.replies[PATH] = {"Members": [dict(link(PATH + "/1"), Id="a", Status={"Health": "OK"})],
                              "Members@odata.count": 3, "Members@odata.nextLink": URL + PATH + "?$skip=1"}
        self.replies[PATH + "?$skip=1"] = {"Members": [link(PATH + "/2")], "@odata.nextLink": "?%24skiptoken=c"}
        self.replies[PATH + "/2"] = {"Id": "b"}
        self.replies[PATH + "?%24skiptoken=c"] = {"Members": [{"Id": "c"}]}
        result = self.client.members(PATH)
        self.assertEqual([item["Id"] for item in result], ["a", "b", "c"])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.client.members(result), result)
        self.assertEqual(len(self.calls), 4)

    def test_bad_pagination_and_identity_preserve_prior_findings(self):
        first = {"Id": 1, "Status": {"Health": "Critical"}}
        for more in ({"Members@odata.count": 2}, {"Members@odata.count": False},
                     {"Members": [first, link(ro.ROOT + "Managers/a")]},
                     {"Members": [first, {"Id": "1"}]},
                     {"Members@odata.nextLink": URL + PATH + "/Actions/Reset?$skip=1"},
                     {"Members@odata.nextLink": "https://other.invalid" + PATH + "?$skip=1"},
                     {"Members@odata.nextLink": "?$skip=1&$top=2&hidden=value"}):
            with self.subTest(more=more):
                self.calls.clear()
                self.replies[PATH] = {"Members": [first], **more}
                with self.assertRaises(ro.ReadError) as error:
                    self.client.members(PATH)
                self.assertEqual(error.exception.partial, [first])
                self.assertEqual(len(self.calls), 1)

    def test_duplicate_status_is_partial_evidence_without_repeat_get(self):
        first = dict(link(PATH + "/1"), Id="1", Status={"Health": "OK"})
        for second in (dict(link(PATH + "/2"), Id="1", Status={"Health": "Critical"}),
                       dict(link(PATH + "/1"), Id="2", PowerState="Off")):
            with self.subTest(second=second):
                self.calls.clear()
                self.replies[PATH] = {"Members": [first, second]}
                with self.assertRaisesRegex(ro.ReadError, "重复") as error:
                    self.client.members(PATH)
                self.assertEqual(error.exception.partial, [first, second])
                self.assertEqual(len(self.calls), 1)

    def test_partial_collection_skips_failed_request_and_keeps_readable_siblings(self):
        self.replies[PATH] = {"Members": [link(PATH + "/" + str(i)) for i in range(4)]}
        self.replies[PATH + "/0"] = {"Id": 0}
        self.replies[PATH + "/1"] = 405
        self.replies[PATH + "/2"] = TimeoutError("synthetic-test")
        self.replies[PATH + "/3"] = {"Id": 3}
        with self.assertRaises(ro.ReadError) as error:
            self.client.members(PATH)
        self.assertEqual(error.exception.partial, [{"Id": 0}, {"Id": 3}])
        self.assertEqual(error.exception.reason, "")
        self.assertNotIn("synthetic-test", str(error.exception))

    def test_http_errors_tls_and_malformed_data(self):
        for value, reason in ((404, "unsupported"), (501, "unsupported"), (500, ""), (302, ""),
                              (ssl.SSLCertVerificationError("synthetic-test"), "prerequisite"),
                              (OSError("synthetic-test"), ""), (b"{", ""), (b'{"power":1,"power":2}', ""),
                              (b'{"power":1e999}', ""), (b'{"power":NaN}', ""), ([], ""),
                              ({"error": {"reason": "synthetic-test"}}, ""), (link(ro.ROOT + "Managers"), "")):
            with self.subTest(value=value):
                self.replies[PATH] = value
                with self.assertRaises(ro.ReadError) as error:
                    self.client.get(PATH)
                self.assertEqual(error.exception.reason, reason)
                self.assertNotIn("synthetic-test", str(error.exception))
        self.assertTrue(all(path == PATH for _, path, _ in self.calls))

    def test_denial_stops_other_requests(self):
        for status in (401, 403):
            self.calls.clear()
            client = self.open_client()
            self.replies[PATH + "/1"] = status
            with self.assertRaises(ro.ReadError) as error:
                client.members([{"Id": 0}, link(PATH + "/1"), link(PATH + "/2")])
            self.assertEqual(error.exception.partial, [{"Id": 0}])
            self.assertEqual(error.exception.reason, "permission")
            with self.assertRaises(ro.ReadError):
                client.get(PATH)
            self.assertEqual(len(self.calls), 1)
            client.close()

    def test_request_count_byte_page_and_member_bounds(self):
        self.replies[PATH] = {"Members": [link(PATH + "/1"), link(PATH + "/2")],
                              "Members@odata.nextLink": "?$skip=2"}
        self.replies[PATH + "/1"] = {"Id": "a"}
        self.replies[PATH + "/2"] = {"Id": "b"}
        for bound, limit, calls in (("MAX_REQUESTS", 1, 1), ("MAX_TOTAL", 3, 1), ("MAX_BYTES", 4, 1),
                                    ("MAX_PAGES", 1, 3), ("MAX_MEMBERS", 1, 2)):
            self.calls.clear()
            with self.subTest(bound=bound), patch.object(ro, bound, limit):
                client = self.open_client()
                with self.assertRaises(ro.ReadError):
                    client.members(PATH)
                self.assertEqual(len(self.calls), calls)
                client.close()

    def test_slow_connect_is_stopped_before_request(self):
        latch = threading.Event()
        try:
            with patch.object(ro, "TIME_LIMIT", 0.05), patch.object(self, "connect", lambda: latch.wait(2)):
                start = time.monotonic()
                with self.assertRaises(ro.ReadError):
                    self.open_client().get(PATH)
                self.assertLess(time.monotonic() - start, 1)
        finally:
            latch.set()
        self.assertFalse(self.calls)

    def test_clean(self):
        self.assertEqual(ro.clean("  BF3 "), "BF3")
        for value in (None, 42, "", "x\ny", "unknown", "none", "N/A", "X" * 161):
            self.assertEqual(ro.clean(value), "")
