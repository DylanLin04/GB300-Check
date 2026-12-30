"""T01 uses SSH to inspect each tray and, when requested, send verified offline tools."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import getpass
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import warnings

from .worker import Context, stamp

ROOT = Path(__file__).parent
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
       "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no"]


def hosts_from(text):
    # Keep the physical order of trays T01 through T18.
    hosts = [s.strip() for s in text.splitlines() if s.strip() and not s.lstrip().startswith("#")]
    if len(hosts) != 18 or len({h.lower().removesuffix(".") for h in hosts}) != 18:
        raise ValueError("需要 T01 至 T18 共 18 个不同地址")
    for slot, host in enumerate(hosts, 1):
        name = host.removesuffix(".")
        if re.fullmatch(r"[0-9.]+", host):
            try:
                address = ipaddress.IPv4Address(host)
                valid = (str(address) == host and not host.startswith("192.0.2.")
                         and not address.is_multicast and not address.is_unspecified
                         and host != "255.255.255.255")
            except ValueError:
                valid = False
        else:
            valid = len(name) <= 253 and all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in name.split("."))
        if not valid:
            raise ValueError(f"T{slot:02d} 请替换示例或无效地址，使用管理 IPv4 或主机名，每行一个")
    return hosts


def payload(tray, host, hosts, active=None, *, imex_hosts=None, imex_off=None, port_rules=None, allow_sudo=False):
    # Never interpolate configuration into shell commands. Only bundled Python
    # modules are compiled, while configuration crosses as JSON literals.
    names = ["worker", "extras", "checks", "disks"] if active is None else ["worker", "modules", "power"]
    lines = ["import json, types, sys, os, signal", "if sys.version_info < (3, 9): sys.exit(78)",
             "signal.alarm(105)" if active is None else "signal.alarm(36)"]
    for name in names:
        source = (ROOT / (name + ".py")).read_text(encoding="utf-8")
        lines += [f"{name}=types.ModuleType('{name}')", f"exec(compile({source!r},'{name}.py','exec'),vars({name}))"]
    params = json.dumps([tray, host, hosts])
    lines += [f"ctx=worker.Context(*json.loads({params!r}), allow_sudo={allow_sudo is True})",
              "ctx.secret=globals().pop('_secret',b'')"]
    if active is None:
        options = json.dumps([imex_hosts or hosts, imex_off or [], port_rules or []])
        lines += [f"ctx.imex_hosts,ctx.imex_off,ctx.port_rules=json.loads({options!r})",
                  "result=worker.inspect(ctx,[extras,checks,disks])"]
    else:
        tiny = (ROOT.parent / "tools" / "gpu_gemm_bench.py").read_text(encoding="utf-8")
        lines += [f"result=power.run(ctx, modules, {tiny!r}, json.loads({json.dumps(active)!r}))"]
    lines += ["print(json.dumps(result,allow_nan=False))"]
    return ("\n".join(lines) + "\n").encode()


def ssh_command(host, command):
    # Use the login selected by SSH, also for preflight and installation.
    return [*SSH, host, command]


def _runtime_gap(rc, stderr):
    if rc and "sudo:" in stderr.lower():
        return "permission", "远端 sudo -n 未获授权或无法执行，请核对 SSH 账号和 sudo 授权"
    if rc == 78:
        return "unsupported", "当前 Python 版本不支持采集程序，需要 Python 3.9 或更高版本"
    if rc in (126, 127):
        for tool in ("python3", "timeout"):
            if tool in stderr:
                if rc == 126:
                    return "permission", f"权限不足，不能执行 {tool}"
                return "missing_tool", f"缺少 {tool}，本托盘不支持主机清点"
    return None


# Only a data frame on stdin can carry a password. The source, shell command and
# environment are independent of user input. Length and line breaks are checked at entry.
_READER = ("import sys; _secret=sys.stdin.buffer.readline(1026).rstrip(b'\\n'); "
           "exec(compile(sys.stdin.buffer.read(),'<tray>','exec'))")


def _framed(seconds):
    return shlex.join(["timeout", "-k", "1", str(seconds), "python3", "-I", "-B", "-c", _READER])


def fetch(index, hosts, local=False, active=None, *, secret=b"", **options):
    tray, host = f"T{index+1:02d}", hosts[index]
    seconds = 115 if active is None else 42
    if local:
        cmd = [sys.executable, "-I", "-B", *(["-c", _READER] if secret else ["-"])]
    else:
        cmd = ssh_command(host, _framed(seconds-4) if secret else f"timeout -k 1 {seconds-4} python3 -I -B -")
    ctx = Context(tray, host, hosts)
    section = "host" if active is None else "function"
    try:
        source = payload(tray, host, hosts, active, allow_sudo=True, **options)
        if secret:
            source = secret + b"\n" + source
        p = subprocess.run(cmd, input=source, capture_output=True, timeout=seconds)
        ctx.raw["transport"] = dict(rc=p.returncode, stderr="" if secret else p.stderr.decode(errors="replace")[-2048:])
        if p.returncode:
            gap = _runtime_gap(p.returncode, ctx.raw["transport"]["stderr"])
            if gap and active is None:
                ctx.add(section, "transport", "SKIP", gap[1], {"skip_reason": gap[0]}, "transport")
                return ctx.finish()
            raise ValueError(f"清点进程退出 {p.returncode}")
        result = json.loads(p.stdout)
        # Reject non-finite readings or invalid Unicode on this tray, before
        # they can prevent saving the entire session.
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if (result["tray"] != tray or result["host"] != host or not isinstance(result["raw"], dict)
                or not all(isinstance(result[k], str) for k in ("started", "finished"))
                or not isinstance(result["rows"], list) or not result["rows"] or any(
                    r["tray"] != tray or not isinstance(r["details"], dict) or
                    not isinstance(r["section"], str) or not isinstance(r["evidence"], list) or
                    not all(isinstance(k, str) for k in r["evidence"]) or
                    not isinstance(r["summary"], str) or not isinstance(r["device"], str)
                    or r["status"] not in ("PASS","FAIL","WARN","SKIP","UNKNOWN") for r in result["rows"])):
            raise ValueError("托盘身份或输出结构错误")
        for r in result["rows"]:
            if r["status"] == "PASS" and any(key not in result["raw"] for key in r["evidence"]):
                r.update(status="UNKNOWN", summary="缺少原始证据")
        result["raw"]["transport" if active is None else "active_transport"] = ctx.raw["transport"]
        return result
    except (ValueError, OSError, KeyError, TypeError, OverflowError, RecursionError, subprocess.TimeoutExpired) as exc:
        reason = type(exc).__name__
        ctx.raw.setdefault("transport", {"error":reason})
        if ctx.raw["transport"].get("rc"):
            reason += " rc=" + str(ctx.raw["transport"]["rc"])
        ctx.add(section, "transport", "UNKNOWN", f"连接、超时或输出异常 {reason}，请核查托盘", evidence="transport")
        return ctx.finish()


# Read only. Finding a library in the loader cache does not initialise a GPU.
_PROBE = rb"""import sys, shutil, json, os, subprocess
os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin:' + os.environ.get('PATH', '')
tools = ('sudo cat dd timeout lscpu lsblk findmnt ls uname dmesg getconf dpkg-query systemctl lspci nvme ip ethtool '
         'rdma devlink ipmitool dmidecode nvidia-smi nvidia-imex-ctl ping').split()

def read(path):
    try:
        with open(path, encoding='utf-8') as f:
            return f.read(65536).strip()
    except OSError:
        return ''

def command(*argv):
    try:
        return subprocess.check_output(argv, stderr=subprocess.DEVNULL, timeout=2, text=True).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ''

release = dict(line.split('=', 1) for line in read('/etc/os-release').splitlines() if '=' in line)
cache = command('/sbin/ldconfig', '-p').splitlines()
paths = os.environ.get('LD_LIBRARY_PATH', '').split(':') + ['/usr/lib/aarch64-linux-gnu', '/usr/local/lib']
def found(name):
    candidates = [line.rsplit(' => ', 1)[-1] for line in cache if line.lstrip().startswith(name+' ')]
    candidates.extend(os.path.join(d, name) for d in paths if os.path.isabs(d))
    return any(os.path.isfile(path) for path in candidates)

profile = dict(arch=os.uname().machine, deb=command('dpkg', '--print-architecture'),
               system=release.get('ID', '').strip('"'), version=release.get('VERSION_ID', '').strip('"'),
               page=os.sysconf('SC_PAGE_SIZE'), boot=read('/proc/sys/kernel/random/boot_id'),
               missing_libs=[lib for lib in ('libcuda.so.1', 'libnccl.so.2') if not found(lib)])
missing = [x for x in tools if not shutil.which(x)]
# A separate interpreter isolates native module loader failures. Do not open devices.
probe = "from pyverbs import device, pd, cq, mr, qp, addr, wr, enums, pyverbs_error; print('ready')"
if command(sys.executable, '-I', '-B', '-c', probe) != 'ready':
    missing.append('pyverbs')
print(json.dumps([list(sys.version_info[:2]), missing, profile]))
"""
_BOOT = Path("/proc/sys/kernel/random/boot_id")
_BOOT_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _probe(host):
    cmd = ssh_command(host, "timeout -k 1 8 python3 -I -B -")
    try:
        proc = subprocess.run(cmd, input=_PROBE, capture_output=True, timeout=16)
        if proc.returncode:
            gap = _runtime_gap(proc.returncode, proc.stderr.decode(errors="replace"))
            return {}, gap[1] if gap else f"无法运行采集程序，请核对 SSH、timeout 和 Python（{proc.returncode}）"
        version, missing, *extra = json.loads(proc.stdout)
        if (not isinstance(version, list) or len(version) != 2 or version < [3, 9]
                or not isinstance(missing, list) or not all(isinstance(v, str) for v in missing)):
            return {}, "请核对 Python 版本，要求 3.9 及以上"
        profile = extra[0] if extra else {}
        if not isinstance(profile, dict) or len(extra) > 1:
            return {}, "主机环境信息格式异常"
        profile["missing"] = missing
        return profile, ""
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, RecursionError):
        return {}, "连接、解释器或工具检查失败"


def _profiles(hosts):
    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(_probe, hosts))


def _platform_gap(p):
    if p.get("arch") not in ("aarch64", "arm64") or p.get("deb") != "arm64":
        return "未确认 ARM64 内核和 arm64 软件包架构"
    if p.get("system") != "ubuntu" or p.get("version") != "24.04":
        return "未确认 Ubuntu 24.04"
    if p.get("page") != 65536:
        return "系统页大小不符合 64 KiB 要求"
    return ""


def _describe(p):
    notes = [_platform_gap(p) or "Ubuntu 24.04 ARM64、64 KiB 页"]
    missing = [tool for tool in p["missing"] if tool != "pyverbs"]
    if missing:
        notes.append("缺少或不可执行 " + "、".join(missing))
    if not p["missing"]:
        notes.append("预检工具齐全")
    if "pyverbs" in p["missing"]:
        notes.append("无法导入 pyverbs，请核对 python3-pyverbs、Python 和 RDMA 驱动配套版本")
    libs = p.get("missing_libs")
    if not isinstance(libs, list) or not all(isinstance(v, str) for v in libs):
        notes.append("未取得运行库信息")
    else:
        notes.append("未找到 " + "、".join(libs) if libs else "已找到 libcuda.so.1 和 libnccl.so.2")
    return "，".join(notes)


# Match scripts/install_on_gb300.sh. A partial package is never overwritten.
_OFFLINE_TOOLS = {
    "pciutils": ("lspci",), "dmidecode": ("dmidecode",), "nvme-cli": ("nvme",),
    "ipmitool": ("ipmitool",), "iproute2": ("ip", "rdma", "devlink"),
    "ethtool": ("ethtool",), "iputils-ping": ("ping",),
    "util-linux": ("lscpu", "lsblk", "findmnt", "dmesg"), "libnccl2": ("libnccl.so.2",),
    "python3-pyverbs": ("pyverbs",),
}


def _preparation(results):
    offline, onsite = {}, {}
    package = {cmd: name for name, commands in _OFFLINE_TOOLS.items() for cmd in commands}
    for i, (profile, error) in enumerate(results, 1):
        if error:
            continue
        libs = profile.get("missing_libs")
        missing = profile["missing"] + (libs if isinstance(libs, list) else [])
        for cmd in missing:
            if isinstance(cmd, str):
                group = offline if cmd in package else onsite
                group.setdefault(package.get(cmd, cmd), set()).add(f"T{i:02d}")
    for group, label in ((offline, "离线包中可用的软件包，获准后先预演再补装"), (onsite, "需核对预装项、命令路径和库路径")):
        if group:
            print(label)
            for name, trays in sorted(group.items()):
                print(" ", name, "、".join(sorted(trays)))


def _access(host, secret=b""):
    source = (ROOT / "access.py").read_bytes() + b"\nimport json\nprint(json.dumps(check(_secret)))\n"
    try:
        proc = subprocess.run(ssh_command(host, _framed(10)), input=secret + b"\n" + source,
                              capture_output=True, timeout=18)
        if not proc.returncode:
            data = json.loads(proc.stdout)
            if (isinstance(data, dict) and re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", data.get("user", ""))
                    and isinstance(data.get("gaps"), list) and all(isinstance(s, str) for s in data["gaps"])
                    and type(data.get("password")) is bool and type(data.get("checked")) is int):
                return data
    except (OSError, TypeError, ValueError, subprocess.SubprocessError, RecursionError):
        pass
    return {"user": "", "gaps": ["权限预检未返回有效结果，请核对 SSH 和 Python"], "password": False, "checked": 0}


def _password(prompt):
    # Never fall back to an echoing stdin when the terminal cannot disable echo.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            secret = getpass.getpass(prompt).encode()
        except (getpass.GetPassWarning, EOFError, OSError):
            print("当前终端无法安全输入密码，请在 T01 的交互终端重试。")
            return None
    return secret if len(secret) <= 1024 and not any(c in secret for c in (0, 10, 13)) else None


def authorize(hosts, *, omit=(), local=False):
    """No credentials in plans, environment, argv, saved sessions or management requests."""
    if local:
        from .access import check
        probe = lambda host, secret=b"": check(secret)
    else:
        probe = _access
    interactive = sys.stdin.isatty()
    indexes = [i for i in range(len(hosts)) if f"T{i+1:02d}" not in omit]
    secrets, groups = {}, {}
    print("核对各托盘的 sudo 和设备访问权限。", flush=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = dict(zip(indexes, pool.map(probe, [hosts[i] for i in indexes])))
        for i, row in results.items():
            if row["password"]:
                groups.setdefault(row["user"], []).append(i)
        for user, group in groups.items():
            print("以下托盘需要核对 sudo 密码，请先核对账号和地址。")
            for i in group:
                note = "（可列出规则，执行命令可能仍需密码）" if results[i].get("mixed") else ""
                print(f"  T{i+1:02d} {user}@{hosts[i]}{note}", flush=True)
            if not interactive:
                continue
            def verified(i, row, secret, expected_user=user):
                results[i] = row
                if row.get("authenticated") is True and row["user"] == expected_user:
                    secrets[hosts[i]] = secret
                    return True
                if not row["gaps"]:
                    row["gaps"].append("未确认 sudo 授权，请核对账号和命令权限")
                return False

            prompt = ("以上托盘共用的 sudo 密码（不回显，密码不同请直接回车逐台输入）> "
                      if len(group) > 1 else "此托盘的 sudo 密码（不回显）> ")
            secret = _password(prompt)
            if secret == b"" and len(group) > 1:
                for i in group:
                    individual = _password(f"T{i+1:02d} {user}@{hosts[i]} 的 sudo 密码（不回显）> ")
                    if individual:
                        verified(i, probe(hosts[i], individual), individual)
                continue
            if not secret:
                continue
            # Confirm the first target before using a shared password on the rest.
            first = group[0]
            if not verified(first, probe(hosts[first], secret), secret):
                print(f"T{first+1:02d} 未确认授权，未向其余托盘发送密码。")
                continue
            checks = pool.map(lambda i, password=secret: probe(hosts[i], password), group[1:])
            for i, row in zip(group[1:], checks):
                verified(i, row, secret)
    good = 0
    for i, row in results.items():
        gaps = row["gaps"]
        if row["password"]:
            gaps.append("需要 sudo 密码，请从交互终端重新执行 --deploy 并核对授权")
        if not gaps:
            good += 1
        for note in gaps:
            print(f"T{i+1:02d} 权限待处理  {note}", flush=True)
    print(f"权限预检无已知缺项 {good}/{len(indexes)}", flush=True)
    return secrets, good == len(indexes)


def check_tools(hosts):
    """Probe all hosts. Missing optional tools and libraries affect only their own checks."""
    results = _profiles(hosts)
    # Different SSH names may resolve to the same tray. Detect this before
    # presenting a fully ready rack, using the same identity as collection.
    if len(hosts) == 18:
        boot_ids = [p.get("boot") for p, _ in results]
        try:
            own = _BOOT.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            own = ""
        for i, ((profile, probe_error), boot) in enumerate(zip(results, boot_ids)):
            if probe_error:
                continue
            error = ""
            if not isinstance(boot, str) or not _BOOT_RE.fullmatch(boot):
                error = "无法确认托盘启动标识，请核对该台系统与读取权限"
            elif boot_ids.count(boot) > 1:
                slots = "、".join(f"T{k:02d}" for k, value in enumerate(boot_ids, 1) if value == boot)
                error = f"{slots} 启动标识重复，请核对 SSH 地址是否指向同一台托盘"
            elif i == 0 and boot != own:
                error = "无法确认首行地址对应 T01 本机，请在 T01 核对启动标识和地址顺序"
            if error:
                results[i] = profile, error
    for i, (profile, error) in enumerate(results, 1):
        print(f"T{i:02d}", "，".join(x for x in (error, _describe(profile) if profile else "") if x))
    ready = sum(not err for _, err in results)
    complete = sum(not err and not p["missing"] for p, err in results)
    platform = sum(not err and not _platform_gap(p) for p, err in results)
    libraries = sum(not err and p.get("missing_libs") == [] for p, err in results)
    n = len(hosts)
    print(f"可运行采集程序 {ready}/{n}，预检工具齐全 {complete}/{n}（含 pyverbs 导入检查）")
    print(f"Ubuntu 24.04 ARM64 和 64 KiB 页符合要求 {platform}/{n}，找到 CUDA 和 NCCL 运行库 {libraries}/{n}")
    if min(complete, platform, libraries) < n:
        _preparation(results)
        if ready < n:
            print("请先核对 SSH、托盘地址和启动标识，修正后重新预检。")
        else:
            print("可用 --start 继续检查。未执行的项目和原因见补测清单。")
    _, authorized = authorize(hosts)
    return 0 if authorized and ready == platform == n else 1


def _stage(root, stream):
    """Stream exactly the release's package files, manifest and installer into one tar."""
    source = root / "offline_bundle"
    checks = source / "SHA256SUMS"
    script = root / "scripts" / "install_on_gb300.sh"
    if any(p.is_symlink() for p in (source, checks, script, source / "apt_arm64", script.parent)):
        raise ValueError("离线软件或安装脚本路径不能是符号链接")
    files = {}
    for line in checks.read_text(encoding="utf-8").splitlines():
        entry = re.fullmatch(r"([0-9a-f]{64})  (apt_arm64/[A-Za-z0-9][A-Za-z0-9.+:%_~-]*_(?:arm64|all)\.deb)", line)
        if not entry or entry[2] in files:
            raise ValueError("离线软件清单格式不符、架构不符或含重复软件包")
        files[entry[2]] = source / entry[2]
    if not files:
        raise ValueError("离线软件清单为空")
    files.update({"SHA256SUMS": checks, "install_on_gb300.sh": script})
    with tarfile.open(mode="w|", fileobj=stream) as archive:
        for name, path in files.items():
            if path.is_symlink() or not path.is_file():
                raise ValueError("缺少离线软件文件或文件是符号链接 " + name)
            record = tarfile.TarInfo(name)
            record.size, record.mode = path.stat().st_size, 0o600
            with path.open("rb") as data:
                archive.addfile(record, data)
    return hashlib.sha256(checks.read_bytes()).hexdigest(), hashlib.sha256(script.read_bytes()).hexdigest()


# Arguments are passed separately to bash -c. No hostnames, passwords or site
# settings enter the shell program. A reboot invalidates the read-only probe.
_RECEIVE = r"""
set -euo pipefail
umask 077
[[ $(cat /proc/sys/kernel/random/boot_id) == "$1" ]] || { echo '托盘启动标识变化，未部署'; exit 1; }
tmp=$(mktemp -d /var/tmp/gb300-check.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
cd "$tmp"
tar --no-same-owner --no-same-permissions -xf -
printf '%s  SHA256SUMS\n%s  install_on_gb300.sh\n' "$2" "$3" | sha256sum --quiet -c -
sha256sum --quiet -c SHA256SUMS
bash install_on_gb300.sh plan 2>&1 | tee plan.log
if [[ "$4" == install ]] && ! grep -Fxq -e '已具备所需工具，无需安装' -e '本次无可补装软件' plan.log; then
    grep -q '^待补装 ' plan.log || { echo '无法核实安装计划，未执行'; exit 1; }
    if (( EUID == 0 )); then
        bash install_on_gb300.sh install
    else
        sudo -n bash install_on_gb300.sh install
    fi
fi
echo "GB300-Check $4 OK"
"""


def _send(host, stream, boot, hashes, action, log):
    command = shlex.join(["timeout", "-k", "15", "600", "bash", "-c", _RECEIVE,
                          "gb300-check", boot, *hashes, action])
    stream.seek(0)
    try:
        process = subprocess.run(ssh_command(host, command), stdin=stream, stdout=log,
                                 stderr=subprocess.STDOUT, timeout=630)
        if process.returncode in (124, 137):
            return "超时，请核对远端安装状态，未重试"
        if process.returncode:
            return f"未完成，返回码 {process.returncode}，请核对权限及日志"
        log.seek(max(0, log.tell() - 128))
        tail = log.read()
        if not tail.rstrip().endswith(f"GB300-Check {action} OK".encode()):
            return "缺少远端完成记录，请检查日志"
        return ""
    except subprocess.TimeoutExpired:
        return "超时，请核对远端安装状态，未重试"
    except OSError:
        return "无法启动 SSH 或读取离线包"


def install_tools(hosts, root, logs, *, plan=False):
    """After controller approval and media.verify_tree(), handle T01 through T18 in order."""
    if hosts_from("\n".join(hosts)) != list(hosts):
        raise ValueError("请核对 T01 至 T18 的地址清单")
    phase, action = ("安装预演", "plan") if plan else ("离线安装", "install")
    logs = Path(logs)
    if logs.is_symlink():
        raise ValueError("日志目录不能是符号链接")
    logs.mkdir(parents=True, mode=0o700, exist_ok=True)
    paths = [logs / f"T{i:02d}.log" for i in range(1, 19)]
    if any(path.exists() or path.is_symlink() for path in paths):
        raise ValueError("日志已经存在，请改用空目录")
    print(f"整柜{phase}，逐台日志保存在 {logs}", flush=True)
    own = _BOOT.read_text(encoding="ascii").strip()
    if not _BOOT_RE.fullmatch(own):
        raise ValueError("无法确认本机启动标识，未分发软件")
    with tempfile.TemporaryFile(dir=logs) as stream:
        hashes = _stage(Path(root), stream)
        results = _profiles(hosts)
        counts = Counter(p["boot"] for p, _ in results if isinstance(p.get("boot"), str))
        first = results[0][0]
        blocked = first.get("boot") != own or _platform_gap(first) or counts[own] != 1
        completed = 0
        for i, ((p, err), path, host) in enumerate(zip(results, paths, hosts), 1):
            boot = p.get("boot")
            reason = err or _platform_gap(p)
            if not reason and (not isinstance(boot, str) or not _BOOT_RE.fullmatch(boot) or counts[boot] != 1):
                reason = "托盘启动标识缺失、无效或重复，未分发"
            if blocked:
                reason = reason or "未确认 T01 为唯一主控且运行环境符合要求，整柜未分发"
            with path.open("x+b", buffering=0) as log:
                info = f"{stamp()} T{i:02d} {host} {phase}\n{err or _describe(p)}\n"
                log.write(info.encode())
                if not reason:
                    print(f"T{i:02d} 正在{phase}", flush=True)
                    reason = _send(host, stream, boot, hashes, action, log)
                    log.seek(0)
                    if any(line.startswith("跳过 python3-pyverbs".encode()) for line in log):
                        print(f"T{i:02d} 跳过 python3-pyverbs，保留已有软件。请核对 Python、RDMA 依赖和该台部署日志。")
                    log.seek(0, 2)
                completed += not reason
                result = reason or f"{phase}完成"
                print(f"T{i:02d} {result}", flush=True)
                log.write(f"\n{stamp()} {result}\n".encode())
    print(f"整柜{phase}完成 {completed}/18")
    return 0 if completed == 18 else 1
