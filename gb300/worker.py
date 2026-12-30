"""Read-only evidence capture on one tray. Only fixed queries may retry via sudo."""
import datetime as dt
import errno
import ipaddress
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET


_READ_ONLY = {
    ("findmnt", "-nro", "MAJ:MIN", "-T", "/"): "/usr/bin/findmnt",
    ("lscpu",): "/usr/bin/lscpu",
    ("lscpu", "--all", "--parse=CPU,CORE,SOCKET,NODE,ONLINE"): "/usr/bin/lscpu",
    ("dmidecode", "--type", "2,4,17"): "/usr/sbin/dmidecode",
    ("ipmitool", "sdr", "elist", "all"): "/usr/bin/ipmitool",
    ("ipmitool", "mc", "info"): "/usr/bin/ipmitool",
    ("ipmitool", "fru", "print"): "/usr/bin/ipmitool",
    ("ipmitool", "sel", "list", "last", "32"): "/usr/bin/ipmitool",
    ("dmesg", "--color=never"): "/usr/bin/dmesg",
    ("cat", "/etc/nvidia-imex/nodes_config.cfg"): "/usr/bin/cat",
    ("nvidia-imex-ctl", "-N"): "/usr/bin/nvidia-imex-ctl",
    ("devlink", "dev", "info"): "/usr/sbin/devlink",
    ("rdma", "link", "show"): "/usr/bin/rdma",
    ("ip", "-j", "-4", "addr", "show", "scope", "global"): "/usr/bin/ip",
    ("ls", "-1", "/sys/class/nvme"): "/usr/bin/ls",
    ("ls", "-1", "/sys/class/infiniband"): "/usr/bin/ls",
    ("lsblk", "-bJ", "--tree=KNAME", "-o", "KNAME,TYPE,SIZE,SERIAL,MAJ:MIN"): "/usr/bin/lsblk",
    ("lspci", "-Dnn"): "/usr/bin/lspci",
    ("systemctl", "is-active", "nvidia-imex"): "/usr/bin/systemctl",
    ("systemctl", "is-active", "nvidia-persistenced"): "/usr/bin/systemctl",
    ("nvidia-smi", "-q", "-x"): "/usr/bin/nvidia-smi",
    ("nvidia-smi", "nvlink", "-s"): "/usr/bin/nvidia-smi",
    ("nvidia-smi", "nvlink", "-e"): "/usr/bin/nvidia-smi",
    ("nvidia-smi", "topo", "-m"): "/usr/bin/nvidia-smi",
    ("nvidia-smi", "--query-compute-apps=gpu_uuid", "--format=csv,noheader"): "/usr/bin/nvidia-smi",
    ("nvidia-smi", "--query-gpu=index,uuid,temperature.gpu,utilization.gpu",
     "--format=csv,noheader,nounits"): "/usr/bin/nvidia-smi",
    ("nvidia-smi", "--query-gpu=index,uuid,name,memory.total,driver_version,vbios_version,serial,"
     "pci.bus_id,temperature.gpu,power.draw", "--format=csv,noheader,nounits"): "/usr/bin/nvidia-smi",
}
_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
_IFACE = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}"
_SYSFILES = re.compile(
    r"/proc/(?:meminfo|sys/kernel/random/boot_id)|/sys/(?:class/dmi/id/(?:sys_vendor|product_(?:name|serial|version|sku)|board_(?:vendor|name|serial|version)|"
    r"bios_(?:vendor|version|date)|chassis_(?:vendor|serial))"
    r"|devices/system/(?:edac/mc/mc[0-9]+/(?:ce_count|ue_count|mc_name)|node/node[0-9]+/meminfo)"
    r"|devices/system/cpu/cpu[0-9]+/topology/thread_siblings_list"
    r"|class/thermal/thermal_zone[0-9]+/(?:type|temp)"
    r"|class/hwmon/hwmon[0-9]+/(?:name|temp[0-9]+_(?:input|label))"
    r"|bus/pci/devices/[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]/"
    r"(?:aer_dev_(?:correctable|nonfatal|fatal)|current_link_(?:speed|width)|max_link_width)"
    r"|bus/pci/devices/[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]/uevent"
    r"|class/block/nvme[0-9]+n[0-9]+/(?:device/serial|dev)"
    r"|class/nvme/nvme[0-9]+/(?:serial|model|firmware_rev|state|address|device/current_link_(?:speed|width))"
    rf"|class/net/{_IFACE}/(?:device/uevent|carrier_down_count)"
    r"|class/infiniband/mlx5_[0-9]+/(?:fw_ver|board_id|node_guid|device/(?:numa_node|uevent|current_link_(?:width|speed))"
    r"|ports/[1-9][0-9]*/(?:rate|state|link_layer|phys_state|counters/(?:link_downed|port_rcv_errors|"
    r"port_xmit_discards|symbol_error))))")
_DENIED = re.compile(r"\b(?:permission denied|operation not permitted|insufficient (?:access |user )?permissions?|"
                     r"access denied|not authorized|must be root|requires root privileges|must be run as root|"
                     r"insufficient privileges|requires elevated privileges|not enough permissions)\b", re.I)


def _approved_path(argv):
    if (len(argv) == 5 and argv[:2] == ["nvme", "smart-log"] and argv[3:] == ["-o", "json"]
            and re.fullmatch(r"/dev/nvme[0-9]+", argv[2])):
        return "/usr/sbin/nvme"
    if (argv[:-1] in (["ethtool", "-S"], ["ethtool", "-I", "--show-fec"])
            and re.fullmatch(_IFACE, argv[-1])):
        return "/usr/sbin/ethtool"
    if argv[:2] == ["ls", "-1"] and len(argv) == 3 and re.fullmatch(
            r"/sys/class/infiniband/mlx5_[0-9]+/ports", argv[2]):
        return "/usr/bin/ls"
    return _READ_ONLY.get(tuple(argv))


def _addresses(src, dst):
    try:
        a, b = ipaddress.ip_address(src), ipaddress.ip_address(dst)
    except ValueError:
        return False
    return (a.version == b.version and a != b and all(
        str(v) == s and "%" not in s and not (v.is_unspecified or v.is_multicast or v.is_loopback)
        for s, v in ((src, a), (dst, b))))


def _approved(argv):
    if not argv or not all(isinstance(a, str) for a in argv):
        return False
    if argv[0] == "/usr/bin/cat" and len(argv) == 2 and _SYSFILES.fullmatch(argv[1]):
        return True
    if argv[0] == "/usr/bin/dd":
        return (len(argv) == 6 and re.fullmatch(r"if=/dev/nvme[0-9]+n[0-9]+", argv[1]) is not None
                and argv[2:] == ["of=/dev/null", "bs=4096", "count=1", "iflag=direct,nofollow,nonblock"])
    if argv[0] == "/usr/bin/ping":
        return (len(argv) == 13 and argv[1:3] == ["-n", "-I"] and re.fullmatch(_IFACE, argv[3]) is not None
                and argv[3] != "lo" and argv[4] == "-I" and argv[6:12] == ["-c", "1", "-W", "1", "-w", "1"]
                and _addresses(argv[5], argv[-1]))
    if argv[0] == "/usr/bin/ip":
        if argv[1:] == ["-j", "addr", "show"]:
            return True
        if len(argv) == 7 and argv[1:4] == ["-j", "route", "get"] and argv[5] == "from":
            return _addresses(argv[6], argv[4])
    return _approved_path([os.path.basename(argv[0]), *argv[1:]]) == argv[0]


def _xml_denied(key, text):
    """Ignore privilege notices on unrelated telemetry such as power_smoothing."""
    if not _DENIED.search(text):
        return False
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return True
    if root.tag != "nvidia_smi_log":
        return True
    guard = key.endswith("_hbm")
    used = {"uuid", "memory_temp", "memory_temperature", "temperature"}
    if not guard:
        used.update(("cuda_version", "product_architecture", "board_part_number", "img_version",
                     "gsp_firmware_version", "current_ecc", "current_power_limit", "power_limit",
                     "current_link_gen", "max_link_gen", "current_link_width", "max_link_width",
                     "fabric", "gpu_fabric", "ecc_errors", "remapped_rows", "gpu_recovery_action",
                     "clocks_event_reasons", "clocks_throttle_reasons"))
    for node in root.iter():
        if node.tag in used and _DENIED.search(node.text or ""):
            return True
        if not guard and node.tag in ("fabric", "gpu_fabric", "ecc_errors", "remapped_rows",
                                      "gpu_recovery_action", "clocks_event_reasons", "clocks_throttle_reasons"):
            if any(_DENIED.search(value) for value in node.itertext()):
                return True
    return False


def _refused(tool, rc, err, out, key=""):
    # Some tools exit successfully despite netlink errors or restricted fields.
    if rc < 0 or rc in (124, 125):
        return False
    if re.search(r"\b(?:input/output error|I/O error|timed? out|(?<!-)timeout|hardware error|device lost)\b", err, re.I):
        return False
    if _DENIED.search(err) or (rc and _DENIED.search(out)):
        return True
    if tool == "nvidia-smi" and (key == "gpu_xml" or key.endswith("_hbm")):
        return _xml_denied(key, out)
    if tool in ("nvidia-smi", "nvme", "nvidia-imex-ctl", "devlink", "ethtool") and _DENIED.search(out):
        return True
    # ipmitool probes several device aliases. The last ENOENT can mask EACCES on /dev/ipmi0.
    if tool == "ipmitool" and rc and re.search("could not open device at /dev/ipmi", err + out, re.I):
        for path in ("/dev/ipmi0", "/dev/ipmi/0", "/dev/ipmidev/0"):
            if os.path.exists(path):
                if not os.access(path, os.R_OK | os.W_OK):
                    return True
            else:
                # exists() also returns False for a non-traversable parent.
                try:
                    os.stat(path)
                except PermissionError:
                    return True
                except OSError:
                    continue
    return False


def stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _unavailable(tool, rc, error, output, exc):
    """Only classify explicit refusals. Timeouts and ambiguous failures stay unknown."""
    if rc <= 0 or rc in (124, 125):
        return None
    if isinstance(exc, FileNotFoundError):
        return "missing_tool", f"缺少 {tool}，当前环境不支持此项检查"
    message = error.strip() or output.strip()
    if re.search(r"\b(?:input/output error|I/O error|timed? out|timeout|hardware error|device lost)\b", message, re.I):
        return None
    if isinstance(exc, PermissionError) or _DENIED.search(message):
        return "permission", f"权限不足，无法执行 {tool} 或读取对应设备"
    if (exc and exc.errno in (errno.ENOSYS, errno.EOPNOTSUPP)) or re.search(
            r"\b(?:not supported|unsupported (?:operation|command|option)|function not implemented|"
            r"unrecogni[sz]ed option|unknown option)\b", message, re.I):
        return "unsupported", f"当前设备或工具不支持此项 {tool} 查询"
    return None


def _failure_note(entry):
    if entry.get("skip_note"):
        return entry["skip_note"]
    rc = entry["rc"]
    tool = (entry.get("args") or ["查询命令"])[0]
    if rc == 124:
        return f"{tool} 超时或已到托盘采集时限"
    if rc == 125:
        return f"{tool} 输出超限，记录已截断"
    if rc == 126:
        return f"{tool} 无法启动，请核对程序及权限"
    return f"{tool} 查询异常，退出码 {rc}"


class Context:
    def __init__(self, tray, host, hosts, *, allow_sudo=False):
        self.tray, self.host, self.hosts = tray, host, hosts
        self.allow_sudo = allow_sudo is True and os.geteuid() != 0
        self.secret = b""
        self.raw, self.rows = {}, []
        self.started = stamp()
        self.deadline = time.monotonic() + 95

    def sudo(self, argv, timeout):
        """Only validated system binaries. Never run the collector, shell or user code as root."""
        if not self.allow_sudo or not _approved(argv):
            raise PermissionError("未获准的 sudo 命令")
        start = time.monotonic()
        options = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       env=dict(PATH=_PATH, LC_ALL="C", LANG="C", SYSTEMD_PAGER=""))
        result = subprocess.run(["/usr/bin/sudo", "-n", "--", *argv],
                                stdin=subprocess.DEVNULL, timeout=timeout, **options)
        if self.secret and result.returncode and re.search(
                rb"(?im)^sudo: .*password is required", result.stderr):
            left = timeout - (time.monotonic() - start)
            if left <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            result = subprocess.run(["/usr/bin/sudo", "-S", "-p", "", "--", *argv],
                                    input=self.secret + b"\n", timeout=left, **options)
            if result.returncode and re.search(rb"(?im)incorrect password|authentication failure|sorry, try again", result.stderr):
                self.secret = b""  # Never repeat a rejected password in this process.
        return result

    def add(self, section, device, status, summary, details=None, evidence=None):
        keys = [evidence] if isinstance(evidence, str) else list(evidence or [])
        if status not in ("PASS", "FAIL", "SKIP", "UNKNOWN", "WARN"):
            status = "UNKNOWN"
        if section != "function" and status in ("UNKNOWN", "SKIP"):
            failed = [self.raw[k] for k in keys if isinstance(self.raw.get(k), dict) and self.raw[k].get("rc")]
            if failed:
                notes = "，".join(dict.fromkeys(_failure_note(entry) for entry in failed))
                if any(entry.get("skip_reason") == "permission" for entry in failed):
                    status = "UNKNOWN"
                    details = dict(details or {}, skip_reason="permission", skip_note=notes)
                elif all(entry.get("skip_reason") for entry in failed):
                    status = "SKIP"
                    details = dict(details or {}, skip_reason=failed[0]["skip_reason"], skip_note=notes)
                summary = f"{notes}。{summary}"
        if section not in ("management", "redfish") and status == "SKIP" and (details or {}).get("skip_reason") == "permission":
            status = "UNKNOWN"
        self.rows.append(dict(tray=self.tray, section=section, device=device, status=status,
                              summary=summary, details=details or {}, evidence=keys))

    def read(self, path):
        # Called only for kernel attributes and release metadata. Never log user files.
        if not (path.startswith(("/sys/", "/proc/")) or path == "/etc/os-release"):
            raise ValueError("不支持的清点路径")
        start = time.monotonic()
        try:
            with open(path, errors="replace") as f:
                text = f.read(65536)
            entry = {"text": text}
        except OSError as exc:
            text, entry = "", {"errno": exc.errno}
            if self.allow_sudo and _SYSFILES.fullmatch(path) and exc.errno in (errno.EACCES, errno.EPERM):
                remaining = min(self.deadline, start + 2) - time.monotonic()
                if remaining > 0:
                    retry = self._run("sysfs", ["/usr/bin/cat", path], remaining, sudo=True)
                    entry = {"first_attempt": entry, "sudo": retry}
                    if retry["rc"] == 0:
                        text = retry["stdout"][:65536]
                        entry["text"] = text
                    else:
                        entry["errno"] = exc.errno
        self.raw.setdefault("sysfs", {})[path] = entry
        return text

    def cmd(self, key, argv, seconds=4):
        if key in self.raw or not re.fullmatch(r"[a-zA-Z0-9_.-]+", key):
            raise ValueError("证据标识无效")
        start = time.monotonic()
        # Large in-band SDR tables over KCS/SSIF can take tens of seconds.
        sdr = key == "host_sdr" and argv == ["ipmitool", "sdr", "elist", "all"]
        remaining = min(seconds, 35 if sdr else 6, self.deadline - start)
        entry = self._run(key, argv, remaining)
        # Some NVMe CLI builds print only a generic open error, and some
        # devlink versions return an empty inventory on a restricted socket.
        if self.allow_sudo and _approved_path(argv) and (
                (argv[:2] == ["nvme", "smart-log"] and entry["rc"] not in (0, 124, 125, 126, 127)
                 and os.path.exists(argv[2]) and not os.access(argv[2], os.R_OK)
                 and re.search(r"(failed to open|cannot open|could not open)", entry["stderr"], re.I)
                 and not re.search(r"I/O error|input/output error|timeout", entry["stderr"], re.I))
                or (argv == ["devlink", "dev", "info"] and not entry["rc"] and not entry["stdout"].strip()
                    and os.path.isdir("/sys/class/infiniband/mlx5_0"))):
            entry.update(skip_reason="permission", skip_note="设备访问受限或未取得网卡信息，请核对授权")
        if self.allow_sudo and entry.get("skip_reason") == "permission":
            path = _approved_path(argv)
            left = remaining - (time.monotonic() - start)
            if path and left > 0:
                retry = self._run(key, [path, *argv[1:]], left, sudo=True)
                retry["first_attempt"] = entry
                entry = retry
        self.raw[key] = entry
        return entry["rc"], entry["stdout"]

    def _run(self, key, argv, remaining, *, sudo=False):
        start = time.monotonic()
        tool = os.path.basename(argv[0])
        args = ["/usr/bin/sudo", "-n", "--", *argv] if sudo else argv
        out = err = ""
        error = None
        try:
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, 0)
            if sudo:
                result = self.sudo(argv, remaining)
                if result.args:
                    args = result.args
            else:
                env = dict(os.environ, PATH=_PATH + ":" + os.environ.get("PATH", ""))
                result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, timeout=remaining,
                                        env=dict(env, LC_ALL="C", LANG="C", SYSTEMD_PAGER=""))
            rc, out, err = result.returncode, result.stdout, result.stderr
        except subprocess.TimeoutExpired as exc:
            rc, out, err = 124, exc.output or b"", b"timeout"
        except OSError as exc:
            error = exc
            rc, err = 127 if isinstance(exc, FileNotFoundError) else 126, str(exc)
        decode = lambda s: s.decode("utf-8", errors="replace") if isinstance(s, bytes) else s
        out, err = decode(out), decode(err)
        # Keep fault codes but do not collect unrelated kernel logs, PIDs or process names.
        if key == "kernel_faults" or tool == "dmesg":
            out = "\n".join(re.sub(r"(?i)\b(pid|name|process)\s*[=:].*", "[redacted]", s)
                            for s in out.splitlines() if re.search(
                                r"NVRM: Xid|NVRM: SXid|PCIe Bus Error|AER:.*(?:Uncorrected|Fatal)|GHES.*Hardware Error|EDAC .*\bUE\b|Hardware Error\]?:|uncorrected hardware error", s, re.I))
        if "-x" in argv and tool == "nvidia-smi":
            out = re.sub(r"<processes>.*?(?:</processes>|$)", "<processes/>", out, flags=re.S)
        if len(out) > 2_000_000 or len(err) > 65536:
            out, err, rc = out[:2_000_000], err[:65536] + " [truncated]", 125
        refused = _refused(tool, rc, err, out, key)
        if not rc and refused:
            rc = 126
        entry = {"at": stamp(), "args": args, "rc": rc, "stdout": out, "stderr": err,
                 "seconds": round(time.monotonic()-start, 3)}
        reason = _unavailable(tool, rc, err, out, error)
        if refused and not isinstance(error, FileNotFoundError):
            reason = "permission", f"权限不足，无法执行 {tool} 或读取对应设备"
        if sudo and rc not in (0, 124, 125) and (error or re.search(
                r"^sudo: (?!unable to resolve host)|^Sorry, user .*not allowed", err, re.M)):
            reason = "permission", f"权限不足，sudo -n 无法执行 {tool}，请用交互终端执行 --deploy 核对授权"
            if "-S" in args:
                reason = "permission", f"权限不足，sudo 未能执行 {tool}，请核对密码和命令授权"
        if reason:
            entry.update(skip_reason=reason[0], skip_note=reason[1])
        return entry

    def finish(self):
        return dict(tray=self.tray, host=self.host, started=self.started,
                    finished=stamp(), rows=self.rows, raw=self.raw)


def inspect(ctx, modules):
    boot = ctx.read("/proc/sys/kernel/random/boot_id").strip()
    ctx.add("host", "boot_id", "PASS" if re.fullmatch(r"[a-f0-9-]{36}", boot) else "UNKNOWN",
            "启动标识已采集" if boot else "启动标识不可读", {"boot": boot}, "sysfs")
    for module in modules:
        try:
            module.collect(ctx)
        except Exception as exc:
            ctx.add("host", module.__name__, "UNKNOWN", f"采集器异常 {type(exc).__name__}")
    rc, faults = ctx.cmd("kernel_faults", ["dmesg", "--color=never"])
    ctx.add("host", "kernel", "UNKNOWN" if rc else "WARN" if faults else "PASS",
            "内核日志不可读" if rc else f"当前内核缓冲区有 {len(faults.splitlines())} 条匹配故障记录",
            {"count": None if rc else len(faults.splitlines())}, "kernel_faults")
    after = ctx.read("/proc/sys/kernel/random/boot_id").strip()
    ctx.raw["boot_ids"] = {"before": boot, "after": after}
    if after != boot:
        ctx.add("host", "reboot", "FAIL", "清点期间启动标识变化")
    denied = [path for path, entry in ctx.raw.get("sysfs", {}).items()
              if entry.get("errno") in (errno.EACCES, errno.EPERM)]
    if denied:
        ctx.add("host", "sysfs", "UNKNOWN", f"权限不足，{len(denied)} 个系统属性无法读取，"
                + "、".join(denied[:5]) + (" 等，详见原始记录" if len(denied) > 5 else ""),
                {"skip_reason": "permission", "paths": denied}, "sysfs")
    # A parser may have used another source or omitted an optional field. A final
    # refusal must remain visible even when no device row refers to its command.
    reported = {k for row in ctx.rows if row["details"].get("skip_reason") == "permission"
                for k in row["evidence"]}
    for key, entry in ctx.raw.items():
        if key not in reported and isinstance(entry, dict) and entry.get("skip_reason") == "permission":
            ctx.add("host", key, "UNKNOWN", "受限查询未完成，请核对该命令的授权", evidence=key)
    return ctx.finish()
