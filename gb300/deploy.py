"""One SSH command per phase. Distribute only trusted collector source via stdin."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from .worker import Context

ROOT = Path(__file__).parent
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
       "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no"]


def hosts_from(text):
    # GB300-Test acceptance.hosts_from, keeping the physical T01..T18 order.
    hosts = [s.strip() for s in text.splitlines() if s.strip() and not s.lstrip().startswith("#")]
    if len(hosts) != 18 or len(set(h.lower() for h in hosts)) != 18:
        raise ValueError("需要 T01 至 T18 共 18 个不同地址")
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", h)
           or h.startswith("192.0.2.") for h in hosts):
        raise ValueError("请替换示例，使用管理 IPv4 或主机名，每行一个")
    return hosts


def payload(tray, host, hosts, active=None):
    # Never interpolate configuration into shell commands. Only bundled Python
    # modules are compiled, while configuration crosses as JSON literals.
    names = ["worker", "extras", "checks", "disks"] if active is None else ["worker", "modules", "power"]
    lines = ["import json, types, sys, os, signal", "signal.alarm(75)" if active is None else "signal.alarm(36)"]
    for name in names:
        source = (ROOT / (name + ".py")).read_text(encoding="utf-8")
        lines += [f"{name}=types.ModuleType('{name}')", f"exec(compile({source!r},'{name}.py','exec'),vars({name}))"]
    params = json.dumps([tray, host, hosts])
    lines += [f"ctx=worker.Context(*json.loads({params!r}))"]
    if active is None:
        lines += ["result=worker.inspect(ctx,[extras,checks,disks])"]
    else:
        tiny = (ROOT.parent / "tools" / "gpu_gemm_bench.py").read_text(encoding="utf-8")
        lines += [f"result=power.run(ctx, modules, {tiny!r}, json.loads({json.dumps(active)!r}))"]
    lines += ["print(json.dumps(result,allow_nan=False))"]
    return ("\n".join(lines) + "\n").encode()


def ssh_command(host, command):
    user = os.environ.get("SSH_USER", "")
    if user and not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]*", user):
        raise ValueError("SSH_USER 格式不正确")
    return [*SSH, *(["-l", user] if user else []), host, command]


def fetch(index, hosts, local=False, active=None):
    tray, host = f"T{index+1:02d}", hosts[index]
    seconds = 85 if active is None else 42
    cmd = [sys.executable, "-I", "-B", "-"] if local else ssh_command(
        host, f"timeout -k 1 {seconds-4} python3 -I -B -")
    ctx = Context(tray, host, hosts)
    section = "host" if active is None else "function"
    try:
        p = subprocess.run(cmd, input=payload(tray, host, hosts, active), capture_output=True, timeout=seconds)
        ctx.raw["transport"] = dict(rc=p.returncode, stderr=p.stderr.decode(errors="replace")[-2048:])
        if p.returncode:
            raise ValueError(f"清点进程退出 {p.returncode}")
        result = json.loads(p.stdout)
        if (result["tray"] != tray or result["host"] != host or not isinstance(result["raw"], dict)
                or not isinstance(result["rows"], list) or not result["rows"] or any(
                    r["tray"] != tray or not isinstance(r["details"], dict) or
                    not isinstance(r["summary"], str) or not isinstance(r["device"], str)
                    or r["status"] not in ("PASS","FAIL","WARN","SKIP","UNKNOWN") for r in result["rows"])):
            raise ValueError("托盘身份或输出结构错误")
        for r in result["rows"]:
            if r["status"] == "PASS" and any(key not in result["raw"] for key in r["evidence"]):
                r.update(status="UNKNOWN", summary="缺少原始证据")
        result["raw"]["transport" if active is None else "active_transport"] = ctx.raw["transport"]
        return result
    except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        reason = type(exc).__name__
        ctx.raw.setdefault("transport", {"error":reason})
        if ctx.raw["transport"].get("rc"):
            reason += " rc=" + str(ctx.raw["transport"]["rc"])
        ctx.add(section, "transport", "UNKNOWN", f"连接、超时或输出异常 {reason}，请核查托盘", evidence="transport")
        return ctx.finish()


def check_tools(hosts):
    """Verify the runtime used for in-memory distribution, without installing software."""
    from concurrent.futures import ThreadPoolExecutor
    probe = b"""import sys, shutil, json
tools = 'lscpu lspci nvme ip ethtool rdma devlink ipmitool dmidecode nvidia-smi nvidia-imex-ctl ping'.split()
print(json.dumps([list(sys.version_info[:2]), [x for x in tools if not shutil.which(x)]]))
"""

    def check(index):
        host = hosts[index]
        cmd = ssh_command(host, "timeout -k 1 8 python3 -I -B -")
        try:
            proc = subprocess.run(cmd, input=probe, capture_output=True, timeout=16, check=True)
            version, missing = json.loads(proc.stdout)
            if not isinstance(missing, list) or version < [3, 9]:
                return False, "请核对 Python 版本"
            note = "缺少 " + "、".join(missing) if missing else "程序与采集工具就绪"
            return not missing, note
        except (subprocess.SubprocessError, OSError, ValueError, TypeError):
            return False, "连接、解释器或工具检查失败"

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(check, range(len(hosts))))
    for i, (ok, text) in enumerate(results, 1):
        print(f"T{i:02d}", text)
    count = sum(ready for ready, _ in results)
    print(f"整柜环境就绪 {count}/18")
    return 0 if count == 18 else 1
