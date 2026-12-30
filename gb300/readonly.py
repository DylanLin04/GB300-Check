"""Bounded, same-origin Redfish GETs for the independently managed rack devices."""
import base64
import http.client
import re
import ssl
import threading
import time
from urllib.parse import urlsplit

from . import redfish

ROOT = redfish.ROOT
MAX_REQUESTS, MAX_PAGES, MAX_MEMBERS = 256, 32, 512
MAX_BYTES, MAX_TOTAL = 1024 * 1024, 16 * 1024 * 1024
TIME_LIMIT, SOCKET_TIMEOUT = 30, 5

# Only the inventory branches we consume. Collection members have one opaque ID;
# singleton resources such as PowerSubsystem do not have an intervening ID.
_POWER = {"PowerShelves", "RackPDUs", "FloorPDUs", "TransferSwitches", "ElectricalBuses"}
_CHILDREN = {
    "": {"Chassis", "Systems", "Managers", "Fabrics", "PowerEquipment"},
    "Systems": {"Processors", "NetworkInterfaces", "EthernetInterfaces"},
    "Chassis": {"Assembly", "Sensors", "Switches", "Processors", "NetworkAdapters",
                "PCIeDevices", "Power", "PowerSubsystem", "ThermalSubsystem"},
    "ThermalSubsystem": {"Fans"},
    "Fabrics": {"Switches"},
    "PowerEquipment": _POWER | {"Sensors"},
    "PowerSubsystem": {"PowerSupplies", "Metrics", "Sensors"},
    **{name: {"Mains", "PowerSupplies", "Metrics", "Sensors", "PowerSubsystem"} for name in _POWER},
    **{name: {"Metrics", "Sensors"} for name in ("Mains", "PowerSupplies", "Ports", "Processors")},
    **{name: {"Ports", "Metrics"} for name in ("NetworkInterfaces", "NetworkAdapters", "Switches")},
}
_SINGLE = {"Assembly", "Metrics", "Power", "PowerSubsystem", "ThermalSubsystem", "PowerEquipment"}


class ReadError(ValueError):
    """The message is safe to print. Partial results are NOT a complete inventory."""
    def __init__(self, note, reason="unsupported", partial=None):
        super().__init__(note)
        self.reason = reason
        self.partial = partial or []


def clean(value):
    if isinstance(value, str) and len(value) <= 160 and value.isprintable():
        value = value.strip()
        if value.lower() not in {"unknown", "n/a", "null", "none", "not available", "-", "?", "待填"}:
            return value
    return ""


def _path(ref, origin):
    if (not isinstance(ref, str) or len(ref) > 512 or
            not re.fullmatch(r"[a-zA-Z0-9./:~_\[\]-]+", ref)):
        raise ValueError
    if ref.startswith("https://"):
        parts = urlsplit(ref)
        if redfish._origin("https://" + parts.netloc) != origin:
            raise ValueError
        ref = parts.path
    if ref in (ROOT, ROOT[:-1]):
        return ROOT
    if not ref.startswith(ROOT):
        raise ValueError
    tokens = iter(ref[len(ROOT):].removesuffix("/").split("/"))
    branch = ""
    for name in tokens:
        if name not in _CHILDREN.get(branch, ()):
            raise ValueError
        if name not in _SINGLE:
            ident = next(tokens, None)
            if ident is not None and (not re.fullmatch(r"[A-Za-z0-9_~.-]{1,128}", ident)
                                      or ident.lower() in {".", "..", "actions", "oem"}):
                raise ValueError
        branch = name
    return ref.removesuffix("/")


def location(url):
    """Validate the configured origin and optional explicit resource without any I/O."""
    try:
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError
        host, _, tail = url[8:].partition("/")
        origin = redfish._origin("https://" + host)
        return origin, _path("/" + tail if tail else ROOT, origin)
    except ValueError:
        raise ReadError("请核对 HTTPS 地址和 Redfish 资源路径", "prerequisite") from None


class Client:
    def __init__(self, url, user, password, ca_file=None):
        self.origin, self.path = location(url)
        if not all(isinstance(v, str) and v and v.isprintable() for v in (user, password)) or ":" in user:
            raise ReadError("请核对只读账号和密码", "permission")
        self._end = time.monotonic() + TIME_LIMIT
        self._count = self._bytes = 0
        self._stop = None
        self._auth = "Basic " + base64.b64encode((user + ":" + password).encode()).decode("ascii")
        try:
            tls = ssl.create_default_context(cafile=ca_file or None)
            self._conn = http.client.HTTPSConnection(*self.origin, context=tls, timeout=SOCKET_TIMEOUT)
        except (OSError, ValueError, TypeError, http.client.HTTPException):
            raise ReadError("无法加载 HTTPS 证书，请核对 CA 文件", "prerequisite") from None

    def close(self):
        self._auth = None
        self._conn.close()

    def _budget(self):
        left = self._end - time.monotonic()
        if left <= 0 or self._auth is None:
            raise ReadError("只读查询已结束或达到时间上限", "")
        self._conn.timeout = min(SOCKET_TIMEOUT, left)
        if self._conn.sock is not None:
            self._conn.sock.settimeout(self._conn.timeout)

    def _read(self, path):
        conn = self._conn
        self._budget()
        if conn.sock is None:
            conn.connect()
        self._budget()
        conn.request("GET", path, headers={"Accept": "application/json", "Authorization": self._auth})
        resp = conn.getresponse()
        try:
            status = resp.status
            if status in (401, 403):
                note = "认证未通过" if status == 401 else "只读权限不足"
                raise ReadError(f"{note}（HTTP {status}）", "permission")
            if status in (404, 405, 501):
                raise ReadError(f"资源不存在或不支持读取（HTTP {status}）")
            if status != 200:
                raise ReadError(f"读取失败（HTTP {status}），不跟随重定向", "")
            raw = bytearray()
            while True:
                self._budget()
                chunk = resp.read1(min(16384, MAX_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                self._bytes += len(chunk)
                raw.extend(chunk)
                if len(raw) > MAX_BYTES or self._bytes > MAX_TOTAL:
                    raise ReadError("响应数据达到读取上限", "")
            if getattr(resp, "length", None) not in (None, 0):
                raise ReadError("未读到完整的响应", "")
            data = redfish._decode(raw)
            if "@odata.id" in data and _path(data["@odata.id"], self.origin) != path.partition("?")[0]:
                raise ReadError("响应资源与请求路径不符", "")
            return data
        finally:
            resp.close()

    def _request(self, path):
        if self._stop:
            raise ReadError(*self._stop)
        if self._count >= MAX_REQUESTS or self._bytes >= MAX_TOTAL:
            raise ReadError("单台设备的请求数或响应总量达到上限", "")
        self._count += 1
        # Socket timeouts alone do not bound a stalled resolver or a slow HTTP header.
        replies = []

        def fetch():
            try:
                replies.append(self._read(path))
            except ReadError as exc:
                replies.append(exc)
            except ssl.SSLError:
                replies.append(ReadError("TLS 校验失败，请核对证书、CA 和地址", "prerequisite"))
            except TimeoutError:
                replies.append(ReadError("读取超时，未重试", ""))
            except (OSError, http.client.HTTPException):
                replies.append(ReadError("无法连接控制器或响应中断", ""))
            except (ValueError, RecursionError, OverflowError):
                replies.append(ReadError("响应 JSON 或资源标识无效", ""))
            finally:
                if self._auth is None:
                    self._conn.close()

        task = threading.Thread(target=fetch, daemon=True)
        task.start()
        task.join(max(0, self._end - time.monotonic()))
        if task.is_alive() or not replies:
            self._stop = ("单台设备只读查询超时或未取得响应", "")
            self.close()
            raise ReadError(*self._stop)
        reply = replies.pop()
        if isinstance(reply, ReadError):
            self._conn.close()
            if reply.reason == "permission":
                self._stop = (str(reply), reply.reason)
            raise ReadError(str(reply), reply.reason)
        return reply

    def _ref(self, ref):
        try:
            return _path(ref, self.origin)
        except ValueError:
            raise ReadError("拒绝非标准或跨域 Redfish 资源链接", "") from None

    def get(self, ref):
        if isinstance(ref, dict):
            if "@odata.id" not in ref:
                if not ref:
                    raise ReadError("缺少资源记录", "")
                return ref
            path = self._ref(ref["@odata.id"])
            if any("@" not in k and k not in ("Id", "Name", "Description") for k in ref):
                return ref
        else:
            path = self._ref(ref)
        return self._request(path)

    def _next(self, link, base):
        try:
            if not base or not isinstance(link, str) or len(link) > 1024:
                raise ValueError
            uri, _, query = link.partition("?")
            if uri and _path(uri, self.origin) != base:
                raise ValueError
            # Reuse the cursor-only validator after our own resource check.
            return redfish._next_page("?" + query, self.origin, None, base)
        except ValueError:
            raise ReadError("分页链接无效或指向其他资源", "") from None

    def members(self, ref):
        """Return a complete collection or raise with the independently readable items."""
        records, ids, pages = [], set(), set()
        count, gap, seen = None, None, 0
        page = {"Members": ref} if isinstance(ref, list) else self.get(ref)
        addr = ref if isinstance(ref, str) else page.get("@odata.id")
        if addr is None and isinstance(ref, dict):
            addr = ref.get("@odata.id")
        base = self._ref(addr) if addr is not None else None
        try:
            while True:
                entries = page.get("Members")
                if not isinstance(entries, list):
                    raise ReadError("控制器未返回 Members 设备清单", "")
                if "Members@odata.count" in page:
                    total = page["Members@odata.count"]
                    if type(total) is not int or total < 0 or count not in (None, total):
                        gap = ReadError("分页声明总数无效或发生变化", "")
                    else:
                        count = total
                for item in entries:
                    if seen >= MAX_MEMBERS:
                        raise ReadError("设备数量超出单个集合的枚举上限", "")
                    seen += 1
                    try:
                        uri = item.get("@odata.id") if isinstance(item, dict) else item
                        if uri is not None:
                            path = self._ref(uri)
                            if base and path.rpartition("/")[0] != base:
                                raise ReadError("资源链接不属于当前设备清单", "")
                            if path in ids:
                                gap = ReadError("设备资源链接重复", "")
                                # An expanded duplicate can contain an alarm. Retain it as
                                # incomplete evidence, but never fetch the same URI again.
                                if not isinstance(item, dict) or not ("Status" in item or "PowerState" in item):
                                    raise gap
                            ids.add(path)
                        data = self.get(item)
                        ident = data.get("Id", data.get("MemberId"))
                        if base and type(ident) in (str, int):
                            key = ("member", str(ident))
                            if key in ids:
                                gap = ReadError("设备清单内的标识重复", "")
                                if not ("Status" in data or "PowerState" in data):
                                    raise gap
                            ids.add(key)
                        records.append(data)
                    except ReadError as exc:
                        if self._stop:
                            raise
                        if not gap or not exc.reason:
                            gap = exc
                link = page.get("Members@odata.nextLink", page.get("@odata.nextLink"))
                if link is None:
                    break
                path = self._next(link, base)
                if not entries or path in pages or len(pages) >= MAX_PAGES - 1 or seen >= MAX_MEMBERS:
                    raise ReadError("分页重复、无新记录或达到枚举上限", "")
                pages.add(path)
                page = self._request(path)
            if gap:
                raise gap
            if count is not None and count != len(records):
                raise ReadError("设备清单数目与声明总数不符", "")
        except ReadError as exc:
            raise ReadError(str(exc), exc.reason, records) from None
        return records
