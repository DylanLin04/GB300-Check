"""模拟托盘离线补装。全部系统命令使用桩，不执行 apt 或访问设备。"""
from contextlib import redirect_stdout
import hashlib
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import patch


class OfflineInstall(unittest.TestCase):
    def setUp(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "install_on_gb300.sh"
        text = script.read_text(encoding="utf-8").split("<<'PYTHON'\n", 1)[1].rsplit("\nPYTHON", 1)[0]
        self.installer = ModuleType("offline_install")
        exec(compile(text, str(script), "exec"), vars(self.installer))
        stub = patch.object(self.installer, "command", side_effect=AssertionError("禁止运行系统命令"))
        self.command = stub.start()
        self.addCleanup(stub.stop)

    def test_architecture_and_privilege_checks(self):
        script = self.installer
        with self.assertRaises(ValueError):
            script.main([])
        with patch.object(os, "geteuid", return_value=1001), self.assertRaises(PermissionError):
            script.main(["install"])
        self.command.assert_not_called()
        with patch.object(Path, "read_text", return_value='ID=ubuntu\nVERSION_ID="24.04"\n'), \
                patch.object(os, "sysconf", return_value=65536) as page:
            self.command.side_effect = ["amd64", "arm64", "arm64"]
            with self.assertRaises(ValueError):
                script.check_platform()
            script.check_platform()
            page.return_value = 4096
            with self.assertRaises(ValueError):
                script.check_platform()

    def test_distro_packages_and_vendor_tools_are_preserved(self):
        self.command.side_effect = ["", "pciutils arm64 installed\nethtool arm64 config-files\n"
                                    "ipmitool amd64 installed\n", " libnccl.so.2 (libc6,AArch64) => /lib/test"]
        with patch.object(self.installer.shutil, "which", side_effect=lambda cmd: cmd in ("lspci", "ping")):
            self.assertEqual(self.installer.inventory(), {"pciutils", "iputils-ping", "libnccl2"})

    def test_private_index_excludes_existing_and_system_stack(self):
        script = self.installer
        with TemporaryDirectory() as folder:
            root = Path(folder)
            old_path = Path.cwd()
            os.chdir(root)
            try:
                work = root / "index"
                work.mkdir()
                Path("apt_arm64").mkdir()
                checks = []
                for name in ("ethtool", "pciutils", "libc6", "nvidia-driver-test"):
                    f = Path("apt_arm64") / f"{name}_1.0+local_arm64.deb"
                    f.write_bytes(b"fixture")
                    checks.append(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f}\n")
                manifest = Path("SHA256SUMS")
                existing = set(script.TOOLS) - {"ethtool"}
                manifest.write_text("".join(checks))
                self.command.side_effect = ["Package: ethtool\nArchitecture: arm64\nVersion: 1.0\n",
                                            "Package: ethtool\nArchitecture: amd64\n"]
                self.assertEqual(script.index_packages(work, existing), {"ethtool"})
                self.assertEqual(self.command.call_count, 1)
                self.assertNotIn("libc6", (work / "Packages").read_text())
                with self.assertRaises(ValueError):
                    script.index_packages(work, existing)
                for bad in (checks[0].replace("arm64.deb", "amd64.deb"),
                            checks[0].replace("apt_arm64/", "../"), "f" * 64 + checks[0][64:]):
                    manifest.write_text(bad)
                    with self.assertRaises(ValueError):
                        script.index_packages(work, existing)
            finally:
                os.chdir(old_path)

    def test_local_sources_and_simulation(self):
        script = self.installer
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as output:
            root = Path(folder).resolve()
            env = script.isolated_apt(root)
            self.assertIn("file://", (root / "sources.list").read_text())
            self.assertNotIn("http", (root / "sources.list").read_text())
            self.assertIn('Dir::Etc::sourceparts "-";', Path(env["APT_CONFIG"]).read_text())
            self.command.side_effect = ["", "Inst ethtool (1.0 local [arm64])\nConf ethtool (1.0 local [arm64])"]
            script.apply_plan("plan", {"ethtool"}, {"ethtool"}, env)
            self.assertEqual(output.getvalue(), "待补装 ethtool\n")
            self.assertEqual(self.command.call_count, 2)
            self.assertEqual(self.command.call_args.args[:2], ("apt-get", "-s"))

    def test_reject_changes_to_existing_packages(self):
        for action in ("Remv libpci3 [1.0]", "Purg libpci3 [1.0]", "Inst ethtool [1.0] (2.0 local [arm64])",
                       "Inst libc6 (1.0 local [arm64])", "Conf unrelated (1.0 local [arm64])", ""):
            with self.subTest(action=action):
                self.command.reset_mock()
                self.command.side_effect = ["", action]
                with self.assertRaises(ValueError):
                    self.installer.apply_plan("install", {"ethtool"}, {"ethtool"}, {})
                self.assertEqual(self.command.call_count, 2)

    def test_install_only_after_simulation_and_verify(self):
        script = self.installer
        self.command.side_effect = ["", "Inst ethtool (1.0 local [arm64])", ""]
        with patch.object(script, "inventory", return_value={"ethtool"}), redirect_stdout(io.StringIO()):
            script.apply_plan("install", {"ethtool"}, {"ethtool"}, {"APT_CONFIG": "mock"})
        simulate, install = self.command.call_args_list[1:]
        self.assertEqual(simulate.args[1], "-s")
        self.assertEqual(install.args[1], "-y")
        self.assertEqual(install.args[2:], simulate.args[2:])
        self.assertIn("--no-remove", install.args)
        self.assertIn("--no-upgrade", install.args)
        self.assertEqual(install.kwargs, simulate.kwargs)

    def test_changed_admin_environment_cannot_expand_preview(self):
        self.command.side_effect = ["", "Inst ethtool (1.0 local [arm64])\nInst libnccl2 (1.0 local [arm64])"]
        with self.assertRaisesRegex(ValueError, "超过预演"):
            self.installer.apply_plan("install", {"ethtool"}, {"ethtool", "libnccl2"}, {}, {"ethtool"})
        self.assertEqual(self.command.call_count, 2)
