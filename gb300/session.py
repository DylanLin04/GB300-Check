"""Preserve session evidence, rebuild module reports and verify delivery archives."""
from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile

from . import report_gen, specs
from .inventory_doc import _csv_cell, _status


MODULE_FILES = ("summary_report.txt", "check_details.csv", "metrics.csv", "run_data.json",
                "raw_logs_archive.tar.gz")
INVENTORY = ("hardware_software_inventory.md", "hardware_software_inventory.json",
             "hardware_software_inventory.csv")


def _file(path, required=True):
    if path.is_symlink() or (required or path.exists()) and (
            not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("文件缺失、类型不符或存在链接 " + path.name)


def save(path, value):
    path = Path(path)
    _file(path, required=False)
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        tmp = Path(staging) / path.name
        with tmp.open("x", encoding="utf-8") as fp:
            json.dump(value, fp, ensure_ascii=False, indent=2, allow_nan=False)
            fp.write("\n")
        tmp.replace(path)


def digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as fp:
        for chunk in iter(lambda: fp.read(1048576), b""):
            result.update(chunk)
    return result.hexdigest()


def _id(folder):
    match = re.fullmatch(r"session_([0-9]+(?:_[0-9]+)*)", Path(folder).name)
    if not match:
        raise ValueError("请指定本工具的原始 session_ 目录")
    return match[1]


def _session(folder):
    folder = Path(folder).absolute()
    _id(folder)
    if folder.is_symlink() or folder.parent.is_symlink() or not folder.is_dir() or (folder / "raw").is_symlink():
        raise ValueError("无效会话或证据目录存在链接")
    return folder.resolve()


def sources(doc):
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("rows"), list):
        raise ValueError("不支持的会话格式")
    trays = {r["tray"] for r in doc["rows"]}
    if "RACK" not in trays or not all(re.fullmatch("RACK|T(0[1-9]|1[0-8])", t) for t in trays):
        raise ValueError("会话中缺少机柜记录或存在无效托盘")
    return ["run_data.json"] + [f"raw/{name}.json" for name in sorted(trays)]


def manifest(folder, names):
    if (folder / "raw").is_symlink():
        raise ValueError("raw 不允许为符号链接")
    for name in names:
        _file(folder / name)
    return "".join(f"{digest(folder / name)}  {name}\n" for name in names)


def delivery_path(folder):
    return Path(folder).parent / f"GB300_NVL72_交付结果包_{_id(folder)}.tar.gz"


def _modules(folder, doc):
    keys = doc.get("modules", list(specs.MODULE_META))
    if (not isinstance(keys, list) or not keys or any(k not in specs.MODULE_META for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("会话模块选择无效")
    return {k: f"{specs.module_dir_prefix(k)}_{_id(folder)}" for k in keys}


def generated_names(folder, doc):
    names = report_gen.output_names(folder)
    for key, prefix in _modules(folder, doc).items():
        files = MODULE_FILES + (INVENTORY if key == "00_env" else ())
        names.extend(f"{prefix}/{f}" for f in files)
    return names


def _module_logs(key, rows, raw):
    # Preserve evidence keys, but narrow shared captures to the relevant devices.
    evidence = {k for r in rows for k in r.get("evidence", [])}
    result = {k: raw[k] for k in ("_session", "transport") if k in raw}
    for name in sorted(evidence - {"management", "sysfs"}):
        if name.startswith("functional/"):
            data = raw.get("functional", {})
            field = name.partition("/")[2]
            if field in data:
                value = data[field]
                if field == "host_once":
                    devices = {r["device"] for r in rows if r["section"] == "function"}
                    value = [v for v in value if v["item"] in devices]
                result.setdefault("functional", {})[field] = value
        elif name in raw:
            result[name] = raw[name]
    if "management" in evidence and "management" in raw:
        fields = {"00_env": ("bmc",), "02_comm_nvlink": ("nvlink",),
                  "03_power": ("feeds", "redundancy", "psu", "rack_w", "interlocks_ok", "operation_permitted"),
                  "08_network": ("oob", "bf3")}
        keep = ("rack_id", "captured_at", "example") + fields.get(key, ())
        result["management"] = {k: v for k, v in raw["management"].items() if k in keep}
    if key == "00_env":
        result.update({k: raw[k] for k in ("baseline", "boot_ids", "specs") if k in raw})
    if "functional" in raw and any(r["section"] == "function" for r in rows):
        guard = {"01_gpu": "gate_GPU", "02_comm_nvlink": "gate_NCCL"}.get(key)
        for field, value in raw["functional"].items():
            if (field in ("_session", "active_transport") or field.startswith(("gate_initial", "gate_after"))
                    or guard and field.startswith(guard)):
                result.setdefault("functional", {})[field] = value
    prefixes = {
        "00_env": ("/sys/class/dmi/", "/sys/bus/pci/", "/etc/os-release", "/proc/sys/kernel/"),
        "05_cpu": ("/sys/class/thermal/", "/sys/class/hwmon/"),
        "06_memory": ("/sys/devices/system/", "/proc/meminfo"),
        "07_storage": ("/sys/class/nvme/", "/sys/class/block/"),
        "08_network": ("/sys/class/infiniband/", "/sys/class/net/"),
    }
    if key in prefixes and "sysfs" in raw:
        result["sysfs"] = {p: v for p, v in raw["sysfs"].items() if p.startswith(prefixes[key])}
    return result


def _archives(folder, stage, modules, grouped):
    # Open each raw file just once, even in a complete 18-tray run.
    by_tray = defaultdict(lambda: defaultdict(list))
    with ExitStack() as stack:
        archives = {}
        for key, prefix in modules.items():
            dest = stage / prefix / "raw_logs_archive.tar.gz"
            archives[key] = stack.enter_context(tarfile.open(dest, "x:gz", compresslevel=2))
            for r in grouped[key]:
                by_tray[r["tray"]][key].append(r)
        for tray, groups in sorted(by_tray.items()):
            raw = json.loads((folder / "raw" / f"{tray}.json").read_text(encoding="utf-8"))
            if (not isinstance(raw, dict) or not isinstance(raw.get("_session", {}), dict)
                    or raw.get("_session", {}).get("tray", tray) != tray):
                raise ValueError("原始记录身份不符 " + tray)
            for key, rows in groups.items():
                logs = _module_logs(key, rows, raw)
                data = json.dumps(logs, ensure_ascii=False, allow_nan=False).encode("utf-8")
                info = tarfile.TarInfo(f"raw/{tray}.json")
                info.mode, info.size = 0o600, len(data)
                archives[key].addfile(info, io.BytesIO(data))


def _csv(path, header, values):
    with path.open("x", newline="", encoding="utf-8-sig") as fp:
        writer = csv.writer(fp)
        writer.writerow(header)
        for row in values:
            writer.writerow([_csv_cell(field) if isinstance(field, str) else field for field in row])


def _module_report(dest, key, doc, rows, pairs=None):
    gaps = pairs.gaps if pairs else {}
    status = report_gen.module_status(rows, bool(gaps), doc=doc)
    counts = Counter(_status(r) for r in rows)
    by_tray = defaultdict(list)
    metrics, details = [], []
    pair_fields = ("pair_id", "peer_tray", "peer_device", "role", "transport", "bytes", "verified")
    units = {"_mib": "MiB", "_gib": "GiB", "_c": "°C", "_w": "W", "_tb": "TB",
             "_gts": "GT/s", "_gbps": "Gb/s", "page_size": "B", "bytes": "B", "watts": "W", "volts": "V"}
    addresses = {f"T{i:02d}": h for i, h in enumerate(doc.get("hosts", []), 1)}
    for r in rows:
        tray = r["tray"]
        by_tray[tray].append(r)
        host = addresses.get(tray) or r["details"].get("host") or tray
        detail = (tray, host, r["section"], r["device"], _status(r), r["summary"],
                  ", ".join(r.get("evidence", [])))
        if pairs:
            d = r["details"]
            detail += tuple(d.get(name) for name in pair_fields)
        details.append(detail)
        for name, value in r["details"].items():
            if type(value) not in (int, float):
                continue
            if r["device"] == "rack_w" and name == "value":
                name = "rack_w"
            unit = next((u for suffix, u in units.items() if name.endswith(suffix)), "")
            metrics.append((r["section"], host, r["device"], name, value, unit, _status(r),
                            r["summary"], r["details"].get("captured_at") or doc.get("started")))
    trays = {t: report_gen.module_status(records, t in gaps, doc=doc) for t, records in sorted(by_tray.items())}
    title = specs.module_title(key)
    summary = dict(run=dest.name, module=key, module_title=title, session_id=_id(dest.parent),
                   started=doc.get("started"), finished=doc.get("finished"), scope=doc.get("scope"),
                   status=status, trays=trays, counts=counts, results=rows)
    header = ("tray", "host", "category", "item", "status", "detail", "evidence")
    if pairs:
        header += pair_fields
        summary["pair_coverage"] = dict(passed_pairs=sum(pairs.passed.values()) // 2,
                                        passed_by_tray={t: pairs.passed[t] for t in pairs.seen}, gaps=gaps)
    save(dest / "run_data.json", summary)
    _csv(dest / "check_details.csv", header, details)
    _csv(dest / "metrics.csv", ("category", "host", "entity", "name", "value", "unit", "status", "note", "at"),
         metrics)
    lines = [f"{dest.name}  {title}  {status}",
             "  ".join(f"{s}={counts[s]}" for s in report_gen.LEVELS),
             "  ".join(f"{t}={s}" for t, s in trays.items())]
    if pairs:
        lines += [pairs.summary(), *gaps.values()]
    lines += ["", "[明细]"]
    for tray, _, section, device, state, note, _, *extra in details:
        if extra and extra[1]:
            note = f"对端 {extra[1]} {extra[2] or ''}  {note}"
        lines.append(f"{tray}  {section}  {device}  {state}  {note}")
    (dest / "summary_report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _generate(folder, doc):
    modules = _modules(folder, doc)
    grouped = defaultdict(list)
    for row in doc["rows"]:
        grouped[specs.row_module(row)].append(row)
    names = generated_names(folder, doc)
    for prefix in modules.values():
        path = folder / prefix
        if path.is_symlink() or path.exists() and not path.is_dir():
            raise ValueError("模块目录无效 " + prefix)
    for name in names:
        _file(folder / name, required=False)
    # Generate in a private tree before replacing any existing derived files.
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / folder.name
        status = report_gen.write_report(stage, doc)
        pairs = report_gen.pair_stats(doc)
        for key, prefix in modules.items():
            dest = stage / prefix
            dest.mkdir(mode=0o700)
            _module_report(dest, key, doc, grouped[key], pairs.get(key))
            if key == "00_env":
                for src, name in zip(report_gen.output_names(stage)[2:5], INVENTORY):
                    shutil.copyfile(stage / src, dest / name)
        _archives(folder, stage, modules, grouped)
        for prefix in modules.values():
            (folder / prefix).mkdir(mode=0o700, exist_ok=True)
        for name in names:
            (stage / name).replace(folder / name)
    return status


def finalize(folder, doc):
    folder = _session(folder)
    names = sources(doc)
    if any((folder / name).exists() or (folder / name).is_symlink() for name in ("run_data.json", "SHA256SUMS")):
        raise ValueError("拒绝覆盖既有会话证据")
    save(folder / "run_data.json", doc)
    with (folder / "SHA256SUMS").open("x", encoding="utf-8") as fp:
        fp.write(manifest(folder, names))
    return _generate(folder, doc)


def _pack(folder, names):
    path = delivery_path(folder)
    sha = path.with_suffix(".gz.sha256")
    for dest in (path, sha):
        _file(dest, required=False)
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        archive, checksum = Path(tmp) / path.name, Path(tmp) / sha.name
        members = {f"{folder.name}/{name}": folder / name for name in names}
        with tarfile.open(archive, "x:gz", compresslevel=2) as tf:
            for arcname, src in members.items():
                _file(src)
                tf.add(src, arcname=arcname, recursive=False)
        with tarfile.open(archive, "r:gz") as tf:
            if tf.getnames() != list(members):
                raise ValueError("交付包文件清单不符")
            for member in tf:
                if (not member.isfile() or
                        hashlib.sha256(tf.extractfile(member).read()).hexdigest() != digest(members[member.name])):
                    raise ValueError("归档校验失败")
        checksum.write_text(f"{digest(archive)}  {path.name}\n", encoding="utf-8")
        archive.replace(path)
        checksum.replace(sha)
    print(path, sha, sep="\n")


def replay(folder, pack=False):
    folder = _session(folder)
    for name in ("run_data.json", "SHA256SUMS"):
        _file(folder / name)
    doc = json.loads((folder / "run_data.json").read_text(encoding="utf-8"))
    names = sources(doc)
    if manifest(folder, names) != (folder / "SHA256SUMS").read_text(encoding="utf-8"):
        raise ValueError("原始记录或清单校验不符，保留现场证据重新核查")
    state = _generate(folder, doc)
    if pack:
        _pack(folder, names + ["SHA256SUMS"] + generated_names(folder, doc))
    return state
