"""One bounded two-host handshake via T01. The data path belongs to CUDA or verbs."""
import json
import os
import select
import shlex
import subprocess
import time

from . import deploy

# SSH arguments contain no device identifiers, transfer metadata or shell fragments from inventory.
COMMAND = shlex.join(["timeout", "-k", "1", "20", "python3", "-I", "-B", "-u", "-c",
                      "import json,sys;exec(json.loads(sys.stdin.buffer.readline()))"])
WIRE_LIMIT = 16384
FIELDS = {"mode", "bytes", "verified", "role", "uuid", "peer_uuid", "device_index",
          "rdma_port", "peer_port", "link_layer", "transport", "pci", "gid_index",
          "gid", "peer_gid", "lid", "peer_lid", "qpn", "peer_qpn", "mtu", "wc_status", "opcode"}


def _pack(obj):
    return (json.dumps(obj, allow_nan=False) + "\n").encode("ascii")


def _payload(plan, secret=b""):
    root = deploy.ROOT
    gpu = plan["mode"] == "cuda_fabric"
    helper = "gpu_fabric_once" if gpu else "rdma_once"
    code = ["import types,signal", "signal.alarm(18)"]
    sources = {"probe": root.parent / "tools" / (helper + ".py"), "runner": root / "pair_worker.py"}
    sources["worker"] = root / "worker.py"
    if gpu:
        sources["power"] = root / "power.py"
    for name, path in sources.items():
        code += [f"{name}=types.ModuleType('{name}')",
                 f"exec(compile({path.read_text(encoding='utf-8')!r},'{path.name}','exec'),vars({name}))"]
    code += [f"plan=json.loads({json.dumps(plan, allow_nan=False)!r})", "guard=None"]
    code += ["ctx=worker.Context(plan['tray'],'',[],allow_sudo=True)"]
    # Keep the optional password separate from the Python source, plan and peer handshake.
    if secret:
        code += ["ctx.secret=sys.stdin.buffer.readline(1026).rstrip(b'\\n')"]
    if gpu:
        code += ["guard=lambda:power._guard_reason(ctx,plan['uuids'],'pair_gate')"]
    else:
        code += ["probe.route_sudo=ctx.sudo if ctx.allow_sudo else None"]
    frame = _pack("\n".join(code + ["runner.main(plan,probe,guard)"]))
    return frame + (secret + b"\n" if secret else b"")


def _io(procs, outgoing, deadline):
    """Write both request frames and receive exactly one bounded reply from each endpoint."""
    writes = {procs[i].stdin.fileno(): memoryview(buf) for i, buf in outgoing.items()}
    reads = {procs[i].stdout.fileno(): i for i in outgoing}
    frames = {i: bytearray() for i in outgoing}
    while reads or writes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        readable, writable, _ = select.select(list(reads), list(writes), [], remaining)
        for fd in writable:
            try:
                sent = os.write(fd, writes[fd])
            except BlockingIOError:
                continue
            writes[fd] = writes[fd][sent:]
            if not writes[fd]:
                del writes[fd]
        for fd in readable:
            try:
                chunk = os.read(fd, WIRE_LIMIT)
            except BlockingIOError:
                continue
            if not chunk:
                raise EOFError
            data = frames[reads[fd]]
            data.extend(chunk)
            if len(data) >= WIRE_LIMIT:
                raise ValueError
            if b"\n" in data:
                if data.index(b"\n") != len(data) - 1:
                    raise ValueError
                del reads[fd]
    reply = {}
    for i, data in frames.items():
        msg = json.loads(data)
        if (not isinstance(msg, dict) or set(msg) not in ({"exchange"}, {"result"})
                or not isinstance(next(iter(msg.values())), dict)):
            raise ValueError
        _pack(msg)
        reply[i] = msg
    return reply


def _verified(plan, data):
    if (not isinstance(data, dict) or data.get("mode") != plan["mode"] or data.get("verified") is not True
            or type(data.get("bytes")) is not int or data["bytes"] != 4096
            or type(data.get("role")) is not int or data["role"] != plan["role"]):
        return False
    if plan["mode"] == "cuda_fabric":
        keys = ("uuid", "peer_uuid")
    else:
        # JSON booleans compare equal to 0 and 1 in Python. Neither is a completion record.
        if (any(type(data.get(k)) is not int for k in ("qpn", "peer_qpn", "wc_status", "opcode"))
                or not 2 <= data["qpn"] <= 0xffffff
                or not all(isinstance(data.get(k), str) and data[k].strip() for k in ("gid", "peer_gid"))):
            return False
        keys = ("rdma_port", "peer_port", "pci", "link_layer")
    return all(data.get(k) == plan[k] for k in keys)


def _verdict(plans, results):
    # The only persistent data are fixed evidence fields and known diagnostic text.
    if len(plans) != 2 or len(results) != 2:
        raise ValueError
    for plan, item in zip(plans, results):
        if (item.get("tray") != plan["tray"] or type(item.get("role")) is not int
                or item["role"] != plan["role"]
                or item.get("status") not in ("PASS", "SKIP", "ABORT", "FAIL", "UNKNOWN")):
            raise ValueError
    faults = [r for r in results if r["status"] in ("FAIL", "UNKNOWN", "SKIP")]
    if faults:
        # Independent errors can occur before the first exchange. Preserve both
        # causes without attributing a denied device on one tray to its peer.
        reasons = {}
        for r in faults:
            if not isinstance(r.get("note"), str) or not r["note"].strip():
                raise ValueError
            if r["status"] == "SKIP":
                why = r.get("skip_reason")
                reasons[r["tray"]] = why if why in ("permission", "missing_tool", "unsupported") else "prerequisite"
        state = next(s for s in ("FAIL", "UNKNOWN", "SKIP") if any(r["status"] == s for r in faults))
        note = "。".join(f'{r["tray"]} {r["note"][:320]}' for r in faults)
        reason = "permission" if "permission" in reasons.values() else next(iter(reasons.values()), None)
        return dict(status=state, note=note, skip_reason=reason, endpoint_reasons=reasons)
    if not all(r["status"] == "PASS" and _verified(p, r.get("data")) for p, r in zip(plans, results)):
        raise ValueError
    evidence = [{k: v for k, v in r["data"].items() if k in FIELDS and type(v) in (str, int, bool)}
                for r in results]
    if plans[0]["mode"] == "rdma_rc":
        for a, b in (evidence, evidence[::-1]):
            if (not a.get("qpn") or a["qpn"] != b.get("peer_qpn") or not a.get("gid")
                    or a["gid"] == b.get("gid") or a["gid"] != b.get("peer_gid")
                    or a.get("wc_status") != 0 or a.get("opcode") != 128 * a["role"]):
                raise ValueError
    return dict(status="PASS", note="单次传输 4,096 字节，接收端逐字节核对一致", endpoints=evidence)


def transfer(hosts, plans, *, credentials=None):
    """No raw stdout/stderr is archived. In particular, never record Fabric handles."""
    deadline, procs = time.monotonic() + 28, []
    dispatched = False
    try:
        frames = {i: _payload(plan, (credentials or {}).get(hosts[i], b"")
                              if plan["mode"] == "cuda_fabric" or plan["link_layer"] == "Ethernet" else b"")
                  for i, plan in enumerate(plans)}
        for host in hosts:
            proc = subprocess.Popen(deploy.ssh_command(host, COMMAND), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            procs.append(proc)
            for pipe in (proc.stdin, proc.stdout):
                os.set_blocking(pipe.fileno(), False)
        for step in range(6):
            replies = _io(procs, frames, deadline)
            if any("result" in msg for msg in replies.values()):
                pending = {i: _pack({"abort": True}) for i, msg in replies.items() if "exchange" in msg}
                if pending:
                    replies.update(_io(procs, pending, deadline))
                results = [replies[i]["result"] for i in (0, 1)]
                for proc in procs:
                    proc.stdin.close()
                    if proc.wait(timeout=max(0, deadline - time.monotonic())) or proc.stdout.read(1):
                        raise EOFError
                dispatched = False
                if all(item.get("status") == "PASS" for item in results) and step != (3 if plans[0]["mode"] == "cuda_fabric" else 4):
                    raise ValueError
                return _verdict(plans, results)
            if step == 0:
                for i in (0, 1):
                    if replies[i]["exchange"] != {"ready": plans[i]["tray"], "role": i}:
                        raise ValueError
                dispatched = True
            frames = {i: _pack(replies[1-i]) for i in (0, 1)}
        raise ValueError
    except (OSError, EOFError, ValueError, KeyError, TypeError, OverflowError, RecursionError, subprocess.SubprocessError) as exc:
        note = ("两端通信超时" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                else f"SSH 连接或通信记录异常（{type(exc).__name__}）")
        return dict(status="UNKNOWN", note=note, uncertain=dispatched)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.stdin.close()
            proc.stdout.close()
            proc.wait()
