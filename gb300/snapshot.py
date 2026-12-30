"""Combine site exports without inferring permission, health or a new capture time."""
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import re
import stat

from .preflight import TRAYS
from .rack import ROLES, _text


def _time(value):
    try:
        stamp = datetime.fromisoformat(_text(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp > datetime.now(timezone.utc):
            raise ValueError
        return stamp
    except (ValueError, OverflowError) as exc:
        raise ValueError("需要带时区的实采时间，不能使用未来时间") from exc


def _identity(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    valid = stat.S_ISDIR(info.st_mode) if directory else regular
    if not valid:
        raise ValueError("管理快照必须使用普通目录及文件，不允许链接")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verify_source(value, rack_id, stamps):
    if isinstance(value, list):
        for child in value:
            _verify_source(child, rack_id, stamps)
    elif isinstance(value, dict):
        if value.get("example", False) is not False or value.get("rack_id", rack_id) != rack_id:
            raise ValueError("分项快照不得混用不同机柜或示例数据")
        if "captured_at" in value:
            stamps.append(value["captured_at"])
        for child in value.values():
            _verify_source(child, rack_id, stamps)


def _source_times(data):
    supplied = data.get("source_times")
    if not isinstance(supplied, dict) or "rack" not in supplied or supplied.keys() - {"rack", *ROLES}:
        raise ValueError("分项快照缺少 rack 采集时间或包含未知来源")
    stamps = {name: _time(value) for name, value in supplied.items()}
    if min(stamps.values()) != _time(data.get("captured_at")):
        raise ValueError("整柜采集时间必须是分项记录中最早的时间")
    for role in ROLES:
        if not data.get(role):
            continue
        if role not in stamps:
            raise ValueError(role + " 缺少对应的分项采集时间")
        nested = []
        _verify_source(data[role], data.get("rack_id"), nested)
        if any(_time(value) < stamps[role] for value in nested):
            raise ValueError(role + " 的分项采集时间晚于设备记录")
    return stamps


def validate_times(previous, current):
    """Validate initial component clocks or a changed export from the same sources."""
    new = _source_times(current)
    if previous is None:
        return
    old = _source_times(previous)
    if new.keys() != old.keys():
        raise ValueError("分项快照来源发生变化")
    if any(new[key] < old[key] for key in old):
        raise ValueError("分项快照的采集时间倒退")
    if new == old:
        raise ValueError("快照变化后至少一项实采时间必须递增")
    missing = object()
    before, after = previous.get("rack_w", missing), current.get("rack_w", missing)
    if (type(before) is not type(after) or before != after) and new["rack"] <= old["rack"]:
        raise ValueError("功率变化时 rack.json 采集时间必须递增")


def read(path, load):
    """Read the original file, or rack.json plus one optional file per component."""
    if path is None:
        return {}
    path = Path(path)
    if not path.is_dir():
        before = _identity(path)
        if before is None:
            raise FileNotFoundError(path)
        result = load(path)
        if before != _identity(path):
            raise ValueError("管理快照在读取期间发生变化")
        return result

    directory = _identity(path, directory=True)
    sources = {key: path / (key + ".json") for key in ("rack", *ROLES)}
    before = {name: _identity(file) for name, file in sources.items()}
    if before["rack"] is None:
        raise ValueError("分项快照目录缺少 rack.json")
    docs = {}
    for name, file in sources.items():
        if before[name] != _identity(file):
            raise ValueError("读取前分项快照已被替换，请等待本轮导出完成")
        if before[name] is not None:
            docs[name] = load(file)
    if (any(before[name] != _identity(file) for name, file in sources.items())
            or directory != _identity(path, directory=True)):
        raise ValueError("分项快照在读取期间发生变化，请等待本轮导出完成")

    result = dict(docs["rack"])
    rack_id = _text(result.get("rack_id"))
    if not rack_id or rack_id != result["rack_id"] or {"source_times", *ROLES}.intersection(result):
        raise ValueError("rack.json 请填写实际机柜编号，各类设备清单另存同名文件")
    source_times = {}
    for key, data in docs.items():
        if data.get("rack_id") != rack_id or "captured_at" not in data:
            raise ValueError(key + ".json 缺少同一机柜编号或采集时间")
        stamps = []
        _verify_source(data, rack_id, stamps)
        source_times[key] = min(stamps, key=_time)
        if key != "rack" and (data.keys() - {"rack_id", "captured_at", "example", key}
                              or not isinstance(data.get(key), list)
                              or not all(isinstance(row, dict) for row in data[key])):
            raise ValueError(key + ".json 只能包含归属、采集时间和同名设备数组")
    for key in ROLES:
        # Missing evidence stays visible as an empty inventory, including BMC.
        result[key] = docs[key][key] if key in docs else []
    result["source_times"] = source_times
    result["captured_at"] = min(source_times.values(), key=_time)
    return result


def _device(row):
    data = row.get("details", {})
    item = {key: _text(data.get(key)) or None for key in ("model", "serial", "firmware")}
    health = _text(data.get("health"))
    rollup = _text(data.get("rollup"))
    item["health"] = next((s for s in ("Critical", "Error", "Warning") if s in (health, rollup)), None)
    if (row.get("status") == "PASS" and health == "OK" and rollup in ("", "OK")
            and data.get("state") in ("Enabled", "StandbySpare")):
        item["health"] = "OK"
    return item


def _controller(tray, host):
    rows = [row for row in tray["rows"] if row.get("section") == "redfish"]
    if any(row.get("tray") != tray["tray"] for row in rows):
        raise ValueError("带外记录的托盘编号不一致")
    managers = [r for r in rows if re.fullmatch(r"Managers[0-9]+", r["device"])]
    candidates = [r for r in managers if r["details"].get("manager_type") == "BMC"]
    systems = [r for r in rows if re.fullmatch(r"Systems[0-9]+", r["device"])]
    manager = (candidates[0] if len(candidates) == 1 and
               all(_text(r["details"].get("manager_type")) for r in managers) else {})
    item = _device(manager)
    item["host"] = host
    power = systems[0]["details"].get("power_state") if len(systems) == 1 else None
    item["power_state"] = {"On": "ON", "Off": "OFF"}.get(power)
    item["fru"] = []
    for row in rows:
        if (re.fullmatch(r"(Chassis|Processors|Memory|Storage|Drives|NetworkInterfaces|PCIeDevices)[0-9]+",
                         row["device"]) and row["details"].get("replaceable") is True):
            child = _device(row)
            child["id"] = _text(row["details"].get("id")) or None
            item["fru"].append(child)
    complete = (all(item.values()) and all(child["model"] and child["serial"] and child["health"] == "OK"
                                          for child in item["fru"])
                and all(r.get("status") == "PASS" for r in tray["rows"]))
    if item["health"] == "OK" and not complete:
        item["health"] = None
    return item


def bmc_export(rack_id, trays):
    """Project only verified Redfish fields, preserving the oldest start time."""
    if not _text(rack_id) or rack_id != rack_id.strip():
        raise ValueError("写出 bmc.json 需要真实机柜编号")
    indexed = {t["tray"]: t for t in trays}
    if len(trays) != len(TRAYS) or set(indexed) != set(TRAYS):
        raise ValueError("带外导出需要 T01 至 T18 各一份记录")
    first = min((t.get("started") for t in trays), key=_time)
    hosts = {key: _text(t.get("host")) for key, t in indexed.items()}
    counts = Counter(h.lower() for h in hosts.values())
    devices = []
    for key in TRAYS:
        host = hosts[key]
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host)
                or host.startswith("192.0.2.") or counts[host.lower()] != 1):
            host = None
        devices.append(_controller(indexed[key], host))
    return {"rack_id": rack_id, "captured_at": first, "bmc": devices}
