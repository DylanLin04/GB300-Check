"""One endpoint. Only rendezvous metadata travels on stdin/stdout, never test data."""
import json
from pathlib import Path
import signal
import sys


class PeerStopped(Exception):
    pass


def exchange(fields):
    print(json.dumps({"exchange": fields}, allow_nan=False), flush=True)
    msg = json.loads(sys.stdin.buffer.readline(16384))
    if "abort" in msg:
        raise PeerStopped
    return msg["exchange"]


def main(plan, probe, guard=None):
    signal.alarm(18)
    boot = Path("/proc/sys/kernel/random/boot_id")
    result = dict(tray=plan["tray"], role=plan["role"], status="UNKNOWN", note="未取得结果")
    try:
        if not plan["boot"] or boot.read_text().strip() != plan["boot"]:
            raise probe.Skip("prerequisite", "托盘启动标识变化，请重新清点")
        if guard:
            reason = guard()
            if reason:
                raise probe.Skip("permission" if "权限不足" in reason else "prerequisite", reason)
        peer = exchange({"ready": plan["tray"], "role": plan["role"]})
        if peer != {"ready": plan["peer_tray"], "role": 1 - plan["role"]}:
            raise PeerStopped
        data = probe.run(plan, exchange)
        if boot.read_text().strip() != plan["boot"]:
            result.update(note="操作期间托盘启动标识变化")
        else:
            result.update(status="PASS", data=data)
    except PeerStopped:
        result.update(status="ABORT", note="对端未完成")
    except probe.Skip as exc:
        result.update(status="SKIP", skip_reason=exc.reason, note=exc.note)
    except RuntimeError as exc:
        result.update(status="FAIL", note=str(exc)[:320])
    except Exception as exc:
        result.update(note=f"执行异常 {type(exc).__name__}")
    print(json.dumps({"result": result}, allow_nan=False), flush=True)
