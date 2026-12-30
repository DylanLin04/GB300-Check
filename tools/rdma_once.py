"""Single, signalled 4 KiB RC SEND/RECV. SSH carries QP setup and acknowledgements only."""
import errno
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import subprocess
import time
from types import SimpleNamespace


SIZE = 4096
route_sudo = None  # Supplied only by the rack runner for the exact route query.
_PORT = re.compile(r"(mlx5_[0-9]+):([1-9][0-9]{0,2})")
_BDF = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")


class Skip(Exception):
    def __init__(self, reason, note):
        self.reason, self.note = reason, note
        super().__init__(note)


def _verbs():
    try:
        import pyverbs.enums as e
        from pyverbs.addr import AHAttr, GlobalRoute, GID
        from pyverbs.cq import CQ
        from pyverbs.device import Context
        from pyverbs.mr import MR
        from pyverbs.pd import PD
        from pyverbs.pyverbs_error import PyverbsError
        from pyverbs.qp import QP, QPInitAttr, QPCap, QPAttr
        from pyverbs.wr import SGE, SendWR, RecvWR
    except ModuleNotFoundError as exc:
        raise Skip("missing_tool", "缺少 python3-pyverbs 或相关模块") from exc
    except (ImportError, OSError) as exc:
        if isinstance(exc, PermissionError) or "Permission denied" in str(exc):
            raise Skip("permission", "无权加载 pyverbs 或其依赖库") from exc
        raise Skip("unsupported", "无法加载 pyverbs，请核对 Python 版本、libibverbs 和网卡驱动") from exc
    return SimpleNamespace(e=e, AHAttr=AHAttr, GlobalRoute=GlobalRoute, GID=GID, CQ=CQ,
                           Context=Context, MR=MR, PD=PD, PyverbsError=PyverbsError,
                           QP=QP, QPInitAttr=QPInitAttr, QPCap=QPCap, QPAttr=QPAttr,
                           SGE=SGE, SendWR=SendWR, RecvWR=RecvWR)


def _check_pci(dev, pci):
    # Some mlx5 devices are children of an auxiliary device below the PCI function.
    path = (Path("/sys/class/infiniband") / dev / "device").resolve(strict=True)
    slot = next((p.lower() for p in reversed(path.parts) if _BDF.fullmatch(p.lower())), "")
    if not _BDF.fullmatch(pci) or slot != pci:
        raise Skip("prerequisite", "RDMA 设备与清点时的 PCI 地址不符")


def _roce_route(plan):
    interface = plan["interface"]
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}", interface) or interface == "lo":
        raise Skip("prerequisite", "RoCE 缺少有效的 IP 接口")
    try:
        src, dst = (ipaddress.IPv4Address(str(plan[k])) for k in ("src", "dst"))
        if src == dst or any(a.is_multicast or a.is_unspecified or a.is_loopback or
                             a.is_reserved or a.is_link_local for a in (src, dst)):
            raise ValueError
        args = ["-j", "route", "get", str(dst), "from", str(src)]
        deadline = time.monotonic() + 2
        try:
            result = subprocess.run(["ip", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=2,
                                    env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
        except PermissionError:
            result = None
        if result is None or (result.returncode and re.search(rb"Permission denied|Operation not permitted", result.stderr)):
            if route_sudo is None:
                raise Skip("permission", "没有权限复核 RoCE 端口的直连路由")
            try:
                result = route_sudo(["/usr/bin/ip", *args], max(0, deadline - time.monotonic()))
            except OSError as exc:
                raise Skip("permission", "无法使用 sudo 复核 RoCE 直连路由") from exc
            if result.returncode and re.search(rb"sudo:|Permission denied|Operation not permitted", result.stderr):
                raise Skip("permission", "sudo 未获准复核 RoCE 直连路由")
        if result.returncode:
            raise ValueError
        route, = json.loads(result.stdout)
        if (not isinstance(route, dict) or route.get("dev") != interface or
                route.get("type", "unicast") != "unicast" or
                any(k in route for k in ("gateway", "via", "multipath"))):
            raise ValueError
    except FileNotFoundError as exc:
        raise Skip("missing_tool", "缺少 ip，无法复核 RoCE 端口的直连路由") from exc
    except (TypeError, ValueError, subprocess.TimeoutExpired) as exc:
        raise Skip("prerequisite", "RoCE 地址无效或无法确认指定接口的直连路由") from exc
    return socket.if_nametoindex(interface), ipaddress.IPv6Address("::ffff:" + str(src))


def _endpoint(v, ctx, port, plan):
    attrs = ctx.query_port(port)
    ib = plan["link_layer"] == "InfiniBand"
    layer = v.e.IBV_LINK_LAYER_INFINIBAND if ib else v.e.IBV_LINK_LAYER_ETHERNET
    if attrs.state != v.e.IBV_PORT_ACTIVE or attrs.link_layer != layer:
        raise Skip("prerequisite", "RDMA 端口未就绪或链路类型已变化")
    if not 1 <= attrs.active_mtu <= 5:
        raise Skip("prerequisite", "无法确认 RDMA 端口的活动 MTU")
    if ib:
        # pyverbs 50 returns ibv_query_pkey's network-order uint16_t verbatim.
        pkey = socket.ntohs(ctx.query_pkey(port, 0))
        index, lid = 0, attrs.lid
        gid = ipaddress.IPv6Address(str(ctx.query_gid(port, index)))
        if not 0 < lid < 0xc000 or gid.is_unspecified or gid.is_multicast or not pkey & 0x7fff:
            raise Skip("prerequisite", "InfiniBand 的 LID、GID 或默认分区不可用")
    else:
        ifindex, gid = _roce_route(plan)
        candidates = [g.gid_index for g in ctx.query_gid_table(1024)
                      if g.port_num == port and g.ndev_ifindex == ifindex and
                      g.gid_type == v.e.IBV_GID_TYPE_ROCE_V2 and
                      ipaddress.IPv6Address(g.gid_str()) == gid]
        if len(candidates) != 1 or not 0 <= candidates[0] <= 255:
            raise Skip("prerequisite", "没有与指定端口、接口和 IPv4 唯一匹配的 RoCEv2 GID")
        index, lid, pkey = candidates[0], 0, 0
    return dict(role=plan["role"], rdma_port=plan["rdma_port"], link_layer=plan["link_layer"],
                lid=lid, gid=gid.exploded, gid_index=index, pkey=pkey,
                mtu=int(attrs.active_mtu), psn=secrets.randbits(24))


def _validate_peer(local, peer, plan):
    if (not isinstance(peer, dict) or type(peer.get("role")) is not int or
            peer["role"] != 1 - plan["role"] or peer.get("rdma_port") != plan["peer_port"] or
            peer.get("link_layer") != plan["link_layer"] or not isinstance(peer.get("gid"), str)):
        raise Skip("prerequisite", "RDMA 对端与指定的端口或链路类型不符")
    for key, low, high in (("lid", 0, 0xbfff), ("pkey", 0, 0xffff), ("mtu", 1, 5),
                           ("qpn", 2, 0xffffff), ("psn", 0, 0xffffff)):
        if type(peer.get(key)) is not int or not low <= peer[key] <= high:
            raise Skip("prerequisite", "RDMA 对端参数无效 " + key)
    try:
        gid = ipaddress.IPv6Address(peer["gid"])
    except ValueError as exc:
        raise Skip("prerequisite", "RDMA 对端 GID 格式异常") from exc
    if gid.exploded != peer["gid"] or gid.is_multicast or gid.is_unspecified or peer["gid"] == local["gid"]:
        raise Skip("prerequisite", "两端 GID 重复或无效")
    if plan["link_layer"] == "InfiniBand":
        if (not peer["lid"] or peer["lid"] == local["lid"] or
                peer["gid"][:19] != local["gid"][:19] or
                (peer["pkey"] ^ local["pkey"]) & 0x7fff or
                not (peer["pkey"] | local["pkey"]) & 0x8000):
            raise Skip("prerequisite", "InfiniBand 的 LID、子网前缀或默认分区不匹配")
    elif peer["lid"] or str(gid.ipv4_mapped) != plan["dst"]:
        raise Skip("prerequisite", "RoCEv2 对端 GID 与目标 IPv4 不符")


def _connect(v, qp, port, local, peer):
    # Always include the destination GID, including IB fabrics with overlapping LIDs.
    route = v.GlobalRoute(dgid=v.GID(peer["gid"]), sgid_index=local["gid_index"], hop_limit=1)
    mtu = min(local["mtu"], peer["mtu"], int(v.e.IBV_MTU_1024))
    attr = v.QPAttr(port_num=port, path_mtu=mtu)
    attr.ah_attr = v.AHAttr(port_num=port, is_global=1, gr=route, dlid=peer["lid"])
    attr.pkey_index = 0
    attr.qp_access_flags = 0
    attr.dest_qp_num, attr.rq_psn, attr.sq_psn = peer["qpn"], peer["psn"], local["psn"]
    attr.max_dest_rd_atomic = attr.max_rd_atomic = 1
    attr.min_rnr_timer, attr.timeout = 12, 17
    attr.retry_cnt = attr.rnr_retry = 0
    qp.to_rts(attr)  # pyverbs advances RESET -> INIT -> RTR -> RTS.
    return 128 << mtu


def _completion(v, cq, qpn, receiver):
    # Only wait for the one outstanding WR. No resubmission or busy-spin.
    end = time.monotonic() + 2
    while time.monotonic() < end:
        count, entries = cq.poll(1)
        if count:
            wc, = entries
            if wc.status != v.e.IBV_WC_SUCCESS:
                raise RuntimeError(f"RDMA 完成状态异常，status={wc.status}，vendor_err={wc.vendor_err}")
            op = v.e.IBV_WC_RECV if receiver else v.e.IBV_WC_SEND
            if wc.wr_id != 1 or wc.qp_num != qpn or wc.opcode != op:
                raise RuntimeError("RDMA 完成记录与本次操作不符")
            if receiver and wc.byte_len != SIZE:
                raise RuntimeError(f"RDMA 接收长度错误，预期 {SIZE}，收到 {wc.byte_len}")
            return wc
        time.sleep(0.005)
    raise RuntimeError("RDMA 等待单次收发完成超时，未重试")


def _transfer(v, plan, exchange, ctx, port, pd, cq, mr):
    local = _endpoint(v, ctx, port, plan)
    cap = v.QPCap(max_send_wr=1, max_recv_wr=1, max_send_sge=1, max_recv_sge=1)
    init = v.QPInitAttr(qp_type=v.e.IBV_QPT_RC, scq=cq, rcq=cq, cap=cap)
    with v.QP(pd, init) as qp:
        local["qpn"] = qp.qp_num
        peer = exchange(local)
        _validate_peer(local, peer, plan)
        mtu = _connect(v, qp, port, local, peer)
        receiver = plan["role"] == 1
        expected = hashlib.shake_128(bytes.fromhex(plan["token"])).digest(SIZE)
        mr.write(bytes(SIZE) if receiver else expected, SIZE)
        sge = v.SGE(mr.buf, SIZE, mr.lkey)
        if receiver:
            qp.post_recv(v.RecvWR(wr_id=1, num_sge=1, sg=[sge]))
        # Both ends must see the reciprocal QP identity before sending.
        def barrier(stage):
            ack = exchange(dict(stage=stage, role=plan["role"], qpn=local["qpn"], dest=peer["qpn"]))
            if ack != dict(stage=stage, role=1-plan["role"], qpn=peer["qpn"], dest=local["qpn"]):
                raise RuntimeError("RDMA 对端未确认本次收发阶段 " + stage)

        barrier("ready")
        if not receiver:
            qp.post_send(v.SendWR(wr_id=1, num_sge=1, sg=[sge], opcode=v.e.IBV_WR_SEND,
                                  send_flags=v.e.IBV_SEND_SIGNALED))
        wc = _completion(v, cq, local["qpn"], receiver)
        if receiver and mr.read(SIZE, 0) != expected:
            raise RuntimeError("RDMA 收到的 4,096 字节与本次发送内容不符")
        barrier("verified")
        return dict(mode="rdma_rc", bytes=SIZE, verified=True, role=plan["role"],
                    transport="InfiniBand" if plan["link_layer"] == "InfiniBand" else "RoCEv2",
                    link_layer=plan["link_layer"], pci=plan["pci"], rdma_port=plan["rdma_port"],
                    peer_port=plan["peer_port"], qpn=local["qpn"], peer_qpn=peer["qpn"],
                    gid_index=local["gid_index"], gid=local["gid"], peer_gid=peer["gid"],
                    lid=local["lid"], peer_lid=peer["lid"], mtu=mtu, wc_status=int(wc.status),
                    opcode=int(wc.opcode))


def run(plan, exchange):
    """Run under the two-end controller's process alarm and its bounded exchange."""
    ident = _PORT.fullmatch(str(plan.get("rdma_port")))
    other = _PORT.fullmatch(str(plan.get("peer_port")))
    if (not ident or not other or max(int(ident[2]), int(other[2])) > 255 or
            plan.get("link_layer") not in ("Ethernet", "InfiniBand") or
            type(plan.get("role")) is not int or plan["role"] not in (0, 1) or
            not isinstance(plan.get("token"), str) or not re.fullmatch(r"[0-9a-fA-F]{32}", plan["token"])):
        raise Skip("prerequisite", "缺少有效的 RDMA 端口、配对编号或链路类型")
    v = _verbs()
    try:
        _check_pci(ident[1], plan.get("pci") or "")
        with v.Context(name=ident[1]) as ctx, v.PD(ctx) as pd, v.CQ(ctx, 2) as cq, \
                v.MR(pd, SIZE, v.e.IBV_ACCESS_LOCAL_WRITE) as mr:
            return _transfer(v, plan, exchange, ctx, int(ident[2]), pd, cq, mr)
    except (v.PyverbsError, OSError) as exc:
        code = getattr(exc, "error_code", getattr(exc, "errno", None))
        # query_gid_table in Pyverbs 50 passes through negative errno values.
        # -1 also denotes an unspecified error, so do not treat it as EPERM.
        if isinstance(code, int) and code < -1:
            code = -code
        if isinstance(exc, PermissionError) or code in (errno.EACCES, errno.EPERM):
            raise Skip("permission", "无权使用 RDMA 端口或注册内存，请核对 uverbs 和 memlock 权限") from exc
        if code == errno.ENOMEM:
            raise Skip("prerequisite", "RDMA 资源分配失败，请核对 memlock 限额及可用内存") from exc
        if code in (errno.ENOSYS, errno.EOPNOTSUPP):
            raise Skip("unsupported", "设备或驱动不支持所需的 RDMA verbs 操作") from exc
        if code in (errno.ENODEV, errno.ENOENT) or "Failed to find device" in str(exc):
            raise Skip("prerequisite", "未找到指定 RDMA 设备，请核对端口和驱动") from exc
        raise RuntimeError(f"RDMA 操作失败，{str(exc)[:160]}") from exc
