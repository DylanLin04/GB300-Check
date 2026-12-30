"""Schedule one pair at a time, only between explicit adjacent trays."""
import re
import secrets

from . import pair_transport, preflight
from .worker import stamp

GPU = "02_comm_nvlink"
NET = "08_network"
MODES = {GPU: ("cross_gpu", "cuda_fabric"), NET: ("rdma", "rdma_rc")}
PORT = re.compile(r"mlx5_[0-9]+:[1-9][0-9]*")


def _ports(tray, repeated):
    """Keep physical positions, including down ports. Never shift the next IB rail into a hole."""
    rows = [r for r in tray["rows"] if r["section"] == "network" and PORT.fullmatch(r["device"])]
    ports = []
    for family, count in (("cx8", 4), ("bf3", 2)):
        group = sorted((r for r in rows if r["details"].get("role") == family),
                       key=lambda r: (r["details"].get("pci") or "", int(r["device"].split(":")[1])))
        for n in range(count):
            if n >= len(group):
                ports.append((f"slot{len(ports)}", {}, f"未识别 {family} 端口"))
                continue
            row = group[n]
            d, name = row["details"], row["device"]
            reason = ""
            if family == "cx8" and d.get("serial") in repeated:
                reason = "网卡序列号重复，无法确认本次目标"
            elif (len(group) != count or len({(r["details"].get("pci"), r["device"].split(":")[1])
                                           for r in group}) != count or not d.get("pci")):
                reason = f"{family} 端口数量或 PCI 位置无法核实"
            elif (row["status"] in ("SKIP", "FAIL") or d.get("standby") or
                  not re.fullmatch(r"4:\s*ACTIVE", d.get("state") or "", re.I) or
                  not re.fullmatch(r"5:\s*Link[_ ]?Up", d.get("physical_state") or "", re.I)):
                reason = "端口备用、未就绪或清点异常，" + row["summary"]
            elif d.get("link_layer") not in ("Ethernet", "InfiniBand"):
                reason = "无法确认 RDMA 链路类型"
            ports.append((name, d, reason))
    return ports


def _routes(ports, duplicates):
    # A missing optional error counter need not suppress a real transfer. The worker
    # separately verifies PCI identity, link state, GID, interface and source route.
    views = [dict(rows=[dict(section="network", device=name, details=data, status="PASS")
                        for name, data, reason in devices if not reason and data["link_layer"] == "Ethernet"
                        and data.get("interface_pci") == data["pci"]]) for devices in ports]
    return [preflight._auto_pairs(views[i], views[1-i], duplicates) for i in (0, 1)]


def _network(left, right, duplicates, repeated):
    ports = [_ports(tray, repeated) for tray in (left, right)]
    routes = _routes(ports, duplicates)
    def endpoint(i, n):
        name, data, _ = ports[i][n]
        interface = data.get("interface") or ""
        addr = routes[i].get(interface, {}) if data.get("link_layer") == "Ethernet" else {}
        return dict(device=name, rdma_port=name, pci=data.get("pci"), link_layer=data.get("link_layer"),
                    interface=interface, src=addr.get("src", ""), dst=addr.get("dst", ""))

    used = set()
    for n, (_, data, reason) in enumerate(ports[0]):
        local = endpoint(0, n)
        match = None
        if not reason and data["link_layer"] == "InfiniBand":
            remote = ports[1][n]
            if remote[1].get("link_layer") == "InfiniBand":
                match = n
            else:
                reason = "对端同类物理位置没有 InfiniBand 端口"
        elif not reason:
            candidates = [j for j, (_, d, why) in enumerate(ports[1])
                          if not why and d.get("role") == data["role"] and local["src"] and
                          endpoint(1, j)["src"] == local["dst"] and endpoint(1, j)["dst"] == local["src"]]
            if len(candidates) == 1:
                match = candidates[0]
            else:
                reason = "没有同类同网段且可唯一配对的 RoCEv2 IPv4 地址"
        if match is not None and match not in used:
            used.add(match)
            peer = endpoint(1, match)
            local["peer_port"], peer["peer_port"] = peer["device"], local["device"]
            yield [local, peer], ports[1][match][2]
        else:
            yield [local, None], reason or "对端端口重复"
    for j, (_, _, reason) in enumerate(ports[1]):
        if j not in used:
            yield [None, endpoint(1, j)], reason or "未找到可唯一配对的同类端口，请核对两端端口和地址"


def _gpus(left, right, matrix, rack):
    repeated = rack["rack", "GPU UUID"]["details"]["duplicates"]
    indexes = [preflight.index_rows(tray["rows"]) for tray in (left, right)]
    for j in range(4):
        device = f"GPU{j}"
        ends, domains = [], []
        reason = ""
        for tray, rows in zip((left, right), indexes):
            ids = [rows.get(("gpu", f"GPU{i}"), {}).get("details", {}).get("uuid") for i in range(4)]
            ends.append(dict(device=device, uuid=ids[j], uuids=ids))
            info = rows.get(("fabric", device), {}).get("details", {})
            domains.append((info.get("cluster_uuid"), info.get("clique_id")))
            imex = rows.get(("fabric", "IMEX"), {})
            check = rows.get(("function", device), {})
            gpu = rows.get(("gpu", device), {})
            card = gpu.get("details", {})
            link = rows.get(("nvlink", device), {})
            if (rows.get(("gpu", "GPU清单"), {}).get("status") != "PASS"
                    or not all(ids) or len(set(ids)) != 4 or ids[j] in repeated
                    or not re.search(r"\bG?B300\b", card.get("model") or "", re.I)
                    or gpu.get("status") == "FAIL"
                    or any(rows.get(("gpu", f"GPU{i}"), {}).get("details", {}).get(field) is None
                           for i in range(4) for field in ("temperature_c", "hbm_temperature_c"))):
                reason = f'{tray["tray"]} 设备身份、四卡温度或目标 GPU 状态未确认'
            elif (rows.get(("fabric", device), {}).get("status") != "PASS"
                  or rows.get(("fabric", "拓扑"), {}).get("status") == "FAIL"
                  or link.get("status") == "FAIL" or link.get("details", {}).get("active_links") != 18):
                reason = f'{tray["tray"]} {device} Fabric 或 NVLink 未就绪'
            elif (rack.get(("rack", "IMEX 节点清单"), {}).get("status") == "FAIL"
                  or any(rows.get(("software", name), {}).get("status") == "FAIL"
                         for name in ("nvidia-imex", "nvidia-persistenced"))):
                reason = f'{tray["tray"]} IMEX 清单或相关驱动服务异常'
            elif imex.get("status") != "PASS":
                reason = tray["tray"] + " IMEX 未就绪，" + imex.get("summary", "无记录")
            elif matrix and check.get("status") != "PASS":
                reason = tray["tray"] + " " + device + " 矩阵未通过，" + check.get("summary", "未执行")
        if not reason and (not all(domains[0]) or domains[0] != domains[1]):
            reason = "两张 GPU 的 Fabric 注册域不一致或不完整"
        ends[0]["peer_uuid"], ends[1]["peer_uuid"] = ends[1]["uuid"], ends[0]["uuid"]
        yield ends, reason


def _record(group, selected, module, index, ends, outcome):
    if outcome.get("skip_reason") == "permission" and outcome["status"] == "SKIP":
        outcome = dict(outcome, status="UNKNOWN")
    prefix, mode = MODES[module]
    ident = f'{group[0]["tray"]}-{group[1]["tray"]}-{prefix}-{index:02d}'
    for role, (tray, endpoint) in enumerate(zip(group, ends)):
        if not endpoint or tray["tray"] not in selected:
            continue
        key = f"pair_{prefix}{index}"
        d = dict(pair_id=ident, peer_tray=group[1-role]["tray"],
                 peer_device=(ends[1-role] or {}).get("device", ""), transport=mode, role=role)
        reasons = outcome.get("endpoint_reasons")
        reason = reasons.get(tray["tray"]) if reasons is not None else outcome.get("skip_reason")
        if reason:
            d["skip_reason"] = reason
        elif outcome["status"] == "SKIP":
            d["skip_reason"] = "prerequisite"
        if outcome["status"] == "PASS":
            d.update(verified=True, bytes=4096)
        evidence = dict(d, device=endpoint["device"], status=outcome["status"], note=outcome["note"],
                        finished=stamp(), target={k: endpoint[k] for k in
                        ("uuid", "peer_uuid", "pci", "link_layer", "interface", "src", "dst") if k in endpoint})
        if outcome.get("endpoints"):
            evidence["observed"] = outcome["endpoints"][role]
        tray["raw"].setdefault("functional", {})[key] = evidence
        tray["rows"].append(dict(tray=tray["tray"], section="function", device=prefix+"/"+endpoint["device"],
                                 status=outcome["status"], summary=outcome["note"], details=d,
                                 evidence=["functional/"+key]))


def run(trays, modules, selected, eligible, duplicates, stop, persist, rack, *, credentials=None):
    """Use the same scope and tray gates as local actions. No implicit peer outside --trays."""
    selected = set(selected or preflight.TRAYS)
    for n in range(0, len(trays), 2):
        group = trays[n:n+2]
        names = [t["tray"] for t in group]
        if not selected.intersection(names):
            continue
        print("跨托盘验证", " / ".join(names), flush=True)
        for module in (GPU, NET):
            if module not in modules:
                continue
            reason = ""
            for name in names:
                if name not in selected:
                    reason = f"相邻托盘 {name} 不在本次补测范围内"
                    break
                if name not in eligible:
                    tray = group[names.index(name)]
                    note = next((r["summary"] for r in tray["rows"] if r["section"] == "function"
                                 and r["device"] in ("stop", "transport", "NCCL" if module == GPU else "icmp/coverage")
                                 and r["status"] != "PASS"), "该模块未就绪")
                    reason = f"{name} {note}"
            jobs = (_gpus(*group, "01_gpu" in modules, rack) if module == GPU else
                    _network(*group, duplicates, rack["rack", "CX-8"]["details"]["duplicates"]))
            for index, (ends, why) in enumerate(jobs):
                note = stop or reason or why
                if note:
                    outcome = dict(status="SKIP", note=note, skip_reason="prerequisite")
                else:
                    token = secrets.token_hex(16)
                    plans = []
                    for role, (tray, endpoint) in enumerate(zip(group, ends)):
                        boot = preflight.index_rows(tray["rows"])["host", "boot_id"]["details"]["boot"]
                        plans.append(dict(endpoint, tray=names[role], peer_tray=names[1-role], role=role,
                                          mode=MODES[module][1], token=token, boot=boot))
                    hosts = [t["host"] for t in group]
                    options = {"credentials": credentials} if credentials else {}
                    outcome = pair_transport.transfer(hosts, plans, **options)
                    if outcome.get("uncertain"):
                        stop = f'{names[0]} / {names[1]} 通信进程是否退出无法确认，停止后续主动验证'
                        print(stop, flush=True)
                _record(group, selected, module, index, ends, outcome)
            for tray in group:
                if tray["tray"] in selected:
                    persist(tray)
