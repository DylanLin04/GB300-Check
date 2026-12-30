"""Simulate device permissions and system attributes, without opening device nodes."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gb300 import access


class DeviceAccess(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dev, self.sys, self.proc = [Path(tmp.name) / name for name in ("dev", "sys", "proc")]
        self.limit, self.denied = 65536, set()
        for mock in (
            patch.multiple(access, _DEV=self.dev, _SYS=self.sys, _PROC=self.proc),
            patch.object(Path, "is_char_device", Path.is_file),
            patch.object(os, "access", side_effect=lambda path, mode: path.exists() and
                         (mode == os.F_OK or path not in self.denied)),
            patch.object(access.resource, "getrlimit", side_effect=lambda key: (self.limit, 65536)),
            patch.object(os, "sysconf", return_value=65536),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def put(self, path, value="", denied=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        if denied:
            self.denied.add(path)

    def adapter(self, num=2, device="mlx5_4", pci="15B3:1023", state="4: ACTIVE"):
        self.put(self.sys / f"infiniband_verbs/uverbs{num}/ibdev", device + "\n")
        self.put(self.sys / f"infiniband/{device}/device/uevent", f"PCI_ID={pci}\n")
        self.put(self.sys / f"infiniband/{device}/ports/1/state", state)
        self.put(self.dev / f"infiniband/uverbs{num}", denied=True)
        self.put(self.proc / "self/status", "CapEff:\t0000000000000000\n")

    def test_missing_nodes_are_not_permission_denials(self):
        self.limit = 0
        self.assertEqual(access.device_gaps(), [])
        self.adapter()
        (self.dev / "infiniband/uverbs2").unlink()
        self.assertEqual(access.device_gaps(), [])

    def test_gpu_only_checks_current_minor_and_control_devices(self):
        self.put(self.proc / "driver/nvidia/gpus/0000:10:00.0/information", "Device Minor: 3\n")
        for name in ("nvidia3", "nvidia5", "nvidia-uvm", "nvidia-uvm-tools", "nvidiactl"):
            self.put(self.dev / name, denied=True)
        gaps = access.device_gaps()
        self.assertEqual(len(gaps), 3)
        for name in ("nvidia3", "nvidiactl", "nvidia-uvm"):
            self.assertTrue(any(f"/{name} " in note for note in gaps))

    def test_gpu_fallback_when_proc_information_is_unavailable(self):
        self.put(self.dev / "nvidia0", denied=True)
        self.assertIn("nvidia0", access.device_gaps()[0])

    def test_unused_channels_do_not_require_access(self):
        channels = self.dev / "nvidia-caps-imex-channels"
        self.put(channels / "channel0", denied=True)
        self.assertIn("IMEX", access.device_gaps()[0])
        self.put(channels / "channel7")
        self.assertEqual(access.device_gaps(), [])
        self.denied.add(channels)
        self.assertIn("IMEX", access.device_gaps()[0])

    def test_active_verb_is_mapped_by_ibdev_not_by_index(self):
        self.adapter()
        self.adapter(3, "mlx5_0", "15b3:a2dc")
        self.adapter(4, "mlx5_1", state="1: DOWN")
        self.adapter(5, "mlx5_2", pci="15b3:1017")
        gaps = access.device_gaps()
        self.assertEqual(len(gaps), 2)
        self.assertIn("uverbs2", gaps[0])
        self.assertIn("mlx5_4", gaps[0])
        self.assertIn("uverbs3", gaps[1])
        self.assertIn("mlx5_0", gaps[1])

    def test_memlock_uses_system_page_and_respects_capability(self):
        self.adapter()
        self.denied.clear()
        for self.limit in (access.resource.RLIM_INFINITY, 65536):
            self.assertEqual(access.device_gaps(), [])
        self.limit = 4096
        note, = access.device_gaps()
        self.assertIn("memlock", note)
        self.assertIn("65536", note)
        self.put(self.proc / "self/status", "CapEff:\t0000000000004000\n")
        self.assertEqual(access.device_gaps(), [])

    def test_remote_module_requires_no_local_import(self):
        scope = {}
        exec(compile(Path(access.__file__).read_text(), "access.py", "exec"), scope)
        scope.update(_DEV=self.dev, _PROC=self.proc, _SYS=self.sys)
        self.put(self.dev / "nvidiactl", denied=True)
        self.assertIn("nvidiactl", scope["device_gaps"]()[0])


class SudoPreflight(unittest.TestCase):
    def test_parent_directory_denial_does_not_abort_other_probes(self):
        config = Path("/etc/nvidia-imex/nodes_config.cfg")
        def unreadable(path):
            if path == config:
                raise PermissionError()
            raise FileNotFoundError()

        with patch.object(Path, "stat", unreadable), patch.object(access, "_attribute", return_value="1"), \
                patch.object(access, "_nodes", return_value=[]), patch.object(os.path, "isfile", return_value=False):
            self.assertEqual(list(access._required()), [
                ["/usr/bin/cat", str(config)], ["/usr/bin/dmesg", "--color=never"]])

    def test_restricted_ipmi_and_nvme_commands_match_runtime(self):
        from gb300 import worker
        devices = [Path("/dev/nvme4"), Path("/dev/nvme1n1")]
        with patch.object(access, "_nodes", side_effect=[[devices[0]], [devices[1]]]), \
                patch.object(access, "_access", return_value=False), patch.object(os.path, "isfile", return_value=True), \
                patch.object(os, "access", return_value=False), patch.object(access, "_attribute", return_value="1"):
            commands = list(access._required())
        self.assertTrue(all(worker._approved(cmd) for cmd in commands))
        self.assertEqual(len([cmd for cmd in commands if "ipmitool" in cmd[0]]), 4)
        self.assertIn(["/usr/sbin/nvme", "smart-log", "/dev/nvme4", "-o", "json"], commands)
        self.assertEqual(commands[-1][1:3], ["if=/dev/nvme1n1", "of=/dev/null"])

    def test_read_serial_and_check_policy_without_opening_disks(self):
        import subprocess
        from types import SimpleNamespace
        commands = [["/usr/bin/cat", "/sys/class/dmi/id/product_serial"],
                    ["/usr/bin/dd", "if=/dev/nvme0n1", "of=/dev/null", "bs=4096", "count=1",
                     "iflag=direct,nofollow,nonblock"]]
        need = SimpleNamespace(returncode=1, stderr=b"sudo: a password is required")
        ok = SimpleNamespace(returncode=0, stderr=b"")
        denied = SimpleNamespace(returncode=1, stderr=b"sudo: incorrect password")
        with patch.object(access, "device_gaps", return_value=[]), \
                patch.object(access, "_required", return_value=commands), patch.object(os, "geteuid", return_value=501), \
                patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="account")), \
                patch.object(subprocess, "run", side_effect=[need, need, ok, ok, ok, need, denied]) as run:
            self.assertTrue(access.check()["password"])
            data = access.check(b"test-pass")
            self.assertTrue(data["authenticated"])
            self.assertEqual(data["checked"], 2)
            self.assertNotIn("test-pass", repr(data))
            rejected = access.check(b"bad")
            self.assertFalse(rejected["authenticated"])
            self.assertTrue(rejected["gaps"])
        for call in run.call_args_list:
            cmd = call.args[0]
            self.assertEqual(cmd[0], "/usr/bin/sudo")
            if "/usr/bin/dd" in cmd:
                self.assertIn("-l", cmd)
            self.assertNotIn("test-pass", str(cmd))
            self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(run.call_args_list[2].kwargs["input"], b"test-pass\n")

    def test_passwordless_listing_may_still_require_authentication(self):
        import subprocess
        from types import SimpleNamespace
        ok = SimpleNamespace(returncode=0, stderr=b"")
        need = SimpleNamespace(returncode=1, stderr=b"sudo: a password is required")
        queries = [["/usr/sbin/nvme", "smart-log", "/dev/nvme0", "-o", "json"]]
        with patch.object(access, "device_gaps", return_value=[]), \
                patch.object(access, "_required", return_value=queries), patch.object(os, "geteuid", return_value=501), \
                patch("pwd.getpwuid", return_value=SimpleNamespace(pw_name="account")), \
                patch.object(subprocess, "run", side_effect=[ok, need, ok, need, ok, ok, ok]) as run:
            self.assertTrue(access.check()["password"])
            self.assertTrue(access.check(b"test-input")["authenticated"])
            self.assertFalse(access.check()["password"])
        for call in run.call_args_list:
            cmd = call.args[0]
            self.assertIn("-k", cmd)
            self.assertNotIn("test-input", str(cmd))
            if "-v" in cmd:
                self.assertNotIn("/usr/sbin/nvme", cmd)
            else:
                self.assertIn("-l", cmd)

    def test_first_rejected_password_cannot_be_sent_to_the_rest(self):
        from gb300 import deploy
        def probe(host, secret=b""):
            return dict(user="op", gaps=["拒绝"] if secret else [], password=not secret,
                        checked=1, authenticated=False)
        with patch.object(deploy, "_access", side_effect=probe) as call, \
                patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value="dummy"), \
                patch("builtins.print"):
            creds, ok = deploy.authorize(["one", "two", "three"])
            self.assertFalse(ok)
            self.assertEqual(creds, {})
            self.assertEqual([c.args for c in call.call_args_list if len(c.args) == 2], [("one", b"dummy")])

    def test_only_challenged_hosts_and_no_omitted_tray(self):
        from gb300 import deploy
        def probe(host, secret=b""):
            return dict(user="op", gaps=[], password=host != "two" and not secret, checked=2,
                        authenticated=bool(secret))
        with patch.object(deploy, "_access", side_effect=probe) as call, \
                patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value="dummy") as ask, \
                patch("builtins.print") as output:
            creds, ok = deploy.authorize(["one", "two", "three", "four"], omit=("T03",))
            self.assertTrue(ok)
            self.assertEqual(creds, {"one": b"dummy", "four": b"dummy"})
            ask.assert_called_once()
            self.assertNotIn("three", str(call.call_args_list))
            self.assertNotIn("dummy", str(output.call_args_list))

    def test_permission_denial_fails_precheck_and_identifies_tray(self):
        from gb300 import deploy
        row = dict(user="user", password=True, checked=0, gaps=[])
        profile = dict(arch="aarch64", deb="arm64", system="ubuntu", version="24.04",
                       page=65536, missing=[], missing_libs=[])
        with patch.object(deploy, "_profiles", return_value=[(profile, "")]), \
                patch.object(deploy, "_access", return_value=row), patch("sys.stdin.isatty", return_value=False), \
                patch("getpass.getpass", side_effect=AssertionError), patch("builtins.print") as output:
            self.assertEqual(deploy.check_tools(["one"]), 1)
        self.assertIn("T01 权限待处理", str(output.call_args_list))
        self.assertIn("权限预检无已知缺项 0/1", str(output.call_args_list))

    def test_distinct_passwords_are_bound_to_one_tray_each(self):
        from gb300 import deploy
        def probe(host, secret=b""):
            if secret:
                self.assertEqual(secret, (host + "-only").encode())
            return dict(user="op", gaps=[], password=not secret, checked=int(bool(secret)),
                        authenticated=bool(secret))
        with patch.object(deploy, "_access", side_effect=probe), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("getpass.getpass", side_effect=["", "one-only", "two-only"]), patch("builtins.print") as output:
            creds, ok = deploy.authorize(["one", "two"])
        self.assertTrue(ok)
        self.assertEqual(creds, {"one": b"one-only", "two": b"two-only"})
        self.assertNotIn("-only", str(output.call_args_list))
