"""GB300 NVL72 hardware configuration and module directory names."""
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SPECS_JSON_PATH = REPO_ROOT / "configs" / "gb300_theoretical_specs.json"

# Module IDs are shared by the command line, scripts and report directories.
MODULE_META = {
    "00_env": dict(dir_prefix="00_env_inventory", title="软硬件清点与版本记录", focus="设备身份、软件及版本"),
    "01_gpu": dict(dir_prefix="01_gpu_compute_hbm", title="GPU 与 HBM", focus="逐卡状态与单次矩阵校验"),
    "02_comm_nvlink": dict(dir_prefix="02_nvlink_collective", title="NVLink 与集合通信", focus="NVSwitch、ASIC、NVLink、Fabric、IMEX、NCCL 和跨托盘 GPU 传输"),
    "03_power": dict(dir_prefix="03_power_telemetry", title="供电与传感器", focus="传感器、BMC 事件、整流模块、输入功率和双路供电"),
    "05_cpu": dict(dir_prefix="05_cpu_compute", title="Grace CPU", focus="处理器型号、核数与逐核校验"),
    "06_memory": dict(dir_prefix="06_memory_check", title="LPDDR5X 主存", focus="主存容量、EDAC、NUMA 单页校验"),
    "07_storage": dict(dir_prefix="07_nvme_storage", title="NVMe 存储", focus="盘位、SMART 与单次只读"),
    "08_network": dict(dir_prefix="08_external_network_rdma", title="CX-8 与 BF3 外部网络", focus="OOB 交换机、BF3 内部状态、端口链路、IP 通断与 RDMA 传输"),
}


def load_specs():
    return json.loads(SPECS_JSON_PATH.read_text(encoding="utf-8"))


def module_dir_prefix(module):
    return MODULE_META[module]["dir_prefix"]


def module_title(module):
    return MODULE_META[module]["title"]


def row_module(row):
    section, device = row["section"], row["device"]
    if section == "function":
        for prefix, key in (("GPU", "01_gpu"), ("NCCL", "02_comm_nvlink"),
                            ("cross_gpu/", "02_comm_nvlink"), ("rdma/", "08_network"),
                            ("cpu/", "05_cpu"), ("memory/", "06_memory"),
                            ("nvme/", "07_storage"), ("icmp/", "08_network")):
            if device.startswith(prefix):
                return key
    if section == "management":
        if device in ("W", "A", "B") or device.startswith(("PS", "power", "psu", "rack_w", "interlocks", "manual/redundancy")):
            return "03_power"
        if device.startswith(("NV", "nvlink")):
            return "02_comm_nvlink"
        if device.startswith(("BF", "OOB", "bf3", "oob")):
            return "08_network"
    if section == "bmc" and device in ("SDR", "SEL"):
        return "03_power"
    return {"cpu": "05_cpu", "memory": "06_memory", "disk": "07_storage",
            "network": "08_network", "gpu": "01_gpu", "fabric": "02_comm_nvlink",
            "nvlink": "02_comm_nvlink"}.get(section, "00_env")
