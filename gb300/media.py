"""Pack the offline program from a fixed release list. Never walk the working tree."""
import hashlib
import io
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory

BUNDLE = "gb300-check-offline.tar"
PREFIX = "gb300-check/"
FILES = (
    ".gitattributes", ".gitignore", "README.md", "run_gb300.sh",
    "configs/hosts.txt.example", "configs/site.example.json", "configs/bmc.txt.example",
    "configs/rack_devices.example.json", "configs/gb300_theoretical_specs.json",
    "docs/测试详细手册.md", "tools/gpu_gemm_bench.py",
    "scripts/00_run_env.sh", "scripts/01_run_gpu.sh", "scripts/02_run_comm_nvlink.sh",
    "scripts/03_run_power.sh", "scripts/05_run_cpu.sh", "scripts/06_run_memory.sh",
    "scripts/07_run_storage.sh", "scripts/08_run_network.sh", "scripts/common.sh",
    "scripts/check_env.sh", "scripts/download_offline_deps.sh",
    *(f"gb300/{name}.py" for name in (
        "__init__", "acceptance", "checks", "deploy", "disks", "extras", "inventory_doc",
        "media", "modules", "power", "preflight", "rack", "redfish", "report_gen",
        "session", "specs", "worker")),
    "tests/__init__.py",
    *(f"tests/test_{name}.py" for name in (
        "acceptance", "evidence", "functional", "graphics", "host", "management",
        "media", "modules", "peripherals", "rack", "redfish", "report", "tiny")),
)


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
    return f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"


def verify(path: Path) -> Path:
    """Check the sidecar and each archive member without extracting anything."""
    try:
        path = _archive(path)
        sidecar = path.with_suffix(".tar.sha256")
        if not path.is_file() or not sidecar.is_file():
            raise ValueError("缺少离线包或配套的 .tar.sha256 文件")
        if path.stat().st_size > 16 * 1024 * 1024 or sidecar.stat().st_size > 512:
            raise ValueError("离线包或校验文件大小异常")
        if sidecar.read_text(encoding="utf-8") != _checksum(path):
            raise ValueError("离线包 SHA256 校验不符")
        missing = {PREFIX + name for name in FILES}
        with tarfile.open(path, "r:") as archive:
            for member in archive:
                if (member.name not in missing or member.type != tarfile.REGTYPE or
                        member.linkname or member.mode & 0o7000):
                    raise ValueError("离线包包含非发布文件、重复路径或异常文件类型")
                missing.remove(member.name)
        if missing:
            raise ValueError("离线包缺少 " + ", ".join(sorted(missing)))
        return path
    except (OSError, tarfile.TarError, UnicodeError, OverflowError) as exc:
        raise ValueError("无法校验离线包或校验文件") from exc


def prepare(root: Path, dest: Path = None) -> Path:
    """Build reproducible media without accounts, host metadata or runtime files."""
    root = Path(root)
    path = _archive(dest if dest is not None else root.absolute().parent / BUNDLE)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("请指定程序根目录")
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        with tarfile.open(staged, "x:", format=tarfile.USTAR_FORMAT) as archive:
            for name in FILES:
                source = root / name
                if source.parent.is_symlink() or source.is_symlink() or not source.is_file():
                    raise ValueError("缺少发布文件或存在符号链接 " + name)
                data = source.read_bytes()
                member = tarfile.TarInfo(PREFIX + name)
                member.mode = 0o755 if name.endswith(".sh") else 0o644
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        sidecar = staged.with_suffix(".tar.sha256")
        sidecar.write_text(_checksum(staged), encoding="utf-8")
        verify(staged)
        staged.replace(path)
        sidecar.replace(path.with_suffix(".tar.sha256"))
    return path
