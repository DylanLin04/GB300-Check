"""Distinguish host-visible evidence from independent management data."""
import datetime
import math
from collections import Counter

MANUAL_KEYS = ("backplane", "boards", "fru", "redundancy", "oob_failover", "console")
ROLES = {
    "nvlink": (9, ("health", "ports", "fans", "services")),
    "oob": (2, ("health", "uplink", "ports", "management", "redundancy", "alarms")),
    "bf3": (18, ("health", "management", "ports")),
    "psu": (None, ("health", "input", "sharing")),
    "bmc": (18, ("health",)),
}


def host_scope(ctx):
    # Do not count a live host endpoint as a separate device inspection.
    for key, note in (
        ("nvlink", "已安排 GPU 侧 NVLink 检查，无法从托盘逐台核实 9 台交换托盘的机身和 18 颗交换芯片"),
        ("oob", "计算托盘不提供 2 台带外交换机的内部端口和告警状态"),
        ("psu", "托盘传感器不能确认全柜每个整流模块的序列号和均流状态"),
        ("rack_w", "无法从各托盘的功耗推算整柜输入功率和双路供电状态"),
        ("bf3", "主机侧网口不能确认 18 张 BF3 的 DPU 内部健康状态"),
    ):
        ctx.add("management", key, "SKIP", note, {"skip_reason": "unsupported"})


def _text(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.lower() in ("", "unknown", "n/a", "todo", "none", "待填", "待核实", "-", "?"):
        return ""
    return "" if value.startswith("<") else value


def _obj(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return [_obj(v) for v in value] if isinstance(value, list) else []


def _reading(value):
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def _fields(row, names):
    return {k: row.get(k) for k in names if not isinstance(row.get(k), (list, dict))}


class _Check:
    def __init__(self):
        self.missing = []
        self.bad = []

    def compare(self, name, observed, expected):
        if not _text(observed) or not _text(expected):
            self.missing.append(name)
        elif observed.strip() != expected.strip():
            self.bad.append(name)

    def device(self, row, fields, serials):
        for key in ("model", "serial"):
            if not _text(row.get(key)):
                self.missing.append(key)
        if serials[_text(row.get("serial"))] > 1:
            self.bad.append("重复序列号")
        for key in fields:
            self.compare(key, row.get(key), "OK")

    def finish(self, emit, device, title, details):
        status = "FAIL" if self.bad else "UNKNOWN" if self.missing else "PASS"
        if self.bad:
            title += "，异常 " + "、".join(self.bad)
        if self.missing:
            title += "，缺失或待核实 " + "、".join(self.missing)
        emit(device, status, title, details)


def _children(emit, device, dev, check, serials, switches):
    key = "asics" if switches else "fru"
    children = _rows(dev.get(key))
    if not children:
        check.missing.append(key)
    elif switches and len(children) != 2:
        check.bad.append("每托盘应有 2 颗 ASIC")
    seen = set()
    for num, child in enumerate(children, 1):
        sub = _Check()
        if switches:
            ident = child.get("id")
            ident = str(ident) if type(ident) is int and ident >= 0 else _text(ident)
            if not ident:
                sub.missing.append("id")
            elif ident in seen:
                sub.bad.append("重复 ASIC ID")
            seen.add(ident)
            for field in ("health", "ports"):
                sub.compare(field, child.get(field), "OK")
        else:
            sub.device(child, ("health",), serials)
        if sub.bad:
            check.bad.append(f"{key}#{num}")
        elif sub.missing:
            check.missing.append(f"{key}#{num}")
        sub.finish(emit, f"{device}/{key}{num}", "交换 ASIC" if switches else "可更换部件",
                   _fields(child, ("id", "model", "serial", "firmware", "health", "ports", "slot")))


def _inventory(emit, snapshot, baseline, hosts):
    firmware = _obj(baseline.get("firmware"))
    psus = baseline.get("power_modules")
    if not isinstance(psus, list) or not all(_text(v) for v in psus) or len(set(psus)) != len(psus):
        psus = []
    groups = {role: _rows(snapshot.get(role)) for role in ROLES}
    all_devices = [d for rows in groups.values() for d in rows]
    all_devices.extend(fru for b in groups["bmc"] for fru in _rows(b.get("fru")))
    serials = Counter(_text(d.get("serial")) for d in all_devices if _text(d.get("serial")))
    for role, (count, fields) in ROLES.items():
        if role == "bmc" and role not in snapshot:
            emit(role, "SKIP", "未提供可选的计算托盘 BMC 和 FRU 快照", {})
            continue
        devices = groups[role]
        group = _Check()
        if role == "psu":
            count = len(psus) or None
            if not count:
                group.missing.append("批准的电源模块清单")
            elif devices and {d.get("serial") for d in devices if _text(d.get("serial"))} != set(psus):
                group.bad.append("电源模块清单不符")
        if not devices:
            group.missing.append("逐设备记录")
        elif count and len(devices) != count:
            group.bad.append("数量不符")
        bindings = Counter(_text(d.get("host")) for d in devices if _text(d.get("host")))
        for index, dev in enumerate(devices, 1):
            device = f"{role}{index:02d}"
            row = _Check()
            row.device(dev, fields, serials)
            row.compare("固件或固件基线", dev.get("firmware"), firmware.get(role))
            if role in ("bf3", "bmc"):
                host = _text(dev.get("host"))
                if not host or len(set(hosts)) != 18:
                    row.missing.append("18 台托盘对应关系")
                elif host not in hosts or bindings[host] != 1:
                    row.bad.append("托盘映射")
            if role == "bf3":
                row.compare("mode", dev.get("mode"), "DPU")
                if _text(dev.get("model")) and "B3240" not in dev["model"]:
                    row.bad.append("预期 B3240")
                if type(dev.get("port_count")) is not int:
                    row.missing.append("port_count")
                elif dev["port_count"] != 2:
                    row.bad.append("双口配置")
            if role == "bmc":
                if not _text(dev.get("power_state")):
                    row.missing.append("power_state")
                elif dev["power_state"] not in ("ON", "OFF"):
                    row.bad.append("power_state")
            if role in ("nvlink", "bmc"):
                _children(emit, device, dev, row, serials, role == "nvlink")
            if row.bad:
                group.bad.append(device)
            elif row.missing:
                group.missing.append(device)
            keys = ("serial", "model", "firmware", "host", "mode", "port_count", "power_state") + fields
            row.finish(emit, device, _text(dev.get("model")) or device, _fields(dev, keys))
        group.finish(emit, role, f"{role} {len(devices)}/{count or '?'}",
                     {"observed": len(devices), "expected": count})


def _utilities(emit, snapshot, baseline):
    power = _Check()
    power.compare("双路供电", snapshot.get("feeds"), "OK")
    power.compare("供电冗余", snapshot.get("redundancy"), "N+N")
    power.finish(emit, "power", "双路供电和 N+N 冗余", _fields(snapshot, ("feeds", "redundancy")))

    interlocks = snapshot.get("interlocks_ok")
    permitted = snapshot.get("operation_permitted")
    if interlocks is False:
        status, note = "FAIL", "现场联锁告警"
    elif interlocks is not True or type(permitted) is not bool:
        status, note = "UNKNOWN", "联锁状态或现场运行许可未确认"
    elif permitted is False:
        status, note = "SKIP", "现场未放行主动验证"
    else:
        status, note = "PASS", "快照记录联锁正常且现场已放行"
    emit("interlocks", status, note, _fields(snapshot, ("interlocks_ok", "operation_permitted")))

    value = snapshot.get("rack_w")
    # The previous template used an empty list. Never discard malformed limits
    # as though no comparison had been requested.
    ranges = baseline.get("ranges", {})
    limits = _obj(ranges).get("rack_w")
    reading_only = ranges in ({}, {"rack_w": []})
    valid = (isinstance(limits, list) and len(limits) == 2 and
             all(_reading(v) for v in limits) and 0 <= limits[0] < limits[1])
    check = _Check()
    title = "整柜输入功率 W"
    if not _reading(value):
        check.missing.append("现场读数")
    elif value < 0:
        check.bad.append("功率读数异常")
    elif not reading_only and not valid:
        check.missing.append("功率限值格式无效")
    elif valid and not limits[0] <= value <= limits[1]:
        check.bad.append("超出现场批准范围")
    elif value == 0:
        check.missing.append("功率读数为零，请核实供电状态")
    elif reading_only:
        title += "，仅记录实测值，未比对限值"
    check.finish(emit, "rack_w", title, {"value": value if _reading(value) else None,
                                       "range": limits if valid else None})


def collect(ctx, snapshot, baseline):
    """Read only the supplied dictionaries, including when computing hosts are off."""
    snapshot, baseline = _obj(snapshot), _obj(baseline)
    rack = _Check()
    rack.compare("机柜编号或基线", snapshot.get("rack_id"), baseline.get("rack_id"))
    if snapshot.get("example", False) is not False:
        rack.missing.append("示例模板不能用作证据")
    try:
        timestamp = datetime.datetime.fromisoformat(_text(snapshot.get("captured_at")).replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError
    except ValueError:
        rack.missing.append("带时区的采集时间")

    def emit(device, status, summary, details):
        if status in ("PASS", "FAIL") and snapshot.get("example", False) is not False:
            status = "UNKNOWN"
            summary = "示例模板不能用作现场证据"
        elif status == "PASS" and (rack.bad or rack.missing):
            status = "UNKNOWN"
            summary += "，快照归属或时间未确认"
        ctx.add("management", device, status, summary, details, evidence="management")

    rack.finish(emit, "rack", "管理快照归属", _fields(snapshot, ("rack_id", "captured_at")))
    _inventory(emit, snapshot, baseline, ctx.hosts)
    _utilities(emit, snapshot, baseline)
    manual = _obj(baseline.get("manual_evidence"))
    for key in MANUAL_KEYS:
        code = _text(manual.get(key))
        if code:
            emit("manual/" + key, "PASS", "已登记编号，仍须核对原件", {"reference": code})
        else:
            emit("manual/" + key, "UNKNOWN", "缺少现场凭证编号", {})
