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

SKIP_REASONS = ("permission", "unsupported", "missing_tool")


def _can_continue(row):
    return row["status"] == "PASS" or (row["status"] == "SKIP" and row.get("skip_reason") in SKIP_REASONS)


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
    try:
        for cpu in sorted(original)[:144]:
            if time.monotonic() >= deadline:
                break
            if memory_test and not cpu_test and nodes == {0, 1}:
                break
            root = Path(f"/sys/devices/system/cpu/cpu{cpu}")
            item = f"cpu/core{cpu}" if cpu_test else "memory/coverage"
            try:
                targets = []
                if memory_test:
                    targets = [int(p.name[4:]) for p in root.glob("node[0-9]*")]
                    if len(targets) != 1 or targets[0] not in (0, 1):
                        return results + [_row("memory/coverage", "INCOMPLETE", "NUMA 归属不明")]
                    if not cpu_test and targets[0] in nodes:
                        continue
                if cpu_test:
                    group = (root / "topology/thread_siblings_list").read_text().strip()
                    if not group or group in siblings:
                        return results + [_row(item, "INCOMPLETE", "物理核身份不明或重复")]
                    siblings.add(group)
                try:
                    bind(0, {cpu})
                except PermissionError:
                    return results + _affinity_skip(modules, "权限不足，无法设置当前进程的 CPU 亲和性", "permission")
                except OSError as exc:
                    if exc.errno not in (errno.ENOSYS, errno.EOPNOTSUPP):
                        raise
                    return results + _affinity_skip(modules, "当前系统不支持设置 CPU 亲和性", "unsupported")
                changed = True
                if current() != cpu:
                    return results + [_row(item, "INCOMPLETE", "无法确认绑核")]
                if cpu_test:
                    x = cpu + 17
                    if (x + 1) * (x - 1) != x * x - 1:
                        return results + [_row(item, "FAIL", "整数校验错误")]
                    results.append(_row(item, "PASS", "整数恒等式成立"))
                if targets and targets[0] not in nodes:
                    node = targets[0]
                    item = f"memory/node{node}"
                    try:
                        state, detail = _one_page(node)
                    except (PermissionError, FileNotFoundError) as exc:
                        if exc.filename != "/proc/self/numa_maps":
                            raise
                        denied = isinstance(exc, PermissionError)
                        results.append(_row(item, "SKIP", "权限不足，无法读取 NUMA 页归属" if denied else
                                            "当前系统不支持查询 NUMA 页归属", "permission" if denied else "unsupported"))
                        nodes.add(node)
                        continue
                    results.append(_row(item, state, detail))
                    if state != "PASS":
                        return results
                    nodes.add(node)
            except (OSError, ValueError, BufferError) as exc:
                return results + [_row(item, "INCOMPLETE", f"无法核实本地结果 {type(exc).__name__}")]
    finally:
        if changed:
            bind(0, original)
    if cpu_test and len(siblings) != 144:
        results.append(_row("cpu/coverage", "INCOMPLETE", f"可见物理核 {len(siblings)}/144"))
    if memory_test and nodes != {0, 1}:
        results.append(_row("memory/coverage", "INCOMPLETE", f"关联 NUMA 节点 {len(nodes)}/2"))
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
    # ping 可执行但没有创建套接字的权限。路由错误、无应答等仍须停止。
    if argv[0] == "ping" and result.returncode == 2 and any(
            token in result.stderr for token in (b"socket: Operation not permitted", b"socket: Permission denied")):
        raise _MissingTool("权限不足，ping 无法创建套接字", "permission")
    if argv[0] == "ip" and result.returncode == 1 and result.stderr.strip() in (
            b"Cannot open netlink socket: Operation not permitted", b"Cannot open netlink socket: Permission denied"):
        raise _MissingTool("权限不足，ip 无法访问网络接口信息", "permission")
    return result


def _ip_json(args, deadline):
    result = _network_command(["ip", "-j", *args], deadline)
    if result.returncode:
        raise ValueError("ip")
    return json.loads(result.stdout)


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
            or route[0].get("type", "unicast") != "unicast"):
        return "INCOMPLETE", "路由未指向目标接口或非单播"
    proc = _network_command(["ping", "-n", "-I", interface, "-I", str(src), "-c", "1",
                             "-W", "1", "-w", "1", str(dst)], deadline)
    if proc.returncode == 0:
        return "PASS", "单次 ICMP 应答，仅证明 IP 可达"
    return ("FAIL", "单次 ICMP 无应答") if proc.returncode == 1 else ("ERROR", "ping 执行异常")


def run(facts, peers, modules):
    """Only run requested host modules, in order, within one shared time budget."""
    if not isinstance(modules, list) or not all(isinstance(x, str) for x in modules):
        return []
    results = []
    deadline = time.monotonic() + 18
    if "05_cpu" in modules or "06_memory" in modules:
        try:
            results = _cores_and_memory(deadline, modules)
        except (OSError, AttributeError) as exc:
            key = "cpu/coverage" if "05_cpu" in modules else "memory/coverage"
            return [_row(key, "INCOMPLETE", type(exc).__name__)]
        if not results or not all(map(_can_continue, results)):
            return results

    missing_tool = None

    def check(item, func, *args):
        nonlocal missing_tool
        try:
            row = _row(item, *func(*args, deadline))
        except _MissingTool as exc:
            missing_tool = (str(exc), exc.reason)
            row = _row(item, "SKIP", *missing_tool)
        except subprocess.TimeoutExpired:
            row = _row(item, "INCOMPLETE", "超出本项或托盘时限，未重试")
        except (KeyError, TypeError, ValueError, OSError) as exc:
            row = _row(item, "INCOMPLETE", f"无法核实设备或配置 {type(exc).__name__}")
        results.append(row)
        return _can_continue(row)

    if "07_storage" in modules:
        records = facts.get("disks") or []
        disks = [str(d.get("device") or "").removeprefix("/dev/") for d in records]
        if (len(disks) != 3 or len(set(disks)) != 3 or
                not all(re.fullmatch(r"nvme[0-9]+n[0-9]+", name) for name in disks)):
            return results + [_row("nvme/coverage", "INCOMPLETE", "未确认 3 块不同的 NVMe 盘")]
        for name, record in sorted(zip(disks, records)):
            skipped = _planned_skip("nvme/" + name, record)
            if skipped:
                results.append(skipped)
                if skipped["status"] != "SKIP":
                    return results
            elif not check("nvme/" + name, _read_disk, name):
                return results

    if "08_network" in modules:
        records = facts.get("ports") or []
        ports = [p.get("interface") for p in records if p.get("interface")]
        physical = [p.get("rdma_port") or p.get("interface") for p in records]
        if (len(records) != 6 or len(set(physical)) != 6 or len(set(ports)) != len(ports)
                or not set(peers or {}).issubset(ports)
                or any(not p.get("interface") and (not p.get("rdma_port") or
                       not (p.get("standby") or p.get("link_layer", "").lower() == "infiniband")) for p in records)
                or not all(n != "lo" and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}", n) for n in ports)):
            return results + [_row("icmp/coverage", "INCOMPLETE", "未确认 6 个物理端口或对端映射异常")]
        for record in records:
            name = record.get("interface")
            if name in (peers or {}) and peers[name].get("role") != record.get("role"):
                return results + [_row("icmp/coverage", "FAIL", "网口的 CX-8 或 BF3 角色与配置不符")]
        for record in sorted(records, key=lambda p: p.get("interface") or p["rdma_port"]):
            name = record.get("interface")
            if not name or record.get("standby"):
                note = "现场指定备用口，不发包" if record.get("standby") else "原生 InfiniBand 无 IP 接口，不发包"
                results.append(_row("icmp/" + (name or record["rdma_port"]), "SKIP", note, "unsupported"))
                continue
            skipped = _planned_skip("icmp/" + name, record)
            if skipped:
                results.append(skipped)
                if skipped["status"] != "SKIP":
                    return results
            elif not peers or name not in peers:
                results.append(_row("icmp/" + name, "SKIP", "未配置或未确认本次可用的对端"))
            elif missing_tool:
                results.append(_row("icmp/" + name, "SKIP", *missing_tool))
            elif not check("icmp/" + name, _ping, name, peers[name]):
                return results
    return results
