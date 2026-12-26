"""The test the owner can agree to: the questions, the text, and which package the machine accepts."""

import io
import json
import os
import subprocess
import tarfile
import time
from datetime import datetime, timedelta, timezone

import pytest
from chutes_setup import access, machine, main, network, report, trial
from chutes_setup.system import SetupError
from conftest import HOST_KEY, KEY, PACKAGE_KEY

MOMENT = datetime.now(timezone.utc).replace(microsecond=0)
NETWORK = {
    "connections": dict.fromkeys(("storage", "site", "intel", "models", "names", "clock"), "ok"),
    "mbit_per_second": {"storage": 690, "models": 655},
}


@pytest.fixture
def ask(box, site, monkeypatch, capsys):
    """The setup with an answer for each question that is named by its first words; Enter for the others."""
    monkeypatch.setattr(network, "test", lambda settings: NETWORK)
    monkeypatch.setattr(network, "outside_address", lambda: "8.8.8.8")

    def run(**answers: str) -> tuple[str, list[str]]:
        asked = []
        words = {
            "Which disks": answers.get("disks", ""),
            "Under which name": answers.get("name", "miner_7"),
            "If your virtual machines": answers.get("stop", ""),
            "May Chutes turn on": answers.get("restart", ""),
            "Do you agree to all": answers.get("all", ""),
            "Do you agree?": answers.get("look", ""),
            "Send this text": "no",
            "Start again": "yes",
        }

        def answer(question: str) -> str:
            asked.append(question.strip())
            return next((a for start, a in words.items() if question.strip().startswith(start)), "")

        monkeypatch.setattr("builtins.input", answer)
        main.setup()
        shown = [q for q in asked if q.startswith(tuple(words)) and not q.startswith("Under")]
        return capsys.readouterr().out, shown

    return run


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda box: setattr(box, "way", "tun"), "goes through a VPN or tunnel (tun)"),
        (lambda box: box.tools.update(ip=None), "its way to the internet can't be read"),
        (
            lambda box: (setattr(box, "way", "wireguard"), box.tools.update(wg=None)),
            "sudo apt install wireguard-tools",
        ),
        (lambda box: setattr(box, "under", "md0 raid1\nsda disk\nsdb disk\n"), "one single disk"),
        (lambda box: setattr(box, "under", "dm-0 crypt\nsda disk\n"), "one single disk"),
        (lambda box: box.tools.update(findmnt=None), "one single disk"),
        (
            lambda box: box.old_ubuntu("25.10", 32),
            "it needs Ubuntu 22.04, 24.04 or 26.04",
        ),
        (
            # Nobody can tell whether TDX is on: that comes first.
            lambda box: box.old_ubuntu("24.04", None),
            "No test is possible yet: see 3.",
        ),
        (
            lambda box: box.old_ubuntu("24.04", 0),
            "No test is possible yet: see 3.",
        ),
        (
            lambda box: box.put(box.sys / "bus/pci/devices/0000:18:00.0/device", "0x2335\n"),
            "8 GPUs of one type",
        ),
        (
            lambda box: box.put(box.sys / "bus/pci/devices/0000:18:00.0/class", "0x020000\n"),
            "8 GPUs of one type",
        ),
        (
            # TDX stays off, and only Chutes can find out why: that comes first.
            lambda box: (
                box.tdx_off(),
                box.put(box.proc / "cmdline", " ".join(machine.KERNEL_OPTIONS)),
            ),
            "No test is possible yet: see 3.",
        ),
    ],
)
def test_no_offer_where_a_test_never_ran(box, ask, change, why):
    change(box)
    screen, asked = ask(look="yes")
    assert "No test is possible yet: " in screen and why in screen
    assert not any(question.startswith("Which disks") for question in asked)
    assert access.is_on() and trial.read() is None  # looking is still possible


@pytest.mark.parametrize("version", ["22.04", "24.04"])
def test_a_test_on_an_older_ubuntu_as_it_is(box, ask, version):
    box.old_ubuntu(version, 32)
    screen, asked = ask(all="yes")
    assert not any(
        question.startswith("May Chutes turn on") for question in asked
    )  # no restart for it
    assert "\nresult: ready\ntdx: bios-only, keys 32\n" in screen and "\ntest: yes\n" in screen
    # A newer kernel only as advice, and only where there is one with Intel TDX.
    assert ("sudo apt install linux-generic-hwe-24.04" in screen) == (version == "24.04")
    assert trial.read() is not None and access.read_state()["may_restart"] is False


def test_only_nvme_drives_are_offered(box, ask):
    slow = {
        **box.disks()[1],
        "name": "sdb",
        "kname": "sdb",
        "tran": "sata",
        "serial": "MADEUPSERIAL9",
    }
    (box.root / "dev/disk/by-id/ata-SAMSUNG_MADEUPSERIAL9").symlink_to("../../sdb")
    box.tools["lsblk"] = json.dumps({"blockdevices": [box.disks()[0], slow]})
    screen, asked = ask(look="yes")
    assert "it needs an NVMe data disk that Ubuntu doesn't use" in screen
    box.tools["lsblk"] = json.dumps({"blockdevices": [*box.disks(), slow]})
    assert [disk.name for disk in trial.offered(machine.look())] == ["nvme0n1", "nvme1n1"]


def test_a_wireguard_tunnel_is_used_and_its_key_is_never_read(box, ask):
    screen, _asked = ask(look="no")
    assert (
        "WireGuard" not in screen and "way out" not in screen and trial.network()["tunnel"] is None
    )
    box.way = "wireguard"
    screen, _asked = ask(all="yes")
    assert (
        "Chutes' system uses your WireGuard tunnel. A copy of its keys goes from your Ubuntu"
        in screen
    )
    assert "The copy is erased at the end, and the keys in your Ubuntu stay." in screen
    assert (
        "the addresses of both ends of the tunnel and the network card below it, never a key"
        in screen
    )
    assert "the machine's hardware clock is set to the right time" in screen
    assert "\nway out: WireGuard tunnel, goes out from 8.8.8.8\n" in screen
    assert (
        "goes through a WireGuard tunnel to 198.51.100.7. In a test Chutes' system uses the same"
        in screen
    )
    shown = trial.network()["tunnel"]
    assert shown["name"] == "tun7"
    assert shown["far"] == [{"address": "198.51.100.7", "dev": "ens1", "gateway": "10.0.0.1"}]
    assert [card["ifname"] for card in shown["cards"]] == ["ens1"]
    assert "KEY=" not in screen + json.dumps(trial.network()) + trial.last_words()


def test_a_yes_to_a_test(box, ask, capsys):
    screen, asked = ask(all="yes")
    defaults = [question.rstrip(": ").split("[")[-1] for question in asked[:3]]
    assert defaults == ["nvme0n1 nvme1n1]", "yes]", "no]"]
    agreement = trial.read()
    until = datetime.fromisoformat(agreement["until"])
    assert timedelta(days=7) - timedelta(minutes=1) < until - MOMENT <= timedelta(days=7, minutes=1)
    assert datetime.fromisoformat(access.read_state()["expires_at"]) == until
    assert [disk["serial"] for disk in agreement["disks"]] == ["MADEUPSERIAL1", "MADEUPSERIAL2"]
    assert agreement["disks"][0]["ids"] == ["nvme-SAMSUNG_MZQL23T8_MADEUPSERIAL1"]
    assert "mounts" not in agreement["disks"][0]  # folder names stay on the machine
    assert (agreement["may_stop"], agreement["started_at"]) == (True, None)
    # The words on the screen before the yes are the ones that are kept, and that `status` shows.
    shown = screen[
        screen.index("  Chutes may do this") : screen.index("  The address and both keys are also")
    ]
    shown = "\n".join(line.removeprefix("  ") for line in shown.splitlines())
    kept = trial.last_words()
    assert kept.startswith(f"You agreed to this on {MOMENT:%Y-%m-%d} at ") and shown in kept
    main.status()
    assert kept in capsys.readouterr().out
    for sentence in (
        "for at most 20 hours",
        "Everything on them will be erased when the test starts, also what is added until then.",
        "nvme0n1: 3.84 TB, SAMSUNG MZQL23T8, serial MADEUPSERIAL1",
        "at a time that Chutes agrees with you (miner_7 on Discord)",
        "(addresses, gateway, network card, name servers)",
        "container that you started with --rm is gone when it stops: you start it anew.",
        "a program of Chutes runs with full rights (root). It can read and change everything on",
        "The same is true for Chutes' system while it runs. The limits of both are what Chutes",
        "What happens in Chutes' system",
        "You start your virtual machines and containers again.",
        "Chutes starts the containers again that it stopped.",
        "You can also end the test early that",
        "during the test up to 3 more times, and at the end back",
        "Until then your Ubuntu is off: you can't log in, and none of your programs run.",
        "If the machine's board has a watchdog, Chutes can use it for these starts: it resets the machine when",
        "Chutes' system hangs while it starts, but not in every case. Chutes switches it off again, at the latest",
        "somebody has to switch it off and on by hand",
        "The machine starts your Ubuntu again.",
        "If Chutes turned on Intel TDX in Ubuntu, it stays on.",
        f"Chutes' program for the test must be signed with this key: {access.fingerprint(PACKAGE_KEY)}.",
        f"Chutes connects to your Ubuntu only from 8.8.4.4, with the key {access.fingerprint(KEY)}.",
    ):
        assert sentence in kept
    text = screen[screen.index(report.FIRST) :]
    assert "\ntest: yes\ndisks for the test: nvme0n1 nvme1n1\nmay stop programs: yes\n" in text
    assert "\naccess until: " + until.isoformat() in text and "MADEUPSERIAL" not in text
    # The promise of an access without a test isn't given here.
    assert "no shell, no files, no wallet" not in screen


def test_no_test(box, ask):
    screen, asked = ask(disks="none", look="yes")
    assert not any(question.startswith(("If your", "Do you agree to all")) for question in asked)
    assert trial.read() is None and trial.last_words() == ""
    assert "Chutes can't do anything else: no test, no shell, no files, no wallet." in screen
    assert "\ntest: no\n" in screen and "disks for the test" not in screen
    hours = datetime.fromisoformat(access.read_state()["expires_at"]) - MOMENT
    assert hours <= timedelta(hours=72, minutes=1)


@pytest.mark.parametrize("look", ["yes", "no"])
def test_a_no_to_the_test_can_still_be_a_yes_to_looking(box, ask, look):
    screen, _ = ask(all="no", look=look)
    assert "Then there is no test. Chutes can still look at the machine:" in screen
    assert trial.read() is None and "\ntest: no\n" in screen
    assert (access.read_state() is None) == (look == "no")


def test_the_owner_stops_the_programs_himself(box, ask):
    screen, _ = ask(stop="no", all="yes", disks="nvme1n1")
    assert (
        "You stop your virtual machines and containers yourself before, and tell Chutes when."
        in screen
    )
    assert "Your virtual machines and containers are stopped then" not in screen
    agreement = trial.read()
    assert agreement["may_stop"] is False and [d["name"] for d in agreement["disks"]] == ["nvme1n1"]


def test_the_restart_for_tdx_is_part_of_the_text(box, ask):
    box.tdx_off()
    screen, _ = ask(restart="yes", all="yes")
    assert (
        "  2. Turn on Intel TDX in Ubuntu's start options, and restart the machine once for it."
        in screen
    )
    assert "  3. Test it once" in screen and access.read_state()["may_restart"] is True


@pytest.mark.parametrize("names", [["", "miner_7"], ["", ""]])
def test_a_test_needs_somebody_to_agree_on_a_time_with(box, site, monkeypatch, capsys, names):
    monkeypatch.setattr(network, "test", lambda settings: NETWORK)
    monkeypatch.setattr(network, "outside_address", lambda: "8.8.8.8")
    typed = list(names)

    def answer(question: str) -> str:
        if question.startswith("Under which name"):
            return typed.pop(0)
        return "yes" if "Do you agree to all" in question else "no" if "Send" in question else ""

    monkeypatch.setattr("builtins.input", answer)
    main.setup()
    screen = capsys.readouterr().out
    assert "For a test Chutes has to agree on a time with you." in screen and typed == []
    assert ("Without a name there is no test." in screen) == (names[1] == "")
    assert (trial.read() is None) == (names[1] == "")


def amd(box) -> None:
    text = (box.proc / "cpuinfo").read_text().replace("GenuineIntel", "AuthenticAMD")
    box.put(box.proc / "cpuinfo", text)


def unknown_gpu(box) -> None:
    for path in (box.sys / "bus/pci/devices").glob("*/device"):
        path.write_text("0x233b\n")


@pytest.mark.parametrize(
    "change",
    [amd, unknown_gpu, lambda box: box.put(box.sys / "devices/system/node/node2/cpulist", "1")],
)
def test_no_test_on_a_machine_that_cannot_be_tested(box, ask, change):
    change(box)
    screen, asked = ask(look="yes")
    assert "No test is possible yet: see 3. Chutes can still look at the machine." in screen
    assert not any(question.startswith("Which disks") for question in asked)
    assert trial.read() is None and access.read_state() is not None


def test_no_test_without_a_key_for_packages(box, site, ask):
    site["package_key"] = None
    screen, _ = ask(look="yes")
    assert "This version can't run a test." in screen and trial.read() is None


def test_half_a_yes_is_none(box, ask, monkeypatch):
    """The disk is full right after the access was given."""
    whole = access.write

    def write(path, *more, **words):
        if path == access.AGREEMENT:
            raise OSError(28, "No space left on device", "/etc/chutes-test.json")
        return whole(path, *more, **words)

    monkeypatch.setattr(access, "write", write)
    with pytest.raises(OSError, match="No space left"):
        ask(all="yes")
    assert trial.read() is None and access.read_state() is None
    monkeypatch.setattr("sys.argv", ["chutes-setup"])
    monkeypatch.setattr("chutes_setup.system.as_root", lambda: None)
    assert main.main() == 1


def test_no_access_without_a_record_of_it(box, site, monkeypatch, capsys):
    """The folder for the records is full."""

    def full(text: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(access, "record", full)
    with pytest.raises(OSError, match="No space left"):
        access.start(site, may_restart=False, expires=access.end_time(72))
    assert access.read_state() is None
    # And when something else fails while the access is on, the owner hears that it is on.
    box.put(box.root / access.STATE, "{}")
    monkeypatch.setattr("sys.argv", ["chutes-setup", "check"])
    monkeypatch.setattr("chutes_setup.system.as_root", lambda: None)
    monkeypatch.setattr(access, "check", lambda: full(""))
    assert main.main() == 1
    said = capsys.readouterr().err
    assert "Stopped: No space left on device\n" in said and "None" not in said
    assert "Chutes still has access. To end it: sudo chutes-setup stop" in said


def test_another_disk_inside_the_folder_is_not_lost(box, monkeypatch):
    box.put(box.root / "data/mine/x", "x")
    box.put(box.root / "data/other/x", "x")
    real = type(box.root).lstat

    def lstat(path):
        found = real(path)
        if path.name == "other":
            return os.stat_result([*found[:2], found.st_dev + 1, *found[3:]])
        return found

    monkeypatch.setattr(type(box.root), "lstat", lstat)
    disk = machine.Disk("nvme0n1", 1, "X", "S", mounts={"/data"})
    [line] = trial.contents(disk, time.monotonic() + 9)
    assert "mine" in line and "other" not in line


def test_a_folders_name_cannot_change_the_screen(box, capsys):
    box.put(box.root / "data/\x1b[2Jevil\nYou agreed/x", "x")
    disk = machine.Disk("nvme0n1", 1, "X\x1b[2J", "S", mounts={"/data"})
    trial.show_disks([disk])
    screen = capsys.readouterr().out
    assert "\x1b" not in screen and "2Jevil You agreed (" in screen and screen.count("\n") == 2


def layout(box, *data: dict) -> None:
    box.tools["lsblk"] = json.dumps({"blockdevices": [box.disks()[0], *data]})


def test_what_is_on_the_disks_is_named(box, ask):
    disk = box.disks()[1]
    disk["children"] = [
        {
            "name": "nvme0n1p1",
            "kname": "nvme0n1p1",
            "type": "part",
            "fstype": "ext4",
            "mountpoints": ["/data"],
        }
    ]
    other = box.disks()[2] | {"fstype": "xfs"}
    layout(box, disk, other)
    box.put(box.root / "data/hub/models--Qwen--Qwen3-235B/blobs/x", "x" * 200_000)
    box.put(box.root / "data/notes.txt", "x")
    screen, asked = ask(disks="nvme0n1", all="yes")
    assert "        /data: hub (0 GB), notes.txt (0 GB)" in screen
    assert "        downloaded models: Qwen/Qwen3-235B" in screen
    assert "it has data, and this program can't show what: please look yourself" in screen
    # A disk with data is never proposed: naming it is the owner's own act.
    assert next(q for q in asked if q.startswith("Which disks")).endswith("[none]:")


def test_looking_at_the_disks_ends_in_time(box, monkeypatch):
    folder = box.root / "data/big"
    for number in range(50):
        box.put(folder / str(number), "x" * 5000)
    size, whole = trial.folder_size(folder, time.monotonic() - 1)
    assert (size, whole) == (0, False)
    assert trial.folder_size(folder, time.monotonic() + 9)[1] is True


def test_disks_that_belong_together(box, ask, capsys):
    volume = {
        "name": "md0",
        "kname": "md0",
        "type": "raid1",
        "fstype": "ext4",
        "mountpoints": ["/data"],
    }
    layout(box, *[disk | {"children": [volume]} for disk in box.disks()[1:]])
    with pytest.raises(SetupError, match="no answer that can be used"):
        ask(disks="nvme0n1")
    assert (
        "nvme0n1 and nvme1n1 belong together (RAID or LVM): both or none."
        in capsys.readouterr().out
    )
    ask(disks="nvme1n1, nvme0n1", all="yes")
    assert [disk["name"] for disk in trial.read()["disks"]] == ["nvme0n1", "nvme1n1"]


def test_ubuntu_on_a_raid_needs_two_data_disks(box, ask, capsys):
    system_disk, one, two = box.disks()
    system_disk["children"][1]["children"][0]["type"] = "raid1"
    box.tools["lsblk"] = json.dumps({"blockdevices": [system_disk, one]})
    screen, asked = ask()
    assert (
        "No test is possible here: it needs two NVMe data disks that Ubuntu doesn't use." in screen
    )
    assert not any(question.startswith("Which disks") for question in asked)
    box.tools["lsblk"] = json.dumps({"blockdevices": [system_disk, one, two]})
    with pytest.raises(SetupError, match="no answer that can be used"):
        ask(disks="nvme0n1")
    capsys.readouterr()
    ask(all="yes")
    assert len(trial.read()["disks"]) == 2


@pytest.mark.parametrize("what", ["no name", "no serial"])
def test_a_disk_without_a_lasting_name_is_not_offered(box, what):
    if what == "no name":
        for link in (box.root / "dev/disk/by-id").iterdir():
            link.unlink()
    else:
        layout(box, *[disk | {"serial": None} for disk in box.disks()[1:]])
    assert trial.offered(machine.look()) == []


# ---------------------------------------------------------------- the package


@pytest.fixture
def keys(tmp_path):
    """Throwaway keys: Chutes' for packages, Chutes' for the login, and one of somebody else."""
    for name in ("chutes", "login", "other"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", tmp_path / name], check=True
        )
    return tmp_path


@pytest.fixture
def agreed(box, site, keys):
    site["package_key"] = " ".join((keys / "chutes.pub").read_text().split()[:2])
    site["access_key"] = " ".join((keys / "login.pub").read_text().split()[:2])
    box.put(box.root / access.LOGS / "history.log")
    state = {"expires_at": (MOMENT + timedelta(days=7)).isoformat(), "may_restart": False}
    box.put(box.root / access.STATE, json.dumps(state))
    disks = trial.offered(machine.look())
    trial.agreed("the text", disks, True, MOMENT + timedelta(days=7))
    return trial.read()


def package(
    keys,
    agreed,
    /,
    *,
    key="chutes",
    purpose=trial.NAMESPACE,
    files=None,
    first="order.json",
    **order,
) -> bytes:
    order = {
        "action": "start",
        "machine": agreed["machine"],
        "agreement": agreed["id"],
        "not_after": (MOMENT + timedelta(hours=1)).isoformat(),
    } | order
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name, text in {
            first: json.dumps(order),
            "main.py": "print('ran')\n",
            **(files or {}),
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            archive.addfile(info, io.BytesIO(text.encode()))
    path = keys / "package"
    path.write_bytes(raw.getvalue())
    (keys / "package.sig").unlink(missing_ok=True)
    subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", keys / key, "-n", purpose, path],
        check=True,
        capture_output=True,
    )
    signature = (keys / "package.sig").read_bytes()
    return f"{len(signature)}\n".encode() + signature + raw.getvalue()


def opened(box) -> bool:
    return (box.root / trial.WORK / "package").exists()


def test_a_signed_package_is_taken_once(box, site, keys, agreed, capsys):
    sent = package(keys, agreed)
    trial.receive(io.BytesIO(sent), site)
    trial.run()
    assert capsys.readouterr().out == "ran\n"
    # A copy for the owner, with the signature.
    assert len(list((box.root / access.LOGS).glob("*-package.tar.gz"))) == 1
    assert "took a package from Chutes, sha256 " in access.history()[-1]
    with pytest.raises(SetupError, match="used already"):
        trial.receive(io.BytesIO(sent), site)
    # Nothing of the earlier one is left to run by mistake.
    with pytest.raises(SetupError, match="no package to run"):
        trial.run()


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"key": "other"}, "isn't signed by Chutes"),
        ({"key": "login"}, "isn't signed by Chutes"),  # logging in isn't enough
        ({"purpose": "file"}, "isn't signed by Chutes"),
        ({"purpose": "git"}, "isn't signed by Chutes"),
        ({"machine": "0" * 64}, "another machine"),
        ({"agreement": "0" * 16}, "another yes"),
        ({"not_after": (MOMENT - timedelta(minutes=1)).isoformat()}, "too old"),
        ({"not_after": "soon"}, "no end time"),
        ({"not_after": "2027-01-01T00:00:00"}, "no end time"),
        ({"action": "shell"}, "doesn't know"),
        ({"action": "finish"}, "no test was started"),
        ({"first": "other.json"}, "what it is for"),
        ({"files": {"../../../etc/x": "x"}}, "can't be used"),
    ],
)
def test_every_other_package_is_refused(box, site, keys, agreed, change, says):
    with pytest.raises(SetupError, match=says):
        trial.receive(io.BytesIO(package(keys, agreed, **change)), site)
    assert not opened(box) and not (box.root / trial.WORK).exists()
    assert trial.read()["packages"] == [] and not list(box.root.rglob("x"))


@pytest.mark.parametrize(("code", "good"), [("0", True), ("", True), ("3", False), ("'x'", False)])
def test_how_the_packages_program_ends(box, site, keys, agreed, code, good):
    program = {"main.py": f"import sys\nsys.exit({code})\n"}
    trial.receive(io.BytesIO(package(keys, agreed, files=program)), site)
    if good:
        trial.run()
    else:
        with pytest.raises(SetupError, match="stopped with"):
            trial.run()


def test_changed_bytes_are_refused(box, site, keys, agreed):
    sent = bytearray(package(keys, agreed))
    sent[-20] ^= 1
    with pytest.raises(SetupError, match="isn't signed by Chutes"):
        trial.receive(io.BytesIO(bytes(sent)), site)
    for broken in (b"", b"x\n", b"0\n", b"99999\nx", b"-5\nx", sent[:200]):
        with pytest.raises(SetupError, match="no package|isn't signed"):
            trial.receive(io.BytesIO(broken), site)
    assert not opened(box)


def test_one_test_for_one_yes(box, site, keys, agreed):
    trial.receive(io.BytesIO(package(keys, agreed)), site)
    trial.mark_started()
    with pytest.raises(SetupError, match="started already"):
        trial.receive(io.BytesIO(package(keys, agreed, files={"a": "b"})), site)
    trial.receive(io.BytesIO(package(keys, agreed, action="finish")), site)
    assert opened(box)


def test_a_yes_that_ends_too_soon(box, site, keys, agreed):
    agreed["until"] = (MOMENT + timedelta(hours=20)).isoformat()
    box.put(box.root / access.AGREEMENT, json.dumps(agreed))
    with pytest.raises(SetupError, match="ends too soon for a test"):
        trial.receive(io.BytesIO(package(keys, agreed)), site)


def test_another_machine_with_a_copy_of_the_yes(box, site, keys, agreed):
    box.put(
        box.root / "etc/ssh/ssh_host_ed25519_key.pub", HOST_KEY.replace("AAAAI", "AAAAJ") + " x\n"
    )
    with pytest.raises(SetupError, match="another machine"):
        trial.receive(io.BytesIO(package(keys, agreed)), site)


def test_a_stop_while_a_package_arrives(box, site, keys, agreed):
    """The last byte comes after `stop` has taken the yes away: it doesn't come back."""

    class Late(io.BytesIO):
        def read(self, size=-1):
            data = super().read(size)
            if not data:
                (box.root / access.AGREEMENT).unlink(missing_ok=True)
            return data

    with pytest.raises(SetupError, match="has ended meanwhile"):
        trial.receive(Late(package(keys, agreed)), site)
    assert trial.read() is None and not (box.root / trial.WORK).exists()


def test_a_new_access_ends_an_earlier_yes(box, site, agreed):
    access.start(site, may_restart=False, expires=access.end_time(72))
    assert trial.read() is None


def test_a_connection_that_hangs(box, site, agreed, monkeypatch):
    monkeypatch.setattr(trial, "TRANSFER_SECONDS", 1)

    class Hanging(io.BytesIO):
        def read(self, size=-1):
            time.sleep(20)
            return b""

    with pytest.raises(SetupError, match="took too long"):
        trial.receive(Hanging(b"100\n"), site)
    assert not (box.root / trial.WORK).exists()


def test_a_package_that_is_too_large(box, site, keys, agreed, monkeypatch):
    monkeypatch.setattr(trial, "MAX_PACKAGE", 100)
    with pytest.raises(SetupError, match="too large"):
        trial.receive(io.BytesIO(package(keys, agreed)), site)
    assert not (box.root / trial.WORK).exists()


# ---------------------------------------------------------------- through the key


def session(monkeypatch, sent: bytes, receive=None) -> int:
    class Input:
        buffer = io.BytesIO(sent)

    monkeypatch.setattr("sys.stdin", Input())
    return access.session(receive or (lambda stream: None))


def test_the_test_steps_need_the_yes(box, monkeypatch):
    box.put(box.root / access.LOGS / "history.log")
    state = {"expires_at": (MOMENT + timedelta(hours=1)).isoformat(), "may_restart": True}
    box.put(box.root / access.STATE, json.dumps(state))
    for step in access.TEST_STEPS:
        with pytest.raises(SetupError, match="didn't agree to a test"):
            session(monkeypatch, step.encode() + b"\nrest")
    assert box.changes == []


def test_only_the_step_test_gets_more_than_its_name(box, agreed, monkeypatch):
    got = []

    def follow(log):
        return "\nstep test: done\n"

    monkeypatch.setattr(access, "follow", follow)
    assert session(monkeypatch, b"test\n12\nabc", lambda stream: got.append(stream.read())) == 0
    assert got == [b"12\nabc"] and box.changes[-1][-2:] == ("step", "test")
    box.changes.clear()
    with pytest.raises(SetupError, match="a step is one word"):
        session(monkeypatch, b"survey\nreboot")
    assert box.changes == []


@pytest.mark.parametrize("step", [b"test\nx", b"survey"])
def test_one_connection_at_a_time(box, agreed, monkeypatch, step):
    """A second one is refused from the first one's start until its step has ended."""
    seen = []

    def second() -> None:
        with pytest.raises(SetupError, match="another step still runs"):
            session(monkeypatch, step, lambda stream: pytest.fail("it was taken"))
        seen.append(box.changes.copy())

    def receive(stream) -> None:
        second()

    def follow(log) -> str:
        second()
        return "\nstep test: done\n"

    monkeypatch.setattr(access, "follow", follow)
    assert session(monkeypatch, b"test\nx", receive) == 0
    assert len(seen) == 2 and seen[0] == [] and len(seen[1]) == 1
    monkeypatch.setattr(access, "follow", lambda log: "\nstep test: done\n")
    assert session(monkeypatch, b"test\nx") == 0  # and free again afterwards


def test_no_package_while_the_step_of_a_lost_connection_runs(box, agreed, monkeypatch):
    monkeypatch.setattr("chutes_setup.system.unit_active", lambda name: True)
    with pytest.raises(SetupError, match="another step still runs"):
        session(monkeypatch, b"test\nx", lambda stream: pytest.fail("it was taken"))


def test_the_key_line_hands_the_package_on(site, tmp_path):
    """The shell line in authorized_keys, run by a real shell with a stand-in for sudo."""
    line = access.key_line("ssh-ed25519 AAAA", ["8.8.4.4/32"], MOMENT, "/x")
    command = line.split('command="', 1)[1].rsplit('" ssh-ed25519', 1)[0].replace('\\"', '"')
    (tmp_path / "sudo").write_text('#!/bin/sh\necho "$*"\nexec cat\n')
    (tmp_path / "sudo").chmod(0o755)

    def run(asked: str, more: bytes) -> bytes:
        environment = {"PATH": f"{tmp_path}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": asked}
        return subprocess.run(
            ["sh", "-c", command], input=more, env=environment, capture_output=True
        ).stdout

    assert run("test", b"12\n\x00\xffabc") == b"-n /x session\ntest\n12\n\x00\xffabc"
    assert run("survey", b"more") == b"-n /x session\nsurvey"
    assert run("test; id $(id) `id`", b"more") == b"-n /x session\ntest; id $(id) `id`"


def test_the_step_agreement(box, agreed, capsys):
    trial.show_agreement()
    shown = json.loads(capsys.readouterr().out)
    assert (
        shown["agreement"]["id"] == agreed["id"]
        and shown["network"]["route"]["gateway"] == "10.0.0.1"
    )


def test_stop_ends_the_yes(box, agreed, capsys):
    box.put(box.root / access.END_SCRIPT, "x")
    main.stop()
    assert "There will be no test, and no disk is erased." in capsys.readouterr().out
    assert (
        f"/{access.AGREEMENT}" in access.end_script()
        and f"/{access.TEST_WORK}" in access.end_script()
    )
    main.status()
    said = capsys.readouterr().out
    assert "the text" in said and said.endswith("\nThis is over.\n")
