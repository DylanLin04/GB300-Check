"""Read shelf inventories and the actual upstream circuits. Never control a power device."""
import math
import re
from collections import Counter
from urllib.parse import urlsplit

from .readonly import ROOT, ReadError, clean


def _obj(value):
    return value if isinstance(value, dict) else {}


def _source(doc, fallback=""):
    uri = clean(doc.get("@odata.id"))
    if uri.startswith("https://"):
        try:
            uri = urlsplit(uri).path
        except ValueError:
            return fallback
    if re.fullmatch(r"/redfish/v1/[a-zA-Z0-9._~/-]+(?:#/PowerSupplies/[0-9]+)?", uri):
        return uri
    return fallback


def _fields(doc):
    status = _obj(doc.get("Status"))
    fields = dict(model=clean(doc.get("Model")) or clean(doc.get("PartNumber")),
                  serial=clean(doc.get("SerialNumber")), firmware=clean(doc.get("FirmwareVersion")),
                  id=clean(doc.get("Id")) or clean(doc.get("MemberId")),
                  health=clean(status.get("Health")), rollup=clean(status.get("HealthRollup")),
                  state=clean(status.get("State")), power_state=clean(doc.get("PowerState")))
    if type(doc.get("PowerEnabled")) is bool:
        fields["power_enabled"] = doc["PowerEnabled"]
    return fields


def _health(d, *readings):
    values = {d["health"], d["rollup"]}
    # Sensor excerpts can carry their own alarm even when the device is healthy.
    statuses = {_health(_fields(item)) for item in readings if isinstance(item, dict)}
    if ("FAIL" in statuses or values & {"Critical", "Error"}
            or d["power_state"] == "Off" or d.get("power_enabled") is False):
        return "FAIL"
    if "Warning" in values or "WARN" in statuses:
        return "WARN"
    if (values - {"", "OK"} or d["state"] not in ("", "Enabled", "StandbySpare")
            or d["power_state"] not in ("", "On")):
        return "UNKNOWN"
    return "PASS"


def _number(value, units):
    # Sensor excerpts carry watts/volts in Reading, legacy Power uses bare numbers.
    factor = 1
    if isinstance(value, dict):
        unit = value.get("ReadingUnits", units)
        if units == "W" and unit == "kW":
            factor = 1000
        elif unit != units:
            return None
        kind = "Power" if units == "W" else "Voltage"
        if _health(_fields(value)) != "PASS" or value.get("ReadingType", kind) != kind:
            return None
        value = value.get("Reading")
    if type(value) in (int, float) and 0 <= value < 10**12 and math.isfinite(value):
        return value * factor
    return None


def _one(items, name):
    if len(items) != 1:
        raise ReadError(f"{name}返回 {len(items)} 项，请填写对应输入回路的完整资源路径", "prerequisite")
    return items[0]


def _circuit(client, doc, pdu):
    """Only a Mains circuit, never PDU output, a branch, or a PSU consumption metric."""
    path = client.path
    rack_pdus = ROOT + "PowerEquipment/RackPDUs"
    selected = re.fullmatch(rack_pdus + "/[^/]+", path)
    if path in (ROOT, ROOT + "PowerEquipment"):
        if "PowerEquipment" in doc:
            doc = client.get(doc["PowerEquipment"])
        if "RackPDUs" not in doc:
            raise ReadError("未找到 RackPDUs，请填写对应 Mains 的完整资源路径")
        doc = _one(client.members(doc["RackPDUs"]), "RackPDUs")
        selected = True
    elif path == rack_pdus:
        doc = _one(client.members(doc), "RackPDUs")
        selected = True
    # Only the single selected PDU owns this input. Other equipment and
    # collection rollups may cover unrelated feeds on the same controller.
    if selected:
        source = _source(doc, path if path.startswith(rack_pdus + "/") else "").rstrip("/")
        if source and not re.fullmatch(rack_pdus + "/[^/]+", source):
            raise ReadError("未确认选中的资源为机架 PDU，请核对路径", "prerequisite")
        pdu.update(_fields(doc), source=source)
        pdu["status"] = _health(pdu)
        if "Mains" not in doc:
            raise ReadError("所选 PDU 缺少 Mains 输入回路，请核对路径")
    if "Mains" in doc:
        doc = _one(client.members(doc["Mains"]), "Mains")
    elif path.endswith("/Mains"):
        doc = _one(client.members(doc), "Mains")
    source = _source(doc, path)
    if pdu.get("source") and source.rstrip("/").rpartition("/")[0] != pdu["source"] + "/Mains":
        raise ReadError("未确认 Mains 输入回路属于所选 PDU，请核对路径", "prerequisite")
    # DMTF Circuit v1.10 defines Source as flow into the owning equipment and Load as out.
    if (doc.get("CircuitType", "Mains") != "Mains"
            or not (doc.get("CircuitType") == "Mains" or re.search(r"/Mains/[^/]+$", source))
            or doc.get("PowerFlowDirection", "Source") != "Source"):
        raise ReadError("未确认所选资源为 Mains 输入回路，请核对路径", "prerequisite")
    return doc


def _pdu_note(pdu):
    if pdu["power_state"] == "Off" or pdu.get("power_enabled") is False:
        return "所选 PDU 报告电源关闭"
    if pdu["health"] in ("Critical", "Error"):
        return "所选 PDU 报告严重告警"
    if pdu["rollup"] in ("Critical", "Error"):
        return "所选 PDU 汇总状态报告严重告警，请核对告警来源"
    return "所选 PDU 报告告警" if pdu["status"] == "WARN" else "所选 PDU 状态未确认"


def _meter(client, label, doc):
    total = label == "W"
    title = "整柜输入" if total else f"{label} 路输入"
    pdu = {}
    sensor = total and "/Sensors/" in client.path
    if sensor:
        if (doc.get("ReadingType") != "Power" or doc.get("ReadingUnits") not in ("W", "kW")
                or doc.get("ElectricalContext", "Total") != "Total"
                or "/PowerSupplies/" in client.path
                or re.search(r"output|outlet|branch|输出|支路", clean(doc.get("Name")), re.I)):
            raise ReadError("请指定整柜总输入有功功率传感器，单位 W 或 kW", "prerequisite")
    else:
        try:
            doc = _circuit(client, doc, pdu)
        except ReadError as exc:
            if pdu.get("status") != "FAIL":
                raise
            return [dict(device=label, status="FAIL", summary=f"{title}，{_pdu_note(pdu)}，回路未确认，{exc}",
                         details=dict(pdu=pdu, circuit_status="UNKNOWN"))]
    d = _fields(doc)
    d.update(source=_source(doc, client.path).rstrip("/"),
             breaker=clean(doc.get("BreakerState")), volts=_number(doc.get("Voltage"), "V"),
             watts=_number(doc if sensor else doc.get("PowerWatts"), "W"))
    state = _health(d, doc.get("Voltage"), doc.get("PowerWatts"))
    if d["breaker"] in ("Tripped", "Off") or state == "FAIL":
        state, note = "FAIL", "回路断开、跳闸或报告严重告警"
    elif (d["power_state"] not in ("", "On") or d["breaker"] not in ("", "Normal")
          or doc.get("PowerStateInTransition") is True or state == "UNKNOWN"):
        state, note = "UNKNOWN", "输入状态未确认或正在变化"
    elif d["volts"] == 0:
        state, note = "UNKNOWN", "输入电压为 0 V，请核对回路供电和读数"
    elif total and not d["watts"]:
        state, note = "UNKNOWN", "没有有效的总输入有功功率读数"
    elif not total and not (d["power_state"] == "On" or d["volts"] or d["watts"]):
        state, note = "UNKNOWN", "缺少通电状态、电压或有功功率证据"
    elif state == "WARN":
        note = "设备报告告警"
    else:
        note = "已取得读数" if total else "已确认通电"
    if d["watts"] is not None:
        note += f"，{d['watts']} W"
    if pdu:
        d.update(pdu=pdu, circuit_status=state)
        if pdu["status"] != "PASS":
            note += "，" + _pdu_note(pdu)
            state = next(s for s in ("FAIL", "UNKNOWN", "WARN") if s in (state, pdu["status"]))
    return [dict(device=label, status=state, summary=f"{title}，{note}", details=d)]


def _module(client, name, shelf, doc, repeated):
    d = _fields(doc)
    d.update(source=_source(doc), shelf=shelf, input=clean(doc.get("LineInputStatus")))
    metrics, problem = {}, ""
    if "Metrics" in doc:
        try:
            metrics = client.get(doc["Metrics"])
        except ReadError as exc:
            problem = str(exc)
    incoming = metrics.get("InputPowerWatts", doc.get("PowerInputWatts"))
    outgoing = metrics.get("OutputPowerWatts", doc.get("PowerOutputWatts"))
    voltage = metrics.get("InputVoltage", doc.get("LineInputVoltage"))
    d.update(input_w=_number(incoming, "W"), output_w=_number(outgoing, "W"), volts=_number(voltage, "V"))
    state = _health(d, metrics, incoming, outgoing, voltage)
    if d["input"] in ("LossOfInput", "OutOfRange"):
        state, note = "FAIL", "输入断电或超出范围"
    elif d["power_state"] == "Off" or d.get("power_enabled") is False:
        state, note = "FAIL", "模块报告电源关闭"
    elif state == "FAIL":
        state, note = "FAIL", "设备或测量接口报告严重告警"
    elif repeated:
        state, note = "UNKNOWN", "模块序列号重复，需核对管理地址和槽位"
    elif not d["model"] or not d["serial"]:
        state, note = "UNKNOWN", "型号或序列号缺失"
    elif state == "UNKNOWN" or not d["health"] or d["state"] not in ("Enabled", "StandbySpare"):
        state, note = "UNKNOWN", "模块健康状态或在位状态未确认"
    elif d["volts"] == 0:
        state, note = "UNKNOWN", "整流模块输入电压为 0 V，请核对供电和读数"
    elif d["input"] not in ("", "Normal") or not (d["input"] == "Normal" or d["input_w"] or d["volts"]):
        state, note = "UNKNOWN", "没有正常的输入状态、电压或输入功率证据"
    elif state == "WARN":
        state, note = "WARN", "设备报告告警"
    else:
        note = "模块在位，健康与输入状态正常"
    if problem:
        note += "，未取得电源测量值，" + problem
        if state == "PASS":
            state = "UNKNOWN"
    return dict(device=name, status=state, summary=f"整流模块 {name}，{note}", details=d)


def _shelves(client, doc):
    path = client.path
    if path == ROOT or path == ROOT + "PowerEquipment":
        equipment = client.get(doc["PowerEquipment"]) if "PowerEquipment" in doc else doc
        if "PowerShelves" in equipment:
            return client.members(equipment["PowerShelves"])
        if "Chassis" in doc:
            return client.members(doc["Chassis"])
    if path.endswith(("/PowerShelves", "/Chassis")):
        return client.members(doc)
    return [doc]


def _supplies(client, doc, parent_health):
    if doc.get("EquipmentType", "PowerShelf") != "PowerShelf":
        raise ReadError("设备类型不是电源框，请核对 PowerShelves 资源", "prerequisite")
    if not {"PowerSupplies", "PowerSubsystem", "Power"}.intersection(doc) and "Chassis" in _obj(doc.get("Links")):
        chassis = doc["Links"]["Chassis"]
        doc = _one(client.members(chassis), "电源框对应机箱") if isinstance(chassis, list) else client.get(chassis)
        parent_health.add(_health(_fields(doc)))
    if "PowerSubsystem" in doc or "Power" in doc:
        doc = client.get(doc["PowerSubsystem"] if "PowerSubsystem" in doc else doc["Power"])
        parent_health.add(_health(_fields(doc)))
    if "PowerSupplies" in doc:
        ref = doc["PowerSupplies"]
        if isinstance(ref, list):
            # Legacy Power includes expanded objects with fragment IDs, not HTTP links.
            items = [item for item in ref[:512] if isinstance(item, dict)]
            count = doc.get("PowerSupplies@odata.count", len(ref))
            if type(count) is not int or count != len(items) or len(items) != len(ref):
                raise ReadError("整流模块条目或数量不完整", "", items)
            return items
        return client.members(ref)
    if client.path.endswith("/PowerSupplies") and "Members" in doc:
        return client.members(doc)
    raise ReadError("未找到 PowerSupplies 集合，请核对电源框管理地址")


def _inventory(client, label, doc):
    issues, items = [], []
    try:
        shelves = _shelves(client, doc)
    except ReadError as exc:
        if not exc.partial:
            raise
        shelves = exc.partial
        issues.append(str(exc))
    parent_health = set()
    for shelf in shelves:
        parent_health.add(_health(_fields(shelf)))
        try:
            group = _supplies(client, shelf, parent_health)
        except ReadError as exc:
            # Missing child data must never erase a known shelf or subsystem fault.
            if not exc.partial and len(shelves) == 1 and "FAIL" not in parent_health:
                raise
            group = exc.partial
            issues.append(str(exc))
        if not group:
            issues.append("未列出整流模块")
        for item in group:
            if item.get("PowerSupplyType") == "DCRegulator":
                issues.append("直流调压器不能作为整流模块计入")
                continue
            if len(items) >= 512:
                issues.append("模块数超过单次枚举上限")
                break
            items.append((_source(shelf) or clean(shelf.get("Id")), item))
    serials = Counter(clean(m.get("SerialNumber")) for _, m in items)
    children = [_module(client, f"{label}/{i:02d}", shelf, m, serials[clean(m.get("SerialNumber"))] > 1)
                for i, (shelf, m) in enumerate(items, 1)]
    statuses = parent_health | {r["status"] for r in children}
    if issues or not children:
        statuses.add("UNKNOWN")
    status = next((state for state in ("FAIL", "UNKNOWN", "WARN") if state in statuses), "PASS")
    count = len(children)
    d = _fields(shelves[0]) if len(shelves) == 1 else {}
    d.update(expected=count if count and not issues else None, observed=count,
             passed=sum(r["status"] == "PASS" for r in children), shelves=len(shelves),
             parent_statuses=sorted(parent_health))
    note = f"电源框 {label}，读取 {count} 个整流模块"
    if "FAIL" in parent_health:
        note += "，电源框或供电子系统报告严重告警或电源关闭"
    if issues:
        note += "，" + "，".join(dict.fromkeys(issues))
    elif not children:
        note += "，没有可用的模块记录"
    elif "FAIL" not in parent_health and parent_health - {"PASS"}:
        note += "，电源框健康状态待核对"
    return [dict(device=label, status=status, summary=note, details=d), *children]


def probe(client, label):
    """Query a dedicated shelf controller, one upstream feed, or an explicit rack meter."""
    doc = client.get(client.path)
    if label in ("A", "B", "W"):
        return _meter(client, label, doc)
    return _inventory(client, label, doc)
