"""CLI safety checks using only temporary, synthetic local files."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import warnings

from gb300 import acceptance as cli, report_gen, session


class CliTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict("os.environ", {k:str(self.root / k) for k in
                            ("RACK_DEVICES","ACCEPT_CONFIG","HOSTS_FILE")}))
        self.snapshot = self.root / "snapshot.json"
        self.snapshot.write_text(json.dumps({
            "rack_id": "synthetic", "captured_at": "2026-01-01T01:00:00Z",
            "feeds": "OK", "redundancy": "N+N", "interlocks_ok": True, "operation_permitted": False,
        }), encoding="utf-8")
        self.options = ["--management", "--snapshot", str(self.snapshot), "--output", str(self.root)]
        self.out, self.err = io.StringIO(), io.StringIO()
        stack.enter_context(redirect_stdout(self.out))
        stack.enter_context(redirect_stderr(self.err))
        stack.enter_context(patch.object(cli.os, "umask"))
        for target in ("gb300.deploy.fetch", "gb300.redfish.collect", "gb300.worker.Context.cmd",
                       "gb300.worker.Context.read", "subprocess.Popen", "socket.create_connection"):
            stub = stack.enter_context(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(stub.assert_not_called)

    def collect(self):
        self.assertEqual(cli.main(self.options), 1, self.err.getvalue())
        folder, = self.root.glob("session_*")
        return folder

    def test_invalid_flags_never_enter_collection(self):
        flags = ["--functional", "--attended"]
        cases = [
            ["--install-tools"], ["--plan-tools"], ["--deploy", "--functional"],
            ["--deploy", "--install-tools", "--check-only", "--powered-safe"],
            ["--start", "--powered-safe", "--install-tools"], ["--prepare", "--plan-tools"],
            [], ["04"], ["--run", "00,04"], ["--run", "00,00"], ["03", "300"], ["--rack"], ["--local"], ["--management"],
            ["--rack", "--powered-safe", "--local"], ["--local", "--powered-safe", "--hosts", "hosts"],
            ["--rack", "--powered-safe", "--redfish", "urls"], ["--rack", "--powered-safe", *flags],
            ["--local", "--powered-safe", *flags], [*self.options, *flags],
            [*self.options, "--ca-file", "ca"], [*self.options, "--powered-safe"],
            [*self.options, "--duration", "10"], [*self.options, "--repeat", "2"],
            ["--manag", "--snapshot", "snapshot"], ["--pack", "s", "--site", "file"],
            ["--report", "s", "--snapshot", "file"], ["--pack", "s", "--report", "s"],
        ]
        with patch.object(cli, "collect", side_effect=AssertionError("unexpected collection")):
            for args in cases:
                with self.subTest(args=args):
                    with self.assertRaises(SystemExit) as error:
                        cli.parse(args)
                    self.assertEqual(error.exception.code, 2)

    def test_blank_session_argument_never_launches_collection(self):
        with patch.object(cli, "collect", side_effect=AssertionError("unexpected collection")):
            for flag in ("--report", "--pack", "--finish"):
                for blank in ("", "   "):
                    with self.subTest(flag=flag, blank=blank), self.assertRaises(SystemExit) as error:
                        cli.main([flag, blank])
                    self.assertEqual(error.exception.code, 2)
                self.assertEqual(cli.main([flag, "--output", str(self.root)]), 3)

    def test_latest_ignores_backup_named_like_a_session(self):
        folder = self.collect()
        archive = self.root / "session_backup"
        archive.mkdir()
        for name in ("run_data.json", "SHA256SUMS"):
            (archive / name).write_text("backup")
        self.assertEqual(cli.find_session("latest", self.root), folder)

    def test_offline_deployment_needs_explicit_mode_and_valid_media(self):
        hosts = self.root/"hosts.txt"
        hosts.write_text("".join(f"tray{i:02d}\n" for i in range(1, 19)))
        args = ["--deploy", "--hosts", str(hosts), "--output", str(self.root)]
        with patch.object(cli.sys, "platform", "linux"), patch.object(cli.deploy, "check_tools", return_value=0) as check, \
                patch.object(cli.deploy, "install_tools", return_value=0) as install, \
                patch.object(cli.media, "verify_tree", return_value=64) as verify:
            self.assertEqual(cli.main(args), 0)
            install.assert_not_called()
            verify.assert_not_called()
            self.assertEqual(cli.main(args + ["--plan-tools"]), 0)
            self.assertTrue(install.call_args.kwargs["plan"])
            self.assertEqual(cli.main(args + ["--install-tools"]), 0)
            self.assertFalse(install.call_args.kwargs["plan"])
            self.assertEqual(len(install.call_args.args[0]), 18)
            self.assertEqual(check.call_count, 2)
            verify.side_effect = ValueError("缺包")
            self.assertEqual(cli.main(args + ["--install-tools"]), 3)
            self.assertEqual(cli.main(args + ["--install-tools", "--snapshot", str(self.snapshot)]), 3)
            self.assertEqual(install.call_count, 2)

    def test_build_snapshot_only_uses_measured_data_and_never_overwrites(self):
        dst = self.root / "combined.json"
        (self.root / "rack.json").write_bytes(self.snapshot.read_bytes())
        args = ["--build-snapshot", str(self.root), "--snapshot", str(dst)]
        self.assertEqual(cli.main(args), 0)
        measured = json.loads(dst.read_text())
        self.assertFalse(measured["operation_permitted"])
        self.assertEqual(measured["captured_at"], "2026-01-01T01:00:00Z")
        self.assertEqual(measured["nvlink"], [])
        self.assertEqual(cli.main(args), 3)
        self.assertEqual(json.loads(dst.read_text()), measured)

    def test_tray_list_and_site_options_are_validated_before_access(self):
        for value in ("T00", "T19", "T03,T02", "T01,T01", "T04-T01", "T01,T02-T07"):
            with self.assertRaises(SystemExit):
                cli.parse(["--rack", "--powered-safe", "--site", "site", "--snapshot", "snap",
                           "--functional", "--attended", "--trays", value])
        for items in (["t01"], ["t01"]*18, ["bad host"]*18, [123]*18, ["t01\\nt02"]*18):
            path = self.root / "site.json"
            path.write_text(json.dumps({"imex_hosts": items}))
            with self.assertRaises(ValueError):
                cli.site_file(path)
        ips = [f"10.44.2.{i}" for i in range(1, 19)]
        iface = dict(kind="rdma", interface="p0", addresses=ips)
        self.assertEqual(cli.preflight.pairs([iface], 0)["p0"]["dst"], ips[1])
        for invalid in ([iface, iface], [dict(iface, addresses=ips[:-1])], [dict(iface, kind="other")]):
            with self.assertRaises(ValueError):
                cli.preflight.pairs(invalid, 0)

    def test_snapshot_only_never_contacts_hosts(self):
        folder = self.collect()
        doc = json.loads((folder / "run_data.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["scope"], "management")
        self.assertFalse(doc["active"])
        self.assertEqual({r["tray"] for r in doc["rows"]}, {"RACK"})
        self.assertEqual([p.name for p in (folder / "raw").iterdir()], ["RACK.json"])
        self.assertTrue(any(r["device"] == "interlocks" and r["status"] == "SKIP" for r in doc["rows"]))
        self.assertIn("未放行主动验证", (folder / report_gen.output_names(folder)[0]).read_text(encoding="utf-8"))

    def test_no_echo_fallback_for_out_of_band_password(self):
        urls = self.root / "bmc.txt"
        urls.write_text("".join(f"https://bmc{i}.rack.local\n" for i in range(18)))
        def fallback(_):
            warnings.warn("echo enabled", cli.getpass.GetPassWarning, stacklevel=2)
            raise AssertionError("attempted echoed input")
        with patch.object(cli.sys.stdin, "isatty", return_value=True), patch("builtins.input", return_value="readonly"), \
                patch.object(cli.getpass, "getpass", side_effect=fallback), self.assertRaisesRegex(ValueError, "隐藏"):
            list(cli._bmc(urls, [], None))

    def test_progress_only_lists_selected_functional_modules(self):
        cli.rack_progress([], True, ["08_network"])
        self.assertNotIn("矩阵校验", self.out.getvalue())
        self.assertNotIn("NCCL", self.out.getvalue())
        cli.rack_progress([], True, ["02_comm_nvlink"])
        self.assertNotIn("矩阵校验", self.out.getvalue())
        self.assertIn("NCCL", self.out.getvalue())

    def test_credentials_in_nested_objects_are_rejected_before_saving(self):
        site = self.root / "site.json"
        value = "synthetic-do-not-record"
        for key in ("Password", "userName", "bearerToken", "api_key", "clientSecret", "Authorization"):
            site.write_text(json.dumps({"firmware": {key: value}}), encoding="utf-8")
            self.assertEqual(cli.main([*self.options, "--site", str(site)]), 3, key)
            self.snapshot.write_text(json.dumps({"bmc": [{key: value}]}), encoding="utf-8")
            self.assertEqual(cli.main(self.options), 3, key)
        self.assertNotIn(value, self.out.getvalue() + self.err.getvalue())
        self.assertFalse(list(self.root.glob("session_*")))

    def test_invalid_input_is_not_archived(self):
        for raw in ('{"rack_id":"one","rack_id":"two"}', '{"rack_w":NaN}', '{"rack_w":1e999}', '[]'):
            self.snapshot.write_text(raw, encoding="utf-8")
            self.assertEqual(cli.main(self.options), 3, raw)
        self.assertFalse(list(self.root.glob("session_*")))

    def test_host_order_and_identity_validation(self):
        path = self.root / "hosts"
        names = [f"tray{i:02d}" for i in range(1, 19)]
        path.write_text("# T01 first\n" + "\r\n".join(names), encoding="utf-8-sig")
        self.assertEqual(cli.hosts_file(path), names)
        for invalid in (names[:-1], [*names, "extra"], [*names[:-1], "TRAY01"],
                        [*names[:-1], "192.0.2.18"], [*names[:-1], "host slots=4"],
                        [*names[:-1], "operator@host"], [*names[:-1], "-option"]):
            path.write_text("\n".join(invalid), encoding="utf-8")
            with self.subTest(last=invalid[-1]), self.assertRaises(ValueError):
                cli.hosts_file(path)

    def test_pack_exact_allowlist_and_checksum(self):
        folder = self.collect()
        (folder / "extra.json").write_text("unrelated")
        (folder / "raw" / "extra.txt").write_text("unrelated")
        (folder / report_gen.output_names(folder)[0]).unlink()
        self.assertEqual(cli.main(["--pack", str(folder)]), 0)
        package = session.delivery_path(folder)
        sha = package.with_suffix(".gz.sha256").read_text(encoding="utf-8")
        self.assertEqual(sha, f"{hashlib.sha256(package.read_bytes()).hexdigest()}  {package.name}\n")
        doc = json.loads((folder / "run_data.json").read_text())
        expected = {"run_data.json", "raw/RACK.json", "SHA256SUMS", *session.generated_names(folder, doc)}
        self.assertTrue(any("00_env_inventory_" in name and name.endswith("/hardware_software_inventory.csv") for name in expected))
        self.assertEqual(sum(name.endswith("/summary_report.txt") for name in expected), 8)
        with tarfile.open(package, "r:gz") as archive:
            self.assertCountEqual(archive.getnames(), [folder.name + "/" + name for name in expected])
            for name in expected:
                entry = archive.getmember(folder.name + "/" + name)
                self.assertTrue(entry.isfile())
                self.assertEqual(archive.extractfile(entry).read(), (folder / name).read_bytes())
        self.assertIn("INCOMPLETE", (folder / report_gen.output_names(folder)[0]).read_text(encoding="utf-8"))

    def test_changed_or_missing_evidence_blocks_replay(self):
        folder = self.collect()
        for name in ("raw/RACK.json", "run_data.json", "SHA256SUMS"):
            path = folder / name
            original = path.read_bytes()
            for replacement in (None, original + b" "):
                if replacement is None:
                    path.unlink()
                else:
                    path.write_bytes(replacement)
                for flag in ("--pack", "--report"):
                    with self.subTest(name=name, flag=flag, missing=replacement is None):
                        self.assertEqual(cli.main([flag, str(folder)]), 3)
                        self.assertFalse(session.delivery_path(folder).exists())
                path.write_bytes(original)
        self.assertEqual(cli.main(["--report", str(folder)]), 0)

    def test_report_symlink_cannot_overwrite_external_file(self):
        folder = self.collect()
        target = self.root / "unrelated.md"
        target.write_text("unmodified")
        report = folder / report_gen.output_names(folder)[0]
        report.unlink()
        try:
            report.symlink_to(target)
        except (NotImplementedError, OSError):
            self.skipTest("文件系统不支持符号链接")
        self.assertEqual(cli.main(["--pack", str(folder)]), 3)
        self.assertEqual(target.read_text(), "unmodified")
        self.assertFalse(session.delivery_path(folder).exists())

    def test_one_hosts_file_for_start_and_numbered_entries(self):
        hosts = self.root / "HOSTS_FILE"
        hosts.write_text("".join(f"tray{i:02d}\n" for i in range(1, 19)))
        (self.root / "ACCEPT_CONFIG").write_text("unused")
        for option in (["--start"], ["--run", "00,03"], ["01_gpu"], ["network"], ["--run", "01,02", "--trays", "T03"]):
            args = cli.parse(option)
            self.assertEqual(args.hosts, hosts)
            self.assertTrue(args.automatic and args.rack)
            self.assertEqual(args.functional, option != ["--run", "00,03"])
            self.assertFalse(args.management or args.site or args.snapshot)
        self.assertEqual(cli.parse(["--run", "01,comm"]).modules, ["01_gpu", "02_comm_nvlink"])
        self.assertEqual(cli.main(["--deploy", "--check-only"]), 0)
        self.assertIn("托盘清单 18/18", self.out.getvalue())
        with patch.object(cli.deploy, "check_tools", return_value=0) as check:
            self.assertEqual(cli.main(["--deploy"]), 0)
            check.assert_called_once_with(hosts.read_text().splitlines())
        # A former read-only command cannot accidentally run a calculation.
        self.assertFalse(cli.parse(["--start", "--powered-safe"]).functional)

    def test_report_entry_points(self):
        folder = self.collect()
        for option in ("--report", "--finish", "--pack"):
            for target in ([], [folder.name[8:]], [str(folder)]):
                self.assertEqual(cli.main([option, *target, "--output", str(self.root)]), 0)
        self.assertTrue(session.delivery_path(folder).is_file())

    def test_management_record_can_be_opened_without_connecting(self):
        with patch.dict("os.environ", {"RACK_DEVICES": str(self.snapshot)}):
            self.assertEqual(cli.main(["--management", "--output", str(self.root)]), 1)
        folder, = self.root.glob("session_*")
        self.assertTrue((folder / "raw/RACK.json").is_file())
        self.assertFalse((folder / "raw/T01.json").exists())
