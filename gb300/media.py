"""Pack the offline program from a fixed release list. Never walk the working tree."""
import hashlib
import json
import re
import subprocess
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory

BUNDLE = "gb300-check-offline.tar"
PREFIX = "gb300-check/"
FILES = (
    ".gitattributes", ".gitignore", "README.md", "run_gb300.sh",
    "configs/apt_arm64.json", "scripts/install_on_gb300.sh",
    "configs/hosts.txt.example", "configs/management.txt.example", "configs/gb300_theoretical_specs.json",
    "docs/测试详细手册.md", "tools/gpu_gemm_bench.py", "tools/gpu_fabric_once.py", "tools/rdma_once.py",
    "scripts/00_run_env.sh", "scripts/01_run_gpu.sh", "scripts/02_run_comm_nvlink.sh",
    "scripts/03_run_power.sh", "scripts/05_run_cpu.sh", "scripts/06_run_memory.sh",
    "scripts/07_run_storage.sh", "scripts/08_run_network.sh", "scripts/common.sh",
    "scripts/check_env.sh", "scripts/download_offline_deps.sh",
    *(f"gb300/{name}.py" for name in (
        "__init__", "access", "cabinet", "cumulus", "readonly", "supply", "switches", "targets",
        "acceptance", "checks", "deploy", "disks", "extras", "inventory_doc",
        "media", "modules", "pairs", "pair_transport", "pair_worker", "power", "preflight", "rack", "redfish", "report_gen",
        "session", "snapshot", "specs", "worker")),
    "tests/__init__.py",
    *(f"tests/test_{name}.py" for name in (
        "cabinet", "cumulus", "readonly", "supply", "switches",
        "acceptance", "access", "evidence", "forward", "functional", "graphics", "host", "management",
        "gpu_fabric", "pairs", "pair_reporting", "rdma_once",
        "media", "install", "deploy", "modules", "peripherals", "rack", "redfish", "report", "snapshot", "tiny")),
)


# These are release files. The software list was resolved for Ubuntu 24.04
# ARM64 with an empty dpkg status, using signed Ubuntu and NVIDIA indexes.
SOURCES = {"ubuntu": "https://ports.ubuntu.com/ubuntu-ports/",
           "nvidia": "https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/sbsa/"}
LOCK = Path(__file__).resolve().parents[1] / "configs" / "apt_arm64.json"
CACHE = "offline_bundle/apt_arm64/"
SUMS = "offline_bundle/SHA256SUMS"
REQUIRED = {"pciutils", "dmidecode", "nvme-cli", "ipmitool", "iproute2", "ethtool",
            "iputils-ping", "util-linux", "libnccl2", "python3-pyverbs", "libpython3.12t64"}


def packages():
    result = {}
    seen = set()
    for item in json.loads(LOCK.read_text(encoding="utf-8")):
        origin, _, path = item["path"].partition("/")
        name, arch, version = item["name"], item["arch"], item["version"]
        if (origin not in SOURCES or arch not in ("arm64", "all") or name in seen
                or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name)
                or not re.fullmatch(r"[\w.+~/-]+", path, re.ASCII) or path.startswith("/") or ".." in path
                or Path(path).name != f"{name}_{version.split(':')[-1]}_{arch}.deb"
                or (origin == "nvidia") != (name == "libnccl2")
                or (name == "libnccl2" and (arch != "arm64" or "+cuda13." not in version))
                or not re.fullmatch("[0-9a-f]{64}", item["sha256"])
                or type(item["size"]) is not int or not 0 < item["size"] <= 300_000_000):
            raise ValueError("ARM64 软件清单无效，请核对 " + name)
        seen.add(name)
        result[CACHE + Path(path).name] = dict(item, url=SOURCES[origin] + path)
    if not REQUIRED <= seen:
        raise ValueError("ARM64 软件清单缺少 " + "、".join(sorted(REQUIRED - seen)))
    return result


def _digest(stream):
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        h.update(block)
    return h.hexdigest()


def _sha(path):
    with path.open("rb") as stream:
        return _digest(stream)


def _valid(path, item):
    return (not path.is_symlink() and path.is_file() and path.stat().st_size == item["size"]
            and _sha(path) == item["sha256"])


def _manifest(items):
    return "".join(f"{item['sha256']}  apt_arm64/{Path(name).name}\n"
                   for name, item in items.items()).encode("ascii")


def _plain(root, name):
    node = root
    for part in Path(name).parts:
        node = node / part
        if node.is_symlink():
            raise ValueError("路径包含符号链接 " + name)
    return node


def verify_tree(root):
    """Check the extracted software against this release, before sending anything."""
    root = Path(root)
    items = packages()
    cache = _plain(root, CACHE)
    sums = _plain(root, SUMS)
    if not sums.is_file() or sums.read_bytes() != _manifest(items):
        raise ValueError("离线软件清单缺失或不符，请用本版 --prepare 生成完整离线包")
    if {p.name for p in cache.glob("*.deb")} != {Path(name).name for name in items}:
        raise ValueError("apt_arm64 内的软件包不全或混有其他版本")
    for name, item in items.items():
        if not _valid(root / name, item):
            raise ValueError("软件包校验失败 " + name)
    return len(items)


def download(root):
    root = Path(root)
    items = packages()
    cache = _plain(root, CACHE)
    cache.mkdir(parents=True, exist_ok=True)
    sums = _plain(root, SUMS)
    print(f"整柜共用一份 Ubuntu 24.04 ARM64 离线软件，{len(items)} 个包，"
          f"首次下载约 {sum(p['size'] for p in items.values()) / 1e6:.0f} MB。", flush=True)
    with TemporaryDirectory(dir=cache) as temp:
        for index, (name, item) in enumerate(items.items(), 1):
            path = _plain(root, name)
            if _valid(path, item):
                continue
            print(f"[{index}/{len(items)}] 下载并校验 {path.name}", flush=True)
            partial = Path(temp) / path.name
            cmd = ["curl", "-q", "-fLSs", "--proto", "=https", "--proto-redir", "=https",
                   "--connect-timeout", "15", "--max-time", "900", "--retry", "2", "--limit-rate", "4000k",
                   "--max-filesize", str(item["size"]), "--output", str(partial), item["url"]]
            if subprocess.run(cmd).returncode or not _valid(partial, item):
                raise ValueError(f"{path.name} 下载或 SHA256 校验失败。检查网络和版本后重新执行 --prepare，已校验的包会保留")
            partial.replace(path)
        checksum = Path(temp) / "SHA256SUMS"
        checksum.write_bytes(_manifest(items))
        checksum.replace(sums)
    print("ARM64 软件包校验通过", verify_tree(root), flush=True)
    print("离线包包含主机工具、NCCL 运行库、Pyverbs 及依赖。此步骤不安装软件。")
    print("断网前，请按手册核对 18 台的系统、驱动、IMEX、网络和 SSH 权限。")
    print("准备 18 台计算托盘的 SSH 地址和独立设备管理地址，在 T01 填写 hosts.txt 和 management.txt。")


def _archive(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("离线包路径不能是符号链接")
    if path.is_dir():
        path = path / BUNDLE
    if path.is_symlink() or path.with_suffix(".tar.sha256").is_symlink() or path.suffix != ".tar":
        raise ValueError("请指定离线包目录或普通 .tar 文件")
    return path


def _checksum(path):
    return f"{_sha(path)}  {path.name}\n"


def verify(path: Path, *, source_root=None) -> Path:
    """Verify the external hash, release files and packages without extracting."""
    try:
        path = _archive(path)
        sidecar = path.with_suffix(".tar.sha256")
        if not path.is_file() or not sidecar.is_file():
            raise ValueError("缺少离线包或配套的 .tar.sha256 文件")
        items = packages()
        source_root = Path(source_root) if source_root is not None else LOCK.parent.parent
        if path.stat().st_size > sum(p["size"] for p in items.values()) + 16 * 1024 * 1024 or sidecar.stat().st_size > 512:
            raise ValueError("离线包或校验文件大小异常")
        if sidecar.read_text(encoding="utf-8") != _checksum(path):
            raise ValueError("离线包 SHA256 校验不符")
        missing = {PREFIX + name for name in (*FILES, SUMS, *items)}
        with tarfile.open(path, "r:") as archive:
            for member in archive:
                if (member.name not in missing or member.type != tarfile.REGTYPE or
                        member.linkname or member.mode & 0o7000):
                    raise ValueError("离线包包含非发布文件、重复路径或异常文件类型")
                missing.remove(member.name)
                name = member.name[len(PREFIX):]
                if name in items:
                    expected = items[name]
                    if member.size != expected["size"] or _digest(archive.extractfile(member)) != expected["sha256"]:
                        raise ValueError("归档的软件包校验失败 " + name)
                elif name in (SUMS, "configs/apt_arm64.json"):
                    expected = _manifest(items) if name == SUMS else LOCK.read_bytes()
                    if member.size != len(expected) or archive.extractfile(member).read() != expected:
                        raise ValueError("归档的软件清单校验失败 " + name)
                else:
                    source = _plain(source_root, name)
                    if (not source.is_file() or source.stat().st_size != member.size
                            or _digest(archive.extractfile(member)) != _sha(source)):
                        raise ValueError("离线包与当前程序版本不一致，请重新打包并校验 " + name)
        if missing:
            raise ValueError("离线包缺少 " + ", ".join(sorted(missing)))
        return path
    except (OSError, tarfile.TarError, UnicodeError, OverflowError) as exc:
        raise ValueError("无法校验离线包或校验文件") from exc


def prepare(root: Path, dest: Path = None) -> Path:
    """Fetch only verified ARM64 packages and pack the allowlisted release."""
    root = Path(root)
    path = _archive(dest if dest is not None else root.absolute().parent / BUNDLE)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("请指定程序根目录")
    for name in FILES:
        if not _plain(root, name).is_file():
            raise ValueError("缺少发布文件 " + name)
    download(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        with tarfile.open(staged, "x:", format=tarfile.USTAR_FORMAT) as archive:
            for name in (*FILES, SUMS, *packages()):
                source = _plain(root, name)
                member = tarfile.TarInfo(PREFIX + name)
                member.mode = 0o755 if name.endswith(".sh") else 0o644
                member.size = source.stat().st_size
                with source.open("rb") as stream:
                    archive.addfile(member, stream)
        sidecar = staged.with_suffix(".tar.sha256")
        sidecar.write_text(_checksum(staged), encoding="utf-8")
        verify(staged, source_root=root)
        staged.replace(path)
        sidecar.replace(path.with_suffix(".tar.sha256"))
    return path
