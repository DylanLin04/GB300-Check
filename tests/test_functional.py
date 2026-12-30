"""Only mocks here. No CPU pinning, device access or packets."""
import subprocess
import unittest
from unittest.mock import Mock, patch

from gb300 import modules as fn


class Functional(unittest.TestCase):
    def test_disk_path_and_permission(self):
        with patch.object(fn, "_bounded", return_value=Mock(returncode=5)) as action:
            for invalid in ("sda", "nvme0n1p1", "../nvme0n1", "/dev/nvme0n1;id", "nvme0n1\n"):
                self.assertEqual(fn._read_disk(invalid, 1)[0], "SKIP")
            action.assert_not_called()
            self.assertEqual(fn._read_disk("nvme0n1", 1)[0], "SKIP")
            cmd = action.call_args.args[0]
            self.assertEqual(cmd[-1], "/dev/nvme0n1")
            self.assertIn("os.O_RDONLY", cmd[-2])
            self.assertIn("os.O_NOFOLLOW", cmd[-2])
            self.assertEqual(cmd[-2].count("os.preadv("), 1)
            self.assertNotIn("os.write", cmd[-2])

    def test_network_rejects_local_and_wrong_route(self):
        peers = {"src": "192.0.2.1", "dst": "192.0.2.2"}
        interfaces = [{"ifname": "p0", "addr_info": [{"local": peers["src"]}]}]
        with patch.object(fn, "_ip_json") as lookup, patch.object(fn, "_bounded") as call:
            self.assertEqual(fn._ping("p0", dict(peers, dst="224.0.0.1"), 1)[0], "SKIP")
            lookup.side_effect = [interfaces, [{"dev": "p1"}]]
            self.assertEqual(fn._ping("p0", peers, 1)[0], "INCOMPLETE")
            lookup.side_effect = [interfaces + [{"ifname": "p1", "addr_info": [{"local": peers["dst"]}]}]]
            self.assertEqual(fn._ping("p0", peers, 1)[0], "INCOMPLETE")
            call.assert_not_called()
            call.return_value = Mock(returncode=0)
            lookup.side_effect = [interfaces, [{"dev": "p0"}]]
            self.assertEqual(fn._ping("p0", peers, 1)[0], "PASS")
            args = call.call_args.args[0]
            self.assertEqual(args[args.index("-c") + 1], "1")
            call.assert_called_once()

    def test_invalid_coverage_and_timeout_stop_before_next_action(self):
        disks = [{"device": f"/dev/nvme{i}n1"} for i in range(3)]
        ports = [{"interface": f"p{i}"} for i in range(6)]
        with patch.object(fn, "_read_disk", side_effect=subprocess.TimeoutExpired("read", 1)) as read, \
                patch.object(fn, "_ping") as ping:
            for bad in (disks + [disks[0]], disks[:2], [*disks[:2], disks[0]]):
                result = fn.run({"disks": bad}, {}, ["07_storage"])
                self.assertEqual(result[0]["status"], "INCOMPLETE")
            read.assert_not_called()
            result = fn.run({"disks": disks, "ports": ports}, {p["interface"]: {} for p in ports},
                            ["07_storage", "08_network"])
            read.assert_called_once()
            ping.assert_not_called()
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["status"], "INCOMPLETE")

    def test_affinity_restored_even_when_mapping_fails(self):
        with patch.object(fn.os, "sched_getaffinity", create=True, return_value={0, 1}), \
                patch.object(fn.os, "sched_setaffinity", create=True) as bind, patch.object(fn, "Path") as path, \
                patch.object(fn.ctypes, "CDLL") as lib, patch.object(fn, "_one_page", side_effect=OSError) as page:
            path.return_value.__truediv__.return_value.read_text.return_value = "0-1"
            node = Mock()
            node.name = "node0"
            path.return_value.glob.return_value = [node]
            lib.return_value.sched_getcpu.return_value = 0
            result = fn._cores_and_memory(float("inf"), ["05_cpu", "06_memory"])
            self.assertEqual(bind.call_count, 2)
            bind.assert_called_with(0, {0, 1})
            page.assert_called_once_with(0)
            self.assertEqual(result[1]["status"], "INCOMPLETE")
