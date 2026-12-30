"""Fixed, one-pass functional path. No benchmark options or tunable work factors."""
import csv
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

GPU_COUNT = 4
HOST_ITEMS = {"05_cpu": "cpu", "06_memory": "memory", "07_storage": "nvme", "08_network": "icmp"}
HOST_MODULES = set(HOST_ITEMS)
ACTIVE_MODULES = HOST_MODULES | {"01_gpu", "02_comm_nvlink"}
ALL_MODULES = ACTIVE_MODULES | {"00_env", "03_power"}
SKIP_REASONS = ("permission", "unsupported", "missing_tool")


def guard(ctx, ids, key):
    # Query all four cards. Refuse busy, hot, ambiguous or changing devices.
    rc, out = ctx.cmd(key, ["nvidia-smi", "--query-gpu=index,uuid,temperature.gpu,utilization.gpu",
                            "--format=csv,noheader,nounits"], seconds=2)
    rows = list(csv.reader(out.splitlines(), skipinitialspace=True))
    expected_ids = [uid.lower() for uid in ids]
    if rc or len(rows) != GPU_COUNT or len(set(expected_ids)) != GPU_COUNT or any(len(r) != 4 for r in rows):
        return "GPU 清单不完整"
    if sorted((r[0], r[1].lower()) for r in rows) != list(zip(("0", "1", "2", "3"), expected_ids)):
        return "GPU 身份变化"
    if any(not r[2].isdigit() or not 0 < int(r[2]) < 65 or r[3] != "0" for r in rows):
        return "GPU 温度或利用率不满足空闲条件"
    rc, tasks = ctx.cmd(key + "_busy", ["nvidia-smi", "--query-compute-apps=gpu_uuid",
                                          "--format=csv,noheader"], seconds=2)
    if rc or tasks.strip():
        return "有计算任务或无法确认空闲"
    rc, xml = ctx.cmd(key + "_hbm", ["nvidia-smi", "-q", "-x"], seconds=2)
    try:
        cards = ET.fromstring(xml).findall("gpu") if not rc else []
        if len(cards) != GPU_COUNT or {(c.findtext("uuid") or "").lower() for c in cards} != set(expected_ids):
            return "HBM 温度身份不可核实"
        if any(not 0 < float((card.findtext("temperature/memory_temp") or
                card.findtext("temperature/memory_temperature") or "").split()[0]) < 75 for card in cards):
            return "HBM 温度异常或不可读"
    except (ET.ParseError, ValueError, IndexError):
        return "HBM 温度不可核实"
    return ""


def tiny_once(ctx, source, mode, ids, key):
    expected = dict(shape=[64, 64], checked=4096, mismatches=0) if mode == "matrix" else [10] * 4
    env = dict(os.environ, GB300_ONCE_AUTHORIZED="1")
    try:
        p = subprocess.run([sys.executable, "-I", "-B", "-", mode, *ids], input=source.encode(),
                           capture_output=True, env=env, timeout=9)
        ctx.raw[key] = dict(rc=p.returncode, stdout=p.stdout.decode(errors="replace")[:4096],
                            stderr=p.stderr.decode(errors="replace")[:4096])
        data = json.loads(p.stdout)
        json.dumps(data, allow_nan=False)
        if data["mode"] != mode or data["uuids"] != ids:
            raise ValueError
        if p.returncode == 77:
            if data["status"] != "SKIP" or not isinstance(data["message"], str) or not data["message"].strip():
                raise ValueError
            if "unavailable" in data or "skip_reason" in data:
                if data.get("unavailable") not in (mode, "cuda") or data.get("skip_reason") not in SKIP_REASONS:
                    raise ValueError
                return "SKIP", data["message"], data
            return "SKIP", data["message"], {}
        if p.returncode != 0:
            if (p.returncode != 1 or data["status"] != "FAIL" or
                    not isinstance(data["message"], str) or not data["message"].strip()):
                raise ValueError
            return "FAIL", data["message"], data
        # JSON false and 0.0 compare equal to integer 0 in Python. Compare
        # canonical JSON here so only exact integer counts and sums pass.
        reference = json.dumps(expected, sort_keys=True)
        if data["status"] != "PASS" or json.dumps(data["expected"], sort_keys=True) != reference:
            raise ValueError
        if json.dumps(data["observed"], sort_keys=True) != reference:
            return "FAIL", "结果不一致", data
        return "PASS", ("一次 64×64 FP32 乘法，核对 4096 项" if mode == "matrix" else "同托盘四卡一次 int32 求和") + "，逐值一致", data
    except (FileNotFoundError, PermissionError) as exc:
        ctx.raw[key] = {"error": type(exc).__name__}
        reason = "permission" if isinstance(exc, PermissionError) else "missing_tool"
        note = "权限不足，无法启动 Python 子进程" if reason == "permission" else "找不到 Python 子进程的解释器"
        return "SKIP", note, dict(skip_reason=reason, unavailable="cuda")
    except Exception as exc:
        ctx.raw.setdefault(key, {"error": type(exc).__name__})
        note = "子进程超时" if isinstance(exc, subprocess.TimeoutExpired) else "子进程执行或返回证据异常"
        return "UNKNOWN", f"{note}（{type(exc).__name__}），停止后续操作", {}


def _guard_reason(ctx, ids, key):
    try:
        reason = guard(ctx, ids, key)
    except Exception as exc:
        reason = f"无法复核 GPU 状态（{type(exc).__name__}）"
    if reason:
        for suffix in ("", "_busy", "_hbm"):
            entry = ctx.raw.get(key + suffix, {})
            if entry.get("rc"):
                note = entry.get("skip_note") or f"nvidia-smi 退出码 {entry['rc']}"
                return f"{reason}。{note}"
    return reason


def _host_once(ctx, functional, plan, modules):
    prefixes = {prefix for module, prefix in HOST_ITEMS.items() if module in modules}
    reason = "主机项目未返回记录"
    try:
        options = {"sudo": ctx.sudo} if getattr(ctx, "allow_sudo", False) else {}
        rows = functional.run(plan["facts"], plan["peers"], modules, **options)
        if not isinstance(rows, list):
            raise ValueError
    except Exception as exc:
        rows = []
        reason = f"主机项目执行异常（{type(exc).__name__}），未重试"
    # Archive only structurally valid rows. Each missing module also gets
    # its own raw entry so reporting and replay can filter by item.
    captured, seen, malformed = [], set(), set()
    for row in rows:
        item = row.get("item") if isinstance(row, dict) else None
        if not isinstance(item, str) or not item.partition("/")[2]:
            malformed.update(prefixes)
            continue
        prefix = item.partition("/")[0]
        if prefix not in prefixes:
            continue
        if (row.get("status") not in ("PASS", "SKIP", "FAIL", "INCOMPLETE", "ERROR", "UNKNOWN")
                or not isinstance(row.get("detail"), str) or not row["detail"].strip()
                or row.get("skip_reason") not in (None, *SKIP_REASONS, "prerequisite")
                or not isinstance(row.get("stop_tray", False), bool)):
            malformed.add(prefix)
            continue
        captured.append({key: row[key] for key in ("item", "status", "detail", "skip_reason", "stop_tray")
                         if key in row})
        seen.add(prefix)
    for prefix in sorted((prefixes - seen) | malformed):
        note = "主机项目返回记录格式不正确" if prefix in malformed else reason
        captured.append(dict(item=prefix + "/coverage", status="UNKNOWN", detail=note))
    ctx.raw["host_once"] = captured
    for row in captured:
        details = {"skip_reason": row["skip_reason"]} if row.get("skip_reason") else {}
        if row.get("skip_reason") == "permission" and row["status"] == "SKIP":
            row["status"] = "UNKNOWN"
        ctx.add("function", row["item"], row["status"], row["detail"], details, "host_once")
    return next((r["detail"] for r in captured if r.get("stop_tray")), "")


def _skipped(ctx, modules, reason):
    for module, prefix in HOST_ITEMS.items():
        if module in modules:
            ctx.add("function", prefix + "/coverage", "SKIP", reason)
    if "01_gpu" in modules:
        for i in range(GPU_COUNT):
            ctx.add("function", f"GPU{i}", "SKIP", reason)
    if "02_comm_nvlink" in modules:
        ctx.add("function", "NCCL", "SKIP", reason)


def run(ctx, functional, source, plan):
    modules = plan.get("modules") if isinstance(plan, dict) else None
    if (not isinstance(modules, list) or not all(isinstance(m, str) and m in ALL_MODULES for m in modules)
            or len(set(modules)) != len(modules) or not ACTIVE_MODULES.intersection(modules)):
        ctx.add("function", "stop", "UNKNOWN", "缺少有效的单次功能模块清单")
        return ctx.finish()
    ids = plan.get("uuids")
    skip_nccl = plan.get("skip_nccl", "")
    nccl_reason = plan.get("nccl_reason", "unsupported")
    needs_gpu = bool({"01_gpu", "02_comm_nvlink"}.intersection(modules))
    valid_ids = (isinstance(ids, list) and len(ids) == GPU_COUNT
                 and all(isinstance(uid, str) and uid for uid in ids) and len(set(ids)) == GPU_COUNT)
    if (plan.get("authorized") is not True or (needs_gpu and not valid_ids)
            or not isinstance(skip_nccl, str) or (skip_nccl and nccl_reason not in (*SKIP_REASONS, "prerequisite"))
            or not plan.get("boot") or ctx.read("/proc/sys/kernel/random/boot_id").strip() != plan["boot"]):
        reason = "未授权或设备身份、启动标识无法核实"
        ctx.add("function", "stop", "UNKNOWN", reason)
        _skipped(ctx, modules, reason)
        return ctx.finish()
    if not needs_gpu:
        _host_once(ctx, functional, plan, modules)
        return ctx.finish()
    operations = []
    if "01_gpu" in modules:
        operations.extend((f"GPU{i}", "matrix", [uid]) for i, uid in enumerate(ids))
    if "02_comm_nvlink" in modules:
        operations.append(("NCCL", "nccl", ids))
    end = time.monotonic() + 28
    stop = _guard_reason(ctx, ids, "gate_initial")
    if stop:
        _skipped(ctx, modules, stop)
        details = {"tray_only": True}
        if "权限不足" in stop:
            details["skip_reason"] = "permission"
        ctx.add("function", "stop", "UNKNOWN", stop, details)
        return ctx.finish()
    local_skip = _host_once(ctx, functional, plan, modules) if HOST_MODULES.intersection(modules) else ""
    uncertain = False
    unavailable = {}
    if skip_nccl:
        unavailable["nccl"] = (skip_nccl, nccl_reason, None)
    for device, mode, subset in operations:
        key = "once_" + device
        if not stop and not local_skip and (mode in unavailable or "cuda" in unavailable):
            note, reason, evidence = unavailable.get(mode) or unavailable["cuda"]
            ctx.add("function", device, "SKIP", note, {"skip_reason": reason}, evidence)
            continue
        if not stop and not local_skip:
            if time.monotonic() + 9 <= end:
                stop = _guard_reason(ctx, ids, "gate_" + device)
            if time.monotonic() + 9 > end:
                local_skip = "剩余时间不足以执行本托盘的单次验证"
        if stop or local_skip:
            ctx.add("function", device, "SKIP", stop or local_skip)
            continue
        state, note, data = tiny_once(ctx, source, mode, subset, key)
        ctx.add("function", device, state, note, data, key)
        if (state == "SKIP" and data.get("skip_reason") in SKIP_REASONS
                and data.get("unavailable") in (mode, "cuda")):
            unavailable[data["unavailable"]] = (note, data["skip_reason"], key)
        elif state == "FAIL" and mode == "matrix":
            # The child exited and reported a failure. Do not reuse this card in NCCL.
            unavailable.setdefault("nccl", (f"{device} 单次验证失败，本托盘不做四卡通信", "prerequisite", key))
        elif state not in ("PASS", "FAIL"):
            uncertain = state == "UNKNOWN"
            stop = f"{device} {note}"
    if not stop:
        stop = _guard_reason(ctx, ids, "gate_after")
    if stop:
        details = {"tray_only": not uncertain}
        if "权限不足" in stop:
            details["skip_reason"] = "permission"
        ctx.add("function", "stop", "UNKNOWN", stop, details)
    return ctx.finish()
