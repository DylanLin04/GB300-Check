"""模拟托盘离线补装。全部系统命令使用桩，不执行 apt 或访问设备。"""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import os
import subprocess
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
        probe = patch.object(subprocess, "check_output", side_effect=subprocess.CalledProcessError(1, "pyverbs"))
        self.probe = probe.start()
        self.addCleanup(probe.stop)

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

    def test_vendor_nccl_is_detected_without_loading_it(self):
        self.command.side_effect = ["", "", "", "", "", ""]
        with patch.dict(os.environ, {"LD_LIBRARY_PATH": ":/vendor/nccl:relative"}), \
                patch.object(os, "geteuid", side_effect=[1001, 0]), \
                patch.object(os.path, "isfile", side_effect=lambda p: p == "/vendor/nccl/libnccl.so.2"), \
                patch.object(self.installer.shutil, "which", return_value=None), \
                patch.object(self.installer, "pyverbs_ready", return_value=False):
            self.assertIn("libnccl2", self.installer.inventory())
            self.assertNotIn("libnccl2", self.installer.inventory())

    def test_root_plan_keeps_login_only_tools_and_requires_a_preview(self):
        script = self.installer
        existing = set(script.TOOLS) - {"libnccl2", "ethtool"}
        with patch.object(os, "geteuid", return_value=0), patch.object(script, "check_platform"), \
                patch.object(script, "inventory", return_value=existing), patch.object(script, "Path") as path, \
                patch.object(script, "TemporaryDirectory"), patch.object(script, "index_packages") as index, \
                patch.object(script, "isolated_apt"), patch.object(script, "apply_plan") as apply, redirect_stdout(io.StringIO()):
            log = path.return_value
            log.is_symlink.return_value = False
            log.is_file.return_value = False
            with self.assertRaisesRegex(ValueError, "预演记录"):
                script.main(["install"])
            apply.assert_not_called()
            log.is_file.return_value = True
            log.stat.return_value.st_size = 32
            log.read_text.return_value = "待补装 ethtool\n"
            script.main(["install"])
            self.assertEqual(apply.call_args.args[1], {"ethtool"})
            self.assertIn("libnccl2", index.call_args.args[1])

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

    def test_pyverbs_preserves_installed_and_already_importable_versions(self):
        script = self.installer
        for package, imported, keep in ((False, False, False), (False, True, True), (True, False, True)):
            with self.subTest(package=package, imported=imported), redirect_stderr(io.StringIO()) as log:
                self.command.side_effect = ["", "python3-pyverbs arm64 installed" if package else "", ""]
                self.probe.side_effect = None if imported else subprocess.TimeoutExpired("pyverbs", 2)
                self.probe.return_value = "ready"
                with patch.object(script.shutil, "which", return_value=None):
                    self.assertEqual("python3-pyverbs" in script.inventory(), keep)
                self.assertEqual(self.probe.call_args.args[0][1:4], ["-I", "-B", "-c"])
                self.assertEqual("已有软件包但无法导入" in log.getvalue(), package and not imported)

    def test_pyverbs_checks_login_environment_only_without_elevation(self):
        script = self.installer
        self.probe.side_effect = None
        self.probe.return_value = "ready"
        with patch.object(script.shutil, "which", return_value="/vendor/bin/python3"), \
                patch.object(os, "geteuid", side_effect=[1001, 0]):
            self.assertTrue(script.pyverbs_ready())
            self.assertEqual(self.probe.call_args.args[0][0], "/vendor/bin/python3")
            self.assertIsNone(self.probe.call_args.kwargs["env"])
            self.assertTrue(script.pyverbs_ready())
            self.assertEqual(self.probe.call_args.args[0][0], script.sys.executable)
            self.assertEqual(self.probe.call_args.kwargs["env"], script.ENV)

    def test_pyverbs_preserves_driver_stack_and_uses_only_approved_dependencies(self):
        script = self.installer
        vendor = {"rdma-core", "libibverbs1", "librdmacm1t64", "ibverbs-providers"}
        self.assertFalse(vendor & (set(script.TOOLS) | script.AUX))
        planned = {"python3-pyverbs", "libpython3.12t64"}
        self.command.side_effect = ["", "Inst libpython3.12t64 (3.12 local)\nInst python3-pyverbs (50 local)", ""]
        with patch.object(script, "inventory", return_value=planned), redirect_stdout(io.StringIO()) as output:
            script.apply_plan("install", {"python3-pyverbs"}, planned, {}, planned)
        self.assertIn("待补装 libpython3.12t64 python3-pyverbs", output.getvalue())
        self.assertEqual(self.command.call_args.args[1], "-y")
        self.assertFalse(vendor & set(self.command.call_args.args))

    def test_pyverbs_dependency_conflict_skips_only_rdma_module(self):
        script = self.installer
        for mode in ("plan", "install"):
            with self.subTest(mode=mode), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.command.reset_mock()
                self.command.side_effect = ["", ValueError("依赖不兼容"), "Inst ethtool (1.0 local)", ""]
                with patch.object(script, "inventory", return_value={"ethtool"}):
                    script.apply_plan(mode, {"python3-pyverbs", "ethtool"},
                                      {"python3-pyverbs", "libpython3.12t64", "ethtool"}, {})
                self.assertIn("跳过 python3-pyverbs", err.getvalue())
                self.assertIn("待补装 ethtool", out.getvalue())
                self.assertEqual(self.command.call_args.args[1], "-s" if mode == "plan" else "-y")
                self.assertNotIn("python3-pyverbs", self.command.call_args.args)
                self.assertNotIn("libpython3.12t64", self.command.call_args.args)

    def test_only_missing_pyverbs_is_incompatible_no_install(self):
        self.command.side_effect = ["", ValueError("依赖不兼容")]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.installer.apply_plan("install", {"python3-pyverbs"}, {"python3-pyverbs"}, {})
        self.assertIn("跳过 python3-pyverbs", err.getvalue())
        self.assertIn("本次无可补装软件", out.getvalue())
        self.assertEqual(self.command.call_count, 2)

    def test_pyverbs_must_not_expand_previous_plan_or_leak_into_fallback(self):
        script = self.installer
        missing = {"python3-pyverbs", "ethtool"}
        available = missing | {"libpython3.12t64"}
        self.command.side_effect = ["", "Inst ethtool (1.0 local)", ""]
        with patch.object(script, "inventory", return_value={"ethtool"}), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            script.apply_plan("install", missing, available, {}, approved={"ethtool"})
        for call in self.command.call_args_list:
            self.assertNotIn("python3-pyverbs", call.args)
        self.command.side_effect = ["", ValueError("依赖不兼容"),
                                    "Inst ethtool (1.0 local)\nInst libpython3.12t64 (3.12 local)"]
        with redirect_stderr(io.StringIO()), self.assertRaises(ValueError):
            script.apply_plan("install", missing, available, {})
