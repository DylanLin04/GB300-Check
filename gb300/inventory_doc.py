"""GB300 NVL72 software and hardware inventory from recorded tray evidence."""
import csv
import html
import json
import re
from collections import defaultdict
from pathlib import Path


LEVELS = ("FAIL", "WARN", "UNKNOWN", "SKIP", "PASS")
SCOPES = {"rack": "整柜", "local": "本机", "management": "机柜管理面"}
SECTIONS = {
    "host": "主机", "cpu": "处理器", "memory": "内存", "bmc": "带外管理",
    "pci": "PCIe", "software": "软件", "gpu": "GPU", "fabric": "Fabric",
    "nvlink": "NVLink", "network": "外部网络", "disk": "NVMe", "rack": "整柜",
    "function": "功能", "management": "管理设备", "redfish": "带外 Redfish", "ping": "连通性", "baseline": "基线",
}
TRAYS = tuple(f"T{i:02d}" for i in range(1, 19))


def _csv_cell(value):
    text = "" if value is None else str(value)
    # Protect spreadsheet consumers even when a device string starts with whitespace.
    if text.lstrip(" \r\n\t\v\f\ufeff\x00").startswith(("=", "-", "+", "@", "＝", "－", "＋", "＠")):
        return "'" + text
    return text


def _md(value):
    if value is None or value == "":
        return "—"
    if isinstance(value, list):
        return "、".join(map(_md, value)) or "—"
    text = html.escape(" ".join(str(value).split()), quote=False)
    return re.sub(r"[|\\`*[\]~]", lambda m: f"&#{ord(m[0])};", text)


def _session_label(tag, rack_id):
    label = f"- **测试编号**　{_md(tag)}"
    return label + (f"　｜　**机柜编号**　{_md(rack_id)}" if rack_id else "")


def _table(lines, headers, rows):
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join("---" for _ in headers) + " |")
    for row in rows:
        lines.append("| " + " | ".join(_md(value) for value in row) + " |")
    lines.append("")


def _status(row):
    return row["status"] if row.get("status") in LEVELS else "UNKNOWN"


def _source(row):
    tray = row.get("tray", "")
    keys = row.get("evidence") or []
    if not keys or tray not in TRAYS + ("RACK",):
        return "run_data.json", ""
    return f"raw/{tray}.json", ", ".join(keys) if not isinstance(keys, str) else keys


def _model(d):
    return d.get("model") or d.get("part_number")


def _firmware(d):
    return d.get("firmware") or d.get("vbios") or d.get("bios") or d.get("revision")


def _write_csv(path, rows, addresses):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(("托盘", "主机", "类别", "部件", "状态", "厂商", "型号", "序列号", "UUID",
                         "固件或 VBIOS", "驱动", "软件版本", "PCI 地址", "接口", "角色",
                         "摘要", "证据文件", "证据键", "详细数据 JSON"))
        for index, r in enumerate(rows):
            d = r.get("details") or {}
            tray = r.get("tray")
            payload = json.dumps(d, ensure_ascii=False, separators=(",", ":"))
            # Keep large nested captures intact in the source, with a JSON Pointer in CSV.
            if len(payload.encode("utf-16-le")) > 32767 * 2:
                payload = json.dumps({"$ref": f"run_data.json#/rows/{index}/details"})
            cells = (tray, addresses.get(tray) or d.get("host"), r.get("section"), r.get("device"), _status(r),
                     d.get("vendor") or d.get("manufacturer"), _model(d), d.get("serial"), d.get("uuid"),
                     _firmware(d), d.get("driver"), d.get("version"),
                     d.get("bdf") or d.get("pci"), d.get("interface"), d.get("role"), r.get("summary"),
                     *_source(r), payload)
            writer.writerow([_csv_cell(v) for v in cells])


def _assets(rows):
    for r in rows:
        d = r.get("details") or {}
        sec = r["section"]
        if sec in ("software", "function", "ping", "baseline"):
            continue
        model = _model(d)
        serial = d.get("serial") or d.get("uuid")
        firmware = _firmware(d) or d.get("version")
        if model or serial or firmware:
            yield (r["tray"], SECTIONS.get(sec, sec), r["device"], model, serial, firmware, _status(r))


def _asset_tables(lines, rows):
    grouped = defaultdict(list)
    for asset in _assets(rows):
        grouped[asset[0]].append(asset[1:])
    if not grouped:
        lines += ["## 逐设备清单", "", "本次未取得可列入清单的设备标识或版本。请在清册 CSV 中核对未采集的原因。", ""]
        return
    lines += ["## 逐设备清单", "",
              "按托盘编号展开查看。机柜级设备有记录时单列在 RACK。序列号缺失时显示 UUID，型号缺失时显示部件号。"
              "同一设备可能有多条记录，核对数量时请按设备标识去重。", ""]
    for tray, entries in sorted(grouped.items()):
        lines += [f"<details><summary>{_md(tray)} · {len(entries)} 条资产记录</summary>", ""]
        _table(lines, ("类别", "部件", "型号", "序列号或 UUID", "固件或版本", "状态"), entries)
        lines += ["</details>", ""]


def _models(rows):
    variants = defaultdict(set)
    for r in rows:
        sec, dev, tray = r["section"], r["device"], r["tray"]
        d = r.get("details") or {}
        model = _model(d)
        fw = _firmware(d) or d.get("version")
        if sec == "software" and dev == "packages":
            for name, version in (d.get("packages") or {}).items():
                if re.match(r"^(libnccl2|nvidia-(driver|imex)|cuda-toolkit-|doca-host|mlnx-ofed|rdma-core|"
                            r"ibverbs-providers|libibverbs|librdmacm|python3-pyverbs|libpython3\.12t64)", name):
                    variants["软件包", name, str(version)].add(tray)
        if sec == "gpu" and (model or d.get("vbios") or d.get("driver")):
            fw = f"VBIOS {d.get('vbios') or '—'} / 驱动 {d.get('driver') or '—'}"
        if sec == "software" and dev == "OS":
            fw = d.get("kernel")
        if model or fw:
            label = SECTIONS.get(sec, sec)
            if sec in ("host", "software", "management", "rack"):
                label += " " + (re.sub(r"\d{2}(?=/|$)|(?<=fru)\d+$", "", dev) if sec == "management" else dev)
            position = dev if tray == "RACK" else tray
            variants[label, str(model or "—"), str(fw or "—")].add(position)
    for key, seen in sorted(variants.items()):
        yield (*key, "T01–T18" if seen == set(TRAYS) else "、".join(sorted(seen)))


def _versions(trays, cards):
    """Measure agreement only when each expected position has a value."""
    versions = {}
    for field, title, source, expected in (
        ("os", "操作系统", trays, 18), ("kernel", "Linux 内核", trays, 18),
        ("page_size", "内核页大小（字节）", trays, 18), ("bios_version", "BIOS", trays, 18),
        ("bmc_firmware", "BMC", trays, 18), ("doca_ofed_version", "DOCA / OFED", trays, 18),
        ("model", "GPU 型号", cards, 72), ("driver", "NVIDIA 驱动", cards, 72),
        ("vbios", "GPU VBIOS", cards, 72), ("cuda_driver_max", "驱动支持的 CUDA 上限", cards, 72),
    ):
        known = [r for r in source if r.get(field) not in (None, "")]
        values = sorted({str(r[field]) for r in known})
        complete = len(source) == len(known) == expected
        if source is cards:
            complete &= {(r["tray"], r["device"]) for r in cards} == {
                (tray, f"GPU{i}") for tray in TRAYS for i in range(4)}
            complete &= len({r["uuid"] for r in cards if r.get("uuid")}) == expected
        key = {"model": "gpu_model", "driver": "driver_version", "vbios": "vbios_version"}.get(field, field)
        versions[key] = dict(label=title, values=values, observed=len(known), expected=expected,
                             consistent=complete and len(values) == 1)
    return versions


def _dossier(session_id, doc, addresses):
    rows = doc.get("rows") or []
    indexed = {(r["tray"], r["section"], r["device"]): r.get("details") or {} for r in rows}
    positions = set(addresses) | {r["tray"] for r in rows if r["tray"] in TRAYS}
    if doc.get("scope") == "rack":
        positions.update(TRAYS)
    trays, gpus, nics, nvmes = [], [], [], []
    for tray in sorted(positions):
        system = indexed.get((tray, "host", "system"), {})
        os = indexed.get((tray, "software", "OS"), {})
        cpu = indexed.get((tray, "cpu", "Grace"), {})
        trays.append(dict(
            tray=tray, host=addresses.get(tray), online=bool(indexed.get((tray, "host", "boot_id"), {}).get("boot")),
            product_name=system.get("model"), product_serial=system.get("serial"),
            board_name=indexed.get((tray, "host", "board"), {}).get("model"),
            bios_version=system.get("firmware"), bios_date=system.get("bios_date"),
            bmc_firmware=indexed.get((tray, "bmc", "controller"), {}).get("firmware"),
            os=os.get("model"), kernel=os.get("kernel"), page_size=os.get("page_size"),
            cpu_model=cpu.get("model"), cpu_sockets=cpu.get("sockets"), cpu_cores=cpu.get("cores"),
            mem_gib=indexed.get((tray, "memory", "RAM"), {}).get("memory_gib"),
            doca_ofed_version=indexed.get((tray, "software", "ofed"), {}).get("version"),
            packages=indexed.get((tray, "software", "packages"), {}).get("packages", {}),
            imex_service=indexed.get((tray, "software", "nvidia-imex"), {}).get("state"),
            persistenced_service=indexed.get((tray, "software", "nvidia-persistenced"), {}).get("state"),
        ))
    for row in rows:
        tray, sec, dev = row["tray"], row["section"], row["device"]
        item = dict(row.get("details") or {}, tray=tray, device=dev, check_status=_status(row))
        if sec == "gpu" and re.fullmatch(r"GPU[0-9]+", dev):
            fabric = indexed.get((tray, "fabric", dev), {})
            item.update(gpu_index=int(dev[3:]), fabric=fabric.get("state"), cluster_uuid=fabric.get("cluster_uuid"),
                        active_nvlinks=indexed.get((tray, "nvlink", dev), {}).get("active_links"))
            gpus.append(item)
        elif sec == "disk" and re.fullmatch(r"nvme[0-9]+", dev):
            nvmes.append(item)
        elif sec == "network" and re.fullmatch(r"mlx5_[0-9]+:[0-9]+", dev):
            nics.append(item)
    return dict(session_id=session_id, scope=doc.get("scope"), rack_id=doc.get("rack_id"),
                generated_at=doc.get("finished") or doc.get("started"), expected_trays=18,
                online_trays=sum(t["online"] for t in trays),
                total_gpus_detected=len({g["uuid"] for g in gpus if g.get("uuid")}),
                total_nics_detected=len({n["serial"] for n in nics if n.get("serial")}),
                total_nvmes_detected=len({d["serial"] for d in nvmes if d.get("serial")}),
                trays=trays, gpus=gpus, nics=nics, nvmes=nvmes, version_consistency=_versions(trays, gpus),
                rack_devices=[r for r in rows if r["section"] in ("management", "redfish", "bmc")],
                assets=[r for r in rows if r["section"] in ("host", "cpu", "memory", "software")])


def build_inventory_dossier(folder, doc, names, addresses):
    """Build tray, GPU, NIC and disk tables without re-querying the rack."""
    folder = Path(folder)
    data = _dossier(folder.name.removeprefix("session_"), doc, addresses)
    rows = doc.get("rows") or []
    md = ["# NVIDIA GB300 NVL72 整柜软硬件型号、序列号与版本清册", "",
          _session_label(data["session_id"], data.get("rack_id")),
          f"- **检查范围**　{SCOPES.get(data['scope'], '未知')}　｜　**会话目录**　{_md(folder.name)}", ""]
    if data["scope"] == "management":
        md += ["**本次只查管理面。** 请先看下方的型号与版本分布，再到文末的逐设备清单核对序列号。"
               "本次未登录计算托盘。主机侧显示 0/18 或 0/72 时，不能据此判定设备离线或缺失。", ""]
    else:
        md += [f"**主机侧清点结果**　已取得 {data['online_trays']}/18 台托盘的启动标识。"
               f"按 UUID 识别 {data['total_gpus_detected']} 张 GPU，按序列号识别 {data['total_nics_detected']} 张网卡、"
               f"{data['total_nvmes_detected']} 块 NVMe。逐件记录见文末。", ""]
    md += ["“—”表示未取得该字段，不能按零处理。用表格软件打开配套 CSV 时，请把序列号列设为文本，保留开头的 0。", "",
           "## 一、整柜软件、驱动与固件实测版本", "",
           "先看“已知 / 目标”，再看“跨托盘一致性”。主机项按 18 台核对，GPU 项按 72 张核对。"
           "发现多个版本时，按下表的位置逐台核实。版本一致仅表示这些位置的实测值相同。", ""]
    _table(md, ("软件或固件", "实测型号或版本", "已知 / 目标", "跨托盘一致性"),
           ((v["label"], "、".join(v["values"]), f"{v['observed']} / {v['expected']}",
             "一致" if v["consistent"] else "不一致" if len(v["values"]) > 1 else "证据不足")
            for v in data["version_consistency"].values()))
    md += ["### 型号与版本分布", ""]
    models = list(_models(rows))
    if models:
        md += ["相同型号和版本合并为一行。T01–T18 表示每台托盘都有相应记录。"
               "驱动支持的 CUDA 上限只说明驱动兼容范围，已采集的软件包版本请查配套清册的 JSON 或 CSV。", ""]
        _table(md, ("类别", "型号或部件号", "版本或固件", "位置"), models)
    else:
        md += ["未取得可汇总的型号或版本。请在补测清单中查看对应托盘和原因。", ""]
    for title, source, columns, fields in (
        ("二、计算托盘主机、CPU 与内存硬件明细", "trays",
         "托盘 主机地址 整机型号 主板型号 主机序列号 BIOS BMC固件 CPU型号 插槽数 核数 可见内存（GiB） 页大小（B） IMEX Persistenced",
         "tray host product_name board_name product_serial bios_version bmc_firmware cpu_model cpu_sockets "
         "cpu_cores mem_gib page_size imex_service persistenced_service"),
        ("三、GPU 逐卡硬件型号、UUID、序列号与 NVLink 5 清册", "gpus",
         "托盘 GPU 型号 UUID 序列号 驱动 VBIOS 可见显存（MiB） 功率上限（W） 就绪端点数 Fabric 注册域",
         "tray device model uuid serial driver vbios memory_mib power_limit_w active_nvlinks fabric cluster_uuid"),
        ("四、外部网卡（ConnectX-8 / BlueField-3）硬件与固件清册", "nics",
         "托盘 RDMA端口 接口名 IPv4/前缀 PCIe地址 型号 序列号 固件 PSID 链路类型 链路状态 速率（Gb/s） FEC计数状态",
         "tray device interface ipv4_cidrs pci model serial firmware board_id link_layer state rate_gbps fec_status"),
        ("五、本地 NVMe 存储型号、序列号与固件清册", "nvmes",
         "托盘 控制器 命名空间 用途 型号 序列号 固件 容量（TB） 协商速率（GT/s） 通道数",
         "tray device namespace role model serial firmware capacity_tb pcie_gts pcie_lanes"),
    ):
        md += ["## " + title, ""]
        if data[source]:
            _table(md, columns.split(), ([item.get(k) for k in fields.split()] for item in data[source]))
        else:
            md += ["本次未取得该类主机记录。", ""]
    _asset_tables(md, rows)
    (folder / names[0]).write_text("\n".join(md), encoding="utf-8")
    (folder / names[1]).write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                                  encoding="utf-8")
    _write_csv(folder / names[2], rows, addresses)
