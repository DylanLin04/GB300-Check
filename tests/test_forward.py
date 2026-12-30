"""Exercise the standalone jump-host entry with only a local argument recorder on PATH."""
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


class ForwardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        shutil.copyfile(Path(__file__).resolve().parents[1] / "run_gb300.sh", self.folder / "run_gb300.sh")
        # No real ssh binary, site files or collector can be reached by this script.
        (self.folder / "cat").symlink_to(shutil.which("cat"))
        stub = self.folder / "ssh"
        stub.write_text('#!/bin/sh\n'
                        '[ -z "$SSH_USER$GB300_SUDO$HOSTS_FILE$ACCEPT_CONFIG$RACK_DEVICES$REPORT_DIR" ] || exit 99\n'
                        'printf "%s\\n" "$@"\nexit 23\n')
        stub.chmod(0o700)

    def invoke(self, *args, target="rack-t01", **env):
        return subprocess.run(["/bin/bash", "run_gb300.sh", "--via-t01", target, *args], cwd=self.folder,
                              env=dict(PATH=str(self.folder), **env), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", timeout=3)

    def test_only_t01_runs_the_approved_command_and_returns_its_exit_status(self):
        for args in (["--deploy"], ["--rack-status"], ["--start"], ["--run", "08", "--trays", "T01,T02"],
                     ["--start", "--trays", "T03"], ["--run", "01,02"], ["--deploy", "--powered-safe"], ["--start", "--powered-safe"],
                     ["--finish", "20261230_132400"], ["--finish", "20261230_132400_123456"],
                     ["--run", "02", "--powered-safe"],
                     ["--run", "01,02", "--powered-safe", "--functional", "--attended"],
                     ["--run", "01", "--powered-safe", "--functional", "--attended", "--trays", "T18"],
                     ["--run", "01,02", "--powered-safe", "--functional", "--attended", "--trays", "T01-T17"],
                     ["--start", "--powered-safe", "--functional", "--attended", "--trays", "T01,T03"]):
            with self.subTest(args=args):
                proc = self.invoke(*args, HOSTS_FILE="not-forwarded", REPORT_DIR="not-forwarded")
                self.assertEqual(proc.returncode, 23, proc.stderr)
                *options, marker, alias, remote = proc.stdout.splitlines()
                self.assertEqual((marker, alias), ("--", "rack-t01"))
                for required in ("-n", "-T", "StrictHostKeyChecking=yes", "BatchMode=yes",
                                 "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes",
                                 "ControlPath=none", "PermitLocalCommand=no"):
                    self.assertIn(required, options)
                self.assertEqual(shlex.split(remote), ["exec", "env", "-u", "SSH_USER", "-u", "GB300_SUDO",
                                                       "bash", "/opt/gb300-check/run_gb300.sh", *args])

    def test_jump_host_does_not_override_login_or_elevate_collector(self):
        expected = self.invoke("--deploy", "--powered-safe")
        self.assertEqual(expected.returncode, 23)
        for env in (dict(SSH_USER="root"), dict(GB300_SUDO="1"),
                    dict(SSH_USER="root -o Flag", GB300_SUDO="1 extra")):
            with self.subTest(env=env):
                proc = self.invoke("--deploy", "--powered-safe", **env)
                self.assertEqual(proc.returncode, 23, proc.stderr)
                self.assertEqual(proc.stdout, expected.stdout)

    def reject(self, *args, **env):
        proc = self.invoke(*args, **env)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertFalse(proc.stdout)

    def test_rejects_extra_commands_arguments_and_environment_before_ssh(self):
        for target in ("", "-oBad", "user@target", "a b", "alias;exit", "alias\nother"):
            self.reject("--deploy", "--powered-safe", target=target)
        for args in ([], ["--start", "--install-tools"], ["--deploy", "--start"], ["--deploy", "--powered-safe", "--install-tools"],
                     ["--start", "--powered-safe", "--trays", "T01"], ["--run", "04", "--powered-safe"],
                     ["--start", "--powered-safe", "--functional"], ["--run", "01,02 --powered-safe"],
                     ["--start", "--powered-safe", "--attended"], ["--finish"], ["--finish", "latest"],
                     ["--finish", "20261230_132400;exit"], ["--finish", "20261230_132400", "--site", "/tmp"],
                     ["--start", "--powered-safe", "--output", "reports"], ["--prepare"]):
            with self.subTest(args=args):
                self.reject(*args)
        for slots in ("T00", "T19", "T01 T03", "T01,T01", "T18-T01", "T03,T01",
                      "T01-T02,T03", "T01;", "T01\nT03", "T01-"):
            self.reject("--start", "--powered-safe", "--functional", "--attended", "--trays", slots)
