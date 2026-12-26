"""What this machine is, in plain words, and whether Chutes can use it. Reads only."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from chutes_setup import system

GPU_NAMES = {
    "2335": "NVIDIA H200",
    "2901": "NVIDIA B200",
    "3182": "NVIDIA B300",
    "2bb5": "NVIDIA RTX PRO 6000 Server Edition",
}
# A TDX host needs all three: the IOMMU, TDX in KVM, and no hibernation (the kernel leaves TDX off
# while hibernation is possible).
KERNEL_OPTIONS = ("intel_iommu=on", "kvm_intel.tdx=1", "nohibernate")
# Where the step kernel-options puts them, for Ubuntu's start menu.
START_OPTIONS = Path("etc/default/grub.d/90-chutes.cfg")
SYSTEM_MOUNTS = {"/", "/boot", "/boot/efi", "[SWAP]"}
# Without these folders Ubuntu doesn't work, or its users can't log in. /home: also one user's folder.
SYSTEM_FOLDERS = {
    "/etc",
    "/opt",
    "/root",
    "/tmp",
    "/usr",
    "/usr/local",
    "/var",
    "/var/lib",
    "/var/log",
}
# File systems and volumes that can lie on several disks: their UUID is the same on each.
SPANNING = {"btrfs", "linux_raid_member", "zfs_member", "bcache"}
MIN_DATA_DISK_BYTES = 100 * 1024**3
SECURE_BOOT = "SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
TDX_KEYS_REGISTER = 0x87
# Only there when the kernel's module `msr` is loaded. Ubuntu does that at its start when fwupd is installed.
REGISTERS = "dev/cpu/0/msr"
# Kernels with Intel TDX for an older Ubuntu, by its version.
NEWER_KERNELS = {"24.04": "linux-generic-hwe-24.04"}
# Processors with 57-bit virtual addresses have 52-bit physical ones.
FULL_ADDRESS_BITS = 52


# ---------------------------------------------------------------- devices


def pci_devices(vendor: str, *classes: str) -> list[Path]:
    root = system.SYS / "bus" / "pci" / "devices"
    return [
        device
        for device in (sorted(root.iterdir()) if root.is_dir() else [])
        if system.read(device / "vendor") == vendor
        and system.read(device / "class").startswith(classes)
    ]


def gpus() -> list[Path]:
    return pci_devices("0x10de", "0x0300", "0x0302")


def switches() -> list[Path]:
    return pci_devices("0x10de", "0x0680")


def cpu_field(name: str) -> str:
    match = re.search(
        rf"^{name}\s*:\s*(.*)$", system.read(system.PROC / "cpuinfo"), flags=re.MULTILINE
    )
    return match.group(1).strip() if match else ""


# ---------------------------------------------------------------- disks


@dataclass
class Disk:
    name: str
    size: int
    model: str
    serial: str
    # The volumes on it that aren't its own partitions (LVM, RAID): they can span several disks.
    volumes: set[str] = field(default_factory=set)
    mounts: set[str] = field(default_factory=set)
    empty: bool = False
    spinning: bool = False
    # Why Chutes can't have it, or None.
    kept: str | None = None

    def says(self, folders: bool = True) -> str:
        """`folders`: with the folders it is mounted at, for the owner's own screen only."""
        if self.kept:
            return self.kept
        if self.empty:
            return "empty"
        used = ", ".join(sorted(self.mounts))
        return f"in use at {used}" if used and folders else "has data"


def size_text(value: int) -> str:
    return f"{value / 1e12:.2f} TB" if value >= 1e12 else f"{value / 1e9:.0f} GB"


def lsblk() -> list[dict[str, Any]]:
    """The disks with what is on them as "children": lsblk nests them only with the NAME column."""
    columns = "NAME,KNAME,PATH,TYPE,SIZE,MODEL,SERIAL,TRAN,ROTA,RM,RO,FSTYPE,UUID,MOUNTPOINTS"
    text = system.output("lsblk", "--json", "--bytes", "-o", columns)
    return [
        node
        for node in (json.loads(text)["blockdevices"] if text else [])
        if node.get("type") == "disk"
        and node.get("size")
        and not str(node.get("kname")).startswith(("nbd", "loop", "zram"))
    ]


def below(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything on a disk: partitions, and the volumes on them."""
    found = []
    for child in node.get("children") or []:
        found += [child, *below(child)]
    return found


def under_ubuntu(nodes: list[dict[str, Any]], over: tuple[str, ...] = ()) -> list[str]:
    """The file system of Ubuntu's own folder / and what it is on, for example ["ext4", "lvm"]."""
    for node in nodes:
        kinds = (*over, str(node.get("type")))
        if "/" in (node.get("mountpoints") or []):
            layers = [kind for kind in kinds if kind not in {"disk", "part"}]
            return [node.get("fstype") or "unknown", *reversed(layers)]
        if found := under_ubuntu(node.get("children") or [], kinds):
            return found
    return []


def ubuntus(mounts: set[str]) -> bool:
    """Something of Ubuntu itself is mounted from here."""
    return bool(mounts & (SYSTEM_MOUNTS | SYSTEM_FOLDERS)) or any(
        re.fullmatch(r"/home(/[^/]+)?", mount) for mount in mounts
    )


def spans(nodes: list[dict[str, Any]], groups: dict[str, str]) -> set[str]:
    """What on these can reach onto other disks: LVM and RAID, and the group or set each part belongs to, also when nothing
    of it is in use."""
    found = {str(node["kname"]) for node in nodes if node.get("type") not in {"disk", "part"}}
    for node in nodes:
        kind = node.get("fstype")
        if kind in SPANNING and node.get("uuid"):
            found.add(f"{kind} {node['uuid']}")
        elif kind == "LVM2_member":
            # A part without a group, or a group that can't be read, is left alone.
            found.add(f"LVM group {groups.get(str(node.get('path')), '')}")
    return found


def volume_groups() -> dict[str, str]:
    """Part of LVM -> its group."""
    text = system.output(
        "pvs", "--readonly", "--noheadings", "--separator=|", "-o", "pv_name,vg_name"
    )
    rows = [line.strip().split("|") for line in (text or "").splitlines() if line.count("|") == 1]
    return {part: group for part, group in rows if group}


def disks() -> list[Disk]:
    found = []
    nodes = lsblk()
    groups = volume_groups()
    serials = [(node.get("serial") or "").strip() for node in nodes]
    for node in nodes:
        parts = below(node)
        mounts = {m for each in [node, *parts] for m in each.get("mountpoints") or [] if m}
        disk = Disk(
            name=node["kname"],
            size=int(node["size"]),
            model=(node.get("model") or "").strip() or "disk",
            serial=(node.get("serial") or "").strip(),
            volumes=spans([node, *parts], groups),
            mounts=mounts,
            empty=not parts and not node.get("fstype") and not mounts,
            spinning=node.get("rota") in (True, "1"),
        )
        # lsblk has true/false, and "0"/"1" in older versions.
        if ubuntus(disk.mounts):
            disk.kept = "Ubuntu is here"
        elif "LVM group " in disk.volumes:
            disk.kept = "LVM without a group that can be read"
        elif disk.serial and serials.count(disk.serial) > 1:
            disk.kept = "seen twice, over two connections"
        elif node.get("rm") in (True, "1") or node.get("tran") == "usb":
            disk.kept = "removable"
        elif node.get("ro") in (True, "1"):
            disk.kept = "read-only"
        elif disk.size < MIN_DATA_DISK_BYTES:
            disk.kept = "too small"
        found.append(disk)
    # nvme2n1 before nvme10n1.
    found.sort(
        key=lambda disk: [int(n) if n.isdigit() else n for n in re.split(r"(\d+)", disk.name)]
    )
    ubuntu = [disk for disk in found if disk.kept == "Ubuntu is here"]
    volumes = set().union(*(disk.volumes for disk in ubuntu))
    for disk in found:
        if disk.kept is None and not ubuntu:
            disk.kept = "unclear, because the disk with Ubuntu isn't found"
        elif disk.kept is None and disk.volumes & volumes:
            disk.kept = "shares a volume with Ubuntu"
    return found


def proposed(found: list[Disk]) -> list[Disk]:
    """The empty disks Chutes would like: the equal ones that hold the most together. A disk with
    data is only ever the owner's own choice."""
    groups: dict[tuple[int, str], list[Disk]] = {}
    for disk in found:
        if disk.kept is None and disk.empty and not disk.spinning:
            groups.setdefault((disk.size, disk.model), []).append(disk)
    return max(groups.values(), key=lambda group: sum(d.size for d in group), default=[])


# ---------------------------------------------------------------- settings


def tdx_keys() -> int | None:
    """How many encryption keys the BIOS has set aside for Intel TDX: none when it is off there. The processor says so itself, in
    the upper half of its register IA32_MKTME_KEYID_PARTITIONING, whatever the kernel knows. None: it can't be read, so nobody can
    tell. It only reads."""
    try:
        descriptor = os.open(system.ROOT / REGISTERS, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        value = os.pread(descriptor, 8, TDX_KEYS_REGISTER)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return int.from_bytes(value, "little") >> 32 if len(value) == 8 else None


def tdx_state(log: str, keys: int | None = None) -> str:
    """ready, options (only Ubuntu's start options are missing), set (they are in the start menu, but
    the machine started without them), still-off (it runs with them), bios (off there), bios-only (on
    there, and this kernel can't use it), or ubuntu (this kernel can't use TDX, and nobody can tell
    whether the BIOS has it on)."""
    switch = system.SYS / "module" / "kvm_intel" / "parameters" / "tdx"
    groups = system.SYS / "kernel" / "iommu_groups"
    if system.read(switch) in {"Y", "1"} and groups.is_dir() and any(groups.iterdir()):
        return "ready"
    parameters = system.output("modinfo", "-F", "parm", "kvm_intel") or ""
    if not switch.exists() and "tdx:" not in parameters:
        return "ubuntu" if keys is None else "bios-only" if keys else "bios"
    if "tdx_host_platform" not in cpu_field("flags").split() and (
        "virt/tdx: BIOS enabled" not in log
    ):
        return "bios"
    if set(KERNEL_OPTIONS) <= set(system.read(system.PROC / "cmdline").split()):
        return "still-off"
    return "set" if (system.ROOT / START_OPTIONS).exists() else "options"


def amd_state() -> str:
    """amd-ready when KVM can start SEV-SNP machines, else amd-off: the BIOS, Ubuntu or the processor
    doesn't give it, and this program can't tell which."""
    switch = system.SYS / "module" / "kvm_amd" / "parameters" / "sev_snp"
    return "amd-ready" if system.read(switch) in {"Y", "1"} else "amd-off"


def split_processors() -> bool:
    """SNC (Sub-NUMA Clustering; NPS on AMD) shows each processor as two or more; Chutes needs it
    whole. A node without processors is only memory."""
    nodes = (system.SYS / "devices" / "system" / "node").glob("node[0-9]*/cpulist")
    return sum(bool(system.read(node)) for node in nodes) > max(sockets(), 1)


def sockets() -> int:
    ids = re.findall(
        r"^physical id\s*:\s*(\d+)", system.read(system.PROC / "cpuinfo"), re.MULTILINE
    )
    return len(set(ids))


def short_addresses(log: str) -> bool:
    """The BIOS setting "Limit CPU PA to 46 bits". The kernel shows the address width without the
    bits memory encryption takes, and its log says how many those are."""
    widths = re.match(r"(\d+) bits physical, (\d+) bits virtual", cpu_field("address sizes"))
    if widths is None or widths.group(2) != "57":
        return False
    width = int(widths.group(1))
    if taken := re.search(r"x86_phys_bits reduced by (\d+)", log):
        width += int(taken.group(1))
    elif keys := re.search(r"x86/mktme: (\d+) KeyIDs available", log):
        width += (int(keys.group(1)) + 1).bit_length() - 1
    elif "Linux version" not in log or "x86/mktme" in log:
        return width < 46  # the log doesn't say how many are taken, so 46 can be either
    return width < FULL_ADDRESS_BITS


def secure_boot() -> bool:
    variable = system.SYS / "firmware" / "efi" / "efivars" / SECURE_BOOT
    try:
        return variable.read_bytes()[4:5] == b"\x01"
    except OSError:
        return False


@dataclass
class Machine:
    gpu_ids: list[str]
    processor: str
    processors: int
    threads: int
    memory_gib: int
    ubuntu: str
    kernel: str
    disks: list[Disk]
    tdx: str
    # What the BIOS has to change, one short name each.
    bios: list[str]
    bmc: bool
    running: list[str]
    # What Ubuntu itself is on: see under_ubuntu.
    root: list[str]
    # Why Chutes can't use this machine at all.
    refusal: str | None = None
    # See tdx_keys, and whether the processor's registers can be asked at all.
    keys: int | None = None
    registers: bool = True

    @property
    def amd(self) -> bool:
        return self.tdx.startswith("amd-")

    def gpu_text(self) -> str:
        if not self.gpu_ids:
            return "none"
        names = [GPU_NAMES.get(gpu, f"NVIDIA GPU with id {gpu}") for gpu in self.gpu_ids]
        return ", ".join(f"{names.count(name)} x {name}" for name in dict.fromkeys(names))

    def known(self) -> bool:
        """Every GPU is of a type that Chutes prepares."""
        return set(self.gpu_ids) <= set(GPU_NAMES)

    def beside_ubuntu(self) -> bool:
        """Chutes' system can start beside this Ubuntu."""
        return self.root in (["ext4"], ["ext4", "lvm"])

    def result(self) -> str:
        """refused, owner (something only the owner can change), kernel-options, unclear (Chutes has
        to find out why TDX is off), amd (Chutes looks at it first, whatever is on), or ready."""
        if self.refusal:
            return "refused"
        if self.amd:
            return "amd"
        if self.bios or self.tdx in {"bios", "ubuntu", "set", "none"}:
            return "owner"
        return {"options": "kernel-options", "still-off": "unclear"}.get(self.tdx, "ready")

    def changes(self) -> list[str]:
        """What has to change before Chutes can use the machine, as short sentences."""
        found = []
        if self.tdx == "ubuntu":
            kernel = NEWER_KERNELS.get(self.ubuntu.split()[-1])
            found.append(
                f"This program can't tell whether Intel TDX is on: this Ubuntu ({self.ubuntu}, kernel "
                f"{self.kernel}) doesn't know it, and "
                + (
                    "the kernel's module that reads the processor's registers isn't loaded. "
                    "Run: sudo modprobe msr"
                    if not self.registers
                    else "the processor's register for it can't be read. Perhaps it is off in the BIOS, or this "
                    "processor doesn't have it: please look there first. To see it in Ubuntu, "
                    + (
                        f"run: sudo apt install {kernel}, and restart. Or install"
                        if kernel
                        else "install"
                    )
                    + " Ubuntu 26.04."
                )
            )
        if self.tdx == "amd-off":
            found.append(
                "AMD SEV-SNP isn't on, or this Ubuntu can't show it. It needs Ubuntu 26.04, and in "
                "the BIOS SMEE, SEV-SNP, SNP Memory Coverage and the IOMMU."
            )
        found += [f"In the BIOS: {change}." for change in self.bios]
        if self.tdx == "options":
            found.append(
                "Ubuntu's start options need "
                f"{' '.join(KERNEL_OPTIONS)}, and one restart. Chutes can do this for you."
            )
        elif self.tdx == "set":
            found.append(
                "Ubuntu's start menu has the options for Intel TDX, but the machine started without "
                "them. Restart it. If this stays, set the disk with this Ubuntu as the first one to "
                "start from in the BIOS."
            )
        elif self.tdx == "still-off":
            found.append(
                "Ubuntu runs with the right start options, but Intel TDX is off. Chutes has to find "
                "out why."
            )
        return found


def bios_changes(tdx: str, log: str) -> list[str]:
    """Only what is known to be wrong."""
    found = []
    if tdx == "bios":
        found.append("turn on Intel TDX (with TME, TME-MT, the SEAM loader and SGX) and VT-d")
    elif (
        tdx in {"options", "set", "still-off", "bios-only"}
        and not (system.SYS / "firmware/acpi/tables/DMAR").exists()
    ):
        found.append("turn on VT-d")
    if split_processors():
        found.append(
            "set NPS (NUMA nodes per socket) to 1"
            if tdx.startswith("amd-")
            else "turn off SNC (Sub-NUMA Clustering)"
        )
    if not tdx.startswith("amd-") and short_addresses(log):
        found.append('turn off "Limit CPU PA to 46 bits"')
    if secure_boot():
        found.append("turn off Secure Boot")
    if not (system.SYS / "firmware" / "efi").is_dir():
        found.append("start the machine in UEFI mode, not in legacy mode")
    return found


def has_bmc() -> bool:
    """A management controller (BMC): its device is there only with the driver loaded, the firmware's
    own table names it always."""
    devices = (system.ROOT / "dev" / name for name in ("ipmi0", "ipmi/0", "ipmidev/0"))
    return any(device.exists() for device in devices) or "IPMI Device Information" in (
        system.output("dmidecode", "-t", "38") or ""
    )


def running() -> list[str]:
    """How much else runs here, without names."""
    names = system.processes()
    machines = sum(name.startswith(("qemu-system", "chutes-td")) for name in names)
    containers = sum(name.startswith(("containerd-shim", "conmon")) for name in names)
    apps = system.output("nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader") or ""
    counts = (
        (machines, "virtual machine", ""),
        (containers, "container", ""),
        (len(set(apps.split())), "program", " on the GPUs"),
    )
    return [
        f"{count} {name}{'s' if count > 1 else ''}{where}" for count, name, where in counts if count
    ]


def ubuntu_name() -> str:
    fields = dict(
        line.split("=", 1)
        for line in system.read(system.ROOT / "etc" / "os-release").splitlines()
        if "=" in line
    )
    return f"{fields.get('NAME', 'unknown')} {fields.get('VERSION_ID', '')}".replace(
        '"', ""
    ).strip()


def refusal(vendor: str) -> str | None:
    if system.output("systemd-detect-virt", "--vm") is not None:
        return "This is a virtual machine. Chutes needs the whole server."
    if not gpus():
        return (
            "No NVIDIA GPU is visible. `lspci -d 10de:` must list every GPU: check the cards and "
            "the PCIe settings in the BIOS."
        )
    if vendor not in {"GenuineIntel", "AuthenticAMD"}:
        return "The processor is from neither Intel nor AMD. Chutes can't use this machine."
    return None


def look() -> Machine:
    log = system.kernel_log()
    vendor = cpu_field("vendor_id")
    keys = tdx_keys() if vendor == "GenuineIntel" else None
    tdx = tdx_state(log, keys) if vendor == "GenuineIntel" else "none"
    if vendor == "AuthenticAMD":
        tdx = amd_state()
    memory = re.search(r"^MemTotal:\s+(\d+) kB", system.read(system.PROC / "meminfo"), re.MULTILINE)
    name = re.sub(r"\((?:R|TM)\)|\s+CPU\b", "", cpu_field("model name"), flags=re.IGNORECASE)
    return Machine(
        gpu_ids=[system.read(gpu / "device").removeprefix("0x") for gpu in gpus()],
        processor=" ".join(name.split()).title() if name.isupper() else " ".join(name.split()),
        processors=sockets(),
        threads=len(
            re.findall(r"^processor\s*:", system.read(system.PROC / "cpuinfo"), re.MULTILINE)
        ),
        memory_gib=int(memory.group(1)) // 1024**2 if memory else 0,
        ubuntu=ubuntu_name(),
        kernel=os.uname().release,
        disks=disks(),
        tdx=tdx,
        bios=bios_changes(tdx, log) if tdx != "none" else [],
        bmc=has_bmc(),
        running=running(),
        root=under_ubuntu(lsblk()),
        refusal=refusal(vendor),
        keys=keys,
        registers=(system.ROOT / REGISTERS).exists(),
    )


def in_brackets(machine: Machine) -> str:
    """What the processor's register showed, when the answer comes from there."""
    if machine.amd or machine.tdx not in {"bios", "bios-only"} or machine.keys is None:
        return ""
    return f" (the processor has {machine.keys} keys for it)"


def describe(machine: Machine, folders: bool = True) -> list[str]:
    """The machine in a few lines. `folders` is for the owner's own screen: see Disk.says."""
    states = {
        "ready": "ready",
        "options": "on in the BIOS, off in Ubuntu",
        "set": "on in the BIOS, off in Ubuntu until it starts with the new options",
        "still-off": "on in the BIOS and in Ubuntu's start options, but off",
        "bios": "off",
        "bios-only": "on in the BIOS. This Ubuntu can't use it, and Chutes' own system can",
        "ubuntu": "can't tell",
        "none": "not on this processor",
        "amd-ready": "ready",
        "amd-off": "off, or can't be seen from this Ubuntu",
    }
    lines = [
        f"GPUs        {machine.gpu_text()}",
        f"Processors  {machine.processors} x {machine.processor}, {machine.threads} threads",
        f"Memory      {machine.memory_gib} GiB",
        f"System      {machine.ubuntu}, kernel {machine.kernel}",
        f"{'SEV-SNP' if machine.amd else 'Intel TDX':<11} {states[machine.tdx]}{in_brackets(machine)}",
        "Console     "
        + ("the server has a management controller (BMC)" if machine.bmc else "no BMC found"),
        f"Running     {', '.join(machine.running) or 'nothing else found'}",
    ]
    for number, disk in enumerate(machine.disks):
        label = "Disks" if number == 0 else ""
        lines.append(
            f"{label:<11} {disk.name}  {size_text(disk.size)}  {disk.model}  ({disk.says(folders)})"
        )
    return lines
