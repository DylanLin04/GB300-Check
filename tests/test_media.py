"""Synthetic release fixtures, with no reads from the running site configuration."""
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gb300 import media


class OfflineMedia(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.root = self.folder / "checkout"
        for name in media.FILES:
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(name, encoding="utf-8")
        self.lock = self.root / "configs/apt_arm64.json"
        self.real = media.packages()
        records = []
        for item in self.real.values():
            body = item["name"].encode()
            records.append(dict(item, size=len(body), sha256=hashlib.sha256(body).hexdigest()))
            file = self.root / media.CACHE / Path(item["path"]).name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(body)
        self.lock.write_text(json.dumps(records))
        for stub in (patch.object(media, "LOCK", self.lock),
                     patch.object(media.subprocess, "run", side_effect=AssertionError("离线测试禁止联网"))):
            stub.start()
            self.addCleanup(stub.stop)

    def test_readme_module_list_matches_report_order(self):
        import re
        from gb300 import specs
        readme = (specs.REPO_ROOT / "README.md").read_text(encoding="utf-8")
        rows = re.findall(r"(?m)^\| ([0-9]{2}) \|", readme.split("## 6. 测试覆盖范围")[1])
        self.assertEqual(rows, [name[:2] for name in specs.MODULE_META])

    def test_release_arch_and_no_unnecessary_software(self):
        self.assertEqual({r["arch"] for r in self.real.values()}, {"arm64", "all"})
        nv = [r for r in self.real.values() if r["url"].startswith(media.SOURCES["nvidia"])]
        self.assertEqual([r["name"] for r in nv], ["libnccl2"])
        self.assertIn("/ubuntu2404/sbsa/", nv[0]["url"])
        self.assertFalse({"fio", "stress-ng", "iperf3", "docker.io"} & {r["name"] for r in self.real.values()})
        original = json.loads(self.lock.read_text())
        for change in ({"arch": "amd64"}, {"path": "ubuntu/../escape.deb"}, {"sha256": "0"}):
            self.lock.write_text(json.dumps([dict(original[0], **change), *original[1:]]))
            with self.assertRaises(ValueError):
                media.packages()

    def test_download_reuses_cache_and_rejects_bad_files(self):
        name, info = next(iter(media.packages().items()))
        file = self.root / name
        file.write_bytes(b"damaged")
        def fetch(cmd):
            self.assertEqual(cmd[-1], info["url"])
            Path(cmd[cmd.index("--output")+1]).write_bytes(info["name"].encode())
            return subprocess.CompletedProcess(cmd, 0)
        with patch.object(media.subprocess, "run", side_effect=fetch) as download:
            media.download(self.root)
            download.assert_called_once()
        self.assertEqual(media.verify_tree(self.root), len(self.real))
        file.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            media.verify_tree(self.root)
        with patch.object(media.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)), \
                self.assertRaises(ValueError):
            media.prepare(self.root)
        self.assertFalse((self.folder/media.BUNDLE).exists())
        file.unlink()
        file.symlink_to(self.lock)
        with self.assertRaises(ValueError):
            media.download(self.root)

    def test_outer_hash_cannot_hide_invalid_deb(self):
        path = media.prepare(self.root)
        with tarfile.open(path, "r:") as archive:
            start = archive.getmember(media.PREFIX + next(iter(self.real))).offset_data
        with path.open("r+b") as stream:
            stream.seek(start)
            stream.write(b"x")
        path.with_suffix(".tar.sha256").write_text(media._checksum(path))
        with self.assertRaises(ValueError):
            media.verify(path)

    def test_old_source_with_matching_external_checksum_is_not_current(self):
        path = media.prepare(self.root)
        for name in ("gb300/worker.py", "scripts/install_on_gb300.sh", "README.md"):
            with self.subTest(name=name):
                source = self.root / name
                original = source.read_bytes()
                source.write_bytes(b"x" + original[1:])
                with self.assertRaisesRegex(ValueError, "当前程序版本不一致"):
                    media.verify(path)
                source.write_bytes(original)
        self.assertEqual(media.verify(path), path)

    def test_prepare_and_check_bundle(self):
        for name in ("configs/hosts.txt", "configs/site.json", "configs/rack_devices.json",
                     "configs/bmc.txt", "configs/management.txt", "configs/management-ca.pem", "gb300/local.py", "tests/extra.py", ".env", "local.log"):
            (self.root / name).write_text("synthetic-local-only")
        path = media.prepare(self.root)
        self.assertEqual(path, self.folder / "gb300-check-offline.tar")
        self.assertEqual(media.verify(self.folder), path)
        with tarfile.open(path, "r:") as archive:
            self.assertCountEqual(archive.getnames(), ["gb300-check/" + name
                                  for name in (*media.FILES, media.SUMS, *self.real)])
            self.assertEqual(archive.getmember("gb300-check/run_gb300.sh").mode, 0o755)
        data = path.read_bytes()
        self.assertNotIn(b"synthetic-local-only", data)
        self.assertEqual(media.prepare(self.root, self.folder / "other.tar").read_bytes(), data)

    def test_missing_source_and_symlinks(self):
        file = self.root / "configs/hosts.txt.example"
        file.unlink()
        with self.assertRaises(ValueError):
            media.prepare(self.root)
        file.symlink_to(self.root / "README.md")
        with self.assertRaises(ValueError):
            media.prepare(self.root)
        file.unlink()
        file.write_text("fixture")
        directory = self.root / "configs"
        directory.rename(self.root / "alternate")
        directory.symlink_to(self.root / "alternate", target_is_directory=True)
        with self.assertRaises(ValueError):
            media.prepare(self.root)

    def test_invalid_sidecar(self):
        path = media.prepare(self.root)
        sidecar = path.with_suffix(".tar.sha256")
        sidecar.unlink()
        with self.assertRaises(ValueError):
            media.verify(path)
        sidecar.write_text("invalid")
        with self.assertRaises(ValueError):
            media.verify(path)
        media.prepare(self.root)
        path.write_bytes(path.read_bytes()[:-512])
        with self.assertRaises(ValueError):
            media.verify(path)

    def test_reject_unsafe_members_even_with_matching_hash(self):
        for name, kind in (("gb300-check/../outside", tarfile.REGTYPE),
                           ("/unexpected", tarfile.REGTYPE),
                           ("gb300-check/configs/site.json", tarfile.REGTYPE),
                           ("gb300-check/README.md", tarfile.REGTYPE),
                           ("gb300-check/README.md", tarfile.SYMTYPE),
                           ("gb300-check/README.md", tarfile.LNKTYPE)):
            with self.subTest(name=name, kind=kind):
                path = media.prepare(self.root)
                with tarfile.open(path, "a") as archive:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    if kind != tarfile.REGTYPE:
                        member.linkname = "../invalid"
                    archive.addfile(member)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                path.with_suffix(".tar.sha256").write_text(f"{digest}  {path.name}\n")
                with self.assertRaises(ValueError):
                    media.verify(path)
