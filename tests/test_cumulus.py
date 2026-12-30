"""Representative NVUE operational tables, with SSH intercepted before launch."""
import subprocess
import unittest
from unittest.mock import patch

from gb300 import cumulus
from gb300.readonly import ReadError


class Cumulus(unittest.TestCase):
    def setUp(self):
        self.docs = {
            "nv show platform": """              operational
-------------  ----------------
manufacturer   NVIDIA
product-name   MSN2201
serial-number  TEST001
""",
            "nv show system health": """            operational  applied
----------  -----------  -------
status      OK
status-led  green

Health issues
================
No Data
""",
            "nv show interface": """Interface  State Speed  MTU   Type  Remote Host
eth0        up    1G     1500  eth   private-name
swp1        up    1G     1500  swp   private-name
swp2        down         1500  swp
swp3s0      up    10G    1500  swp   private-name
""",
            "nv show system version": "kernel    6.1.0-cl-1-amd64\nimage     5.10.0.0021",
            "nv show platform firmware": """Name  Actual FW    Part Number  FW Source
BIOS  1.13.0-1     SPEC         default
BMC   1.3.2        OTHER        default
""",
        }
        stub = patch.object(cumulus.subprocess, "run", side_effect=self.run_ssh)
        self.run_mock = stub.start()
        self.addCleanup(stub.stop)

    def run_ssh(self, argv, **opts):
        self.assertEqual(argv[0], "ssh")
        for option in ("-T", "BatchMode=yes", "StrictHostKeyChecking=yes",
                       "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes"):
            self.assertIn(option, argv)
        self.assertEqual(argv[-2], "rack-oob-01")
        self.assertNotIn("shell", opts)
        self.assertLessEqual(opts["timeout"], 6)
        self.assertEqual(opts["stdin"], subprocess.DEVNULL)
        response = self.docs[argv[-1]]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, tuple):
            rc, stderr = response
            return subprocess.CompletedProcess(argv, rc, b"", stderr)
        return subprocess.CompletedProcess(argv, 0, response.encode(), b"")

    def inspect(self):
        row, = cumulus.probe("rack-oob-01", "OOB01")
        self.assertEqual(row["device"], "OOB01")
        self.assertNotIn("private-name", str(row))
        return row

    def test_only_show_commands_and_no_neighbours(self):
        row = self.inspect()
        self.assertEqual(row["status"], "PASS")
        detail = row["details"]
        self.assertEqual((detail["model"], detail["serial"], detail["bios"], detail["bmc"]),
                         ("MSN2201", "TEST001", "1.13.0-1", "1.3.2"))
        self.assertEqual(detail["os_version"], "5.10.0.0021")
        self.assertEqual((detail["ports_up"], detail["port_count"], detail["ports_down"]), (2, 3, ["swp2"]))
        self.assertEqual([c.args[0][-1] for c in self.run_mock.call_args_list], list(self.docs))

    def test_not_ok_is_a_fault_even_if_another_command_fails(self):
        self.docs["nv show system health"] = "status      Not OK\nstatus-led  amber\n"
        self.docs["nv show system version"] = (1, b"invalid choice: private-name")
        row = self.inspect()
        self.assertEqual(row["status"], "FAIL")
        self.assertIn("Not OK", row["summary"])
        self.assertIn("不支持", row["summary"])
        self.assertEqual(row["details"]["bios"], "1.13.0-1")

    def test_later_version_and_colour(self):
        self.docs["nv show system version"] = "product-release   5.18.0\nimage\n  build-id     5.18.0.001"
        self.docs["nv show system health"] = "status    \x1b[4mOK\x1b[0m\nstatus-led   amber"
        row = self.inspect()
        self.assertEqual(row["status"], "WARN")
        self.assertEqual(row["details"]["os_version"], "5.18.0")

    def test_ssh_success_without_evidence_does_not_pass(self):
        for command, reply in (("nv show platform", "product-name  VX\nserial-number  x"),
                               ("nv show platform", "product-name  X\nserial-number  N/A"),
                               ("nv show system health", "status   OK\nstatus   OK"),
                               ("nv show interface", "eth0  up\nswp1 down"),
                               ("nv show interface", "swp1 up\nswp1 down"),
                               ("nv show platform firmware", "")):
            with self.subTest(command=command), patch.dict(self.docs, {command: reply}):
                self.assertEqual(self.inspect()["status"], "UNKNOWN")

    def test_denied_missing_and_timeout(self):
        for failure, reason in (((255, b"Permission denied (private-name)"), "permission"),
                                ((255, b"Host key verification failed"), "prerequisite"),
                                ((127, b"nv: command not found"), "missing_tool"),
                                (FileNotFoundError(), "missing_tool"),
                                (subprocess.TimeoutExpired("ssh", 2), "")):
            self.docs["nv show platform"] = failure
            self.run_mock.reset_mock()
            with self.subTest(failure=failure), self.assertRaises(ReadError) as err:
                self.inspect()
            self.assertEqual(err.exception.reason, reason)
            self.assertNotIn("private-name", str(err.exception))
            self.assertEqual(self.run_mock.call_count, 1)

    def test_bad_alias_or_expired_deadline(self):
        for host in ("-l", "user@host", "host;id", "alias\n", "host:22", "a -o Show"):
            with self.assertRaises(ReadError):
                cumulus.probe(host, "OOB01")
        with patch.object(cumulus, "TIME_LIMIT", 0):
            with self.assertRaises(ReadError):
                self.inspect()
        self.assertFalse(self.run_mock.called)
