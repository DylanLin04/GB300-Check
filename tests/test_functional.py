"""Only mocks here. No CPU pinning, device access or packets."""
import subprocess
import unittest
from unittest.mock import Mock, patch

from gb300 import modules as fn


class Functional(unittest.TestCase):
    def setUp(self):
        self.disks = [{"device": f"/dev/nvme{i}n1"} for i in range(3)]
        self.ports = [{"interface": f"p{i}"} for i in range(6)]
        self.peers = {p["interface"]: {"src": "192.0.2.1", "dst": "192.0.2.2"} for p in self.ports}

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

    def test_each_disk_missing_access_is_local_but_io_and_identity_stop(self):
        for code, reason in ((5, "permission"), (6, "unsupported"), (3, None), (4, None)):
            with self.subTest(code=code), patch.object(fn, "_bounded") as action:
                action.side_effect = [Mock(returncode=rc) for rc in (code, 0, 0)]
                rows = fn.run({"disks": self.disks}, {}, ["07_storage"])
                self.assertEqual(action.call_count, 3 if reason else 1)
                if reason:
                    self.assertEqual([r["status"] for r in rows], ["SKIP", "PASS", "PASS"])
                    self.assertEqual(rows[0]["skip_reason"], reason)
                else:
                    self.assertEqual(rows[0]["status"], "FAIL" if code == 4 else "INCOMPLETE")

    def test_inventory_skips_only_affected_devices(self):
        self.disks[1].update(skip_reason="permission", skip_note="权限不足，无法获取 SMART")
        self.ports[3].update(skip_reason="unsupported", skip_note="不支持 ethtool")
        facts = {"disks": self.disks, "ports": self.ports}
        with patch.object(fn, "_read_disk", return_value=("PASS", "ok")) as read, \
                patch.object(fn, "_ping", return_value=("PASS", "ok")) as ping:
            rows = fn.run(facts, self.peers, ["07_storage", "08_network"])
            self.assertEqual([c.args[0] for c in read.call_args_list], ["nvme0n1", "nvme2n1"])
            self.assertEqual([c.args[0] for c in ping.call_args_list], ["p0", "p1", "p2", "p4", "p5"])
            self.assertEqual([r["item"] for r in rows if r["status"] == "SKIP"], ["nvme/nvme1n1", "icmp/p3"])
            self.disks[0].update(skip_reason="identity", skip_note="身份不明")
            self.assertEqual(fn.run(facts, {}, ["07_storage"])[0]["status"], "INCOMPLETE")
            self.assertEqual(read.call_count, 2)

    def test_missing_network_command_is_not_retried(self):
        for failure, reason in ((FileNotFoundError, "missing_tool"), (PermissionError, "permission")):
            with self.subTest(failure=failure), patch.object(fn, "_bounded", side_effect=failure) as action:
                rows = fn.run({"ports": self.ports}, self.peers, ["08_network"])
                self.assertEqual(len(rows), 6)
                self.assertTrue(all(r["status"] == "SKIP" and r["skip_reason"] == reason for r in rows))
                action.assert_called_once()

    def test_missing_ping_permission_does_not_hide_no_reply(self):
        interfaces = [{"ifname": "p0", "addr_info": [{"local": "192.0.2.1"}]}]
        for rc, error, expected in ((2, b"ping: socket: Operation not permitted", "SKIP"),
                                    (2, b"other", "ERROR"), (1, b"", "FAIL")):
            with self.subTest(rc=rc, error=error), \
                    patch.object(fn, "_ip_json", side_effect=[interfaces, [{"dev": "p0"}]]), \
                    patch.object(fn, "_bounded", return_value=Mock(returncode=rc, stderr=error)) as action:
                rows = fn.run({"ports": self.ports}, self.peers, ["08_network"])
                self.assertEqual([r["status"] for r in rows], [expected] * (6 if expected == "SKIP" else 1))
                action.assert_called_once()

    def test_netlink_denied_is_distinct_from_invalid_role(self):
        with patch.object(fn, "_bounded", return_value=Mock(
                returncode=1, stderr=b"Cannot open netlink socket: Operation not permitted\n")) as action:
            rows = fn.run({"ports": self.ports}, self.peers, ["08_network"])
            self.assertEqual([r.get("skip_reason") for r in rows], ["permission"] * 6)
            action.assert_called_once()
            self.ports[1]["role"] = "bf3"
            self.peers["p1"]["role"] = "cx8"
            self.assertEqual(fn.run({"ports": self.ports}, self.peers, ["08_network"])[0]["status"], "FAIL")
            action.assert_called_once()

    def test_partial_ip_mapping_never_sends_on_standby_or_native_ib(self):
        self.ports[2].update(interface="", rdma_port="mlx5_2:1", link_layer="InfiniBand")
        self.ports[4].update(standby=True)
        with patch.object(fn, "_ping", return_value=("PASS", "ok")) as ping:
            rows = fn.run({"ports": self.ports}, {"p0": self.peers["p0"], "p4": self.peers["p4"]}, ["08_network"])
            self.assertEqual([call.args[0] for call in ping.call_args_list], ["p0"])
            self.assertEqual(len(rows), 6)
            self.assertEqual(sum(r["status"] == "SKIP" for r in rows), 5)
            self.assertIn("icmp/mlx5_2:1", {r["item"] for r in rows})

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

    def test_unreadable_numa_map_skips_page_checks_and_restores_affinity(self):
        denied = PermissionError(13, "Permission denied", "/proc/self/numa_maps")
        with patch.object(fn.os, "sched_getaffinity", create=True, return_value={0, 1}), \
                patch.object(fn.os, "sched_setaffinity", create=True) as bind, patch.object(fn, "Path") as path, \
                patch.object(fn.ctypes, "CDLL") as lib, patch.object(fn, "_one_page", side_effect=denied), \
                patch.object(fn, "_read_disk", return_value=("PASS", "ok")) as read:
            nodes = [Mock(), Mock()]
            nodes[0].name, nodes[1].name = "node0", "node1"
            path.return_value.glob.side_effect = [[node] for node in nodes]
            lib.return_value.sched_getcpu.side_effect = [0, 1]
            rows = fn.run({"disks": self.disks}, {}, ["06_memory", "07_storage"])
            self.assertEqual([r.get("skip_reason") for r in rows[:2]], ["permission"] * 2)
            bind.assert_called_with(0, {0, 1})
            self.assertEqual(read.call_count, 3)

    def test_affinity_permission_denial_and_restore_failure_differ(self):
        with patch.object(fn.os, "sched_getaffinity", create=True, side_effect=PermissionError), \
                patch.object(fn, "_read_disk", return_value=("PASS", "ok")) as read:
            rows = fn.run({"disks": self.disks}, {}, ["05_cpu", "06_memory", "07_storage"])
            self.assertEqual([r.get("skip_reason") for r in rows[:2]], ["permission"] * 2)
            self.assertEqual(read.call_count, 3)
        with patch.object(fn.os, "sched_getaffinity", create=True, return_value={0}), \
                patch.object(fn.os, "sched_setaffinity", create=True, side_effect=[None, PermissionError]), \
                patch.object(fn, "Path") as path, patch.object(fn.ctypes, "CDLL") as lib, \
                patch.object(fn, "_read_disk") as read:
            path.return_value.__truediv__.return_value.read_text.return_value = "0"
            lib.return_value.sched_getcpu.return_value = 0
            rows = fn.run({"disks": self.disks}, {}, ["05_cpu", "07_storage"])
            self.assertEqual(rows[0]["status"], "INCOMPLETE")
            read.assert_not_called()
