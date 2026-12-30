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


def _optional(row):
    if _status(row) != "SKIP" or row.get("section") != "software":
        return False
    device = row.get("device")
    return device in ("nvcc", "ofed") or (
        device == "packages" and (row.get("details") or {}).get("optional") is True)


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
        gaps.append("本次范围未覆盖整柜。")
    else:
        if len(hosts) != 18 or not all(hosts) or len({h.lower() for h in hosts}) != 18:
            gaps.append("主机清单应含 18 个不同的托盘地址。")
        missing = [t for t in TRAYS if not any(r.get("section") != "function" for r in grouped.get(t, ()))]
        if missing:
            gaps.append("缺少托盘采集记录 " + "、".join(missing) + "。")
        if not grouped.get("RACK"):
            gaps.append("缺少机柜级检查。")
    if doc.get("active") is not True:
        gaps.append("未启用主动功能验证。")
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
        gaps.append(f"有 {counts['UNKNOWN']} 条证据不足，{required_skips} 条必要检查未执行。")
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
    ports = {d["interface"] for (sec, _), d in by_name.items()
             if sec == "network" and d.get("role") in ("cx8", "bf3") and d.get("interface")}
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
        findings[level, label, r["device"],
                 r.get("summary", ""), ref, keys].append(r["tray"])
    if not findings:
        lines.extend(["本次记录中没有异常或跳过项。范围限制见上方结论。", ""])
        return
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
            lines.extend([f"### {level}", ""])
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
    reason = {"FAIL": "发现故障或配置不符，请先复核异常证据。", "WARN": "有告警或历史计数需要复核。",
              "INCOMPLETE": "覆盖范围或证据不完整。", "PASS": "本次记录的配置与点亮功能均符合检查条件。"}
    names = output_names(path)
    if any((path / name).is_symlink() for name in names):
        raise ValueError("禁止通过符号链接生成报告")
    tag = path.name.removeprefix("session_")
    modules = list(_module_overview(doc, tag))
    verdict, gaps = _conclusion(doc, hosts, grouped, counts)
    missing = [m[0] for m in modules if m[2] == "NOT_RUN"]
    if missing:
        gaps.append("无必测记录的模块 " + "、".join(missing) + "。")
        if verdict != "FAIL":
            verdict = "INCOMPLETE"
    executed = len(modules) - len(missing)
    lines = [f"# NVIDIA GB300 NVL72 {SCOPES.get(scope, '未知')}自动总结报告", "",
             f"整柜自动总评　**{verdict}**　{reason[verdict]}", "",
             f"会话目录 {_md(path.name)}　｜　机柜 {_md(doc.get('rack_id'))}　｜　开始 {_md(doc.get('started'))}",
             "", f"已记录 {executed}/{len(modules)} 个模块。详见 [{names[2]}]({names[2]})。",
             "", "本报告仅覆盖本次采集和已执行项目，不能证明持续运行能力或性能。", ""]
    lines.extend("- " + _md(gap) for gap in gaps)
    if gaps:
        lines.append("")
    _table(lines, ("发现异常", "需要复核", "证据不足", "未执行", "符合检查条件"),
           [[f"{level} {counts[level]}" for level in LEVELS]])
    lines += ["上表按记录计数。同一设备可能有多条检查记录。累计错误计数需结合维修日志确认发生时间。", ""]
    optional_count = sum(_optional(r) for r in rows)
    if optional_count:
        lines += [f"其中 {optional_count} 项选装软件未查询到完整版本，保留 SKIP 记录，不影响总评。", ""]
    _issues(lines, rows)
    lines += ["## 二、模块完成情况", "", "模块状态仅汇总已记录的检查项。整柜总评还会核对托盘、设备与功能覆盖情况。", ""]
    _table(lines, ("模块编号", "测试名称", "状态", "PASS / FAIL / WARN / UNKNOWN / SKIP", "选装跳过", "结果子目录"), modules)
    lines += ["## 三、硬件实测覆盖", ""]
    if any(r["section"] == "redfish" for r in rows):
        lines += ["### 带外清点", "", "以下为 Redfish 返回型号或部件号的资源数。破折号表示没有可核实的记录。"
                  "设备枚举不代表已上电，管理面仍可能显示缓存的配置。", ""]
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
            lines += ["### 短时功能验证", "", "分数表示通过数与目标数。逐核、逐盘、逐口的结果在 CSV 的 function 行。"
                      "NCCL 仅涉及单托盘四卡，ICMP 仅检查 IP 连通性。", ""]
            _table(lines, ("托盘", "处理器", "内存页", "GPU", "NCCL", "读盘", "ICMP"),
                   ((t, *_functional_summary(grouped.get(t, []))) for t in trays))
    if scope == "management" and not any(r["section"] == "redfish" for r in rows):
        lines += ["本次依据机柜管理快照核对配置，逐台记录见机柜级检查和逐设备清单。", ""]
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
    lines += ["## 复核路径", "",
              f"1. 在 [{names[4]}]({names[4]}) 按托盘、部件和状态筛选。用文本方式导入序列号，避免前导零丢失。",
              "2. 在 [run_data.json](run_data.json) 查看完整字段。CSV 中的 `$ref` 指向该文件的对应记录。缺测值留空，不能当作零。",
              "3. 按证据键在对应的 `raw/Txx.json` 或 `raw/RACK.json` 定位原始采集记录。Txx 代表表中的托盘编号。",
              "", "文件包含现场主机与资产信息，请按现场权限保管。", ""]
    build_inventory_dossier(path, doc, names[2:], addresses)
    (path / names[0]).write_text("\n".join(lines), encoding="utf-8")
    (path / names[1]).write_text(_to_text(lines), encoding="utf-8")
    return verdict


if __name__ == "__main__":
    import sys
    from .acceptance import main
    raise SystemExit(main(["--report", *sys.argv[1:]]))
