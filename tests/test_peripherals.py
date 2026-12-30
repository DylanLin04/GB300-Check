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
                                "ports/1/phys_state": "5: LinkUp",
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
            self.assertIn(argv[0], ("ls", "lsblk", "findmnt", "nvme", "lspci", "rdma", "devlink", "ethtool"))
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
                         ["FAIL", "FAIL", "FAIL", "WARN", "UNKNOWN", "UNKNOWN"])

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
