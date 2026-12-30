"""Check the transport boundary without running any subprocess."""
from contextlib import redirect_stdout
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from gb300 import deploy as transport
from gb300 import worker, checks, disks, extras
from tests.test_peripherals import Tray


class TransportTest(unittest.TestCase):
    def test_tool_gaps_do_not_block_read_only_precheck(self):
        hosts = [f"tray{i:02}" for i in range(1, 19)]
        def fake(argv, **kwargs):
            missing = ["nvme", "ipmitool"] if argv[-2] == "tray01" else []
            return subprocess.CompletedProcess(argv, 0, json.dumps([[3, 9], missing]).encode(), b"")

        log = io.StringIO()
        with patch.object(transport.subprocess, "run", side_effect=fake), redirect_stdout(log):
            self.assertEqual(transport.check_tools(hosts), 0)
        self.assertIn("可运行采集程序 18/18，预检工具齐全 17/18", log.getvalue())
        self.assertIn("nvme、ipmitool", log.getvalue())
        with patch.object(transport.subprocess, "run", side_effect=FileNotFoundError()), redirect_stdout(log):
            self.assertEqual(transport.check_tools(hosts), 1)
        self.assertIn("可运行采集程序 0/18", log.getvalue())

    def test_precheck_groups_offline_and_preinstalled_dependencies(self):
        results = [({"missing": ["nvme", "ip", "devlink", "nvidia-smi"], "missing_libs": ["libnccl.so.2"]}, ""),
                   ({"missing": ["nvme"], "missing_libs": ["libcuda.so.1"]}, "")]
        with redirect_stdout(io.StringIO()) as output:
            transport._preparation(results)
        offline, onsite = output.getvalue().split("需核对预装项、命令路径和库路径")
        self.assertIn("nvme-cli T01、T02", offline)
        self.assertIn("libnccl2 T01", offline)
        self.assertEqual(offline.count("iproute2"), 1)
        self.assertIn("libcuda.so.1 T02", onsite)
        self.assertIn("nvidia-smi T01", onsite)
        self.assertNotIn("nvidia-smi", offline)

    def test_read_only_parser_exception_is_limited_to_its_section(self):
        for collector, first, next_part in ((checks, "_inventory", "_topology"),
                                             (disks, "_storage", "_network"),
                                             (extras, "_record_cpu", "_software")):
            ctx = worker.Context("T01", "first", ["first"])
            with patch.object(collector, first, autospec=True, side_effect=RuntimeError("not logged")), \
                 patch.object(collector, next_part) as following, patch.object(ctx, "read", return_value=""), \
                 patch.object(ctx, "cmd", return_value=(127, "")), patch.object(extras, "_sysfs", return_value=[]):
                collector.collect(ctx)
            following.assert_called_once()
            self.assertIn("RuntimeError", ctx.rows[0]["summary"])
            self.assertNotIn("not logged", ctx.rows[0]["summary"])

    def test_unsupported_interpreter_is_not_confused_with_ssh_failure(self):
        for rc, diagnostic, status in [(78, b"", "SKIP"), (127, b"timeout: not found", "SKIP"),
                                         (126, b"python3: Permission denied", "SKIP"),
                                         (255, b"Permission denied (publickey)", "UNKNOWN")]:
            with self.subTest(rc=rc), patch.object(transport.subprocess, "run",
                    return_value=subprocess.CompletedProcess([], rc, b"", diagnostic)):
                doc = transport.fetch(0, ["first"])
                self.assertEqual(doc["rows"][0]["status"], status)
                self.assertEqual(doc["raw"]["transport"]["rc"], rc)
                if status == "SKIP":
                    self.assertEqual(transport.fetch(0, ["first"], active={})["rows"][0]["status"], "UNKNOWN")

    def test_command_skips_and_real_errors(self):
        ctx = worker.Context("T01", "first", ["first"])
        cases = [
            (FileNotFoundError(), "missing_tool"), (PermissionError(), "permission"),
            (subprocess.CompletedProcess([], 1, b"", b"operation not supported"), "unsupported"),
            (subprocess.CompletedProcess([], 1, b"", b"Operation not permitted"), "permission"),
            (subprocess.CompletedProcess([], 1, b"", b"Input/output error"), None),
            (subprocess.TimeoutExpired(["cmd"], 1), None),
            (subprocess.CompletedProcess([], 1, b"", b"I/O error\nOperation not supported"), None),
        ]
        for n, (outcome, reason) in enumerate(cases):
            key = f"demo_{n}"
            with patch.object(worker.subprocess, "run", side_effect=[outcome]):
                ctx.cmd(key, ["tool"])
            ctx.add("host", key, "UNKNOWN", "查询失败", evidence=key)
            row = ctx.rows[-1]
            self.assertEqual(row["status"], "SKIP" if reason else "UNKNOWN")
            self.assertEqual(row["details"].get("skip_reason"), reason)
            self.assertEqual(ctx.raw[key].get("skip_reason"), reason)
        self.assertIn("tool 查询异常，退出码 1", ctx.rows[4]["summary"])
        self.assertIn("tool 超时", ctx.rows[5]["summary"])
        ctx.add("disk", "broken", "FAIL", "链路降级", evidence="demo_0")
        self.assertEqual(ctx.rows[-1]["status"], "FAIL")
        ctx.add("host", "mixed", "UNKNOWN", "采集不全", evidence=["demo_1", "demo_5"])
        self.assertEqual(ctx.rows[-1]["status"], "UNKNOWN")

    def test_command_absent_continues_to_network_and_kernel(self):
        ctx = worker.Context("T01", "first", ["first"])
        def denied(argv, **kwargs):
            if argv[0] == "dmesg":
                return subprocess.CompletedProcess(argv, 1, b"", b"read kernel buffer failed: Operation not permitted")
            raise FileNotFoundError()
        with patch.object(ctx, "read", return_value=""), patch.object(worker.subprocess, "run", side_effect=denied):
            doc = worker.inspect(ctx, [checks, disks])
        by = {(r["section"], r["device"]): r for r in doc["rows"]}
        for key in (("gpu", "GPU清单"), ("fabric", "IMEX"), ("network", "inventory"), ("disk", "inventory")):
            self.assertEqual(by[key]["status"], "SKIP")
            self.assertIn("不支持", by[key]["summary"])
        self.assertIn("权限不足", by["host", "kernel"]["summary"])
        self.assertEqual(doc["raw"]["kernel_faults"]["rc"], 1)

    def test_smart_permission_denied_preserves_independent_results(self):
        ctx = worker.Context("T01", "first", ["first"])
        tray = Tray()
        def run(argv, **kwargs):
            if argv[:2] == ["nvme", "smart-log"] and argv[2] == "/dev/nvme1":
                return subprocess.CompletedProcess(argv, 1, b"", b"Permission denied")
            if argv[0] == "nvme":
                key = "io_smart_" + argv[2].split("/")[-1]
            else:
                key = dict(ls="io_nvme", lsblk="io_blocks", findmnt="io_root")[argv[0]]
            return subprocess.CompletedProcess(argv, 0, tray.out[key].encode(), b"")
        with patch.object(ctx, "read", side_effect=tray.read), patch.object(worker.subprocess, "run", side_effect=run):
            disks._storage(ctx)
        self.assertEqual([r["status"] for r in ctx.rows], ["PASS", "PASS", "SKIP", "PASS"])
        self.assertIn("权限不足", ctx.rows[2]["summary"])
        self.assertEqual(ctx.rows[2]["details"]["serial"], "S1")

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

    def test_remote_privilege_is_explicit_and_noninteractive(self):
        for env, expected, opts in (({"SSH_USER": "root"}, "timeout", ["-l", "root"]),
                                    ({"GB300_SUDO": "1"}, "sudo -n -- timeout", []),
                                    ({}, "timeout", [])):
            with patch.dict("os.environ", env, clear=True), patch.object(transport.subprocess, "run",
                    return_value=subprocess.CompletedProcess([], 1, b"", b"sudo: a password is required")) as call:
                profile, note = transport._probe("first")
                self.assertIn("sudo -n", note)
                self.assertFalse(profile)
                transport.fetch(0, ["first"])
                transport.fetch(0, ["first"], active={})
                for command in call.call_args_list:
                    args = command.args[0]
                    self.assertTrue(args[-1].startswith(expected + " -k 1 "))
                    self.assertEqual(args[len(transport.SSH):-2], opts)
                    self.assertEqual(args[-2], "first")
                    self.assertNotIn("-S", args[-1])
                self.assertEqual([c.kwargs["timeout"] for c in call.call_args_list], [16, 115, 42])
        with patch.dict("os.environ", {"GB300_SUDO": "yes"}), self.assertRaises(ValueError):
            transport._probe("first")

    def test_read_only_payload_propagates_only_inventory_options(self):
        imex = ["imex01", "imex02"]
        rules = [{"role": "cx8", "rate_gbps": 400}]
        source = transport.payload("T01", "h1", ["h1", "h2"], imex_hosts=imex, port_rules=rules)
        first = source.split(b"result=worker.inspect")[0]
        scope = {}
        with patch("signal.alarm"):
            exec(compile(first, "probe", "exec"), scope)
        self.assertEqual(scope["ctx"].hosts, ["h1", "h2"])
        self.assertEqual(scope["ctx"].imex_hosts, imex)
        self.assertEqual(scope["ctx"].port_rules, rules)
        self.assertIn(b"signal.alarm(105)", first)

    def test_probe_evidence_missing_downgraded(self):
        record = dict(tray="T01", host="first", raw={}, started="t", finished="t",
                      rows=[dict(tray="T01", section="host", device="cpu", details={}, status="PASS",
                                 summary="ok", evidence=["lscpu"])])
        with patch.object(transport.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(record).encode(), b"")):
            self.assertEqual(transport.fetch(0, ["first"])["rows"][0]["status"], "UNKNOWN")
