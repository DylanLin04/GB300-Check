"""Read the switch controllers and BlueField BMCs independently of the compute OS."""
import re
from urllib.parse import urlsplit

from .readonly import ROOT, ReadError, clean


def _obj(value):
    return value if isinstance(value, dict) else {}


def _source(doc):
    ref = clean(doc.get("@odata.id"))
    try:
        path = urlsplit(ref).path
    except ValueError:
        return ""
    return path.rstrip("/") if re.fullmatch(r"/redfish/v1/[A-Za-z0-9._~/-]+", path) else ""


def _link(doc, key):
    return doc.get(key) or _obj(doc.get("Links")).get(key)


def _identity(doc):
    return " ".join(clean(doc.get(k)) for k in ("Model", "Name", "Id", "PartNumber"))


def _details(doc):
    status = _obj(doc.get("Status"))
    ident = doc.get("Id")
    fields = dict(id=str(ident) if type(ident) is int and ident >= 0 else clean(ident),
                  source=_source(doc), model=clean(doc.get("Model")) or clean(doc.get("PartNumber")),
                  serial=clean(doc.get("SerialNumber")), part_number=clean(doc.get("PartNumber")),
                  firmware=clean(doc.get("FirmwareVersion")), power_state=clean(doc.get("PowerState")),
                  state=clean(status.get("State")), health=clean(status.get("Health")),
                  rollup=clean(status.get("HealthRollup")), switch_type=clean(doc.get("SwitchType")))
    if fields["serial"].lower() in ("unspecified serial number", "to be filled by o.e.m.", "default string"):
        fields["serial"] = ""
    if type(doc.get("TotalSwitchPorts")) is int:
        fields["port_count"] = doc["TotalSwitchPorts"]
    return fields


def _one(items, name):
    if len(items) != 1:
        raise ReadError(f"{name}匹配 {len(items)} 项，请核对目标并指定单台设备的 Redfish 资源路径",
                        "prerequisite" if items else "unsupported")
    return items[0]


def _row(device, title, data, *, chip=False, missing="", fault="", warning=""):
    health = {data["health"], data["rollup"]}
    if fault or health & {"Critical", "Error"} or data["power_state"] == "Off":
        state, note = "FAIL", fault or "报告严重告警或电源关闭"
    elif warning or "Warning" in health:
        state, note = "WARN", warning or "设备报告告警"
    elif missing:
        state, note = "UNKNOWN", missing
    elif (health - {"OK", ""} or "OK" not in health
          or data["state"] != "Enabled" or data["power_state"] not in ("", "On")):
        state, note = "UNKNOWN", "未确认健康状态、启用状态或供电状态"
    elif chip and not data["id"]:
        state, note = "UNKNOWN", "缺少芯片 ID"
    elif not chip and not (data["model"] and data["serial"]):
        state, note = "UNKNOWN", "缺少型号、部件号或序列号"
    else:
        state, note = "PASS", "已启用，健康状态正常"
    return dict(device=device, status=state, summary=f"{title}，{note}", details=data)


def _bf(doc):
    name = _identity(doc).replace("_", " ")
    return bool(re.search(r"bluefield|\b(?:dpu|bf-?3|b3240)\b", name, re.I)
                and not re.search(r"\b(bmc|erot)\b", name, re.I))


def _related(client, refs, collection):
    # Redfish Links usually contains arrays. Some versions use a single link.
    if isinstance(refs, dict) and re.fullmatch(ROOT + collection + "/[^/]+", _source(refs)):
        refs = [refs]
    return client.members(refs)


def _bluefield(client, label):
    # Card1 is the DPU card. Neither Bluefield_BMC nor an EthernetInterface
    # provides the Arm subsystem's state.
    path = client.path
    card = {}
    if path == ROOT:
        systems = client.members(ROOT + "Systems")
        system = _one([s for s in systems if _bf(s)], "BlueField 系统")
    elif re.fullmatch(ROOT + "Chassis/[^/]+", path):
        card = client.get(path)
        refs = _link(card, "ComputerSystems")
        if not refs:
            raise ReadError("卡记录未关联 DPU 系统，请指定 Systems/Bluefield")
        system = _one(_related(client, refs, "Systems"), "卡关联的 DPU 系统")
    elif re.fullmatch(ROOT + "Systems/[^/]+", path):
        system = client.get(path)
    else:
        raise ReadError("请填写独立 DPU 管理地址或指定 Systems/Bluefield", "prerequisite")
    if not _bf(system) or system.get("SystemType") in ("Virtual", "OS", "Composed"):
        raise ReadError("资源不是可识别的 BlueField DPU 系统，请核对独立管理地址", "prerequisite")
    d = _details(system)
    d.update(bios=clean(system.get("BiosVersion")), arm=clean(_obj(system.get("BootProgress")).get("OemLastState")),
             boot=clean(_obj(system.get("BootProgress")).get("LastState")))
    card_problem = ""
    if not card:
        refs = _link(system, "Chassis")
        if refs or (path == ROOT and not (d["model"] and d["serial"])):
            try:
                cards = _related(client, refs or ROOT + "Chassis", "Chassis")
                card = _one([c for c in cards if clean(c.get("ChassisType")) == "Card" and _bf(c)],
                            "BlueField 主卡")
            except ReadError as exc:
                card_problem = str(exc)
    missing = fault = warning = ""
    if card:
        c = _details(card)
        if card.get("ChassisType") != "Card" or not _bf(card):
            raise ReadError("未确认其为 BlueField 主卡，请核对 Chassis/Card1", "prerequisite")
        d.update(card_source=c["source"], card_state=c["state"], card_health=c["health"],
                 card_rollup=c["rollup"], card_power=c["power_state"], system_serial=d["serial"])
        for key in ("model", "serial", "part_number"):
            d[key] = c[key] or d[key]
        if not d["firmware"]:
            d["firmware"] = c["firmware"]
        if c["power_state"] == "Off" or {c["health"], c["rollup"]} & {"Critical", "Error"}:
            fault = "主卡报告严重告警或电源关闭"
        elif "Warning" in (c["health"], c["rollup"]):
            warning = "主卡报告告警"
        elif (c["state"] != "Enabled" or c["power_state"] not in ("", "On")
              or "OK" not in (c["health"], c["rollup"]) or {c["health"], c["rollup"]} - {"", "OK"}):
            missing = "主卡健康或启用状态未确认"
        if not d["state"] and not d["health"] and not d["rollup"] and d["arm"] == "OsIsRunning":
            # Some controllers report Arm boot progress and only expose Status on Card1.
            d.update(state=c["state"], health=c["health"], rollup=c["rollup"], status_source="Card1")
    elif card_problem:
        d["card_query"] = card_problem
        missing = "未能核对关联主卡，" + card_problem
    if re.search(r"bluefield[ -]?[124-9]\b", d["model"], re.I):
        fault = "主卡型号与 BlueField-3 不符"
    if d["arm"] in ("OsCrashDumpInProgress", "OsCrashDumpIsComplete",
                    "FWFaultCrashDumpInProgress", "FWFaultCrashDumpIsComplete"):
        fault = "DPU 系统或固件报告崩溃转储"
    elif d["arm"] and d["arm"] != "OsIsRunning":
        missing = "Arm 系统尚未确认正常运行"
    return _row(label, "BF3 内部状态", d, missing=missing, fault=fault, warning=warning)


def _nv(doc):
    return bool(re.search(r"nv[ -]?(switch|link)|switch[ _-]?tray", _identity(doc), re.I))


def _switch(doc, protocol):
    kind = clean(doc.get("SwitchType"))
    if kind and kind != "OEM":
        return kind == protocol
    if protocol == "NVLink":
        return _nv(doc) and doc.get("ProcessorType") not in ("GPU", "CPU")
    return bool(re.search(r"ethernet[ _-]?switch|spectrum|\bSN[0-9]{4}", _identity(doc), re.I))


def _fabrics(client, protocol):
    switches = []
    for fabric in client.members(ROOT + "Fabrics"):
        if fabric.get("FabricType") not in (None, "OEM", protocol):
            continue
        ref = _link(fabric, "Switches")
        if ref:
            try:
                switches.extend(client.members(ref))
            except ReadError as exc:
                raise ReadError(str(exc), exc.reason, switches + exc.partial) from None
    return switches


def _oob(client, label):
    path = client.path
    if path == ROOT:
        try:
            candidates = [s for s in _fabrics(client, "Ethernet") if _switch(s, "Ethernet")]
        except ReadError as exc:
            if exc.reason != "unsupported" or exc.partial:
                raise
            candidates = []
        if not candidates:
            candidates = [c for c in client.members(ROOT + "Chassis")
                          if c.get("ChassisType") == "NetworkingSwitch" or _switch(c, "Ethernet")]
        doc = _one(candidates, "以太网交换机")
    elif re.fullmatch(ROOT + r"(?:Fabrics/[^/]+/Switches|Chassis)/[^/]+", path):
        doc = client.get(path)
    else:
        raise ReadError("请填写带外交换机管理地址或指定 Switches 成员路径", "prerequisite")
    if (_nv(doc) or doc.get("SwitchType") not in (None, "Ethernet", "OEM")
            or not (_switch(doc, "Ethernet") or doc.get("ChassisType") == "NetworkingSwitch")):
        raise ReadError("没有识别到带外以太网交换机，请核对管理地址和 SwitchType", "prerequisite")
    return _row(label, "带外交换机", _details(doc))


def _parents(client, doc):
    links = _link(doc, "Chassis")
    if not links:
        return set()
    try:
        return {client._ref(_obj(entry).get("@odata.id")) for entry in (links if isinstance(links, list) else [links])}
    except ReadError:
        return {""}  # A foreign or malformed reverse link cannot establish ownership.


def _chips(client, tray):
    # A collection linked by this chassis is scoped to the tray. A shared fabric
    # is not: explicit chassis targets must match the reverse link there.
    for name in ("Switches", "Processors"):
        ref = _link(tray, name)
        if ref:
            return client.members(ref), True
    if _link(tray, "ComputerSystems"):
        children = []
        try:
            for system in _related(client, _link(tray, "ComputerSystems"), "Systems"):
                ref = _link(system, "Processors")
                if ref:
                    children.extend(c for c in client.members(ref) if _switch(c, "NVLink"))
        except ReadError as exc:
            if exc.reason != "unsupported" or children or exc.partial:
                raise
        if children:
            return children, True
    return _fabrics(client, "NVLink"), False


def _nvlink(client, label):
    if client.path == ROOT:
        trays = client.members(ROOT + "Chassis")
        candidates = [c for c in trays if _nv(c) and c.get("ChassisType") not in ("Component", "Card", "Module")]
        tray = _one(candidates or trays, "NVSwitch 托盘")
    elif re.fullmatch(ROOT + "Chassis/[^/]+", client.path):
        tray = client.get(client.path)
    else:
        raise ReadError("请填写 NVSwitch 托盘管理地址或指定对应 Chassis 成员路径", "prerequisite")
    if tray.get("ChassisType") in ("Component", "Card", "Module") and not _nv(tray):
        raise ReadError("目标未识别为独立交换托盘，请核对 Chassis 地址", "prerequisite")
    d = _details(tray)
    target = d["source"] or (client.path if client.path != ROOT else ROOT + "Chassis/" + d["id"])
    error = None
    scoped = bool(_link(tray, "Switches") or _link(tray, "Processors"))
    try:
        resources, scoped = _chips(client, tray)
    except ReadError as exc:
        resources, error = exc.partial, exc
    chips, alarms = [], []
    for resource in resources:
        parents = _parents(client, resource)
        if not _switch(resource, "NVLink") or (parents and parents != {target}):
            continue
        if not parents and not scoped and client.path != ROOT:
            continue
        details = _details(resource)
        chips.append(details)
        if ((scoped or parents == {target})
                and (details["power_state"] == "Off" or {details["health"], details["rollup"]} & {"Critical", "Error"})):
            alarms.append({k: details[k] for k in ("id", "source", "health", "rollup", "power_state")})
    if not chips and not _nv(tray):
        raise error or ReadError("无法确认目标是 NVSwitch 交换托盘", "prerequisite")
    d["asic_count"] = len(chips)
    chips.sort(key=lambda x: x["id"])
    repeated = False
    for key in ("id", "source"):
        values = [item[key] for item in chips if item[key]]
        if len(values) != len(set(values)):
            repeated = True
    fault = ""
    if alarms and (len(chips) > 2 or repeated):
        d["asic_alarms"] = alarms
        fault = "关联 ASIC 报告严重告警或电源关闭，槽位归属待核实"
    rows = [_row(label, "NVSwitch 交换托盘", d, fault=fault)]
    for i in range(2):
        device = f"{label}/{i+1}"
        if len(chips) > 2 or repeated:
            note = "交换 ASIC 标识重复" if repeated else "超过两颗芯片，无法确认所属托盘"
            rows.append(dict(device=device, status="UNKNOWN", summary=note, details={"count": len(chips)}))
        elif i < len(chips):
            rows.append(_row(device, "交换 ASIC", chips[i], chip=True, missing=str(error) if error else ""))
        else:
            reason = error.reason if error else "unsupported" if not chips else ""
            note = str(error) if error else "未取得该托盘的两颗 NVLink 交换芯片，请核对 Switches 关联"
            rows.append(dict(device=device, status="SKIP" if reason else "UNKNOWN", summary=note,
                             details={"skip_reason": reason} if reason else {}))
    return rows


def probe(client, label):
    """Return one independently managed device, plus two chip slots per NVLink tray."""
    if label.startswith("NV"):
        return _nvlink(client, label)
    if label.startswith("OOB"):
        return [_oob(client, label)]
    if label.startswith("BF"):
        return [_bluefield(client, label)]
    raise ReadError("设备编号无效", "prerequisite")
