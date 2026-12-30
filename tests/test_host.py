"""Synthetic host snapshots. No system probes are invoked."""
import errno
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from gb300 import extras as host
from gb300 import preflight, worker


class Context:
    def __init__(self):
        self.commands = {}
        self.files = {}
        self.records = {}
        self.calls = {}

    def read(self, path):
        return self.files.get(path, "")

    def cmd(self, key, argv, seconds=4):
        if key in self.calls or (seconds != 35 if key == "host_sdr" else seconds > 6):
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
        self.assertEqual(ctx.records["host", "system"][1]["product_serial"], "Unknown")
        self.assertEqual(ctx.records["host", "system"][1]["serial"], "")

    def test_partial_sdr_does_not_hide_hot_processor(self):
        rack = worker.Context("rack", "", [])
        rack.add("rack", "T01", "PASS", "ok")
        for name in ("托盘启动标识", "计算托盘序列号"):
            rack.add("rack", name, "PASS", "ok", {"duplicates": []})
        for temp, expected, blocked in ((48, "UNKNOWN", False), (75, "UNKNOWN", True), (96, "FAIL", True)):
            with self.subTest(temp=temp):
                ctx = worker.Context("T01", "host", [])
                ctx.add("host", "boot_id", "PASS", "ok", {"boot": "id-01"})
                ctx.add("cpu", "temperature", "PASS", "ok", {"temperature_c": 45})
                raw = f"CPU0 Temp | 10h | ok | 3.1 | {temp} degrees C\nGPU | 11h | ns | 3.2 | No Reading"
                with patch.object(ctx, "cmd", return_value=(0, raw)):
                    host._sdr(ctx)
                self.assertEqual(ctx.rows[-1]["status"], expected)
                self.assertEqual(bool(preflight.tray_reason(rack, ctx.finish())), blocked)

    def test_sdr_checks_gpu_and_hbm_without_confusing_board_channels(self):
        rack = worker.Context("rack", "", [])
        rack.add("rack", "T01", "PASS", "ok")
        for name in ("托盘启动标识", "计算托盘序列号"):
            rack.add("rack", name, "PASS", "ok", {"duplicates": []})
        for key, state, temp, kind, expected, blocked in (
            ("GPU0 Temp", "ok", 98, "gpu", "FAIL", True),
            ("GPU_1_DIE_TEMP", "ok", 65, "gpu", "PASS", True),
            ("GPU1 Temp", "ns", 75, "gpu", "UNKNOWN", True),
            ("GPU1_HBM0_TEMP", "ok", 75, "hbm", "PASS", True),
            ("HBM0 Temp", "ok", 95, "hbm", "FAIL", True),
            ("GPU0 HBM Temp", "ok", 74, "hbm", "PASS", False),
            ("GPU1 Temp", "ok", 64, "gpu", "PASS", False),
            ("GPU0 Temp", "ok", 0, None, "UNKNOWN", False),
            ("GPU1 VRM Temp", "ok", 100, None, "PASS", False),
            ("GPU1 Margin", "ok", 100, None, "PASS", False),
            ("HBM0 Temp Limit", "ok", 100, None, "PASS", False),
        ):
            with self.subTest(key=key, state=state, temp=temp):
                ctx = worker.Context("T01", "host", [])
                ctx.add("host", "boot_id", "PASS", "ok", {"boot": "id-01"})
                ctx.add("cpu", "temperature", "PASS", "ok", {"temperature_c": 45})
                ctx.add("gpu", "GPU0", "PASS", "ok", {"temperature_c": 44, "hbm_temperature_c": 45})
                raw = f"CPU0 Temp | 10h | ok | 3.1 | 48 degrees C\n{key} | 11h | {state} | 3.2 | {temp} degrees C"
                with patch.object(ctx, "cmd", return_value=(0, raw)):
                    readings = host._sdr(ctx)
                sdr = ctx.rows[-1]
                self.assertEqual(sdr["status"], expected)
                self.assertEqual(sdr["details"]["max_cpu_temperature_c"], 48)
                self.assertEqual(sdr["details"]["max_gpu_temperature_c"], temp if kind == "gpu" else None)
                self.assertEqual(sdr["details"]["max_hbm_temperature_c"], temp if kind == "hbm" else None)
                self.assertEqual(readings, {"SDR 10h CPU0 Temp": 48} if expected == "PASS" else {})
                self.assertEqual(bool(preflight.tray_reason(rack, ctx.finish())), blocked)

    def test_sel_distinguishes_alarm_presence_and_partial_reads(self):
        for event, error, expected, count in (
            ("Power Supply AC lost | Asserted", "", "WARN", 1),
            ("Power Supply AC lost | Deasserted", "", "PASS", 0),
            ("Presence detected | Asserted", "", "PASS", 0),
            ("Presence detected, No failure detected | Asserted", "", "PASS", 0),
            ("Upper Critical going high | Asserted", "", "WARN", 1),
            ("Uncorrectable ECC | Asserted", "", "WARN", 1),
            ("Presence detected | Asserted", "Get SEL Entry command failed", "UNKNOWN", 0),
            ("Power Supply AC lost | Asserted", "Get SEL Entry command failed", "UNKNOWN", 1),
            ("Presence detected | Asserted\nFailed to read next entry", "", "UNKNOWN", 0),
        ):
            with self.subTest(event=event, error=error):
                ctx = Context()
                ctx.raw = {"host_sel": {"stderr": error}}
                ctx.commands["host_sel"] = (0, "1 | 01/01/2026 | 10:00:00 | Power Supply #0x32 | " + event)
                host._bmc(ctx)
                state, details = ctx.records["bmc", "SEL"]
                self.assertEqual(state, expected)
                self.assertEqual(len(details["flagged"]), count)
                self.assertEqual(details["read_error"], expected == "UNKNOWN")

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

    def test_sdr_handles_normal_presence_and_unused_channels(self):
        ctx = Context()
        ctx.commands["host_sdr"] = (0, """CPU0 Temp | 10h | ok | 3.1 | 46 degrees C
PSU1 Status | 11h | ok | 10.1 | Presence detected
Disk Present | 12h | ok | 26.2 | Device Inserted/Presence Detected
PSU2 | 13h | ok | 10.2 | Presence detected, No Failure detected
Watchdog | 14h | ns | 7.1 | Event-Only
DIMM A3 | 15h | ns | 8.1 | Disabled
Spare | 16h | ns | 8.2 | No Reading
Empty Slot | 17h | ok | 8.3 | """)
        self.assertEqual(host._sdr(ctx), {"SDR 10h CPU0 Temp": 46})
        state, details = ctx.records["bmc", "SDR"]
        self.assertEqual(state, "PASS")
        self.assertEqual(details["valid"], 4)
        self.assertEqual(details["measured"], 1)
        self.assertEqual(details["inactive"], ["Watchdog", "DIMM A3", "Spare", "Empty Slot"])
        self.assertEqual(len(details["sensors"]), 8)

    def test_discrete_presence_is_neither_an_alarm_nor_a_measurement(self):
        rows = """PSU1 | 12h | ok | 10.1 | Presence detected
Disk 1 | 13h | ok | 26.1 | Device Inserted/Presence detected
DIMM A1 | 14h | ok | 8.1 | Entity Present
DIMM A2 | 15h | ns | 8.2 | No reading
DIMM A3 | 16h | ns | 8.3 | Disabled
DIMM A4 | 17h | ns | 8.4 |
Bay 2 | 18h | ok | 26.2 | Entity Absent
CPU Event | 19h | ns | 3.1 | Event-Only"""
        for value in ("", "0 RPM", "32 degrees C", "12.1 Volts", "5 Amps", "500 Watts", "1800 RPM"):
            with self.subTest(value=value):
                ctx = Context()
                ctx.commands["host_sdr"] = (0, rows + (f"\nReading | 20h | ok | 1.1 | {value}" if value else ""))
                host._sdr(ctx)
                state, details = ctx.records["bmc", "SDR"]
                measured = value not in ("", "0 RPM")
                self.assertEqual(state, "PASS" if measured else "UNKNOWN")
                self.assertEqual(details["measured"], int(measured))
                self.assertEqual(len(details["inactive"]), 5)
                self.assertEqual(details["alarms"], [])
                self.assertEqual(details["unknown"], [])

    def test_sdr_named_alarm_requires_assertion(self):
        normal = "CPU1 | 10h | ok | 3.2 | 55 degrees C\n"
        for key, value, expected in (
            ("CPU Therm Trip", "State Asserted", "FAIL"), ("PSU1 Fault", "Assertion of state", "FAIL"),
            ("GPU1 ALERT", "Asserted", "FAIL"), ("CPU0_PROCHOT", "State Asserted", "FAIL"),
            ("PSU1 Fault", "State Deasserted", "PASS"), ("CPU Therm Trip", "Not Asserted", "PASS"),
            ("GPU1 ALERT", "Deassertion of state", "PASS"), ("PSU1 Fault", "No fault detected", "PASS"),
            ("CPU0", "No critical errors detected", "PASS"),
            ("Disk Present", "State Asserted", "PASS"), ("PSU1", "Device Absent", "UNKNOWN"),
            ("CPU0 Temp", "0 degrees C", "UNKNOWN"), ("Grace0 Temp", "-1 C", "UNKNOWN"),
        ):
            with self.subTest(key=key, value=value):
                ctx = Context()
                ctx.commands["host_sdr"] = (0, normal + f"{key} | 11h | ok | 3.1 | {value}")
                host._sdr(ctx)
                self.assertEqual(ctx.state("bmc", "SDR"), expected)

    def test_ipmitool_diagnostics_and_empty_log_notice(self):
        for rc, message, expected in (
            (0, b"SEL has no entries\n", "PASS"), (0, b"SEL has no entries.\n", "PASS"),
            (0, b"", "UNKNOWN"), (0, b"Error\nSEL has no entries\n", "UNKNOWN"),
            (1, b"SEL has no entries\n", "UNKNOWN"),
        ):
            with self.subTest(rc=rc, message=message):
                def run(argv, rc=rc, message=message, **kwargs):
                    if argv[1] == "sel":
                        return subprocess.CompletedProcess(argv, rc, b"", message)
                    if argv[1] == "sdr":
                        return subprocess.CompletedProcess(argv, 0, b"CPU0 Temp | 10h | ok | 3.1 | 46 degrees C",
                                                           b"Get Sensor Reading command failed\n")
                    return subprocess.CompletedProcess(argv, 127, b"", b"")
                ctx = worker.Context("T01", "node01", [])
                with patch.object(worker.subprocess, "run", side_effect=run):
                    self.assertEqual(host._bmc(ctx), {})
                rows = {r["device"]: r for r in ctx.rows}
                self.assertEqual(rows["SEL"]["status"], expected)
                self.assertEqual(rows["SDR"]["status"], "UNKNOWN")
                self.assertTrue(rows["SDR"]["details"]["read_error"])

    def test_only_full_sdr_gets_extended_command_timeout(self):
        ctx = worker.Context("T01", "node01", [])
        raw = b"CPU0 | 11h | ok | 3.1 | 46 degrees C"
        with patch.object(worker.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, raw, b"")) as run:
            host._sdr(ctx)
            self.assertEqual(run.call_args.kwargs["timeout"], 35)
            ctx.cmd("host_sel", ["ipmitool", "sel", "list", "last", "32"], seconds=35)
            self.assertEqual(run.call_args.kwargs["timeout"], 6)
            ctx = worker.Context("T01", "node01", [])
            ctx.deadline = worker.time.monotonic() + 2
            host._sdr(ctx)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 2)
            self.assertEqual(ctx.rows[0]["status"], "PASS")

    def test_sdr_never_ignores_alarm_in_a_mixed_or_partial_reading(self):
        for code, value in (("ok", "Presence detected, Failure detected"), ("ok", "No fault | Thermal Trip"),
                            ("ok", "Presence Detected, Power Supply AC lost"), ("ok", "Alarm"),
                            ("ok", "Leak detected"), ("ucr", "Disabled"), ("ns", "Fault")):
            with self.subTest(code=code, value=value):
                ctx = Context()
                ctx.commands["host_sdr"] = (124, f"PSU1 | 11h | {code} | 10.1 | {value}")
                host._sdr(ctx)
                self.assertEqual(ctx.state("bmc", "SDR"), "FAIL")

    def test_sdr_missing_critical_reading_no_data_or_timeout(self):
        temp = "CPU1 | 11h | ok | 3.2 | 55 degrees C\n"
        for rc, raw in ((0, ""), (0, "Watchdog | 01h | ns | 7.1 | Event-Only"),
                        (0, temp + "CPU0 Temp | 12h | ns | 3.1 | No Reading"),
                        (0, temp + "GPU2 Temp | 13h | ok | 3.3 | Disabled"),
                        (0, temp + "PSU0 | 14h | ok | 10.1 | "),
                        (0, temp + "truncated"), (124, temp)):
            with self.subTest(rc=rc, raw=raw):
                ctx = Context()
                ctx.commands["host_sdr"] = (rc, raw)
                self.assertFalse(host._sdr(ctx))
                self.assertEqual(ctx.state("bmc", "SDR"), "UNKNOWN")

    def test_temperature_distinguishes_unused_and_failed_channels(self):
        for label, error, value, expected in (("", errno.ENODATA, "", "PASS"), ("CPU1", errno.ENODATA, "", "UNKNOWN"),
                                              ("", errno.EIO, "", "UNKNOWN"), ("", None, "bad", "UNKNOWN"),
                                              ("CPU1", None, "96000", "FAIL")):
            with self.subTest(label=label, error=error, value=value):
                ctx = Context()
                ctx.files.update({"/h/name": "grace", "/h/temp1_label": "CPU0", "/h/temp1_input": "51000",
                                  "/h/temp2_label": label, "/h/temp2_input": value})
                ctx.raw = {"sysfs": {"/h/temp2_input": {"errno": error}}}
                with patch.object(host, "_sysfs", side_effect=[[], [Path("/h/temp1_input"), Path("/h/temp2_input")]]):
                    host._temperature(ctx)
                self.assertEqual(ctx.state("cpu", "temperature"), expected)

    def test_acpi_and_scmi_require_identifiable_cpu_temperature(self):
        for label, key, value, expected, maximum in (
            ("Board", "CPU0 Margin", 28, "UNKNOWN", None),
            ("Board", "CPU0 Temp", 53, "PASS", 53),
            ("CPU1", "CPU0 Temp", 53, "PASS", 61),
            ("CPU1", "Grace 0 Die Temp", 96, "FAIL", 96),
        ):
            with self.subTest(label=label, key=key, value=value):
                ctx = Context()
                ctx.commands["host_sdr"] = (0, f"{key} | 11h | ok | 3.1 | {value} degrees C")
                ctx.files.update({"/t/type": "acpitz", "/t/temp": "31000", "/h/name": "scmi_sensors",
                                  "/h/temp1_input": "61000", "/h/temp1_label": label})
                with patch.object(host, "_sysfs", side_effect=[[], [Path("/t")], [Path("/h/temp1_input")]]):
                    host.collect(ctx)
                state, details = ctx.records["cpu", "temperature"]
                self.assertEqual(state, expected)
                self.assertEqual(details["temperature_c"], maximum)
                self.assertEqual(details["unassigned_c"]["t acpitz"], 31)

    def test_cpu_related_board_and_air_readings_are_not_cpu_temperatures(self):
        for name, label in (("scmi_sensors", "CPU0 Inlet"), ("cpu_temp", "Board"), ("grace", "Ambient"),
                            ("acpitz", "CPU1 Outlet"), ("scmi_sensors", "CPU1 DIMM"), ("cpu", "VRM")):
            with self.subTest(name=name, label=label):
                ctx = Context()
                ctx.files.update({"/h/name": name, "/h/temp1_label": label, "/h/temp1_input": "30000"})
                with patch.object(host, "_sysfs", side_effect=[[], [Path("/h/temp1_input")]]):
                    host._temperature(ctx)
                state, details = ctx.records["cpu", "temperature"]
                self.assertEqual(state, "UNKNOWN")
                self.assertIsNone(details["temperature_c"])
                self.assertEqual(list(details["unassigned_c"].values()), [30])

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

    def test_pcie_aer_unexposed_partial_and_faults(self):
        first, second = "0000:09:00.0", "0000:10:00.0"
        for scenario, expected in (("none", "SKIP"), ("some", "WARN"), ("permission", "UNKNOWN"),
                                   ("invalid", "UNKNOWN"), ("fatal", "FAIL"), ("down", "FAIL")):
            with self.subTest(scenario=scenario):
                ctx = Context()
                ctx.commands["host_pci"] = (0, f"{first} Device [0200]: Card\n{second} Device [0300]: BMC")
                card = f"/sys/bus/pci/devices/{first}/"
                bmc = f"/sys/bus/pci/devices/{second}/"
                ctx.files.update({card + "current_link_width": "16", bmc + "current_link_width": "1"})
                if scenario == "permission":
                    ctx.raw = {"sysfs": {bmc + "aer_dev_fatal": {"errno": errno.EACCES}}}
                if scenario == "invalid":
                    ctx.files[bmc + "aer_dev_correctable"] = "invalid"
                if scenario == "down":
                    ctx.files.update({bmc + "current_link_width": "0", bmc + "max_link_width": "1"})
                if scenario != "none":
                    ctx.files[card + "aer_dev_correctable"] = "TOTAL_ERR_COR 0"
                    ctx.files[card + "aer_dev_nonfatal"] = "TOTAL_ERR_NONFATAL 0"
                    ctx.files[card + "aer_dev_fatal"] = "TOTAL_ERR_FATAL " + ("1" if scenario == "fatal" else "0")
                host._pci(ctx)
                state, details = ctx.records["pci", "PCIe-AER"]
                self.assertEqual(state, expected)
                self.assertIn(second, details["partial" if expected == "UNKNOWN" else "unavailable"])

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
