"""Synthetic tests for conservative reporting and asset export."""
import csv
import json
from pathlib import Path
import tempfile
import unittest

from gb300 import report_gen as report


def row(tray, section, device, status="PASS", **fields):
    return dict(tray=tray, section=section, device=device, status=status, summary="记录",
                details=fields, evidence=["gpu_list"] if section == "gpu" else [])


def session():
    rows = [row("RACK", "management", "rack"), row("RACK", "management", "power")]
    for n in range(1, 19):
        tray = f"T{n:02d}"
        rows.append(row(tray, "host", "system", model="Tray", serial=f"S{n:02d}", firmware="v1"))
        devices = ["GPU0", "GPU1", "GPU2", "GPU3", "NCCL", "memory/node0", "memory/node1"]
        devices.extend(f"cpu/core{i}" for i in range(144))
        devices.extend(f"nvme/nvme{i}n1" for i in (0, 3, 10))
        devices.extend(f"icmp/eth{i}" for i in range(6))
        rows.extend(row(tray, "function", dev) for dev in devices)
    return dict(version=1, scope="rack", hosts=[f"h{n}" for n in range(1, 19)], active=True,
                started="2026-12-30T12:00:00+08:00", rows=rows, rack_id="R-1")


class TestReport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "session_20261230_120000"
        self.names = report.output_names(self.path)

    def run_report(self, doc):
        status = report.write_report(self.path, doc)
        text = (self.path / self.names[0]).read_text(encoding="utf-8")
        self.assertIn(status, text)
        return status, text

    def test_precedence_and_scope(self):
        doc = session()
        self.assertEqual(self.run_report(doc)[0], "PASS")
        doc["rows"].append(row("T01", "disk", "nvme0", "WARN"))
        self.assertEqual(self.run_report(doc)[0], "WARN")
        for state in ("UNKNOWN", "SKIP", "unrecognized"):
            doc["rows"].append(row("T02", "pci", "PCI", state))
            self.assertEqual(self.run_report(doc)[0], "INCOMPLETE")
        doc["rows"].append(row("T03", "gpu", "GPU0", "FAIL"))
        status, md = self.run_report(doc)
        self.assertEqual(status, "FAIL")
        self.assertIn("raw/T03.json", md)
        self.assertIn("gpu_list", md)
        for override in (dict(scope="local"), dict(scope="management"), dict(active=False), dict(rows=[]),
                         dict(hosts=["h1"]*18), dict(hosts=["h1"]), dict(rows=session()["rows"][:-1]),
                         dict(rows=session()["rows"][2:])):
            self.assertEqual(self.run_report(dict(session(), **override))[0], "INCOMPLETE")

    def test_trays_and_assets(self):
        doc = session()
        doc["rows"] = [r for r in doc["rows"] if r["tray"] != "T12"]
        doc["rows"].append(row("T01", "gpu", "GPU0", model="GB300", serial="S01", driver="580.1", vbios="v2"))
        status, md = self.run_report(doc)
        self.assertEqual(status, "INCOMPLETE")
        self.assertIn("缺少托盘采集记录 T12", md)
        self.assertIn("GB300", md)
        self.assertIn("580.1", md)
        self.assertIn("v2", md)

    def test_management_only(self):
        doc = dict(scope="management", active=False,
                   rows=[row("RACK", "management", "power", "SKIP")])
        status, md = self.run_report(doc)
        self.assertEqual(status, "INCOMPLETE")
        self.assertIn("机柜管理面", md)
        self.assertNotIn("每托盘识别情况", md)

    def test_skips_are_counted_before_merging_tray_findings(self):
        doc = session()
        for tray in ("T02", "T03"):
            item = next(r for r in doc["rows"] if r["tray"] == tray and r["device"] == "NCCL")
            item.update(status="SKIP", details={"skip_reason": "unsupported"},
                        summary="当前驱动不支持此操作", evidence=["functional/nccl"])
        doc["rows"].extend([
            dict(row("T04", "host", "kernel", "SKIP", skip_reason="permission"),
                 summary="无法读取内核日志", evidence=["kernel_faults"]),
            row("T05", "software", "nvcc", "SKIP", skip_reason="missing_tool"),
            row("T06", "function", "主动检查", "SKIP"),
        ])
        status, md = self.run_report(doc)
        self.assertEqual(status, "INCOMPLETE")
        plain = (self.path / self.names[1]).read_text(encoding="utf-8")
        for text in (md, plain):
            first = text.split("本次未确认的项目")[0]
            self.assertIn("不支持 2 条，缺少工具 1 条，权限不足 1 条", first)
            self.assertIn("其中 3 条为必测项", first)
            self.assertIn("必要检查跳过 4 条", text)
            self.assertIn("T02、T03 | 功能 | NCCL | 当前驱动不支持此操作 | raw/Txx.json · functional/nccl", text)
            self.assertIn("权限不足（无法读取内核日志） | raw/T04.json · kernel_faults", text)
            self.assertIn("T03 | 144/144 | 2/2 | 4/4 | SKIP | 3/3 | 6/6", text)
        with (self.path / self.names[4]).open(encoding="utf-8-sig", newline="") as f:
            record = next(r for r in csv.DictReader(f) if r["托盘"] == "T03" and r["部件"] == "NCCL")
        self.assertEqual(record["状态"], "SKIP")
        self.assertEqual(json.loads(record["详细数据 JSON"])["skip_reason"], "unsupported")
        doc["rows"].append(row("T10", "gpu", "GPU0", "FAIL"))
        self.assertEqual(self.run_report(doc)[0], "FAIL")

    def test_legacy_and_optional_skip_reasons(self):
        self.assertEqual(report.skip_summary([
            row("T01", "host", "kernel", "SKIP"),
            row("T02", "gpu", "GPU0", "UNKNOWN", skip_reason="permission"),
            row("T03", "function", "主动检查", "SKIP", skip_reason="safety"),
        ]), "")
        doc = session()
        doc["rows"].append(row("T03", "software", "ofed", "SKIP", skip_reason="missing_tool"))
        status, md = self.run_report(doc)
        self.assertEqual(status, "PASS")
        self.assertIn("缺少工具 1 条。以上均为选装项，不影响总评。", md)

    def test_redfish_and_optional_software(self):
        doc = session()
        doc["rows"] += [
            row("T01", "redfish", "BMC", model="Controller-A", firmware="F-400", serial="001X9"),
            row("T01", "software", "nvcc", "SKIP"),
            row("T01", "software", "packages", "SKIP", optional=True, packages={"libnccl2": "2.4"}),
        ]
        status, md = self.run_report(doc)
        self.assertEqual(status, "PASS")
        for item in ("001X9", "F-400", "Controller-A", "libnccl2", "选装", "带外 Redfish"):
            self.assertIn(item, md)
        doc["rows"].append(row("T02", "software", "packages", "UNKNOWN"))
        self.assertEqual(self.run_report(doc)[0], "INCOMPLETE")

    def test_only_real_function_records_count(self):
        doc = session()
        status, md = self.run_report(doc)
        self.assertEqual(status, "PASS")
        self.assertIn("T01 | 144/144 | 2/2 | 4/4 | PASS | 3/3 | 6/6", md)
        for lost, extra, detail in (
            ("cpu/core143", ["cpu/core144", "CPU0", "CPU1", "cpu/core0"], "143/144"),
            ("memory/node1", ["memory/node0", "memory/node2"], "1/2"),
            ("GPU2", ["GPU4", "GPU1"], "3/4"),
            ("NCCL", ["nccl"], "NCCL"),
            ("nvme/nvme10n1", ["nvme/coverage", "nvme/nvme0n1", "nvme/nvme3"], "NVMe 2/3"),
            ("icmp/eth5", ["icmp/coverage", "icmp/eth3", "icmp/lo"], "ICMP 5/6"),
        ):
            with self.subTest(lost=lost):
                rows = [r for r in doc["rows"] if (r["tray"], r["device"]) != ("T17", lost)]
                rows.extend(row("T17", "function", dev) for dev in extra)
                rows.append(row("T17", "host", lost))
                status, text = self.run_report(dict(doc, rows=rows))
                self.assertEqual(status, "INCOMPLETE")
                self.assertIn("T17 功能覆盖不完整", text)
                self.assertIn(detail, text)

    def test_legacy_cpu_rows_do_not_replace_cores(self):
        doc = session()
        rows = [r for r in doc["rows"] if r["tray"] != "T18" or not r["device"].startswith("cpu/core")]
        rows.extend(row("T18", "function", dev) for dev in ("CPU0", "CPU1"))
        status, md = self.run_report(dict(doc, rows=rows))
        self.assertEqual(status, "INCOMPLETE")
        self.assertIn("T18 功能覆盖不完整 逐核 0/144", md)
        self.assertIn("T18 | — | 2/2 | 4/4 | PASS | 3/3 | 6/6", md)

    def test_large_details_reference_exact_source_record(self):
        rows = [row("RACK", "management", "rack"),
                row("T01", "pci", "PCIe-AER", links={"0000:01:00.0": {"model": "X" * 33000}})]
        self.run_report(dict(scope="local", rows=rows))
        with (self.path / self.names[4]).open(encoding="utf-8-sig", newline="") as f:
            records = list(csv.DictReader(f))
        self.assertEqual(json.loads(records[0]["详细数据 JSON"]), {})
        self.assertEqual(json.loads(records[1]["详细数据 JSON"]), {"$ref": "run_data.json#/rows/1/details"})
        self.assertEqual(len(rows[1]["details"]["links"]["0000:01:00.0"]["model"]), 33000)

    def test_csv_and_markdown_safety_and_roundtrip(self):
        doc = session()
        extra = row("T03", "gpu", "GPU0", "WARN", model="=2+1", serial="  @note", uuid="0010")
        extra["summary"] = "\t+bad\n| <script>![](image)"
        doc["rows"].append(extra)
        _, text = self.run_report(doc)
        self.assertNotIn("<script>", text)
        self.assertNotIn("![](image)", text)
        self.assertIn("&#124;", text)
        path = self.path / self.names[4]
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        with path.open(encoding="utf-8-sig", newline="") as f:
            records = list(csv.DictReader(f))
        self.assertEqual(len(doc["rows"]), len(records))
        last = records[-1]
        self.assertEqual(last["主机"], "h3")
        self.assertEqual(last["UUID"], "0010")
        for col in ("型号", "序列号", "摘要"):
            self.assertTrue(last[col].startswith("'"))
        self.assertEqual(json.loads(last["详细数据 JSON"]), extra["details"])

    def test_original_filenames_and_module_subset(self):
        doc = dict(session(), modules=["00_env"])
        status, text = self.run_report(doc)
        self.assertEqual(status, "INCOMPLETE")
        self.assertEqual({p.name for p in self.path.iterdir()}, set(self.names))
        self.assertEqual(self.names[:2], ["GB300_NVL72_验收总结报告_20261230_120000." + ext
                                          for ext in ("md", "txt")])
        self.assertEqual(self.names[2:], ["GB300_NVL72_软硬件配置与版本清册_20261230_120000." + ext
                                          for ext in ("md", "json", "csv")])
        plain = (self.path / self.names[1]).read_text(encoding="utf-8")
        for output in (text, plain):
            for part in ("整柜自动总评", "模块完成情况", "NOT_RUN", "本次只检查所选模块"):
                self.assertIn(part, output)
        self.assertIn("00_env_inventory_20261230_120000", plain)

    def test_inventory_details_and_consistency(self):
        doc = session()
        doc["rows"].extend((
            row("T01", "gpu", "GPU0", model="GB300", vbios="01", serial="0006", uuid="gpu-1"),
            row("T01", "nvlink", "GPU0", active_links=18),
            row("T01", "fabric", "GPU0", cluster_uuid="fabric-1"),
            row("T01", "disk", "nvme4", model="storage", serial="0002", firmware="NV.001"),
            row("T01", "network", "mlx5_2:1", model="adapter", serial="0003", board_id="n-5"),
            row("T01", "software", "packages", packages={"libnccl2":"v1"}),
        ))
        self.run_report(doc)
        inventory = json.loads((self.path / self.names[3]).read_text(encoding="utf-8"))
        md = (self.path / self.names[2]).read_text(encoding="utf-8")
        self.assertEqual(inventory["gpus"][0]["active_nvlinks"], 18)
        self.assertEqual(inventory["gpus"][0]["cluster_uuid"], "fabric-1")
        self.assertEqual(inventory["total_nvmes_detected"], 1)
        self.assertEqual(inventory["total_nics_detected"], 1)
        self.assertEqual(inventory["trays"][0]["packages"]["libnccl2"], "v1")
        self.assertTrue(inventory["version_consistency"]["bios_version"]["consistent"])
        self.assertFalse(inventory["version_consistency"]["vbios_version"]["consistent"])
        for field in ("NV.001", "0006", "n-5", "libnccl2", "fabric-1", "gpu-1"):
            self.assertIn(field, md)

    def test_missing_entire_module(self):
        doc = session()
        doc["rows"] = [r for r in doc["rows"] if r["device"] != "power"]
        status, md = self.run_report(doc)
        self.assertEqual(status, "INCOMPLETE")
        self.assertIn("03_power", md)
        self.assertIn("NOT_RUN", md)

    def test_module_status(self):
        self.assertEqual(report.module_status([]), "NOT_RUN")
        checks = [row("T01", "software", "nvcc", "SKIP"), row("T01", "host", "system")]
        self.assertEqual(report.module_status(checks), "PASS")
        for status, expected in (("WARN", "WARN"), ("SKIP", "INCOMPLETE"), ("FAIL", "FAIL")):
            checks.append(row("T01", "host", "board", status))
            self.assertEqual(report.module_status(checks), expected)
