"""Bounded GET-only inventory for one already powered Redfish controller."""
import base64
import collections
import http.client
import ipaddress
import json
import math
import re
import ssl
import threading
import time
from urllib.parse import urlsplit

MAX_REQUESTS = 512
TIME_LIMIT = 120
SOCKET_TIMEOUT = 5
MAX_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
ROOT = "/redfish/v1/"
LIMITS = {"Managers": 8, "Systems": 8, "Processors": 32, "Memory": 64, "Storage": 16,
          "Drives": 32, "NetworkInterfaces": 32, "PCIeDevices": 128, "Chassis": 64}
CHILDREN = {"Systems": ("Processors", "Memory", "Storage", "NetworkInterfaces", "PCIeDevices", "Chassis"),
            "Chassis": ("Drives", "PCIeDevices"), "Storage": ("Drives",)}
KEYS = {"Id": "id", "Model": "model", "Manufacturer": "manufacturer", "SerialNumber": "serial",
        "PartNumber": "part_number", "FirmwareVersion": "firmware", "BiosVersion": "bios",
        "ManagerType": "manager_type", "PowerState": "power_state", "TotalCores": "cores", "ProcessorType": "processor_type",
        "CapacityMiB": "capacity_mib", "MemoryDeviceType": "memory_type", "CapacityBytes": "capacity_bytes",
        "MediaType": "media_type", "Protocol": "protocol", "Revision": "revision",
        "OperatingSpeedMhz": "speed_mhz", "DeviceType": "device_type"}


class _Stop(Exception):
    pass


class _Unavailable(Exception):
    pass


class _HttpSkip(Exception):
    """Only explicit denials and unsupported GETs are eligible for SKIP."""
    def __init__(self, status):
        super().__init__(status)
        self.status = status


def _origin(url):
    if not isinstance(url, str) or not re.fullmatch(r"https://[A-Za-z0-9.:\[\]-]+/?", url):
        raise ValueError
    parsed = urlsplit(url)
    name = parsed.hostname
    if not name or parsed.netloc.endswith(":") or parsed.port == 0:
        raise ValueError
    if ":" in name:
        if parsed.netloc.lower() not in (f"[{name}]", f"[{name}]:{parsed.port}"):
            raise ValueError
        name = str(ipaddress.IPv6Address(name))
    elif not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                 for label in name.split(".")):
        raise ValueError
    return name, parsed.port or 443


def _path(ref, origin, kind, member):
    """Only standard inventory collections and their direct members."""
    uri = ref.get("@odata.id") if isinstance(ref, dict) else None
    if not isinstance(uri, str) or len(uri) > 512 or not re.fullmatch(r"[A-Za-z0-9._~:/\[\]-]+", uri):
        raise ValueError
    if uri.startswith("https://"):
        parsed = urlsplit(uri)
        if _origin("https://" + parsed.netloc) != origin:
            raise ValueError
        uri = parsed.path
    if not uri.startswith(ROOT):
        raise ValueError
    tokens = uri[len(ROOT):].removesuffix("/").split("/")
    if len(tokens) > 6 or len(tokens) % 2 != (0 if member else 1):
        raise ValueError
    if tokens[0] not in ("Systems", "Managers", "Chassis") or tokens[::2][-1] != kind:
        raise ValueError
    for index in range(2, len(tokens), 2):
        if tokens[index] not in CHILDREN.get(tokens[index-2], ()):
            raise ValueError
    for token in tokens[1::2]:
        if not re.fullmatch(r"[A-Za-z0-9_~.-]{1,128}", token) or token.lower() in (".", "..", "actions", "oem"):
            raise ValueError
    return ROOT + "/".join(tokens)


def _next_page(link, origin, kind, collection):
    """Allow only a cursor for the very same collection, never a new endpoint."""
    if not isinstance(link, str) or len(link) > 1024:
        raise ValueError
    uri, _, query = link.partition("?")
    if uri and _path({"@odata.id": uri}, origin, kind, False) != collection:
        raise ValueError
    names = set()
    for field in query.split("&"):
        name, _, value = field.partition("=")
        name = name.replace("%24", "$")
        if name in names or name not in ("$skip", "$top", "$skiptoken"):
            raise ValueError
        if name == "$skiptoken":
            if not re.fullmatch(r"[A-Za-z0-9._~-]{1,256}", value):
                raise ValueError
        elif not re.fullmatch(r"[0-9]{1,6}", value) or int(value) == 0:
            raise ValueError
        names.add(name)
    if len(names & {"$skip", "$skiptoken"}) != 1:
        raise ValueError
    return collection + "?" + query


def _decode(raw):
    """Use the same strict JSON checks for tray and independent controllers."""
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError
        return data

    def number(value):
        result = float(value)
        if not math.isfinite(result):
            raise ValueError
        return result

    doc = json.loads(raw, object_pairs_hook=unique, parse_constant=number, parse_float=number)
    if not isinstance(doc, dict) or "error" in doc:
        raise ValueError
    return doc


def _safe_fields(doc, secrets):
    def clean(value, number=False):
        if number:
            return value if type(value) is int and 0 <= value < 2**80 else None
        if isinstance(value, str) and 0 < len(value.strip()) <= 160 and value.isprintable():
            value = value.strip()
            if value.lower() in ("unknown", "n/a", "none", "not available"):
                return None
            if any(s and (s == value or (len(s) >= 4 and s in value)) for s in secrets):
                return None
            return value
        return None

    numeric = {"cores", "capacity_mib", "capacity_bytes", "speed_mhz"}
    fields = {name: clean(doc.get(key), name in numeric) for key, name in KEYS.items()}
    if type(doc.get("Replaceable")) is bool:
        fields["replaceable"] = doc["Replaceable"]
    state = doc.get("Status")
    if isinstance(state, dict):
        for key, name in (("State", "state"), ("Health", "health"), ("HealthRollup", "rollup")):
            fields[name] = clean(state.get(key))
    return {key: value for key, value in fields.items() if value is not None}


def _status(kind, data):
    health = {data.get("health"), data.get("rollup")}
    if health & {"Critical", "Error"}:
        return "FAIL"
    if "Warning" in health or data.get("state") == "StandbyOffline":
        return "WARN"
    if data.get("health") != "OK" or health - {None, "OK"}:
        return "UNKNOWN"
    if data.get("state") not in ("Enabled", "StandbySpare"):
        # Disabled and unavailable resources may be normal with the host off.
        return "UNKNOWN"
    if not (data.get("model") or data.get("part_number")):
        return "UNKNOWN"
    if kind in ("Systems", "Chassis", "Memory", "Drives") and not data.get("serial"):
        return "UNKNOWN"
    if kind == "Managers" and not data.get("firmware"):
        return "UNKNOWN"
    if kind == "Systems" and data.get("power_state") not in ("Off", "On"):
        return "UNKNOWN"
    return "PASS"


def _walk(rows, url, user, password, ca_file, end):
    origin = _origin(url)
    if not user or not password or ":" in user or not user.isprintable() or not password.isprintable():
        raise ValueError
    key = base64.b64encode((user + ":" + password).encode()).decode("ascii")
    context = ssl.create_default_context(cafile=ca_file or None)
    conn = http.client.HTTPSConnection(*origin, timeout=SOCKET_TIMEOUT, context=context)
    scheduled, reported, capped = set(), set(), set()
    requests = total_bytes = 0
    counts = collections.Counter()
    queued_members = collections.Counter()
    page_members = collections.defaultdict(set)
    totals = {}
    pending = collections.deque()

    def budget():
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise _Stop("达到单机时间上限")
        conn.timeout = min(SOCKET_TIMEOUT, remaining)
        if conn.sock is not None:
            conn.sock.settimeout(conn.timeout)

    def get(path, kind, leaf):
        nonlocal requests, total_bytes
        if requests >= MAX_REQUESTS:
            raise _Stop("达到单机请求上限")
        requests += 1
        budget()
        if conn.sock is None:
            conn.connect()
        budget()
        conn.request("GET", path, headers={"Accept": "application/json", "Authorization": "Basic " + key})
        response = conn.getresponse()
        try:
            if response.status in (401, 403, 405, 501):
                raise _HttpSkip(response.status)
            if response.status != 200:
                raise _Unavailable(f"HTTP {response.status}，未跟随跳转")
            raw = bytearray()
            while len(raw) <= MAX_BYTES:
                budget()
                chunk = response.read1(min(16384, MAX_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_TOTAL_BYTES:
                    raise _Stop("达到单机响应总量上限")
                raw.extend(chunk)
            if len(raw) > MAX_BYTES:
                raise _Unavailable("响应超过 256 KiB")
            if getattr(response, "length", None) not in (None, 0):
                raise _Unavailable("未读到完整的响应")
            doc = _decode(raw)
            if "@odata.id" in doc and _path(doc, origin, kind, leaf) != path.partition("?")[0]:
                raise _Unavailable("响应资源与请求路径不符")
            return doc
        finally:
            response.close()

    def gap(kind, message):
        counts["gap"] += 1
        rows.append((f"{kind}/gap{counts['gap']}", "UNKNOWN", message, {}))

    def cap(kind):
        if kind not in capped:
            gap(kind, f"超出该类枚举上限 {LIMITS[kind]}，清单不完整")
            capped.add(kind)

    def queue(kind, path, leaf=False):
        if path in scheduled:
            return
        if leaf:
            if queued_members[kind] >= LIMITS[kind]:
                cap(kind)
                return
            queued_members[kind] += 1
        scheduled.add(path)
        pending.append((kind, path, leaf))

    def enqueue(kind, ref, local=None, base=None):
        refs = ref if isinstance(ref, list) else [ref]
        if len(refs) > LIMITS[kind]:
            cap(kind)
        leaf = isinstance(ref, list)
        if local is None:
            local = set()
        for entry in refs[:LIMITS[kind]]:
            try:
                path = _path(entry, origin, kind, leaf)
                if base and path.rpartition("/")[0] != base:
                    gap(kind, "资源链接不属于当前设备清单")
                    continue
                if path in local:
                    gap(kind, "资源链接重复，数量无法确认")
                    continue
                local.add(path)
                queue(kind, path, leaf)
            except ValueError:
                gap(kind, "缺少或拒绝非标准、跨域设备链接")

    def collection(kind, path, doc):
        base = path.partition("?")[0]
        members = doc.get("Members")
        if not isinstance(members, list):
            gap(kind, "资源集合缺少 Members")
            return
        if "Members@odata.count" in doc:
            count = doc["Members@odata.count"]
            if type(count) is not int or count < 0 or totals.setdefault(base, count) != count:
                gap(kind, "分页清单总数无效或发生变化")
        local = page_members[base]
        before = len(local)
        enqueue(kind, members, local, base)
        link = doc.get("Members@odata.nextLink", doc.get("@odata.nextLink"))
        if link is not None:
            try:
                page = _next_page(link, origin, kind, base)
                if page in scheduled or len(local) == before:
                    gap(kind, "分页链接重复或无新设备，清单不完整")
                elif len(local) >= LIMITS[kind]:
                    cap(kind)
                else:
                    queue(kind, page)
            except ValueError:
                gap(kind, "拒绝非标准或跨集合的分页链接，清单不完整")
        elif totals.get(base, len(local)) != len(local):
            gap(kind, "清单数目与声明总数不符")
        elif not local and (kind in ("Managers", "Systems", "Chassis") or totals.get(base) != 0):
            # A daughterboard may explicitly have no drives or PCIe devices.
            # A missing class across the whole controller is still reported below.
            gap(kind, "未取得有效设备清单")

    for kind in ("Managers", "Systems"):
        queue(kind, ROOT + kind)
    try:
        while pending:
            kind, path, leaf = pending.popleft()
            try:
                doc = get(path, kind, leaf)
            except _HttpSkip as exc:
                conn.close()
                details = {"http_status": exc.status, "resource": kind}
                if exc.status in (401, 403):
                    reason = "认证未通过" if exc.status == 401 else "只读权限不足"
                    details["skip_reason"] = "permission"
                    rows.append(("access", "SKIP", f"{kind} 查询{reason}（HTTP {exc.status}），"
                                 "跳过本台 BMC 的其余查询", details))
                    return
                details["skip_reason"] = "unsupported"
                reported.add(kind)
                counts["gap"] += 1
                rows.append((f"{kind}/gap{counts['gap']}", "SKIP",
                             f"控制器不支持读取此资源（HTTP {exc.status}），已跳过", details))
                continue
            except TimeoutError:
                conn.close()
                gap(kind, "读取超时，未重试此资源")
                continue
            except (_Unavailable, ValueError, RecursionError) as exc:
                conn.close()
                gap(kind, str(exc) if isinstance(exc, _Unavailable) else "响应 JSON 或资源标识无效")
                continue
            if not leaf:
                collection(kind, path, doc)
                continue
            counts[kind] += 1
            reported.add(kind)
            data = _safe_fields(doc, (user, password, key))
            status = _status(kind, data)
            title = str(data.get("model") or data.get("part_number") or kind)
            if status == "UNKNOWN":
                title += "；缺少可核实的型号、状态或关键字段"
            rows.append((f"{kind}{counts[kind]:02d}", status, title, data))
            if kind == "Systems":
                # Systems.Links.Chassis may name just the main board.
                queue("Chassis", ROOT + "Chassis")
            links = doc.get("Links") if isinstance(doc.get("Links"), dict) else {}
            for child in CHILDREN.get(kind, ()):
                ref = doc.get(child) or links.get(child)
                if ref:
                    enqueue(child, ref)
        for kind in ("Systems", "Managers", "Processors", "Memory", "Storage", "Drives",
                     "NetworkInterfaces", "PCIeDevices"):
            if kind not in reported:
                gap(kind, "控制器未返回该类可核实设备")
    finally:
        conn.close()


def collect(ctx, url, user, password, ca_file=""):
    """Store only allowlisted evidence, including on timeout or denial."""
    results = []
    end = time.monotonic() + TIME_LIMIT

    def worker():
        try:
            _walk(results, url, user, password, ca_file, end)
        except _Stop as exc:
            results.append(("access", "UNKNOWN", str(exc), {}))
        except (TypeError, ValueError, AttributeError, OverflowError):
            results.append(("access", "UNKNOWN", "BMC 地址、认证参数或证书配置无效", {}))
        except (OSError, http.client.HTTPException):
            results.append(("access", "UNKNOWN", "控制器不可达、超时或证书校验失败", {}))

    # The caller must also be bounded while a resolver or TLS peer is stalled.
    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(max(0, end - time.monotonic()))
    rows = list(results)
    if thread.is_alive() or not rows:
        rows.append(("budget", "UNKNOWN", "达到时间上限或未取得有效响应", {}))
    ctx.raw["redfish"] = []
    for device, status, summary, data in rows:
        ctx.raw["redfish"].append(dict(device=device, status=status, details=data))
        ctx.add("redfish", device, status, summary, data, evidence="redfish")
