"""Read-only evidence capture on one tray. Only fixed queries may retry via sudo."""
import datetime as dt
import errno
import os
import re
import subprocess
import time


_READ_ONLY = {
    ("dmidecode", "--type", "2,4,17"): "/usr/sbin/dmidecode",
    ("ipmitool", "sdr", "elist", "all"): "/usr/bin/ipmitool",
    ("ipmitool", "mc", "info"): "/usr/bin/ipmitool",
    ("ipmitool", "fru", "print"): "/usr/bin/ipmitool",
    ("ipmitool", "sel", "list", "last", "32"): "/usr/bin/ipmitool",
    ("dmesg", "--color=never"): "/usr/bin/dmesg",
}
_SERIALS = {"/sys/class/dmi/id/" + name for name in ("product_serial", "board_serial", "chassis_serial")}


def _approved_path(argv):
    if (len(argv) == 5 and argv[:2] == ["nvme", "smart-log"] and argv[3:] == ["-o", "json"]
            and re.fullmatch(r"/dev/nvme[0-9]+", argv[2])):
        return "/usr/sbin/nvme"
    return _READ_ONLY.get(tuple(argv))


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
    if isinstance(exc, PermissionError) or re.search(
            r"\b(permission denied|operation not permitted|insufficient permissions?|access denied|"
            r"must be root|requires root privileges)\b", message, re.I):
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
        self.raw, self.rows = {}, []
        self.started = stamp()
        self.deadline = time.monotonic() + 95

    def add(self, section, device, status, summary, details=None, evidence=None):
        keys = [evidence] if isinstance(evidence, str) else list(evidence or [])
        if status not in ("PASS", "FAIL", "SKIP", "UNKNOWN", "WARN"):
            status = "UNKNOWN"
        if section != "function" and status in ("UNKNOWN", "SKIP"):
            failed = [self.raw[k] for k in keys if isinstance(self.raw.get(k), dict) and self.raw[k].get("rc")]
            if failed:
                notes = "，".join(dict.fromkeys(_failure_note(entry) for entry in failed))
                if all(entry.get("skip_reason") for entry in failed):
                    status = "SKIP"
                    details = dict(details or {}, skip_reason=failed[0]["skip_reason"], skip_note=notes)
                summary = f"{notes}。{summary}"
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
            if self.allow_sudo and path in _SERIALS and exc.errno in (errno.EACCES, errno.EPERM):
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
        if self.allow_sudo and entry.get("skip_reason") == "permission":
            path = _approved_path(argv)
            left = remaining - (time.monotonic() - start)
            if path and left > 0:
                retry = self._run(key, [path, *argv[1:]], left, sudo=True)
                retry["first_attempt"] = entry
                entry = retry
        self.raw[key] = entry
        return entry["rc"], entry["stdout"]

    @staticmethod
    def _run(key, argv, remaining, *, sudo=False):
        start = time.monotonic()
        tool = os.path.basename(argv[0])
        if sudo:
            argv = ["/usr/bin/sudo", "-n", "--", *argv]
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"} if sudo else os.environ
        out = err = ""
        error = None
        try:
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, 0)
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
        if "-x" in argv and argv[0] == "nvidia-smi":
            out = re.sub(r"<processes>.*?(?:</processes>|$)", "<processes/>", out, flags=re.S)
        if len(out) > 2_000_000 or len(err) > 65536:
            out, err, rc = out[:2_000_000], err[:65536] + " [truncated]", 125
        entry = {"at": stamp(), "args": argv, "rc": rc, "stdout": out, "stderr": err,
                 "seconds": round(time.monotonic()-start, 3)}
        reason = _unavailable(tool, rc, err, out, error)
        if sudo and rc not in (0, 124, 125) and (error or re.search(r"^sudo:", err, re.M)):
            reason = "permission", f"权限不足，sudo -n 无法执行 {tool}，请核对安装状态和授权"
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
        ctx.add("host", "sysfs", "SKIP", f"权限不足，{len(denied)} 个系统属性无法读取，路径见原始记录",
                {"skip_reason": "permission", "paths": denied}, "sysfs")
    return ctx.finish()
