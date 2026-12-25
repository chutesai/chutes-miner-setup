"""Which lines of the kernel's log Chutes gets to read: only those in the forms below.

A kernel log can name programs, hosts, people and parts. So nothing is searched for and cut out of it.
A line is sent when all of it has one of these forms, in which only numbers and a few fixed words are
open. Of all other lines only their number is sent. The machine's owner can read every one of them:
sudo journalctl -k -b -1
"""

from __future__ import annotations

import re
from collections import Counter

MOST_LINES = 200
# What can stand in the open places of a form.
OPEN = {
    "n": r"-?[0-9]+",
    "x": r"(?:0x)?[0-9a-f]+",
    "pci": r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]",
    "disk": r"(?:nvme[0-9]+n[0-9]+|[sv]d[a-z]{1,2}|md[0-9]+)",
    # A place in the code of the kernel or of one of these drivers.
    "function": r"[A-Za-z_][A-Za-z0-9_.]*\+0x[0-9a-f]+/0x[0-9a-f]+"
    r"(?: \[(?:nvidia(?:_uvm|_drm|_modeset)?|kvm(?:_intel)?|vfio(?:_pci|_pci_core|_iommu_type1)?|"
    r"iommufd|irqbypass|nvme(?:_core)?|raid1|md_mod)\])?",
    "driver": r"(?:pcieport|nvidia|vfio-pci|nvme)",
    "severity": r"(?:Multiple )?(?:Correctable|Corrected|Uncorrectable \((?:Non-Fatal|Fatal)\))",
    "access": r"\((?:READ|WRITE|FLUSH|DISCARD|WRITE_ZEROES)\)",
    "panic": r"(?:Fatal exception(?: in interrupt)?|Fatal machine check|Hard LOCKUP|"
    r"softlockup: hung tasks|hung_task: blocked tasks|sysrq triggered crash|"
    r"Attempted to kill init! exitcode=0x[0-9a-f]+)",
}
FORMS = """
virt/tdx: BIOS enabled: private KeyID range [{n}, {n})
virt/tdx: module initialized
virt/tdx: module not loaded
virt/tdx: module initialization failed ({n})
virt/tdx: {n} KB allocated for PAMT
virt/tdx: Disable ACPI S3. Turn off TDX in the BIOS to use ACPI S3.
virt/tdx: frame pointer (RBP) clobber bug present, upgrade TDX module
virt/tdx: initialization failed: Hibernation support is enabled
virt/tdx: initialization failed: too few private KeyIDs available.
virt/tdx: initialization failed: TDMRs exhausted.
virt/tdx: SEAMCALL ({x}) failed: {x}
virt/tdx: RCX {x} RDX {x} R08 {x}
virt/tdx: R09 {x} R10 {x} R11 {x}
x86/mktme: BIOS enabled: x86_phys_bits reduced by {n}
x86/tme: enabled by BIOS
x86/tme: not enabled by BIOS
kvm_intel: APICv is required for TDX
kvm_intel: EPT is required for TDX
kvm_intel: Self-snoop is required for TDX
kvm_intel: TDP MMU and MMIO caching and EPT A/D bit is required for TDX
kvm_intel: Disable TDX: MAX_VCPU_PER_TD ({n}) smaller than number of logical CPUs ({n}).
kvm_intel: tdx: MOVDIR64B is required for TDX
kvm_intel: tdx: OSXSAVE is required for TDX
kvm_intel: tdx: no TDX private KeyIDs available
kvm_intel: tdx: tdx requires kvm.enable_virt_at_load=1
DMAR: Initialization failed
DMAR: DRHD: handling fault status reg {x}
Kernel panic - not syncing: {panic}
BUG: kernel NULL pointer dereference, address: {x}
BUG: unable to handle page fault for address: {x}
watchdog: CPU{n}: Watchdog detected hard LOCKUP on cpu {n}
Call Trace:
RIP: 0010:{function}
{function}
? {function}
------------[ cut here ]------------
---[ end trace {x} ]---
mce: [Hardware Error]: Machine check events logged
mce: [Hardware Error]: CPU {n}: Machine Check: {x} Bank {n}: {x}
mce: [Hardware Error]: CPU {n}: Machine Check Exception: {x} Bank {n}: {x}
pcieport {pci}: AER: {severity} error message received from {pci}
pcieport {pci}: AER: device recovery successful
pcieport {pci}: AER: device recovery failed
{driver} {pci}: AER: can't recover (no error_detected callback)
nvme nvme{n}: controller is down; will reset: CSTS={x}, PCI_STATUS={x}
nvme nvme{n}: I/O tag {n} ({x}) QID {n} timeout, completion polled
nvme nvme{n}: I/O tag {n} ({x}) QID {n} timeout, disable controller
I/O error, dev {disk}, sector {n} op {x}:{access} flags {x} phys_seg {n} prio class {n}
Buffer I/O error on dev {disk}, logical block {n}
reboot: Restarting system
reboot: Power down
reboot: System halted
reboot: machine restart
"""
# Words that make a line worth asking the owner about.
TROUBLE = re.compile(r"(?i)tdx|error|fail|panic|\boops\b|\bbug\b|lockup|blocked for|\bfault")
XID = re.compile(r"NVRM: Xid \(PCI:[0-9a-f:.]+\): ([0-9]{1,3}),")


def pattern(form: str) -> str:
    parts = re.split(r"\{(\w+)\}", form)
    return "".join(OPEN[part] if n % 2 else re.escape(part) for n, part in enumerate(parts))


KNOWN = re.compile("|".join(pattern(form) for form in FORMS.strip().splitlines()))


def news(log: str) -> list[str]:
    """What is sent of a kernel log: its lines in known forms, the last MOST_LINES of them, and how
    many others there are. Of NVIDIA's errors, whose lines name the program, the number is sent."""
    lines = [line.strip() for line in log.splitlines() if line.strip()]
    others = [line for line in lines if not KNOWN.fullmatch(line)]
    shown = [line for line in lines if KNOWN.fullmatch(line)][-MOST_LINES:]
    odd = sum(bool(TROUBLE.search(line)) for line in others)
    errors = Counter(match.group(1) for line in others if (match := XID.match(line)))
    if errors:
        counts = ", ".join(f"{number} ({count}x)" for number, count in sorted(errors.items()))
        shown.append(f"NVIDIA errors (Xid): {counts}")
    hidden = len(lines) - len(shown) + bool(errors)
    return [*shown, f"{hidden} lines not shown, {odd} of them with a word like error, panic or TDX"]
