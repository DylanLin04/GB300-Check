"""合成 nvidia-smi / IMEX 快照，不依赖设备。"""
import unittest

from gb300 import checks as graphics


DOMAIN = "12345678-1234-1234-1234-123456789012"


def uid(i):
    return f"GPU-012abcde-0000-0000-0000-{i:012d}"


def card(i):
    return f"""<gpu>
        <uuid>{uid(i)}</uuid>
        <temperature><memory_temp>{30+i} C</memory_temp></temperature>
        <gpu_power_readings><current_power_limit>1400.0 W</current_power_limit></gpu_power_readings>
        <pci><pci_gpu_link_info><pcie_gen><current_link_gen>5</current_link_gen></pcie_gen>
            <link_widths><current_link_width>16x</current_link_width></link_widths>
            </pci_gpu_link_info></pci>
        <ecc_errors><volatile><sram_uncorrectable_parity>0</sram_uncorrectable_parity>
            <sram_uncorrectable_secded>0</sram_uncorrectable_secded>
            <dram_uncorrectable>0</dram_uncorrectable></volatile>
            <aggregate><uncorrectable><total>0</total></uncorrectable></aggregate>
            <unrepairable_memory>No</unrepairable_memory></ecc_errors>
        <remapped_rows><remapped_row_failure>No</remapped_row_failure></remapped_rows>
        <fabric><state>Completed</state><status>Success</status><clusterUuid>{DOMAIN}</clusterUuid>
            <cliqueId>0</cliqueId><health><summary>Healthy</summary></health></fabric>
        </gpu>"""


class Snapshot:
    hosts = ["t01", "t02"]
    host = "t01"

    def __init__(self):
        self.out = {}
        self.rc = {}
        self.data = dict(
            gpu_list="".join(f"{i}, {uid(i)}, NVIDIA GB300, 280000, 580.1, 96.1, SN{i}, "
                             f"0000:0{i}:00.0, 42, 100.0\n" for i in range(4)),
            gpu_xml="<log>" + "".join(card(i) for i in reversed(range(4))) + "</log>",
            gpu_links="".join(f"GPU {i}: GB300\n" + "".join(f" Link {k}: 50.000 GB/s\n" for k in range(18))
                              for i in range(4)),
            gpu_errors="".join(f"GPU {i}: GB300\n" + "".join(
                f" Link {k}:\n Rx Errors: 0\n Tx Discards: 0\n Link recovery failed events: 0\n"
                " Local link integrity Errors: 0\n Effective Errors: 0\n Symbol BER: 1.0e-10\n"
                for k in range(18)) for i in range(4)),
            gpu_topo="GPU0 GPU1 GPU2 GPU3 CPU Affinity NUMA Affinity GPU NUMA ID\n" + "".join(
                f"GPU{i} " + " ".join("X" if j == i else "NV18" for j in range(4)) +
                f" 0-71 {i//2} N/A\n" for i in range(4)),
            gpu_imex="D - Disconnected\n Node #0 * t01 * - READY - Version: 580.1\n"
                     " Node #1 - t02 - READY - Version: 580.1\nDomain State: UP\n")

    def cmd(self, name, args, seconds):
        if name == "gpu_imex_nodes":
            assert args == ["cat", "/etc/nvidia-imex/nodes_config.cfg"] and seconds <= 2
            return self.rc.get(name, 0), self.data[name]
        assert seconds <= 5 and args[0] in ("nvidia-smi", "nvidia-imex-ctl")
        return self.rc.get(name, 0), self.data[name]

    def add(self, section, device, status, summary, details=None, evidence=None):
        assert evidence
        self.out[(section, device)] = (status, details)

    def check(self, section, device="GPU0"):
        graphics.collect(self)
        return self.out[(section, device)][0]


class TestGraphics(unittest.TestCase):
    def test_valid_and_reordered(self):
        ctx = Snapshot()
        graphics.collect(ctx)
        self.assertTrue(all(row[0] == "PASS" for row in ctx.out.values()), ctx.out.keys())
        for i in range(4):
            gpu = ctx.out[("gpu", f"GPU{i}")][1]
            self.assertEqual(gpu["hbm_temperature_c"], 30+i)
            self.assertEqual(gpu["pcie_width"], 16)
            self.assertEqual(gpu["power_limit_w"], 1400)
            self.assertEqual(gpu["temperature_c"], 42)
            self.assertEqual(ctx.out[("nvlink", f"GPU{i}")][1]["active_links"], 18)

    def test_gpu_faults_and_missing_evidence(self):
        for old, new, expected in [
            ("<dram_uncorrectable>0", "<dram_uncorrectable>2", "FAIL"),
            ("<dram_uncorrectable>0", "<dram_uncorrectable>N/A", "UNKNOWN"),
            ("<remapped_row_failure>No", "<remapped_row_failure>Yes", "FAIL"),
            ("<total>0", "<total>1", "WARN"),
            ("30 C", "99 C", "FAIL"),
            ("</gpu>", "<clocks_event_reasons><clocks_event_reason_hw_thermal_slowdown>Active"
             "</clocks_event_reason_hw_thermal_slowdown></clocks_event_reasons></gpu>", "FAIL"),
            (uid(0), uid(1), "UNKNOWN"),
        ]:
            ctx = Snapshot()
            ctx.data["gpu_xml"] = ctx.data["gpu_xml"].replace(old, new)
            self.assertEqual(ctx.check("gpu"), expected, old)
        ctx = Snapshot()
        ctx.data["gpu_list"] = ctx.data["gpu_list"].replace("GB300", "Other")
        self.assertEqual(ctx.check("gpu"), "FAIL")
        ctx.data["gpu_list"] = ctx.data["gpu_list"].replace(uid(0), uid(1))
        self.assertEqual(ctx.check("gpu", "GPU清单"), "FAIL")

    def test_canonical_identity_and_invalid_uuid(self):
        ctx = Snapshot()
        ctx.data["gpu_list"] = ctx.data["gpu_list"].replace(uid(0), uid(0).upper())
        self.assertEqual(ctx.check("gpu", "GPU清单"), "PASS")
        self.assertEqual(ctx.out["gpu", "GPU0"][1]["uuid"], uid(0))
        for value, expected in (("GPU-00000000-0000-0000-0000-000000000000", "UNKNOWN"),
                                ("GPU-1234", "UNKNOWN"), (uid(1).upper(), "FAIL")):
            with self.subTest(value=value):
                ctx = Snapshot()
                for key in ("gpu_list", "gpu_xml"):
                    ctx.data[key] = ctx.data[key].replace(uid(0), value)
                self.assertEqual(ctx.check("gpu", "GPU清单"), expected)
                self.assertEqual(ctx.out["gpu", "GPU0"][0], "UNKNOWN")
                self.assertEqual(ctx.out["gpu", "GPU2"][0], "PASS")
                self.assertEqual(ctx.out["fabric", "拓扑"][0], "PASS")
                if expected == "UNKNOWN":
                    self.assertIsNone(ctx.out["gpu", "GPU0"][1]["uuid"])

    def test_domain_and_topology(self):
        ctx = Snapshot()
        ctx.data["gpu_xml"] = ctx.data["gpu_xml"].replace(DOMAIN, "0" * 32)
        self.assertEqual(ctx.check("fabric"), "FAIL")
        ctx.data["gpu_topo"] = ctx.data["gpu_topo"].replace("NV18", "SYS", 1)
        self.assertEqual(ctx.check("fabric", "拓扑"), "FAIL")
        ctx.data["gpu_imex"] = ctx.data["gpu_imex"].replace("t02", "t022")
        self.assertEqual(ctx.check("fabric", "IMEX"), "UNKNOWN")
        ctx.data["gpu_imex"] = ctx.data["gpu_imex"].replace("t022", "t02").replace("READY", "NOT READY")
        self.assertEqual(ctx.check("fabric", "IMEX"), "FAIL")

    def test_ansi_in_header_and_rows_is_not_part_of_the_gpu_name(self):
        for prefix in ("\t\x1b[4m", "\x1b[4m\t", "\x1b[0;4;32m"):
            ctx = Snapshot()
            matrix = ctx.data["gpu_topo"]
            ctx.data["gpu_topo"] = prefix + matrix.replace("\n", "\x1b[0m\n\x1b[4m")
            self.assertEqual(ctx.check("fabric", "拓扑"), "PASS")
            ctx.data["gpu_topo"] = ctx.data["gpu_topo"].replace("NV18", "SYS", 1)
            self.assertEqual(ctx.check("fabric", "拓扑"), "FAIL")
            ctx.data["gpu_topo"] = ctx.data["gpu_topo"].replace("GPU1", "GPU5", 1)
            self.assertEqual(ctx.check("fabric", "拓扑"), "UNKNOWN")

    def test_imex_private_nodes_discovered_without_manual_configuration(self):
        ctx = Snapshot()
        ctx.hosts = ctx.imex_hosts = [f"tray{i}" for i in range(18)]
        nodes = [f"10.30.0.{i + 1}" for i in range(18)]
        ctx.data["gpu_imex_nodes"] = "# nodes\n" + "\n".join(node + "  # address" for node in nodes)
        ctx.data["gpu_imex"] = "Domain State: UP\n" + "".join(
            f" Node #{i} - {node} - READY - Version: 580.1\n" for i, node in enumerate(reversed(nodes)))
        self.assertEqual(ctx.check("fabric", "IMEX"), "PASS")
        info = ctx.out["fabric", "IMEX"][1]
        self.assertEqual(info["expected"], nodes)
        self.assertEqual(info["source"], "nodes_config.cfg")
        ctx.data["gpu_imex"] = ctx.data["gpu_imex"].replace("10.30.0.18", "10.30.0.19")
        self.assertEqual(ctx.check("fabric", "IMEX"), "UNKNOWN")
        ctx.data["gpu_imex"] = ctx.data["gpu_imex"].replace("READY", "DOWN")
        self.assertEqual(ctx.check("fabric", "IMEX"), "FAIL")

    def test_imex_malformed_config_cannot_turn_into_a_pass(self):
        ctx = Snapshot()
        ctx.hosts = [f"tray{i}" for i in range(18)]
        ctx.data["gpu_imex"] = "Domain State: UP\n" + "".join(
            f" Node #{i} - {node} - READY\n" for i, node in enumerate(ctx.hosts))
        for last in ("", "TRAY0", "foo bar", "300.1.2.3"):
            ctx.data["gpu_imex_nodes"] = "\n".join(ctx.hosts[:-1] + [last])
            self.assertEqual(ctx.check("fabric", "IMEX"), "UNKNOWN")
        ctx.rc["gpu_imex_nodes"] = 1
        self.assertEqual(ctx.check("fabric", "IMEX"), "PASS")
        self.assertEqual(ctx.out["fabric", "IMEX"][1]["source"], "hosts.txt")
        ctx.data["gpu_imex"] = ctx.data["gpu_imex"].replace("tray1 ", "other ")
        self.assertEqual(ctx.check("fabric", "IMEX"), "UNKNOWN")

    def test_imex_dedicated_addresses_require_distinct_nodes(self):
        ctx = Snapshot()
        ctx.imex_hosts = ["10.30.0.1", "10.30.0.2"]
        good = ctx.data["gpu_imex"].replace("t01", "10.30.0.1").replace("t02", "10.30.0.2")
        for output, state in ((good, "PASS"), (good.replace("#1", "#0"), "UNKNOWN"),
                              (good.replace("10.30.0.2", "10.30.0.22"), "UNKNOWN"),
                              (good.replace("READY", "DOWN"), "FAIL")):
            ctx.data["gpu_imex"] = output
            self.assertEqual(ctx.check("fabric", "IMEX"), state)
        self.assertEqual(ctx.hosts, ["t01", "t02"])

    def test_only_verified_offline_node_can_be_disconnected(self):
        ctx = Snapshot()
        ctx.imex_hosts = ["t01"]
        ctx.imex_off = ["t02"]
        good = ctx.data["gpu_imex"].replace("t02 - READY", "t02 - DISCONNECTED")
        for text, state in ((good, "PASS"), (good.replace("t02", "t03"), "UNKNOWN"),
                            (good.replace("DISCONNECTED", "READY"), "UNKNOWN"),
                            (good.replace("READY", "DOWN"), "FAIL"),
                            (good.replace("State: UP", "State: DOWN"), "FAIL")):
            ctx.data["gpu_imex"] = text
            self.assertEqual(ctx.check("fabric", "IMEX"), state)

    def test_imex_error_does_not_mask_bad_domain(self):
        ctx = Snapshot()
        ctx.rc["gpu_imex"] = 1
        ctx.data["gpu_imex"] = ctx.data["gpu_imex"].replace("State: UP", "State: DOWN")
        self.assertEqual(ctx.check("fabric", "IMEX"), "FAIL")

    def test_unsupported_fields_keep_identity_and_do_not_hide_faults(self):
        ctx = Snapshot()
        ctx.data["gpu_list"] = ctx.data["gpu_list"].replace("100.0", "[Not Supported]", 1)
        ctx.data["gpu_xml"] = ctx.data["gpu_xml"].replace("30 C", "Not Supported")
        self.assertEqual(ctx.check("gpu"), "SKIP")
        self.assertEqual(ctx.out["gpu", "GPU0"][1]["unsupported_fields"], ["power_w", "hbm_temperature_c"])
        self.assertEqual(ctx.out["gpu", "GPU0"][1]["uuid"], uid(0))
        self.assertEqual(ctx.check("gpu", "GPU1"), "PASS")
        ctx.data["gpu_list"] = ctx.data["gpu_list"].replace("42,", "93,", 1)
        self.assertEqual(ctx.check("gpu"), "FAIL")

    def test_link_evidence(self):
        for old, new, expected in [
            ("50.000", "25.000", "FAIL"),
            ("50.000 GB/s", "<inactive>", "FAIL"),
            (" Link 4: 50.000 GB/s", "", "UNKNOWN"),
            (" Link 4: 50.000 GB/s", " Link 3: 50.000 GB/s", "UNKNOWN"),
            ("Rx Errors: 0", "Rx Errors: 2", "WARN"),
            ("Rx Errors: 0", "Rx Errors: N/A", "UNKNOWN"),
        ]:
            ctx = Snapshot()
            key = "gpu_errors" if "Errors" in old else "gpu_links"
            ctx.data[key] = ctx.data[key].replace(old, new, 1)
            self.assertEqual(ctx.check("nvlink"), expected, new)

    def test_nvlink_fec_histogram_is_not_a_residual_error(self):
        # Large histogram counts and raw lane totals are useful evidence, not faults.
        for value, expected in (("0", "PASS"), ("2", "WARN"), ("N/A", "UNKNOWN")):
            with self.subTest(effective_errors=value):
                ctx = Snapshot()
                ctx.data["gpu_errors"] = ctx.data["gpu_errors"].replace(
                    "Effective Errors: 0",
                    "FEC Histogram: 0 Errors: 1234567\n FEC Histogram: 1 Errors: 17\n"
                    f" Raw Lane 0 Errors: 28\n Effective Errors: {value}", 1)
                self.assertEqual(ctx.check("nvlink"), expected)
                links = ctx.out["nvlink", "GPU0"][1]["links"]
                self.assertEqual(links[0]["status"], expected)
                self.assertEqual(links[0]["counters"]["fec histogram: 0 errors"], 1234567)
                self.assertEqual(links[0]["counters"]["raw lane 0 errors"], 28)
                self.assertEqual(links[1]["status"], "PASS")

    def test_failed_commands(self):
        ctx = Snapshot()
        ctx.rc = dict.fromkeys(ctx.data, 127)
        graphics.collect(ctx)
        self.assertTrue(ctx.out)
        self.assertTrue(all(state == "UNKNOWN" for state, details in ctx.out.values()))
