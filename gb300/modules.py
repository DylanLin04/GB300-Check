"""每托盘一次轻量功能检查。只修改当前进程的 CPU 亲和性，并在返回前恢复。"""
import ctypes
import ipaddress
import json
import mmap
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def _row(item, status, detail):
    return {"item": item, "status": status, "detail": detail}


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
    original = os.sched_getaffinity(0)
    current = ctypes.CDLL(None).sched_getcpu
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
                os.sched_setaffinity(0, {cpu})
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
                    state, detail = _one_page(node)
                    results.append(_row(item, state, detail))
                    if state != "PASS":
                        return results
                    nodes.add(node)
            except (OSError, ValueError, BufferError) as exc:
                return results + [_row(item, "INCOMPLETE", f"无法核实本地结果 {type(exc).__name__}")]
    finally:
        os.sched_setaffinity(0, original)
    if cpu_test and len(siblings) != 144:
        results.append(_row("cpu/coverage", "INCOMPLETE", f"可见物理核 {len(siblings)}/144"))
    if memory_test and nodes != {0, 1}:
        results.append(_row("memory/coverage", "INCOMPLETE", f"关联 NUMA 节点 {len(nodes)}/2"))
    return results


# No disk bytes reach stdout, stderr or the controller. One aligned direct read.
_READ_ONCE = r"""
import mmap, os, stat, sys
path = sys.argv[1]
try:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_DIRECT)
    info = os.fstat(fd)
    if not stat.S_ISBLK(info.st_mode):
        sys.exit(3)
    with open('/sys/class/block/' + os.path.basename(path) + '/dev') as dev:
        if dev.read().strip() != f'{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}':
            sys.exit(3)
    with mmap.mmap(-1, 4096) as buf:
        count = os.preadv(fd, [buf], 0)
    os.close(fd)
    sys.exit(0 if count == 4096 else 4)
except PermissionError:
    sys.exit(5)
except OSError as exc:
    sys.exit(4 if exc.errno == 5 else 3)
"""


def _bounded(argv, deadline, capture=False):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(argv, 0)
    return subprocess.run(argv, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=min(remaining, 2))


def _read_disk(device, deadline):
    path = device if device.startswith("/dev/") else "/dev/" + device
    if not re.fullmatch(r"/dev/nvme[0-9]+n[0-9]+", path):
        return "SKIP", "仅允许 NVMe 整盘命名空间"
    rc = _bounded([sys.executable, "-I", "-B", "-c", _READ_ONCE, path], deadline).returncode
    return {0: ("PASS", "只读 4096 B 成功，未保存内容"),
            3: ("INCOMPLETE", "无法确认块设备或执行直接读取"),
            4: ("FAIL", "读取失败或长度不足"),
            5: ("SKIP", "缺少只读权限")}.get(rc, ("ERROR", f"读取进程退出码 {rc}"))


def _ip_json(args, deadline):
    result = _bounded(["ip", "-j", *args], deadline, capture=True)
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
    proc = _bounded(["ping", "-n", "-I", interface, "-I", str(src), "-c", "1",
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
        if not results or any(row["status"] != "PASS" for row in results):
            return results

    def check(item, func, *args):
        try:
            state, detail = func(*args, deadline)
        except subprocess.TimeoutExpired:
            state, detail = "INCOMPLETE", "超出本项或托盘时限，未重试"
        except (KeyError, TypeError, ValueError, OSError) as exc:
            state, detail = "INCOMPLETE", f"缺少工具、权限或配置不匹配 {type(exc).__name__}"
        results.append(_row(item, state, detail))
        # Missing access or a rejected target must also prevent later actions.
        return state == "PASS"

    if "07_storage" in modules:
        disks = [str(d.get("device") or "").removeprefix("/dev/") for d in facts.get("disks") or []]
        if (len(disks) != 3 or len(set(disks)) != 3 or
                not all(re.fullmatch(r"nvme[0-9]+n[0-9]+", name) for name in disks)):
            return results + [_row("nvme/coverage", "INCOMPLETE", "未确认 3 块不同的 NVMe 盘")]
        for name in sorted(disks):
            if not check("nvme/" + name, _read_disk, name):
                return results

    if "08_network" in modules:
        ports = [p.get("interface") for p in facts.get("ports") or []]
        if (len(ports) != 6 or len(set(ports)) != 6 or set(peers or {}) - set(ports)
                or not all(n and n != "lo" and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}", n)
                           for n in ports)):
            return results + [_row("icmp/coverage", "INCOMPLETE", "未确认 6 个不同的网口或对端映射异常")]
        for name in sorted(ports):
            if not peers or name not in peers:
                results.append(_row("icmp/" + name, "SKIP", "未配置此接口对端"))
            elif not check("icmp/" + name, _ping, name, peers[name]):
                return results
    return results
