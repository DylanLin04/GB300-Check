"""Offline simulations. No SSH, system probes, package manager or device access."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from gb300 import deploy


def profile(i):
    return dict(arch="aarch64", deb="arm64", system="ubuntu", version="24.04",
                page=65536, boot=str(UUID(int=i)), missing=[], missing_libs=[])


class RackDeployment(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logs = self.root / "logs"
        self.hosts = [f"tray{n:02d}" for n in range(1, 19)]
        self.profiles = {host: profile(i) for i, host in enumerate(self.hosts, 1)}
        self.local = self.root / "boot"
        self.local.write_text(profile(1)["boot"])
        boot_file = patch.object(deploy, "_BOOT", self.local)
        boot_file.start()
        self.addCleanup(boot_file.stop)
        self.checks = self.root / "offline_bundle" / "SHA256SUMS"
        self.deb = self.checks.parent / "apt_arm64" / "libnccl2_2.3-1+cuda13.5_arm64.deb"
        self.deb.parent.mkdir(parents=True)
        self.deb.write_bytes(b"synthetic")
        self.checks.write_text(f"{hashlib.sha256(b'synthetic').hexdigest()}  apt_arm64/{self.deb.name}\n")
        self.script = self.root / "scripts" / "install_on_gb300.sh"
        self.script.parent.mkdir()
        self.script.write_text("exit 1")
        (self.deb.parent / "unrelated_arm64.deb").write_text("never send")
        (self.root / "site.json").write_text("never send")
        self.calls, self.failures = [], {}
        self.terminal = io.StringIO()

    def test_precheck_uses_five_counts_with_an_ordinary_account(self):
        with patch.object(deploy.subprocess, "run", side_effect=self.ssh), redirect_stdout(self.terminal):
            self.assertEqual(deploy.check_tools(self.hosts), 0)
        log = self.terminal.getvalue()
        self.assertEqual(log.count("18/18"), 5)
        self.assertIn("权限预检无已知缺项 18/18", log)
        self.assertNotIn("root", log)
        self.assertNotIn("可继续只读清点", log)

    def test_invalid_or_ambiguous_addresses_rejected_before_ssh(self):
        for last in ("10.0.0.999", "10.0.01.2", "0.0.0.0", "224.0.0.1", "tray..rack",
                     "tray-.rack", "tray.-rack", "a" * 64, "TRAY01.", "192.0.2.18."):
            with self.subTest(last=last), self.assertRaises(ValueError):
                deploy.hosts_from("\n".join([*self.hosts[:-1], last]))
        hosts = [*self.hosts[:-2], "tray-17.rack.", "10.1.0.18"]
        self.assertEqual(deploy.hosts_from("\n".join(hosts)), hosts)

    def test_precheck_flags_aliases_bad_boot_and_wrong_t01(self):
        self.profiles["tray18"]["boot"] = self.profiles["tray02"]["boot"]
        self.profiles["tray07"]["boot"] = ""
        self.local.write_text(profile(99)["boot"])
        with patch.object(deploy.subprocess, "run", self.ssh), redirect_stdout(self.terminal):
            self.assertEqual(deploy.check_tools(self.hosts), 1)
        log = self.terminal.getvalue()
        for message in ("T02、T18 启动标识重复", "T07 无法确认托盘启动标识", "T01 无法确认首行地址"):
            self.assertIn(message, log)
        self.assertFalse(self.calls)

    def ssh(self, cmd, **kwargs):
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        host = cmd[-2]
        if "input" in kwargs:
            if kwargs["timeout"] == 18:
                self.assertIn(b"device_gaps()", kwargs["input"])
                return subprocess.CompletedProcess(cmd, 0, b'{"user":"u","gaps":[],"password":false,"checked":1}', b"")
            self.assertEqual(kwargs["input"], deploy._PROBE)
            self.assertEqual(kwargs["timeout"], 16)
            row = self.profiles[host]
            if not row:
                return subprocess.CompletedProcess(cmd, 255, b"", b"failed")
            data = json.dumps([[3, 10], row["missing"], row]).encode()
            return subprocess.CompletedProcess(cmd, 0, data, b"")
        self.assertEqual(kwargs["timeout"], 630)
        self.assertEqual(kwargs["stdin"].tell(), 0)
        args = shlex.split(cmd[-1])
        self.assertEqual(args[-4], self.profiles[host]["boot"])
        self.assertEqual(args[-3], hashlib.sha256(self.checks.read_bytes()).hexdigest())
        self.assertEqual(args[-2], hashlib.sha256(self.script.read_bytes()).hexdigest())
        self.assertIn("sudo -n bash install_on_gb300.sh install", args[-6])
        self.assertIn("sha256sum --quiet -c SHA256SUMS", args[-6])
        self.assertLess(args[-6].index("sha256sum"), args[-6].index("bash install_on_gb300.sh plan"))
        self.calls.append((host, args[-1]))
        with tarfile.open(fileobj=kwargs["stdin"], mode="r:") as archive:
            self.assertCountEqual(archive.getnames(), ["install_on_gb300.sh", "SHA256SUMS",
                                                        "apt_arm64/" + self.deb.name])
            self.assertTrue(all(item.isreg() for item in archive))
        error = self.failures.get(host)
        if error == "timeout":
            raise subprocess.TimeoutExpired(cmd, 630)
        if not error:
            kwargs["stdout"].write(f"GB300-Check {args[-1]} OK\n".encode())
        return subprocess.CompletedProcess(cmd, int(error) if isinstance(error, int) else 0)

    def run_deploy(self, plan=False):
        with patch.object(deploy, "_BOOT", self.local), patch.object(deploy.subprocess, "run", self.ssh), \
                redirect_stdout(self.terminal):
            return deploy.install_tools(self.hosts, self.root, self.logs, plan=plan)

    def test_probe_reads_platform_and_loader_listing_without_loading_libraries(self):
        files = {"/etc/os-release": 'ID=ubuntu\nVERSION_ID="24.04"\n',
                 "/proc/sys/kernel/random/boot_id": profile(1)["boot"]}
        replies = {("dpkg", "--print-architecture"): "arm64\n",
                   (sys.executable, "-I", "-B", "-c",
                    "from pyverbs import device, pd, cq, mr, qp, addr, wr, enums, pyverbs_error; print('ready')"): "ready\n",
                   ("/sbin/ldconfig", "-p"): " libcuda.so.1 (libc6,AArch64) => /lib/libcuda.so.1\n"}
        with patch("builtins.open", side_effect=lambda name, **kw: io.StringIO(files[name])), \
                patch("os.uname", return_value=SimpleNamespace(machine="aarch64")), \
                patch("os.sysconf", return_value=65536), patch("os.path.isfile", side_effect=lambda p: p == "/lib/libcuda.so.1"), \
                patch("shutil.which", side_effect=lambda name: name != "nvme"), \
                patch("subprocess.check_output", side_effect=lambda args, **kw: replies[args]), \
                redirect_stdout(self.terminal):
            exec(compile(deploy._PROBE, "probe", "exec"), {})
        version, missing, data = json.loads(self.terminal.getvalue())
        self.assertEqual(missing, ["nvme"])
        self.assertEqual(data["boot"], profile(1)["boot"])
        self.assertEqual(data["missing_libs"], ["libnccl.so.2"])
        self.assertFalse(deploy._platform_gap(data))

    def test_preflight_distinguishes_tool_library_and_platform(self):
        compile(deploy._PROBE, "probe", "exec")
        self.profiles["tray01"].update(missing_libs=["libnccl.so.2"])
        self.profiles["tray09"].update(missing=["nvme"])
        with patch.object(deploy.subprocess, "run", self.ssh), redirect_stdout(self.terminal):
            self.assertEqual(deploy.check_tools(self.hosts), 0)
            self.profiles["tray17"].update(page=4096)
            self.assertEqual(deploy.check_tools(self.hosts), 1)
        self.assertFalse(self.calls)
        for note in ("未找到 libnccl.so.2", "缺少或不可执行 nvme", "运行库 17/18",
                     "T17 系统页大小不符合", "预检工具齐全 17/18"):
            self.assertIn(note, self.terminal.getvalue())

    def test_all_trays_get_only_software_and_no_password(self):
        self.assertEqual(self.run_deploy(), 0)
        self.assertEqual(self.calls, [(host, "install") for host in self.hosts])
        self.assertEqual(len(list(self.logs.iterdir())), 18)
        self.assertIn("整柜离线安装完成 18/18", self.terminal.getvalue())
        with self.assertRaises(ValueError):
            self.run_deploy()
        self.assertEqual(len(self.calls), 18)

    def test_wrong_head_or_duplicate_head_stops_before_transfer(self):
        self.local.write_text(profile(99)["boot"])
        self.assertEqual(self.run_deploy(), 1)
        self.assertFalse(self.calls)
        self.assertIn("整柜未分发", (self.logs / "T18.log").read_text())
        self.logs = self.root / "again"
        self.local.write_text(profile(1)["boot"])
        self.profiles["tray12"]["boot"] = profile(1)["boot"]
        self.assertEqual(self.run_deploy(), 1)
        self.assertFalse(self.calls)

    def test_plan_skips_bad_hosts_and_continues_after_transport_failure(self):
        self.profiles["tray02"].update(arch="x86_64")
        self.profiles["tray03"].update(version="22.04")
        self.profiles["tray04"].update(page=4096)
        self.profiles["tray05"].update(boot=profile(6)["boot"])
        self.profiles["tray07"].update(boot="wrong")
        self.profiles["tray08"].update(deb="amd64")
        self.profiles["tray09"] = {}
        self.failures.update(tray10="timeout", tray11=77, tray12="missing_marker")
        self.assertEqual(self.run_deploy(plan=True), 1)
        self.assertEqual(self.calls, [(self.hosts[i], "plan") for i in [0, *range(9, 18)]])
        self.assertIn("整柜安装预演完成 7/18", self.terminal.getvalue())
        self.assertIn("超时", (self.logs / "T10.log").read_text())
        self.assertIn("返回码 77", (self.logs / "T11.log").read_text())
        self.assertIn("缺少远端完成记录", (self.logs / "T12.log").read_text())
        self.assertIn("安装预演完成", (self.logs / "T18.log").read_text())

    def test_wrong_or_external_files_never_sent(self):
        original = self.checks.read_text()
        for bad in ("", original * 2, original.replace("arm64.deb", "amd64.deb"),
                    original.replace("apt_arm64/", "apt_arm64/../")):
            self.checks.write_text(bad)
            with self.assertRaises(ValueError):
                self.run_deploy()
        self.checks.write_text(original)
        self.deb.unlink()
        self.deb.symlink_to(self.script)
        with self.assertRaises(ValueError):
            self.run_deploy()
        self.assertFalse(self.calls)

    def test_pyverbs_failure_is_only_a_tool_gap(self):
        def probe(args, **kw):
            if args[0] == sys.executable:
                self.assertEqual(args[1:4], ("-I", "-B", "-c"))
                self.assertIn("from pyverbs import", args[4])
                self.assertEqual(kw["timeout"], 2)
                raise subprocess.TimeoutExpired(args, 2)
            return "arm64" if args[0] == "dpkg" else ""

        with patch("builtins.open", side_effect=lambda name, **kw: io.StringIO("")), \
                patch("os.uname", return_value=SimpleNamespace(machine="aarch64")), \
                patch("os.sysconf", return_value=65536), patch("os.path.isfile", return_value=False), \
                patch("shutil.which", return_value=True), patch("subprocess.check_output", side_effect=probe), \
                redirect_stdout(io.StringIO()) as raw:
            exec(compile(deploy._PROBE, "probe", "exec"), {})
        version, missing, data = json.loads(raw.getvalue())
        self.assertEqual(missing, ["pyverbs"])
        self.profiles["tray08"]["missing"] = missing
        with patch.object(deploy.subprocess, "run", self.ssh), redirect_stdout(self.terminal):
            self.assertEqual(deploy.check_tools(self.hosts), 0)
        text = self.terminal.getvalue()
        self.assertIn("预检工具齐全 17/18", text)
        self.assertIn("无法导入 pyverbs", text)
        self.assertIn("python3-pyverbs T08", text)
        self.assertIn("可用 --start", text)

    def test_pyverbs_skip_is_visible_without_blocking_other_hosts(self):
        def send(host, stream, boot, hashes, action, log):
            if host == "tray03":
                log.write("跳过 python3-pyverbs，依赖不兼容\n待补装 ethtool\n".encode())
            return ""

        with patch.object(deploy, "_send", send):
            self.assertEqual(self.run_deploy(plan=True), 0)
        self.assertIn("T03 跳过 python3-pyverbs", self.terminal.getvalue())
        self.assertIn("整柜安装预演完成 18/18", self.terminal.getvalue())
        self.assertIn("待补装 ethtool", (self.logs / "T03.log").read_text(encoding="utf-8"))
        self.assertIn("本次无可补装软件", deploy._RECEIVE)
