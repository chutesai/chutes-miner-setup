"""The full description of a machine, for Chutes to prepare its type.

Read-only: it changes no setting, resets no device, loads no module and sends nothing. The names (C1,
G2, ...) are the field list Chutes' tools read.

Left out: hostname, addresses, MAC, gateway, DNS, user names, keys, serial numbers, UUIDs and the
BMC's address. Lines from tools and the kernel log pass only through the allow-lists below.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from chutes_setup import VERSION, machine, system

# Kernel options worth knowing; any other option on the command line stays out.
KERNEL_OPTION = re.compile(
    r"^(?:(?:intel_|amd_)?iommu|kvm_intel\.\w+|kvm_amd\.\w+|kvm\.\w+|nohibernate|mem_encrypt|"
    r"pcie_acs_override|pci|console|nosmt|mitigations|default_hugepagesz|hugepagesz|hugepages|"
    r"modprobe\.blacklist|nvidia[\w.-]*|vfio[\w.-]*)(?:=|$)"
)
TDX_LOG = re.compile(r"(?i)virt/tdx|x86/tme|mktme|sgx: EPC")
SNP_LOG = re.compile(r"SEV-SNP: |SEV supported: |SEV-ES supported: |kvm_amd: SEV|ccp .*SEV")
DIMM = re.compile(r"^\s+(?:Size|Locator|Configured Memory Speed|Part Number):")
BMC = re.compile(r"^(?:Manufacturer Name|Product Name|Firmware Revision)\s*:")
DMI_FIELDS = (
    "sys_vendor",
    "product_name",
    "board_vendor",
    "board_name",
    "board_version",
    "bios_vendor",
    "bios_version",
    "bios_date",
)


class Unavailable(Exception):
    """This fact can't be read here (tool missing, no rights, other hardware)."""


def tool(*argv: str) -> str:
    text = system.output(*argv)
    if text is None:
        raise Unavailable
    return text


def file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        raise Unavailable from None


def lines(text: str, wanted: re.Pattern[str]) -> list[str]:
    found = [line.strip() for line in text.splitlines() if wanted.search(line)]
    if not found:
        raise Unavailable
    return found


def cpu(name: str) -> str:
    value = machine.cpu_field(name)
    if not value:
        raise Unavailable
    return value


def hexadecimal(device: Path, name: str) -> str:
    return file(device / name).removeprefix("0x")


# ---------------------------------------------------------------- the facts


def processor() -> dict[str, Any]:
    return {
        "vendor": cpu("vendor_id"),
        "family": int(cpu("cpu family")),
        "model": int(cpu("model")),
        "stepping": int(cpu("stepping")),
        "name": cpu("model name"),
    }


def topology() -> dict[str, int]:
    fields = {
        entry["field"].rstrip(":"): entry.get("data")
        for entry in json.loads(tool("lscpu", "-J"))["lscpu"]
    }
    return {
        "sockets": int(fields["Socket(s)"]),
        "cores_per_socket": int(fields["Core(s) per socket"]),
        "threads_per_core": int(fields["Thread(s) per core"]),
        "threads": int(fields["CPU(s)"]),
    }


def numa_nodes() -> list[dict[str, Any]]:
    root = system.SYS / "devices" / "system" / "node"
    found = []
    for node in sorted(root.glob("node[0-9]*"), key=lambda path: int(path.name[4:])):
        memory = re.search(r"MemTotal:\s+(\d+) kB", file(node / "meminfo"))
        found.append(
            {
                "node": int(node.name[4:]),
                "cpus": file(node / "cpulist"),
                "memory_kib": int(memory.group(1)) if memory else 0,
            }
        )
    if not found:
        raise Unavailable
    return found


def address_bits() -> dict[str, int]:
    match = re.match(r"(\d+) bits physical, (\d+) bits virtual", cpu("address sizes"))
    if match is None:
        raise Unavailable
    return {"physical": int(match.group(1)), "virtual": int(match.group(2))}


def memory() -> dict[str, int]:
    match = re.search(r"^MemTotal:\s+(\d+) kB", file(system.PROC / "meminfo"), re.MULTILINE)
    if match is None:
        raise Unavailable
    return {"memory_kib": int(match.group(1))}


def kernel_options() -> list[str]:
    """The options of the running kernel that KERNEL_OPTION allows."""
    return [
        option for option in file(system.PROC / "cmdline").split() if KERNEL_OPTION.match(option)
    ]


def ubuntu() -> dict[str, Any]:
    release = dict(
        line.split("=", 1)
        for line in file(system.ROOT / "etc" / "os-release").splitlines()
        if "=" in line
    )
    return {
        "os": f"{release.get('ID', '?')} {release.get('VERSION_ID', '?')}".replace('"', ""),
        "kernel": os.uname().release,
        "options": kernel_options(),
    }


def tdx_registers() -> dict[str, str]:
    return {
        register: tool("rdmsr", "-p0", register).strip()
        for register in ("0x982", "0x981", "0x87", "0x1401", "0x3a")
    }


def gpu_ids() -> list[dict[str, Any]]:
    names = ("vendor", "device", "subsystem_vendor", "subsystem_device", "class", "revision")
    return [
        {"address": gpu.name, **{name: hexadecimal(gpu, name) for name in names}}
        for gpu in machine.gpus()
    ]


def bars(resource: str) -> list[dict[str, Any]]:
    """The six BARs of a PCI `resource` file: size and kind, unused ones left out."""
    found = []
    for index, line in enumerate(resource.splitlines()[:6]):
        start, end, flags = (int(value, 16) for value in line.split())
        if end == 0:
            continue
        if flags & 0x100:
            kind = "io32"
        else:
            kind = ("mem64" if flags & 0x100000 else "mem32") + ("p" if flags & 0x2000 else "")
        found.append({"index": index, "bytes": end - start + 1, "kind": kind})
    return found


def isolation(device: Path) -> dict[str, Any]:
    group = device / "iommu_group"
    if not group.exists():
        return {"address": device.name, "group": None, "members": []}
    target = group.resolve()
    members = sorted(entry.name for entry in (target / "devices").iterdir())
    return {"address": device.name, "group": target.name, "members": members}


def pci_paths() -> dict[str, Any]:
    names = ("max_link_speed", "max_link_width", "current_link_speed", "current_link_width")
    links = [
        {
            "address": gpu.name,
            "path": [part for part in gpu.resolve().parts if re.match(r"(?:pci)?0000:", part)],
            **{name: system.read(gpu / name, "unavailable") for name in names},
        }
        for gpu in machine.gpus()
    ]
    return {"links": links, "tree": tool("lspci", "-tv").splitlines()}


def short_address(bus: str) -> str:
    """nvidia-smi's 00000000:1B:00.0 as the kernel's 0000:1b:00.0."""
    domain, _, rest = bus.lower().partition(":")
    return f"{domain[-4:]}:{rest}"


def gpu_firmware() -> dict[str, Any]:
    part_numbers: dict[str, str] = {}
    address = ""
    for line in tool("nvidia-smi", "-q").splitlines():
        if match := re.match(r"GPU ([0-9A-Fa-f]+:[0-9A-Fa-f:.]+)$", line):
            address = short_address(match.group(1))
        elif match := re.match(r"\s+(?:GPU|Board) Part Number\s*:\s*(\S.*)$", line):
            part_numbers.setdefault(address, match.group(1).strip())
    query = "pci.bus_id,name,memory.total,vbios_version,ecc.mode.current,ecc.mode.pending,driver_version"
    driver, found = "unavailable", []
    text = tool("nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits")
    for line in text.splitlines():
        bus, name, size, vbios, ecc, ecc_next, driver = (v.strip() for v in line.split(","))
        found.append(
            {
                "address": short_address(bus),
                "name": name,
                "memory_mib": int(size),
                "vbios": vbios,
                "ecc": ecc,
                "ecc_after_restart": ecc_next,
                "part_number": part_numbers.get(short_address(bus), "unavailable"),
            }
        )
    if not found:
        raise Unavailable
    return {"driver": driver, "gpus": found}


def drivers() -> list[dict[str, Any]]:
    return [
        {
            "address": device.name,
            "driver": (device / "driver").resolve().name if (device / "driver").exists() else None,
        }
        for device in machine.gpus() + machine.switches()
    ]


def gpu_health() -> dict[str, Any]:
    counters = "ecc.errors.uncorrected.aggregate.total,retired_pages.pending"
    rows = "remapped_rows.pending,remapped_rows.failure"
    return {
        "ecc_and_retired_pages": tool(
            "nvidia-smi", f"--query-gpu={counters}", "--format=csv"
        ).splitlines(),
        "remapped_rows": tool(
            "nvidia-smi", f"--query-remapped-rows={rows}", "--format=csv"
        ).splitlines(),
        "xid_errors": system.kernel_log().count("NVRM: Xid"),
    }


def switch_bridges() -> list[dict[str, Any]]:
    """ConnectX functions that manage the NVSwitches (their VPD says so)."""
    return [
        {"address": card.name, "node": int(file(card / "numa_node"))}
        for card in machine.pci_devices("0x15b3", "0x0207")
        if "SMDL=SW_MNG" in tool("lspci", "-vv", "-s", card.name)
    ]


def nvswitches() -> list[dict[str, Any]]:
    return [
        {
            "address": switch.name,
            "device": hexadecimal(switch, "device"),
            "node": int(file(switch / "numa_node")),
            "group": isolation(switch)["group"],
            "bars": bars(file(switch / "resource")),
            "methods": file(switch / "reset_method").split(),
        }
        for switch in machine.switches()
    ]


def boot_kind(name: str) -> str:
    """What a boot entry starts. Its own name can hold a disk's serial number or a card's address."""
    kinds = {
        "ubuntu": r"ubuntu",
        "network": r"\b(?:nic|pxe|network|ipv4|ipv6|http|lan|ethernet)\b",
        "disk": r"\b(?:nvme|ssd|sata|disk|drive|hard|hd)\b",
        "removable": r"\b(?:usb|cd|dvd|virtual)\b",
    }
    return next((kind for kind, word in kinds.items() if re.search(word, name.lower())), "other")


def boot_order() -> dict[str, Any]:
    order, current, entries = [], None, {}
    for line in tool("efibootmgr").splitlines():
        name, _, value = line.partition(":")
        if name == "BootOrder":
            order = value.strip().split(",")
        elif name == "BootCurrent":
            current = value.strip()
        elif match := re.match(r"Boot([0-9A-Fa-f]{4})\*?\s+(.*)$", line):
            entries[match.group(1).upper()] = boot_kind(match.group(2).split("\t")[0])
    if not order:
        raise Unavailable
    return {"order": order, "current": current, "entries": entries}


def disks() -> list[dict[str, Any]]:
    """Every disk and what is on it, without serial numbers, volume names or private paths."""

    def mounted(node: dict[str, Any]) -> list[str]:
        points = [point for point in node.get("mountpoints") or [] if point]
        return sorted({p if p in machine.SYSTEM_MOUNTS else "other" for p in points})

    return [
        {
            "name": node["kname"],
            "bytes": node["size"],
            "model": (node.get("model") or "").strip(),
            "connection": node.get("tran"),
            "rotating": node.get("rota"),
            "filesystem": node.get("fstype"),
            "holds": [
                {
                    "type": part.get("type"),
                    "bytes": part.get("size"),
                    "filesystem": part.get("fstype"),
                    "mounted": mounted(part),
                }
                for part in machine.below(node)
            ],
        }
        for node in machine.lsblk()
    ]


def free_space() -> dict[str, int]:
    places = {name: system.ROOT / name.lstrip("/") for name in ("/", "/boot", "/boot/efi")}
    return {name: shutil.disk_usage(path).free for name, path in places.items() if path.is_dir()}


def uplink() -> tuple[dict[str, Any], dict[str, Any]]:
    """The way out to the internet and its interface with addresses, as `ip` gives them. The kernel is asked for the way to one
    address (nothing is sent there): a tunnel can take everything over without being the default route."""
    routes = json.loads(tool("ip", "-j", "-4", "route", "get", "8.8.8.8"))
    if not routes:
        raise Unavailable
    return routes[0], json.loads(
        tool("ip", "-j", "-d", "address", "show", "dev", routes[0]["dev"])
    )[0]


def tunnel(link: dict[str, Any]) -> dict[str, Any] | None:
    """The WireGuard tunnel that is this machine's way out: its far ends, and the card and gateway below it. Never a key."""
    name = link["ifname"]
    if (link.get("linkinfo") or {}).get("info_kind") != "wireguard":
        return None
    mark = tool("wg", "show", name, "fwmark").strip()
    far, cards = [], {}
    for line in tool("wg", "show", name, "endpoints").splitlines():
        address = line.split()[-1].rpartition(":")[0]
        if not re.fullmatch(r"[0-9.]+", address):
            raise Unavailable  # no far end yet, or over IPv6
        marked = () if mark == "off" else ("mark", mark)
        way = json.loads(tool("ip", "-j", "-4", "route", "get", address, *marked))[0]
        far.append({"address": address, "dev": way["dev"], "gateway": way.get("gateway")})
        cards[way["dev"]] = json.loads(
            tool("ip", "-j", "-d", "address", "show", "dev", way["dev"])
        )[0]
    if not far or name in cards:
        raise Unavailable
    return {"name": name, "far": far, "cards": list(cards.values())}


def uplink_card() -> dict[str, str]:
    device = system.SYS / "class" / "net" / uplink()[0]["dev"] / "device"
    if not device.exists():
        raise Unavailable  # a bond or bridge has no card of its own; N2 says so
    target = device.resolve()
    return {
        "vendor": hexadecimal(target, "vendor"),
        "device": hexadecimal(target, "device"),
        "driver": (target / "driver").resolve().name,
    }


def uplink_kind() -> dict[str, Any]:
    _route, link = uplink()
    dynamic = any(address.get("dynamic") for address in link.get("addr_info", []))
    kind = (link.get("linkinfo") or {}).get("info_kind") or "card"
    return {"kind": kind, "address": "dhcp" if dynamic else "static"}


def bmc() -> dict[str, Any]:
    try:
        details = lines(tool("ipmitool", "mc", "info"), BMC)
    except Unavailable:
        details = []
    return {"device": (system.ROOT / "dev" / "ipmi0").exists(), "details": details}


def host_software() -> list[str]:
    found = [tool("qemu-system-x86_64", "--version").splitlines()[0]]
    for name in ("ovmf", "ovmf-inteltdx"):
        if version := system.output("dpkg-query", "-W", "-f=${Package} ${Version}", name):
            found.append(version)
    return found


FACTS: dict[str, Callable[[], Any]] = {
    "C1": processor,
    "C2": lambda: cpu("microcode"),
    "C3": topology,
    "C4": numa_nodes,
    "C5": address_bits,
    "C6": memory,
    "C7": lambda: lines(tool("dmidecode", "-t", "17"), DIMM),
    "C8": lambda: {
        name: system.read(system.SYS / "class/dmi/id" / name, "unavailable") for name in DMI_FIELDS
    },
    "C10": ubuntu,
    "T1": lambda: {
        "tdx": file(system.SYS / "module" / "kvm_intel" / "parameters" / "tdx") in {"Y", "1"}
    },
    "T2": lambda: lines(system.kernel_log(), TDX_LOG),
    "T3": lambda: [
        flag
        for flag in ("tdx_host_platform", "sgx", "sgx_lc", "tme")
        if flag in cpu("flags").split()
    ],
    "T4": tdx_registers,
    "A1": lambda: {
        "sev_snp": file(system.SYS / "module" / "kvm_amd" / "parameters" / "sev_snp") in {"Y", "1"},
        "flags": [f for f in ("sme", "sev", "sev_es", "sev_snp") if f in cpu("flags").split()],
    },
    "A2": lambda: lines(system.kernel_log(), SNP_LOG),
    "T5": lambda: {unit: system.unit_active(unit) for unit in ("qgsd", "pccs")},
    "G1": gpu_ids,
    "G2": lambda: [
        {"address": gpu.name, "bars": bars(file(gpu / "resource"))} for gpu in machine.gpus()
    ],
    "G3": lambda: [
        {"address": gpu.name, "node": int(file(gpu / "numa_node"))} for gpu in machine.gpus()
    ],
    "G4": lambda: [isolation(gpu) for gpu in machine.gpus()],
    "G5": lambda: [
        {"address": gpu.name, "methods": file(gpu / "reset_method").split()}
        for gpu in machine.gpus()
    ],
    "G6": pci_paths,
    "G7": gpu_firmware,
    "G9": drivers,
    "G10": gpu_health,
    "H1": switch_bridges,
    "H2": lambda: [
        {
            "address": card.name,
            "class": hexadecimal(card, "class"),
            "device": hexadecimal(card, "device"),
        }
        for card in machine.pci_devices("0x15b3", "0x02")
    ],
    "H6": lambda: tool("nvidia-smi", "topo", "-m").splitlines(),
    "S1": nvswitches,
    "B1": lambda: {
        "uefi": (system.SYS / "firmware" / "efi").is_dir(),
        "secure_boot": machine.secure_boot(),
    },
    "B2": boot_order,
    "B4": free_space,
    "B5": disks,
    "N1": uplink_card,
    "N2": uplink_kind,
    "I1": bmc,
    "I2": lambda: tool("ipmitool", "mc", "watchdog", "get").splitlines(),
    "W1": lambda: sum(name.startswith("qemu-system") for name in system.processes()),
    "W3": host_software,
    "W4": machine.running,
}


def private_values() -> set[str]:
    """This machine's disk serial numbers and network addresses, to look for in every fact."""
    found = {(node.get("serial") or "").strip() for node in machine.lsblk()}
    for link in json.loads(system.output("ip", "-j", "address", "show") or "[]"):
        found.add(link.get("address") or "")
        found |= {item.get("local") or "" for item in link.get("addr_info", [])}
    return {
        value
        for value in found
        if len(value) > 5 and value not in {"127.0.0.1", "00:00:00:00:00:00"}
    }


def collect() -> dict[str, Any]:
    document: dict[str, Any] = {
        "schema": "chutes.machine-survey",
        "version": 1,
        "tool_version": f"chutes-setup {VERSION}",
        "collected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "root": os.geteuid() == 0,
        "unavailable": [],
    }
    private = private_values()
    for name, read in FACTS.items():
        try:
            value = read()
            if any(secret in json.dumps(value) for secret in private):
                raise Unavailable
            document[name] = value
        except (Unavailable, OSError, ValueError, KeyError, IndexError, TypeError):
            document["unavailable"].append(name)
    return document
