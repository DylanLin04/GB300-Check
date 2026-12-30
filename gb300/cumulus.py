"""Cumulus Linux 5.10+ OOB switches. Read operational NVUE tables over verified SSH."""
import re
import subprocess
import time

from .checks import strip_ansi
from .readonly import clean, ReadError

COMMANDS = ("nv show platform", "nv show system health", "nv show interface",
            "nv show system version", "nv show platform firmware")
SSH = ("ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ClearAllForwardings=yes",
       "-o", "PermitLocalCommand=no", "-o", "ControlPath=none", "-o", "ConnectTimeout=4")
TIME_LIMIT = 18


def _read(host, command, end):
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise ReadError("交换机查询达到总时限", "")
    try:
        p = subprocess.run([*SSH, host, command], stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=min(6, remaining))
    except subprocess.TimeoutExpired:
        raise ReadError(f"{command} 查询超时", "") from None
    except FileNotFoundError:
        raise ReadError("T01 缺少 SSH 客户端", "missing_tool") from None
    except OSError:
        raise ReadError("T01 无法启动 SSH，请核对程序与权限", "prerequisite") from None
    if p.returncode:
        error = (p.stderr[:4096] + p.stdout[:4096]).lower()
        if b"host key verification failed" in error or b"host identification has changed" in error:
            raise ReadError("交换机 SSH 主机指纹未核实或已变化", "prerequisite")
        if b"permission denied" in error or b"not authorized" in error or p.returncode == 126:
            raise ReadError(f"{command} 权限不足，请核对 SSH 账号和只读权限", "permission")
        if p.returncode == 127:
            raise ReadError("交换机上找不到 nv，请核对 NVUE 和登录环境", "missing_tool")
        if p.returncode == 255:
            raise ReadError("无法建立或维持交换机 SSH 连接", "")
        if any(word in error for word in (b"not supported", b"invalid choice", b"unknown command")):
            raise ReadError(f"当前 NVUE 不支持 {command}")
        raise ReadError(f"{command} 退出码 {p.returncode}", "")
    if len(p.stdout) > 1024 * 1024:
        raise ReadError(f"{command} 输出超过 1 MiB", "")
    return strip_ansi(p.stdout.decode("utf-8", errors="replace"))


def _value(table, key):
    # Only use the operational column. Repeated fields are ambiguous.
    values = re.findall(r"^[ \t]*" + key + r"[ \t]+([^\r\n]*)", table, re.M)
    if len(values) == 1:
        value = clean(re.split(r"[ \t]{2,}", values[0].strip())[0])
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 /.:_()+-]{0,95}", value):
            return value
    return ""


def _parse(label, output, gaps):
    platform, system, interfaces, version, firmware = output
    model = _value(platform, "product-name") or _value(platform, "model")
    serial = _value(platform, "serial-number")
    health, led = _value(system, "status"), _value(system, "status-led")
    release = _value(version, "product-release") or _value(version, "image") or _value(version, "build-id")
    bios, bmc = _value(firmware, "BIOS"), _value(firmware, "BMC")
    # Never retain the rest of the interface table (addresses, neighbours and descriptions).
    ports = re.findall(r"^[ \t]*(swp[0-9]+(?:s[0-9]+)?)[ \t]+(\S+)", interfaces, re.M)
    up = sum(state == "up" for _, state in ports)
    down = [name for name, state in ports if state == "down"]
    detail = dict(model=model, serial=serial, manufacturer=_value(platform, "manufacturer"),
                  firmware=bios or bmc, bios=bios, bmc=bmc, os_version=release,
                  health=health, status_led=led, port_count=len(ports), ports_up=up, ports_down=down)
    if not model or not serial or model.lower() in ("vx", "cumulus vx"):
        gaps.append("缺少物理交换机型号或序列号")
    if not ports or len(set(p for p, _ in ports)) != len(ports) or up + len(down) != len(ports):
        gaps.append("交换端口状态缺失、重复或无法识别")
    elif not up:
        gaps.append("未发现上线的交换端口")
    if health not in ("OK", "Not OK"):
        gaps.append("无法核实系统健康状态")
    if not release:
        gaps.append("未读到系统版本")
    if not (bios or bmc):
        gaps.append("未读到 BIOS 或 BMC 固件")
    state = "PASS"
    if health == "Not OK":
        state = "FAIL"
    elif gaps:
        state = "UNKNOWN"
    elif led and led != "green":
        state = "WARN"
    summary = f"NVUE 系统健康 {health or '未确认'}，交换端口上线 {up}/{len(ports)}"
    if led:
        summary += "，状态灯 " + led
    if gaps:
        summary += "。" + "，".join(gaps)
    return [dict(device=label, status=state, summary=summary, details=detail)]


def probe(host, label):
    """Only query the configured alias. No privilege escalation or topology discovery."""
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}", host):
        raise ReadError("交换机 SSH 别名或地址无效", "prerequisite")
    end = time.monotonic() + TIME_LIMIT
    output, gaps = [""] * len(COMMANDS), []
    for index, command in enumerate(COMMANDS):
        try:
            output[index] = _read(host, command, end)
        except ReadError as exc:
            if not any(output) and exc.reason != "unsupported":
                raise
            gaps.append(str(exc))
            if exc.reason in ("permission", "prerequisite", "missing_tool") or time.monotonic() >= end:
                break
    return _parse(label, output, gaps)
