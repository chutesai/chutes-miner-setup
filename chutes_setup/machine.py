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
MIN_DATA_DISK_BYTES = 100 * 1024**3
SECURE_BOOT = "SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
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
    columns = "NAME,KNAME,TYPE,SIZE,MODEL,SERIAL,TRAN,ROTA,RM,RO,FSTYPE,MOUNTPOINTS"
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


def disks() -> list[Disk]:
    found = []
    for node in lsblk():
        parts = below(node)
        mounts = {m for each in [node, *parts] for m in each.get("mountpoints") or [] if m}
        disk = Disk(
            name=node["kname"],
            size=int(node["size"]),
            model=(node.get("model") or "").strip() or "disk",
            serial=(node.get("serial") or "").strip(),
            volumes={part["kname"] for part in parts if part.get("type") != "part"},
            mounts=mounts,
            empty=not parts and not node.get("fstype") and not mounts,
            spinning=node.get("rota") in (True, "1"),
        )
        # lsblk has true/false, and "0"/"1" in older versions.
        if disk.mounts & SYSTEM_MOUNTS:
            disk.kept = "Ubuntu is here"
        elif node.get("rm") in (True, "1") or node.get("tran") == "usb":
            disk.kept = "removable"
        elif node.get("ro") in (True, "1"):
            disk.kept = "read-only"
        elif disk.size < MIN_DATA_DISK_BYTES:
            disk.kept = "too small"
        found.append(disk)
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


def tdx_state(log: str) -> str:
    """ready, options (only Ubuntu's start options are missing), set (they are in the start menu, but
    the machine started without them), still-off (it runs with them), bios (off there), or ubuntu
    (this kernel can't use TDX, and doesn't show whether the BIOS has it on)."""
    switch = system.SYS / "module" / "kvm_intel" / "parameters" / "tdx"
    groups = system.SYS / "kernel" / "iommu_groups"
    if system.read(switch) in {"Y", "1"} and groups.is_dir() and any(groups.iterdir()):
        return "ready"
    parameters = system.output("modinfo", "-F", "parm", "kvm_intel") or ""
    if not switch.exists() and "tdx:" not in parameters:
        return "ubuntu"
    if "tdx_host_platform" not in cpu_field("flags").split() and (
        "virt/tdx: BIOS enabled" not in log
    ):
        return "bios"
    if set(KERNEL_OPTIONS) <= set(system.read(system.PROC / "cmdline").split()):
        return "still-off"
    return "set" if (system.ROOT / START_OPTIONS).exists() else "options"


def split_processors() -> bool:
    """SNC (Sub-NUMA Clustering) shows each processor as two or more; Chutes needs it whole."""
    nodes = list((system.SYS / "devices" / "system" / "node").glob("node[0-9]*"))
    return len(nodes) > max(sockets(), 1)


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
    # Why Chutes can't use this machine at all.
    refusal: str | None = None

    def gpu_text(self) -> str:
        if not self.gpu_ids:
            return "none"
        names = [GPU_NAMES.get(gpu, f"NVIDIA GPU with id {gpu}") for gpu in self.gpu_ids]
        return ", ".join(f"{names.count(name)} x {name}" for name in dict.fromkeys(names))

    def result(self) -> str:
        """refused, owner (something only the owner can change), kernel-options, unclear (Chutes has
        to find out why TDX is off), or ready."""
        if self.refusal:
            return "refused"
        if self.bios or self.tdx in {"bios", "ubuntu", "set", "none"}:
            return "owner"
        return {"options": "kernel-options", "still-off": "unclear"}.get(self.tdx, "ready")

    def changes(self) -> list[str]:
        """What has to change before Chutes can use the machine, as short sentences."""
        found = []
        if self.tdx == "ubuntu":
            found.append(
                f"Install Ubuntu 26.04. This one ({self.ubuntu}, kernel {self.kernel}) can't use "
                "Intel TDX."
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
        tdx in {"options", "set", "still-off"}
        and not (system.SYS / "firmware/acpi/tables/DMAR").exists()
    ):
        found.append("turn on VT-d")
    if split_processors():
        found.append("turn off SNC (Sub-NUMA Clustering)")
    if short_addresses(log):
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
    if vendor != "GenuineIntel":
        return (
            "The processor isn't from Intel, and this version prepares only Intel machines. Tell "
            "Chutes what you have."
        )
    return None


def look() -> Machine:
    log = system.kernel_log()
    vendor = cpu_field("vendor_id")
    tdx = tdx_state(log) if vendor == "GenuineIntel" else "none"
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
        bios=bios_changes(tdx, log) if vendor == "GenuineIntel" else [],
        bmc=has_bmc(),
        running=running(),
        refusal=refusal(vendor),
    )


def describe(machine: Machine, folders: bool = True) -> list[str]:
    """The machine in a few lines. `folders` is for the owner's own screen: see Disk.says."""
    states = {
        "ready": "ready",
        "options": "on in the BIOS, off in Ubuntu",
        "set": "on in the BIOS, off in Ubuntu until it starts with the new options",
        "still-off": "on in the BIOS and in Ubuntu's start options, but off",
        "bios": "off",
        "ubuntu": "can't be seen from this Ubuntu",
        "none": "not on this processor",
    }
    lines = [
        f"GPUs        {machine.gpu_text()}",
        f"Processors  {machine.processors} x {machine.processor}, {machine.threads} threads",
        f"Memory      {machine.memory_gib} GiB",
        f"System      {machine.ubuntu}, kernel {machine.kernel}",
        f"Intel TDX   {states[machine.tdx]}",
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
