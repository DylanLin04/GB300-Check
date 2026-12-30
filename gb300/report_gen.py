"""GB300 NVL72 rack reports and per-tray follow-up checklists."""
import csv
import html
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import cabinet, specs
from .inventory_doc import (LEVELS, SCOPES, SECTIONS, TRAYS, _asset_tables, _csv_cell, _md, _model,
                            _models, _session_label, _source, _status, _table, build_inventory_dossier)

CORES = {f"cpu/core{i}" for i in range(144)}
MEMORY = {"memory/node0", "memory/node1"}
GPUS = {f"GPU{i}" for i in range(4)}
NVME = re.compile(r"nvme/nvme(?:0|[1-9][0-9]*)n[1-9][0-9]*")
ICMP = re.compile(r"icmp/(?!coverage$|lo$)[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}")
PAIR_TYPES = {
    "02_comm_nvlink": ("cross_gpu/", "跨托盘 GPU", 4, "张卡", "cuda_fabric"),
    "08_network": ("rdma/", "RDMA", 6, "个端口", "rdma_rc"),
}
RDMA_PORT = re.compile(r"mlx5_[0-9]+:[1-9][0-9]*")
PARTNER = {tray: TRAYS[i ^ 1] for i, tray in enumerate(TRAYS)}
SKIP_REASONS = {"unsupported": "不支持", "missing_tool": "缺少工具", "permission": "权限不足",
                "prerequisite": "前置条件未满足"}
RETEST_KINDS = {"SKIP": "未执行", "UNKNOWN": "证据不足", "FAIL": "未通过", "WARN": "告警"}
RETEST_ORDER = (*RETEST_KINDS.values(), "范围说明", "选装")
RETEST_COLUMNS = ("处理类别", "托盘", "主机", "模块", "检查类别", "部件", "状态", "原因", "建议处理",
                  "证据文件", "证据键", "原始记录")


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


def permission_summary(rows):
    pending = [r for r in rows if r.get("status") != "PASS" and
               (r.get("details") or {}).get("skip_reason") == "permission"]
    if not pending:
        return ""
    targets = "、".join(sorted({r["tray"] for r in pending}))
    return f"权限待处理 {len(pending)} 条（{targets}）。请查看补测清单中的部件和原因，核对授权后重新检查。"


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


def _pair_row(row):
    return row["section"] == "function" and row["device"].startswith(("cross_gpu/", "rdma/"))


def _reason(row):
    note = row.get("summary") or (row.get("details") or {}).get("skip_note") or ""
    if _pair_row(row):
        d = row.get("details") or {}
        peer = d.get("peer_tray")
        if peer in TRAYS:
            device = d.get("peer_device") or ""
            where = f"对端 {peer} {device}".rstrip()
            note = f"{where}，{note or '未注明原因，请核对证据文件'}"
    label = _skip_label(row)
    if (row.get("details") or {}).get("skip_reason") == "permission":
        label = "权限不足"
    if label and label not in note:
        return f"{label}（{note}）" if note else label
    if row["section"] == "function" and row["device"] in GPUS and _status(row) == "FAIL":
        observed = (row.get("details") or {}).get("observed")
        if isinstance(observed, dict) and isinstance(observed.get("first_mismatch"), dict):
            first = observed["first_mismatch"]
            if all(k in first for k in ("row", "col", "expected", "observed")):
                actual = first["observed"] if first["observed"] is not None else "非有限值"
                return (f"{note or '矩阵结果不符'}。首个差异下标（从 0 开始）"
                        f"[{first['row']}, {first['col']}]，预期 {first['expected']}，实测 {actual}")
    return note or "原始记录未注明原因，请核对证据文件"


def _scope_only(doc, row):
    """Do not count read-only scope or unselected trays as failed attempts."""
    if _status(row) != "SKIP":
        return False
    if row["section"] == "host" and row["device"] == "maintenance":
        return True
    if row["section"] != "function" or row["device"] != "主动检查":
        return False
    if row["tray"] == "RACK":
        return doc.get("scope") == "management"
    return doc.get("active") is not True or row["tray"] not in (doc.get("selected_trays") or TRAYS)


def cabinet_summary(doc):
    rows = {r["device"]: r for r in doc.get("rows", ()) if r["section"] == "management"
            and r["tray"] == "RACK" and (r.get("details") or {}).get("category")}
    return [rows[k] for k in cabinet.NAMES if k in rows]


def _advice(row, kind):
    if kind == "范围说明":
        return "本次未安排，需要时按托盘和模块补测"
    if kind == "选装":
        return "按需核对，不影响总评"
    if row["section"] == "management" and any(k.startswith("controller_") for k in row.get("evidence", [])):
        reason = (row.get("details") or {}).get("skip_reason")
        step = {"permission": "核对只读账号和访问权限", "unsupported": "核对管理接口及对应资源路径",
                "missing_tool": "核对 T01 的 SSH 客户端和交换机的 NVUE"}.get(reason)
        if _status(row) in ("FAIL", "WARN"):
            step = "先排查设备故障和告警"
        return (step or "核对 management.txt、设备归属和原始记录") + "，补查用 bash run_gb300.sh --rack-status"
    if _pair_row(row) and row["tray"] in PARTNER:
        trays = ",".join(sorted([row["tray"], PARTNER[row["tray"]]]))
        module = specs.row_module(row)[:2]
        note = {"missing_tool": "补齐两端所需软件", "permission": "核对两端设备访问权限",
                "unsupported": "核对两端驱动和硬件支持情况"}.get(str((row.get("details") or {}).get("skip_reason")))
        note = note or ("核对两端 GPU、Fabric 和 IMEX" if module == "02" else "核对两端 RDMA 端口与链路")
        return f"{note}，确认两端操作已结束后执行 bash run_gb300.sh --run {module} --trays {trays}"
    if _status(row) == "FAIL":
        return "先核对异常部件和原始记录，处理后再复核"
    if _status(row) == "WARN":
        return "核对设备告警、日志及维修记录"
    if row["section"] == "management" and _status(row) == "SKIP":
        source = {"nvlink": "NVLink 交换托盘", "oob": "带外交换机", "psu": "整流模块",
                  "rack_w": "整柜电表", "bf3": "DPU 内部状态"}.get(row["device"])
        if source:
            return f"托盘侧无法确认{source}，需从对应设备的管理接口单独核实"
    if row["device"] == "transport":
        return "核对 SSH 连接和远端进程状态，确认已结束后再补测"
    if row["device"] in ("stop", "主动检查") or row["device"].startswith("interlocks"):
        return "查看停止原因和最后一条设备记录，核实状态后再补测"
    reason = (row.get("details") or {}).get("skip_reason")
    if not reason and row["section"] == "function" and row["device"].startswith("icmp/"):
        return "核对本端和对端的接口、地址与路由，补测时须同时选中两台托盘"
    return {
        "missing_tool": "核对离线包和预装项，补齐缺失软件后按模块补测",
        "permission": "在 T01 执行 bash run_gb300.sh --deploy，按托盘核对 sudo 授权及设备访问权限",
        "unsupported": "核对驱动、接口和设备支持情况，仍不支持时保留说明",
        "prerequisite": "先核对相关的清点或功能记录，前置条件满足后再安排",
    }.get(str(reason), "核对原始证据，条件满足后按托盘和模块补查")


def _retest_rows(doc, addresses, coverage):
    for index, row in enumerate(doc.get("rows", [])):
        status = _status(row)
        if status == "PASS":
            continue
        kind = "选装" if _optional(row) else "范围说明" if _scope_only(doc, row) else RETEST_KINDS[status]
        module = specs.row_module(row)
        if row["section"] == "function" and row["device"] in ("主动检查", "transport", "stop", "host_once"):
            module = "单次功能"
        host = addresses.get(row["tray"]) or (row.get("details") or {}).get("host")
        yield (kind, row["tray"], host, module, SECTIONS.get(row["section"], row["section"]),
               row["device"], status, _reason(row), _advice(row, kind), *_source(row),
               f"run_data.json#/rows/{index}")
    # Coverage gaps have no underlying result row. Keep them separate from
    # actual attempts and point to the source used for the coverage check.
    for tray, module, note in coverage:
        yield ("范围说明", tray, addresses.get(tray), module, "范围", "检查覆盖", "NOT_RUN", note,
               "核对本次范围和整柜目标，按缺项安排补测", "run_data.json", "", "run_data.json")


def _write_retest(path, doc, addresses, coverage):
    counts = Counter()
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(RETEST_COLUMNS)
        for record in _retest_rows(doc, addresses, coverage):
            counts[record[0]] += 1
            # Keep long device messages in the source record referenced by this line.
            writer.writerow([v if len(v) < 16000 else v[:15980] + "…详见原始记录"
                             for v in map(_csv_cell, record)])
    return counts


def _retest_counts(counts):
    if not counts:
        return "本次记录中没有缺项、失败或告警。"
    return "，".join(f"{kind} {counts[kind]} 条" for kind in RETEST_ORDER if counts[kind]) + "。"


def retest_summary(folder):
    """Print a bounded grouping of the fresh checklist, never raw command output."""
    counts, groups = Counter(), defaultdict(lambda: defaultdict(set))
    with (Path(folder) / output_names(folder)[5]).open(encoding="utf-8-sig", newline="") as f:
        for entry in csv.DictReader(f):
            kind = entry["处理类别"]
            counts[kind] += 1
            note = entry["原因"]
            if entry["检查类别"] == "范围":
                note = note.removeprefix(entry["托盘"] + " ")
                key = ("", note)
            else:
                key = (f'{entry["模块"]}　{entry["检查类别"]}/{entry["部件"]}　', note)
            groups[kind][key].add(entry["托盘"])
    lines = ["补测与复核　" + _retest_counts(counts)]
    for kind in RETEST_ORDER:
        entries = groups[kind]
        # Show the direct cause (such as a missing command on one tray)
        # before the dependent rack totals and coverage rows.
        ordered = sorted(entries.items(), key=lambda pair: ("RACK" in pair[1],
                         "/transport" not in pair[0][0] and "/stop" not in pair[0][0]))
        for (label, note), trays in ordered[:6]:
            name = "T01–T18" if trays == set(TRAYS) else "、".join(sorted(trays))
            line = f"  {kind}　{name}　{label}{note}"
            line = "".join(c for c in line if c.isprintable() or c == "　")
            lines.append(line if len(line) <= 180 else line[:180] + "…详见补测清单")
        if len(entries) > 6:
            lines.append(f"  {kind} 另有 {len(entries) - 6} 组，逐项原因见补测清单。")
    return "\n".join(lines)


def _function_devices(rows):
    items = {r["device"]: _status(r) for r in rows if r["section"] == "function"}
    disks = {name for name in items if NVME.fullmatch(name)}
    # A physical IB port without an IP interface can be recorded as skipped,
    # but must never count as a successful ping.
    ports = {name for name in items if ICMP.fullmatch(name) or
             (items[name] == "SKIP" and re.fullmatch(r"icmp/mlx5_[0-9]+:[1-9][0-9]*", name))}
    return items, disks, ports


@dataclass
class PairStats:
    label: str
    per_tray: int
    unit: str
    seen: Counter = field(default_factory=Counter)
    passed: Counter = field(default_factory=Counter)
    gaps: dict = field(default_factory=dict)

    def summary(self):
        passed = sum(self.passed.values())
        total = len(TRAYS) * self.per_tray
        return (f"{self.label} 传输通过 {passed // 2}/{total // 2} 对"
                f"（{passed}/{total} {self.unit}）")

    def fraction(self, tray):
        return f"{self.passed[tray]}/{self.per_tray}" if self.seen[tray] else None


def _valid_endpoint(end, peer, endpoints, counts, devices, total, transport):
    tray, device, state, d = end
    return (state == "PASS" and endpoints[tray, device] == 1 and counts[tray] <= total
            and (tray, device) in devices
            and PARTNER.get(tray) == peer[0] == d.get("peer_tray") and d.get("peer_device") == peer[1]
            and (transport != "cuda_fabric" or device == peer[1])
            and d.get("transport") == transport and type(d.get("role")) is int
            and d["role"] == int(tray > peer[0])
            and type(d.get("bytes")) is int and d["bytes"] == 4096 and d.get("verified") is True)


def pair_stats(doc):
    """Cross-check two endpoints before crediting a transfer, including on report replay."""
    if doc.get("pair_checks") is not True or doc.get("scope") != "rack" or doc.get("active") is not True:
        return {}
    targets = doc.get("selected_trays") or TRAYS
    stats = {}
    for key, (prefix, label, total, unit, transport) in PAIR_TYPES.items():
        if key not in doc.get("modules", specs.MODULE_META):
            continue
        check = stats[key] = PairStats(label, total, unit)
        endpoints, reported, pairs = Counter(), Counter(), defaultdict(list)
        for row in doc.get("rows", []):
            if row["section"] != "function" or not row["device"].startswith(prefix) or row["tray"] not in targets:
                continue
            tray, device = row["tray"], row["device"][len(prefix):]
            check.seen[tray] += 1
            endpoints[tray, device] += 1
            if _status(row) == "PASS":
                reported[tray] += 1
            d = row.get("details") or {}
            ident = d.get("pair_id")
            if isinstance(ident, str) and ident.strip():
                pairs[ident].append((tray, device, _status(row), d))

        # Bad or duplicate entries never suppress an unrelated pair on the same tray.
        devices = {(tray, dev) for tray, dev in endpoints
                   if (dev in GPUS if prefix == "cross_gpu/" else RDMA_PORT.fullmatch(dev))}
        counts = Counter(tray for tray, _ in devices)

        for pair in pairs.values():
            if len(pair) != 2:
                continue
            a, b = pair
            if all(_valid_endpoint(end, peer, endpoints, counts, devices, total, transport)
                   for end, peer in ((a, b), (b, a))):
                check.passed.update([a[0], b[0]])
        for tray in targets:
            if check.seen[tray] != total:
                check.gaps[tray] = f"{tray} {label} 传输记录 {check.seen[tray]}/{total}，请核对端点数量。"
            elif reported[tray] != check.passed[tray]:
                check.gaps[tray] = f"{tray} {label} 传输的两端记录不完整、重复或不一致，请核对设备和校验结果。"
    return stats


def pair_progress(doc):
    """Keep console and report totals consistent with the same whole-rack targets."""
    return "，".join(check.summary() for check in pair_stats(doc).values())


def _coverage(doc, hosts, grouped, modules, pairs):
    selected = set(doc.get("modules", specs.MODULE_META))
    if selected != set(specs.MODULE_META):
        omitted = "、".join(key for key in specs.MODULE_META if key not in selected)
        yield "RACK", omitted, f"本次只检查所选模块，未选择 {omitted}。"
    if doc.get("scope") != "rack":
        note = {"management": "本次仅读取机柜管理信息，未登录计算托盘。",
                "local": "本次只清点本机。表中的 T01 指本机，实际槽位请按序列号核对。"}
        yield "RACK", "主机清点", note.get(doc.get("scope"), "本次范围未覆盖整柜。")
    else:
        if len(hosts) != 18 or not all(hosts) or len({h.lower() for h in hosts}) != 18:
            yield "RACK", "主机清点", "主机清单应含 18 个不同的托盘地址。"
        missing = [t for t in TRAYS if not any(r.get("section") != "function" for r in grouped.get(t, ()))]
        if missing:
            yield "RACK", "主机清点", "缺少托盘采集记录 " + "、".join(missing) + "。"
        if not grouped.get("RACK"):
            yield "RACK", "整柜", "缺少机柜级检查。"
    if doc.get("active") is not True:
        yield "RACK", "单次功能", "本次未启用单次功能验证，无法确认各部件能否完成实际操作。"
    elif doc.get("scope") == "rack":
        targets = doc.get("selected_trays") or TRAYS
        if set(targets) != set(TRAYS):
            yield "RACK", "单次功能", "本次只对指定托盘安排单次功能验证，未覆盖整柜。"
        for tray in targets:
            items, disks, ports = _function_devices(grouped.get(tray, ()))
            expected = set()
            if "06_memory" in selected:
                expected.update(MEMORY)
            if "01_gpu" in selected:
                expected.update(GPUS)
            if "02_comm_nvlink" in selected:
                expected.add("NCCL")
            missing = sorted(expected - items.keys())
            if "05_cpu" in selected:
                cores = CORES - items.keys()
                if len(cores) > 8:
                    missing.append(f"逐核 {144-len(cores)}/144")
                else:
                    missing.extend(sorted(cores))
            if "07_storage" in selected and len(disks) != 3:
                missing.append(f"NVMe {len(disks)}/3")
            if "08_network" in selected and len(ports) != 6:
                missing.append(f"ICMP {len(ports)}/6")
            if missing:
                yield tray, "单次功能", f"{tray} 功能覆盖不完整 " + "、".join(missing) + "。"
    for key, check in pairs.items():
        for tray, note in check.gaps.items():
            yield tray, key, note
    missing = [m[0] for m in modules if m[0] in selected and m[2] == "NOT_RUN"]
    if missing:
        keys = "、".join(missing)
        yield "RACK", keys, keys + " 没有必测项记录，列为 NOT_RUN。"


def _conclusion(doc, counts, coverage):
    gaps = [note for _, _, note in coverage]
    required_skips = sum(_status(r) == "SKIP" and not (_optional(r) or _scope_only(doc, r))
                         for r in doc.get("rows", []))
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


def _gpu_totals(doc, grouped):
    """Count distinct requested positions and describe only verified matrix sizes."""
    selected = doc.get("modules", specs.MODULE_META)
    targets = doc.get("selected_trays") or TRAYS
    results = {(tray, row["device"]): row for tray in TRAYS if tray in targets for row in grouped.get(tray, ())
               if row["section"] == "function" and row["device"] in GPUS | {"NCCL"}}
    parts = []
    if "01_gpu" in selected:
        cards = [r for (_, dev), r in results.items() if dev in GPUS and _status(r) == "PASS"]
        parts.append(f"矩阵校验通过 {len(cards)}/72 张卡")
        verified = {"shape": [64, 64], "checked": 4096, "mismatches": 0}
        if cards and all((r.get("details") or {}).get("observed") == verified for r in cards):
            parts[-1] += "（每卡一次 64×64 FP32 乘法，逐项核对 4096 个结果）"
    if "02_comm_nvlink" in selected:
        passed = sum(dev == "NCCL" and _status(r) == "PASS" for (_, dev), r in results.items())
        parts.append(f"托盘内四卡 NCCL 求和通过 {passed}/18 台")
    return "，".join(parts)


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
        note = _reason(r)
        findings[level, label, r["device"], note, ref, keys].append(r["tray"])
    if not findings:
        lines.extend(["本次记录中没有异常或跳过项。请再核对上方总评和第 2 节的模块完成情况。", ""])
        return
    guidance = {
        "FAIL": "按托盘号和部件标识查原始记录，确认报错内容或配置差异。",
        "WARN": "逐项核对告警。对于累计错误，请结合设备日志和维修记录确认发生时间。",
        "UNKNOWN": "未取得足以判定的记录。按“发现”一栏核对缺少的字段、采集权限或设备状态。",
        "SKIP": "本次未执行。按托盘和部件查原因，需要补测时看补测清单中的“建议处理”。标有“选装”的项不影响总评。",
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
            for title, exts in (("验收总结报告", ("md", "txt")), ("软硬件配置与版本清册", ("md", "json", "csv")),
                                ("补测清单", ("csv",)))
            for ext in exts]


def module_status(rows, gap=False, *, doc=None):
    """Status of recorded checks in one module. Whole-rack coverage is checked separately."""
    required = {_status(r) for r in rows if not _optional(r)
                and (doc is None or not _scope_only(doc, r))}
    if not required:
        return "NOT_RUN"
    if "FAIL" in required:
        return "FAIL"
    if gap or required & {"UNKNOWN", "SKIP"}:
        return "INCOMPLETE"
    return "WARN" if "WARN" in required else "PASS"


def _module_overview(doc, tag, pairs):
    selected = set(doc.get("modules", specs.MODULE_META))
    groups = defaultdict(list)
    for r in doc.get("rows", []):
        groups[specs.row_module(r)].append(r)
    for key in specs.MODULE_META:
        rows = groups[key] if key in selected else []
        counts = Counter(_status(r) for r in rows if not _optional(r) and not _scope_only(doc, r))
        location = f"{specs.module_dir_prefix(key)}_{tag}" if key in selected else None
        gap = key in pairs and bool(pairs[key].gaps)
        yield (key, specs.module_title(key), module_status(rows, gap, doc=doc),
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
        "PASS": "本次自动检查通过。实测型号、序列号和版本见配置清册。",
    }
    names = output_names(path)
    if any((path / name).is_symlink() for name in names):
        raise ValueError("禁止通过符号链接生成报告")
    tag = path.name.removeprefix("session_")
    pairs = pair_stats(doc)
    modules = list(_module_overview(doc, tag, pairs))
    coverage = list(_coverage(doc, hosts, grouped, modules, pairs))
    verdict, gaps = _conclusion(doc, counts, coverage)
    checklist = _write_retest(path / names[5], doc, addresses, coverage)
    executed = sum(m[2] != "NOT_RUN" for m in modules)
    lines = [f"# NVIDIA GB300 NVL72 {SCOPES.get(scope, '未知')}自动总结报告", "",
             f"整柜自动总评　**{verdict}**　{reason[verdict]}", "",
             _session_label(tag, doc.get("rack_id")),
             f"- **开始时间**　{_md(doc.get('started'))}　｜　**会话目录**　{_md(path.name)}",
             f"- **模块记录**　{executed}/{len(modules)} 个模块有必测项记录，逐项结果见第 2 节。",
             f"- **型号、序列号和版本**　[{names[2]}]({names[2]})",
             f"- **补测清单**　[{names[5]}]({names[5]})　{_retest_counts(checklist)}",
             "", "本报告只说明本次取得的配置、状态和已验证的功能。不能据此判断性能或持续运行能力。", ""]
    if scope == "rack" and doc.get("active") is True:
        totals = _gpu_totals(doc, grouped)
        if totals:
            lines += [f"**整柜功能通过数**　{totals}。分母为整柜目标，跳过和未选中的位置不计入通过数。", ""]
    if pairs:
        totals = "，".join(check.summary() for check in pairs.values())
        lines += [f"**跨托盘传输通过数**　{totals}。每对只计一次，分母为整柜目标。", ""]
    managed = cabinet_summary(doc)
    if managed:
        lines += ["**独立设备与供电**", ""]
        _table(lines, ("检查项目", "状态", "结果"), ((cabinet.NAMES[r["device"]], _status(r), r["summary"])
                                                    for r in managed))
        lines += ["A、B 分别为两路进线。结果只说明本次读取的供电状态。单独补查可用 `bash run_gb300.sh --rack-status`。", ""]
    if doc.get("selected_trays"):
        lines += ["**本次单次功能范围**　" + "、".join(_md(t) for t in doc["selected_trays"])
                  + "。整柜数量仍按 18 台核对。", ""]
    if checklist:
        lines += ["打开补测清单，按“处理类别”筛选。先查“未执行”和“证据不足”的托盘、模块和原因。"
                  "“未通过”和“告警”须单独复核。“范围说明”列出本次未覆盖的部分，选装项不影响总评。"
                  "同一缺项可能同时有原始记录和覆盖说明。", ""]
        if scope == "rack" and doc.get("active") is True:
            lines += ["补测时按“模块”开头的两位编号和“托盘”选择范围。"
                      "跨托盘检查需同时选择相邻的配对托盘。脚本不会自动补测。", ""]
    pending = permission_summary(rows)
    if pending:
        lines += ["**" + _md(pending) + "**", ""]
    skipped = skip_summary(rows)
    if skipped:
        lines += ["**已分类的跳过原因**　" + skipped, ""]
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
                  "核数按在线编号去重，GPU 按 UUID、盘按序列号、网口按 RDMA 端口去重。NVLink 统计有速率证据的就绪端点。"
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
    if pairs:
        lines += ["### 跨托盘单次传输", "",
                  "相邻托盘配对，GPU 通过 CUDA Fabric 复制数据，RDMA 端口通过 RC 收发数据。"
                  "每对设备只传一次 4 KiB。两端记录相符且数据校验通过才计入通过数。"
                  "下表按本端设备计数，同一对的两端各记一次。“—”表示没有记录。", ""]
        headers = ["托盘", "配对托盘"] + [check.label + " 传输" for check in pairs.values()]
        _table(lines, headers, ((t, PARTNER[t], *(check.fraction(t) for check in pairs.values()))
                                for t in doc.get("selected_trays") or TRAYS))
        lines += ["查看模块目录的 `check_details.csv`，按托盘和部件核对两端记录。"
                  "单次传输只能验证配对设备之间的数据传输，不能据此判断其他路径或带宽。", ""]
    if scope == "management" and managed:
        lines += ["本次只查询独立设备，未执行计算托盘功能验证。请按各项结果核对，整柜总评保留为部分检查。", ""]
    elif scope == "management" and not any(r["section"] == "redfish" for r in rows):
        lines += ["本次依据机柜管理快照核对配置。请在第 4 节核对设备和告警，"
                  "缺少型号或序列号时，从对应设备的管理接口核实。", ""]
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
              "2. 按“证据文件”打开整柜记录 `raw/RACK.json` 或托盘记录 `raw/Txx.json`。"
              "例如 T03 的 `functional/once_GPU1` 表示在 `raw/T03.json` 中先找 `functional`，再找 `once_GPU1`。",
              "3. 没有证据键时，按托盘和部件查会话目录的 [run_data.json](run_data.json)。"
              "CSV 中的 `$ref` 指向这个文件里的完整字段，`rows/0` 表示第 1 条记录。",
              "", "**交付前**　核对测试编号和托盘地址，保留缺项及复核意见。报告和原始记录含主机地址与资产信息，请妥善保管。", ""]
    build_inventory_dossier(path, doc, names[2:5], addresses)
    (path / names[0]).write_text("\n".join(lines), encoding="utf-8")
    (path / names[1]).write_text(_to_text(lines), encoding="utf-8")
    return verdict


if __name__ == "__main__":
    import sys
    from .acceptance import main
    raise SystemExit(main(["--report", *sys.argv[1:]]))
