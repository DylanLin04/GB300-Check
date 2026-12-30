"""GB300 NVL72 rack identity, slot coverage and optional delivery BOM."""
import datetime as dt
import ipaddress
import re
from collections import Counter

TRAYS = tuple(f"T{i:02d}" for i in range(1, 19))


def index_rows(rows):
    return {(r["section"], r["device"]): r for r in rows}


def _unavailable(row):
    return (row.get("status") == "SKIP" and
            row["details"].get("skip_reason") in ("missing_tool", "permission", "unsupported") and
            bool(row["details"].get("skip_note")))


def pairs(network, idx):
    # Pair adjacent trays from T01/T02 through T17/T18 without network discovery.
    if not network:
        return {}
    if len(network) > 6:
        raise ValueError("network 最多配置 4 条 rdma 和 2 条 tcp 轨道")
    roles, seen, result = Counter(), set(), {}
    for row in network:
        if not isinstance(row, dict) or row.get("kind") not in ("rdma", "tcp") or not isinstance(row.get("interface"), str):
            raise ValueError("network 需要有效的接口名和 rdma 或 tcp 类型")
        role, iface, addresses = row["kind"], row["interface"], row.get("addresses")
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", iface)
                or iface in result or not isinstance(addresses,list) or len(addresses) != 18):
            raise ValueError("network 接口重复或地址不全")
        ips = [ipaddress.ip_address(v) for v in addresses if isinstance(v,str) and "%" not in v]
        if (len(ips) != 18 or len({v.version for v in ips}) != 1 or any(
                v.is_unspecified or v.is_loopback or v.is_multicast or v.is_reserved or
                v in ipaddress.ip_network("192.0.2.0/24") or v in ipaddress.ip_network("198.51.100.0/24")
                or v in ipaddress.ip_network("203.0.113.0/24") for v in ips)):
            raise ValueError("network 包含示例地址、非单播或协议族不符")
        seen.update(ips)
        roles[role] += 1
        result[iface] = dict(src=str(ips[idx]), dst=str(ips[idx ^ 1]), role={"rdma":"cx8", "tcp":"bf3"}[role])
    if len(seen) != 18 * len(network) or roles["rdma"] > 4 or roles["tcp"] > 2:
        raise ValueError("接口 IP 不得重复，rdma 最多 4 条，tcp 最多 2 条")
    return result


def compare(rows, site, tray):
    """Only exact, declared field matches count. Unavailable is never zero."""
    by = index_rows(rows)
    additions = []
    def check(section, dev, field, wanted):
        row = by.get((section, dev), {})
        actual = row.get("details", {}).get(field)
        state = "UNKNOWN" if actual in ("", None) else "PASS" if actual == wanted else "FAIL"
        additions.append(dict(tray=tray, section="baseline", device=f"{section}/{dev}/{field}", status=state,
            summary=f"清单 {wanted}，实测 {actual if actual not in (None,'') else '未知'}",
            details={"expected":wanted, "observed":actual}, evidence=row.get("evidence", [])))
    fw = site.get("firmware", {})
    for kind, section, dev, field in (("bios","host","system","firmware"), ("bmc","bmc","controller","firmware"),
                                      ("ofed","software","ofed","version")):
        if fw.get(kind):
            check(section, dev, field, fw[kind])
    if fw.get("imex"):
        packages = by.get(("software", "packages"), {})
        installed = packages.get("details", {}).get("packages") or {}
        observed = {name: value for name, value in installed.items()
                    if re.fullmatch(r"nvidia-imex(?:-[0-9]+(?:-server)?)?", name) and value}
        state = ("UNKNOWN" if not observed else
                 "PASS" if set(observed.values()) == {fw["imex"]} else "FAIL")
        additions.append(dict(tray=tray, section="baseline", device="software/packages/imex", status=state,
                              summary=f"IMEX 清单 {fw['imex']}，实测 {observed or '未知'}",
                              details={"expected": fw["imex"], "observed": observed},
                              evidence=packages.get("evidence", [])))
    for (section, dev), row in by.items():
        details = row["details"]
        if section == "gpu" and re.fullmatch("GPU[0-3]", dev):
            for field in ("driver","vbios"):
                if fw.get(field):
                    check(section, dev, field, fw[field])
        if section in ("disk","network") and dev != "inventory":
            name = details.get("role" if section == "network" else "model")
            if fw.get(name):
                check(section, dev, "firmware", fw[name])
    for rule in site.get("expected", []):
        if rule.get("tray","*") in (tray,"*"):
            check(rule["section"], rule["device"], rule["field"], rule["value"])
    rows.extend(additions)


def coverage(ctx, trays, offline=()):
    # Only an explicitly scoped run with matching BMC OFF evidence can exclude
    # a maintenance slot. A failed SSH connection never lowers the target.
    n_trays = len(TRAYS) - len(offline)
    def tally(key, values, n, unique=False):
        n = n // len(TRAYS) * n_trays
        vals = [v for v in values if v not in (None, "")]
        repeated = [k for k, num in Counter(vals).items() if num > 1] if unique else []
        state = "FAIL" if repeated or len(vals) > n else "UNKNOWN" if len(vals) != n else "PASS"
        ctx.add("rack", key, state, f"{key} 已识别 {len(vals)}/{n}" + ("，存在重复身份" if repeated else ""),
                {"observed":len(vals), "expected":n, "duplicates":repeated})
    all_rows = [r for doc in trays for r in doc["rows"]]
    def find(sec, pat):
        return [r["details"] for r in all_rows if r["section"] == sec and re.fullmatch(pat, r["device"])]
    cards = find("gpu", "GPU[0-9]+")
    tally("托盘启动标识", [x.get("boot") for x in find("host","boot_id")],18,True)
    tally("计算托盘序列号", [x.get("serial") for x in find("host","system")],18,True)
    tally("GPU UUID", [x.get("uuid") for x in cards],72,True)
    tally("Grace", [x.get("model") for x in find("cpu",r"CPU[01]")],36)
    tally("在线核心", [1 for d in find("cpu","online") for _ in d.get("online_ids",[])],2592)
    tally("内存节点", [x.get("memory_gib") for x in find("memory","NUMA[01]")],36)
    tally("NVMe", [x.get("serial") for x in find("disk",r"nvme[0-9]+")],54,True)
    ports = find("network", r"mlx5_[0-9]+:[0-9]+")
    tally("CX-8", [x.get("serial") for x in ports if x.get("role")=="cx8"],72,True)
    tally("BF3 端口", [x.get("rdma_port") or x.get("interface") for x in ports if x.get("role")=="bf3"],36)
    tally("NVLink 端点", [1 for x in find("nvlink","GPU[0-9]+") for _ in range(x["active_links"])],1296)
    domains = [(d.get("cluster_uuid"),d.get("clique_id")) for d in find("fabric","GPU[0-9]+")]
    valid = {x for x in domains if all(x)}
    status = "FAIL" if len(valid)>1 else "PASS" if len(valid)==1 and len(domains) == n_trays * 4 and all(all(x) for x in domains) else "UNKNOWN"
    ctx.add("rack","Fabric",status,f"检查 {n_trays * 4} 卡 ClusterUUID 和 Clique，识别 {len(valid)} 个域",
            {"domains":sorted(valid)})
    for sec, pat, key, num in (("gpu","GPU[0-9]+","driver",72),("gpu","GPU[0-9]+","vbios",72),
                              ("host","system","firmware",18),("software","OS","kernel",18),
                              ("bmc","controller","firmware",18)):
        num = num // len(TRAYS) * n_trays
        values = Counter(d[key] for d in find(sec,pat) if d.get(key))
        status = ("FAIL" if key=="driver" else "WARN") if len(values)>1 else "PASS" if sum(values.values())==num else "UNKNOWN"
        ctx.add("rack", f"{sec}/{key}", status, f"{key} 版本分布 {dict(values)}",dict(versions=dict(values)))


def active_reason(ctx, snapshot, trays, modules=None, offline=()):
    if snapshot.get("interlocks_ok") is not True or snapshot.get("operation_permitted") is not True:
        return "联锁或现场许可未确认，禁止主动验证"
    try:
        t = dt.datetime.fromisoformat(snapshot["captured_at"].replace("Z","+00:00"))
        age = (dt.datetime.now(dt.timezone.utc)-t).total_seconds()
        if not 0 <= age <= 258:
            return "管理快照不在 5 分钟有效期内、剩余时间不足 42 秒或时间超前"
    except (ValueError, TypeError, AttributeError, KeyError):
        return "管理快照时间无效"
    if len(trays)!=18 or [x["tray"] for x in trays] != list(TRAYS):
        return "整柜托盘不完整"
    management = {r["device"]:r for r in ctx.rows if r["section"]=="management"}
    needed = ("rack", "bmc", "interlocks", "power", "psu", "rack_w")
    if modules and ("01_gpu" in modules or "02_comm_nvlink" in modules):
        needed += ("nvlink",)
    for key in needed:
        if management.get(key, {}).get("status") != "PASS":
            return f"机柜管理检查 {key} 未通过，请核对对应记录"
    if management["rack_w"]["details"]["value"] <= 0:
        return "整柜输入功率不为正"
    bmc = snapshot.get("bmc")
    expected = {host: "OFF" if slot in offline else "ON" for slot, host in zip(TRAYS, ctx.hosts)}
    if (len(expected) != 18 or "T01" in offline or not isinstance(bmc, list) or len(bmc) != 18
            or any(not isinstance(x, dict) or not isinstance(x.get("host"), str) for x in bmc)
            or {x["host"]: x.get("power_state") for x in bmc} != expected):
        return "18 台 BMC 的开关机状态与本次检查范围不符"
    for tray in trays:
        for row in tray["rows"]:
            if row["section"] == "host" and row["device"] == "transport" and row["status"] != "PASS":
                return f'{tray["tray"]} 身份和状态未核实，{row["summary"]}'
    # Only common protections belong here. Ordinary per-device findings and
    # earlier functional results must not become a second, implicit rack stop.
    for r in ctx.rows:
        if r["section"] == "rack":
            if r["device"] in ("NVMe", "CX-8", "BF3 端口", "Grace", "在线核心", "内存节点",
                               "bmc/firmware", "host/firmware", "software/kernel"):
                continue
            if r["status"] != "PASS":
                return f'机柜检查未通过 {r["device"]}，{r["summary"]}'
        elif r["status"] == "FAIL":
            return f'机柜检查未通过 {r["device"]}，{r["summary"]}'
    for tray in trays:
        if tray["tray"] in offline:
            continue
        by = index_rows(tray["rows"])
        required = [("cpu", "temperature"), ("bmc", "SDR"), ("host", "boot_id"),
                    ("gpu", "GPU清单")]
        required += [(section, "GPU"+str(i)) for section in ("gpu", "fabric") for i in range(4)]
        # A missing counter or unsupported topology query can be isolated
        # only when every physical link and the shared domain are confirmed.
        for i in range(4):
            link = by.get(("nvlink", f"GPU{i}"), {})
            if link.get("details", {}).get("active_links") != 18:
                return f'{tray["tray"]} GPU{i} 的 18 条 NVLink 未全部确认就绪'
        # A query which could not run is distinct from a reported domain
        # fault, partial node list or conflicting node identity.
        imex = by.get(("fabric", "IMEX"), {})
        info = imex.get("details", {})
        if (not (_unavailable(imex) or info.get("query_failed") is True)
                or info.get("domains") or info.get("node_count") or info.get("down")):
            required.append(("fabric", "IMEX"))
        for r in tray["rows"]:
            section, device = r["section"], r["device"]
            # NVMe SMART critical_warning bit 1 is an active temperature alarm.
            if section == "disk" and (row_warning := r["details"].get("critical_warning")) is not None:
                if type(row_warning) is not int or row_warning & 0x02:
                    return f'{tray["tray"]} {device} SMART 温度告警或告警位无效'
            if (section in ("network", "disk", "function")
                    or (section == "baseline" and device.startswith(("network/", "disk/", "software/packages/imex")))
                    or (section == "software" and device in ("nvidia-imex", "nvidia-persistenced"))):
                continue
            if r["status"] == "FAIL":
                return f'{tray["tray"]} {section}/{device} 异常，{r["summary"]}'
        for key in required:
            row = by.get(key, {})
            if row.get("status") != "PASS":
                return f'{tray["tray"]} {key[0]}/{key[1]} 未通过，{row.get("summary", "无记录")}'
        cpu = by["cpu","temperature"]["details"].get("temperature_c")
        if type(cpu) not in (int, float) or not 0 < cpu < 75:
            return tray["tray"] + " CPU 温度未达保守启动条件"
    return ""


def limitations(ctx, tray):
    """Map each blocked action to its own unmet prerequisite."""
    by = index_rows(tray["rows"])
    limits = {}

    def require(modules, section, device, row=None):
        if row is None:
            row = by.get((section, device), {})
        if row.get("status") == "PASS":
            return
        note = f'{section}/{device} 未通过，{row.get("summary", "无记录")}'
        for module in modules:
            limits.setdefault(module, note)

    gpu = ("01_gpu", "02_comm_nvlink")
    require(gpu, "fabric", "拓扑")
    for index in range(4):
        require(gpu, "nvlink", f"GPU{index}")
    for device in ("Grace", "online", "CPU0", "CPU1"):
        require(("05_cpu", "06_memory"), "cpu", device)
    for device in ("RAM", "NUMA0", "NUMA1"):
        require(("06_memory",), "memory", device)
    for section, module in (("disk", "07_storage"), ("network", "08_network")):
        require((module,), section, "inventory")
    # Positive identity conflicts must never be used to target a device.
    for row in ctx.rows:
        if row["section"] == "rack" and row["status"] == "FAIL":
            if row["device"] in ("NVMe", "CX-8", "BF3 端口"):
                module = "07_storage" if row["device"] == "NVMe" else "08_network"
                require((module,), "rack", row["device"], row)
    for (section, device), row in by.items():
        if section == "baseline" and row["status"] == "FAIL" and device.startswith(("disk/", "network/")):
            module = "07_storage" if device.startswith("disk/") else "08_network"
            require((module,), section, device)
        if (section, device) == ("software", "nvidia-persistenced") and row["status"] == "FAIL":
            require(gpu, section, device)
        if (section, device) in (("software", "nvidia-imex"), ("baseline", "software/packages/imex")):
            require(("02_comm_nvlink",), section, device)
    return limits


def plan(tray, site, idx, *, peer=None):
    by = index_rows(tray["rows"])
    disks, ports = [], []
    for row in tray["rows"]:
        data = row["details"]
        if row["section"] == "disk" and data.get("namespace"):
            target = dict(device=data["namespace"])
            disks.append(target)
        elif (row["section"] == "network" and re.fullmatch(r"mlx5_[0-9]+:[0-9]+", row["device"])
                and data.get("role") in ("cx8", "bf3")):
            target = dict(data, rdma_port=row["device"])
            ports.append(target)
        else:
            continue
        if row["status"] != "PASS" and not (row["section"] == "network" and row["status"] == "WARN"):
            target.update(skip_reason=data["skip_reason"] if _unavailable(row) else "prerequisite",
                          skip_note=f'{row["device"]} 清点未通过，{row["summary"]}')
    peers = {}
    if peer and peer["tray"] == TRAYS[idx ^ 1]:
        # Both endpoints must have an identified, selected, ready IP interface.
        live = {row["details"].get("interface"): row["details"].get("role") for row in peer["rows"]
                if row["section"] == "network" and row["status"] in ("PASS", "WARN")
                and not row["details"].get("standby")}
        local = {p.get("interface") for p in ports if not p.get("skip_reason") and not p.get("standby")}
        peers = {name: pair for name, pair in pairs(site.get("network"), idx).items()
                 if name in local and live.get(name) == pair["role"]}
    imex = by.get(("fabric", "IMEX"), {})
    skip = imex.get("status") != "PASS"
    return dict(boot=by["host","boot_id"]["details"]["boot"], authorized=True,
                skip_nccl="无法确认 IMEX，跳过本托盘 NCCL。" + imex.get("summary", "无记录") if skip else "",
                nccl_reason=imex["details"]["skip_reason"] if _unavailable(imex) else "prerequisite" if skip else "",
                uuids=[by["gpu",f"GPU{i}"]["details"]["uuid"] for i in range(4)],
                facts=dict(disks=disks,ports=ports), peers=peers)
