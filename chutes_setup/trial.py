"""The test: Chutes' own system on this machine, once, when the owner agreed to it.

What the owner agrees to is one text. It is on the screen before the yes, and stays word for word in
/var/log/chutes-assist and in `chutes-setup status`.

This program doesn't hold the test itself. Chutes sends it as a package, and that package runs with
full rights: its limits are what Chutes promises in the text. So this program accepts a package only
with a signature of the one key for it, made for this machine and this one yes, before its
end time, and each package once. A copy stays in /var/log/chutes-assist for the owner.

That key, `package_key` in site.json, is for packages only. Without one there is no test.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO

from chutes_setup import access, machine, survey, system
from chutes_setup.report import plain
from chutes_setup.system import SetupError

AGREEMENT = access.AGREEMENT
WORK = access.TEST_WORK
DAYS = 7
TEST_HOURS = 20
# How often Chutes' system may start again during one test, after its first start.
MORE_STARTS = 3
GPUS = 8
UBUNTUS = (" 22.04", " 24.04", " 26.04")
# A test that starts later than this before the end of the yes would outlive it.
LAST_START = timedelta(hours=TEST_HOURS + 1)
# What a signature is for: one made for a login or for anything else is no signature here.
NAMESPACE = "chutes-setup-test"
MAX_SIGNATURE, MAX_PACKAGE = 4096, 64 * 1024 * 1024
# A connection that sends nothing more can't keep the next one out for longer.
TRANSFER_SECONDS = 600
ACTIONS = ("start", "finish")
# How long looking for what is on the disks may take, all together.
LOOK_SECONDS = 20
# The names a disk has from its maker. The ones LVM and RAID give go away with what is on it.
OWN_NAMES = ("ata-", "nvme-", "sas-", "scsi-", "virtio-", "wwn-")
MODEL = re.compile(r"models--([\w.-]+?)--([\w.-]+)")


# ---------------------------------------------------------------- what is on the disks


def names_of(disk: machine.Disk) -> list[str]:
    """The names that stay with a disk when it gets another place: /dev/disk/by-id, never a partition."""
    folder = access.at(Path("dev/disk/by-id"))
    found = []
    for link in sorted(folder.iterdir()) if folder.is_dir() else []:
        own = link.is_symlink() and link.name.startswith(OWN_NAMES)
        if own and Path(os.readlink(link)).name == disk.name:
            found.append(link.name)
    return found


def offered(found: machine.Machine) -> list[machine.Disk]:
    """The disks the owner can name: free NVMe drives with a name of their own by which they are found again."""
    return [
        disk
        for disk in found.disks
        if disk.kept is None
        and disk.serial
        and re.fullmatch(r"nvme\d+n1", disk.name)
        and names_of(disk)
    ]


def folder_size(path: Path, until: float) -> tuple[int, bool]:
    """(bytes on the disk, whether all of it was counted), without leaving this file system."""
    total, todo, device = 0, [path], path.lstat().st_dev
    while todo:
        try:
            with os.scandir(todo.pop()) as entries:
                for entry in entries:
                    if time.monotonic() > until:
                        return total, False
                    seen = entry.stat(follow_symlinks=False)
                    if seen.st_dev == device:
                        total += seen.st_blocks * 512
                        if entry.is_dir(follow_symlinks=False):
                            todo.append(Path(entry.path))
        except OSError:
            continue
    return total, True


def models_in(folder: Path, until: float) -> set[str]:
    """Models from Hugging Face that were downloaded below this folder."""
    found, todo = set(), [(folder, 0)]
    while todo and time.monotonic() < until:
        place, depth = todo.pop()
        try:
            children = [entry for entry in os.scandir(place) if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for child in children:
            if match := MODEL.fullmatch(child.name):
                found.add(f"{match.group(1)}/{match.group(2)}")
            elif depth < 5:
                todo.append((Path(child.path), depth + 1))
    return found


def contents(disk: machine.Disk, until: float) -> list[str]:
    """What would be lost with this disk, for the owner's own screen."""
    if disk.empty:
        return ["nothing was found on it (no partition, no file system)"]
    lines = []
    for mount in sorted(disk.mounts):
        folder = access.at(Path(mount.lstrip("/")))
        found = []
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if entry.name == "lost+found" or entry.is_symlink():
                continue
            try:
                if entry.lstat().st_dev != folder.lstat().st_dev:
                    continue  # another disk is mounted there
                size, whole = (
                    folder_size(entry, until) if entry.is_dir() else (entry.lstat().st_size, True)
                )
            except OSError:
                continue
            found.append(
                (
                    size,
                    f"{plain(entry.name, 60) or '?'} "
                    f"({'' if whole else 'more than '}{machine.size_text(size)})",
                )
            )
        found.sort(reverse=True)
        named = ", ".join(text for _size, text in found[:6]) or "no files"
        lines.append(
            f"{plain(mount)}: {named}" + (f", and {len(found) - 6} more" if len(found) > 6 else "")
        )
        if models := sorted(models_in(folder, until)):
            lines.append(
                f"downloaded models: {', '.join(models[:8])}"
                + (", and more" if len(models) > 8 else "")
            )
    return lines or ["it has data, and this program can't show what: please look yourself"]


def show_disks(disks: list[machine.Disk]) -> None:
    until = time.monotonic() + LOOK_SECONDS
    for disk in disks:
        print(f"    {disk.name}  {machine.size_text(disk.size)}  {plain(disk.model)}")
        for line in contents(disk, until):
            print(f"        {line}")


def choice(
    typed: str, disks: list[machine.Disk], everything: list[machine.Disk], least: int
) -> str | None:
    """The names as one clean text, "none", or None when these can't be erased alone."""
    chosen = typed.replace(",", " ").split()
    if chosen == ["none"]:
        return "none"
    if not chosen or not set(chosen) <= {disk.name for disk in disks} or len(set(chosen)) < least:
        return None
    for disk in everything:
        if disk.name in chosen:
            for other in everything:
                if other.name not in chosen and other.volumes & disk.volumes:
                    print(
                        f"  {disk.name} and {other.name} belong together (RAID or LVM): both or none."
                    )
                    return None
    return " ".join(disk.name for disk in disks if disk.name in chosen)


# ---------------------------------------------------------------- what the owner agrees to


def words(
    *,
    until: datetime,
    may_restart: bool,
    disks: list[machine.Disk],
    may_stop: bool,
    addresses: str,
    fingerprint: str,
    package_fingerprint: str,
    name: str,
    tunnel: bool = False,
) -> str:
    """The whole text. Every sentence is a promise that the package has to keep."""
    steps = [
        "Look at it: read the hardware, the settings, which disks are in use, and what the kernel said about "
        "errors and TDX. For the test also the serial numbers of the disks below and the network settings "
        "(addresses, gateway, network card, name servers)."
    ]
    if may_restart:
        steps.append(
            "Turn on Intel TDX in Ubuntu's start options, and restart the machine once for it."
        )
    steps.append(
        f"Test it once with Chutes' own system, for at most {TEST_HOURS} hours, at a time that Chutes agrees "
        f"with you ({name} on Discord). The hours count from when your own programs stop."
    )
    stop = (
        "Your virtual machines and containers are stopped then, if they still run."
        if may_stop
        else "You stop your virtual machines and containers yourself before, and tell Chutes when. If they still run,\n"
        "    there is no test."
    )
    way = (
        [
            "  - Chutes' system uses your WireGuard tunnel. A copy of its keys goes from your Ubuntu into Chutes' system",
            "    on this machine, and nowhere else. The copy is erased at the end, and the keys in your Ubuntu stay.",
            "    Chutes gets the addresses of both ends of the tunnel and the network card below it, never a key.",
            "    Before the restart, the machine's hardware clock is set to the right time, because a tunnel needs it.",
        ]
        if tunnel
        else []
    )
    named = [
        f"{disk.name}: {machine.size_text(disk.size)}, {plain(disk.model)}, serial {plain(disk.serial)}"
        for disk in disks
    ]
    lines = [
        f"Chutes may do this on this machine until {until:%Y-%m-%d %H:%M} UTC ({DAYS} days):",
        *(f"  {number}. {step}" for number, step in enumerate(steps, 1)),
        "",
        "In the test:",
        f"  - {stop}",
        "  - These disks are erased:",
        *(f"      {line}" for line in named),
        "    Everything on them will be erased when the test starts, also what is added until then.",
        f"  - The machine restarts into Chutes' system, during the test up to {MORE_STARTS} more times, and at the end back",
        "    into your Ubuntu. Until then your Ubuntu is off: you can't log in, and none of your programs run.",
        "  - If the machine's board has a watchdog, Chutes can use it for these starts: it resets the machine when",
        "    Chutes' system hangs while it starts, but not in every case. Chutes switches it off again, at the latest",
        "    when your Ubuntu is back.",
        "  - The GPUs' protection mode is changed.",
        *way,
        "  - If the machine doesn't start again by itself, somebody has to switch it off and on by hand. Then it",
        "    starts your Ubuntu. If Chutes' system starts once more, do it again. You can also end the test early that",
        "    way.",
        "",
        "At the end of the test:",
        "  - The GPUs' protection mode is as it was before.",
        "  - The machine starts your Ubuntu again. Chutes' system and Chutes' access are removed.",
        "  - The disks above are empty, without a file system. You set up again what was on them.",
        "  - You start your virtual machines and containers again.",
        "  - If Chutes turned on Intel TDX in Ubuntu, it stays on.",
        "If the test is called off before a disk is erased, Chutes starts the containers again that it stopped. A",
        "container that you started with --rm is gone when it stops: you start it anew. Your virtual machines you",
        "start again yourself.",
        "",
        "The disk with Ubuntu isn't erased. During the test it can hold Chutes' start files and an entry in",
        "Ubuntu's start menu. In /etc/fstab, the lines of the erased disks are switched off, and a copy is kept.",
        "",
        "For the test, a program of Chutes runs with full rights (root). It can read and change everything on",
        "this machine. The same is true for Chutes' system while it runs. The limits of both are what Chutes",
        "promises in this text. The machine accepts the program only with Chutes' signature for this machine and",
        f"this yes, and keeps a copy for you to read in /{access.LOGS}. What happens in Chutes' system",
        "during the test isn't recorded there.",
        f"Chutes' program for the test must be signed with this key: {package_fingerprint}.",
        "",
        f"Chutes connects to your Ubuntu only from {addresses}, with the key {fingerprint}.",
        "You can take all of this back at any time before the test starts: sudo chutes-setup stop",
    ]
    return "\n".join(lines)


def described(disk: machine.Disk) -> dict[str, Any]:
    return {
        "name": disk.name,
        "ids": names_of(disk),
        "serial": disk.serial,
        "size": disk.size,
        "model": disk.model,
    }


def agreed(text: str, disks: list[machine.Disk], may_stop: bool, until: datetime) -> None:
    """Keep what the owner agreed to: for the machine, and word for word for the owner."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    document = {
        "id": secrets.token_hex(8),
        "agreed_at": now.isoformat(),
        "until": until.isoformat(),
        "machine": fingerprint_of_machine(),
        "may_stop": may_stop,
        "disks": [described(disk) for disk in disks],
        "started_at": None,
        "packages": [],
    }
    access.write(AGREEMENT, json.dumps(document, indent=1) + "\n", 0o600)
    said = f"You agreed to this on {now:%Y-%m-%d} at {now:%H:%M} UTC:\n\n{text}\n"
    access.write(access.LOGS / f"{now:%Y%m%dT%H%M%SZ}-agreement.txt", said, 0o600)
    access.record(f"the owner agreed to a test of {', '.join(disk.name for disk in disks)}")


def read() -> dict[str, Any] | None:
    try:
        return json.loads(access.at(AGREEMENT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def last_words() -> str:
    """The text of the last yes, with its date."""
    kept = sorted(access.at(access.LOGS).glob("*-agreement.txt"))
    return system.read(kept[-1]) if kept else ""


def mark_started() -> None:
    """For the package, right before the first thing it can't take back: from here on the yes is used."""
    agreement = read()
    if agreement is None:
        raise SetupError("the owner's yes is gone")
    agreement["started_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    access.write(AGREEMENT, json.dumps(agreement, indent=1) + "\n", 0o600)
    access.record("the test started")


def fingerprint_of_machine() -> str:
    return hashlib.sha256(access.host_key().encode()).hexdigest()


# ---------------------------------------------------------------- the steps


def network() -> dict[str, Any]:
    route, link = survey.uplink()
    names = system.read(access.at(Path("run/systemd/resolve/resolv.conf")))
    servers = re.findall(r"^nameserver (\S+)", names, re.MULTILINE)
    return {
        "route": route,
        "link": link,
        "nameservers": servers,
        "tunnel": survey.tunnel(link),
    }


# Ways out that Chutes' system can be given: a card, and what Ubuntu puts together from cards.
WAYS = {"card", "bond", "bridge", "vlan"}


def way_out() -> str:
    """How this machine reaches the internet: "card", "wireguard", another kind of tunnel, or "unknown"."""
    try:
        return survey.uplink_kind()["kind"]
    except (survey.Unavailable, KeyError, IndexError, ValueError):
        return "unknown"


def way_in_words(way: str) -> str | None:
    """For the owner, when it is more than a card; `not_here` says it again when there can't be a test for it."""
    if way in WAYS | {"unknown"}:
        return None
    if way != "wireguard":
        return (
            f"Your internet connection goes through a VPN or tunnel ({plain(way, 20)}). Chutes' system can't use this "
            "kind yet."
        )
    try:
        far = ", ".join(each["address"] for each in survey.tunnel(survey.uplink()[1])["far"])
    except (survey.Unavailable, KeyError, IndexError, TypeError, ValueError):
        return (
            "Your internet connection goes through a WireGuard tunnel that this program can't read. It needs the "
            "command wg: sudo apt install wireguard-tools"
        )
    return (
        f"Your internet connection goes through a WireGuard tunnel to {far}. In a test Chutes' system uses the same "
        "tunnel, on this machine only."
    )


def one_disk_starts() -> bool:
    """The EFI partition is on exactly one physical disk. The start menu writes a note there, and in a mirror it could reach only
    one half."""
    source = (system.output("findmnt", "-no", "SOURCE", "/boot/efi") or "").strip()
    rows = (
        (system.output("lsblk", "--inverse", "-nro", "KNAME,TYPE", source) or "") if source else ""
    )
    under = {tuple(line.split()) for line in rows.splitlines()}
    return sum(kind == "disk" for _name, kind in under) == 1 and {
        kind for _name, kind in under
    } <= {"disk", "part", "raid1"}


def not_here(found: machine.Machine, way: str) -> str | None:
    """Why Chutes can't test this machine now, or None. A test has only ever run on what passes here,
    on Ubuntu 22.04 and 24.04 only in virtual machines."""
    if found.result() not in {"ready", "kernel-options"} or not found.known():
        return "see 3"
    if not found.ubuntu.endswith(UBUNTUS):
        return "it needs Ubuntu 22.04, 24.04 or 26.04"
    if len(found.gpu_ids) != GPUS or len(set(found.gpu_ids)) != 1:
        return f"it needs {GPUS} GPUs of one type"
    if way not in WAYS | {"wireguard"}:
        what = (
            "can't be read"
            if way == "unknown"
            else f"goes through a VPN or tunnel ({plain(way, 20)})"
        )
        return f"its way to the internet {what}, and Chutes' system can't use that yet"
    if way == "wireguard" and "can't read" in str(way_in_words(way)):
        return "the settings of its WireGuard tunnel can't be read: see 2"
    if not one_disk_starts():
        return "its EFI partition (/boot/efi) isn't on one single disk"
    return None


def show_agreement() -> None:
    """The step `agreement`: what Chutes needs to make the start files for this machine."""
    print(json.dumps({"agreement": read(), "network": network()}, indent=1))


def receive(stream: BinaryIO, site: dict[str, Any]) -> None:
    """Take one package from Chutes: a line with the signature's length, the signature, the archive.

    Nothing in it is opened before its signature fits. The caller lets only one connection in at a time."""
    agreement = read()
    if agreement is None:
        raise SetupError("the owner didn't agree to a test")
    key = package_key(site)
    if key is None:
        raise SetupError("this version has no key for packages")

    def too_slow(_number: int, _frame: Any) -> None:
        raise SetupError("the package took too long")

    before = signal.signal(signal.SIGALRM, too_slow)
    signal.alarm(TRANSFER_SECONDS)
    try:
        take(stream, key, agreement)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


def package_key(site: dict[str, Any]) -> str | None:
    key = site["package_key"]
    if key is not None and not access.PUBLIC_KEY.fullmatch(key):
        raise SetupError("Chutes' key for packages in this version isn't one plain ed25519 key")
    return key


def take(stream: BinaryIO, key: str, agreement: dict[str, Any]) -> None:
    head = stream.readline(20).strip()
    if not head.isdigit() or not 0 < int(head) <= MAX_SIGNATURE:
        raise SetupError("this is no package")
    work = access.at(WORK)
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(mode=0o700, parents=True)
    try:
        archive, signature, signers = (
            work / "package.tar.gz",
            work / "package.sig",
            work / "signers",
        )
        signature.write_bytes(stream.read(int(head)))
        size = 0
        with archive.open("xb") as handle:
            while block := stream.read(1 << 20):
                size += len(block)
                if size > MAX_PACKAGE or shutil.disk_usage(work).free < MAX_PACKAGE:
                    raise SetupError("the package is too large, or the disk is full")
                handle.write(block)
        signers.write_text(f'chutes namespaces="{NAMESPACE}" {key}\n')
        if not signed(archive, signature, signers):
            raise SetupError("the package isn't signed by Chutes")
        digest = file_digest(archive)
        with tarfile.open(archive) as opened:
            order = read_order(opened)
            check_order(order, agreement, digest)
            opened.extractall(work / "package", filter="data")
        kept = access.LOGS / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-package"
        for source, end in ((archive, ".tar.gz"), (signature, ".sig")):
            shutil.copyfile(source, access.at(Path(f"{kept}{end}")))
        # `stop` can have come while the package was on its way: its yes must not come back.
        if read() != agreement:
            raise SetupError("the owner's yes has ended meanwhile")
        agreement["packages"].append(digest)
        access.write(AGREEMENT, json.dumps(agreement, indent=1) + "\n", 0o600)
        access.record(f"took a package from Chutes, sha256 {digest}, to {order['action']} the test")
    except (OSError, EOFError, tarfile.TarError) as error:
        shutil.rmtree(work, ignore_errors=True)
        raise SetupError(f"the package can't be used ({type(error).__name__})") from None
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise


def file_digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def signed(archive: Path, signature: Path, signers: Path) -> bool:
    """SSH's own check of a signature, for exactly our key and our purpose."""
    with archive.open("rb") as handle:
        done = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                signers,
                "-I",
                "chutes",
                "-n",
                NAMESPACE,
                "-s",
                signature,
            ],
            stdin=handle,
            capture_output=True,
            env=system.TOOLS,
            check=False,
        )
    return done.returncode == 0


def read_order(archive: tarfile.TarFile) -> dict[str, Any]:
    first = archive.next()
    if first is None or first.name != "order.json" or not first.isfile() or first.size > 4096:
        raise SetupError("the package doesn't say what it is for")
    try:
        order = json.loads(archive.extractfile(first).read())
        assert isinstance(order, dict)
        return {name: str(order[name]) for name in ("action", "machine", "agreement", "not_after")}
    except (ValueError, KeyError, AssertionError):
        raise SetupError("the package doesn't say what it is for") from None


def check_order(order: dict[str, Any], agreement: dict[str, Any], digest: str) -> None:
    """For this machine, this yes and now; each package once, and one start for one yes."""
    now = datetime.now(timezone.utc)
    if order["machine"] != agreement["machine"] or order["machine"] != fingerprint_of_machine():
        raise SetupError("the package is for another machine")
    if order["agreement"] != agreement["id"]:
        raise SetupError("the package is for another yes")
    try:
        late = now >= datetime.fromisoformat(order["not_after"])
    except (ValueError, TypeError):
        raise SetupError("the package has no end time") from None
    if late:
        raise SetupError("the package is too old")
    if digest in agreement["packages"]:
        raise SetupError("this package was used already")
    if order["action"] not in ACTIONS:
        raise SetupError("the package asks for something this version doesn't know")
    if order["action"] == "start":
        if agreement["started_at"]:
            raise SetupError("the one test was started already. Another one needs a new yes")
        if now > datetime.fromisoformat(agreement["until"]) - LAST_START:
            raise SetupError("the owner's yes ends too soon for a test")
    elif not agreement["started_at"]:
        raise SetupError("no test was started")


def run() -> None:
    """The step `test`, in its own unit: start the program in the package that receive() accepted."""
    package = access.at(WORK) / "package"
    if not (package / "main.py").is_file():
        raise SetupError("there is no package to run")
    sys.path.insert(0, str(package))
    try:
        runpy.run_path(str(package / "main.py"), run_name="__main__")
    except SystemExit as end:
        if end.code not in (None, 0):
            raise SetupError(f"the test's program stopped with {end.code}") from None
