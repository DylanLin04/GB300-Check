"""Synthetic host snapshots. No system probes are invoked."""
from pathlib import Path
import unittest
from unittest.mock import patch

from gb300 import extras as host


class Context:
    def __init__(self):
        self.commands = {}
        self.files = {}
        self.records = {}
        self.calls = {}

    def read(self, path):
        return self.files.get(path, "")

    def cmd(self, key, argv, seconds=4):
        if key in self.calls or seconds > 6:
            raise AssertionError(key)
        self.calls[key] = argv
        return self.commands.get(key, (127, ""))

    def add(self, section, device, status, summary, details=None, evidence=None):
        self.records[(section, device)] = status, details

    def state(self, section, device):
        return self.records[(section, device)][0]


def fixture():
    ctx = Context()
    text = ("Architecture: aarch64\nModel name: Neoverse-V2\nSocket(s): 2\nCPU(s): 144\n"
            "Core(s) per socket: 72\nThread(s) per core: 1\n")
    rows = [f"{g},{g%72},{g//72},{g//72},Y" for g in range(144)]
    ctx.commands.update(host_lscpu=(0, text), host_cores=(0, "\n".join(rows)))
    ctx.files["/proc/meminfo"] = f"MemTotal: {900*2**20} kB"
    for n in (0, 1):
        ctx.files[f"/sys/devices/system/node/node{n}/meminfo"] = f"Node {n} MemTotal: {450*2**20} kB"
    return ctx


class HostChecks(unittest.TestCase):
    def test_every_cpu_and_each_numa(self):
        ctx = fixture()
        host._record_cpu(ctx)
        self.assertTrue(all(v[0] == "PASS" for v in ctx.records.values()))
        self.assertEqual(ctx.records["cpu", "CPU1"][1]["cpu_ids"], list(range(72, 144)))
        self.assertEqual(ctx.records["memory", "NUMA1"][1]["memory_gib"], 450)
        for change in ("143,71,1,1,N", "0,71,1,1,Y", "143,70,1,1,Y", "", "143,,1,1,Y"):
            ctx = fixture()
            ctx.commands["host_cores"] = (0, ctx.commands["host_cores"][1].replace("143,71,1,1,Y", change))
            host._record_cpu(ctx)
            self.assertNotEqual(ctx.state("cpu", "online"), "PASS")

    def test_read_failures_and_incomplete_memory(self):
        ctx = fixture()
        ctx.files["/proc/meminfo"] = f"MemTotal: {839*2**20} kB"
        ctx.files.pop("/sys/devices/system/node/node1/meminfo")
        ctx.commands["host_lscpu"] = (1, ctx.commands["host_lscpu"][1])
        host._record_cpu(ctx)
        self.assertEqual(ctx.state("cpu", "Grace"), "UNKNOWN")
        self.assertEqual(ctx.state("memory", "RAM"), "FAIL")
        self.assertEqual(ctx.state("memory", "NUMA1"), "UNKNOWN")

    def test_dmi_inventory(self):
        ctx = Context()
        ctx.commands["host_dmi"] = (0, """Handle 0x0020, DMI type 2, 100 bytes
Base Board Information
        Product Name: Board-A
        Version: 1001
        Serial Number: Board-0002
Handle 0x0025, DMI type 17, 100 bytes
Memory Device
        Size: 480 GB
        Locator: C0
        Serial Number: S-001
        Part Number: Mem-A
        Type: LPDDR5
Handle 0x0028, DMI type 17, 100 bytes
Memory Device
        Size: No Module Installed
Handle 0x0009, DMI type 4, 60 bytes
Processor Information
        Socket Designation: SoC1
        Version: Grace
        Status: Populated, Disabled
""")
        ctx.files["/sys/class/dmi/id/product_name"] = "Tray"
        ctx.files["/sys/class/dmi/id/product_serial"] = "Unknown"
        ctx.files["/sys/class/dmi/id/bios_version"] = "v1"
        host._dmi(ctx)
        self.assertEqual(ctx.records["host", "DMI-0x0020"][1]["serial"], "Board-0002")
        self.assertEqual(ctx.records["memory", "DMI-0x0025"][1]["model"], "Mem-A")
        self.assertNotIn(("memory", "DMI-0x0028"), ctx.records)
        self.assertEqual(ctx.state("cpu", "DMI-0x0009"), "FAIL")
        self.assertEqual(ctx.state("host", "system"), "UNKNOWN")

    def test_bmc_sdr_and_sel(self):
        for code, expected in (("cr", "FAIL"), ("ns", "UNKNOWN"), ("ok", "PASS")):
            ctx = Context()
            ctx.commands["host_sdr"] = (0, "CPU0 | 11 | ok | 4.1 | 46 degrees C\n"
                                           f"CPU1 | 12 | {code} | 4.2 | 55 degrees C")
            ctx.commands["host_sel"] = (0, " 1 | CPU | thermal trip | Asserted")
            ctx.commands["host_fru"] = (0, "FRU Device Description : Board0\n Board Product : Board-1\n Board Serial : SN-3")
            host._bmc(ctx)
            self.assertEqual(ctx.state("bmc", "SDR"), expected)
            self.assertEqual(ctx.state("bmc", "SEL"), "WARN")
            self.assertEqual(ctx.records["bmc", "FRU"][1]["devices"][0]["serial"], "SN-3")
            self.assertEqual(ctx.state("bmc", "controller"), "UNKNOWN")

    def test_edac_thermal_and_pci(self):
        ctx = Context()
        ctx.files.update({"/test/mc0/ue_count": "4", "/test/mc0/ce_count": "0",
                          "/test/t0/type": "soc_thermal", "/test/t0/temp": "98000"})
        with patch.object(host, "_sysfs", side_effect=[[Path("/test/mc0")], [Path("/test/t0")], []]):
            host._memory_health(ctx)
        self.assertEqual(ctx.state("memory", "mc0"), "FAIL")
        self.assertEqual(ctx.state("cpu", "temperature"), "FAIL")
        for count, expected in (("", "UNKNOWN"), ("0", "PASS"), ("2", "FAIL")):
            ctx = Context()
            ctx.commands["host_pci"] = (0, "0000:09:00.0 Ethernet controller [0200]: Example")
            base = "/sys/bus/pci/devices/0000:09:00.0/aer_dev_"
            ctx.files[base + "correctable"] = "TOTAL_ERR_COR 0"
            ctx.files[base + "nonfatal"] = "TOTAL_ERR_NONFATAL 0"
            ctx.files[base + "fatal"] = "DLP 0\nTOTAL_ERR_FATAL " + count
            host._pci(ctx)
            self.assertEqual(ctx.state("pci", "PCIe-AER"), expected)

    def test_pcie_zero_width_requires_a_real_link_capability(self):
        addr = "0000:09:00.0"
        base = f"/sys/bus/pci/devices/{addr}/"
        for width, kind, fatal, expected in (
            ("255", "0200", 0, "PASS"),   # Unknown link capability, clean AER.
            ("255", "0200", 1, "FAIL"),   # Still surface real AER failures.
            ("16", "0200", 0, "FAIL"),    # Physical endpoint with a down link.
            ("16", "0604", 0, "PASS"),    # A bridge may have an empty slot.
        ):
            with self.subTest(max_link_width=width, kind=kind, fatal=fatal):
                ctx = Context()
                ctx.commands["host_pci"] = (0, f"{addr} Device [{kind}]: Example")
                ctx.files.update({
                    base + "current_link_width": "0",
                    base + "max_link_width": width,
                    base + "aer_dev_correctable": "TOTAL_ERR_COR 0",
                    base + "aer_dev_nonfatal": "TOTAL_ERR_NONFATAL 0",
                    base + "aer_dev_fatal": f"TOTAL_ERR_FATAL {fatal}",
                })
                host._pci(ctx)
                state, details = ctx.records["pci", "PCIe-AER"]
                self.assertEqual(state, expected)
                self.assertEqual(details["faults"], [addr] if expected == "FAIL" else [])
                self.assertEqual(details["idle_bridge_ports"], [addr] if kind == "0604" else [])

    def test_package_list_and_os(self):
        ctx = Context()
        ctx.commands.update(host_kernel=(0, "6.8-test"), host_page=(0, "65536"),
                            host_packages=(1, "libnccl2\t2.30\tinstalled\nother\t1.0\tconfig-files"))
        ctx.files["/etc/os-release"] = 'ID=ubuntu\nVERSION_ID="24.04"\nPRETTY_NAME="Ubuntu 24.04"'
        host._software(ctx)
        self.assertEqual(ctx.state("software", "OS"), "PASS")
        self.assertEqual(ctx.records["software", "packages"][1]["packages"], {"libnccl2": "2.30"})

    def test_absence_does_not_pass_and_no_active_commands(self):
        ctx = Context()
        with patch.object(host, "_sysfs", return_value=[]):
            host.collect(ctx)
        self.assertNotIn("PASS", [v[0] for v in ctx.records.values()])
        self.assertTrue(all(key.startswith("host_") for key in ctx.calls))
        self.assertEqual({a[0] for a in ctx.calls.values()},
                         {"lscpu", "ipmitool", "lspci", "getconf", "uname", "dpkg-query", "systemctl",
                          "dmidecode", "nvcc", "ofed_info"})
