"""Offline module dispatch checks using synthetic tray facts."""
import json
import subprocess
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gb300 import modules, power, session
from gb300.worker import Context


class SelectedModules(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("subprocess.Popen", side_effect=AssertionError("禁止访问真实设备")))
        self.boot = stack.enter_context(patch.object(Context, "read", return_value="boot-01"))
        self.guard = stack.enter_context(patch.object(power, "guard", return_value=""))
        self.tiny = stack.enter_context(patch.object(power, "tiny_once", return_value=("PASS", "ok", {})))
        self.host = Mock(return_value=[dict(item="cpu/core0", status="PASS", detail="ok")])
        self.plan = dict(authorized=True, uuids=[f"GPU-{i}" for i in range(4)], boot="boot-01", facts={}, peers={})

    def run_plan(self, **changes):
        ctx = Context("T01", "tray01", ["tray01"])
        return power.run(ctx, SimpleNamespace(run=self.host), "", dict(self.plan, **changes))["rows"]

    def test_plan_requires_explicit_unique_active_modules(self):
        for fields in ({}, {"modules": None}, {"modules": []}, {"modules": ["00_env", "03_power"]},
                       {"modules": "01_gpu"}, {"modules": ["01_gpu", "01_gpu"]},
                       {"modules": ["01_gpu", "04"]}, {"modules": ["anything"]},
                       {"modules": ["01_gpu"], "authorized": False}):
            with self.subTest(fields=fields):
                self.assertEqual(self.run_plan(**fields)[0]["device"], "stop")
        for action in (self.boot, self.guard, self.tiny, self.host):
            action.assert_not_called()

    def test_only_matrix(self):
        rows = self.run_plan(modules=["00_env", "01_gpu"])
        self.assertEqual([row["device"] for row in rows], [f"GPU{i}" for i in range(4)])
        self.assertEqual([c.args[2:4] for c in self.tiny.call_args_list],
                         [("matrix", [uid]) for uid in self.plan["uuids"]])
        self.host.assert_not_called()

    def test_only_collective(self):
        rows = self.run_plan(modules=["02_comm_nvlink", "03_power"])
        self.assertEqual([r["device"] for r in rows], ["NCCL"])
        self.tiny.assert_called_once()
        self.assertEqual(self.tiny.call_args.args[2:4], ("nccl", self.plan["uuids"]))
        self.host.assert_not_called()

    def test_host_only_skips_gpu_actions(self):
        self.run_plan(modules=["00_env", "05_cpu"])
        self.host.assert_called_once_with({}, {}, ["00_env", "05_cpu"])
        self.tiny.assert_not_called()

    def test_host_failure_retained_without_blocking_other_modules(self):
        self.host.return_value = [dict(item="memory/node0", status="FAIL", detail="mismatch")]
        rows = self.run_plan(modules=["01_gpu", "02_comm_nvlink", "06_memory"])
        self.assertEqual(rows[0]["status"], "FAIL")
        self.assertEqual(rows[-1]["device"], "NCCL")
        self.assertEqual(self.tiny.call_count, 5)

    def test_unclassified_host_skip_allows_guarded_matrix(self):
        self.host.return_value = [dict(item="nvme/nvme0n1", status="SKIP", detail="permission")]
        rows = self.run_plan(modules=["07_storage", "01_gpu"])
        self.assertEqual(rows[0]["status"], "SKIP")
        self.assertEqual(rows[-1]["device"], "GPU3")
        self.assertEqual(self.tiny.call_count, 4)

    def test_host_exception_has_per_module_records(self):
        self.host.side_effect = OSError
        rows = self.run_plan(modules=["05_cpu", "06_memory", "07_storage", "08_network", "01_gpu"])
        self.assertEqual({r["device"] for r in rows[:4]},
                         {"cpu/coverage", "memory/coverage", "nvme/coverage", "icmp/coverage"})
        self.assertTrue(all("OSError" in r["summary"] and r["status"] == "UNKNOWN" for r in rows[:4]))
        self.assertEqual(self.tiny.call_count, 4)

    def test_invalid_host_records_remain_archivable(self):
        for result in (OSError, {"item": "oops"}, [None], [{"item": "cpu/core1", "status": "PASS"}]):
            with self.subTest(result=result):
                self.host.side_effect = [result]
                ctx = Context("T01", "tray01", ["tray01"])
                data = power.run(ctx, SimpleNamespace(run=self.host), "", dict(self.plan, modules=["05_cpu"]))
                self.assertEqual(data["rows"][0]["status"], "UNKNOWN")
                data["rows"][0]["evidence"] = ["functional/host_once"]
                logs = session._module_logs("05_cpu", data["rows"], {"functional": data["raw"]})
                self.assertEqual(logs["functional"]["host_once"][0]["item"], "cpu/coverage")

    def test_restore_failure_ends_only_this_tray(self):
        self.host.return_value = [dict(item="cpu/affinity", status="INCOMPLETE", detail="未恢复", stop_tray=True)]
        rows = self.run_plan(modules=["05_cpu", "01_gpu", "02_comm_nvlink"])
        self.assertEqual([r["status"] for r in rows], ["UNKNOWN"] + ["SKIP"] * 5)
        self.assertEqual(self.guard.call_args.args[2], "gate_after")
        self.tiny.assert_not_called()

    def test_matrix_failure_keeps_other_cards_and_excludes_collective(self):
        self.tiny.side_effect = [("FAIL", "计算错误", {})] + [("PASS", "ok", {})] * 3
        rows = self.run_plan(modules=["01_gpu", "02_comm_nvlink"])
        self.assertEqual([r["status"] for r in rows], ["FAIL"] + ["PASS"] * 3 + ["SKIP"])
        self.assertIn("GPU0", rows[-1]["summary"])
        self.assertEqual(rows[-1]["details"]["skip_reason"], "prerequisite")
        self.assertEqual(rows[-1]["evidence"], ["once_GPU0"])
        self.assertEqual([c.args[2] for c in self.guard.call_args_list],
                         ["gate_initial", "gate_GPU0", "gate_GPU1", "gate_GPU2", "gate_GPU3", "gate_after"])
        self.assertEqual(self.tiny.call_count, 4)

    def test_indeterminate_gpu_result_stops_without_retry(self):
        self.tiny.return_value = ("UNKNOWN", "子进程超时", {})
        rows = self.run_plan(modules=["01_gpu", "02_comm_nvlink"])
        self.assertEqual([r["status"] for r in rows], ["UNKNOWN"] + ["SKIP"] * 4 + ["UNKNOWN"])
        self.assertEqual(rows[-1]["device"], "stop")
        self.assertTrue(all("GPU0" in r["summary"] and "超时" in r["summary"] for r in rows[1:]))
        self.tiny.assert_called_once()

    def test_tagged_host_skip_and_partial_peers_allow_matrix(self):
        self.host.return_value = [
            dict(item="nvme/nvme0n1", status="SKIP", detail="权限不足", skip_reason="permission"),
            dict(item="icmp/p0", status="PASS", detail="应答"),
            dict(item="icmp/p1", status="SKIP", detail="未配置此接口对端")]
        rows = self.run_plan(modules=["07_storage", "08_network", "01_gpu"], peers={"p0": {}})
        self.assertEqual(rows[0]["details"]["skip_reason"], "permission")
        self.assertEqual([r["device"] for r in rows[3:]], [f"GPU{i}" for i in range(4)])
        self.assertEqual(self.tiny.call_count, 4)

    def test_missing_library_is_not_loaded_again(self):
        for scope, calls in (("cuda", ["matrix"]), ("matrix", ["matrix", "nccl"])):
            with self.subTest(scope=scope):
                self.tiny.reset_mock()
                self.tiny.side_effect = [("SKIP", "不支持", dict(unavailable=scope, skip_reason="unsupported")),
                                         ("PASS", "ok", {})]
                rows = self.run_plan(modules=["01_gpu", "02_comm_nvlink"])
                self.assertEqual([c.args[2] for c in self.tiny.call_args_list], calls)
                self.assertEqual(len(rows), 5)
                self.assertEqual(rows[-1]["status"], "SKIP" if scope == "cuda" else "PASS")
                self.assertTrue(all(r["evidence"] == ["once_GPU0"] for r in rows if r["status"] == "SKIP"))
                self.assertEqual(self.guard.call_args.args[2], "gate_after")

    def test_plan_blocks_only_nccl(self):
        rows = self.run_plan(modules=["01_gpu", "02_comm_nvlink"], skip_nccl="不支持 IMEX")
        self.assertEqual(self.tiny.call_count, 4)
        self.assertEqual(rows[-1]["device"], "NCCL")
        self.assertEqual(rows[-1]["status"], "SKIP")
        self.assertEqual(rows[-1]["details"], {"skip_reason": "unsupported"})
        self.assertEqual(rows[-1]["evidence"], [])
        rows = self.run_plan(modules=["02_comm_nvlink"], skip_nccl="IMEX 查询失败", nccl_reason="prerequisite")
        self.assertEqual(rows[0]["status"], "SKIP")
        self.assertEqual(rows[0]["details"], {"skip_reason": "prerequisite"})
        rows = self.run_plan(modules=["02_comm_nvlink"], skip_nccl=True)
        self.assertEqual(rows[0]["device"], "stop")
        self.assertEqual(rows[1]["status"], "SKIP")
        self.assertEqual(self.tiny.call_count, 4)

    def test_unknown_gpu_skip_and_after_guard_stop(self):
        self.tiny.return_value = ("SKIP", "身份不匹配", {})
        rows = self.run_plan(modules=["01_gpu", "02_comm_nvlink"])
        self.assertEqual(rows[-1]["device"], "stop")
        self.tiny.assert_called_once()
        self.tiny.return_value = ("SKIP", "不支持", dict(unavailable="cuda", skip_reason="missing_tool"))
        self.guard.side_effect = ["", "", "温度异常"]
        rows = self.run_plan(modules=["01_gpu", "02_comm_nvlink"])
        self.assertEqual(rows[-1]["device"], "stop")
        self.assertEqual(rows[-1]["summary"], "温度异常")

    def test_guard_failure_lists_every_skipped_module_and_stops(self):
        self.guard.return_value = "busy"
        rows = self.run_plan(modules=sorted(power.ACTIVE_MODULES))
        self.assertEqual(rows[-1]["device"], "stop")
        self.assertEqual({r["device"] for r in rows[:-1]},
                         {"cpu/coverage", "memory/coverage", "nvme/coverage", "icmp/coverage",
                          "GPU0", "GPU1", "GPU2", "GPU3", "NCCL"})
        self.assertTrue(all(r["status"] == "SKIP" and r["summary"] == "busy" for r in rows[:-1]))
        self.tiny.assert_not_called()
        self.host.assert_not_called()

    def test_time_budget_excludes_remaining_actions_and_rechecks_guard(self):
        with patch.object(power.time, "monotonic", side_effect=[0, 1, 30, 31, 32, 33]):
            rows = self.run_plan(modules=["01_gpu"])
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r["status"] == "SKIP" and "时间" in r["summary"] for r in rows))
        self.assertEqual(self.guard.call_args.args[2], "gate_after")
        self.tiny.assert_not_called()


class ChildResponse(unittest.TestCase):
    def test_guard_uses_case_insensitive_unique_gpu_identifiers(self):
        ids = [f"GPU-012abcde-0000-0000-0000-{i:012d}" for i in range(4)]
        ctx = Context("T01", "tray01", ["tray01"])
        query = "\n".join(f"{i}, {uid.upper()}, 47, 0" for i, uid in enumerate(ids))
        cards = "".join(f"<gpu><uuid>{uid.upper()}</uuid><temperature><memory_temp>50 C</memory_temp>"
                        "</temperature></gpu>" for uid in ids)
        with patch.object(ctx, "cmd", side_effect=[(0, query), (0, ""), (0, f"<log>{cards}</log>")]):
            self.assertEqual(power.guard(ctx, ids, "gate"), "")
        with patch.object(ctx, "cmd", return_value=(0, query)) as cmd:
            self.assertTrue(power.guard(ctx, [*ids[:3], ids[0].upper()], "gate"))
            cmd.assert_called_once()

    def test_success_requires_integer_counts_and_sums(self):
        good = dict(shape=[64, 64], checked=4096, mismatches=0)
        for mode, valid, invalid in (
                ("matrix", good, dict(good, checked=4096.0)), ("matrix", good, dict(good, mismatches=False)),
                ("matrix", good, dict(good, shape=[64.0, 64])), ("nccl", [10] * 4, [10.0] * 4)):
            ids = ["GPU-0"] if mode == "matrix" else [f"GPU-{i}" for i in range(4)]
            for field, status in (("expected", "UNKNOWN"), ("observed", "FAIL")):
                body = dict(mode=mode, uuids=ids, expected=valid, observed=valid, status="PASS")
                body[field] = invalid
                with self.subTest(body=body), patch.object(power.subprocess, "run", return_value=Mock(
                        returncode=0, stdout=json.dumps(body).encode(), stderr=b"")):
                    ctx = Context("T01", "tray01", ["tray01"])
                    self.assertEqual(power.tiny_once(ctx, "", mode, ids, "once")[0], status)

    def test_matrix_summary_must_cover_all_elements(self):
        ids = ["GPU-0"]
        good = dict(shape=[64, 64], checked=4096, mismatches=0)
        for observed, status in ((good, "PASS"), (dict(good, checked=4095), "FAIL"),
                                 (dict(good, mismatches=1), "FAIL"), (dict(good, shape=[32, 32]), "FAIL")):
            body = dict(mode="matrix", uuids=ids, expected=good, observed=observed, status="PASS")
            with patch.object(power.subprocess, "run", return_value=Mock(
                    returncode=0, stdout=json.dumps(body).encode(), stderr=b"")) as run:
                ctx = Context("T01", "tray01", ["tray01"])
                self.assertEqual(power.tiny_once(ctx, "", "matrix", ids, "gpu0")[0], status)
                run.assert_called_once()

    def test_completed_failure_and_unconfirmed_process_are_distinct(self):
        ids = ["GPU-0"]
        child = dict(mode="matrix", uuids=ids, status="FAIL", message="计算错误")
        for rc, status in ((1, "FAIL"), (-9, "UNKNOWN"), (77, "UNKNOWN"), (0, "UNKNOWN")):
            with self.subTest(rc=rc), patch.object(power.subprocess, "run") as run:
                run.return_value = Mock(returncode=rc, stdout=json.dumps(child).encode(), stderr=b"")
                ctx = Context("T01", "tray01", ["tray01"])
                self.assertEqual(power.tiny_once(ctx, "", "matrix", ids, "once_GPU0")[0], status)
        with patch.object(power.subprocess, "run", side_effect=subprocess.TimeoutExpired("test", 9)):
            ctx = Context("T01", "tray01", ["tray01"])
            self.assertEqual(power.tiny_once(ctx, "", "matrix", ids, "once_GPU0")[0], "UNKNOWN")

    def test_only_explicit_missing_capability_allows_continue(self):
        ids = ["GPU-0"]
        child = dict(mode="matrix", uuids=ids, status="SKIP", message="不支持",
                     unavailable="matrix", skip_reason="unsupported")
        for extra in ({}, {"mode": "nccl"}, {"uuids": []}, {"status": "FAIL"}, {"unavailable": "nccl"},
                      {"skip_reason": "other"}, {"message": None}):
            with self.subTest(extra=extra), patch.object(power.subprocess, "run") as run:
                run.return_value = Mock(returncode=77, stdout=json.dumps(dict(child, **extra)).encode(), stderr=b"")
                ctx = Context("T01", "tray01", ["tray01"])
                state, note, data = power.tiny_once(ctx, "", "matrix", ids, "once_GPU0")
                self.assertEqual(state, "UNKNOWN" if extra else "SKIP")
                self.assertEqual(data, {} if extra else child)
                self.assertEqual(ctx.raw["once_GPU0"]["rc"], 77)
                self.assertEqual(run.call_args.kwargs["timeout"], 9)


class HostModules(unittest.TestCase):
    def test_disk_and_port_selection(self):
        facts = dict(disks=[dict(device=f"nvme{i}n1") for i in range(3)],
                     ports=[dict(interface=f"p{i}") for i in range(6)])
        peers = {p["interface"]: {} for p in facts["ports"]}
        for wanted, disks, ports in ((["07_storage"], 3, 0), (["08_network"], 0, 6), (["03_power"], 0, 0)):
            with self.subTest(wanted=wanted), patch.object(modules, "_cores_and_memory") as core, \
                    patch.object(modules, "_read_disk", return_value=("PASS", "ok")) as read, \
                    patch.object(modules, "_ping", return_value=("PASS", "ok")) as ping:
                rows = modules.run(facts, peers, wanted)
                self.assertEqual(read.call_count, disks)
                self.assertEqual(ping.call_count, ports)
                self.assertEqual(len(rows), disks + ports)
                core.assert_not_called()

    def test_node_only_and_core_only(self):
        for wanted, binds, pages in (("06_memory", 2, 2), ("05_cpu", 144, 0)):
            with self.subTest(wanted=wanted), ExitStack() as stack:
                cpus = set(range(144))
                stack.enter_context(patch.object(modules.os, "sched_getaffinity", create=True, return_value=cpus))
                bind = stack.enter_context(patch.object(modules.os, "sched_setaffinity", create=True))
                lib = stack.enter_context(patch.object(modules.ctypes, "CDLL"))
                lib.return_value.sched_getcpu.side_effect = lambda bind=bind: next(iter(bind.call_args.args[1]))
                page = stack.enter_context(patch.object(modules, "_one_page", return_value=("PASS", "ok")))
                path = stack.enter_context(patch.object(modules, "Path"))
                path.return_value.glob.side_effect = [
                    [SimpleNamespace(name=f"node{i // 72}")] for i in range(144)]
                path.return_value.__truediv__.return_value.read_text.side_effect = [str(i) for i in range(144)]
                rows = modules.run({}, {}, [wanted])
                self.assertEqual(len(rows), binds)
                self.assertTrue(all(r["status"] == "PASS" for r in rows))
                self.assertEqual(bind.call_count, binds + 1)
                bind.assert_called_with(0, cpus)
                self.assertEqual(page.call_count, pages)
                if pages:
                    self.assertEqual([c.args[0] for c in page.call_args_list], [0, 1])
                    path.return_value.__truediv__.assert_not_called()
                else:
                    path.return_value.glob.assert_not_called()


class ScopedPermissions(unittest.TestCase):
    """Exercise the active path without accessing a device, network or sudo binary."""
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("subprocess.Popen", side_effect=AssertionError("禁止访问真实设备")))
        stack.enter_context(patch.object(Context, "read", return_value="boot-01"))
        self.ctx = Context("T01", "tray01", ["tray01"])
        self.ctx.allow_sudo = True
        self.ctx.sudo = Mock()
        self.disks = [{"device": f"nvme{i}n1"} for i in range(3)]
        self.ports = [{"interface": f"p{i}"} for i in range(6)]
        self.peer = dict(src="10.0.0.1", dst="10.0.0.2", automatic=True)
        self.complete = self.proc(0, b"1+0 records in\n1+0 records out\n4096 bytes copied\n")
        self.denied = self.proc(1, b"sudo: a password is required")
        self.no_socket = self.proc(2, b"ping: socket: Operation not permitted")
        self.no_ip = self.proc(1, b"Cannot open netlink socket: Permission denied")
        self.addr = self.proc(0, out=b'[{"ifname":"p0","addr_info":[{"local":"10.0.0.1"}]}]')
        self.route = self.proc(0, out=b'[{"dev":"p0"}]')
        self.command = stack.enter_context(patch.object(modules, "_bounded"))

    @staticmethod
    def proc(rc, err=b"", out=b""):
        return subprocess.CompletedProcess([], rc, out, err)

    def mock_block(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.info = SimpleNamespace(st_mode=modules.stat.S_IFBLK, st_rdev=modules.os.makedev(8, 1))
        stack.enter_context(patch.object(modules.os, "lstat", return_value=self.info))
        self.sysfs = stack.enter_context(patch.object(modules.Path, "read_text", return_value="8:1\n"))

    def plan(self, name):
        plan = dict(authorized=True, boot="boot-01", facts={"disks": self.disks, "ports": self.ports},
                    peers={"p0": self.peer}, modules=[name])
        return power.run(self.ctx, modules, "", plan)

    def test_storage_retry_reads_only_the_denied_device_and_never_records_content(self):
        self.mock_block()
        self.command.side_effect = [self.proc(0), self.proc(5), self.proc(4)]
        self.complete.stdout = b"never log me"
        self.ctx.sudo.return_value = self.complete
        result = self.plan("07_storage")
        self.assertEqual([row["status"] for row in result["rows"]], ["PASS", "PASS", "FAIL"])
        self.assertIn("sudo", result["rows"][1]["summary"])
        self.assertNotIn("never log me", json.dumps(result))
        self.ctx.sudo.assert_called_once()
        argv, timeout = self.ctx.sudo.call_args.args
        self.assertEqual(argv, ["/usr/bin/dd", "if=/dev/nvme1n1", "of=/dev/null", "bs=4096",
                                "count=1", "iflag=direct,nofollow,nonblock"])
        self.assertTrue(0 < timeout <= 2)

    def test_protected_cpu_topology_retries_only_the_exact_attribute(self):
        from gb300 import worker
        self.ctx.sudo.side_effect = [self.proc(0, out=b"0\n"), self.denied]
        with patch.object(modules.os, "sched_getaffinity", create=True, return_value={0, 1, 2}), \
                patch.object(modules.os, "sched_setaffinity", create=True) as bind, \
                patch.object(modules.ctypes, "CDLL") as lib, \
                patch.object(modules.Path, "read_text", side_effect=[PermissionError(), PermissionError(), "2"]):
            lib.return_value.sched_getcpu.side_effect = [0, 2]
            result = self.plan("05_cpu")
        self.assertEqual([row["status"] for row in result["rows"][:3]], ["PASS", "UNKNOWN", "PASS"])
        self.assertEqual(result["rows"][1]["details"]["skip_reason"], "permission")
        bind.assert_called_with(0, {0, 1, 2})
        self.assertEqual(self.ctx.sudo.call_count, 2)
        for i, call in enumerate(self.ctx.sudo.call_args_list):
            argv = call.args[0]
            self.assertEqual(argv, ["/usr/bin/cat", f"/sys/devices/system/cpu/cpu{i}/topology/thread_siblings_list"])
            self.assertTrue(worker._approved(argv))
            self.assertFalse(worker._approved([argv[0], argv[1].replace("thread_siblings_list", "unused")]))

    def test_denied_read_is_not_a_skip_and_short_reads_cannot_pass(self):
        self.mock_block()
        self.command.return_value = self.proc(5)
        self.ctx.sudo.side_effect = [self.denied, self.proc(0, b"0+1 records in\n0+1 records out\n8 bytes copied"),
                                     self.proc(0, b"1+0 records in\n1+0 records out")]
        result = self.plan("07_storage")
        self.assertEqual([row["status"] for row in result["rows"]], ["UNKNOWN", "FAIL", "UNKNOWN"])
        self.assertEqual(result["rows"][0]["details"]["skip_reason"], "permission")
        self.assertIn("sudo", result["rows"][0]["summary"])
        self.assertEqual(self.ctx.sudo.call_count, 3)

    def test_no_retry_for_unverified_node_bad_path_or_exhausted_budget(self):
        self.mock_block()
        self.command.return_value = self.proc(5)
        self.info.st_mode = modules.stat.S_IFLNK
        self.assertEqual(modules._read_disk("nvme0n1", float("inf"), self.ctx.sudo)[0], "INCOMPLETE")
        self.info.st_mode = modules.stat.S_IFBLK
        self.sysfs.return_value = "8:3"
        self.assertEqual(modules._read_disk("nvme0n1", float("inf"), self.ctx.sudo)[0], "INCOMPLETE")
        self.sysfs.return_value = "8:1"
        for name in ("nvme0n1p1", "nvme0n1 of=/dev/other", "/dev/../nvme0n1"):
            self.assertEqual(modules._read_disk(name, float("inf"), self.ctx.sudo)[0], "SKIP")
        with self.assertRaises(subprocess.TimeoutExpired):
            modules._read_disk("nvme0n1", 0, self.ctx.sudo)
        self.ctx.sudo.assert_not_called()

    def test_network_retries_only_the_verified_commands(self):
        self.command.side_effect = [PermissionError(), self.no_ip, self.no_socket]
        self.ctx.sudo.side_effect = [self.addr, self.route, self.proc(0)]
        result = self.plan("08_network")
        self.assertEqual(result["rows"][0]["status"], "PASS")
        self.assertIn("sudo", result["rows"][0]["summary"])
        self.assertEqual([call.args[0] for call in self.ctx.sudo.call_args_list], [
            ["/usr/bin/ip", "-j", "addr", "show"],
            ["/usr/bin/ip", "-j", "route", "get", "10.0.0.2", "from", "10.0.0.1"],
            ["/usr/bin/ping", "-n", "-I", "p0", "-I", "10.0.0.1", "-c", "1",
             "-W", "1", "-w", "1", "10.0.0.2"]])

    def test_never_resend_an_unanswered_ping_or_an_ambiguous_failure(self):
        for result, state in ((self.proc(1), "FAIL"), (self.proc(2, b"ping: sendmsg: Operation not permitted"), "ERROR"),
                              (self.proc(0), "PASS")):
            with self.subTest(state=state):
                self.command.side_effect = [self.addr, self.route, result]
                self.assertEqual(modules._ping("p0", self.peer, float("inf"), self.ctx.sudo)[0], state)
                self.ctx.sudo.assert_not_called()

    def test_ping_sudo_denial_is_not_misreported_as_a_network_fault(self):
        self.command.side_effect = [self.addr, self.route, self.no_socket]
        self.ctx.sudo.return_value = self.denied
        row = self.plan("08_network")["rows"][0]
        self.assertEqual(row["status"], "UNKNOWN")
        self.assertEqual(row["details"]["skip_reason"], "permission")
        self.assertIn("sudo", row["summary"])

    def test_wrong_route_blocks_ping_after_ip_retry(self):
        self.command.side_effect = [self.no_ip, self.no_ip]
        self.ctx.sudo.side_effect = [self.addr, self.proc(0, out=b'[{"dev":"p0","gateway":"10.0.0.3"}]')]
        self.assertEqual(modules._ping("p0", self.peer, float("inf"), self.ctx.sudo)[0], "INCOMPLETE")
        self.assertEqual(self.command.call_count, 2)
        self.assertEqual(self.ctx.sudo.call_count, 2)

    def test_protected_identity_must_match_before_reading(self):
        self.mock_block()
        self.sysfs.side_effect = PermissionError()
        self.command.return_value = self.proc(5)
        self.ctx.sudo.side_effect = [self.proc(0, out=b"8:1\n"), self.complete,
                                     self.proc(0, out=b"8:2\n"), self.denied]
        result = self.plan("07_storage")
        self.assertEqual([row["status"] for row in result["rows"]], ["PASS", "UNKNOWN", "UNKNOWN"])
        self.assertEqual(result["rows"][2]["details"]["skip_reason"], "permission")
        commands = [call.args[0] for call in self.ctx.sudo.call_args_list]
        self.assertEqual(commands[0], ["/usr/bin/cat", "/sys/class/block/nvme0n1/dev"])
        self.assertEqual([cmd[0] for cmd in commands], ["/usr/bin/cat", "/usr/bin/dd", "/usr/bin/cat", "/usr/bin/cat"])

    def test_sudo_diagnostics_do_not_hide_real_errors(self):
        self.mock_block()
        self.command.return_value = self.proc(5)
        warning = b"sudo: unable to resolve host tray01\n"
        self.ctx.sudo.side_effect = [self.proc(1, warning + b"dd: error reading: Input/output error"),
                                     self.proc(1, b"Sorry, user account is not allowed to execute dd"),
                                     self.proc(0, warning + self.complete.stderr)]
        result = self.plan("07_storage")
        self.assertEqual([row["status"] for row in result["rows"]], ["FAIL", "UNKNOWN", "PASS"])
        self.assertEqual(result["rows"][1]["details"]["skip_reason"], "permission")
        self.command.side_effect = [self.addr, self.route, self.no_socket]
        self.ctx.sudo.side_effect = [self.proc(1, warning, out=b"1 packets transmitted, 0 received")]
        self.assertEqual(self.plan("08_network")["rows"][0]["status"], "FAIL")

    def test_active_retries_use_the_real_context_allowlist(self):
        self.mock_block()
        del self.ctx.sudo
        self.ctx.secret = b"synthetic-stdin-only"
        self.command.side_effect = [self.proc(5), self.proc(0), self.proc(0), self.no_ip, self.no_ip, self.no_socket]
        self.sysfs.side_effect = PermissionError()
        replies = [self.proc(0, out=b"8:1"), self.denied, self.complete, self.addr, self.route, self.proc(0)]
        with patch.object(subprocess, "run", side_effect=replies) as call:
            disks = self.plan("07_storage")
            self.assertEqual([row["status"] for row in disks["rows"]], ["PASS"] * 3)
            self.ctx = Context("T01", "tray01", ["tray01"])
            self.ctx.allow_sudo = True
            network = self.plan("08_network")
            self.assertEqual(network["rows"][0]["status"], "PASS")
        self.assertEqual(call.call_count, 6)
        self.assertEqual(call.call_args_list[2].kwargs["input"], b"synthetic-stdin-only\n")
        for command in call.call_args_list:
            self.assertEqual(command.args[0][0], "/usr/bin/sudo")
            self.assertNotIn("synthetic-stdin-only", str(command.args))
        self.assertNotIn("synthetic-stdin-only", json.dumps([disks, network]))
