"""Synthetic release fixtures, with no reads from the running site configuration."""
import hashlib
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest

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

    def test_prepare_and_check_bundle(self):
        for name in ("configs/hosts.txt", "configs/site.json", "configs/rack_devices.json",
                     "configs/bmc.txt", "gb300/local.py", "tests/extra.py", ".env", "local.log"):
            (self.root / name).write_text("synthetic-local-only")
        path = media.prepare(self.root)
        self.assertEqual(path, self.folder / "gb300-check-offline.tar")
        self.assertEqual(media.verify(self.folder), path)
        with tarfile.open(path, "r:") as archive:
            self.assertCountEqual(archive.getnames(), ["gb300-check/" + name for name in media.FILES])
            self.assertEqual(archive.getmember("gb300-check/run_gb300.sh").mode, 0o755)
        data = path.read_bytes()
        self.assertNotIn(b"synthetic-local-only", data)
        self.assertEqual(media.prepare(self.root, self.folder / "other.tar").read_bytes(), data)

    def test_missing_source_and_symlinks(self):
        file = self.root / "configs/site.example.json"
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
