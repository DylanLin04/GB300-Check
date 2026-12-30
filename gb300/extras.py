"""Read-only inventory of processors, memory, PCIe devices, firmware and software."""
import errno
import re
from pathlib import Path


def _fields(text, sep=":"):
    fields = {}
    for line in text.splitlines():
        key, delim, val = line.partition(sep)
        if delim:
            fields.setdefault(key.strip(), val.strip().strip('"'))
    return fields


def _valid(value):
    return value.strip().lower() not in (
        "", "n/a", "unknown", "none", "not specified", "to be filled by o.e.m.",
        "default string", "system serial number", "not available", "not provided",
    )


def _sysfs(directory, pattern):
    try:
        return sorted(Path(directory).glob(pattern))
    except OSError:
        return []


def _num(text):
    return int(text) if re.fullmatch(r"[0-9]{1,18}", text) else None


def _mem_gib(text):
    match = re.search(r"\bMemTotal:\s+(\d{1,15})\s+kB\b", text)
    return int(match[1]) / 2**20 if match else None


def _record_cpu(ctx):
    rc, raw = ctx.cmd("host_lscpu", ["lscpu"])
    f = _fields(raw)
    model = f.get("Model name") or f.get("BIOS Model name", "")
    arch = f.get("Architecture", "")
    expected = {"Socket(s)": 2, "Core(s) per socket": 72, "Thread(s) per core": 1, "CPU(s)": 144}
    values = {k: _num(f.get(k, "")) for k in expected}
    bad = [k for k, v in values.items() if v is not None and v != expected[k]]
    if arch and arch != "aarch64":
        bad.append("Architecture")
    if _valid(model) and not re.search(r"\b(Grace|Neoverse[- ]?V2)\b", model, re.I):
        bad.append("Model name")
    status = "FAIL" if bad else "UNKNOWN" if rc or not _valid(model) or not arch or None in values.values() else "PASS"
    cores = values["CPU(s)"]
    ctx.add("cpu", "Grace", status, f"{model or '型号未知'} · {arch or '架构未知'} · {cores if cores is not None else '未知'} 核"
            + ("，与基线不符 " + ", ".join(bad) if bad else ""),
            dict(model=model, architecture=arch, sockets=values["Socket(s)"], cores=values["CPU(s)"],
                 cores_per_socket=values["Core(s) per socket"], threads_per_core=values["Thread(s) per core"]),
            "host_lscpu")

    rc, raw = ctx.cmd("host_cores", ["lscpu", "--all", "--parse=CPU,CORE,SOCKET,NODE,ONLINE"])
    rows = []
    malformed = False
    for line in raw.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        cols = [s.strip() for s in line.split(",")]
        if len(cols) != 5 or any(_num(c) is None for c in cols[:4]) or cols[4] not in ("Y", "N"):
            malformed = True
            continue
        rows.append((*map(int, cols[:4]), cols[4]))
    ids = [r[0] for r in rows]
    offline = [r[0] for r in rows if r[4] == "N"]
    sockets = {r[2] for r in rows}
    nodes = {r[3] for r in rows}
    complete = (len(ids) == 144 and set(ids) == set(range(144)) and
                len({(r[2], r[1]) for r in rows}) == 144 and len(sockets) == 2 and nodes == {0, 1})
    status = "FAIL" if offline else "UNKNOWN" if rc or malformed or not rows else "PASS" if complete else "FAIL"
    ctx.add("cpu", "online", status, f"在线 {len(ids)-len(offline)}/144，离线核 {offline}，按核号核对",
            dict(online_ids=[r[0] for r in rows if r[4] == "Y"], offline_ids=offline,
                 missing_ids=sorted(set(range(144)) - set(ids))), "host_cores")
    for socket in sorted(sockets):
        group = [r for r in rows if r[2] == socket]
        local_nodes = sorted({r[3] for r in group})
        ok = len(group) == len({r[1] for r in group}) == 72 and len(local_nodes) == 1 and all(r[4] == "Y" for r in group)
        ctx.add("cpu", f"CPU{socket}", "UNKNOWN" if rc or malformed else "PASS" if ok else "FAIL",
                f"物理核 {len(group)}/72，NUMA {local_nodes}",
                dict(model=model, cpu_ids=[r[0] for r in group], numa=local_nodes), "host_cores")
    total = _mem_gib(ctx.read("/proc/meminfo"))
    ctx.add("memory", "RAM", "UNKNOWN" if total is None else "PASS" if total >= 840 else "FAIL",
            "可见主存未知" if total is None else f"可见 {total:.2f} GiB，下限 840 GiB",
            dict(memory_gib=total, source="/proc/meminfo"), "sysfs")
    for node in sorted(nodes | {0, 1}):
        path = f"/sys/devices/system/node/node{node}/meminfo"
        size = _mem_gib(ctx.read(path))
        cpus = [r[0] for r in rows if r[3] == node]
        state = "UNKNOWN" if rc or malformed or not rows or size is None else (
            "PASS" if len(cpus) == 72 and size >= 420 else "FAIL")
        ctx.add("memory", f"NUMA{node}", state, f"{len(cpus)} 核，" +
                ("容量未知" if size is None else f"本地可见 {size:.2f} GiB，下限 420 GiB"),
                dict(memory_gib=size, cpu_ids=cpus, source=path), ["host_cores", "sysfs"])


def _memory_health(ctx, sdr_temps=None):
    controllers = _sysfs("/sys/devices/system/edac/mc", "mc[0-9]*")
    if not controllers:
        ctx.add("memory", "EDAC", "UNKNOWN", "未暴露 EDAC 控制器，无法确认内存错误计数")
    for path in controllers:
        ue, ce = [_num(ctx.read(str(path / key)).strip()) for key in ("ue_count", "ce_count")]
        state = "FAIL" if ue else "UNKNOWN" if ue is None or ce is None else "WARN" if ce else "PASS"
        summary = f"EDAC 累计不可纠正 {ue if ue is not None else '未知'}，可纠正 {ce if ce is not None else '未知'}"
        ctx.add("memory", path.name, state, summary,
                dict(ue=ue, ce=ce, model=ctx.read(str(path / "mc_name")).strip(), source=str(path)), "sysfs")

    _temperature(ctx, sdr_temps)


def _temperature(ctx, sdr_temps=None):
    # Generic ACPI and SCMI zones can also describe board or inlet sensors.
    # Keep them for review, but require an identified CPU source to pass.
    temps = dict(sdr_temps or {})
    generic, missing, unused = {}, [], []
    cpu = re.compile(r"cpu|grace|coretemp|package|soc[-_ ]?thermal", re.I)

    def sample(path, source, name, label=None):
        # A CPU-related label alone does not make a margin a die temperature.
        description = name + " " + (label or "")
        if re.search("margin|offset|delta|limit|threshold|tjmax", description, re.I):
            return
        if not cpu.search(description) and not re.search("acpitz|scmi", name, re.I):
            return
        identified = cpu.search(description) and not re.search(
            "inlet|outlet|ambient|exhaust|board|dimm|ddr|memory|hbm|vrm|fan", description, re.I)
        raw = ctx.read(str(path)).strip()
        value = _num(raw)
        if value:
            (temps if identified else generic)[source] = value / 1000
        elif identified:
            error = getattr(ctx, "raw", {}).get("sysfs", {}).get(str(path), {}).get("errno")
            # An unused, unlabelled hwmon input is not a missing CPU reading.
            if label == "" and not raw and error in (None, errno.ENODATA):
                unused.append(source)
            else:
                missing.append(source)

    for path in _sysfs("/sys/class/thermal", "thermal_zone*"):
        label = ctx.read(str(path / "type")).strip()
        sample(path / "temp", f"{path.name} {label}", label)
    for path in _sysfs("/sys/class/hwmon", "hwmon*/temp*_input"):
        name = ctx.read(str(path.parent / "name")).strip()
        label = ctx.read(str(path.with_name(path.name.replace("_input", "_label")))).strip()
        sample(path, f"{path.parent.name}/{path.name} {name} {label}".strip(), name, label)
    maximum = max(temps.values(), default=None)
    status = "FAIL" if maximum and maximum >= 95 else "UNKNOWN" if not temps or missing else "PASS"
    note = "未能确认 CPU 温度" if maximum is None else f"CPU 温度快照最高 {maximum:.1f} °C"
    if missing:
        note += f"，{len(missing)} 个 CPU 温度通道读取异常"
    if generic:
        note += f"，另有 {len(generic)} 个通道不作为 CPU 温度依据"
    ctx.add("cpu", "temperature", status, note,
            dict(temperature_c=maximum, sensors_c=temps, unassigned_c=generic, missing=missing, unused=unused),
            ["sysfs", "host_sdr"] if sdr_temps else "sysfs")


def _dmi(ctx):
    data = {name: ctx.read("/sys/class/dmi/id/" + name).strip() for name in (
        "sys_vendor", "product_name", "product_serial", "product_version", "product_sku",
        "board_vendor", "board_name", "board_serial", "board_version", "bios_vendor",
        "bios_version", "bios_date", "chassis_vendor", "chassis_serial")}
    for device, vendor, model, serial, fw in (
        ("system", "sys_vendor", "product_name", "product_serial", "bios_version"),
        ("board", "board_vendor", "board_name", "board_serial", "board_version")):
        missing = [k for k in (model, serial, fw) if not _valid(data[k])]
        info = dict(vendor=data[vendor], model=data[model], serial=data[serial], firmware=data[fw])
        if device == "system":
            info.update(data)
        # BIOS placeholders are not identities. Keep the original DMI field
        # for diagnosis without blocking the whole rack as duplicate trays.
        if not _valid(info["serial"]):
            info["serial"] = ""
        ctx.add("host", device, "UNKNOWN" if missing else "PASS",
                f"{data[model]} · {data[serial]} · {data[fw]}" + (" 缺少 " + ", ".join(missing) if missing else ""), info, "sysfs")
    rc, text = ctx.cmd("host_dmi", ["dmidecode", "--type", "2,4,17"])
    found = {"Processor Information": 0, "Memory Device": 0}
    for block in re.split(r"(?m)^Handle ", text):
        lines = block.splitlines()
        if len(lines) < 2:
            continue
        kind = lines[1].strip()
        row = _fields(block)
        if kind == "Base Board Information":
            model, serial = row.get("Product Name", ""), row.get("Serial Number", "")
            version = row.get("Version", "")
            valid = all(map(_valid, (model, serial, version)))
            ctx.add("host", f"DMI-{lines[0].split(',')[0]}", "PASS" if valid and not rc else "UNKNOWN",
                    f"{model} · {serial} · {version}",
                    dict(model=model, serial=serial, firmware=version, vendor=row.get("Manufacturer"),
                         type=row.get("Type"), location=row.get("Location In Chassis")), "host_dmi")
            continue
        if kind not in found:
            continue
        cpu = kind == "Processor Information"
        if not cpu and row.get("Size") == "No Module Installed":
            continue
        found[kind] += 1
        slot = row.get("Socket Designation" if cpu else "Locator", "")
        model = row.get("Version" if cpu else "Part Number", "")
        present = row.get("Status", "") if cpu else row.get("Size", "")
        bad = cpu and re.search("disabled|unpopulated|not populated|error", present, re.I)
        state = "FAIL" if bad else "UNKNOWN" if rc or not all(map(_valid, (slot, model, present))) else "PASS"
        ctx.add("cpu" if cpu else "memory", f"DMI-{lines[0].split(',')[0]}", state,
                f"{slot} · {model} · {present}",
                dict(model=model, slot=slot, vendor=row.get("Manufacturer"), serial=row.get("Serial Number"),
                     part=row.get("Part Number"), size=row.get("Size"), type=row.get("Type"),
                     speed=row.get("Configured Memory Speed"), status=row.get("Status")), "host_dmi")
    for kind, count in found.items():
        is_cpu = kind == "Processor Information"
        if rc or count < (2 if is_cpu else 1):
            ctx.add("cpu" if is_cpu else "memory", "SMBIOS", "UNKNOWN",
                    f"{kind} 记录不足或读取失败，识别 {count} 条", evidence="host_dmi")


def _diagnostic(ctx, key):
    return getattr(ctx, "raw", {}).get(key, {}).get("stderr", "").strip()


def _ipmi_read_error(message):
    return bool(re.search(r"\b(failed|failure|errors?|unable to|cannot|could not|timed out|timeout|"
                          r"invalid response|no response|truncated|denied)\b", message, re.I))


def _sdr_alarm(key, state, value):
    alert_codes = {"cr", "nr", "nc", "lnc", "lcr", "lnr", "unc", "ucr", "unr", "fail", "critical", "warning"}
    if state in alert_codes:
        return True
    # Some discrete sensors describe the fault in their name, others in
    # the reading itself. Presence and a real alarm may appear together.
    reading = re.sub(r"\bno\s+(?:(?:critical|thermal|power supply)\s+)?"
                     r"(?:faults?|failures?|alarms?|errors?|trip|shutdown|leak(?:age)?|intrusion)\b"
                     r"(?:\s+detected)?", "", value, flags=re.I)
    if re.search(r"\b(fail(?:ed|ures?)?|faults?|trip|critical|alarms?|shutdown|errors?|overheat|"
                 r"over[- ]?temp(?:erature)?|non[- ]?recoverable|degraded|lost|intrusion|leak(?:age)?)\b",
                 reading, re.I):
        return True
    fault_name = re.search("trip|prochot|fault|alarm|alert|fail|intrusion|overheat|leak|shutdown|critical", key, re.I)
    return bool(fault_name and re.search(
        r"(?:^|[,|;])\s*(?:state\s+asserted|assertion\s+of\s+state|asserted)(?=$|[,|;\s])", reading, re.I))


def _die_sensor(name):
    # Match die readings only. Exclude margins, limits, air and VRM channels.
    match = re.fullmatch(r"(cpu|grace|gpu|hbm)[ _-]*\d*(?:[ _-]*(?:die|pkg|package))?"
                         r"(?:[ _-]*temp(?:erature)?)?", name, re.I)
    if match:
        kind = match[1].lower()
        return "cpu" if kind == "grace" else kind
    if re.fullmatch(r"gpu[ _-]*\d*[ _-]*hbm[ _-]*\d*(?:[ _-]*temp(?:erature)?)?", name, re.I):
        return "hbm"


def _sdr(ctx):
    rc, raw = ctx.cmd("host_sdr", ["ipmitool", "sdr", "elist", "all"], seconds=35)
    read_error = _ipmi_read_error(_diagnostic(ctx, "host_sdr"))
    sensors, alarms, unknown, inactive = [], [], [], []
    temps = {"cpu": {}, "gpu": {}, "hbm": {}}
    valid = measured = 0
    for line in raw.splitlines():
        cells = [s.strip() for s in line.split("|", 4)]
        if len(cells) != 5 or not cells[0]:
            if line.strip():
                unknown.append(line[:80])
            continue
        key, state, value = cells[0], cells[2].lower(), cells[4]
        sensors.append({"sensor": key, "state": state, "reading": value})
        if _sdr_alarm(key, state, value):
            alarms.append(key)
            continue
        match = re.fullmatch(r"([+-]?[0-9]{1,3}(?:\.[0-9]+)?)\s*(?:degrees?\s*|°)?C", value, re.I)
        kind = _die_sensor(key) if match else None
        if kind:
            if float(match[1]) <= 0:
                unknown.append(key)
                continue
            name = f"SDR {cells[1]} {key}"
            temps[kind][name] = max(temps[kind].get(name, 0), float(match[1]))
        no_data = value.lower() in ("", "na", "n/a", "disabled", "no reading", "not available", "ns", "-")
        absent = re.search(r"\b(?:device absent|entity absent|device removed|not present)\b", value, re.I)
        critical = re.search(r"cpu|grace|gpu|hbm|thermal|fan|inlet|ambient|exhaust|psu|power|pwr|"
                             r"interlock|voltage|vrm|vdd", key, re.I)
        event_only = re.fullmatch(r"event[- ]only", value, re.I)
        if state in ("ok", "ns", "na", "disabled") and (event_only or ((no_data or absent) and not critical)):
            inactive.append(key)
        elif state != "ok" or no_data or absent or not _valid(value):
            unknown.append(key)
        else:
            valid += 1
            # A list of present devices alone is not evidence of live monitoring.
            reading = match or re.fullmatch(
                r"([+]?\d+(?:\.\d+)?)\s*(?:[mk]?(?:volts?|watts?|amps?|[VAW])|rpm)", value, re.I)
            if reading and float(reading[1]) > 0:
                measured += 1
    highest = {kind: max(group.values(), default=None) for kind, group in temps.items()}
    hot = any((highest[kind] or 0) >= limit for kind, limit in (("cpu", 95), ("gpu", 85), ("hbm", 95)))
    state = "FAIL" if alarms or hot else "UNKNOWN" if rc or read_error or unknown or not measured else "PASS"
    note = (f"传感器 {len(sensors)}，有效 {valid}，其中实测 {measured}，事件或未启用 {len(inactive)}，"
            f"告警 {alarms}，待核 {len(unknown)}")
    if rc or read_error:
        note += "，读取不完整，请查 host_sdr"
    if not measured:
        note += "，未取得正值的温度、电压、电流、功率或转速读数"
    for kind, value in highest.items():
        if value is not None:
            note += f"，{kind.upper()} 最高 {value:.1f} °C"
    details = dict(sensors=sensors, alarms=alarms, unknown=unknown, inactive=inactive,
                   valid=valid, measured=measured, read_error=read_error,
                   **{f"max_{kind}_temperature_c": value for kind, value in highest.items()})
    ctx.add("bmc", "SDR", state, note, details, "host_sdr")
    return temps["cpu"] if state == "PASS" or (highest["cpu"] or 0) >= 95 else {}


def _sel_alert(line):
    fields = [s.strip() for s in line.split("|")]
    if fields[-1].lower() == "deasserted":
        return False
    if fields[-1].lower() == "asserted":
        fields.pop()
    sensor, event = fields[-2:] if len(fields) >= 2 else ("", fields[-1])
    return (_sdr_alarm(sensor, "", event)
            or bool(re.search(r"\b(?:uncorrectable|threshold)\b", event, re.I)))


def _bmc(ctx):
    rc, raw = ctx.cmd("host_bmc", ["ipmitool", "mc", "info"])
    info = _fields(raw)
    fw = info.get("Firmware Revision", "")
    model = info.get("Product Name") or info.get("Product ID", "")
    state = "UNKNOWN" if rc or not _valid(fw) or not _valid(model) else "PASS"
    ctx.add("bmc", "controller", state, f"BMC {model} 固件 {fw or '未知'}",
            dict(model=model, firmware=fw, vendor=info.get("Manufacturer Name")), "host_bmc")
    rc, raw = ctx.cmd("host_fru", ["ipmitool", "fru", "print"], seconds=5)
    records = []
    for block in re.split(r"(?m)^\s*FRU Device Description\s*:\s*", raw)[1:]:
        f = _fields(block)
        model = f.get("Board Product") or f.get("Product Name")
        serial = f.get("Board Serial") or f.get("Product Serial")
        records.append(dict(device=block.splitlines()[0] if block else "", model=model, serial=serial,
                            part=f.get("Board Part Number") or f.get("Product Part Number")))
    complete = records and all(_valid(r["model"] or "") and _valid(r["serial"] or "") for r in records)
    ctx.add("bmc", "FRU", "PASS" if not rc and complete else "UNKNOWN",
            f"FRU 记录 {len(records)}，逐件核对型号和序列号", dict(devices=records), "host_fru")
    cpu_temps = _sdr(ctx)
    rc, raw = ctx.cmd("host_sel", ["ipmitool", "sel", "list", "last", "32"], seconds=4)
    events = [line for line in raw.splitlines() if "|" in line]
    flagged = [line for line in events if _sel_alert(line)]
    # Some ipmitool builds send the empty-log notice to stderr.
    diagnostic = _diagnostic(ctx, "host_sel")
    message = "\n".join(filter(None, (raw.strip(), diagnostic)))
    empty = message.lower().rstrip(".") == "sel has no entries"
    partial = bool(rc or _ipmi_read_error(diagnostic) or any(
        line.strip() and "|" not in line for line in raw.splitlines() if not empty))
    state = "UNKNOWN" if partial or not (events or empty) else "WARN" if flagged else "PASS"
    note = f"最近 {len(events)} 条历史事件，{len(flagged)} 条需复核"
    if partial:
        note += "，读取不完整，请查 host_sel"
    ctx.add("bmc", "SEL", state, note, dict(events=len(events), flagged=flagged, read_error=partial), "host_sel")
    return cpu_temps


def _aer_total(text, label):
    # Linux exports a total after the individual error categories. Do not add both.
    match = re.search(rf"(?m)^TOTAL_ERR_{label}\s+([0-9]+)\s*$", text)
    return _num(match[1]) if match else None


def _pci(ctx):
    rc, text = ctx.cmd("host_pci", ["lspci", "-Dnn"])
    entries = re.findall(r"(?im)^([0-9a-f]{4,8}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7])\s+(.+)$", text)
    links = {}
    covered = 0
    unavailable, partial = [], []
    faults, corrected, idle_ports = [], [], []
    for addr, name in entries:
        path = f"/sys/bus/pci/devices/{addr}/"
        counters = {}
        exposed = False
        for key, label in (("correctable", "COR"), ("nonfatal", "NONFATAL"), ("fatal", "FATAL")):
            node = path + "aer_dev_" + key
            raw = ctx.read(node)
            entry = getattr(ctx, "raw", {}).get("sysfs", {}).get(node, {})
            # ENOENT on every counter is common on integrated devices and
            # firmware-managed platforms. Permission and I/O errors are different.
            if raw or (entry and entry.get("errno") != errno.ENOENT):
                exposed = True
            count = _aer_total(raw, label)
            counters[key] = count
            if count:
                (corrected if key == "correctable" else faults).append(addr)
        speed = ctx.read(path + "current_link_speed").strip()
        width = ctx.read(path + "current_link_width").strip()
        if speed or width or exposed:
            links[addr] = dict(model=name, speed=speed, width=width, aer=counters)
            if None not in counters.values():
                covered += 1
            elif exposed:
                partial.append(addr)
            else:
                unavailable.append(addr)
        # Integrated PCI functions often advertise no physical link (0/Unknown).
        # Only classify a zero width as down on a link-capable endpoint.
        if width == "0" and _num(ctx.read(path + "max_link_width").strip()) in (1, 2, 4, 8, 12, 16, 32):
            # An upstream bridge can legitimately have no populated downstream slot.
            target = idle_ports if "[0604]" in name else faults
            target.append(addr)
    got = bool(entries) and not rc and len(set(a for a, _ in entries)) == len(entries)
    ctx.add("pci", "PCI", "PASS" if got else "UNKNOWN",
            f"PCI 枚举 {len(entries)} 个功能，型号和厂商 ID 见清单",
            dict(functions=len(entries)), "host_pci")
    if faults:
        state = "FAIL"
    elif not got or partial or not links:
        state = "UNKNOWN"
    elif not covered:
        state = "SKIP"
    elif corrected or unavailable:
        state = "WARN"
    else:
        state = "PASS"
    details = dict(links=links, faults=sorted(set(faults)), corrected=sorted(set(corrected)),
                   idle_bridge_ports=idle_ports, unavailable=unavailable, partial=partial)
    if state == "SKIP":
        details.update(skip_reason="unsupported", skip_note="系统未暴露 PCIe AER 计数，请复核固件和内核记录")
    ctx.add("pci", "PCIe-AER", state,
            f"AER 计数完整 {covered}/{len(links)}，未暴露 {len(unavailable)}，读取不全 {len(partial)}，"
            f"已发现不可纠正错误或断链 {len(set(faults))}，可纠正错误 {len(set(corrected))}",
            details, ["host_pci", "sysfs"])


def _software(ctx):
    system = _fields(ctx.read("/etc/os-release"), "=")
    rc, raw = ctx.cmd("host_kernel", ["uname", "-r"])
    page_rc, page = ctx.cmd("host_page", ["getconf", "PAGESIZE"])
    page = _num(page.strip())
    os_name = system.get("PRETTY_NAME", "")
    version = system.get("VERSION_ID")
    state = "UNKNOWN" if rc or page_rc or not raw.strip() or page is None or not os_name or not version else (
        "PASS" if page == 65536 and system.get("ID") == "ubuntu" and version == "24.04" else "FAIL")
    ctx.add("software", "OS", state, f"{os_name or '系统未知'} · {raw.strip() or '内核未知'} · 内核页 {page or '未知'} 字节",
            dict(model=os_name, version=version, kernel=raw.strip(), page_size=page), ["host_kernel", "host_page", "sysfs"])

    packages = ["nvidia-*", "cuda-*", "libcuda*", "libnccl*", "doca-*", "mlnx-*", "ofed-*",
                "rdma-core", "ibverbs-providers", "libibverbs*", "librdmacm*", "python3-pyverbs", "libpython3.12t64",
                "openmpi-*", "datacenter-gpu-manager*", "dcgmi",
                "docker*", "ipmitool", "ethtool", "nvme-cli", "dmidecode", "pciutils", "iproute2", "python3"]
    rc, raw = ctx.cmd("host_packages", ["dpkg-query", "-W", "--showformat=${Package}\\t${Version}\\t${db:Status-Status}\\n", *packages])
    versions = {}
    for line in raw.splitlines():
        fields = line.split("\t")
        if len(fields) == 3 and fields[2] == "installed":
            versions[fields[0]] = fields[1]
    # Missing optional package patterns are common. Keep all successful matches.
    partial = rc == 1 and bool(versions)
    state = "SKIP" if partial else "PASS" if not rc and versions else "UNKNOWN"
    note = "，部分选装包未匹配" if partial else "，查询失败或无可用记录" if state == "UNKNOWN" else ""
    ctx.add("software", "packages", state, f"目标软件中识别 {len(versions)} 个已装包" + note,
            dict(packages=versions, optional=partial), "host_packages")
    for tool, cmd in (("nvcc", ["nvcc", "--version"]), ("ofed", ["ofed_info", "-s"])):
        rc, out = ctx.cmd("host_" + tool, cmd)
        match = re.search(r"\brelease\s+([0-9.]+)", out) if tool == "nvcc" else re.search(r"^([^\n:]+)", out)
        version = match[1].strip() if match else ""
        ctx.add("software", tool, "PASS" if not rc and version else "SKIP",
                f"{tool} {version or '无版本信息，复核包清单'}", dict(version=version), "host_" + tool)
    for name in ("nvidia-imex", "nvidia-persistenced"):
        key = "host_" + name.replace("-", "_")
        rc, raw = ctx.cmd(key, ["systemctl", "is-active", name])
        value = raw.strip()
        state = "FAIL" if value in ("failed", "inactive") else "PASS" if not rc and value == "active" else "UNKNOWN"
        ctx.add("software", name, state, f"{name} 服务 {value or '状态未知'}", dict(state=value), key)


def collect(ctx):
    def section(name, fn, *args):
        try:
            return fn(ctx, *args)
        except Exception as exc:
            ctx.add(name, fn.__name__, "UNKNOWN", f"采集或解析不完整，{type(exc).__name__}")

    section("cpu", _record_cpu)
    section("host", _dmi)
    section("pci", _pci)
    section("software", _software)
    sdr_temps = section("bmc", _bmc)
    section("memory", _memory_health, sdr_temps)
