"""Parse only explicit cabinet targets. No subnet probing or inferred credentials."""
from collections import defaultdict
from dataclasses import dataclass, field
import getpass
from pathlib import Path
import re
import sys
import warnings

from . import readonly

FIXED = {p: tuple(f"{p}{k:02d}" for k in range(1, limit + 1))
         for p, limit in (("NV", 9), ("OOB", 2), ("BF", 18))}
SHELVES = tuple(f"PS{k:02d}" for k in range(1, 65))
LABELS = set(sum(FIXED.values(), ())) | set(SHELVES) | {"A", "B", "W"}


@dataclass
class Plan:
    endpoints: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)
    missing: str = ""
    ca: Path = None
    psu_count: int = 48  # NVIDIA DGX GB rack, 8 shelves x 6 rectifiers

    def shelves(self):
        names = set(self.endpoints) | set(self.errors)
        count = max((int(label[2:]) for label in names if label in SHELVES), default=1)
        return SHELVES[:count]

    def note(self, name):
        return self.errors.get(name) or self.missing or f"management.txt 未填写 {name} 的管理地址"


def parse(folder):
    plan = Plan()
    source, ca = folder / "management.txt", folder / "management-ca.pem"
    try:
        if source.is_symlink() or not source.is_file() or source.stat().st_size > 131072:
            plan.missing = "未找到可用的 management.txt，请按模板填写独立设备地址"
            return plan
        lines = source.read_text(encoding="utf-8-sig").splitlines()
        if ca.exists() or ca.is_symlink():
            plan.ca = ca
    except (OSError, UnicodeError):
        plan.missing = "management.txt 读取失败，请核对文件权限和 UTF-8 编码"
        return plan
    ca_bad = False
    if plan.ca:
        try:
            ca_bad = ca.is_symlink() or not ca.is_file() or not 0 < ca.stat().st_size <= 4194304
        except OSError:
            ca_bad = True
    seen, locations = set(), defaultdict(list)
    for num, line in enumerate(lines, 1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        name = fields[0]
        if name == "PSU_COUNT":
            if name in seen or len(fields) != 2 or not re.fullmatch(r"[1-9][0-9]{0,2}", fields[1]):
                plan.issues.append(f"management.txt 第 {num} 行整流模块数量有误或重复，请按设备清单核对")
                plan.psu_count = None
            else:
                plan.psu_count = int(fields[1])
            seen.add(name)
            continue
        if name not in LABELS:
            plan.issues.append(f"management.txt 第 {num} 行编号无效，请对照模板")
            continue
        if name in seen:
            plan.errors[name] = f"management.txt 第 {num} 行的 {name} 编号重复"
            continue
        seen.add(name)
        try:
            if len(fields) not in (2, 3):
                raise ValueError
            url, group = fields[1], fields[2] if len(fields) == 3 else "default"
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", group):
                raise ValueError
            if url.startswith("ssh://"):
                host = url[6:]
                if (not name.startswith("OOB") or len(fields) != 2
                        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,252}", host)):
                    raise ValueError
                location, group = ((host.lower(), 22), "ssh"), None
            else:
                if ca_bad:
                    plan.errors[name] = "management-ca.pem 需为有效的普通证书文件，大小不超过 4 MiB"
                    continue
                location = readonly.location(url)
                host = location[0][0]
            if host.lower().endswith((".invalid", ".example.org", ".example.com")) or host.startswith("192.0.2."):
                plan.errors[name] = f"management.txt 第 {num} 行仍为示例地址，请替换 {name}"
                continue
            locations[location].append(name)
            plan.endpoints[name] = (url, group)
        except (ValueError, UnicodeError):
            plan.errors[name] = f"management.txt 第 {num} 行格式或资源路径有误，请按模板核对 {name}"
    for entries in locations.values():
        if len(entries) > 1:
            for name in entries:
                plan.errors[name] = "管理资源地址重复，请为 " + "、".join(entries) + " 分别指定对应资源"
    for label in plan.errors:
        plan.endpoints.pop(label, None)
    if not seen:
        plan.missing = "management.txt 没有有效的独立设备地址"
    return plan


def preview(folder):
    plan = parse(folder)
    print("独立设备地址预检（只核对文件格式）")
    if plan.missing:
        print(plan.missing)
    else:
        for prefix, names in [*FIXED.items(), ("PS", plan.shelves()), ("A/B", ("A", "B"))]:
            missing = [name for name in names if name not in plan.endpoints]
            print(f"{prefix} {len(names)-len(missing)}/{len(names)}",
                  "待填写或核对 " + "、".join(missing) if missing else "")
        meter = "整柜总表 W" if "W" in plan.endpoints else "A、B 两路输入有功功率之和"
        print("输入功率来源", "请核对 W 的资源地址" if "W" in plan.errors else meter)
        print("整流模块目标", plan.psu_count or "待核对", "，请按本柜清单确认已列全电源框。")
    for msg in [*plan.issues, *plan.errors.values()]:
        print(msg)
    print("缺项只影响相应的管理查询，其他检查继续。")


def credentials(plan):
    """Ask once per named group, only after listing exactly which origins receive the login."""
    groups = defaultdict(list)
    for label, (url, group) in plan.endpoints.items():
        if group:
            groups[group].append(label)
    result = {}
    for group, labels in groups.items():
        if not sys.stdin.isatty():
            continue
        print(f"请核对以下 {len(labels)} 个管理目标，只读账号组 {group}", flush=True)
        for label in labels:
            print(" ", label, plan.endpoints[label][0])
        try:
            user = input("该组只读用户名（回车跳过该组）> ").strip()
            if not user:
                continue
            with warnings.catch_warnings():
                # Never fall back to echoed input when a terminal is unavailable.
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("密码（不回显）> ")
            if password:
                result[group] = (user, password)
        except (EOFError, OSError, getpass.GetPassWarning):
            print("无法从终端安全读取该组账号，继续其他项目。")
    return result
