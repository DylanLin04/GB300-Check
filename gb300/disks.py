"""Single-snapshot NVMe, CX-8 and BlueField-3 checks.

Counters are cumulative. A single reading cannot establish a change.
"""
import ipaddress
import json
import re
from collections import Counter
from pathlib import Path


def _number(raw):
    text = str(raw).strip()
    if re.fullmatch(r"[0-9]{1,40}", text):
        return int(text)
    if re.fullmatch(r"0[xX][a-fA-F0-9]{1,32}", text):
        return int(text, 16)
    return None


def _json(ctx, key, argv):
    rc, raw = ctx.cmd(key, argv, seconds=4)
    if not rc:
        try:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
    return {}


def _get(ctx, path):
    value = ctx.read(path).strip()
    return "" if value.lower() in {"unknown", "n/a", "none", "(null)"} else value


def _record(ctx, section, device, title, details, evidence, failed, unknown, warnings=()):
    status = "FAIL" if failed else "UNKNOWN" if unknown else "WARN" if warnings else "PASS"
    notes = list(failed) + list(warnings)
    if unknown:
        notes.append("缺少或无法核实 " + "、".join(unknown))
    ctx.add(section, device, status, "；".join([title, *notes]), details, evidence)


def _pcie(ctx, path):
    speed = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*GT/s\b", _get(ctx, path + "/current_link_speed"))
    width = _number(_get(ctx, path + "/current_link_width"))
    return {"pcie_gts": float(speed[1]) if speed else None, "pcie_lanes": width}


def _namespaces(ctx):
    # Match Linux namespaces to physical controllers by serial, never by
    # assuming nvme0 is the system drive or that enumeration order is stable.
    rc, root = ctx.cmd("io_root", ["findmnt", "-nro", "MAJ:MIN", "-T", "/"], seconds=3)
    root = root.strip() if not rc and re.fullmatch(r"\d+:\d+", root.strip()) else None
    doc = _json(ctx, "io_blocks", ["lsblk", "-bJ", "--tree=KNAME", "-o",
                                   "KNAME,TYPE,SIZE,SERIAL,MAJ:MIN"])

    def contains_root(row):
        if not root or not isinstance(row, dict):
            return False
        children = row.get("children")
        return (row.get("maj:min") == root or
                isinstance(children, list) and any(contains_root(c) for c in children))

    disks = {}
    if not isinstance(doc.get("blockdevices"), list):
        return disks
    for row in doc["blockdevices"]:
        if not isinstance(row, dict):
            continue
        name = str(row.get("kname") or "")
        if row.get("type") == "disk" and re.fullmatch(r"nvme\d+n\d+", name):
            serial = str(row.get("serial") or "").strip()
            if not serial:
                serial = _get(ctx, "/sys/class/block/" + name + "/device/serial")
            disks[name] = (serial, _number(row.get("size")), contains_root(row))
    return disks


def _storage(ctx):
    rc, text = ctx.cmd("io_nvme", ["ls", "-1", "/sys/class/nvme"], seconds=3)
    controllers = sorted(set(re.findall(r"(?m)^nvme[0-9]+$", text))) if not rc else []
    disks = _namespaces(ctx)
    roots = [name for name, (_, _, is_root) in disks.items() if is_root]
    serials = {dev: _get(ctx, "/sys/class/nvme/" + dev + "/serial") for dev in controllers}
    duplicate = {k for k, n in Counter(serials.values()).items() if k and n > 1}
    base_logs = ["io_nvme", "io_blocks", "io_root"]
    failed, unknown = [], []
    if rc:
        unknown.append("控制器目录")
    elif len(controllers) != 3:
        failed.append("要求三块物理盘")
    if duplicate:
        failed.append("控制器序列号重复")
    if len(disks) != 3 or not all(serials.values()) or set(serials.values()) != {d[0] for d in disks.values()}:
        unknown.append("三个命名空间与控制器的唯一对应关系")
    if len(roots) != 1:
        unknown.append("系统盘归属")
    _record(ctx, "disk", "inventory", f"NVMe 控制器 {len(controllers)}/3，系统盘应为 1.92 TB",
            {"controllers": controllers, "namespaces": sorted(disks), "root": roots},
            base_logs, failed, unknown)
    for dev in controllers:
        base = "/sys/class/nvme/" + dev
        serial = serials[dev]
        entries = [name for name, d in disks.items() if serial and serial == d[0]]
        ns = entries[0] if len(entries) == 1 and serial not in duplicate else ""
        size = disks[ns][1] if ns else None
        tb = round(size / 1e12, 6) if size is not None else None
        role = ("system" if ns in roots else "data") if ns and len(roots) == 1 else ""
        smart_key = "io_smart_" + dev
        smart = _json(ctx, smart_key, ["nvme", "smart-log", "/dev/" + dev, "-o", "json"])
        meta = dict(model=_get(ctx, base + "/model"), serial=serial,
                    firmware=_get(ctx, base + "/firmware_rev"), state=_get(ctx, base + "/state"),
                    pci=_get(ctx, base + "/address"), namespace=ns, role=role,
                    capacity_tb=tb, **_pcie(ctx, base + "/device"))
        for key in ("critical_warning", "media_errors", "percent_used", "power_on_hours",
                    "unsafe_shutdowns", "num_err_log_entries", "temperature"):
            meta[key] = _number(smart.get(key))
        failed = []
        unknown = [key for key in ("model", "serial", "firmware", "state", "pci", "namespace",
                                   "role", "capacity_tb", "pcie_gts", "pcie_lanes",
                                   "critical_warning", "media_errors") if meta[key] in (None, "")]
        if serial in duplicate:
            failed.append("序列号重复")
        if meta["state"] and meta["state"] != "live":
            failed.append("控制器 " + meta["state"])
        for key, expected in (("pcie_gts", 32), ("pcie_lanes", 4),
                              ("critical_warning", 0), ("media_errors", 0)):
            if meta[key] is not None and meta[key] != expected:
                failed.append(f"{key}={meta[key]}，预期 {expected}")
        if role and tb is not None:
            expected = 1.92 if role == "system" else 3.84
            if abs(tb - expected) > 0.02:
                failed.append(f"容量与 {role} {expected} TB 不符")
        label = f"{meta['model'] or dev} {tb if tb is not None else '?'} TB {role}"
        _record(ctx, "disk", dev, label, meta, base_logs + [smart_key], failed, unknown)


def _pci_identity(ctx, path):
    bdf = r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]"

    def identity(device):
        fields = dict(line.split("=", 1) for line in _get(ctx, device + "/uevent").splitlines() if "=" in line)
        return fields.get("PCI_SLOT_NAME", "").lower(), fields.get("PCI_ID", "").lower()

    addr, pci_id = identity(path)
    if re.fullmatch(bdf, addr):
        return addr, pci_id
    # Some kernels link to an auxiliary mlx5 device. Only use its direct
    # PCI parent, never the upstream bridge or an unchecked path with "..".
    try:
        child = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        return "", ""
    parent = child.parent.name.lower()
    if (not child.is_relative_to("/sys/devices") or re.fullmatch(bdf, child.name.lower())
            or not re.fullmatch(bdf, parent)):
        return "", ""
    addr, pci_id = identity("/sys/bus/pci/devices/" + parent)
    return (addr, pci_id) if addr == parent else ("", "")


def _role(text):
    if re.search(r"ConnectX-8\b|15b3:1023\b", text, re.I):
        return "cx8"
    if re.search(r"BlueField-3\b|15b3:a2dc\b", text, re.I):
        return "bf3"
    return ""


def port_rules(rules, tray):
    """Validate site policy; tray-specific settings replace the same wildcard selector."""
    if not isinstance(rules, list):
        raise ValueError("port_rules 应为网口配置列表")
    seen, selected = set(), {}
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) - {"tray", "role", "device", "rate_gbps", "standby"}:
            raise ValueError("port_rules 包含无法识别的字段")
        slot, role, device = rule.get("tray", "*"), rule.get("role"), rule.get("device", "")
        if (not isinstance(slot, str) or not re.fullmatch(r"\*|T(?:0[1-9]|1[0-8])", slot)
                or role not in ("cx8", "bf3") or ("device" in rule and
                (not isinstance(device, str) or not re.fullmatch(r"mlx5_[0-9]+:[1-9][0-9]*", device)))):
            raise ValueError("port_rules 请核对托盘编号、网卡类型和端口编号")
        if "standby" in rule:
            if not device or rule["standby"] is not True or "rate_gbps" in rule:
                raise ValueError("备用口须指定 device 并填 standby 为 true，不填速率")
        elif type(rule.get("rate_gbps")) is not int or not 1 <= rule["rate_gbps"] <= 800:
            raise ValueError("port_rules 的 rate_gbps 应为 1 至 800 之间的整数")
        selector = device or role
        if (slot, selector) in seen:
            raise ValueError("port_rules 中的网口或类型设置重复")
        seen.add((slot, selector))
        if slot == tray or (slot == "*" and selector not in selected):
            selected[selector] = rule
    return list(selected.values())


def _ethernet_fec(ctx, dev, port, iface, logs):
    # A DPU can expose a host PF without access to the physical FEC counters.
    status = "unavailable"
    for tag, options, pattern in (
            ("stat", ["-S"], r"(?:rx_uncorrectable_blocks_phy|rx_fec_uncorrectable_blocks)"),
            ("fec", ["-I", "--show-fec"], r"uncorrectable[ _]blocks")):
        key = f"io_{tag}_{dev}_{port}"
        rc, raw = ctx.cmd(key, ["ethtool", *options, iface], seconds=3)
        logs.append(key)
        fec = re.search(r"(?im)^\s*" + pattern + r":\s*([0-9]+)\s*$", raw)
        if not rc and fec and _number(fec[1]) is not None:
            return _number(fec[1]), "observed"
        reason = getattr(ctx, "raw", {}).get(key, {}).get("skip_reason")
        if rc and reason == "permission":
            status = "permission"
        elif rc and reason != "unsupported" and status != "permission":
            # Missing ethtool, timeouts and ambiguous I/O errors do not prove
            # a restricted host PF. Keep the error unless the fallback works.
            status = "error"
    return None, status


def _ipv4(ctx):
    """Use only unambiguous, usable addresses. Never probe a subnet for peers."""
    rc, raw = ctx.cmd("io_ipv4", ["ip", "-j", "-4", "addr", "show", "scope", "global"], seconds=3)
    if rc:
        return {}, getattr(ctx, "raw", {}).get("io_ipv4", {}).get("skip_note") or "无法查询 IPv4 地址"
    try:
        rows = json.loads(raw)
    except (ValueError, RecursionError):
        rows = None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return {}, "无法解析 IPv4 地址"
    all_ips = Counter()
    by_name = {}
    for row in rows:
        name = row.get("ifname")
        if not isinstance(name, str) or not isinstance(row.get("addr_info"), list):
            continue
        group = by_name.setdefault(name, [])
        flags = row.get("flags")
        for addr in row["addr_info"]:
            if not isinstance(addr, dict) or addr.get("family") != "inet":
                continue
            local, prefix = addr.get("local"), addr.get("prefixlen")
            if not isinstance(local, str) or type(prefix) is not int or not 0 <= prefix <= 32:
                continue
            try:
                ip = ipaddress.IPv4Interface(f"{local}/{prefix}")
            except ValueError:
                continue
            all_ips[ip.ip] += 1
            if (not isinstance(flags, list) or "UP" not in flags or addr.get("scope") != "global"
                    or any(addr.get(k) for k in ("tentative", "deprecated", "dadfailed", "peer"))
                    or addr.get("valid_life_time") == 0 or prefix in (0, 32)
                    or ip.ip.is_unspecified or ip.ip.is_loopback or ip.ip.is_link_local
                    or ip.ip.is_multicast or ip.ip.is_reserved):
                continue
            if prefix < 31 and ip.ip in (ip.network.network_address, ip.network.broadcast_address):
                continue
            group.append(ip)
    return {name: [str(group[0])] for name, group in by_name.items()
            if len(group) == 1 and all_ips[group[0].ip] == 1}, ""


def _port(ctx, dev, port, pci_models, serials, links, logs, addresses, address_error):
    base = "/sys/class/infiniband/" + dev
    path, name = f"{base}/ports/{port}", f"{dev}:{port}"
    pci, pci_id = _pci_identity(ctx, base + "/device")
    model = pci_models.get(pci, "")
    role = _role(pci_id + " " + model)
    rules = {rule.get("device", rule["role"]): rule for rule in getattr(ctx, "port_rules", [])}
    rule = rules.get(name, rules.get(role, {}))
    if rule.get("role") != role:
        rule = {}  # An incorrect role must not turn a live link into a standby.
    standby = rule.get("standby", False)
    expected = rule.get("rate_gbps")
    nominal = {"cx8": 800, "bf3": 200}.get(role)
    iface = links.get((dev, port), "")
    iface_pci = _pci_identity(ctx, "/sys/class/net/" + iface + "/device")[0] if iface else ""
    rate = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*Gb/sec\b", _get(ctx, path + "/rate"), re.I)
    state = _get(ctx, path + "/state")
    layer = _get(ctx, path + "/link_layer")
    ib = layer.lower() == "infiniband"
    meta = dict(model=model, role=role, pci=pci, pci_id=pci_id, serial=serials.get(pci, ""),
                firmware=_get(ctx, base + "/fw_ver"), board_id=_get(ctx, base + "/board_id"),
                node_guid=_get(ctx, base + "/node_guid"), interface=iface, interface_pci=iface_pci,
                numa_node=_get(ctx, base + "/device/numa_node"), state=state,
                physical_state=_get(ctx, path + "/phys_state"), link_layer=layer, rdma_port=name,
                standby=standby, expected_rate_gbps=expected,
                rate_gbps=float(rate[1]) if rate else None, **_pcie(ctx, base + "/device"))
    counts = {key: _number(_get(ctx, path + "/counters/" + key)) for key in
              ("link_downed", "port_rcv_errors", "port_xmit_discards", "symbol_error")}
    counts["fec_uncorrectable"] = None
    meta["fec_status"] = "not_applicable" if ib or standby else "unavailable"
    if iface and not ib and not standby:
        if counts["link_downed"] is None:
            counts["link_downed"] = _number(_get(ctx, "/sys/class/net/" + iface + "/carrier_down_count"))
        counts["fec_uncorrectable"], meta["fec_status"] = _ethernet_fec(ctx, dev, port, iface, logs)
    meta["counters"] = counts
    required = ["model", "role", "pci", "firmware", "state", "physical_state"]
    if not standby:
        required.append("rate_gbps")
        if not ib:
            required.extend(("interface", "interface_pci"))
    failed, warnings = [], []
    unknown = [k for k in required if meta[k] in ("", None)]
    if not ib and layer.lower() != "ethernet":
        unknown.append("链路类型")
    if pci and iface_pci and pci != iface_pci:
        failed.append("网口与 RDMA 的 PCI 地址不符")
    physical = meta["physical_state"]
    if standby:
        warnings.append("现场指定备用口，未验证链路通断和速率")
    active = bool(re.fullmatch(r"4:\s*ACTIVE", state, re.I))
    up = bool(re.fullmatch(r"5:\s*Link[_ ]?Up", physical, re.I))
    if state and not active:
        if (not rule or standby) and re.fullmatch(r"1:\s*DOWN", state, re.I):
            if not standby:
                unknown.append("端口 DOWN，未确认接线或链路通断")
        else:
            failed.append("RDMA " + state)
    if physical and not up:
        if (not rule or standby) and re.fullmatch(r"1:\s*Sleep|2:\s*Polling|3:\s*Disabled", physical, re.I):
            if not standby:
                unknown.append("物理链路未就绪 " + physical)
        else:
            failed.append("物理链路 " + physical)
    meta["ipv4_cidrs"] = []
    if active and up and not standby and pci and iface_pci == pci and iface:
        meta["ipv4_cidrs"] = addresses.get(iface, [])
        if not meta["ipv4_cidrs"]:
            meta["ipv4_note"] = address_error or "接口没有唯一可用的 IPv4 地址"
        if not address_error:
            logs.append("io_ipv4")
    if expected and rate and meta["rate_gbps"] != expected:
        failed.append(f"协商速率应为 {expected} Gb/s")
    elif not rule and nominal and rate and meta["rate_gbps"] != nominal:
        if not 0 < meta["rate_gbps"] < nominal:
            unknown.append("端口报告速率超出规格")
        else:
            warnings.append(f"低于标称 {nominal} Gb/s，请核对接线和协商速率")
    if not standby:
        for key in ("link_downed", "port_rcv_errors", "port_xmit_discards"):
            if counts[key] is None:
                unknown.append(key)
        if not ib and counts["fec_uncorrectable"] is None:
            if role == "bf3" and meta["fec_status"] == "unavailable":
                warnings.append("主机侧未提供 BF3 物理口 FEC 计数，需从 DPU 核对")
            else:
                unknown.append("fec_uncorrectable")
    history = [f"{key}={value}" for key, value in counts.items() if value]
    if history:
        warnings.append("累计计数需复核 " + "，".join(history))
    if not meta["serial"]:
        unknown.append("网卡序列号")
    title = f"{model or pci_id or dev} {layer} {iface or name} {rate[1] if rate else '?'} Gb/s"
    _record(ctx, "network", name, title, meta, logs, failed, unknown, warnings)
    return meta


def _network(ctx):
    logs = ["io_pci", "io_rdma", "io_devlink", "io_hca"]
    rc, raw = ctx.cmd("io_pci", ["lspci", "-Dnn"], seconds=4)
    pci_models = {}
    if not rc:
        for line in raw.splitlines():
            address, _, name = line.partition(" ")
            if re.search(r"\[02[0-9a-fA-F]{2}\]", name):
                pci_models[address.lower()] = name.split(": ", 1)[-1]
    rc, raw = ctx.cmd("io_rdma", ["rdma", "link", "show"], seconds=4)
    links = {}
    if not rc:
        for line in raw.splitlines():
            match = re.match(r"^link\s+(mlx5_\d+)/(\d+)\s+.*?\bnetdev\s+([a-zA-Z0-9_][a-zA-Z0-9_.-]*)(?:\s|$)", line)
            if match:
                pair = (match[1], match[2])
                links[pair] = match[3] if pair not in links else ""
    addresses, address_error = _ipv4(ctx)
    for iface, count in Counter(links.values()).items():
        if count > 1:
            addresses.pop(iface, None)
    rc, raw = ctx.cmd("io_devlink", ["devlink", "dev", "info"], seconds=4)
    serials = {}
    if not rc:
        for block in re.split(r"(?m)(?=^[^\s])", raw):
            left = re.match(r"pci/([0-9a-fA-F:.]+):\s", block)
            serial = re.search(r"(?m)^\s*serial_number\s+(\S+)", block)
            if left and serial:
                if serial[1].lower() not in ("none", "unknown", "n/a"):
                    serials[left[1].lower()] = serial[1]
    rc, raw = ctx.cmd("io_hca", ["ls", "-1", "/sys/class/infiniband"], seconds=3)
    devices = sorted(set(re.findall(r"(?m)^mlx5_\d+$", raw))) if not rc else []
    ports, failed, unknown = [], [], []
    if rc:
        unknown.append("RDMA 设备目录")
    for dev in devices:
        key = "io_ports_" + dev
        code, text = ctx.cmd(key, ["ls", "-1", "/sys/class/infiniband/" + dev + "/ports"], seconds=3)
        indices = set(re.findall(r"(?m)^[1-9]\d*$", text)) if not code else set()
        if not indices:
            unknown.append(dev + " 端口清单")
        for port in sorted(indices):
            ports.append(_port(ctx, dev, port, pci_models, serials, links, logs + [key],
                               addresses, address_error))
    roles = Counter(p["role"] for p in ports)
    present = {p["pci"] for p in ports}
    for addr, model in pci_models.items():
        if _role(model) and addr not in present:
            unknown.append(addr + " 缺少 RDMA 对应端口")
            ctx.add("network", addr, "UNKNOWN", "PCI 网卡未映射到 RDMA 端口",
                    {"model": model, "pci": addr, "serial": serials.get(addr, "")}, logs)
    cx = {p["pci"] for p in ports if p["role"] == "cx8" and p["pci"]}
    interfaces = [p["interface"] for p in ports if p["interface"] and p["role"]]
    if len(set(interfaces)) != len(interfaces):
        failed.append("不同端口绑定相同接口")
    cx_serials = [p["serial"] for p in ports if p["role"] == "cx8" and p["serial"]]
    if len(set(cx_serials)) != len(cx_serials):
        failed.append("CX-8 物理序列号重复")
    bf_serials = {p["serial"] for p in ports if p["role"] == "bf3" and p["serial"]}
    if len(bf_serials) > 1:
        unknown.append("BF3 双端口是否归属于同一张 DPU")
    if len(cx) != 4 or roles["cx8"] != 4 or roles["bf3"] != 2:
        if not unknown and not roles[""]:
            failed.append("要求四个独立 CX-8 设备和两个 BF3 端口")
        else:
            unknown.append("网卡与端口覆盖")
    required_bindings = [p for p in ports if not p["standby"] and p["link_layer"].lower() != "infiniband"
                         and not re.fullmatch(r"1:\s*DOWN", p["state"], re.I)]
    if roles[""] or any(not p["interface"] for p in required_bindings):
        unknown.append("网卡类型及在用以太网口绑定")
    by_port = {p["rdma_port"]: p for p in ports}
    for rule in getattr(ctx, "port_rules", []):
        name = rule.get("device")
        if name:
            if name not in by_port or not by_port[name]["role"]:
                unknown.append(name + " 现场配置对应的端口")
            elif by_port[name]["role"] != rule["role"]:
                failed.append(name + " 网卡类型与现场配置不符")
    _record(ctx, "network", "inventory", f"CX-8 设备 {len(cx)}/4，BF3 端口 {roles['bf3']}/2",
            {"cx8_devices": sorted(cx), "bf3_ports": roles["bf3"], "interfaces": interfaces,
             "rdma_ports": sorted(by_port), "standby": [p["rdma_port"] for p in ports if p["standby"]]},
            logs, failed, unknown)


def collect(ctx):
    for section, read in (("disk", _storage), ("network", _network)):
        try:
            read(ctx)
        except Exception as exc:
            ctx.add(section, "collector", "UNKNOWN", f"采集或解析不完整，{type(exc).__name__}", {}, [])
