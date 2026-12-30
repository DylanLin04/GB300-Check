"""Session reports for GB300 NVL72 checks, adapted from GB300-Test report_gen."""
import html
import re
from collections import Counter, defaultdict
from pathlib import Path

from . import specs
from .inventory_doc import (LEVELS, SCOPES, SECTIONS, TRAYS, _asset_tables, _md, _model,
                            _models, _source, _status, _table, build_inventory_dossier)

CORES = {f"cpu/core{i}" for i in range(144)}
MEMORY = {"memory/node0", "memory/node1"}
GPUS = {f"GPU{i}" for i in range(4)}
NVME = re.compile(r"nvme/nvme(?:0|[1-9][0-9]*)n[1-9][0-9]*")
ICMP = re.compile(r"icmp/(?!coverage$|lo$)[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}")
SKIP_REASONS = {"unsupported": "不支持", "missing_tool": "缺少工具", "permission": "权限不足"}


def _optional(row):
    if _status(row) != "SKIP" or row.get("section") != "software":
        return False
    device = row.get("device")
    return device in ("nvcc", "ofed") or (
        device == "packages" and (row.get("details") or {}).get("optional") is True)


def _skip_label(row):
    if _status(row) == "SKIP":
        reason = (row.get("details") or {}).get("skip_reason")
        if isinstance(reason, str):
            return SKIP_REASONS.get(reason)


def skip_summary(rows):
    """Count explicit causes only. Older sessions and safety skips keep their original notes."""
    counts = Counter()
    required = 0
    for row in rows:
        label = _skip_label(row)
        if label:
            counts[label] += 1
            required += not _optional(row)
    if not counts:
        return ""
    items = "，".join(f"{label} {counts[label]} 条" for label in SKIP_REASONS.values() if counts[label])
    impact = (f"其中 {required} 条为必测项，整柜不能判为通过。" if required
              else "以上均为选装项，不影响总评。")
    return f"{items}。{impact}请在第 1 节 SKIP 中按托盘和部件核对原因及原始记录。"


def _function_devices(rows):
    items = {r["device"]: _status(r) for r in rows if r["section"] == "function"}
    disks = {name for name in items if NVME.fullmatch(name)}
    ports = {name for name in items if ICMP.fullmatch(name)}
    return items, disks, ports


def _conclusion(doc, hosts, grouped, counts):
    gaps = []
    modules = set(doc.get("modules", specs.MODULE_META))
    if modules != set(specs.MODULE_META):
        gaps.append("本次只检查所选模块，未覆盖整柜所有项目。")
    if doc.get("scope") != "rack":
        gaps.append({"management": "本次仅读取机柜管理信息，未登录计算托盘。",
                     "local": "本次只清点本机。表中的 T01 指本机，实际槽位请按序列号核对。"}
                    .get(doc.get("scope"), "本次范围未覆盖整柜。"))
    else:
        if len(hosts) != 18 or not all(hosts) or len({h.lower() for h in hosts}) != 18:
            gaps.append("主机清单应含 18 个不同的托盘地址。")
        missing = [t for t in TRAYS if not any(r.get("section") != "function" for r in grouped.get(t, ()))]
        if missing:
            gaps.append("缺少托盘采集记录 " + "、".join(missing) + "。")
        if not grouped.get("RACK"):
            gaps.append("缺少机柜级检查。")
    if doc.get("active") is not True:
        gaps.append("本次未启用单次功能验证，无法确认各部件能否完成实际操作。")
    elif doc.get("scope") == "rack" and modules == set(specs.MODULE_META):
        for tray in TRAYS:
            items, disks, ports = _function_devices(grouped.get(tray, ()))
            missing = sorted((MEMORY | GPUS | {"NCCL"}) - items.keys())
            cores = CORES - items.keys()
            if len(cores) > 8:
                missing.append(f"逐核 {144-len(cores)}/144")
            else:
                missing.extend(sorted(cores))
            if len(disks) != 3:
                missing.append(f"NVMe {len(disks)}/3")
            if len(ports) != 6:
                missing.append(f"ICMP {len(ports)}/6")
            if missing:
                gaps.append(f"{tray} 功能覆盖不完整 " + "、".join(missing) + "。")
    required_skips = counts["SKIP"] - sum(_optional(r) for r in doc.get("rows", []))
    if counts["UNKNOWN"] or required_skips:
        gaps.append(f"证据不足 {counts['UNKNOWN']} 条，必要检查跳过 {required_skips} 条。原因见第 1 节。")
    if counts["FAIL"]:
        return "FAIL", gaps
    if gaps:
        return "INCOMPLETE", gaps
    return ("WARN" if counts["WARN"] else "PASS"), gaps


def _tray_summary(rows):
    by_name = {(r["section"], r["device"]): r.get("details") or {} for r in rows}
    ids = by_name.get(("cpu", "online"), {}).get("online_ids")
    gib = by_name.get(("memory", "RAM"), {}).get("memory_gib")
    cards = {d["uuid"] for (sec, _), d in by_name.items() if sec == "gpu" and d.get("uuid")}
    drives = {d["serial"] for (sec, _), d in by_name.items() if sec == "disk" and d.get("serial")}
    ports = {dev for (sec, dev), d in by_name.items()
             if sec == "network" and d.get("role") in ("cx8", "bf3") and re.fullmatch(r"mlx5_\d+:\d+", dev)}
    links = [d["active_links"] for (sec, _), d in by_name.items()
             if sec == "nvlink" and isinstance(d.get("active_links"), int)
             and any(x.get("rate_gbs") is not None for x in d.get("links", []))]
    return (len(set(ids)) if ids is not None else None, round(gib, 1) if gib is not None else None,
            len(cards) or None, sum(links) if links else None, len(drives) or None, len(ports) or None)


def _functional_summary(rows):
    items, disks, ports = _function_devices(rows)

    def count(names, total):
        seen = names & items.keys()
        if not seen:
            return None
        return f"{sum(items[name] == 'PASS' for name in seen)}/{total}"

    return (count(CORES, 144), count(MEMORY, 2), count(GPUS, 4), items.get("NCCL"),
            count(disks, 3), count(ports, 6))


def _redfish_summary(rows):
    devices = [r for r in rows if r["section"] == "redfish" and _model(r.get("details") or {})]
    power = {str(r["details"]["power_state"]) for r in devices
             if r["device"].startswith("Systems") and r["details"].get("power_state")}
    counts = Counter(re.sub(r"[0-9]+$", "", r["device"]) for r in devices)
    return ("、".join(sorted(power)), *(counts[k] or None for k in
            ("Managers", "Systems", "Processors", "Memory", "Drives", "NetworkInterfaces", "PCIeDevices")))


def _issues(lines, rows):
    lines.extend(["## 一、重点关注与优先处置事项", ""])
    findings = defaultdict(list)
    for r in rows:
        level = _status(r)
        if level == "PASS":
            continue
        source, keys = _source(r)
        # Identical findings on multiple trays share one line. Keep log keys distinct.
        ref = "run_data.json" if not keys else ("raw/RACK.json" if source == "raw/RACK.json" else "raw/Txx.json")
        label = SECTIONS.get(r["section"], r["section"]) + ("（选装）" if _optional(r) else "")
        note = r.get("summary") or ""
        reason = _skip_label(r)
        if reason and reason not in note:
            note = f"{reason}（{note}）" if note else reason
        findings[level, label, r["device"], note, ref, keys].append(r["tray"])
    if not findings:
        lines.extend(["本次记录中没有异常或跳过项。请再核对上方总评和第 2 节的模块完成情况。", ""])
        return
    guidance = {
        "FAIL": "先核对托盘号、部件标识和原始记录，再对照交付清单确认故障或配置差异。",
        "WARN": "逐项核对告警。对于累计错误，请结合设备日志和维修记录确认发生时间。",
        "UNKNOWN": "未取得足以判定的记录。按“发现”一栏核对缺少的字段、采集权限或设备状态。",
        "SKIP": "本次未执行。先核对跳过原因，保留未获准或条件不满足的项目。标有“选装”的项不影响总评。",
    }
    lines += ["同一部件在多台托盘上出现相同情况时，合并为一行。RACK 代表整柜，Txx 换成对应的托盘号。", ""]
    for level in LEVELS[:-1]:
        subset = []
        for (status, section, dev, note, ref, keys), trays in findings.items():
            if status != level:
                continue
            names = sorted(set(trays))
            if len(names) == 1:
                ref = ref.replace("Txx", names[0])
            name = "T01–T18" if set(names) == set(TRAYS) else "、".join(names)
            subset.append((name, section, dev, note, ref + (" · " + keys if keys else "")))
        if subset:
            lines.extend([f"### {level}", "", guidance[level], ""])
            _table(lines, ("位置", "类别", "部件", "发现", "证据文件及键"), subset)


def output_names(folder):
    """Stable session filenames shared with the evidence packer."""
    tag = Path(folder).name.removeprefix("session_")
    return [f"GB300_NVL72_{title}_{tag}.{ext}"
            for title, exts in (("验收总结报告", ("md", "txt")), ("软硬件配置与版本清册", ("md", "json", "csv")))
            for ext in exts]


def module_status(rows):
    """Status of recorded checks in one module. Whole-rack coverage is checked separately."""
    required = {_status(r) for r in rows if not _optional(r)}
    if not required:
        return "NOT_RUN"
    if "FAIL" in required:
        return "FAIL"
    if required & {"UNKNOWN", "SKIP"}:
        return "INCOMPLETE"
    return "WARN" if "WARN" in required else "PASS"


def _module_overview(doc, tag):
    selected = set(doc.get("modules", specs.MODULE_META))
    groups = defaultdict(list)
    for r in doc.get("rows", []):
        groups[specs.row_module(r)].append(r)
    for key in specs.MODULE_META:
        rows = groups[key] if key in selected else []
        counts = Counter(_status(r) for r in rows if not _optional(r))
        location = f"{specs.module_dir_prefix(key)}_{tag}" if key in selected else None
        yield (key, specs.module_title(key), module_status(rows),
               " / ".join(str(counts[k]) for k in ("PASS", "FAIL", "WARN", "UNKNOWN", "SKIP")),
               sum(_optional(r) for r in rows), location)


def _to_text(lines):
    """Render the same verdicts and evidence as a terminal-friendly text report."""
    text = []
    for line in lines:
        if line == "</details>" or line.startswith("| ---"):
            continue
        if line.startswith("<details>"):
            line = line.replace("<details><summary>", "").replace("</summary>", "")
        line = re.sub(r"^#+ ", "", line)
        line = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", line)
        line = html.unescape(line.replace("**", "").replace(chr(96), ""))
        text.append("".join(c for c in line if c.isprintable() or c.isspace()))
    return "\n".join(text) + "\n"


def write_report(path, doc):
    """Regenerate readable outputs using the recorded data only."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    hosts = doc.get("hosts") or []
    addresses = dict(zip(TRAYS, hosts))
    rows = doc.get("rows") or []
    grouped = defaultdict(list)
    counts = Counter()
    for r in rows:
        grouped[r["tray"]].append(r)
        counts[_status(r)] += 1
    scope = doc.get("scope")
    reason = {
        "FAIL": "有检查项未通过。先看第 1 节的 FAIL，按位置和部件查原始记录。",
        "WARN": "有告警需要复核。请逐项核对第 1 节的 WARN 并记录处理结果。",
        "INCOMPLETE": "本次检查不足以判断整柜是否通过。先核对下方缺项，再看第 1 节的原因。",
        "PASS": "本次自动检查通过。交付前还需按编号核对人工凭证原件。",
    }
    names = output_names(path)
    if any((path / name).is_symlink() for name in names):
        raise ValueError("禁止通过符号链接生成报告")
    tag = path.name.removeprefix("session_")
    modules = list(_module_overview(doc, tag))
    verdict, gaps = _conclusion(doc, hosts, grouped, counts)
    missing = [m[0] for m in modules if m[2] == "NOT_RUN"]
    if missing:
        gaps.append("、".join(missing) + " 没有必测项记录，列为 NOT_RUN。")
        if verdict != "FAIL":
            verdict = "INCOMPLETE"
    executed = len(modules) - len(missing)
    lines = [f"# NVIDIA GB300 NVL72 {SCOPES.get(scope, '未知')}自动总结报告", "",
             f"整柜自动总评　**{verdict}**　{reason[verdict]}", "",
             f"- **测试编号**　{_md(tag)}　｜　**机柜编号**　{_md(doc.get('rack_id'))}",
             f"- **开始时间**　{_md(doc.get('started'))}　｜　**会话目录**　{_md(path.name)}",
             f"- **模块记录**　{executed}/{len(modules)} 个模块有必测项记录，逐项结果见第 2 节。",
             f"- **型号、序列号和版本**　[{names[2]}]({names[2]})",
             "", "本报告只说明本次取得的配置、状态和已验证的功能。不能据此判断性能或持续运行能力。", ""]
    if doc.get("selected_trays"):
        lines += ["**本次单次功能范围**　" + "、".join(_md(t) for t in doc["selected_trays"])
                  + "。整柜数量仍按 18 台核对。", ""]
    skipped = skip_summary(rows)
    if skipped:
        lines += ["**跳过原因**　" + skipped, ""]
    if gaps:
        lines += ["**本次未确认的项目**", ""]
        lines.extend("- " + _md(gap) for gap in gaps)
        lines.append("")
    _table(lines, ("发现异常", "需要复核", "证据不足", "未执行", "符合检查条件"),
           [[f"{level} {counts[level]}" for level in LEVELS]])
    lines += ["上表统计检查记录条数。同一台设备可能有多条记录，故障设备数量请按位置和序列号核对。", ""]
    optional_count = sum(_optional(r) for r in rows)
    if optional_count:
        lines += [f"其中 {optional_count} 项选装软件未查询到完整版本，保留 SKIP 记录，不影响总评。", ""]
    _issues(lines, rows)
    lines += ["## 二、模块完成情况", "",
              "模块 PASS 只表示该模块已记录的必测项通过。未选择或没有必测项记录的模块显示 NOT_RUN。"
              "整柜总评还要核对 18 台托盘和各部件的功能记录。", "",
              "查看单项结果时，打开对应子目录的 `summary_report.txt`。按托盘或部件筛选时用 `check_details.csv`。", ""]
    _table(lines, ("模块编号", "测试名称", "状态", "必测 PASS / FAIL / WARN / UNKNOWN / SKIP", "选装跳过", "结果子目录"), modules)
    lines += ["## 三、硬件实测覆盖", ""]
    if any(r["section"] == "redfish" for r in rows):
        lines += ["### 带外清点", "", "下表只统计 BMC 通过 Redfish 返回型号或部件号的设备。"
                  "“—”表示未取得可核实的记录。BMC 可能保存上次开机的配置，请单独核对电源状态。", ""]
        _table(lines, ("托盘", "电源状态", "BMC", "主机", "处理器", "内存", "盘", "网卡", "PCIe"),
               ((t, *_redfish_summary(grouped.get(t, []))) for t in TRAYS))
    if scope != "management":
        lines += ["### 每托盘识别情况", "",
                  "核数按在线编号去重，GPU 按 UUID、盘按序列号、网口按接口名去重。NVLink 统计有速率证据的就绪端点。"
                  "破折号表示未能确认。带外清点未取得的主机内数据留空。", ""]
        trays = TRAYS if scope in ("rack", "management") else sorted(t for t in grouped if t != "RACK")
        _table(lines, ("托盘", "主机", "在线核 /144", "内存 GiB", "GPU /4", "NVLink /72", "盘 /3", "网口 /6"),
               ((t, addresses.get(t), *_tray_summary(grouped.get(t, []))) for t in trays))
        if doc.get("active") is True:
            lines += ["### 单次功能验证", "", "分数为通过数 / 目标数，“—”表示没有对应记录。"
                      "例如 GPU 3/4 表示 4 张卡中有 3 张通过，另一张需查清册 CSV 中类别为 `function` 的记录。"
                      "NCCL 只检查同一托盘内的 4 张卡，ICMP 只检查对应网口的 IP 可达性。", ""]
            _table(lines, ("托盘", "处理器", "内存页", "GPU", "NCCL", "读盘", "ICMP"),
                   ((t, *_functional_summary(grouped.get(t, []))) for t in trays))
    if scope == "management" and not any(r["section"] == "redfish" for r in rows):
        lines += ["本次依据机柜管理快照核对配置。请在第 4 节核对设备和告警，"
                  "缺少型号或序列号时，对照现场导出文件和交付清单复核。", ""]
    models = list(_models(rows))
    if models:
        lines += ["### 型号与版本", "", "相同型号和版本合并展示。逐设备序列号、PCI 地址、软件包版本见清单。", ""]
        _table(lines, ("类别", "型号", "版本或固件", "位置"), models)
    rack = grouped.get("RACK")
    if rack:
        lines += ["## 四、机柜级检查", ""]
        _table(lines, ("类别", "部件", "状态", "记录"),
               ((SECTIONS.get(r["section"], r["section"]), r["device"], _status(r), r.get("summary")) for r in rack))
    _asset_tables(lines, rows)
    lines += ["## 如何查回原始记录", "",
              f"1. 打开本次测试的 [{names[4]}]({names[4]})。按“托盘、部件、状态”筛选，记下“证据文件”和“证据键”。",
              "2. 在会话目录打开证据文件。机柜快照和站点配置分别在 `raw/RACK.json` 的 `management` 和 `baseline` 下。"
              "如已采集托盘数据，按托盘号打开 `raw/Txx.json` 查对应的证据键。",
              "3. 没有证据键时，按托盘和部件查会话目录的 [run_data.json](run_data.json)。"
              "CSV 中的 `$ref` 指向这个文件里的完整字段，`rows/0` 表示第 1 条记录。",
              "", "**交付前**　核对机柜编号和测试编号，保留缺项及复核意见。报告和原始记录含主机地址与资产信息，请按现场权限保管。", ""]
    build_inventory_dossier(path, doc, names[2:], addresses)
    (path / names[0]).write_text("\n".join(lines), encoding="utf-8")
    (path / names[1]).write_text(_to_text(lines), encoding="utf-8")
    return verdict


if __name__ == "__main__":
    import sys
    from .acceptance import main
    raise SystemExit(main(["--report", *sys.argv[1:]]))
