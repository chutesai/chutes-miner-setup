"""A scratch machine: 2 x Xeon Gold 6530 and 8 x RTX PRO 6000, as files and tool outputs."""

import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
# The program is in src/chutes-setup, or, in a repository of its own, beside the folder of the tests.
PLACES = (REPO / "src" / "chutes-setup", Path(__file__).resolve().parents[1])
SOURCE = next(place for place in PLACES if (place / "build.py").is_file())
sys.path.insert(0, str(SOURCE))

from chutes_setup import access, machine, main, system  # noqa: E402

BUSES = ("18", "2a", "3b", "4c", "98", "a9", "ba", "cb")
LOG = (
    "[    0.000000] Linux version 7.0.0-48-generic (buildd@build-host-3)\n"
    "[    0.000000] Command line: root=UUID=00000000-1111-4222-8333-444444444444 ip=203.0.113.9\n"
    "[    0.000000] x86/mktme: BIOS enabled: x86_phys_bits reduced by 6\n"
    "[   18.300970] virt/tdx: BIOS enabled: private KeyID range [32, 64)\n"
)
# Nothing of this may leave the machine.
PRIVATE = (
    "gpu-box-7",
    "203.0.113.9",
    "52:54:00:12:34:56",
    "MADEUPSERIAL1",
    "MADEUPSERIAL2",
    "GPU-11111111-2222-3333-4444-555555555555",
    "MADEUPDIMM1",
    "/home/alice",
    "00000000-1111-4222-8333-444444444444",
    "build-host-3",
)
SSHD = "port 22\npasswordauthentication no\n"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "B" * 43
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "C" * 43
PACKAGE_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "D" * 43  # it signs packages
LSBLK = [
    {
        "name": "sda", "kname": "sda", "type": "disk", "size": 960197124096, "model": "SAMSUNG MZ7L3960",
        "serial": "MADEUPSERIAL0", "tran": "sata", "rota": False, "rm": False, "ro": False, "fstype": None,
        "mountpoints": [None],
        "children": [
            {"name": "sda1", "kname": "sda1", "type": "part", "size": 1127219200, "fstype": "vfat",
             "mountpoints": ["/boot/efi"]},
            {"name": "sda2", "kname": "sda2", "type": "part", "size": 959000000000, "fstype": "LVM2_member",
             "mountpoints": [None],
             "children": [{"name": "vg-root", "kname": "dm-0", "type": "lvm", "size": 900000000000,
                           "fstype": "ext4", "mountpoints": ["/", "/home/alice"]}]},
        ],
    },
    {
        "name": "nvme0n1", "kname": "nvme0n1", "type": "disk", "size": 3840755982336,
        "model": "SAMSUNG MZQL23T8", "serial": "MADEUPSERIAL1", "tran": "nvme", "rota": False,
        "rm": False, "ro": False, "fstype": None, "mountpoints": [None],
    },
    {
        "name": "nvme1n1", "kname": "nvme1n1", "type": "disk", "size": 3840755982336,
        "model": "SAMSUNG MZQL23T8", "serial": "MADEUPSERIAL2", "tran": "nvme", "rota": False,
        "rm": False, "ro": False, "fstype": None, "mountpoints": [None],
    },
]  # fmt: skip


def cpuinfo(vendor="GenuineIntel", width=46):
    return "".join(
        f"processor\t: {number}\nvendor_id\t: {vendor}\ncpu family\t: 6\nmodel\t\t: 207\n"
        f"model name\t: INTEL(R) XEON(R) GOLD 6530\nstepping\t: 2\nmicrocode\t: 0x210002c0\n"
        f"physical id\t: {number // 32 % 2}\nflags\t\t: fpu vmx sgx sgx_lc\n"
        f"address sizes\t: {width} bits physical, 57 bits virtual\n\n"
        for number in range(128)
    )


class Box:
    """The scratch machine. Change its files or `tools` in a test."""

    def __init__(self, root: Path) -> None:
        self.root, self.proc, self.sys = root / "root", root / "proc", root / "sys"
        self.tools = {
            "dmesg": LOG,
            "lsblk": json.dumps({"blockdevices": LSBLK}),
            "modinfo": "tdx:bool\n",
            "sshd": SSHD,
            "lspci": "-+-[0000:15]-+-00.0  Intel Corporation\n",
            "dmidecode": "\tSize: 64 GB\n\tLocator: A1\n\tSerial Number: MADEUPDIMM1\n",
            "ip": self.ip,
            "wg": self.wg,
            "findmnt": "/dev/sda1\n",
        }
        # What is under the EFI partition, down to the disk.
        self.under = "sda1 part\nsda disk\n"
        # The kind of the way out: None is a plain card.
        self.way: str | None = None
        self.addresses = [{"family": "inet", "local": "10.0.0.7", "prefixlen": 24}]
        self.changes: list[tuple[str, ...]] = []
        self.put(self.root / "etc/os-release", 'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="26.04"\n')
        self.put(self.root / "etc/ssh/ssh_host_ed25519_key.pub", f"{HOST_KEY} root@gpu-box-7\n")
        self.put(self.root / "run/.keep")
        self.put(self.proc / "cpuinfo", cpuinfo())
        self.put(self.proc / "meminfo", "MemTotal:       1056612345 kB\n")
        self.put(self.proc / "cmdline", "BOOT_IMAGE=/vmlinuz ip=203.0.113.9 user.secret=abc\n")
        for number, bus in enumerate(BUSES):
            device = self.sys / "bus/pci/devices" / f"0000:{bus}:00.0"
            names = ("vendor", "device", "class", "subsystem_vendor", "subsystem_device")
            values = ("0x10de", "0x2bb5", "0x030200", "0x10de", "0x204e")
            for name, value in zip(names, values, strict=True):
                self.put(device / name, value + "\n")
            self.put(device / "revision", "0xa1\n")
            self.put(device / "numa_node", f"{number // 4}\n")
            self.put(device / "reset_method", "flr bus\n")
            group = self.sys / "kernel/iommu_groups" / str(number)
            self.put(group / "devices" / device.name)
            (device / "iommu_group").symlink_to(group)
        for node in (0, 1):
            base = self.sys / f"devices/system/node/node{node}"
            self.put(base / "cpulist", f"{node * 32}-{node * 32 + 31}\n")
            self.put(base / "meminfo", f"Node {node} MemTotal:       528306172 kB\n")
        self.put(self.sys / "module/kvm_intel/parameters/tdx", "Y\n")
        self.put(self.sys / "firmware/acpi/tables/DMAR")
        self.put(self.sys / "class/dmi/id/bios_version", "2.3\n")
        (self.sys / "firmware/efi").mkdir(parents=True)
        names = self.root / "dev/disk/by-id"
        names.mkdir(parents=True)
        for disk in LSBLK[1:]:
            name = f"nvme-{disk['model'].replace(' ', '_')}_{disk['serial']}"
            (names / name).symlink_to(f"../../{disk['name']}")
            (names / f"{name}-part1").symlink_to(f"../../{disk['name']}p1")
            # LVM's own name for the same disk: it goes away with what is on the disk.
            (names / f"lvm-pv-uuid-{disk['name']}").symlink_to(f"../../{disk['name']}")

    @staticmethod
    def put(path: Path, text: str = "") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def old_ubuntu(self, version: str, keys: int | None) -> None:
        """A kernel that doesn't know Intel TDX. `keys`: what the processor's register says, None when it can't be read."""
        self.put(
            self.root / "etc/os-release", f'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="{version}"\n'
        )
        (self.sys / "module/kvm_intel/parameters/tdx").unlink(missing_ok=True)
        self.tools["modinfo"] = "nested:bool\n"
        self.tools["dmesg"] = LOG.replace(
            "virt/tdx: BIOS enabled: private KeyID range [32, 64)", "nothing"
        )
        register = self.root / "dev/cpu/0/msr"
        register.unlink(missing_ok=True)
        if keys is not None:
            register.parent.mkdir(parents=True, exist_ok=True)
            register.write_bytes(
                bytes(0x87) + (keys << 32 | 31).to_bytes(8, "little") + b"\xff" * 8
            )

    def tdx_off(self) -> None:
        """On in the BIOS, off in Ubuntu's start options."""
        self.put(self.sys / "module/kvm_intel/parameters/tdx", "N\n")

    def disks(self) -> list[dict]:
        return copy.deepcopy(LSBLK)

    def ip(self, argv: tuple[str, ...]) -> str:
        out = self.way is not None and "8.8.8.8" in argv
        if "route" in argv:
            return json.dumps([{"dev": "tun7"} if out else {"dev": "ens1", "gateway": "10.0.0.1"}])
        if "tun7" in argv:
            inside = [{"family": "inet", "local": "10.0.0.7", "prefixlen": 24, "scope": "global"}]
            kind = {"info_kind": self.way}
            return json.dumps([{"ifname": "tun7", "addr_info": inside, "linkinfo": kind}])
        return json.dumps(
            [{"ifname": "ens1", "address": "52:54:00:12:34:56", "addr_info": self.addresses}]
        )

    def wg(self, argv: tuple[str, ...]) -> str | None:
        """`wg show NAME WORD`. Whoever asks for more than these two gets the keys, and the test fails."""
        answers = {"fwmark": "0xca6c\n", "endpoints": "PEERKEY=\t198.51.100.7:51820\n"}
        return answers.get(argv[-1], "PRIVATEKEY=") if self.way == "wireguard" else None

    def output(self, *argv: str) -> str | None:
        if argv[0] == "lsblk" and "--inverse" in argv:
            return self.under
        answer = self.tools.get(argv[0])
        return answer(argv) if callable(answer) else answer

    def run(self, *argv: str) -> str:
        self.changes.append(argv)
        if argv[0].endswith("chutes-assist-end"):
            for path in (access.STATE, access.END_SCRIPT, access.SUDOERS, access.AGREEMENT):
                (self.root / path).unlink(missing_ok=True)
            return "2026-12-28T12:00:00Z access ended\n"
        if argv[0] == "update-grub":
            wanted = " ".join(machine.KERNEL_OPTIONS)
            on = (self.root / access.START_OPTIONS).exists()
            self.put(self.root / access.GRUB_MENU, f"linux /vmlinuz {wanted if on else ''}\n")
        return ""


@pytest.fixture
def box(tmp_path, monkeypatch):
    made = Box(tmp_path)
    monkeypatch.setattr(system, "ROOT", made.root)
    monkeypatch.setattr(system, "PROC", made.proc)
    monkeypatch.setattr(system, "SYS", made.sys)
    monkeypatch.setattr(system, "output", made.output)
    monkeypatch.setattr(system, "run", made.run)
    monkeypatch.setattr(system, "has", lambda tool: True)
    monkeypatch.setattr(system, "own_command", lambda: "/opt/chutes-setup/x/bin/chutes-setup")
    return made


@pytest.fixture
def site(monkeypatch):
    """The settings as they are once Chutes has a key and an address."""
    settings = {
        **main.site(),
        "access_key": KEY,
        "access_addresses": ["8.8.4.4/32"],
        "package_key": PACKAGE_KEY,
    }
    monkeypatch.setattr(main, "site", lambda: settings)
    return settings


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def builder():
    return load("chutes_setup_build", SOURCE / "build.py")
