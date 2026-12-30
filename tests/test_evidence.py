"""Check the transport boundary without running any subprocess."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from gb300 import deploy as transport
from gb300 import worker, checks, disks, extras
from tests.test_peripherals import Tray


class ReadOnlySudoTest(unittest.TestCase):
    def setUp(self):
        with patch.object(worker.os, "geteuid", return_value=1000):
            self.ctx = worker.Context("T01", "first", ["first"], allow_sudo=True)
        self.denied = subprocess.CompletedProcess([], 1, b"", b"Permission denied")
        self.success = subprocess.CompletedProcess([], 0, b"result", b"")

    def test_only_exact_queries_retry_without_prompt_or_shell(self):
        for index, (command, exe) in enumerate([
            ("dmidecode --type 2,4,17", "/usr/sbin/dmidecode"),
            ("ipmitool sdr elist all", "/usr/bin/ipmitool"),
            ("ipmitool mc info", "/usr/bin/ipmitool"),
            ("ipmitool fru print", "/usr/bin/ipmitool"),
            ("ipmitool sel list last 32", "/usr/bin/ipmitool"),
            ("nvme smart-log /dev/nvme12 -o json", "/usr/sbin/nvme"),
        ]):
            args = command.split()
            key = f"query_{index}"
            with self.subTest(command=command), patch.object(worker.subprocess, "run",
                    side_effect=[self.denied, self.success]) as run:
                self.assertEqual(self.ctx.cmd(key, args), (0, "result"))
                ordinary, retry = run.call_args_list
                self.assertEqual(ordinary.args[0], args)
                self.assertEqual(retry.args[0], ["/usr/bin/sudo", "-n", "--", exe, *args[1:]])
                self.assertFalse(retry.kwargs.get("shell"))
                self.assertEqual(retry.kwargs["stdin"], subprocess.DEVNULL)
                self.assertEqual(self.ctx.raw[key]["first_attempt"]["stderr"], "Permission denied")
                self.assertNotIn("skip_reason", self.ctx.raw[key])

    def test_no_retry_for_other_queries_or_other_errors(self):
        allowed = ["ipmitool", "mc", "info"]
        with patch.object(worker.os, "geteuid", return_value=0):
            privileged = worker.Context("T01", "first", [], allow_sudo=True)
        for index, (ctx, command, result) in enumerate([
            (worker.Context("T01", "first", []), allowed, self.denied),
            (privileged, allowed, self.denied),
            (self.ctx, allowed, self.success),
            (self.ctx, allowed, FileNotFoundError()),
            (self.ctx, allowed, subprocess.CompletedProcess([], 1, b"", b"I/O error: Permission denied")),
            (self.ctx, allowed + ["extra"], self.denied),
            (self.ctx, ["ipmitool", "chassis", "status"], self.denied),
            (self.ctx, ["nvme", "smart-log", "/dev/nvme0n1", "-o", "json"], self.denied),
            (self.ctx, ["nvme", "smart-log", "/dev/nvme1/other", "-o", "json"], self.denied),
            (self.ctx, ["nvidia-smi", "-q"], self.denied),
            (self.ctx, ["cat", "/sys/class/dmi/id/product_serial"], self.denied),
        ]):
            with self.subTest(index=index), patch.object(worker.subprocess, "run", side_effect=[result]) as run:
                ctx.cmd(f"cmd_{index}", command)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0], command)

    def test_denied_is_unresolved_and_next_query_still_runs(self):
        for index, result in enumerate((FileNotFoundError(), PermissionError(),
                subprocess.CompletedProcess([], 1, b"", b"sudo: a password is required"))):
            key = f"query_{index}"
            with patch.object(worker.subprocess, "run", side_effect=[self.denied, result, self.success]) as run:
                self.ctx.cmd(key, ["ipmitool", "fru", "print"])
                self.ctx.add("bmc", "FRU", "UNKNOWN", "无法读取", evidence=key)
                self.assertEqual(self.ctx.rows[-1]["status"], "UNKNOWN")
                self.assertEqual(self.ctx.rows[-1]["details"]["skip_reason"], "permission")
                self.assertIn("sudo -n", self.ctx.rows[-1]["summary"])
                self.assertEqual(self.ctx.cmd("next_" + key, ["lscpu"]), (0, "result"))
                self.assertEqual(run.call_count, 3)

    def test_both_attempts_filter_logs_and_share_the_time_limit(self):
        logs = b"other confidential data\nNVRM: Xid 1 pid=29 name=private"
        first = subprocess.CompletedProcess([], 1, logs, b"Operation not permitted")
        second = subprocess.CompletedProcess([], 0, logs, b"")
        self.ctx.deadline = 103
        clock = [100]
        def query(*args, **kwargs):
            clock[0] += 1
            return first if clock[0] == 101 else second
        with patch.object(worker.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(worker.subprocess, "run", side_effect=query) as run:
            self.assertEqual(self.ctx.cmd("kernel_faults", ["dmesg", "--color=never"]),
                             (0, "NVRM: Xid 1 [redacted]"))
            self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list], [3, 2])
            self.assertEqual(run.call_args.args[0][3], "/usr/bin/dmesg")
            self.assertNotIn("confidential", json.dumps(self.ctx.raw))
            self.assertNotIn("private", json.dumps(self.ctx.raw))
            self.ctx.cmd("late", ["ipmitool", "mc", "info"], seconds=0)
            self.assertEqual(run.call_count, 2)

    def test_auxiliary_network_device_retries_only_verified_pci_attribute(self):
        parent = "/sys/bus/pci/devices/0000:31:00.0/uevent"
        child = Path("/sys/devices/pci0000:30/0000:31:00.0/mlx5_core.rdma.0")
        event = b"PCI_ID=15B3:1023\nPCI_SLOT_NAME=0000:31:00.0\n"
        for network in ("infiniband/mlx5_0", "net/net0"):
            path = f"/sys/class/{network}/device"
            with self.subTest(network=network), patch.object(Path, "resolve", return_value=child), \
                    patch("builtins.open", side_effect=[io.StringIO("DRIVER=mlx5_core.rdma"),
                                                       PermissionError(13, "Permission denied")]), \
                    patch.object(worker.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 0, event, b"")) as retry:
                self.assertEqual(disks._pci_identity(self.ctx, path), ("0000:31:00.0", "15b3:1023"))
                retry.assert_called_once()
                self.assertEqual(retry.call_args.args[0], ["/usr/bin/sudo", "-n", "--", "/usr/bin/cat", parent])
                self.assertEqual(self.ctx.raw["sysfs"][parent]["first_attempt"]["errno"], 13)
                self.assertFalse(worker._approved(["/usr/bin/cat", path + "/../uevent"]))
        for resolved in (child.parent / "0000:32:00.0", Path("/tmp/0000:31:00.0/aux"), Path("/sys/devices/other/aux")):
            with patch.object(Path, "resolve", return_value=resolved), patch.object(self.ctx, "read", return_value="") as read:
                self.assertEqual(disks._pci_identity(self.ctx, path), ("", ""))
                read.assert_called_once_with(path + "/uevent")
        with patch.object(Path, "resolve", return_value=child), patch.object(self.ctx, "read", side_effect=[
                "", "PCI_SLOT_NAME=0000:32:00.0"]):
            self.assertEqual(disks._pci_identity(self.ctx, path), ("", ""))

    def test_dmi_serials_can_retry_and_denials_stay_visible(self):
        with patch("builtins.open", side_effect=PermissionError(13, "Permission denied")), \
                patch.object(worker.subprocess, "run", return_value=self.success) as run:
            for name in ("product_serial", "chassis_serial", "board_serial"):
                path = "/sys/class/dmi/id/" + name
                self.assertEqual(self.ctx.read(path), "result")
                self.assertEqual(run.call_args.args[0], ["/usr/bin/sudo", "-n", "--", "/usr/bin/cat", path])
                entry = self.ctx.raw["sysfs"][path]
                self.assertEqual(entry["first_attempt"]["errno"], 13)
                self.assertNotIn("errno", entry)
            self.assertEqual(self.ctx.read("/sys/class/dmi/id/product_uuid"), "")
            self.assertEqual(self.ctx.read("/sys/class/dmi/id/../id/product_serial"), "")
            self.assertEqual(run.call_count, 3)
            run.return_value = self.denied
            self.assertEqual(self.ctx.read(path), "")
            self.assertEqual(self.ctx.raw["sysfs"][path]["errno"], 13)


class TransportTest(unittest.TestCase):
    def test_tool_gaps_do_not_block_read_only_precheck(self):
        from tests.test_deploy import profile
        hosts = [f"tray{i:02}" for i in range(1, 19)]
        def fake(argv, **kwargs):
            if kwargs["timeout"] == 18:
                return subprocess.CompletedProcess(argv, 0, b'{"user":"u","gaps":[],"password":false,"checked":1}', b"")
            missing = ["nvme", "ipmitool"] if argv[-2] == "tray01" else []
            data = profile(hosts.index(argv[-2]) + 1)
            return subprocess.CompletedProcess(argv, 0, json.dumps([[3, 9], missing, data]).encode(), b"")

        log = io.StringIO()
        with patch.object(transport, "_BOOT") as local, \
                patch.object(transport.subprocess, "run", side_effect=fake), redirect_stdout(log):
            local.read_text.return_value = profile(1)["boot"]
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
                                         (126, b"python3: Permission denied", "UNKNOWN"),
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
            self.assertEqual(row["status"], "SKIP" if reason and reason != "permission" else "UNKNOWN")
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
        self.assertEqual([r["status"] for r in ctx.rows], ["PASS", "PASS", "UNKNOWN", "PASS"])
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

    def test_same_unprivileged_login_for_all_modes_and_scoped_retries(self):
        for env in ({}, {"SSH_USER": "root", "GB300_SUDO": "1"}, {"GB300_SUDO": "yes"}):
            with self.subTest(env=env), patch.dict("os.environ", env, clear=True), patch.object(
                    transport.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 1, b"", b"sudo: a password is required")) as call:
                profile, note = transport._probe("first")
                self.assertIn("sudo -n", note)
                self.assertFalse(profile)
                result = transport.fetch(0, ["first"])
                self.assertEqual(result["rows"][0]["details"]["skip_reason"], "permission")
                transport.fetch(0, ["first"], active={})
                transport.fetch(0, ["first"], local=True)
                calls = call.call_args_list
                for command in calls[:3]:
                    args = command.args[0]
                    self.assertEqual(args[:-1], [*transport.SSH, "first"])
                    self.assertNotIn("-l", args)
                    self.assertTrue(args[-1].startswith("timeout -k 1 "))
                    self.assertNotIn("sudo", args[-1])
                self.assertEqual(calls[3].args[0], [transport.sys.executable, "-I", "-B", "-"])
                self.assertEqual([c.kwargs["timeout"] for c in calls], [16, 115, 42, 115])
                self.assertIn(b"sudo cat dd timeout", calls[0].kwargs["input"])
                for invocation, permitted in zip(calls[1:], (True, True, True)):
                    self.assertIn(f", allow_sudo={permitted})".encode(), invocation.kwargs["input"])
        active = transport.payload("T01", "first", ["first"], active={}, allow_sudo=True)
        self.assertIn(b", allow_sudo=True)", active)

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


class PrivilegedCollector(unittest.TestCase):
    def setUp(self):
        self.ctx = worker.Context("T02", "tray", ["tray"])
        self.ctx.allow_sudo = True
        self.ok = subprocess.CompletedProcess([], 0, b"evidence", b"")
        self.denied = subprocess.CompletedProcess([], 1, b"", b"Operation not permitted")
        self.challenge = subprocess.CompletedProcess([], 1, b"", b"sudo: a password is required")

    def test_all_query_variants_cover_runtime_arguments(self):
        variants = list(worker._READ_ONLY) + [
            ("ethtool", "-S", "enp5s0f0np0"), ("ethtool", "-I", "--show-fec", "net0.2"),
            ("ls", "-1", "/sys/class/infiniband/mlx5_1/ports"),
            ("nvme", "smart-log", "/dev/nvme2", "-o", "json")]
        self.assertIn(("nvidia-smi", "--query-gpu=" + checks.QUERY, "--format=csv,noheader,nounits"), variants)
        for n, command in enumerate(variants):
            with self.subTest(cmd=command), patch("subprocess.run", side_effect=[self.denied, self.ok]) as run:
                rc, _ = self.ctx.cmd(f"test{n}", list(command))
                self.assertEqual(rc, 0)
                self.assertEqual(run.call_args.args[0][:3], ["/usr/bin/sudo", "-n", "--"])
                self.assertTrue(worker._approved(run.call_args.args[0][3:]))

    def test_rc_zero_restriction_and_sudo_result_are_filtered(self):
        restricted = subprocess.CompletedProcess([], 0, b"<gpu>[Insufficient Permissions]</gpu>", b"")
        result = subprocess.CompletedProcess([], 0, b"<gpu><processes>private</processes></gpu>", b"")
        self.ctx.secret = b"private"
        with patch("subprocess.run", side_effect=[restricted, self.challenge, result]) as run:
            self.assertEqual(self.ctx.cmd("gpu_xml", ["nvidia-smi", "-q", "-x"]), (0, "<gpu><processes/></gpu>"))
            self.assertEqual(run.call_args.kwargs["input"], b"private\n")
            self.assertNotIn("private", str(run.call_args.args))
            self.assertNotIn("private", str(run.call_args.kwargs["env"]))
            self.assertNotIn("private", json.dumps(self.ctx.finish()))

    def test_ipmi_last_alias_and_nvme_usage_can_hide_permission_error(self):
        for command, diagnostic in [
                ("ipmitool mc info", b"Could not open device at /dev/ipmi0 or /dev/ipmi/0: No such file or directory"),
                ("nvme smart-log /dev/nvme0 -o json", b"/dev/nvme0: Permission denied\n--timeout=MS"),
                ("devlink dev info", b"netlink error: Operation not permitted")]:
            rc = 0 if command.startswith("devlink") else 1
            outcome = subprocess.CompletedProcess([], rc, b"", diagnostic)
            with patch("os.path.exists", return_value=True), patch("os.access", return_value=False), \
                    patch("subprocess.run", side_effect=[outcome, self.ok]) as run:
                self.assertEqual(self.ctx.cmd(command.split()[0], command.split()), (0, "evidence"))
                self.assertEqual(run.call_count, 2)

    def test_ipmi_alias_parent_denied_is_distinct_from_absent_device(self):
        diagnostic = b"Could not open device at /dev/ipmi0 or /dev/ipmi/0 or /dev/ipmidev/0"
        failed = subprocess.CompletedProcess([], 1, b"", diagnostic)
        for error, rc in ((PermissionError(), 0), (FileNotFoundError(), 1)):
            with self.subTest(error=error), patch("os.path.exists", return_value=False), \
                    patch("os.stat", side_effect=[FileNotFoundError(), FileNotFoundError(), error]), \
                    patch("subprocess.run", side_effect=[failed, self.ok]) as run:
                result = self.ctx.cmd(type(error).__name__, ["ipmitool", "mc", "info"])
                self.assertEqual(result[0], rc)
                self.assertEqual(run.call_count, 2 if rc == 0 else 1)

    def test_sysfs_authorization_is_attribute_specific(self):
        for filename in ("devices/system/edac/mc/mc1/ue_count", "class/thermal/thermal_zone1/temp",
                         "bus/pci/devices/0001:01:00.1/aer_dev_fatal", "class/hwmon/hwmon5/temp2_input",
                         "class/infiniband/mlx5_2/ports/1/counters/port_rcv_errors",
                         "class/nvme/nvme0/device/current_link_width", "class/net/eth1/carrier_down_count"):
            path = "/sys/" + filename
            with patch("builtins.open", side_effect=PermissionError(13, "denied")), \
                    patch("subprocess.run", return_value=self.ok) as run:
                self.assertEqual(self.ctx.read(path), "evidence")
                self.assertEqual(run.call_args.args[0][-2:], ["/usr/bin/cat", path])
        with patch("subprocess.run", side_effect=AssertionError):
            for argv in (["/usr/bin/cat", "/sys/class/dmi/id/../product_serial"],
                         ["/usr/bin/cat", "/etc/shadow"], ["/usr/bin/python3", "-c", "pass"],
                         ["/usr/bin/nvidia-smi", "-pl", "500"], ["/usr/sbin/ethtool", "-S", "--help"],
                         ["/usr/bin/ip", "link", "set", "eth1", "down"],
                         ["/usr/bin/dd", "if=/dev/nvme1n1", "of=/dev/nvme2n1", "bs=4096", "count=1",
                          "iflag=direct,nofollow,nonblock"]):
                with self.assertRaises(PermissionError):
                    self.ctx.sudo(argv, 2)

    def test_imex_denied_cannot_be_replaced_by_matching_ssh_list(self):
        self.ctx.hosts = [f"t{i}" for i in range(18)]
        nodes = "Domain State: UP\n" + "\n".join(f"Node #{i} t{i} - READY" for i in range(18))
        self.ctx.raw["gpu_imex_nodes"] = dict(rc=1, skip_reason="permission", skip_note="权限不足")
        with patch.object(self.ctx, "cmd", side_effect=[(0, nodes), (1, "")]):
            checks._imex(self.ctx)
        self.assertEqual(self.ctx.rows[0]["status"], "UNKNOWN")
        self.assertEqual(self.ctx.rows[0]["details"]["skip_reason"], "permission")

    def test_unreferenced_denial_remains_visible(self):
        from types import SimpleNamespace
        module = SimpleNamespace(collect=lambda ctx: ctx.cmd("io_ipv4", ["ip", "-j", "-4", "addr", "show", "scope", "global"]))
        with patch.object(self.ctx, "read", return_value=""), patch("subprocess.run", side_effect=[
                self.denied, self.challenge, self.ok]):
            data = worker.inspect(self.ctx, [module])
        row, = [r for r in data["rows"] if r["device"] == "io_ipv4"]
        self.assertEqual(row["status"], "UNKNOWN")
        self.assertIn("sudo", row["summary"])

    def test_optional_smi_permission_does_not_invalidate_inventory_or_gate(self):
        def xml(field):
            return f"<nvidia_smi_log><gpu><uuid>GPU-a</uuid>{field}</gpu></nvidia_smi_log>"
        raw = xml("<power_smoothing>Insufficient Permissions</power_smoothing>"
                  "<temperature><memory_temp>40 C</memory_temp></temperature>")
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, raw.encode(), b"")) as run:
            for key in ("gpu_xml", "gate_initial_hbm", "pair_gate_hbm"):
                self.assertEqual(self.ctx.cmd(key, ["nvidia-smi", "-q", "-x"]), (0, raw))
            self.assertEqual(run.call_count, 3)
        fabric = xml("<fabric><state>Insufficient Permissions</state></fabric>")
        self.assertTrue(worker._xml_denied("gpu_xml", fabric))
        self.assertFalse(worker._xml_denied("pair_gate_hbm", fabric))
        for key in ("gpu_xml", "gate_initial_hbm"):
            self.assertTrue(worker._xml_denied(key, xml("<temperature><memory_temp>Insufficient Permissions</memory_temp></temperature>")))
