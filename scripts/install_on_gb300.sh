#!/usr/bin/env bash
# 在各计算托盘上使用经 T01 校验的离线包。plan 不安装，install 需现场授权。
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
exec /usr/bin/python3 -I -B - "$@" <<'PYTHON'
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

PYVERBS = "python3-pyverbs"
PYTHON_LIB = "libpython3.12t64"
TOOLS = {
    "pciutils": ("lspci",), "dmidecode": ("dmidecode",), "nvme-cli": ("nvme",),
    "ipmitool": ("ipmitool",), "iproute2": ("ip", "rdma", "devlink"),
    "ethtool": ("ethtool",), "iputils-ping": ("ping",),
    "util-linux": ("lscpu", "lsblk", "findmnt", "dmesg"), "libnccl2": (), PYVERBS: (),
}
# 仅把允许补装的依赖放入候选索引。系统基础包、驱动等不会成为候选。
AUX = set("""pci.ids libpci3 libkmod2 libnvme1t64 libjson-c5 uuid-runtime
    freeipmi-common libfreeipmi17 libreadline8t64 readline-common libbpf1
    libdb5.3t64 libelf1t64 libmnl0 libxtables12 libcap2-bin libidn2-0
    libunistring5 libkeyutils1 libgcrypt20 libgpg-error0 libstdc++6 libssl3t64""".split())
ENV = dict(PATH="/usr/sbin:/usr/bin:/sbin:/bin", LC_ALL="C", DEBIAN_FRONTEND="noninteractive")


def command(*argv, env=ENV):
    run = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         env=env, text=True, errors="replace")
    if argv[0] == "apt-get" and (run.returncode or argv[1] == "-y"):
        print(run.stdout, file=sys.stderr, end="")
    if run.returncode:
        raise ValueError(f"{argv[0]} {argv[1]} 执行失败，请核对软件包、依赖和系统状态")
    return run.stdout


def check_platform():
    info = Path("/etc/os-release").read_text()
    if (not re.search(r'(?m)^ID="?ubuntu"?$', info) or not re.search(r'(?m)^VERSION_ID="?24\.04"?$', info)
            or command("dpkg", "--print-architecture").strip() != "arm64"
            or os.sysconf("SC_PAGE_SIZE") != 65536):
        raise ValueError("仅支持 Ubuntu 24.04 ARM64、64 KiB 内核页")


def pyverbs_ready():
    # 只导入模块，不打开 RDMA 设备。单独进程隔离加载错误和超时。
    probe = "from pyverbs import device, pd, cq, mr, qp, addr, wr, enums, pyverbs_error; print('ready')"
    # 预演与功能验证使用同一登录环境。提权后只启动系统 Python，仍受预演清单约束。
    privileged = os.geteuid() == 0
    executable = sys.executable if privileged else (shutil.which("python3") or sys.executable)
    try:
        value = subprocess.check_output([executable, "-I", "-B", "-c", probe],
                                        env=ENV if privileged else None, stderr=subprocess.DEVNULL, timeout=2, text=True)
        return value.strip() == "ready"
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False


def inventory():
    if command("dpkg", "--audit").strip():
        raise ValueError("系统存在未完成的软件包操作，请先核对 dpkg --audit 的输出")
    installed = set()
    for row in command("dpkg-query", "-W", "-f=${Package} ${Architecture} ${db:Status-Status}\\n").splitlines():
        name, arch, state = row.split()
        if state == "installed" and arch in ("arm64", "all"):
            installed.add(name)
    # 保留已有的同名程序和系统可见的 NCCL。
    available = set()
    for name, programs in TOOLS.items():
        absent = [program for program in programs if not shutil.which(program)]
        if len(absent) < len(programs):
            available.add(name)
        if absent and (name in installed or name in available):
            print(f"保留现场 {name}，未找到 {'、'.join(absent)}，请核对命令路径和权限", file=sys.stderr)
    paths = ["/usr/lib/aarch64-linux-gnu", "/usr/local/lib"]
    if os.geteuid():
        paths.extend(d for d in os.environ.get("LD_LIBRARY_PATH", "").split(":") if os.path.isabs(d))
    if (re.search(r"(?m)^\s*libnccl\.so\.2\s", command("ldconfig", "-p"))
            or any(os.path.isfile(os.path.join(d, "libnccl.so.2")) for d in paths)):
        available.add("libnccl2")
    if pyverbs_ready():
        available.add(PYVERBS)
    elif PYVERBS in installed:
        print("跳过 python3-pyverbs，已有软件包但无法导入，保留原版本。请核对 Python 和 RDMA 驱动。", file=sys.stderr)
    return installed | available


def index_packages(work, existing):
    entries = Path("SHA256SUMS")
    source = Path("apt_arm64")
    if entries.is_symlink() or source.is_symlink() or not entries.is_file() or not source.is_dir():
        raise ValueError("找不到有效的校验清单或 apt_arm64 目录")
    names, available, records = set(), set(), []
    for line in entries.read_text().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  (apt_arm64/([a-z0-9][a-z0-9+.-]*)_"
                             r"[A-Za-z0-9.+~-]+_(arm64|all)\.deb)", line)
        if not match:
            raise ValueError("软件包清单格式或架构不符")
        digest, relative, name, arch = match.groups()
        path = Path(relative)
        if name in names or path.is_symlink() or not path.is_file():
            raise ValueError(f"{name} 重复、缺失或为符号链接")
        names.add(name)
        # 在安装进程自己的临时目录内计算校验值和建立索引。
        candidate = name not in existing and (name in TOOLS or name in AUX
                                               or (name == PYTHON_LIB and PYVERBS not in existing))
        target = work / path.name if candidate else path
        if candidate:
            shutil.copyfile(path, target)
        checksum = hashlib.sha256()
        with target.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
        if checksum.hexdigest() != digest:
            raise ValueError(f"{name} 的 SHA256 校验失败")
        if not candidate:
            continue
        fields = command("dpkg-deb", "--field", str(target)).rstrip()
        if (re.findall(r"(?m)^Package: (.+)$", fields) != [name]
                or re.findall(r"(?m)^Architecture: (.+)$", fields) != [arch]
                or re.search(r"(?mi)^(Filename|SHA256|Size):|^Essential: yes|\n\n", fields)):
            raise ValueError(f"{name} 软件包名称、架构或控制字段不合要求")
        records.append(f"{fields}\nFilename: ./{path.name}\nSize: {target.stat().st_size}\nSHA256: {digest}\n\n")
        available.add(name)
    if set(TOOLS) - existing - available:
        raise ValueError("离线包缺少指定工具")
    (work / "Packages").write_text("".join(records))
    return available


def isolated_apt(work):
    for name in ("lists/partial", "archives/partial", "empty"):
        (work / name).mkdir(parents=True)
    (work / "sources.list").write_text(f"deb [trusted=yes arch=arm64] {work.as_uri()} ./\n")
    config = work / "apt.conf"
    config.write_text(f'''Dir::Etc::Parts "{work}/empty";
Dir::Etc::Main "-";
Dir::Etc::sourcelist "{work}/sources.list";
Dir::Etc::sourceparts "-";
Dir::Etc::preferences "-";
Dir::Etc::preferencesparts "{work}/empty";
Dir::State::lists "{work}/lists/";
Dir::Cache::archives "{work}/archives/";
Dir::Cache::pkgcache "";
Dir::Cache::srcpkgcache "";
Dir::Log "{work}";
APT::Architecture "arm64";
APT::Architectures {{ "arm64"; }};
Acquire::Languages "none";
Acquire::Retries "0";
''')
    return dict(ENV, APT_CONFIG=str(config))


def simulate(missing, available, env, approved):
    if PYVERBS not in missing:
        available = available - {PYVERBS, PYTHON_LIB}
    args = ["--no-remove", "--no-upgrade", "--no-install-recommends", "install", *sorted(missing)]
    plan = command("apt-get", "-s", *args, env=env)
    add = set()
    for line in plan.splitlines():
        if line.startswith(("Remv ", "Purg ", "Inst ", "Conf ")):
            action, package, rest = line.split(maxsplit=2)
            name = package.removesuffix(":arm64")
            if (action not in ("Inst", "Conf") or name not in available
                    or not rest.startswith("(") or (action == "Conf" and name not in add)):
                raise ValueError("计划会变更已有软件或涉及非清单包，取消安装")
            add.add(name)
    if not missing <= add:
        raise ValueError("模拟结果不含全部缺失项，取消安装")
    if approved is not None and not add <= approved:
        raise ValueError("实际安装范围超过预演结果，请核对安装环境和软件版本")
    return args, add


def apply_plan(mode, missing, available, env, approved=None):
    command("apt-get", "update", "--error-on=any", env=env)
    try:
        if PYVERBS in missing and approved is not None and PYVERBS not in approved:
            raise ValueError("该项未列入预演范围")
        args, add = simulate(missing, available, env, approved)
    except ValueError as exc:
        if PYVERBS not in missing:
            raise
        # 兼容已有 DOCA/OFED 环境。不能为 pyverbs 更换已装软件或补装驱动。
        print(f"跳过 python3-pyverbs，{exc}。请核对系统 Python、libibverbs 和 librdmacm 版本。", file=sys.stderr)
        remaining = missing - {PYVERBS}
        if not remaining:
            print("本次无可补装软件")
            return
        args, add = simulate(remaining, available, env, approved)
    print("待补装", *sorted(add), flush=True)
    if mode == "install":
        command("apt-get", "-y", *args, env=env)
        if add - inventory():
            raise ValueError("安装后未确认全部软件包，请查部署日志")
        print("离线补装完成")


def main(args):
    if args not in (["plan"], ["install"]):
        raise ValueError("用法为 bash install_on_gb300.sh plan 或 install")
    mode = args[0]
    if mode == "install" and os.geteuid():
        raise PermissionError("离线补装需要 sudo -n 安装权限")
    check_platform()
    existing = inventory()
    missing = set(TOOLS) - existing
    if not missing:
        print("已具备所需工具，无需安装")
        return
    approved = None
    previous = Path("plan.log")
    if mode == "install":
        if previous.is_symlink() or not previous.is_file() or previous.stat().st_size > 1024 * 1024:
            raise ValueError("预演记录无效")
        packages = re.findall(r"(?m)^待补装 (.+)$", previous.read_text())
        if len(packages) != 1:
            raise ValueError("无法从预演记录确认安装范围")
        approved = set(packages[0].split())
        # 提权后的环境可能看不到登录账号的 NCCL、Pyverbs 或厂商工具。
        # 保留普通账号预演时可用的工具，新增依赖仍须通过 simulate 核对。
        for name in sorted(missing - approved):
            print(f"保留预演环境中的 {name}，请用原账号复查")
        existing.update(missing - approved)
        missing.intersection_update(approved)
        if not missing:
            print("本次无可补装软件")
            return
    with TemporaryDirectory(prefix="gb300-debs-", dir="/var/tmp") as folder:
        work = Path(folder)
        available = index_packages(work, existing)
        apply_plan(mode, missing, available, isolated_apt(work), approved)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except PermissionError as exc:
        print("权限不足，跳过离线补装。", exc, file=sys.stderr)
        sys.exit(77)
    except (OSError, ValueError) as exc:
        print("离线部署未完成。", exc, file=sys.stderr)
        sys.exit(1)
PYTHON
