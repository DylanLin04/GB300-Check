"""Synthetic controller, namespace and RDMA associations. No external commands."""
import json
import unittest

from gb300 import disks as peripherals


class Tray:
    def __init__(self):
        self.files = {}
        self.out = {"io_nvme": "nvme2\nnvme0\nnvme1", "io_root": "259:2",
                    "io_hca": "", "io_pci": "", "io_devlink": "", "io_rdma": ""}
        self.calls = {}
        self.rows = {}
        blocks = []
        for i in range(3):
            base = f"/sys/class/nvme/nvme{i}/"
            for name, value in {"model": "SSD", "serial": f"S{i}", "firmware_rev": "1.2",
                                "state": "live", "address": f"0000:0{i}:00.0",
                                "device/current_link_width": "4",
                                "device/current_link_speed": "32.0 GT/s PCIe"}.items():
                self.files[base + name] = value
            self.out[f"io_smart_nvme{i}"] = '{"critical_warning":"0x0","media_errors":0}'
            disk = dict(kname=f"nvme{2-i}n1", type="disk", serial=f"S{i}",
                        size=1920000000000 if i == 1 else 3840000000000)
            if i == 1:
                disk["children"] = [{"maj:min": "259:2"}]
            blocks.append(disk)
        self.out["io_blocks"] = json.dumps(dict(blockdevices=blocks))
        for i in range(6):
            dev = f"mlx5_{i}"
            bdf = f"0000:1{i}:00.0"
            pid = "15b3:1023" if i < 4 else "15b3:a2dc"
            self.out["io_hca"] += dev + "\n"
            self.out["io_pci"] += f"{bdf} Ethernet controller [0200]: NVIDIA [{pid}]\n"
            self.out["io_devlink"] += f"pci/{bdf}:\n  driver mlx5_core\n  serial_number SN{min(i,4)}\n"
            self.out[f"io_ports_{dev}"] = "1"
            self.out["io_rdma"] += f"link {dev}/1 state ACTIVE physical_state LINK_UP netdev net{i}\n"
            self.out[f"io_stat_{dev}_1"] = "    rx_uncorrectable_blocks_phy: 0\n"
            uevent = f"PCI_ID={pid}\nPCI_SLOT_NAME={bdf}\n"
            self.files[f"/sys/class/net/net{i}/device/uevent"] = uevent
            base = f"/sys/class/infiniband/{dev}/"
            for name, value in {"fw_ver": "2.2", "device/uevent": uevent, "ports/1/state": "4: ACTIVE",
                                "ports/1/phys_state": "5: LinkUp", "ports/1/link_layer": "Ethernet",
                                "ports/1/rate": "800 Gb/sec (4X XDR)" if i < 4 else "200 Gb/sec",
                                "ports/1/counters/link_downed": "0", "ports/1/counters/port_rcv_errors": "0",
                                "ports/1/counters/port_xmit_discards": "0"}.items():
                self.files[base + name] = value

    def read(self, path):
        return self.files.get(path, "")

    def cmd(self, key, argv, seconds):
        assert key not in self.calls and 0 < seconds <= 4
        self.calls[key] = argv
        return (0, self.out[key]) if key in self.out else (127, "")

    def add(self, section, device, status, summary, details, evidence):
        assert (section, device) not in self.rows
        assert set(evidence).issubset(self.calls)
        self.rows[section, device] = (status, details)


class PeripheralTest(unittest.TestCase):
    def test_readonly_and_correct_binding(self):
        tray = Tray()
        peripherals.collect(tray)
        self.assertEqual({r[0] for r in tray.rows.values()}, {"PASS"})
        self.assertEqual(len(tray.rows), 11)
        self.assertEqual(tray.rows["disk", "nvme0"][1]["namespace"], "nvme2n1")
        self.assertEqual(tray.rows["disk", "nvme1"][1]["role"], "system")
        self.assertEqual(tray.rows["network", "mlx5_5:1"][1]["role"], "bf3")
        self.assertEqual(tray.rows["network", "mlx5_0:1"][1]["serial"], "SN0")
        self.assertEqual(len([a for a in tray.calls.values() if a[0] == "nvme"]), 3)
        for argv in tray.calls.values():
            self.assertIn(argv[0], ("ls", "lsblk", "findmnt", "nvme", "lspci", "rdma", "devlink", "ethtool", "ip"))
            if argv[0] == "nvme":
                self.assertEqual(argv[1], "smart-log")
            if argv[0] == "ethtool":
                self.assertEqual(argv[1], "-S")

    def test_storage_faults_and_missing_evidence(self):
        tray = Tray()
        del tray.out["io_smart_nvme0"]
        tray.out["io_smart_nvme1"] = '{"media_errors":1}'
        tray.files["/sys/class/nvme/nvme2/device/current_link_width"] = "2"
        peripherals.collect(tray)
        self.assertEqual([tray.rows["disk", f"nvme{i}"][0] for i in range(3)],
                         ["UNKNOWN", "FAIL", "FAIL"])

    def test_controller_and_root_identity(self):
        tray = Tray()
        tray.files["/sys/class/nvme/nvme2/serial"] = "S0"
        del tray.out["io_root"]
        peripherals.collect(tray)
        self.assertEqual(tray.rows["disk", "inventory"][0], "FAIL")
        self.assertEqual(tray.rows["disk", "nvme2"][0], "FAIL")
        self.assertEqual(tray.rows["disk", "nvme1"][0], "UNKNOWN")

    def test_link_failures_and_historical_counters(self):
        tray = Tray()
        tray.files["/sys/class/infiniband/mlx5_0/ports/1/state"] = "1: DOWN"
        tray.files["/sys/class/infiniband/mlx5_1/ports/1/rate"] = "400 Gb/sec"
        tray.files["/sys/class/net/net2/device/uevent"] = tray.files["/sys/class/net/net0/device/uevent"]
        tray.out["io_stat_mlx5_3_1"] = "rx_fec_uncorrectable_blocks: 5"
        del tray.out["io_stat_mlx5_4_1"]
        del tray.files["/sys/class/infiniband/mlx5_5/ports/1/counters/link_downed"]
        peripherals.collect(tray)
        self.assertEqual([tray.rows["network", f"mlx5_{i}:1"][0] for i in range(6)],
                         ["UNKNOWN", "WARN", "FAIL", "WARN", "UNKNOWN", "UNKNOWN"])

    def test_ipv4_requires_a_unique_live_pci_bound_port(self):
        tray = Tray()
        data = [dict(ifname=f"net{i}", flags=["UP", "LOWER_UP"], addr_info=[
            dict(family="inet", scope="global", local=f"10.20.{i}.3", prefixlen=24)]) for i in range(6)]
        data[1]["addr_info"].append(dict(data[1]["addr_info"][0], local="10.20.1.4"))
        data[2]["addr_info"][0]["local"] = "10.20.2.255"
        tray.files["/sys/class/net/net3/device/uevent"] = tray.files["/sys/class/net/net1/device/uevent"]
        data[4]["flags"] = 3
        tray.files["/sys/class/infiniband/mlx5_5/ports/1/state"] = "1: DOWN"
        tray.out["io_ipv4"] = json.dumps(data)
        peripherals.collect(tray)
        self.assertEqual(tray.calls["io_ipv4"], ["ip", "-j", "-4", "addr", "show", "scope", "global"])
        self.assertEqual([tray.rows["network", f"mlx5_{i}:1"][1]["ipv4_cidrs"] for i in range(6)],
                         [["10.20.0.3/24"], [], [], [], [], []])

    def test_duplicate_ipv4_and_bad_addresses_never_supply_a_target(self):
        tray = Tray()
        data = [dict(ifname=f"net{i}", flags=["UP"], addr_info=[
            dict(family="inet", scope="global", local=addr, prefixlen=24)]) for i, addr in enumerate(
                ["10.20.0.3", "10.20.0.3", "224.0.0.1", "127.0.0.9", "bad", "10.20.5.4"])]
        data[5]["addr_info"][0]["tentative"] = True
        tray.out["io_ipv4"] = json.dumps(data)
        peripherals.collect(tray)
        for i in range(6):
            self.assertFalse(tray.rows["network", f"mlx5_{i}:1"][1]["ipv4_cidrs"])

    def test_ip_query_problem_does_not_discard_network_inventory(self):
        for malformed in (None, "truncated", "{}", "[null]", '[{"ifname":"net0","flags":3,"addr_info":[]}]'):
            tray = Tray()
            if malformed is not None:
                tray.out["io_ipv4"] = malformed
            peripherals.collect(tray)
            self.assertEqual(tray.rows["network", "inventory"][0], "PASS")
            port = tray.rows["network", "mlx5_1:1"][1]
            self.assertFalse(port["ipv4_cidrs"])
            self.assertTrue(port["ipv4_note"])

    def test_unconnected_port_without_wiring_rules_remains_unconfirmed(self):
        tray = Tray()
        path = "/sys/class/infiniband/mlx5_5/ports/1/"
        tray.files[path + "state"] = "1: DOWN"
        tray.files[path + "phys_state"] = "2: Polling"
        del tray.files[path + "rate"]
        tray.out["io_rdma"] = tray.out["io_rdma"].replace(" netdev net5", "")
        peripherals.collect(tray)
        state, details = tray.rows["network", "mlx5_5:1"]
        self.assertEqual(state, "UNKNOWN")
        self.assertFalse(details["standby"])
        self.assertEqual(tray.rows["network", "inventory"][0], "PASS")
        self.assertEqual(tray.rows["network", "mlx5_4:1"][0], "PASS")

    def test_fec_alternate_and_ambiguous_topology(self):
        tray = Tray()
        del tray.out["io_stat_mlx5_4_1"]
        tray.out["io_fec_mlx5_4_1"] = "  Uncorrectable blocks: 0"
        tray.out["io_devlink"] = tray.out["io_devlink"].replace("SN1", "SN0")
        tray.out["io_blocks"] = '{"blockdevices":[null, {"kname": "nvme0n1", "children":1}]}'
        peripherals.collect(tray)
        self.assertEqual(tray.rows["network", "mlx5_4:1"][0], "PASS")
        self.assertEqual(tray.rows["network", "inventory"][0], "FAIL")
        self.assertEqual(tray.rows["disk", "inventory"][0], "UNKNOWN")

    def test_ethtool_underscored_statistics_preserve_uncorrectable_count(self):
        for value, state in ((0, "PASS"), (7, "WARN")):
            tray = Tray()
            tray.out["io_stat_mlx5_0_1"] = "rx_packets: 70"
            tray.out["io_fec_mlx5_0_1"] = f"Statistics:\n  corrected_blocks: 91\n  uncorrectable_blocks: {value}"
            peripherals.collect(tray)
            actual, meta = tray.rows["network", "mlx5_0:1"]
            self.assertEqual(actual, state)
            self.assertEqual(meta["counters"]["fec_uncorrectable"], value)

    def test_unbound_pci_is_reported(self):
        tray = Tray()
        tray.out["io_hca"] = tray.out["io_hca"].replace("mlx5_2", "")
        peripherals.collect(tray)
        self.assertEqual(tray.rows["network", "0000:12:00.0"][0], "UNKNOWN")
        self.assertNotEqual(tray.rows["network", "inventory"][0], "PASS")

    def test_missing_tools(self):
        tray = Tray()
        tray.out.clear()
        peripherals.collect(tray)
        for section in ("disk", "network"):
            self.assertEqual(tray.rows[section, "inventory"][0], "UNKNOWN")

    def test_native_ib_and_ipoib_use_rdma_counters_without_ethernet_fec(self):
        tray = Tray()
        for i in range(4):
            path = f"/sys/class/infiniband/mlx5_{i}/ports/1/"
            tray.files[path + "link_layer"] = "InfiniBand"
            tray.files[path + "counters/symbol_error"] = "0"
            if i != 1:
                tray.out["io_rdma"] = tray.out["io_rdma"].replace(f" netdev net{i}", "")
        tray.out["io_rdma"] = tray.out["io_rdma"].replace("net1", "net1 netnsid 1")
        tray.files["/sys/class/infiniband/mlx5_2/ports/1/counters/symbol_error"] = "7"
        del tray.files["/sys/class/infiniband/mlx5_3/ports/1/counters/port_rcv_errors"]
        peripherals.collect(tray)
        self.assertEqual(tray.rows["network", "inventory"][0], "PASS")
        self.assertEqual([tray.rows["network", f"mlx5_{i}:1"][0] for i in range(4)],
                         ["PASS", "PASS", "WARN", "UNKNOWN"])
        for i in range(4):
            port = tray.rows["network", f"mlx5_{i}:1"][1]
            self.assertEqual(port["interface"], "net1" if i == 1 else "")
            self.assertEqual(port["fec_status"], "not_applicable")
            self.assertIsNone(port["counters"]["fec_uncorrectable"])
        self.assertEqual([a[-1] for a in tray.calls.values() if a[0] == "ethtool"], ["net4", "net5"])

    def test_missing_ethernet_netdev_still_incomplete(self):
        tray = Tray()
        tray.out["io_rdma"] = tray.out["io_rdma"].replace(" netdev net0", "")
        peripherals.collect(tray)
        self.assertEqual(tray.rows["network", "mlx5_0:1"][0], "UNKNOWN")
        self.assertEqual(tray.rows["network", "inventory"][0], "UNKNOWN")

    def test_restricted_dpu_fec_not_counted_as_zero(self):
        tray = Tray()
        tray.out["io_stat_mlx5_4_1"] = "rx_packets: 99"
        tray.out["io_fec_mlx5_4_1"] = "Configured FEC encodings: Auto"
        del tray.out["io_stat_mlx5_5_1"]
        tray.raw = {"io_stat_mlx5_5_1": {"skip_reason": "permission"},
                    "io_fec_mlx5_5_1": {"skip_reason": "unsupported"}}
        peripherals.collect(tray)
        for i in (4, 5):
            state, port = tray.rows["network", f"mlx5_{i}:1"]
            self.assertEqual(state, "WARN" if i == 4 else "UNKNOWN")
            self.assertEqual(port["fec_status"], "unavailable" if i == 4 else "permission")
            self.assertIsNone(port["counters"]["fec_uncorrectable"])
        self.assertEqual(tray.rows["network", "inventory"][0], "PASS")

    def test_site_rates_checked_on_specific_trays_and_ports(self):
        rules = [{"role": "cx8", "rate_gbps": 400},
                 {"role": "cx8", "device": "mlx5_2:1", "rate_gbps": 800},
                 {"role": "cx8", "tray": "T02", "rate_gbps": 800}]
        tray = Tray()
        tray.port_rules = peripherals.port_rules(rules, "T01")
        for i in range(2):
            tray.files[f"/sys/class/infiniband/mlx5_{i}/ports/1/rate"] = "400 Gb/sec"
        peripherals.collect(tray)
        ports = [tray.rows["network", f"mlx5_{i}:1"] for i in range(4)]
        self.assertEqual([p[0] for p in ports], ["PASS", "PASS", "PASS", "FAIL"])
        self.assertEqual([p[1]["expected_rate_gbps"] for p in ports], [400, 400, 800, 400])
        for order in (rules, rules[::-1]):
            tray = Tray()
            tray.port_rules = peripherals.port_rules(order, "T02")
            peripherals.collect(tray)
            self.assertEqual({row[0] for row in tray.rows.values()}, {"PASS"})

    def test_standby_link_is_counted_but_not_certified(self):
        for physical, expected in (("2: Polling", "WARN"), ("6: LinkErrorRecovery", "FAIL")):
            tray = Tray()
            tray.port_rules = peripherals.port_rules(
                [{"role": "bf3", "device": "mlx5_5:1", "standby": True}], "T01")
            tray.out["io_rdma"] = tray.out["io_rdma"].replace(" netdev net5", "")
            path = "/sys/class/infiniband/mlx5_5/ports/1/"
            tray.files[path + "state"] = "1: DOWN"
            tray.files[path + "phys_state"] = physical
            del tray.files[path + "rate"]
            peripherals.collect(tray)
            state, meta = tray.rows["network", "mlx5_5:1"]
            self.assertEqual(state, expected)
            self.assertTrue(meta["standby"])
            self.assertIsNone(meta["expected_rate_gbps"])
            self.assertNotIn("io_stat_mlx5_5_1", tray.calls)
            self.assertEqual(tray.rows["network", "inventory"][0], "PASS")
            self.assertEqual(tray.rows["network", "inventory"][1]["standby"], ["mlx5_5:1"])

    def test_rules_with_wrong_role_or_nonexistent_port(self):
        tray = Tray()
        tray.port_rules = peripherals.port_rules(
            [{"role": "bf3", "device": "mlx5_1:1", "standby": True}], "T01")
        peripherals.collect(tray)
        self.assertFalse(tray.rows["network", "mlx5_1:1"][1]["standby"])
        self.assertEqual(tray.rows["network", "inventory"][0], "FAIL")
        tray = Tray()
        tray.port_rules = peripherals.port_rules(
            [{"role": "bf3", "device": "mlx5_9:1", "standby": True}], "T01")
        peripherals.collect(tray)
        self.assertEqual(tray.rows["network", "inventory"][0], "UNKNOWN")

    def test_port_rules_reject_ambiguous_or_unsafe_values(self):
        valid = dict(role="bf3", rate_gbps=100)
        for bad in (None, "[]", [1], [valid, valid], [dict(valid, role="IB")], [dict(valid, tray="T19")],
                    [dict(valid, device="mlx5_1")], [dict(valid, rate_gbps=True)],
                    [dict(valid, rate_gbps=0)], [dict(valid, rate_gbps=2000)], [dict(valid, unused=True)],
                    [dict(role="cx8", standby=True)], [dict(valid, standby=True, device="mlx5_1:1")],
                    [dict(role="bf3", device="mlx5_1:1", standby=1)]):
            with self.subTest(rules=bad), self.assertRaises(ValueError):
                peripherals.port_rules(bad, "T01")
