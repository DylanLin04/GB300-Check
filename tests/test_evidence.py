"""Check the transport boundary without running any subprocess."""
import subprocess
import unittest
from unittest.mock import patch

from gb300 import deploy as transport


class TransportTest(unittest.TestCase):
    def test_transport_errors_are_recorded(self):
        for error in (subprocess.TimeoutExpired(["ssh"], 1), FileNotFoundError()):
            with patch.object(transport.subprocess, "run", side_effect=error):
                doc = transport.fetch(0, ["tray01"])
                self.assertEqual(doc["rows"][0]["status"], "UNKNOWN")
                self.assertEqual(doc["raw"]["transport"]["error"], type(error).__name__)

    def test_read_only_payload_has_no_active_modules(self):
        payload = transport.payload("T01", "first", ["first"])
        compile(payload, "collector.py", "exec")
        for marker in (b"gpu_gemm_bench.py", b"cuLaunchKernel", b"ncclAllReduce", b"power.run", b"modules.py"):
            self.assertNotIn(marker, payload)
        active = transport.payload("T01", "first", ["first"], active={})
        compile(active, "controller.py", "exec")
        self.assertIn(b"signal.alarm(36)", active)

    def test_probe_evidence_missing_downgraded(self):
        import json
        record = dict(tray="T01", host="first", raw={}, started="t", finished="t",
                      rows=[dict(tray="T01", section="host", device="cpu", details={}, status="PASS",
                                 summary="ok", evidence=["lscpu"])])
        with patch.object(transport.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(record).encode(), b"")):
            self.assertEqual(transport.fetch(0, ["first"])["rows"][0]["status"], "UNKNOWN")
