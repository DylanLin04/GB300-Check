"""每托盘一次轻量功能检查。只修改当前进程的 CPU 亲和性，并在返回前恢复。"""
import ctypes
import errno
import ipaddress
import json
import mmap
import os
from pathlib import Path
import re
import subprocess
import sys
import time

SKIP_REASONS = ("permission", "unsupported", "missing_tool", "prerequisite")


def _row(item, status, detail, skip_reason=None):
    row = {"item": item, "status": status, "detail": detail}
    if skip_reason:
        row["skip_reason"] = skip_reason
    return row


def _affinity_skip(modules, reason, skip_reason):
    return [_row(item, "SKIP", reason, skip_reason)
            for module, item in (("05_cpu", "cpu/coverage"), ("06_memory", "memory/coverage"))
            if module in modules]


def _planned_skip(item, record):
    if "skip_reason" not in record and "skip_note" not in record:
        return None
    reason, note = record.get("skip_reason"), record.get("skip_note")
    if reason not in SKIP_REASONS or not isinstance(note, str) or not note.strip():
        return _row(item, "INCOMPLETE", "设备清点中的跳过原因无效")
    return _row(item, "SKIP", note, reason)


def _one_page(node):
    # An anonymous shared mapping has its own VMA, identifiable in numa_maps.
    with mmap.mmap(-1, mmap.PAGESIZE, flags=mmap.MAP_SHARED | mmap.MAP_ANONYMOUS) as page:
        address = ctypes.addressof(ctypes.c_ubyte.from_buffer(page))
        pattern = b"\xa5" * mmap.PAGESIZE
        page[:] = pattern
        if page[:] != pattern:
            return "FAIL", "匿名页读回不一致"
        with open("/proc/self/numa_maps", encoding="utf-8", errors="replace") as maps:
            for line in maps:
                if line.startswith(f"{address:x} ") and f"N{node}=1" in line.split():
                    return "PASS", f"本地匿名页 {mmap.PAGESIZE} B 写读一致"
    return "INCOMPLETE", "单页写读一致，无法证明分配在目标 NUMA 节点"


def _error(item, exc):
    if isinstance(exc, PermissionError):
        return _row(item, "SKIP", "权限不足，无法执行本项检查", "permission")
    if isinstance(exc, NotImplementedError) or (
            isinstance(exc, OSError) and exc.errno in (errno.ENOSYS, errno.EOPNOTSUPP)):
        return _row(item, "SKIP", "当前环境不支持本项检查", "unsupported")
    kind = type(exc).__name__
    if isinstance(exc, OSError) and exc.errno:
        kind += f" errno={exc.errno}"
    return _row(item, "INCOMPLETE", f"本项执行异常，未重试（{kind}）")


def _page_result(node):
    item = f"memory/node{node}"
    try:
        return _row(item, *_one_page(node))
    except (PermissionError, FileNotFoundError) as exc:
        if exc.filename == "/proc/self/numa_maps":
            if isinstance(exc, PermissionError):
                return _row(item, "SKIP", "权限不足，无法读取 NUMA 页归属", "permission")
            return _row(item, "SKIP", "当前系统不支持查询 NUMA 页归属", "unsupported")
        return _error(item, exc)
    except Exception as exc:
        return _error(item, exc)


def _cores_and_memory(deadline, modules):
    cpu_test = "05_cpu" in modules
    memory_test = "06_memory" in modules
    if not (cpu_test or memory_test):
        return []
    results, siblings, nodes = [], set(), set()
    try:
        original = os.sched_getaffinity(0)
        bind = os.sched_setaffinity
        current = ctypes.CDLL(None).sched_getcpu
    except (AttributeError, NotImplementedError):
        return _affinity_skip(modules, "当前系统不支持 CPU 亲和性检查", "unsupported")
    except PermissionError:
        return _affinity_skip(modules, "权限不足，无法查询 CPU 亲和性", "permission")
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP):
            raise
        return _affinity_skip(modules, "当前系统不支持查询 CPU 亲和性", "unsupported")
    changed = False
    gap = ""
    try:
        for cpu in sorted(original)[:144]:
            if time.monotonic() >= deadline:
                gap = "达到主机项目时限"
                break
            if not cpu_test and nodes == {0, 1}:
                break
            root = Path(f"/sys/devices/system/cpu/cpu{cpu}")
            item = f"cpu/core{cpu}"
            group, node = None, None
            if cpu_test:
                try:
                    identity = (root / "topology/thread_siblings_list").read_text().strip()
                    if not identity or identity in siblings:
                        results.append(_row(item, "INCOMPLETE", "物理核身份不明或重复"))
                    else:
                        group = identity
                        siblings.add(group)
                except Exception as exc:
                    results.append(_error(item, exc))
            if memory_test and nodes != {0, 1}:
                try:
                    targets = [int(p.name[4:]) for p in root.glob("node[0-9]*")]
                    if len(targets) == 1 and targets[0] in (0, 1):
                        if targets[0] not in nodes:
                            node = targets[0]
                    else:
                        gap = "NUMA 归属不明"
                except Exception as exc:
                    gap = f"无法读取 NUMA 归属（{type(exc).__name__}）"
            if group is None and node is None:
                continue
            try:
                bind(0, {cpu})
                changed = True
                if current() != cpu:
                    gap = "无法确认绑核"
                    if group is not None:
                        results.append(_row(item, "INCOMPLETE", gap))
                    continue
            except Exception as exc:
                error = _error(item, exc)
                if error.get("skip_reason"):
                    pending = ["05_cpu"] if nodes == {0, 1} else modules
                    results.extend(_affinity_skip(pending, "无法设置 CPU 亲和性。" + error["detail"],
                                                   error["skip_reason"]))
                    break
                gap = "无法绑核。" + error["detail"]
                if group is not None:
                    results.append(_row(item, "INCOMPLETE", gap))
                continue
            if group is not None:
                x = cpu + 17
                if (x + 1) * (x - 1) != x * x - 1:
                    results.append(_row(item, "FAIL", "整数校验错误"))
                else:
                    results.append(_row(item, "PASS", "整数恒等式成立"))
            if node is not None:
                # A failed page check also consumes this node's single attempt.
                nodes.add(node)
                results.append(_page_result(node))
    finally:
        if changed:
            try:
                bind(0, original)
            except Exception as exc:
                item = "cpu/affinity" if cpu_test else "memory/affinity"
                note = f"当前进程的 CPU 亲和性未能恢复（{type(exc).__name__}），跳过本托盘剩余项目"
                results.append(dict(_row(item, "INCOMPLETE", note), stop_tray=True))
    if not any(r["item"].endswith("/coverage") for r in results):
        suffix = "，" + gap if gap else ""
        if cpu_test and len(siblings) != 144:
            results.append(_row("cpu/coverage", "INCOMPLETE", f"可见物理核 {len(siblings)}/144" + suffix))
        if memory_test and nodes != {0, 1}:
            results.append(_row("memory/coverage", "INCOMPLETE", f"关联 NUMA 节点 {len(nodes)}/2" + suffix))
    return results


# No disk bytes reach stdout, stderr or the controller. One aligned direct read.
_READ_ONCE = r"""
import errno, mmap, os, stat, sys
path = sys.argv[1]
checking_identity = False
try:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_DIRECT)
    checking_identity = True
    info = os.fstat(fd)
    if not stat.S_ISBLK(info.st_mode):
        sys.exit(3)
    with open('/sys/class/block/' + os.path.basename(path) + '/dev') as dev:
        if dev.read().strip() != f'{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}':
            sys.exit(3)
    checking_identity = False
    with mmap.mmap(-1, 4096) as buf:
        count = os.preadv(fd, [buf], 0)
    os.close(fd)
    sys.exit(0 if count == 4096 else 4)
except PermissionError:
    sys.exit(3 if checking_identity else 5)
except OSError as exc:
    if not checking_identity and exc.errno in (errno.ENOSYS, errno.EOPNOTSUPP):
        sys.exit(6)
    sys.exit(4 if exc.errno == errno.EIO else 3)
"""


def _bounded(argv, deadline, capture=False):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(argv, 0)
    return subprocess.run(argv, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                          stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
                          env=dict(os.environ, LC_ALL="C"), timeout=min(remaining, 2))


def _read_disk(device, deadline):
    path = device if device.startswith("/dev/") else "/dev/" + device
    if not re.fullmatch(r"/dev/nvme[0-9]+n[0-9]+", path):
        return "SKIP", "仅允许 NVMe 整盘命名空间"
    rc = _bounded([sys.executable, "-I", "-B", "-c", _READ_ONCE, path], deadline).returncode
    return {0: ("PASS", "只读 4096 B 成功，未保存内容"),
            3: ("INCOMPLETE", "无法确认块设备或执行直接读取"),
            4: ("FAIL", "读取失败或长度不足"),
            5: ("SKIP", "权限不足，无法只读访问该盘", "permission"),
            6: ("SKIP", "当前环境不支持该盘的直接读取", "unsupported")}.get(rc, ("ERROR", f"读取进程退出码 {rc}"))


class _MissingTool(Exception):
    def __init__(self, detail, reason):
        super().__init__(detail)
        self.reason = reason


def _network_command(argv, deadline):
    try:
        result = _bounded(argv, deadline, capture=True)
    except FileNotFoundError as exc:
        raise _MissingTool(f"未安装 {argv[0]}，不支持单次 ICMP 检查", "missing_tool") from exc
    except PermissionError as exc:
        raise _MissingTool(f"权限不足，无法执行 {argv[0]}", "permission") from exc
    # 只有命令本身不可用才影响其他端口。路由错误和无应答分别保留。
    if result.returncode and re.search(
            rb"(?:invalid|unknown|unrecognized|unsupported) option|option .* is unknown", result.stderr, re.I):
        raise _MissingTool(f"当前 {argv[0]} 版本不支持所需参数", "unsupported")
    if argv[0] == "ping" and result.returncode == 2 and any(
            token in result.stderr for token in (b"socket: Operation not permitted", b"socket: Permission denied")):
        raise _MissingTool("权限不足，ping 无法创建套接字", "permission")
    if argv[0] == "ip" and result.returncode == 1 and result.stderr.strip() in (
            b"Cannot open netlink socket: Operation not permitted", b"Cannot open netlink socket: Permission denied"):
        raise _MissingTool("权限不足，ip 无法访问网络接口信息", "permission")
    return result


class _IPQueryError(Exception):
    pass


def _ip_json(args, deadline):
    result = _network_command(["ip", "-j", *args], deadline)
    if result.returncode:
        raise _IPQueryError(f"ip {args[0]} 查询失败，退出码 {result.returncode}")
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise _IPQueryError(f"ip {args[0]} 未返回有效的 JSON") from exc


def _ping(interface, peer, deadline):
    src, dst = (ipaddress.ip_address(str(peer[key])) for key in ("src", "dst"))
    if (src.version != dst.version or src == dst or
            any(a.is_unspecified or a.is_loopback or a.is_multicast or "%" in str(a)
                for a in (src, dst))):
        return "SKIP", "地址无效"
    interfaces = _ip_json(["addr", "show"], deadline)
    bindings = {(i["ifname"], ipaddress.ip_address(a["local"]))
                for i in interfaces for a in i.get("addr_info", []) if "local" in a}
    if (interface, src) not in bindings or any(addr == dst for _, addr in bindings):
        return "INCOMPLETE", "源地址不属于目标接口或对端为本机"
    route = _ip_json(["route", "get", str(dst), "from", str(src)], deadline)
    if (len(route) != 1 or route[0].get("dev") != interface
            or route[0].get("type", "unicast") != "unicast"
            or (peer.get("automatic") and any(k in route[0] for k in ("gateway", "via", "multipath")))):
        return "INCOMPLETE", "路由未指向目标接口或非单播"
    proc = _network_command(["ping", "-n", "-I", interface, "-I", str(src), "-c", "1",
                             "-W", "1", "-w", "1", str(dst)], deadline)
    if proc.returncode == 0:
        return "PASS", f"{src} → {dst} 单次 ICMP 应答，仅证明 IP 可达"
    return ("FAIL", f"{src} → {dst} 单次 ICMP 无应答") if proc.returncode == 1 else ("ERROR", f"ping 执行异常，退出码 {proc.returncode}")


def _check(item, deadline, func, *args):
    if time.monotonic() >= deadline:
        return _row(item, "SKIP", "达到主机项目时限，未执行")
    try:
        return _row(item, *func(*args, deadline))
    except _MissingTool:
        raise
    except _IPQueryError as exc:
        return _row(item, "INCOMPLETE", str(exc))
    except subprocess.TimeoutExpired:
        return _row(item, "INCOMPLETE", "超出本项或主机时限，未重试")
    except Exception as exc:
        return _error(item, exc)


def _storage(facts, deadline):
    records = facts.get("disks") or []
    disks = [str(d.get("device") or "").removeprefix("/dev/") for d in records]
    if (len(disks) != 3 or len(set(disks)) != 3 or
            not all(re.fullmatch(r"nvme[0-9]+n[0-9]+", name) for name in disks)):
        yield _row("nvme/coverage", "INCOMPLETE", "未确认 3 块不同的 NVMe 盘，未执行读盘")
        return
    for name, record in sorted(zip(disks, records)):
        item = "nvme/" + name
        yield _planned_skip(item, record) or _check(item, deadline, _read_disk, name)


def _network(facts, peers, deadline):
    records = facts.get("ports") or []
    ports = [p.get("interface") for p in records if p.get("interface")]
    physical = [p.get("rdma_port") or p.get("interface") for p in records]
    if (len(records) != 6 or len(set(physical)) != 6 or len(set(ports)) != len(ports)
            or not set(peers).issubset(ports)
            or any(not p.get("interface") and (not p.get("rdma_port") or
                   not (p.get("standby") or p.get("link_layer", "").lower() == "infiniband"
                        or p.get("skip_reason"))) for p in records)
            or not all(n != "lo" and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}", n) for n in ports)):
        yield _row("icmp/coverage", "INCOMPLETE", "未确认 6 个物理端口或对端映射异常，未发包")
        return
    missing_tool = None
    for record in sorted(records, key=lambda p: p.get("interface") or p["rdma_port"]):
        name = record.get("interface")
        item = "icmp/" + (name or record["rdma_port"])
        skipped = _planned_skip(item, record)
        if skipped:
            yield skipped
        elif not name or record.get("standby"):
            note = "现场指定备用口，不发包" if record.get("standby") else "原生 InfiniBand 无 IP 接口，不发包"
            yield _row(item, "SKIP", note, "unsupported")
        elif name not in peers:
            yield _row(item, "SKIP", "未识别出可用对端，未发包")
        elif not isinstance(peers[name], dict) or peers[name].get("role") != record.get("role"):
            yield _row(item, "FAIL", "网口的 CX-8 或 BF3 角色与对端不符，未发包")
        elif missing_tool:
            yield _row(item, "SKIP", *missing_tool)
        else:
            try:
                yield _check(item, deadline, _ping, name, peers[name])
            except _MissingTool as exc:
                missing_tool = (str(exc), exc.reason)
                yield _row(item, "SKIP", *missing_tool)


def run(facts, peers, modules):
    """Only run requested host modules, in order, within one shared time budget."""
    if not isinstance(modules, list) or not all(isinstance(x, str) for x in modules):
        return []
    results = []
    deadline = time.monotonic() + 18
    if "05_cpu" in modules or "06_memory" in modules:
        try:
            results.extend(_cores_and_memory(deadline, modules))
        except Exception as exc:
            for module, item in (("05_cpu", "cpu/coverage"), ("06_memory", "memory/coverage")):
                if module in modules:
                    results.append(_error(item, exc))

    stop = next((r["detail"] for r in results if r.get("stop_tray")), "")
    for module, item, operation, args in (("07_storage", "nvme/coverage", _storage, (facts,)),
                                          ("08_network", "icmp/coverage", _network, (facts, peers or {}))):
        if module not in modules:
            continue
        if stop:
            results.append(_row(item, "SKIP", stop))
            continue
        try:
            results.extend(operation(*args, deadline))
        except Exception as exc:
            results.append(_error(item, exc))
    return results
