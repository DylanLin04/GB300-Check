"""Fixed, one-pass functional path. No benchmark options or tunable work factors."""
import csv
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

GPU_COUNT = 4
HOST_MODULES = {"05_cpu", "06_memory", "07_storage", "08_network"}
ACTIVE_MODULES = HOST_MODULES | {"01_gpu", "02_comm_nvlink"}
ALL_MODULES = ACTIVE_MODULES | {"00_env", "03_power"}
SKIP_REASONS = ("permission", "unsupported", "missing_tool")


def guard(ctx, ids, key):
    # Query all four cards. Refuse busy, hot, ambiguous or changing devices.
    rc, out = ctx.cmd(key, ["nvidia-smi", "--query-gpu=index,uuid,temperature.gpu,utilization.gpu",
                            "--format=csv,noheader,nounits"], seconds=2)
    rows = list(csv.reader(out.splitlines(), skipinitialspace=True))
    if rc or len(rows) != GPU_COUNT or len(set(ids)) != GPU_COUNT or any(len(r) != 4 for r in rows):
        return "GPU 清单不完整"
    if sorted((r[0], r[1]) for r in rows) != list(zip(("0", "1", "2", "3"), ids)):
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
        if len(cards) != GPU_COUNT or {c.findtext("uuid") for c in cards} != set(ids):
            return "HBM 温度身份不可核实"
        if any(not 0 < float((card.findtext("temperature/memory_temp") or
                card.findtext("temperature/memory_temperature") or "").split()[0]) < 75 for card in cards):
            return "HBM 温度异常或不可读"
    except (ET.ParseError, ValueError, IndexError):
        return "HBM 温度不可核实"
    return ""


def tiny_once(ctx, source, mode, ids, key):
    expected = [19, 22, 43, 50] if mode == "matrix" else [10] * 4
    env = dict(os.environ, GB300_ONCE_AUTHORIZED="1")
    try:
        p = subprocess.run([sys.executable, "-I", "-B", "-", mode, *ids], input=source.encode(),
                           capture_output=True, env=env, timeout=9)
        ctx.raw[key] = dict(rc=p.returncode, stdout=p.stdout.decode(errors="replace")[:4096],
                            stderr=p.stderr.decode(errors="replace")[:4096])
        data = json.loads(p.stdout)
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
            return "FAIL", data["message"], data
        if data["status"] != "PASS" or data["observed"] != expected or data["expected"] != expected:
            return "FAIL", "结果不一致", data
        return "PASS", ("一次 2×2 FP32 乘法" if mode == "matrix" else "同托盘四卡一次 int32 求和") + "，逐值一致", data
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        ctx.raw.setdefault(key, {"error": type(exc).__name__})
        return "UNKNOWN", "执行超时或返回证据不完整，停止后续操作", {}


def _host_can_continue(row, peers):
    if row["status"] != "SKIP":
        return row["status"] == "PASS"
    if row.get("skip_reason") in SKIP_REASONS:
        return True
    return row["item"].startswith("icmp/") and row["item"][5:] not in (peers or {})


def run(ctx, functional, source, plan):
    modules = plan.get("modules") if isinstance(plan, dict) else None
    if (not isinstance(modules, list) or not all(isinstance(m, str) and m in ALL_MODULES for m in modules)
            or len(set(modules)) != len(modules) or not ACTIVE_MODULES.intersection(modules)):
        ctx.add("function", "stop", "UNKNOWN", "缺少有效的单次功能模块清单")
        return ctx.finish()
    ids = plan.get("uuids")
    skip_nccl = plan.get("skip_nccl", "")
    nccl_reason = plan.get("nccl_reason", "unsupported")
    if (plan.get("authorized") is not True or not isinstance(ids, list) or len(ids) != GPU_COUNT
            or not all(isinstance(uid, str) and uid for uid in ids) or len(set(ids)) != GPU_COUNT
            or not isinstance(skip_nccl, str) or (skip_nccl and nccl_reason not in SKIP_REASONS)
            or not plan.get("boot") or ctx.read("/proc/sys/kernel/random/boot_id").strip() != plan["boot"]):
        ctx.add("function", "stop", "UNKNOWN", "未授权或设备身份、启动标识无法核实")
        return ctx.finish()
    operations = []
    if "01_gpu" in modules:
        operations.extend((f"GPU{i}", "matrix", [uid]) for i, uid in enumerate(ids))
    if "02_comm_nvlink" in modules:
        operations.append(("NCCL", "nccl", ids))
    end = time.monotonic() + 28
    stop = guard(ctx, ids, "gate_initial")
    if HOST_MODULES.intersection(modules):
        if not stop:
            rows = functional.run(plan["facts"], plan["peers"], modules)
            ctx.raw["host_once"] = rows
            for row in rows:
                details = {"skip_reason": row["skip_reason"]} if row.get("skip_reason") else {}
                ctx.add("function", row["item"], row["status"], row["detail"], details, "host_once")
            if not rows or not all(_host_can_continue(row, plan["peers"]) for row in rows):
                stop = "前置功能异常"
        else:
            ctx.add("function", "host_once", "SKIP", stop)
    unavailable = {}
    if skip_nccl:
        unavailable["nccl"] = (skip_nccl, nccl_reason, None)
    for device, mode, subset in operations:
        key = "once_" + device
        if not stop and time.monotonic() + 9 > end:
            stop = "达到单托盘时间预算"
        if not stop and (mode in unavailable or "cuda" in unavailable):
            note, reason, evidence = unavailable.get(mode) or unavailable["cuda"]
            ctx.add("function", device, "SKIP", note, {"skip_reason": reason}, evidence)
            continue
        if not stop:
            stop = guard(ctx, ids, "gate_" + device)
            if not stop and time.monotonic() + 9 > end:
                stop = "达到单托盘时间预算"
        if stop:
            ctx.add("function", device, "SKIP", stop)
            continue
        state, note, data = tiny_once(ctx, source, mode, subset, key)
        ctx.add("function", device, state, note, data, key)
        if (state == "SKIP" and data.get("skip_reason") in SKIP_REASONS
                and data.get("unavailable") in (mode, "cuda")):
            unavailable[data["unavailable"]] = (note, data["skip_reason"], key)
        elif state != "PASS":
            stop = "上一步未完成，未重试"
    if not stop:
        stop = guard(ctx, ids, "gate_after")
    if stop:
        ctx.add("function", "stop", "UNKNOWN", stop)
    return ctx.finish()
