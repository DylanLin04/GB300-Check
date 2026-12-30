"""Offline cross-tray accounting. No GPU, network access or external processes."""
import csv
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from gb300 import report_gen as report, session as evidence, specs
from tests.test_report import row, session


def rack():
    doc = dict(session(), pair_checks=True)
    for k in range(1, 19, 2):
        left, right = f"T{k:02d}", f"T{k+1:02d}"
        for kind, count, transport in (("cross_gpu", 4, "cuda_fabric"), ("rdma", 6, "rdma_rc")):
            for i in range(count):
                names = (f"GPU{i}", f"GPU{i}") if kind == "cross_gpu" else (f"mlx5_{i}:1", f"mlx5_{5-i}:1")
                for side, (tray, other) in enumerate(((left, right), (right, left))):
                    item = row(tray, "function", f"{kind}/{names[side]}", pair_id=f"{left}-{kind}-{i}",
                               role=side, peer_tray=other, peer_device=names[1-side], transport=transport,
                               verified=True, bytes=4096)
                    item["evidence"] = [f"functional/pair_{kind}{i}"]
                    doc["rows"].append(item)
    return doc


def find(doc, tray, name):
    return next(r for r in doc["rows"] if r["tray"] == tray and r["device"] == name)


class TestPairReporting(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "session_20260101_120000"
        self.names = report.output_names(self.path)

    def test_rdma_versions_are_listed_in_inventory(self):
        doc = session()
        packages = {name: "mock" for name in ("rdma-core", "python3-pyverbs", "ibverbs-providers",
                                               "librdmacm1t64", "libibverbs1", "libpython3.12t64")}
        doc["rows"].append(row("T01", "software", "packages", packages=packages))
        report.write_report(self.path, doc)
        text = (self.path / self.names[2]).read_text(encoding="utf-8")
        for name in packages:
            self.assertIn(f"软件包 | {name} | mock | T01", text)

    def test_one_message_counts_once_but_covers_both_devices(self):
        doc = rack()
        msg = report.pair_progress(doc)
        self.assertIn("跨托盘 GPU 传输通过 36/36 对（72/72 张卡）", msg)
        self.assertIn("RDMA 传输通过 54/54 对（108/108 个端口）", msg)
        self.assertEqual(report.write_report(self.path, doc), "PASS")
        for name in self.names[:2]:
            text = (self.path / name).read_text(encoding="utf-8")
            self.assertIn(msg, text)
            self.assertIn("四卡 NCCL 求和通过 18/18 台", text)
            self.assertIn("T18 | T17 | 4/4 | 6/6", text)

    def test_legacy_local_and_unselected_sessions_are_not_expanded(self):
        old = session()
        self.assertEqual(report.pair_progress(old), "")
        self.assertEqual(report.write_report(self.path, old), "PASS")
        doc = dict(rack(), selected_trays=["T11", "T12"], modules=["08_network"])
        self.assertEqual(report.pair_progress(doc), "RDMA 传输通过 6/54 对（12/108 个端口）")
        doc.update(selected_trays=["T11"])
        self.assertIn("0/54 对", report.pair_progress(doc))
        for changed in (dict(scope="local"), dict(active=False), dict(modules=["01_gpu"])):
            self.assertEqual(report.pair_progress(dict(doc, **changed)), "")

    def test_ping_and_nccl_cannot_substitute_for_endpoints(self):
        doc = dict(session(), pair_checks=True)
        self.assertEqual(report.write_report(self.path, doc), "INCOMPLETE")
        msg = report.pair_progress(doc)
        self.assertIn("0/36 对", msg)
        self.assertIn("0/54 对", msg)
        text = (self.path / self.names[0]).read_text(encoding="utf-8")
        for key in ("02_comm_nvlink", "08_network"):
            self.assertIn(f"{key} | {specs.module_title(key)} | INCOMPLETE", text)

    def test_two_sided_evidence_must_agree(self):
        doc = rack()
        item = find(doc, "T01", "cross_gpu/GPU3")
        original = item["details"]
        for delta in (dict(verified=False), dict(bytes=4095), dict(pair_id=""), dict(pair_id="reused"),
                      dict(peer_device="GPU1"), dict(peer_tray="T03"), dict(role=1),
                      dict(role=False), dict(transport="tcp")):
            with self.subTest(delta=delta):
                item["details"] = dict(original, **delta)
                self.assertIn("35/36 对", report.pair_progress(doc))
        self.assertEqual(report.write_report(self.path, doc), "INCOMPLETE")
        item["details"] = original
        doc["rows"].remove(item)
        self.assertIn("35/36 对", report.pair_progress(doc))
        doc["rows"].extend([item, item])
        self.assertIn("35/36 对", report.pair_progress(doc))

    def test_swapped_roles_and_crossed_card_positions_never_count(self):
        doc = rack()
        a = find(doc, "T01", "cross_gpu/GPU0")
        b = find(doc, "T02", "cross_gpu/GPU0")
        a["details"]["role"], b["details"]["role"] = 1, 0
        self.assertIn("35/36 对", report.pair_progress(doc))
        doc = rack()
        for i in (0, 1):
            source = find(doc, "T01", f"cross_gpu/GPU{i}")["details"]
            dest = find(doc, "T02", f"cross_gpu/GPU{1-i}")["details"]
            source["peer_device"] = f"GPU{1-i}"
            dest.update(peer_device=f"GPU{i}", pair_id=source["pair_id"])
        self.assertIn("34/36 对", report.pair_progress(doc))

    def test_rdma_device_and_pair_identity(self):
        doc = rack()
        a = find(doc, "T01", "rdma/mlx5_0:1")
        b = find(doc, "T02", "rdma/mlx5_5:1")
        a["device"], b["details"]["peer_device"] = "rdma/slot0", "slot0"
        self.assertIn("53/54 对", report.pair_progress(doc))
        a["device"], b["details"]["peer_device"] = "rdma/mlx5_1:1", "mlx5_1:1"
        self.assertIn("52/54 对", report.pair_progress(doc))
        a["device"], b["details"]["peer_device"] = "rdma/mlx5_0:1", "mlx5_0:1"
        a["details"]["pair_id"] = b["details"]["pair_id"] = "T05-rdma-0"
        self.assertIn("52/54 对", report.pair_progress(doc))

    def test_retest_and_module_archives_preserve_both_ends(self):
        doc = dict(rack(), modules=["02_comm_nvlink", "08_network"])
        for tray in ("T01", "T02"):
            item = find(doc, tray, "cross_gpu/GPU2")
            item.update(status="SKIP", summary="不支持导入")
            item["details"].update(skip_reason="unsupported", verified=False)
        for tray, name, status in (("T03", "mlx5_1:1", "FAIL"), ("T04", "mlx5_4:1", "UNKNOWN")):
            item = find(doc, tray, "rdma/" + name)
            item.update(status=status, summary="核对数据")
            item["details"].update(verified=False)
        (self.path / "raw").mkdir(parents=True)
        for tray in (*report.TRAYS, "RACK"):
            raw = {k.partition("/")[2]: {"simulated": True} for r in doc["rows"] if r["tray"] == tray
                   for k in r["evidence"] if k.startswith("functional/pair_")}
            evidence.save(self.path / "raw" / f"{tray}.json", dict(functional=raw))
        self.assertEqual(evidence.finalize(self.path, doc), "FAIL")
        self.assertEqual(evidence.replay(self.path), "FAIL")
        with (self.path / self.names[5]).open(encoding="utf-8-sig") as f:
            rows = [r for r in csv.DictReader(f) if r["检查类别"] == "功能"]
        self.assertEqual([r["处理类别"] for r in rows], ["未执行", "未执行", "未通过", "证据不足"])
        self.assertIn("--run 02 --trays T01,T02", rows[0]["建议处理"])
        self.assertIn("--run 08 --trays T03,T04", rows[3]["建议处理"])
        self.assertIn("对端 T02 GPU2", rows[0]["原因"])
        self.assertIn("对端 T03 mlx5_1:1", rows[3]["原因"])
        self.assertEqual(rows[2]["证据文件"], "raw/T03.json")
        for key, prefix, count, passed in (("02_comm_nvlink", "cross_gpu", 4, 35),
                                           ("08_network", "rdma", 6, 53)):
            module = next(self.path.glob(specs.module_dir_prefix(key) + "*"))
            with (module / "check_details.csv").open(encoding="utf-8-sig") as f:
                line = next(r for r in csv.DictReader(f) if r["item"].startswith(prefix + "/"))
            self.assertEqual(line["peer_tray"], "T02")
            self.assertEqual(line["bytes"], "4096")
            self.assertIn("对端 T02", (module / "summary_report.txt").read_text(encoding="utf-8"))
            data = json.loads((module / "run_data.json").read_text(encoding="utf-8"))
            self.assertEqual(data["pair_coverage"]["passed_pairs"], passed)
            with tarfile.open(module / "raw_logs_archive.tar.gz") as archive:
                for tray in ("T01", "T02"):
                    raw = json.loads(archive.extractfile("raw/" + tray + ".json").read())
                    self.assertEqual(set(raw["functional"]), {f"pair_{prefix}{n}" for n in range(count)})
