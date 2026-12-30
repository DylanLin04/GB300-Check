"""Read the rack's independent controllers and retain per-device, timestamped evidence."""
import base64
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import re
import time

from . import readonly, targets, specs
from .worker import stamp

NAMES = {"nvlink": "NVSwitch 交换托盘", "nvlink_asics": "交换 ASIC", "oob": "OOB 交换机",
         "bf3": "BF3 内部状态", "psu": "整流模块", "rack_w": "整柜输入功率", "power": "双路供电"}
MODULES = ("02_comm_nvlink", "03_power", "08_network")


def _gap(label, note, reason="prerequisite"):
    return dict(device=label, status="SKIP" if reason else "UNKNOWN", summary=note,
                details={"skip_reason": reason} if reason else {})


def _check_response(items, name, auth):
    if (not isinstance(items, list) or not items or items[0]["device"] != name or
            len({r["device"] for r in items}) != len(items)):
        raise ValueError
    for row in items:
        if (row["status"] not in ("SKIP", "PASS", "WARN", "UNKNOWN", "FAIL")
                or not isinstance(row["details"], dict) or not isinstance(row["summary"], str)
                or not re.fullmatch(name + r"(/[0-9]{1,3})?", row["device"])):
            raise ValueError
    # A device may reflect a Basic header in a field such as Model. Never archive it.
    text = json.dumps(items, ensure_ascii=False, allow_nan=False)
    text.encode("utf-8")
    if auth:
        basic = base64.b64encode(":".join(auth).encode()).decode()
        secret = json.dumps(auth[1], ensure_ascii=False)
        if basic in text or (secret[1:-1] if len(auth[1]) >= 4 else secret) in text:
            raise readonly.ReadError("响应中含认证内容，已丢弃", "")
    return items


def _one(plan, auth, label):
    endpoint = plan.endpoints.get(label)
    if not endpoint:
        return [_gap(label, plan.note(label))]
    url, group = endpoint
    login = auth.get(group)
    try:
        if group is None:
            from . import cumulus
            records = cumulus.probe(url[6:], label)
        else:
            if not login:
                return [_gap(label, "未输入该组只读凭据，请从交互终端运行", "permission")]
            if label.startswith(("NV", "OOB", "BF")):
                from .switches import probe
            else:
                from .supply import probe
            with closing(readonly.Client(url, *login, ca_file=plan.ca)) as client:
                records = probe(client, label)
        return _check_response(records, label, login)
    except readonly.ReadError as exc:
        return [_gap(label, str(exc), exc.reason)]
    except Exception as exc:
        # Do not include a response, login or traceback in logs.
        return [_gap(label, f"读取或解析管理资源异常（{type(exc).__name__}），请核对接口", "")]


def _unknown(row, note):
    if row["status"] not in ("FAIL", "SKIP"):
        row.update(status="UNKNOWN", summary=row["summary"] + "，" + note)


def _identities(records, trays):
    # A name or IP alias is not an independent physical device.
    serials = defaultdict(list)
    for row in records.values():
        name = row["device"]
        serial = readonly.clean(row["details"].get("serial"))
        if ((name.startswith(("NV", "BF", "OOB")) and "/" not in name)
                or (name.startswith("PS") and "/" in name)):
            if serial:
                serials[serial.lower()].append(row)
            elif row["status"] == "PASS":
                _unknown(row, "缺少序列号，无法确认设备唯一")
    affected_shelves = set()
    for entries in serials.values():
        if len(entries) > 1:
            for row in entries:
                if row["device"].startswith("PS"):
                    affected_shelves.add(row["device"].split("/")[0])
                _unknown(row, "管理设备序列号重复，请核对位置和地址")
                if row["device"].startswith("NV"):
                    for i in (1, 2):
                        _unknown(records[row["device"] + f"/{i}"], "所属交换托盘重复")
    # Per-controller totals precede the rack-wide identity check. Recount the
    # affected shelves so their own rows agree with the rack and module rows.
    passed = Counter(name.split("/")[0] for name, r in records.items()
                     if name.startswith("PS") and "/" in name and r["status"] == "PASS")
    for name in targets.SHELVES:
        if name in records and "passed" in records[name]["details"]:
            shelf = records[name]
            shelf["details"]["passed"] = passed[name]
            if name in affected_shelves:
                _unknown(shelf, "整流模块序列号重复，请核对各电源框和槽位")
            shelf["summary"] += f"，通过 {passed[name]} 个"
    chips = defaultdict(list)
    for name, row in records.items():
        data = row["details"]
        if name.startswith("NV") and "/" in name and data.get("source"):
            host = data.get("host")
            origin = readonly.location("https://" + host)[0] if host else None
            chips[origin, data["source"]].append(row)
    for entries in chips.values():
        if len(entries) > 1:
            for row in entries:
                _unknown(row, "多个槽位指向相同的交换 ASIC")
    for name in targets.FIXED["BF"]:
        if name not in records:
            continue
        row, i = records[name], int(name[2:]) - 1
        row["details"]["tray"] = f"T{i+1:02d}"
        if len(trays) == 18:
            ids = {readonly.clean(r["details"].get("serial")).lower() for r in trays[i]["rows"]
                   if r["section"] == "network" and r["details"].get("role") == "bf3"} - {""}
            serial = readonly.clean(row["details"].get("serial")).lower()
            if ids and serial and ids != {serial}:
                _unknown(row, "与对应计算托盘的 BF3 序列号不一致，请核对地址映射")


def _overall(rows):
    counts = Counter(r["status"] for r in rows)
    if not rows or counts["SKIP"] == len(rows):
        return "SKIP"
    if counts["FAIL"]:
        return "FAIL"
    if counts["UNKNOWN"] or counts["SKIP"]:
        return "UNKNOWN"
    return "WARN" if counts["WARN"] else "PASS"


def _save(ctx, row, **facts):
    key = "controller_" + row["device"].replace("/", "_")
    ctx.raw[key] = dict(row, **facts)
    ctx.add("management", row["device"], row["status"], row["summary"], row["details"], key)


def _total(ctx, category, rows, expected, extra=(), missing=""):
    state = _overall([*rows, *extra])
    passed = sum(r["status"] == "PASS" for r in rows)
    absent = [r["device"] for r in rows if r["status"] != "PASS"]
    note = f"{NAMES[category]}通过 {passed}/{expected}"
    if missing:
        note += "，" + missing
    elif absent:
        note += "，请核对 " + "、".join(absent[:10]) + (" 等" if len(absent) > 10 else "")
    if len(rows) != expected and state not in ("FAIL", "SKIP"):
        state = "UNKNOWN"
    if state == "SKIP" and not missing:
        note += "，未取得管理数据，请查看对应设备记录"
    _save(ctx, dict(device=category, status=state, summary=note,
                    details=dict(passed=passed, expected=expected, category=NAMES[category],
                                 observed=len(rows), **({"skip_reason": "prerequisite"} if state == "SKIP" else {}))),
          members=[r["device"] for r in (*rows, *extra)])


def _power(ctx, plan, rows, times):
    feeds = [rows["A"], rows["B"]]
    members = [r for name, r in rows.items() if name.startswith("PS") and "/" in name]
    shelves = [rows[key] for key in plan.shelves()]
    count = plan.psu_count or "?"
    missing = "" if len(members) == count else f"读到 {len(members)} 条，请核对全部电源框和模块数量"
    _total(ctx, "psu", members, count, shelves, missing)
    _total(ctx, "power", feeds, 2)
    # A separately configured total always has precedence. Never add a total to a feed.
    sources = [rows["W"]] if "W" in rows else feeds
    state = _overall(sources)
    watts = [r["details"].get("watts") for r in sources]
    origin = "整柜总表 W" if len(sources) == 1 else "A、B 两路输入有功功率之和"
    value = None
    if state in ("PASS", "WARN") and all(type(v) in (int, float) and 0 <= v < 1e15 for v in watts) and sum(watts) > 0:
        if len(sources) == 2 and abs(times["A"] - times["B"]) > 10:
            note = "A、B 读数采集相隔超过 10 秒，不合计"
            state = "UNKNOWN"
        else:
            value = sum(watts)
            note = f"{value:g} W（{origin}）"
    else:
        note = f"{origin}未取得完整有效读数"
        if state != "SKIP" and not ("W" in rows and state == "FAIL"):
            state = "UNKNOWN"
    _save(ctx, dict(device="rack_w", status=state, summary="整柜输入功率，" + note,
                    details=dict(value=value, category=NAMES["rack_w"], method=origin,
                                 **({"skip_reason": "prerequisite"} if state == "SKIP" else {}))),
          members=[r["device"] for r in sources])


def _distinguish_circuits(plan, records):
    seen = defaultdict(list)
    for name in ("A", "B", "W"):
        if name in records and name in plan.endpoints:
            origin, path = readonly.location(plan.endpoints[name][0])
            d = records[name]["details"]
            resource = (d.get("source") or path).rstrip("/")
            if not re.search(r"/(Mains|Sensors)/[^/]+$", resource):
                _unknown(records[name], "缺少可唯一定位的输入资源，请填写完整资源路径")
            seen[origin, resource].append(name)
    for entries in seen.values():
        if len(entries) > 1:
            for name in entries:
                _unknown(records[name], "解析到相同回路，不能作为不同输入重复计量")


def prepare(folder, modules):
    plan = targets.parse(folder)
    names = []
    if MODULES[0] in modules:
        names.extend(targets.FIXED["NV"])
    if MODULES[2] in modules:
        names.extend(targets.FIXED["OOB"] + targets.FIXED["BF"])
    if MODULES[1] in modules:
        # Start both feeds together so even a slow switch cannot skew the sum.
        names = ["A", "B"] + (["W"] if "W" in plan.endpoints or "W" in plan.errors else []) + list(plan.shelves()) + names
    plan.endpoints = {name: plan.endpoints[name] for name in names if name in plan.endpoints}
    return plan, names, targets.credentials(plan)


def collect(ctx, prepared, modules, trays):
    plan, names, login = prepared
    if not names:
        return
    if plan.missing and not plan.issues:
        print("独立设备", plan.missing, flush=True)
        for key, title in NAMES.items():
            if specs.row_module({"section": "management", "device": key}) in modules:
                _save(ctx, dict(_gap(key, title + "，" + plan.missing),
                                details={"category": title, "skip_reason": "prerequisite"}))
        return
    for i, note in enumerate(plan.issues, 1):
        _save(ctx, _gap(f"config{i}", note, ""))
    print("只读查询独立设备，按管理地址逐项记录。", flush=True)
    records, times, evidence = {}, {}, {}

    def query(label):
        started = stamp()
        items = _one(plan, login, label)
        return items, started, stamp(), time.monotonic()

    with ThreadPoolExecutor(max_workers=3) as pool:
        for label, (items, start, end, when) in zip(names, pool.map(query, names)):
            times[label] = when
            endpoint = plan.endpoints.get(label)
            host = endpoint[0].split("/")[2] if endpoint else ""
            evidence[label] = dict(started=start, finished=end, target=endpoint[0] if endpoint else "")
            for r in items:
                r["details"].update(host=host, captured_at=end)
                records[r["device"]] = r
            if label.startswith("NV"):
                for i in (1, 2):
                    key = label + f"/{i}"
                    if key not in records:
                        records[key] = _gap(key, label + " 未取得该颗 ASIC 的记录，" + items[0]["summary"],
                                            items[0]["details"].get("skip_reason", ""))
            print(label, items[0]["status"], flush=True)
    login.clear()
    _identities(records, trays)
    _distinguish_circuits(plan, records)
    for label, row in records.items():
        _save(ctx, row, **evidence[label.split("/")[0]])
    for group, key in (("NV", "nvlink"), ("OOB", "oob"), ("BF", "bf3")):
        if targets.FIXED[group][0] in records:
            items = [records[k] for k in targets.FIXED[group]]
            _total(ctx, key, items, len(items))
            if group == "NV":
                chips = [records[f"{k}/{i}"] for k in targets.FIXED[group] for i in (1, 2)]
                _total(ctx, "nvlink_asics", chips, 18)
    if "A" in records:
        _power(ctx, plan, records, times)
