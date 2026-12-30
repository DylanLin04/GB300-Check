"""GB300 NVL72 GPU、Fabric 和 NVLink 单次只读快照。

按 UUID 关联索引和 XML。单次计数只能说明历史记录，不能证明有新增错误。
"""
import csv
from collections import Counter, defaultdict
import ipaddress
import math
import re
import uuid
import xml.etree.ElementTree as ET

QUERY = "index,uuid,name,memory.total,driver_version,vbios_version,serial,pci.bus_id,temperature.gpu,power.draw"
FIELDS = "index uuid model memory_mib driver vbios serial bdf temperature_c power_w".split()
GPU_IDS = set(range(4))
LINK_IDS = set(range(18))


def _text(value):
    val = (value or "").strip()
    return None if val.lower().strip("[]") in ("", "n/a", "unknown", "not supported") else val


def _number(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?:W|C|MiB|x)?", value or "")
    if match and math.isfinite(float(match[1])):
        return int(match[1]) if match[1].isdigit() else float(match[1])


def _get(element, *paths):
    if element is not None:
        for path in paths:
            value = _text(element.findtext(path))
            if value is not None:
                return value


def _ecc(card, scope):
    """Accept legacy totals or all three split Blackwell counters."""
    prefix = f"ecc_errors/{scope}/"
    total = _number(_get(card, prefix + "uncorrectable/total"))
    if total is not None:
        return total
    counts = [_number(_get(card, prefix + key)) for key in
              ("sram_uncorrectable_parity", "sram_uncorrectable_secded", "dram_uncorrectable")]
    if None not in counts or any(counts):
        return sum(v or 0 for v in counts)


def _card(row, card, root, unsupported=()):
    d = dict(row)
    for key in ("memory_mib", "temperature_c", "power_w"):
        d[key] = _number(d[key])
    pc = "pci/pci_gpu_link_info/"
    d.update(
        arch=_get(card, "product_architecture"), part_number=_get(card, "board_part_number"),
        inforom=_get(card, "inforom_version/img_version"), cuda_driver_max=_get(root, "cuda_version"),
        gsp=_get(card, "gsp_firmware_version"), ecc_mode=_get(card, "ecc_mode/current_ecc"),
        hbm_temperature_c=_number(_get(card, "temperature/memory_temp", "temperature/memory_temperature")),
        power_limit_w=_number(_get(card, "gpu_power_readings/current_power_limit", "power_readings/power_limit")),
        pcie_gen=_number(_get(card, pc + "pcie_gen/current_link_gen")),
        pcie_width=_number(_get(card, pc + "link_widths/current_link_width")),
        pcie_max_gen=_number(_get(card, pc + "pcie_gen/max_link_gen")),
        pcie_max_width=_number(_get(card, pc + "link_widths/max_link_width")),
        volatile_ue=_ecc(card, "volatile"), aggregate_ue=_ecc(card, "aggregate"),
        remap_failure=_get(card, "remapped_rows/remapped_row_failure", "remapped_rows/remapping_failure"),
        remap_pending=_get(card, "remapped_rows/remapped_row_pending", "remapped_rows/remapping_pending"),
        remap_unc=_number(_get(card, "remapped_rows/remapped_row_unc")),
        recovery_action=_get(card, "gpu_recovery_action", "gpu_recovery_action/action"),
    )
    for key in ("unrepairable_memory", "channel_repair_pending", "tpc_repair_pending"):
        d[key] = _get(card, "ecc_errors/" + key)

    d["thermal_events"] = [
        key for key in ("hw_thermal_slowdown", "sw_thermal_slowdown", "hw_power_brake_slowdown")
        if _get(card, "clocks_event_reasons/clocks_event_reason_" + key,
                "clocks_throttle_reasons/clocks_throttle_reason_" + key) == "Active"
    ]
    errors, warnings = [], []
    if d["thermal_events"]:
        errors.append("检测到温度或供电保护 " + ", ".join(d["thermal_events"]))
    required = ("uuid", "model", "serial", "driver", "vbios", "bdf", "memory_mib", "temperature_c",
                "hbm_temperature_c", "power_w", "volatile_ue", "aggregate_ue", "remap_failure")
    missing = [key for key in required if d[key] is None]
    if card is None:
        missing.append("匹配 UUID 的 XML")
    if d["model"] and not re.search(r"\bG?B300\b", d["model"], re.I):
        errors.append("型号与 GB300 不符")
    if d["memory_mib"] is not None and d["memory_mib"] < 260000:
        errors.append("可见 HBM 低于 260000 MiB")
    if d["driver"]:
        major = d["driver"].split(".")[0]
        if not major.isdigit():
            missing.append("驱动版本格式")
        elif int(major) < 580:
            errors.append("驱动低于 R580")
    if d["volatile_ue"]:
        errors.append("本次启动有不可纠正 ECC")
    if d["aggregate_ue"] or d["remap_unc"]:
        warnings.append("历史 ECC 或行重映射记录需复核")
    if d["ecc_mode"] == "Disabled":
        warnings.append("ECC 关闭")
    for key in ("remap_failure", "remap_pending", "unrepairable_memory",
                "channel_repair_pending", "tpc_repair_pending"):
        if d[key] == "Yes":
            errors.append(key)
        elif d[key] not in (None, "No"):
            missing.append(key)
    if d["recovery_action"] not in (None, "None"):
        errors.append("驱动要求恢复处理")
    for key, limit in (("temperature_c", 85), ("hbm_temperature_c", 95)):
        if d[key] is not None and not 0 < d[key] < limit:
            errors.append(f"{key} 异常")
    if d["power_w"] == 0:
        warnings.append("功耗读数为零，需复核")
    if d["pcie_width"] == 0 or d["pcie_gen"] == 0:
        errors.append("PCIe 链路异常")
    if d["pcie_width"] and d["pcie_max_width"] and d["pcie_width"] < d["pcie_max_width"]:
        warnings.append("PCIe 协商宽度低于最大值")
    status = "FAIL" if errors else "UNKNOWN" if missing else "WARN" if warnings else "PASS"
    notes = errors + warnings + (["缺少 " + ", ".join(missing)] if missing else [])
    unavailable = list(unsupported)
    if card is not None and d["hbm_temperature_c"] is None and any(
            (card.findtext("temperature/" + name) or "").strip(" []").lower() == "not supported"
            for name in ("memory_temp", "memory_temperature")):
        unavailable.append("hbm_temperature_c")
    if unavailable:
        d["unsupported_fields"] = unavailable
        notes.append("设备不支持读取 " + "、".join(unavailable))
        if status == "UNKNOWN" and set(missing) == set(unavailable):
            status, d["skip_reason"] = "SKIP", "unsupported"
    return status, "，".join(notes) or "型号、显存、温度和 ECC 快照符合检查条件", d


def _fabric(card):
    def read(*names):
        return _get(card, *(f"{base}/{name}" for base in ("fabric", "gpu_fabric") for name in names))

    d = dict(state=read("state"), status=read("status"), health=read("health/summary"),
             cluster_uuid=read("clusterUuid", "cluster_uuid"), clique_id=read("cliqueId", "clique_id"))
    if (d["state"] not in (None, "Completed") or d["status"] not in (None, "Success")
            or d["health"] not in (None, "Healthy")):
        return "FAIL", "Fabric 注册或健康状态异常", d
    try:
        cluster = uuid.UUID(d["cluster_uuid"] or "")
        clique = int(d["clique_id"] or "")
    except ValueError:
        return "UNKNOWN", "Fabric 域标识不完整", d
    if not cluster.int or not 0 <= clique < 65535:
        return "FAIL", "Fabric 域标识无效", d
    d.update(cluster_uuid=str(cluster), clique_id=str(clique))
    if not d["state"] or not d["status"]:
        return "UNKNOWN", "Fabric 注册状态缺失", d
    return "PASS", "Fabric 注册完成", d


def _gpu_uuid(value):
    if re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value or ""):
        identifier = uuid.UUID(value[4:])
        if identifier.int:
            return "GPU-" + str(identifier)


def _inventory(ctx):
    rc, raw = ctx.cmd("gpu_list", ["nvidia-smi", "--query-gpu=" + QUERY, "--format=csv,noheader,nounits"], seconds=5)
    xml_rc, xml = ctx.cmd("gpu_xml", ["nvidia-smi", "-q", "-x"], seconds=5)
    evidence = ["gpu_list", "gpu_xml"]
    try:
        root = ET.fromstring(xml) if not xml_rc else None
    except ET.ParseError:
        root = None
    cards = defaultdict(list)
    if root is not None:
        for item in root.findall("./gpu"):
            cards[_gpu_uuid(_get(item, "uuid"))].append(item)
    lines = [r for r in csv.reader(raw.splitlines(), skipinitialspace=True) if r] if not rc else []
    valid_lines = [r for r in lines if len(r) == len(FIELDS) and re.fullmatch(r"\d{1,3}", r[0])]
    rows = [dict(zip(FIELDS, map(_text, r))) for r in valid_lines]
    for row in rows:
        row["uuid"] = _gpu_uuid(row["uuid"])
    ids = Counter(int(r["index"]) for r in rows)
    uids = Counter(r["uuid"] for r in rows)
    if rc or len(lines) != len(rows) or not rows:
        state, note = "UNKNOWN", "GPU 清单不可读或格式异常"
    elif set(ids) != GPU_IDS or len(rows) != 4:
        state, note = "FAIL", "每台应有 GPU0 到 GPU3 各一张"
    elif None in uids or any(not r["bdf"] for r in rows):
        state, note = "UNKNOWN", "GPU UUID 无效或 PCI 地址缺失"
    elif len(uids) != 4 or len({r["bdf"] for r in rows}) != 4:
        state, note = "FAIL", "期望 4 张独立 GPU，核对编号、UUID 和 PCI 地址"
    elif set(cards) != set(uids) or any(len(v) != 1 for v in cards.values()):
        state, note = "UNKNOWN", "GPU XML 缺失或 UUID 无法逐卡对应"
    elif len({(r["driver"], r["vbios"]) for r in rows}) > 1:
        state, note = "WARN", "驱动或 VBIOS 版本不一致"
    else:
        state, note = "PASS", "4 张 GPU 身份已核对"
    ctx.add("gpu", "GPU清单", state, note, {"count": len(rows), "indices": sorted(ids)}, evidence)
    domains = set()
    for row, raw_fields in zip(rows, valid_lines):
        uid, index = row["uuid"], int(row["index"])
        device = f"GPU{index}"
        valid = uid and uids[uid] == ids[index] == len(cards[uid]) == 1
        card = cards[uid][0] if valid else None
        unsupported = [k for k, v in zip(FIELDS, raw_fields) if v.strip(" []").lower() == "not supported"]
        ctx.add("gpu", device, *_card(row, card, root, unsupported), evidence=evidence)
        status, summary, details = _fabric(card)
        ctx.add("fabric", device, status, summary, details, evidence)
        if status == "PASS":
            domains.add((details["cluster_uuid"], details["clique_id"]))
    if len(domains) > 1:
        ctx.add("fabric", "托盘域", "FAIL", "托盘内 GPU 不在同一 Fabric 域", {}, evidence)


def _link_lines(text):
    gpu = link = None
    for line in text.splitlines():
        header = re.match(r"\s*GPU\s+(\d+)\b", line, re.I)
        if header:
            gpu, link = int(header[1]), None
        item = re.match(r"\s*Link\s+(\d+)\s*:\s*(.*)", line, re.I)
        if item:
            link, line = int(item[1]), item[2]
        if gpu is not None and link is not None and line.strip():
            yield (gpu, link), line.strip()


def _nvlink(ctx):
    rc, raw = ctx.cmd("gpu_links", ["nvidia-smi", "nvlink", "-s"], seconds=5)
    err_rc, errors = ctx.cmd("gpu_errors", ["nvidia-smi", "nvlink", "-e"], seconds=5)
    states, counters = defaultdict(list), defaultdict(dict)
    for pair, line in _link_lines(raw if not rc else ""):
        states[pair].append(line)
    for pair, line in _link_lines(errors if not err_rc else ""):
        key, sep, val = line.lower().rpartition(":")
        key = " ".join(key.split()).removeprefix("local ").removesuffix(" events")
        if sep:
            counters[pair][key] = _number(val.strip())
    required = {"rx errors", "tx discards", "link recovery failed", "link integrity errors", "effective errors"}
    for g in sorted(GPU_IDS | {key[0] for key in states}):
        links = []
        for link in sorted(LINK_IDS | {j for i, j in states if i == g}):
            lines = states[g, link]
            counts = counters[g, link]
            rate = re.fullmatch(r"([\d.]+)\s*GB/s", lines[0], re.I) if len(lines) == 1 else None
            speed = _number(rate[1]) if rate else None
            if link not in LINK_IDS or any(re.search("inactive|disabled|down", s, re.I) for s in lines):
                status = "FAIL"
            elif speed is None:
                status = "UNKNOWN"
            elif speed < 49.9:
                status = "FAIL"
            # FEC bins (including zero errors) and raw lane totals are not residual errors.
            elif any(v for k, v in counts.items() if k in required | {
                "rx remote errors", "rx general errors", "buffer overrun errors",
                "malformed packet errors", "total link recovery", "symbol errors"
            }):
                status = "WARN"
            elif any(counts.get(k) is None for k in required):
                status = "UNKNOWN"
            else:
                status = "PASS"
            links.append(dict(link=link, rate_gbs=speed, counters=counts, status=status))
        active = sum((item["rate_gbs"] or 0) >= 49.9 for item in links if item["link"] in LINK_IDS)
        states_seen = {item["status"] for item in links}
        status = next(s for s in ("FAIL", "UNKNOWN", "WARN", "PASS") if s in states_seen)
        summary = f"NVLink 就绪 {active}/18"
        for level, note in (("FAIL", "异常"), ("WARN", "历史计数非零"), ("UNKNOWN", "状态或错误计数缺失")):
            indices = [r["link"] for r in links if r["status"] == level]
            if indices:
                summary += f"，{note} {indices}"
        ctx.add("nvlink", f"GPU{g}", status, summary, dict(active_links=active, links=links),
                ["gpu_links", "gpu_errors"])


def strip_ansi(text):
    # Parse a copy only. Keep the driver's original output in raw/gpu_topo.
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)


def _topology(ctx):
    rc, text = ctx.cmd("gpu_topo", ["nvidia-smi", "topo", "-m"], seconds=5)
    lines = [s.split() for s in strip_ansi(text).splitlines() if s.strip()] if not rc else []
    rows = [r for r in lines[1:] if re.fullmatch("GPU[0-9]+", r[0])]
    labels = [f"GPU{i}" for i in range(4)]
    if (not lines or lines[0][:4] != labels or sorted(r[0] for r in rows) != labels
            or any(len(r) < 8 for r in rows)):
        ctx.add("fabric", "拓扑", "UNKNOWN", "缺少完整的四卡拓扑矩阵与 NUMA 归属", {}, "gpu_topo")
        return
    paths = {r[0]: r[1:5] for r in rows}
    numa = {r[0]: r[-2] for r in rows}
    if any(paths[g][i] != ("X" if g == peer else "NV18")
           for g in labels for i, peer in enumerate(labels)):
        status, note = "FAIL", "托盘内 GPU 互联与 NV18 预期不符"
    elif any(not n.isdecimal() for n in numa.values()):
        status, note = "UNKNOWN", "NUMA 归属不可读"
    elif any(numa[g] != str(i // 2) for i, g in enumerate(labels)):
        status, note = "WARN", "GPU 与 Grace NUMA 归属需复核"
    else:
        status, note = "PASS", "托盘内 12 个有向路径及 NUMA 归属符合预期"
    ctx.add("fabric", "拓扑", status, note, dict(paths=paths, numa=numa), "gpu_topo")


def _node_address(host):
    if re.fullmatch(r"[0-9.]+", host):
        try:
            ip = ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return not (ip.is_unspecified or ip.is_multicast or ip.is_reserved or ip.is_loopback)
    return (len(host) <= 253 and all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
        for label in host.split(".")))


def _imex_nodes(ctx, off):
    expected = getattr(ctx, "imex_hosts", None)
    if off or (expected and expected != ctx.hosts):
        return expected or ctx.hosts, "imex_hosts", ""
    if len(ctx.hosts) != 18:
        return ctx.hosts, "hosts.txt", ""
    # Check the local service's independent configuration. Never derive the
    # expected node list from the same status output being tested.
    rc, text = ctx.cmd("gpu_imex_nodes", ["cat", "/etc/nvidia-imex/nodes_config.cfg"], seconds=2)
    if rc:
        return ctx.hosts, "hosts.txt", "未读到 IMEX 节点文件，按 SSH 地址核对"
    hosts = [s for line in text.splitlines() if (s := line.partition("#")[0].strip())]
    if len(hosts) != 18 or len({h.lower() for h in hosts}) != 18 or not all(map(_node_address, hosts)):
        return [], "nodes_config.cfg", "IMEX 节点文件未识别出 18 个不同地址"
    return hosts, "nodes_config.cfg", ""


def _imex(ctx):
    rc, text = ctx.cmd("gpu_imex", ["nvidia-imex-ctl", "-N"], seconds=5)
    text = strip_ansi(text)
    domains = re.findall(r"(?im)^\s*Domain State\s*:\s*(\S+)", text)
    nodes = [s for s in text.splitlines() if re.match(r"^\s*Node\s+#\d+\b", s, re.I)]
    missing, down = [], []
    off = getattr(ctx, "imex_off", [])
    expected, source, address_note = _imex_nodes(ctx, off)
    ids = [int(re.match(r"^\s*Node\s+#(\d+)", line, re.I)[1]) for line in nodes]
    matches = set()
    names = [re.split(r"\bVersion\s*:", line, flags=re.I)[0] for line in nodes]
    for host in [*expected, *off]:
        pattern = r"(?<![\w.-])" + re.escape(host) + r"(?![\w.-])"
        rows = [line for line in names if re.search(pattern, line, re.I)]
        if host in off and not rows:
            continue
        if len(rows) != 1:
            missing.append(host)
        elif rows[0] in matches:
            missing.append(host)
        elif host in off:
            if re.search(r"-\s*\*?(?:DOWN|DISCONNECTED|OFFLINE)\*?(?:\s|$)", rows[0], re.I):
                matches.add(rows[0])
            else:
                missing.append(host)
        elif not re.search(r"-\s*\*?READY\*?(?:\s|$)", rows[0], re.I):
            down.append(host)
        else:
            matches.add(rows[0])
    if any(s.upper() != "UP" for s in domains) or down:
        status, note = "FAIL", "IMEX 域异常或节点未就绪"
    elif rc:
        status, note = "UNKNOWN", "IMEX 查询失败"
    elif not expected or len(domains) != 1 or missing or len(nodes) != len(matches) or len(set(ids)) != len(nodes):
        status, note = "UNKNOWN", "IMEX 域或节点清单无法核对"
    else:
        status, note = "PASS", f"IMEX 域 UP，{len(expected)} 台就绪"
    if address_note:
        note += "，" + address_note
    evidence = ["gpu_imex"]
    denied = getattr(ctx, "raw", {}).get("gpu_imex_nodes", {}).get("skip_reason") == "permission"
    if source == "nodes_config.cfg" or denied:
        evidence.append("gpu_imex_nodes")
    if denied and status != "FAIL":
        status = "UNKNOWN"
    ctx.add("fabric", "IMEX", status, note,
            dict(domains=domains, query_failed=bool(rc), node_count=len(nodes), expected=expected,
                 off=off, missing=missing, down=down, source=source), evidence)


def collect(ctx):
    for section, device, read in (("gpu", "GPU清单", _inventory), ("nvlink", "NVLink", _nvlink),
                                  ("fabric", "拓扑", _topology), ("fabric", "IMEX", _imex)):
        try:
            read(ctx)
        except Exception as exc:
            ctx.add(section, device, "UNKNOWN", f"采集或解析不完整，{type(exc).__name__}")
