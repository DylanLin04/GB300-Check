"""Check the SSH user's device permissions without opening devices or loading drivers."""
import os
from pathlib import Path
import re
import resource


_DEV = Path("/dev")
_SYS = Path("/sys/class")
_PROC = Path("/proc")


def _attribute(path):
    try:
        return path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return ""


def _nodes(directory, pattern):
    try:
        return sorted(p for p in directory.iterdir() if re.fullmatch(pattern, p.name))
    except OSError:
        return []


def _access(path, mode):
    # Missing device files belong to the driver / inventory checks. A denial of
    # traversal on an existing parent can also prevent stat() on the character node.
    try:
        return os.access(path, mode) if path.is_char_device() else None
    except PermissionError:
        return False
    except OSError:
        return None


def _cuda_gaps():
    gpu_dir = _PROC / "driver/nvidia/gpus"
    minors = set()
    for gpu in _nodes(gpu_dir, r"[a-fA-F0-9:.]+"):
        match = re.search(r"(?m)^Device Minor:\s*([0-9]+)$", _attribute(gpu / "information"))
        if match:
            minors.add("nvidia" + match[1])
    cards = [_DEV / name for name in sorted(minors)] if minors else _nodes(_DEV, r"nvidia[0-9]+")
    for path in [_DEV / "nvidiactl", _DEV / "nvidia-uvm", *cards]:
        if _access(path, os.R_OK | os.W_OK) is False:
            yield f"CUDA 设备 {path} 缺少读写权限，请核对 SSH 账号的设备组或 ACL"

    # Any accessible IMEX channel can be used. Matching channels across both
    # ends and actual device access are verified by the Fabric operation.
    directory = _DEV / "nvidia-caps-imex-channels"
    channels = {_access(node, os.R_OK) for node in _nodes(directory, r"channel[0-9]+")}
    if (False in channels and True not in channels) or (
            os.access(directory, os.F_OK) and not os.access(directory, os.X_OK)):
        yield f"IMEX 通道 {directory} 无法访问，请为配对托盘的 SSH 账号授权同一通道"


def _rdma_gaps():
    active = False
    for item in _nodes(_SYS / "infiniband_verbs", r"uverbs[0-9]+"):
        dev = _attribute(item / "ibdev")
        if not re.fullmatch(r"mlx5_[0-9]+", dev):
            continue
        base = _SYS / "infiniband" / dev
        # Only active CX-8 and BF3 ports take part in the single-transfer check.
        for path in (base / "device/uevent", base / "device/../uevent"):
            match = re.search(r"(?im)^PCI_ID=([0-9a-f:]+)$", _attribute(path))
            if match:
                break
        if not match or match[1].lower() not in ("15b3:1023", "15b3:a2dc"):
            continue
        if not any(re.fullmatch(r"4:\s*ACTIVE", _attribute(port / "state"), re.I)
                   for port in _nodes(base / "ports", r"[0-9]+")):
            continue
        node = _DEV / "infiniband" / item.name
        allowed = _access(node, os.R_OK | os.W_OK)
        if allowed is None:
            continue
        if not allowed:
            yield f"RDMA {dev} 的 {node} 缺少读写权限，请核对 SSH 账号的设备组或 ACL"
        active = True

    # A 4 KiB MR pins at least one system page. Do not guess how many
    # additional pages the provider may require for its queues.
    if active:
        soft, _ = resource.getrlimit(resource.RLIMIT_MEMLOCK)
        page = os.sysconf("SC_PAGE_SIZE")
        caps = re.search(r"(?im)^CapEff:\s*([0-9a-f]+)$", _attribute(_PROC / "self/status"))
        if (soft != resource.RLIM_INFINITY and soft < page and caps
                and not int(caps[1], 16) & (1 << 14)):  # CAP_IPC_LOCK
            yield f"RDMA 锁页限额 memlock 为 {soft} 字节，不足一页（{page} 字节），请核对 SSH 会话的 ulimit -l"


def device_gaps() -> "list[str]":
    """Report explicit permission problems only. A clean probe does not certify devices."""
    return [*_cuda_gaps(), *_rdma_gaps()]


def _restricted(path):
    # stat can fail on a protected parent before we reach the file itself.
    try:
        path.stat()
    except PermissionError:
        return True
    except OSError:
        return False
    return not os.access(path, os.R_OK)


def _required():
    """Concrete command lines for restricted files and devices. Never open a disk here."""
    for name in ("product_serial", "board_serial", "chassis_serial"):
        path = _SYS / "dmi/id" / name
        if _restricted(path):
            yield ["/usr/bin/cat", str(path)]
    nodes = Path("/etc/nvidia-imex/nodes_config.cfg")
    if _restricted(nodes):
        yield ["/usr/bin/cat", str(nodes)]
    if _attribute(_PROC / "sys/kernel/dmesg_restrict") == "1":
        yield ["/usr/bin/dmesg", "--color=never"]
    if os.path.isfile("/usr/sbin/dmidecode") and not os.access("/sys/firmware/dmi/tables/DMI", os.R_OK):
        yield ["/usr/sbin/dmidecode", "--type", "2,4,17"]
    if os.path.isfile("/usr/bin/ipmitool") and any(
            _access(_DEV / p, os.R_OK | os.W_OK) is False for p in ("ipmi0", "ipmi/0", "ipmidev/0")):
        for args in ("mc info", "fru print", "sel list last 32", "sdr elist all"):
            yield ["/usr/bin/ipmitool", *args.split()]
    for path in _nodes(_DEV, r"nvme[0-9]+"):
        if os.path.isfile("/usr/sbin/nvme"):
            yield ["/usr/sbin/nvme", "smart-log", str(path), "-o", "json"]
    for path in _nodes(_DEV, r"nvme[0-9]+n[0-9]+"):
        if not os.access(path, os.R_OK):
            yield ["/usr/bin/dd", "if=" + str(path), "of=/dev/null", "bs=4096",
                   "count=1", "iflag=direct,nofollow,nonblock"]


def check(secret=b""):
    """Test a protected read and query sudo policy for the other actual device paths."""
    import pwd
    import subprocess
    import time

    gaps = device_gaps()
    result = dict(user=pwd.getpwuid(os.geteuid()).pw_name, gaps=gaps, password=False, checked=0, authenticated=False)
    if not os.geteuid():
        return result
    end = time.monotonic() + 6

    def run(argv, flags, credential=b""):
        options = dict(input=credential + b"\n") if credential else dict(stdin=subprocess.DEVNULL)
        args = ["-S", "-p", ""] if credential else ["-n"]
        # -k together with a command or -v ignores prior tickets without
        # invalidating or refreshing them. The collector uses a new SSH session.
        command = ["--", *argv] if argv else []
        return subprocess.run(["/usr/bin/sudo", *args, "-k", *flags, *command],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              timeout=min(4, max(0, end - time.monotonic())),
                              env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}, **options)

    listed = False
    for argv in _required():
        # Perform an actual protected serial read, discarding output on this host.
        # Use sudo -l for the other commands. Do not open disks or poll sensors.
        flags = [] if argv[0] == "/usr/bin/cat" else ["-l"]
        try:
            proc = run(argv, flags)
            if proc.returncode and b"password is required" in proc.stderr:
                if not secret:
                    result["password"] = True
                    break
                proc = run(argv, flags, secret)
                if proc.returncode:
                    gaps.append("sudo 未通过，请核对密码和授权 " + " ".join(argv))
                    result["authenticated"] = False
                    break
                result["authenticated"] = True
        except (OSError, subprocess.TimeoutExpired):
            gaps.append("无法执行 sudo 或核对授权超时，请检查 /usr/bin/sudo 和认证服务")
            break
        if proc.returncode:
            gaps.append("请核对 sudo 授权 " + " ".join(argv))
            if b"sudoers" in proc.stderr:
                break
        else:
            result["checked"] += 1
            listed |= bool(flags)
    else:
        # sudoers listpw=any may allow a password-free rule lookup while the
        # actual device command still needs authentication. Never run it here.
        if listed and not result["authenticated"]:
            try:
                proc = run([], ["-v"])
                if proc.returncode and b"password is required" in proc.stderr:
                    result["mixed"] = True
                    if not secret:
                        result["password"] = True
                        return result
                    proc = run([], ["-v"], secret)
                    result["authenticated"] = not proc.returncode
                if proc.returncode:
                    gaps.append("无法确认 sudo 混合授权，请核对密码和受限命令的规则")
            except (OSError, subprocess.TimeoutExpired):
                gaps.append("sudo 认证核对未完成，请检查授权和认证服务")
    return result
