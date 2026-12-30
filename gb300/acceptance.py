"""NVIDIA GB300 NVL72 rack controller. Capture once and share evidence between modules."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import re
import shlex
import sys

from . import disks, snapshot as exports
from . import deploy, media, power, preflight, rack as management, redfish, report_gen, session, specs
from .worker import Context, stamp

MODULES = tuple(specs.MODULE_META)
REPO_ROOT = specs.REPO_ROOT


def normalize_ids(text):
    aliases = {}
    for key in MODULES:
        number, short = key.split("_", 1)
        for alias in (key, number, str(int(number)), short, short.split("_")[0]):
            aliases[alias] = key
    result = []
    for word in text.lower().split(","):
        key = aliases.get(word.strip())
        if not key or key in result:
            raise argparse.ArgumentTypeError("模块无效或重复，请用 --list 查看")
        result.append(key)
    return result


def tray_ids(text):
    slots = preflight.TRAYS
    parts = text.split("-")
    if len(parts) == 2 and all(s in slots for s in parts) and parts[0] < parts[1]:
        return slots[slots.index(parts[0]):slots.index(parts[1]) + 1]
    names = tuple(text.split(","))
    if not all(s in slots for s in names) or names != tuple(sorted(set(names))):
        raise argparse.ArgumentTypeError("托盘编号须在 T01 到 T18 之间，按顺序填写且不能重复")
    return names


def parse(argv):
    p = argparse.ArgumentParser(
        prog="bash run_gb300.sh", allow_abbrev=False, add_help=False,
        usage="%(prog)s 操作 [选项]",
        formatter_class=argparse.RawTextHelpFormatter,
        description="""GB300 NVL72 整柜配置检查与单次功能验证

现场只登录第一台计算托盘（T01）。主机检查直接在 Linux 裸机运行，无需容器镜像。
完整清点请使用已获准的远端 root 权限。详见手册的“账号和内网”。
也可在管理机执行 bash run_gb300.sh --via-t01 T01的SSH别名 操作，将检查交给 T01。
  bash run_gb300.sh --prepare                  联网电脑下载 ARM64 软件，制作离线包
  bash run_gb300.sh --deploy --powered-safe    T01 预检 18 台主机，无安装动作
  bash run_gb300.sh --start --powered-safe     T01 只读清点整柜，记下测试编号
  bash run_gb300.sh --finish 测试编号          T01 按编号校验并打包结果

仅在现场允许使用已开机的主机时加 --powered-safe。单独 --start 仅读本地快照。
只有另加 --install-tools 才会按授权补装缺失软件。功能验证另需现场许可和监护。
普通报错只影响相关项目。结束时按托盘列出补测清单。无法确认安全条件时，停止主动验证。
需要连接设备时，先看 docs/测试详细手册.md 中的运行条件。""",
        epilog="""在交互终端执行 bash run_gb300.sh 可打开菜单。
运行 bash run_gb300.sh --unit-test 可用模拟数据自检，无需连接设备。""")
    actions = p.add_argument_group("每次选一项操作")
    actions.add_argument("-h", "--help", action="help", help="查看用法并退出")
    mode = actions.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true", help="下载并校验 Ubuntu 24.04 ARM64 软件，生成整柜离线包")
    mode.add_argument("--check-bundle", type=Path, nargs="?", const=REPO_ROOT.parent, metavar="DIR",
                      help="核对离线包和 SHA256，默认在程序目录的上一级查找")
    mode.add_argument("--build-snapshot", type=Path, metavar="DIR", help="将现场分项导出合并为机柜快照，目标由 --snapshot 指定")
    mode.add_argument("--deploy", "--check", action="store_true",
                      help="检查配置。加 --powered-safe 才会检查 18 台主机的工具")
    mode.add_argument("--check-local", action="store_true", help="核对本机 Python、程序和已解压的离线软件")
    mode.add_argument("--start", action="store_true", help="新建一次检查，默认只读本地管理快照")
    mode.add_argument("--run", type=normalize_ids, metavar="00,03", help="选择模块，多个编号用英文逗号分隔。默认只读本地快照")
    mode.add_argument("module", nargs="?", type=normalize_ids, metavar="ID", help="按编号选择模块，例如 bash run_gb300.sh 02")
    mode.add_argument("--management", action="store_true", help="读取管理快照，或用 --redfish 查询 BMC")
    mode.add_argument("--local", action="store_true", help="只读清点当前托盘，需 --powered-safe")
    mode.add_argument("--rack", action="store_true", help="从 T01 清点 18 台主机，需 --powered-safe")
    mode.add_argument("--report", nargs="?", const="latest", metavar="SESSION", help="校验原始记录并重新出报告，不打包")
    mode.add_argument("--pack", "--finish", nargs="?", const="latest", metavar="SESSION",
                      help="按测试编号或会话目录出报告并打包。\n省略时取最近一次有记录和校验清单的检查")
    mode.add_argument("--list", "-l", action="store_true", help="查看模块编号、脚本和结果目录")
    config = p.add_argument_group("配置与结果路径")
    deploy_mode = config.add_mutually_exclusive_group()
    deploy_mode.add_argument("--check-only", action="store_true", help="与 --deploy 一起使用，仅预检")
    deploy_mode.add_argument("--plan-tools", action="store_true", help="配合 --deploy --powered-safe，在 18 台上预演补装，不安装")
    deploy_mode.add_argument("--install-tools", action="store_true", help="配合 --deploy --powered-safe，按管理员授权逐台离线补装")
    config.add_argument("--snapshot", type=Path, help="机柜管理快照或分项导出目录，默认 configs/rack_devices.json")
    config.add_argument("--export-bmc", type=Path, metavar="FILE", help="带外查询后另存 BMC 与 FRU 实采数据，供分项合并")
    config.add_argument("--redfish", type=Path, metavar="URL_FILE", help="只读查询 BMC，按托盘顺序提供 18 个 HTTPS 地址")
    config.add_argument("--ca-file", help="与 --redfish 一起使用，指定受信任的 CA 证书")
    config.add_argument("--site", type=Path, help="现场配置，默认 configs/site.json")
    config.add_argument("--hosts", type=Path, help="T01 至 T18 的管理地址，默认 configs/hosts.txt")
    config.add_argument("--output", type=Path, default=Path(os.environ.get("REPORT_DIR", "reports")),
                        help="保存和查找检查记录的目录，默认 reports/，也可设置 REPORT_DIR")
    host = p.add_argument_group("仅在获准运行主机时使用")
    host.add_argument("--powered-safe", action="store_true", help="已获准安全运行。与 --start 或编号同用时清点 18 台主机")
    host.add_argument("--functional", action="store_true", help="整柜只读清点后，满足条件才做单次功能验证")
    host.add_argument("--attended", action="store_true",
                      help="与 --functional 同用，确认符合厂商要求、联锁有效、\n全程有人监护")
    host.add_argument("--trays", type=tray_ids, metavar="T01,T03", help="只对指定托盘做单次验证，可用 T01-T17。仍核对整柜安全条件")
    a = p.parse_args(argv)
    if a.trays and not a.functional:
        p.error("--trays 仅适用于已获准的单次功能验证")
    if a.export_bmc and not (a.management and a.redfish):
        p.error("--export-bmc 只可用于 --management --redfish")
    if a.build_snapshot:
        if any((a.hosts, a.site, a.redfish, a.ca_file, a.powered_safe, a.functional, a.attended,
                a.check_only, a.plan_tools, a.install_tools)) or not a.build_snapshot.is_dir():
            p.error("--build-snapshot 需要分项导出目录，只能搭配 --snapshot 指定新文件")
        a.snapshot = a.snapshot or REPO_ROOT / "configs/rack_devices.json"
        return a
    a.modules = list(a.run or a.module or MODULES)
    if a.check_only and not a.deploy:
        p.error("--check-only 仅可与 --deploy 一起使用")
    if (a.plan_tools or a.install_tools) and not (a.deploy and a.powered_safe):
        p.error("预演或补装软件仅可与 --deploy --powered-safe 一起使用")
    if a.report or a.pack or a.prepare or a.check_bundle or a.list or a.check_local:
        if any((a.hosts, a.site, a.redfish, a.ca_file, a.snapshot, a.powered_safe, a.functional, a.attended)):
            p.error("此命令不接受设备参数")
        return a
    if a.deploy and (a.redfish or a.ca_file or a.functional or a.attended):
        p.error("预检不执行功能验证或带外查询")
    if a.start or a.run or a.module:
        a.rack, a.management = a.powered_safe, not a.powered_safe
    if not a.deploy and (a.local or a.rack) != a.powered_safe:
        p.error("主机只读检查需显式 --powered-safe，管理快照不需要此参数")
    if a.local and a.hosts:
        p.error("本地模式不使用主机清单")
    if (a.redfish and not a.management) or (a.ca_file and not a.redfish):
        p.error("Redfish 只可用于管理面")
    for name, env, filename in (("site", "ACCEPT_CONFIG", "site.json"),
                                ("hosts", "HOSTS_FILE", "hosts.txt"),
                                ("snapshot", "RACK_DEVICES", "rack_devices.json")):
        if name == "hosts" and a.local:
            continue
        default = Path(os.environ.get(env, REPO_ROOT / "configs" / filename))
        if getattr(a, name) is None and (default.is_file() or (name == "snapshot" and default.is_dir())):
            setattr(a, name, default)
    if a.management and not (a.snapshot or a.redfish):
        p.error("找不到机柜管理快照。请填好 configs/rack_devices.json，或用 --snapshot 指定快照文件。"
                "模板和带外查询方法见 docs/测试详细手册.md")
    if a.functional != a.attended or (a.functional and not (
            a.rack and a.site and a.snapshot and power.ACTIVE_MODULES.intersection(a.modules))):
        p.error("单次功能验证需要整柜主机、现场配置、近期快照和至少一个功能模块。"
                "请先核对手册中的运行条件，--functional 和 --attended 必须一起使用")
    return a


def _safe_json(path):
    if not path:
        return {}
    def fields(pairs):
        out = {}
        for k, v in pairs:
            if k in out or re.search(r"pass(word|wd)?$|secret|token|authorization|credential|api.?key|private.?key|user(name)?$", k, re.I):
                raise ValueError("输入包含重复键或疑似认证字段，请删除敏感信息")
            out[k] = v
        return out
    def invalid(_):
        raise ValueError("JSON 数值必须有限")
    data = json.loads(path.read_text(encoding="utf-8-sig"),object_pairs_hook=fields,parse_constant=invalid)
    if not isinstance(data,dict):
        raise ValueError("需要 JSON 对象")
    json.dumps(data, allow_nan=False)
    return data


def site_file(path):
    site = _safe_json(path)
    types = dict(imex_hosts=list, port_rules=list, rack_id=str, power_modules=list, firmware=dict, manual_evidence=dict,
                 ranges=dict, network=list, expected=list)
    if any(k not in types or not isinstance(v,types[k]) for k,v in site.items()):
        raise ValueError("请使用新站点模板，配置键或类型无效")
    if any(not isinstance(x,str) for x in site.get("power_modules",[]) + list(site.get("firmware",{}).values())):
        raise ValueError("电源序列号和固件版本须为字符串")
    for rule in site.get("expected",[]):
        if not isinstance(rule,dict) or rule.get("tray","*") not in (*preflight.TRAYS,"*") or not all(
              isinstance(rule.get(k),str) and rule[k] for k in ("section","device","field")) or (
              type(rule.get("value")) not in (int,float,str) or rule["value"]==""):
            raise ValueError("expected 需要有效托盘、检查类别、设备、字段和预期值")
    imex = site.get("imex_hosts")
    if imex and (not all(isinstance(h, str) and h.strip() == h and h and not h.startswith("#") and
                         not any(c.isspace() for c in h) for h in imex)
                 or deploy.hosts_from("\n".join(imex)) != imex):
        raise ValueError("imex_hosts 按 T01 到 T18 填写 18 个不同的 IMEX 节点地址")
    disks.port_rules(site.get("port_rules", []), "T01")
    preflight.pairs(site.get("network"),0)
    return site


def hosts_file(path):
    return deploy.hosts_from(path.read_text(encoding="utf-8-sig"))


def _bmc(path, hosts, ca):
    urls = [s.strip() for s in path.read_text(encoding="utf-8-sig").splitlines() if s.strip()]
    if len(urls)!=18 or len({redfish._origin(u) for u in urls})!=18:
        raise ValueError("需要 18 个互不相同的 BMC HTTPS 根地址")
    if any(redfish._origin(url)[0].endswith((".example.org", ".invalid")) for url in urls):
        raise ValueError("请先替换 BMC 示例地址")
    if not sys.stdin.isatty():
        raise ValueError("请从交互终端输入 Redfish 只读凭据")
    user = input("Redfish 只读用户名 > ")
    password = getpass.getpass("Redfish 口令（不回显）> ")
    def one(i):
        ctx = Context(preflight.TRAYS[i], hosts[i] if hosts else "", hosts)
        try:
            redfish.collect(ctx,urls[i],user,password,ca or "")
        except Exception as exc:
            # Never include exception text from an authenticated request.
            ctx.add("redfish", "access", "UNKNOWN", f"带外采集异常 {type(exc).__name__}")
        return ctx.finish()
    with ThreadPoolExecutor(max_workers=3) as pool:
        yield from pool.map(one,range(18))


def _save_tray(folder, data):
    raw = data["raw"]
    raw["_session"] = {k:data[k] for k in ("started","finished","host","tray")}
    session.save(folder/"raw"/(data["tray"]+".json"),raw)


def _snapshot_gate(path, previous, rack, site, trays, record, modules=None, offline=()):
    """Recheck the site's own export. Never manufacture a new timestamp or renew a stale reading."""
    try:
        if len(rack.raw["active_snapshots"]) == 1:
            if "source_times" in previous:
                exports.validate_times(None, previous)
            initial = datetime.fromisoformat(previous["captured_at"].replace("Z", "+00:00"))
            if not 0 <= (rack.initial_time - initial).total_seconds() <= 258:
                return previous, "UNKNOWN", "开始清点时的管理快照超前、已过期或剩余时间不足"
        current = exports.read(path, _safe_json)
        json.dumps(current, ensure_ascii=False, allow_nan=False).encode("utf-8")
        # Compare JSON types as well as values (True == 1 in Python).
        def encoded(data, key):
            return json.dumps(data[key], sort_keys=True, allow_nan=False) if key in data else None

        changed = sorted(k for k in current.keys() | previous.keys() if encoded(current, k) != encoded(previous, k))
        record.update(captured_at=current.get("captured_at"), rack_w=current.get("rack_w"), changed=changed)
        if "source_times" in current:
            record["source_times"] = current["source_times"]
        if changed:
            fresh = Context("RACK", "", rack.hosts)
            management.collect(fresh, current, site)
            errors = [r for r in fresh.rows if r["status"] == "FAIL"]
            if errors:
                record["faults"] = [{k: r[k] for k in ("device", "summary", "details")} for r in errors]
                return previous, "FAIL", "管理快照复核异常，" + errors[0]["summary"]
            frozen = [k for k in changed if k not in ("captured_at", "rack_w", "source_times")]
            if frozen:
                record["changed_values"] = {k: current.get(k) for k in frozen if k in previous}
                if current.get("operation_permitted") is False:
                    return previous, "SKIP", "现场已撤销运行许可"
                return previous, "UNKNOWN", "管理快照中的固定字段发生变化，" + "、".join(frozen)
            if "source_times" in previous or "source_times" in current:
                exports.validate_times(previous, current)
            else:
                old_time = datetime.fromisoformat(previous["captured_at"].replace("Z", "+00:00"))
                new_time = datetime.fromisoformat(current["captured_at"].replace("Z", "+00:00"))
                if not old_time.tzinfo or not new_time.tzinfo or new_time <= old_time:
                    return previous, "UNKNOWN", "管理快照更新后采集时间未严格递增或缺少时区"
            # New power readings must also pass the original limits. Preserve the
            # initial rack findings (including identity and host coverage) below.
            reason = preflight.active_reason(fresh, current, trays, modules, offline)
            if reason:
                return previous, "UNKNOWN", reason
        reason = preflight.active_reason(rack, current, trays, modules, offline)
        return current, "UNKNOWN" if reason else "PASS", reason
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
        record["error"] = type(exc).__name__
        return previous, "UNKNOWN", "管理快照无法安全读取或核实，停止主动验证"


def _maintenance(args, hosts, snapshot, rack):
    # Only an explicit scope plus a complete, verified BMC inventory permits
    # omission. Never infer OFF from an SSH timeout or from missing data.
    if not args.trays or not any(r["section"] == "management" and r["device"] == "bmc"
                                 and r["status"] == "PASS" for r in rack.rows):
        return ()
    powered_off = {item["host"] for item in snapshot["bmc"] if item["power_state"] == "OFF"}
    return tuple(slot for slot, host in zip(preflight.TRAYS, hosts)
                 if slot != "T01" and slot not in args.trays and host in powered_off)


def _skip(tray, note, modules=None, *, status="SKIP", reason=None):
    """Keep the actual scope of an omission in the session and each module report."""
    targets = {"01_gpu": ("GPU0", "GPU1", "GPU2", "GPU3"), "02_comm_nvlink": ("NCCL",),
               "05_cpu": ("cpu/coverage",), "06_memory": ("memory/coverage",),
               "07_storage": ("nvme/coverage",), "08_network": ("icmp/coverage",)}
    devices = ["主动检查"] if modules is None else [
        dev for module in modules for dev in targets.get(module, ())]
    for device in devices:
        tray["rows"].append(dict(tray=tray["tray"], section="function", device=device,
                                 summary=note, status=status, details={"skip_reason": reason} if reason else {}, evidence=[]))


def _active(trays, rack, snapshot, site, folder, args, offline=()):
    stop = ""
    for i, tray in enumerate(trays):
        if not args.functional:
            _skip(tray, "本次仅采集配置和只读状态")
            continue
        if args.trays and tray["tray"] not in args.trays:
            _skip(tray, "BMC 确认关机，未访问该托盘" if tray["tray"] in offline else "不在本次指定的功能范围内")
            continue
        if not stop:
            record = {"checked_at": stamp()}
            rack.raw.setdefault("active_snapshots", {})[tray["tray"]] = record
            snapshot, status, stop = _snapshot_gate(args.snapshot, snapshot, rack, site, trays, record, args.modules, offline)
            record.update(status=status, reason=stop)
            if stop:
                stop = "进入 " + tray["tray"] + " 前，" + stop
                rack.add("management", "interlocks/" + tray["tray"], status, stop, evidence="active_snapshots")
                print("未继续主动验证", stop, flush=True)
        if stop:
            _skip(tray, stop, args.modules)
            continue

        peer = trays[i ^ 1] if not args.trays or preflight.TRAYS[i ^ 1] in args.trays else None
        limits = preflight.limitations(rack, tray)
        selected = [m for m in args.modules if m not in limits]
        for module in args.modules:
            if module in limits:
                _skip(tray, limits[module], [module], reason="prerequisite")
                print(tray["tray"], "跳过", specs.module_title(module), limits[module], flush=True)
        if not power.ACTIVE_MODULES.intersection(selected):
            continue
        if "08_network" not in selected or (peer and "08_network" in preflight.limitations(rack, peer)):
            peer = None
        plan = preflight.plan(tray, site, i, peer=peer)
        plan["modules"] = selected
        print(tray["tray"], "单次功能验证", flush=True)
        try:
            response = deploy.fetch(i, rack.hosts, active=plan)
        except Exception as exc:
            ctx = Context(tray["tray"], rack.hosts[i], rack.hosts)
            ctx.add("function", "transport", "UNKNOWN", f"主动操作未收到确认（{type(exc).__name__}）")
            response = ctx.finish()
        tray["rows"].extend(response["rows"])
        response["raw"]["_session"] = {k: response[k] for k in ("started", "finished", "host", "tray")}
        tray["raw"]["functional"] = response["raw"]
        for row in response["rows"]:
            row["evidence"] = ["functional/" + key for key in row["evidence"]]
        _save_tray(folder, tray)
        # A confirmed command error is local. A lost response could leave an
        # operation in flight. Never dispatch another tray in that case.
        fatal = next((r for r in response["rows"] if r["device"] in ("stop", "transport")), None)
        if fatal:
            stop = f'{tray["tray"]} {fatal["summary"]}，停止后续主动验证'
            print(stop, flush=True)
            done = {specs.row_module(r) for r in response["rows"]}
            _skip(tray, "执行情况无法确认。" + stop, [m for m in selected if m not in done], status="UNKNOWN")


def blocked(snapshot, rack):
    return (snapshot.get("interlocks_ok") is not True
            or snapshot.get("operation_permitted") is not True
            or snapshot.get("example", False) is not False
            or any(r["status"] == "FAIL" and r["device"] in ("power", "psu", "rack_w", "bmc")
                   for r in rack.rows))


def show_result(folder, status):
    names = report_gen.output_names(folder)
    print("整柜自动总评", status)
    print({
        "PASS": "本次检查通过。请对照交付清单复核型号、数量和版本。",
        "WARN": "有待复核的告警。请按报告中的托盘号和部件查原始记录。",
        "INCOMPLETE": "有项目未执行或证据不足。请看报告开头的缺项说明，不能据此认定整柜通过。",
        "FAIL": "发现异常或配置不符。请先核对报告中的 FAIL 项和对应的原始记录。",
    }[status])
    print("总结报告", folder / names[0])
    print("配置清册", folder / names[4])
    print("补测清单", folder / names[5])
    print(report_gen.retest_summary(folder))


def rack_progress(trays, functional):
    rows = [r for tray in trays for r in tray["rows"]]
    def unique(section, pattern, field):
        return len({r["details"][field] for r in rows if r["section"] == section
                    and re.fullmatch(pattern, r["device"]) and r["details"].get(field)})
    print(f"整柜清点　启动标识 {unique('host','boot_id','boot')}/18，"
          f"GPU UUID {unique('gpu','GPU[0-9]+','uuid')}/72，"
          f"NVMe 序列号 {unique('disk','nvme[0-9]+','serial')}/54")
    if functional:
        passed = {(r["tray"], r["device"]) for r in rows
                  if r["section"] == "function" and r["status"] == "PASS"}
        gpu = sum(bool(re.fullmatch("GPU[0-3]", d)) for _, d in passed)
        nccl = sum(d == "NCCL" for _, d in passed)
        print(f"单次功能通过　矩阵校验 {gpu}/72 张卡，同托盘四卡 NCCL {nccl}/18 台")


def collect(args):
    site = site_file(args.site)
    snapshot = exports.read(args.snapshot, _safe_json)
    scope = "management" if args.management else "local" if args.local else "rack"
    hosts = ["localhost"] if args.local else (hosts_file(args.hosts or Path("configs/hosts.txt"))
                                               if args.rack or args.hosts else [])
    if args.rack and not sys.platform.startswith("linux"):
        raise ValueError("整柜检查请从已就绪的 Linux T01 执行")
    if args.export_bmc and (not hosts or not management._text(site.get("rack_id"))):
        raise ValueError("导出 bmc.json 需要主机清单及 site.json 中的机柜编号")
    if args.export_bmc and (args.export_bmc.exists() or args.export_bmc.is_symlink() or not args.export_bmc.parent.is_dir()):
        raise ValueError("请为 --export-bmc 指定已有目录中的新文件")
    now = datetime.now()
    when = now.strftime("%Y%m%d_%H%M%S")
    folder = (args.output / ("session_" + when)).resolve()
    if folder.exists():
        folder = folder.with_name(folder.name + now.strftime("_%f"))
    folder.mkdir(parents=True, exist_ok=False, mode=0o700)
    (folder / "raw").mkdir(mode=0o700)
    number = folder.name[8:]
    print("本次测试编号", number)
    print("会话目录", folder, flush=True)
    rack = Context("RACK", "", hosts)
    rack.initial_time = datetime.now(timezone.utc)
    rack.raw.update(management=snapshot, baseline=site, specs=specs.load_specs())
    management.collect(rack, snapshot, site)
    trays = []
    if not args.management and args.snapshot and blocked(snapshot, rack):
        note = "未确认运行许可、联锁状态或供电与设备健康，未访问计算托盘"
        print(note, flush=True)
        rack.add("function", "主动检查", "SKIP", note)
    elif args.management:
        if args.redfish:
            print("只读查询 18 个 BMC，不登录计算托盘。请在本终端输入只读账号。", flush=True)
            for data in _bmc(args.redfish, hosts, args.ca_file):
                rules = [r for r in site.get("expected", []) if r["section"] == "redfish"]
                preflight.compare(data["rows"], {"expected": rules}, data["tray"])
                _save_tray(folder, data)
                trays.append(data)
        else:
            print("只读本地管理快照，未连接设备。", args.snapshot, flush=True)
        rack.add("function", "主动检查", "SKIP", "管理模式不登录计算托盘，不执行主机功能")
    else:
        if args.local:
            print("只读清点本机。报告中的 T01 为临时编号。", flush=True)
        else:
            print("从 T01 只读清点 18 台主机。", "通过安全检查后，按托盘依次做单次功能验证。"
                  if args.functional else "本次不执行主动功能验证。", flush=True)
        offline = _maintenance(args, hosts, snapshot, rack)
        if args.trays:
            rack.raw["selection"] = {"trays": args.trays, "off": offline}
            print("本次功能范围", "、".join(args.trays), "，关机未访问", "、".join(offline) or "无", flush=True)

        def inspect(i):
            slot = preflight.TRAYS[i]
            if slot in offline:
                ctx = Context(slot, hosts[i], hosts)
                ctx.add("host", "maintenance", "SKIP", "未选且 BMC 记录为 OFF，未通过 SSH 访问")
                return ctx.finish()
            opts = {}
            if site.get("port_rules"):
                opts["port_rules"] = disks.port_rules(site["port_rules"], slot)
            if args.rack and (site.get("imex_hosts") or offline):
                nodes = dict(zip(preflight.TRAYS, site.get("imex_hosts") or hosts))
                opts["imex_hosts"] = [h for t, h in nodes.items() if t not in offline]
                opts["imex_off"] = [nodes[t] for t in offline]
            try:
                return deploy.fetch(i, hosts, args.local, **opts)
            except Exception as exc:
                # Isolation is limited to read-only workers. Keep interrupts
                # and any errors writing the evidence visible to the operator.
                ctx = Context(slot, hosts[i], hosts)
                ctx.add("host", "transport", "UNKNOWN", f"只读采集异常 {type(exc).__name__}，请核查该托盘")
                return ctx.finish()

        with ThreadPoolExecutor(max_workers=3) as pool:
            for data in pool.map(inspect, range(len(hosts))):
                print(data["tray"], "只读记录", len(data["rows"]), flush=True)
                preflight.compare(data["rows"], site, data["tray"])
                _save_tray(folder, data)
                trays.append(data)
        if args.rack:
            preflight.coverage(rack, trays, offline)
            own = rack.read("/proc/sys/kernel/random/boot_id").strip()
            first = preflight.index_rows(trays[0]["rows"]).get(("host", "boot_id"), {})
            remote = first.get("details", {}).get("boot")
            state = "UNKNOWN" if not own or not remote else "PASS" if own == remote else "FAIL"
            rack.add("rack", "T01", state, {"PASS": "主控与首行相符", "FAIL": "主控与首行启动标识不符",
                                            "UNKNOWN": "缺少启动标识，无法确认主控为 T01"}[state])
        _active(trays, rack, snapshot, site, folder, args, offline)
        if args.rack:
            rack_progress(trays, args.functional)
    _save_tray(folder, rack.finish())
    doc = dict(version=1, scope=scope, hosts=hosts, started=rack.started, finished=stamp(),
               active=args.functional, modules=args.modules, selected_trays=args.trays,
               rack_id=site.get("rack_id") or snapshot.get("rack_id") or "",
               rows=rack.rows + [r for data in trays for r in data["rows"]])
    status = session.finalize(folder, doc)
    show_result(folder, status)
    if args.export_bmc:
        write_export(args.export_bmc, exports.bmc_export(site["rack_id"], trays))
    command = f"bash run_gb300.sh --finish {number}"
    if folder.parent != REPO_ROOT / "reports":
        command += " --output " + shlex.quote(str(folder.parent))
    print("核对报告后，在当前程序目录执行下面的命令打包本次结果。")
    print(command)
    return {"PASS": 0, "WARN": 1, "INCOMPLETE": 1, "FAIL": 2}[status]


def find_session(target, output):
    if target == "latest":
        candidates = [p for p in output.glob("session_*") if not p.is_symlink()
                      and (p / "run_data.json").is_file() and (p / "SHA256SUMS").is_file()]
        if not candidates:
            raise ValueError(f"在 {output} 下未找到可用的检查记录。请核对 --output 或 REPORT_DIR，"
                             "确认 session_编号 目录中有 run_data.json 和 SHA256SUMS")
        return max(candidates, key=lambda p: p.name)
    if re.fullmatch(r"[0-9]+(?:_[0-9]+)+", target):
        return output / ("session_" + target)
    return Path(target)


def check(args):
    if sys.version_info < (3, 9):
        raise ValueError("请使用 Python 3.9 或更高版本")
    missing = [name for name in media.FILES if not (REPO_ROOT / name).is_file()]
    if missing:
        raise ValueError("程序缺少文件 " + "、".join(missing))
    print("程序文件齐全，Python", sys.version.split()[0])
    if args.check_local:
        if (REPO_ROOT / "offline_bundle").exists():
            print("本地 ARM64 软件包校验通过", media.verify_tree(REPO_ROOT))
        else:
            print("当前只有源码。请在联网电脑执行 --prepare 制作整柜离线包。")
        return 0
    hosts = hosts_file(args.hosts) if args.hosts else []
    site, snapshot = site_file(args.site), exports.read(args.snapshot, _safe_json)
    print("托盘清单", len(hosts), "站点配置", "已读取" if args.site else "未提供",
          "管理快照", "已读取" if args.snapshot else "未提供")
    if not args.powered_safe:
        print("仅核对本地文件，未连接托盘。")
        if not hosts or not args.site:
            missing = [name for name, path in (("hosts.txt", args.hosts), ("site.json", args.site)) if not path]
            print(f"整柜预检缺少 {'、'.join(missing)}，请按手册填写 configs/ 下的对应文件。")
        if args.snapshot:
            print("如只核对管理快照，可用 --start 生成报告。未提供的资料会列为缺项。")
        else:
            print("如要离线核对机柜，请先准备 configs/rack_devices.json 或在 --start 后用 --snapshot 指定快照。")
        return 0 if hosts and args.site else 1
    if len(hosts) != 18:
        raise ValueError("请先准备 18 台托盘地址")
    ctx = Context("RACK", "", hosts)
    management.collect(ctx, snapshot, site)
    if args.snapshot and blocked(snapshot, ctx):
        raise ValueError("现场状态未确认，未连接主机")
    if args.plan_tools or args.install_tools:
        if not sys.platform.startswith("linux"):
            raise ValueError("整柜软件部署请从 Linux T01 执行")
        print("本地 ARM64 软件包校验通过", media.verify_tree(REPO_ROOT), flush=True)
        logs = args.output.resolve() / datetime.now().strftime("deploy_%Y%m%d_%H%M%S_%f")
        rc = deploy.install_tools(hosts, REPO_ROOT, logs, plan=args.plan_tools)
        if args.install_tools:
            print("复核 18 台主机的工具和运行库。", flush=True)
            checked = deploy.check_tools(hosts)
            return rc or checked
        return rc
    print("从 T01 通过 SSH 检查 18 台主机的 Python 和采集工具，不安装软件。", flush=True)
    return deploy.check_tools(hosts)


def write_export(path, data):
    # Publish only complete JSON, without overwriting an existing site export.
    import tempfile
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "export.json"
        session.save(temp, data)
        os.link(temp, path)
    print("已生成", path, "，采集时间", data["captured_at"])
    print("请按原始导出核对缺项和告警。文件生成不代表允许执行功能验证。")


def main(argv=None):
    os.umask(0o077)
    args = parse(argv)
    try:
        if args.list:
            print("编号  脚本                    检查内容              结果目录前缀")
            for module in MODULES:
                key, name = module.split("_", 1)
                script = f"{key}_run_{name}.sh"
                title = specs.module_title(module)
                width = 22 - sum(not char.isascii() for char in title)
                print(f"{key}    {script:<24}{title:<{width}}{specs.module_dir_prefix(module)}")
            print("\n示例  bash run_gb300.sh --run 00,03")
            print("选中的模块共用一次只读清点。默认只读本地管理快照，不登录主机。")
            return 0
        if args.build_snapshot:
            data = exports.read(args.build_snapshot, _safe_json)
            write_export(args.snapshot, data)
            for role in management.ROLES:
                print(role, len(data[role]), "条")
            return 0
        if args.prepare:
            path = media.prepare(REPO_ROOT)
            print("离线包已就绪，请把下面两个文件一起复制到 T01 的 /srv/gb300-media/ 目录。", path, str(path) + ".sha256", sep="\n")
            return 0
        if args.check_bundle:
            print("离线包校验通过", media.verify(args.check_bundle))
            return 0
        if args.deploy or args.check_local:
            return check(args)
        if args.report or args.pack:
            folder = find_session(args.report or args.pack, args.output)
            print("会话目录", folder)
            status = session.replay(folder, bool(args.pack))
            if args.pack:
                print("压缩包校验通过。请核对下方整柜自动总评，回传时带上同一编号的 .tar.gz 和 .tar.gz.sha256。")
            else:
                print("原始记录校验通过，报告已重新生成。已有的交付包不会自动更新。")
            show_result(folder, status)
            return 0
        if args.functional:
            import fcntl
            # A second invocation from this installation must never overlap the first.
            with Path(__file__).open("rb") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return collect(args)
        return collect(args)
    except KeyboardInterrupt:
        print("已中断，请复核现场状态，保留现有原始证据。", file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError, KeyError, EOFError) as e:
        print(f"输入或证据错误 {type(e).__name__} {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
