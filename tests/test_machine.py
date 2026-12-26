"""What the machine is, what has to change, and that the description holds nothing private."""

import itertools
import json

import pytest
from chutes_setup import access, kernel, machine, report, survey, system
from conftest import HOST_KEY, LOG, PRIVATE, cpuinfo


def test_a_ready_machine_hears_no_word_about_the_bios(box):
    found = machine.look()
    assert found.result() == "ready" and found.changes() == []
    text = "\n".join(machine.describe(found))
    assert "8 x NVIDIA RTX PRO 6000 Server Edition" in text
    assert "2 x Intel Xeon Gold 6530, 128 threads" in text
    assert "Intel TDX   ready" in text and "BIOS" not in text


def test_start_options_are_the_only_thing_missing(box):
    box.tdx_off()
    found = machine.look()
    assert found.result() == "kernel-options"
    assert len(found.changes()) == 1 and "Chutes can do this for you" in found.changes()[0]


def test_tdx_off_in_the_bios_and_an_ubuntu_that_cannot_tell(box):
    box.tdx_off()
    box.tools["dmesg"] = LOG.replace("virt/tdx: BIOS enabled", "virt/tdx: nothing")
    found = machine.look()
    assert found.result() == "owner" and "turn on Intel TDX" in found.changes()[0]
    # A kernel without TDX for KVM can't say what the BIOS has, and the register can't be read: only Ubuntu is named.
    (box.sys / "module/kvm_intel/parameters/tdx").unlink()
    (box.root / machine.REGISTERS).mkdir(parents=True)  # reading it is an error
    box.tools["modinfo"] = "nested:bool\n"
    found = machine.look()
    assert found.result() == "owner"
    assert len(found.changes()) == 1 and "install Ubuntu 26.04" in found.changes()[0]


@pytest.mark.parametrize("version", ["24.04", "22.04"])
def test_the_processor_says_whether_tdx_is_on_when_the_kernel_cannot(box, capsys, version):
    # On: the machine is ready for Chutes' own system, whatever this kernel can do.
    box.old_ubuntu(version, 32)
    found = machine.look()
    assert (found.tdx, found.keys, found.result(), found.changes()) == (
        "bios-only",
        32,
        "ready",
        [],
    )
    shown = "\n".join(machine.describe(found))
    assert "on in the BIOS" in shown and "(the processor has 32 keys for it)" in shown
    # Off: the BIOS, and not another Ubuntu.
    box.old_ubuntu(version, 0)
    found = machine.look()
    assert (found.tdx, found.keys, found.result()) == ("bios", 0, "owner")
    assert "turn on Intel TDX" in found.changes()[0] and "Install" not in "".join(found.changes())
    assert "off (the processor has 0 keys for it)" in "\n".join(machine.describe(found))
    # The kernel's module for it isn't loaded: one short command, and no new kernel.
    box.old_ubuntu(version, None)
    (said,) = machine.look().changes()
    assert "can't tell whether Intel TDX is on" in said and said.endswith("Run: sudo modprobe msr")
    assert "apt install" not in said and "Ubuntu 26.04" not in said
    # Not readable: it says so, and guesses nothing.
    (box.root / machine.REGISTERS).mkdir()  # reading it is an error
    found = machine.look()
    assert (found.tdx, found.keys, found.result()) == ("ubuntu", None, "owner")
    (said,) = found.changes()
    assert "This program can't tell whether Intel TDX is on" in said and "can't be read" in said
    assert "modprobe" not in said and "off in the BIOS, or this processor doesn't have it" in said
    assert ("sudo apt install linux-generic-hwe-24.04" in said) == (version == "24.04")
    assert "can't tell" in "\n".join(machine.describe(found)) and "keys for it" not in "\n".join(
        machine.describe(found)
    )
    access.why()
    assert "register 0x87: can't be read" in capsys.readouterr().out


def test_a_register_that_is_cut_off_or_refused_tells_nothing(box):
    register = box.root / "dev/cpu/0/msr"
    assert machine.tdx_keys() is None
    register.parent.mkdir(parents=True)
    register.write_bytes(bytes(0x87) + b"\x00\x00\x00")
    assert machine.tdx_keys() is None
    register.unlink()
    register.mkdir()  # reading it is an error, as on a processor without the register
    assert machine.tdx_keys() is None


def test_the_register_never_overrules_a_kernel_that_knows(box):
    register = box.root / "dev/cpu/0/msr"
    register.parent.mkdir(parents=True)
    register.write_bytes(bytes(0x87) + bytes(8))
    assert (machine.look().tdx, machine.look().keys) == ("ready", 0)
    assert "keys for it" not in "\n".join(machine.describe(machine.look()))


def test_options_that_did_not_take_effect_are_the_owners_and_not_asked_for_again(box, capsys):
    box.tdx_off()
    box.put(box.root / access.START_OPTIONS, "GRUB_CMDLINE_LINUX_DEFAULT=...")
    found = machine.look()
    assert (found.tdx, found.result()) == ("set", "owner")
    assert len(found.changes()) == 1 and "started without them" in found.changes()[0]
    # The machine runs with them, and TDX is off all the same: no restart helps.
    box.put(box.proc / "cmdline", " ".join(machine.KERNEL_OPTIONS))
    found = machine.look()
    assert (found.tdx, found.result()) == ("still-off", "unclear")
    access.check()
    assert "To change: Ubuntu runs with the right start options" in capsys.readouterr().out
    # VT-d that is off in the BIOS explains it.
    (box.sys / "firmware/acpi/tables/DMAR").unlink()
    assert machine.look().result() == "owner"


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda b: b.put(b.sys / "devices/system/node/node2/cpulist", "1"), "SNC"),
        (lambda b: b.put(b.proc / "cpuinfo", cpuinfo(width=40)), "46 bits"),
        (
            lambda b: b.put(
                b.sys / "firmware/efi/efivars" / machine.SECURE_BOOT, "\x06\x00\x00\x00\x01"
            ),
            "Secure Boot",
        ),
        (lambda b: (b.sys / "firmware/efi").rmdir(), "UEFI"),
    ],
)
def test_one_wrong_setting_is_named_and_no_other(box, change, named):
    change(box)
    [only] = machine.look().changes()
    assert named in only


@pytest.mark.parametrize(
    ("width", "log", "limited"),
    [
        (46, LOG, False),  # 52 bits, 6 of them for memory encryption
        (40, LOG, True),
        (46, "Linux version 7\n", True),  # no memory encryption, so 46 is all there is
        (52, "Linux version 7\n", False),
        (46, "Linux version 5\nx86/mktme: 63 KeyIDs available\n", False),
        (46, "Linux version 9\nx86/mktme: other words\n", False),
        (46, "the start of the log is gone", False),
        (40, "the start of the log is gone", True),
    ],
)
def test_the_46_bit_limit(box, width, log, limited):
    box.put(box.proc / "cpuinfo", cpuinfo(width=width))
    assert machine.short_addresses(log) is limited


def test_the_journal_is_read_when_the_kernel_dropped_the_start(box):
    box.tdx_off()
    box.tools |= {"dmesg": "[9999.0] something late\n", "journalctl": LOG}
    assert machine.look().tdx == "options"


def test_disks(box):
    disks = box.disks()
    disks[1]["children"] = [
        {"name": "nvme0n1p1", "kname": "nvme0n1p1", "type": "part", "fstype": "ext4", "mountpoints": ["/data"]}
    ]  # fmt: skip
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    used, empty, system_disk = machine.disks()
    assert system_disk.says() == "Ubuntu is here"
    assert used.says() == "in use at /data" and used.kept is None
    assert machine.proposed([system_disk, used, empty]) == [empty]
    # Folder names are for the owner's own screen.
    assert used.says(folders=False) == "has data"
    # A volume that Ubuntu's disk is part of keeps the other disk, too.
    disks[1]["children"][0] |= {
        "mountpoints": [None],
        "children": [disks[0]["children"][1]["children"][0]],
    }
    disks[1]["children"][0]["children"][0]["mountpoints"] = [None]
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    assert machine.disks()[0].kept == "shares a volume with Ubuntu"


def test_no_disk_is_free_when_ubuntus_own_is_not_found(box):
    box.tools["lsblk"] = json.dumps({"blockdevices": box.disks()[1:]})
    assert all(disk.kept for disk in machine.disks()) and machine.proposed(machine.disks()) == []


def test_disks_are_in_order_and_named_whole_in_the_text(box):
    system_disk, data = box.disks()[0], box.disks()[1]
    names = ["nvme10n1", "nvme2n1", "nvme1n1"]
    model = "Dell DC NVMe ISE 7450 RI U.2 3.84TB"
    more = [{**data, "name": n, "kname": n, "model": model, "serial": n} for n in names]
    box.tools["lsblk"] = json.dumps({"blockdevices": [more[0], system_disk, *more[1:]]})
    found = machine.look()
    assert [disk.name for disk in found.disks] == ["nvme1n1", "nvme2n1", "nvme10n1", "sda"]
    text = report.report(
        found, host=None, port=None, host_key=None, until=None, may_restart=False,
        answers={}, network=None,
    )  # fmt: skip
    assert f"nvme1n1 3.84 TB {model} (empty)" in text


def many_disks(box, count: int) -> list[str]:
    """A machine with this many data disks, and Ubuntu on sda, the last in the order of names."""
    system_disk, data, _ = box.disks()
    names = [f"nvme{number}n1" for number in range(count)]
    more = [{**data, "name": n, "kname": n, "model": "X" * 40, "serial": f"S-{n}"} for n in names]
    box.tools["lsblk"] = json.dumps({"blockdevices": [*more, system_disk]})
    return names


def text_with(offered: str, country: str = "Hong Kong") -> str:
    return report.report(
        machine.look(), host="8.8.8.8", port=22, host_key=HOST_KEY, until="x", may_restart=False,
        answers={"country": country, "disks for Chutes later": offered}, network=None,
    )  # fmt: skip


@pytest.mark.parametrize("count", [0, 1, 10, 11, 12, 24, 30])
def test_no_disk_is_left_out_without_a_word(box, count):
    names = many_disks(box, count)
    text = text_with(" ".join(names) or "none")
    assert not any(line.endswith(" ") for line in text.split("\n"))
    line = next(line for line in text.split("\n") if line.startswith("disks: "))
    assert "sda 960 GB" in line and line.count("(empty)") == min(count, 11)
    assert line.endswith(f"; and {count - 11} more") == (count > 11)
    assert f"\ndisks for Chutes later: {' '.join(names) or 'none'}\n" in text


@pytest.mark.parametrize(
    ("folder", "kept"),
    [
        *(
            (folder, "Ubuntu is here")
            for folder in ("/var", "/usr", "/opt", "/root", "/var/lib", "/home", "/home/alice")
        ),
        *(
            (folder, None)
            for folder in ("/data", "/srv", "/home/alice" + "/models", "/var/lib/docker", "/mnt/x")
        ),
    ],
)
def test_a_part_of_ubuntu_on_another_disk(box, folder, kept):
    disks = box.disks()
    disks[1]["children"] = [
        {
            "name": "nvme0n1p1",
            "kname": "nvme0n1p1",
            "type": "part",
            "fstype": "ext4",
            "mountpoints": [folder],
        }
    ]
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    found = {disk.name: disk.kept for disk in machine.disks()}
    assert found["nvme0n1"] == kept and found["nvme1n1"] is None


def with_lvm(box, groups: str | None, count: int = 1) -> dict[str, str | None]:
    disks = box.disks()
    disks[0]["children"][1]["path"] = "/dev/sda2"
    for number, disk in enumerate(disks[1 : 1 + count]):
        disk |= {"fstype": "LVM2_member", "path": f"/dev/nvme{number}n1"}
    box.tools |= {"lsblk": json.dumps({"blockdevices": disks}), "pvs": groups}
    return {disk.name: disk.kept for disk in machine.disks()}


def test_an_unused_part_of_an_lvm_group(box):
    ubuntus = "  /dev/sda2|ubuntu-vg\n"
    assert (
        with_lvm(box, ubuntus + "  /dev/nvme0n1|ubuntu-vg\n")["nvme0n1"]
        == "shares a volume with Ubuntu"
    )
    assert with_lvm(box, ubuntus + "  /dev/nvme0n1|data\n")["nvme0n1"] is None
    for unread in (ubuntus, ubuntus + "  /dev/nvme0n1|\n", None):
        assert with_lvm(box, unread)["nvme0n1"] == "LVM without a group that can be read"
    with_lvm(box, ubuntus + "  /dev/nvme0n1|data\n  /dev/nvme1n1|data\n", count=2)
    one, two = (disk.volumes for disk in machine.disks()[:2])
    assert one == two == {"LVM group data"}


@pytest.mark.parametrize("kind", ["btrfs", "linux_raid_member", "zfs_member"])
def test_a_file_system_over_several_disks(box, kind):
    disks = box.disks()
    for disk in disks[1:]:
        disk |= {"fstype": kind, "uuid": "1234"}
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    assert [disk.volumes for disk in machine.disks()[:2]] == [{f"{kind} 1234"}] * 2


def test_a_disk_that_is_seen_twice(box):
    disks = box.disks()
    disks[1]["serial"] = f"{disks[0]['serial']}   "  # as some controllers give it
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    found = {disk.name: disk.kept for disk in machine.disks()}
    assert found == {
        "nvme0n1": "seen twice, over two connections",
        "nvme1n1": None,
        "sda": "Ubuntu is here",
    }


def test_a_text_without_an_answer_and_without_disks(box):
    box.tools["lsblk"] = json.dumps({"blockdevices": []})
    text = text_with("none", country="?")
    assert "\ncountry: not given\n" in text and "\ndisks: none found\n" in text


def test_the_survey_reads_the_error_correction(box):
    box.tools["nvidia-smi"] = lambda argv: (
        "00000000:18:00.0, NVIDIA RTX PRO 6000 Blackwell Server Edition, 97887, 98.02.6D.00.02, "
        "Enabled, Disabled, 595.58.03\n"
        if "--query-gpu=pci.bus_id" in argv[1]
        else "GPU 00000000:18:00.0\n    Board Part Number : 900-1\n"
    )
    [gpu] = survey.collect()["G7"]["gpus"]
    assert (gpu["ecc"], gpu["ecc_after_restart"]) == ("Enabled", "Disabled")
    assert (gpu["vbios"], gpu["memory_mib"]) == ("98.02.6D.00.02", 97887)


def test_a_mounted_disk_is_not_empty(box):
    disks = box.disks()
    disks[1]["mountpoints"] = ["/data"]
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    used, empty, _system_disk = machine.disks()
    assert not used.empty and machine.proposed([used, empty]) == [empty]


def test_lsblk_nests_only_with_the_name_column(box):
    asked = []
    text = box.tools["lsblk"]
    box.tools["lsblk"] = lambda argv: asked.append(argv) or text
    machine.disks()
    assert "NAME" in asked[0][-1].split(",")


@pytest.mark.parametrize(
    ("change", "text"),
    [
        (lambda b: b.tools.update({"systemd-detect-virt": "kvm\n"}), "virtual machine"),
        (lambda b: b.put(b.proc / "cpuinfo", cpuinfo("Other")), "neither Intel nor AMD"),
        (lambda b: (b.sys / "bus/pci/devices").rename(b.sys / "gone"), "No NVIDIA GPU"),
    ],
)
def test_machines_chutes_cannot_use(box, change, text):
    change(box)
    found = machine.look()
    assert found.result() == "refused" and text in found.refusal


def ubuntu_on(box, *kinds: str, fstype: str = "ext4") -> None:
    """Ubuntu's own folder on these layers, the lowest first."""
    disks = box.disks()
    node = {"name": "r", "kname": "r", "type": "part", "fstype": fstype, "mountpoints": ["/"]}
    for number, kind in enumerate(reversed(kinds)):
        node |= {"kname": f"r{number}", "type": kind}
        node = {
            "name": "p",
            "kname": "p",
            "type": "part",
            "mountpoints": [None],
            "children": [node],
        }
    disks[0]["children"][1] = node
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})


@pytest.mark.parametrize(
    ("kinds", "fstype", "text", "fits"),
    [
        ((), "ext4", "ext4", True),
        (("lvm",), "ext4", "ext4 on lvm", True),
        (("raid1",), "ext4", "ext4 on raid1", False),
        (("raid1", "lvm"), "ext4", "ext4 on lvm on raid1", False),
        (("crypt", "lvm"), "ext4", "ext4 on lvm on crypt", False),
        ((), "xfs", "xfs", False),
    ],
)
def test_what_ubuntu_is_on(box, kinds, fstype, text, fits):
    ubuntu_on(box, *kinds, fstype=fstype)
    found = machine.look()
    assert (" on ".join(found.root), found.beside_ubuntu()) == (text, fits)
    assert found.result() == "ready"  # it is about TDX, and the text says both


def test_a_root_that_lsblk_does_not_show(box):
    disks = box.disks()
    disks[0]["children"][1]["children"][0]["mountpoints"] = [None]
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    assert (machine.look().root, machine.look().beside_ubuntu()) == ([], False)


def board(box, device: str) -> None:
    for path in (box.sys / "bus/pci/devices").glob("*/device"):
        path.write_text(f"0x{device}\n")


@pytest.mark.parametrize(
    ("device", "name"),
    [
        ("2335", "8 x NVIDIA H200"),
        ("2901", "8 x NVIDIA B200"),
        ("3182", "8 x NVIDIA B300"),
        ("2bb5", "8 x NVIDIA RTX PRO 6000 Server Edition"),
        ("9999", "8 x NVIDIA GPU with id 9999"),
    ],
)
def test_the_four_types_on_intel(box, device, name):
    board(box, device)
    found = machine.look()
    assert found.gpu_text() == name and found.result() == "ready"
    survey_facts = survey.collect()
    assert {gpu["device"] for gpu in survey_facts["G1"]} == {device} and survey_facts["S1"] == []


def test_a_node_with_memory_only_is_no_split_processor(box):
    box.put(box.sys / "devices/system/node/node2/cpulist", "\n")
    assert machine.look().result() == "ready"


def amd(box, snp: str | None) -> None:
    text = cpuinfo("AuthenticAMD", width=40).replace(
        "INTEL(R) XEON(R) GOLD 6530", "AMD EPYC 9575F 64-Core Processor"
    )
    box.put(box.proc / "cpuinfo", text.replace("fpu vmx", "fpu svm sev_snp"))
    (box.sys / "module/kvm_intel/parameters/tdx").unlink()
    if snp is not None:
        box.put(box.sys / "module/kvm_amd/parameters/sev_snp", snp)


@pytest.mark.parametrize(("snp", "state"), [("Y", "ready"), ("N", "off"), (None, "off")])
def test_an_amd_machine_is_described_and_left_to_a_person(box, snp, state):
    board(box, "3182")
    amd(box, snp)
    found = machine.look()
    assert (found.refusal, found.result(), found.tdx) == (None, "amd", f"amd-{state}")
    screen = "\n".join(machine.describe(found))
    assert "8 x NVIDIA B300" in screen and "AMD EPYC 9575F 64-Core" in screen
    assert f"SEV-SNP     {state}" in screen
    # Not a word about Intel's settings, here or in the text.
    text = report.report(
        found, host=None, port=None, host_key=None, until=None, may_restart=False,
        answers={}, network=None,
    )  # fmt: skip
    assert "Intel" not in screen + text and "tdx" not in text.lower()
    assert "result: amd" in text and f"amd sev-snp: {state}" in text
    changes = found.changes()
    assert changes == [] if state == "ready" else ["can't show it" in c for c in changes] == [True]
    facts = survey.collect()
    if snp is not None:
        assert facts["A1"] == {"sev_snp": snp == "Y", "flags": ["sev_snp"]}
    assert "T1" in facts["unavailable"]


def test_amd_nodes_per_socket(box):
    amd(box, "Y")
    box.put(box.sys / "devices/system/node/node2/cpulist", "1")
    assert machine.look().changes() == ["In the BIOS: set NPS (NUMA nodes per socket) to 1."]


def test_a_bmc_is_found_without_its_driver(box):
    assert machine.look().bmc is False
    box.tools["dmidecode"] = "Handle 0x0026, DMI type 38, 18 bytes\nIPMI Device Information\n"
    assert machine.look().bmc is True
    box.tools["dmidecode"] = None
    box.put(box.root / "dev/ipmi0")
    assert machine.look().bmc is True


def test_what_else_runs_is_counted_without_names(box):
    for number, name in enumerate(["qemu-system-x86", "containerd-shim", "conmon", "secret-app"]):
        box.put(box.proc / str(100 + number) / "comm", name + "\n")
    box.tools["nvidia-smi"] = "4711\n4711\n4712\n"
    assert machine.running() == ["1 virtual machine", "2 containers", "2 programs on the GPUs"]


def test_the_survey_has_the_shapes_the_readers_know(box):
    document = survey.collect()
    assert (document["schema"], document["version"]) == ("chutes.machine-survey", 1)
    assert document["C1"]["model"] == 207 and document["C5"] == {"physical": 46, "virtual": 57}
    assert document["T1"] == {"tdx": True} and len(document["T2"]) == 2
    assert [gpu["device"] for gpu in document["G1"]] == ["2bb5"] * 8
    assert document["G3"][7] == {"address": "0000:cb:00.0", "node": 1}
    assert document["G4"][0] == {
        "address": "0000:18:00.0",
        "group": "0",
        "members": ["0000:18:00.0"],
    }
    assert document["B5"][0]["holds"][2]["mounted"] == ["/", "other"]
    assert document["N2"] == {"kind": "card", "address": "static"}
    assert document["C8"]["bios_version"] == "2.3" and document["C8"]["board_name"] == "unavailable"
    assert {"C3", "G7", "I2"} <= set(document["unavailable"])
    assert not set(document["unavailable"]) & set(document)


def test_nothing_private_is_in_the_survey(box):
    text = json.dumps(survey.collect())
    assert [value for value in (*PRIVATE, "user.secret", "BOOT_IMAGE") if value in text] == []


def test_boot_entries_are_kinds_not_names(box):
    box.tools["efibootmgr"] = (
        "BootCurrent: 0001\nBootOrder: 0003,0001,0002,0004\n"
        "Boot0001* ubuntu\tHD(1,GPT,00000000-1111-4222-8333-444444444444)/File(shimx64.efi)\n"
        "Boot0002* UEFI SAMSUNG NVMe MADEUPSERIAL1 1\tPciRoot(0x0)/NVMe(0x1)\n"
        "Boot0003* UEFI PXE IPv4 Intel(R) 52:54:00:12:34:56\tMAC(525400123456,0)\n"
        "Boot0004* gpu-box-7 rescue\n"
    )
    assert survey.collect()["B2"] == {
        "order": ["0003", "0001", "0002", "0004"],
        "current": "0001",
        "entries": {"0001": "ubuntu", "0002": "disk", "0003": "network", "0004": "other"},
    }


@pytest.mark.parametrize("value", ["MADEUPSERIAL1", "52:54:00:12:34:56", "10.0.0.7"])
def test_a_fact_with_a_private_value_is_left_out(box, value):
    box.tools["lspci"] = f"-[0000:00]-+-00.0  Card {value}\n"
    document = survey.collect()
    assert "G6" in document["unavailable"] and value not in json.dumps(document)


# What the kernel says, and what is known of it.
SENT = """\
virt/tdx: BIOS enabled: private KeyID range [32, 64)
virt/tdx: SEAMCALL (0x0000000000000008) failed: 0xc000050500000000
virt/tdx: initialization failed: Hibernation support is enabled
BUG: unable to handle page fault for address: ffffa0c012345678
RIP: 0010:nv_open+0x12/0x340 [nvidia]
Call Trace:
do_syscall_64+0x5b/0x90
? asm_exc_page_fault+0x22/0x30
mce: [Hardware Error]: CPU 3: Machine Check Exception: 5 Bank 7: b200000000070f0f
pcieport 0000:15:01.0: AER: Uncorrectable (Fatal) error message received from 0000:18:00.0
nvme nvme0: controller is down; will reset: CSTS=0xffffffff, PCI_STATUS=0xffff
I/O error, dev nvme0n1, sector 2048 op 0x0:(READ) flags 0x80700 phys_seg 1 prio class 2
Kernel panic - not syncing: Fatal exception in interrupt
reboot: Restarting system
"""
KEPT = """\
Linux version 7.0.0-48-generic (buildd@build-host-3)
Command line: BOOT_IMAGE=/vmlinuz root=/dev/mapper/acme--vg-root intel_iommu=on user.secret=abc
Kernel command line: BOOT_IMAGE=/vmlinuz root=/dev/mapper/acme--vg-root intel_iommu=on user.secret=abc
Unknown kernel command line parameters "nohibernate user.secret=abc", will be passed to user space.
systemd[1]: Hostname set to <kvm-acme-07>.
systemd[1]: Mounting /srv/acme/kvm...
INFO: task acme-trainer:4242 blocked for more than 122 seconds.
watchdog: BUG: soft lockup - CPU#3 stuck for 22s! [acme-trainer:4242]
CPU: 3 UID: 0 PID: 4242 Comm: acme-trainer Not tainted 7.0.0-48-generic #48-Ubuntu
audit: type=1400 apparmor="DENIED" profile="docker-acme" name="/dev/nvidiactl" comm="acme-trainer"
kvm-drop: IN=br0 OUT= MAC=52:54:00:ab:cd:ef SRC=198.51.100.7 DST=198.51.100.8
e1000e 0000:00:1f.6 ens1: (PCI Express) 52:54:00:12:34:56
usb 1-1: SerialNumber: MADEUPSERIAL9
Buffer I/O error on dev dm-3, logical block 0, comm acme-trainer: reading
mce: [Hardware Error]: TSC 0 ADDR fef1d140 MISC 47880018086 PPIN 2ebd4d1c5b3a9f00
acme_open+0x12/0x340 [acme_driver]
virt/tdx: module initialized for acme
NVRM: GPU 00000000-1111-4222-8333-444444444444 at PCI:0000:18:00
"""
XIDS = """\
NVRM: Xid (PCI:0000:18:00): 79, pid=4711, name=acme-trainer, GPU has fallen off the bus.
NVRM: Xid (PCI:0000:2a:00): 48, pid='<unknown>', name=<unknown>, An uncorrectable error
NVRM: Xid (PCI:0000:18:00): 79, pid=4712, name=acme-trainer, GPU has fallen off the bus.
"""


def test_why_sends_known_lines_and_counts_the_others(box, capsys):
    asked = []
    log = "\n".join(a + "\n" + b for a, b in itertools.zip_longest(
        SENT.splitlines(), (KEPT + XIDS).splitlines(), fillvalue=""))  # fmt: skip
    box.tools["journalctl"] = lambda argv: asked.append(argv) or log
    access.why()
    sent = capsys.readouterr().out
    assert asked[0][asked[0].index("-b") + 1] == "-1"
    assert "register 0x87: can't be read" in sent.splitlines()[-3]
    assert sent.splitlines()[1:-3] == [
        *SENT.splitlines(),
        "NVIDIA errors (Xid): 48 (1x), 79 (2x)",
        "21 lines not shown, 6 of them with a word like error, panic or TDX",
    ]
    assert "acme" not in sent and "secret" not in sent


def test_a_known_form_is_a_whole_line_and_its_places_hold_no_words(box):
    for line in (
        "virt/tdx: module initialized",
        "virt/tdx: 262144 KB allocated for PAMT",
        "Buffer I/O error on dev nvme0n1, logical block 77",
    ):
        assert kernel.news(line)[0] == line
        for other in (f"acme: {line}", f"{line} acme", f"{line}, comm acme"):
            assert kernel.news(other)[0].startswith("1 lines not shown")
    for other in (
        "virt/tdx: acme KB allocated for PAMT",
        "Buffer I/O error on dev acme-data, logical block 77",
        "Kernel panic - not syncing: acme",
        "I/O error, dev sda, sector 1 op 0x0:(ACME) flags 0x0 phys_seg 1 prio class 2",
        "virt/tdx: \u0663 KB allocated for PAMT",
    ):
        assert len(kernel.news(other)) == 1


def test_a_long_log_is_cut_and_counted():
    found = kernel.news("Call Trace:\n" * 1000 + "default domain type\n" * 5)
    assert len(found) == kernel.MOST_LINES + 1
    assert found[-1].startswith("805 lines not shown, 0 of them")
    assert kernel.news("") == ["0 lines not shown, 0 of them with a word like error, panic or TDX"]


def test_the_step_check_sends_no_folder_names(box, capsys):
    disks = box.disks()
    disks[1]["mountpoints"] = ["/srv/alice/customer"]
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    state = {"expires_at": "2999-01-01T00:00:00+00:00", "may_restart": False}
    box.put(box.root / access.STATE, json.dumps(state))
    access.step("check", {})
    sent = capsys.readouterr().out
    assert "alice" not in sent and "(has data)" in sent
    assert [value for value in PRIVATE if value in sent] == []
    access.check()
    assert "in use at /srv/alice/customer" in capsys.readouterr().out


def test_nvidia_smi_is_asked_only_when_the_driver_is_loaded(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(system, "SYS", tmp_path)
    monkeypatch.setattr(system, "has", lambda tool: True)
    monkeypatch.setattr(system.subprocess, "run", lambda argv, **options: ran.append(argv))
    with pytest.raises(AttributeError):  # the stand-in has no output
        system.output("lspci")
    assert system.output("nvidia-smi", "-q") is None and ran == [("lspci",)]
    (tmp_path / "module/nvidia").mkdir(parents=True)
    with pytest.raises(AttributeError):
        system.output("nvidia-smi", "-q")
    assert ran[-1] == ("nvidia-smi", "-q")


def test_the_bars_of_a_pci_resource_file():
    text = (
        "0x000021e042000000 0x000021e042ffffff 0x000000000014220c\n"
        "0x0000000000000000 0x0000000000000000 0x0000000000000000\n"
        "0x000021a000000000 0x000021bfffffffff 0x000000000014220c\n"
    )
    assert survey.bars(text) == [
        {"index": 0, "bytes": 16 * 1024**2, "kind": "mem64p"},
        {"index": 2, "bytes": 128 * 1024**3, "kind": "mem64p"},
    ]
