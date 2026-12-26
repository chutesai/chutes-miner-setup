"""The access Chutes gets to prepare this machine: limited, recorded, and over by itself.

One local account, `chutes-assist`, that a single SSH key can use, from Chutes' own addresses only,
until a fixed time. It has no shell and no password: the key runs `chutes-setup session`, which knows
the steps in STEPS and nothing else. A step that restarts the machine needs the owner's yes from the
setup, and one yes is good for one restart. The two steps for a test are there only after the owner
agreed to one: see trial.py. Every step is written down in /var/log/chutes-assist with all it sent,
where the account can't change it.

It ends in three ways: `chutes-setup stop`, the end time in the key line itself, and a systemd timer
that removes the account. The removal is a plain shell script, so it works without this program. A
step that is changing something then takes its change back first.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator

from chutes_setup import kernel, machine, survey, system
from chutes_setup.system import SetupError

ACCOUNT = "chutes-assist"
HOME = Path("var/lib/chutes-assist")
STATE = Path("etc/chutes-assist.json")
LOGS = Path("var/log/chutes-assist")
# The owner's yes to a test, and where a package for it is opened: see trial.py.
AGREEMENT = Path("etc/chutes-test.json")
TEST_WORK = Path("var/lib/chutes-test")
SUDOERS = Path("etc/sudoers.d/chutes-assist")
END_SCRIPT = Path("usr/local/sbin/chutes-assist-end")
EXPIRY = "chutes-assist-expiry"
STEP_UNIT = "chutes-assist-step"
LOCK = Path("run/chutes-assist.lock")
UNITS = Path("etc/systemd/system")
# systemd's note of when the timer last ran.
STAMP = Path(f"var/lib/systemd/timers/stamp-{EXPIRY}.timer")
START_OPTIONS = machine.START_OPTIONS
GRUB_MENU = Path("boot/grub/grub.cfg")
HOURS = 72
# So that Chutes still sees the last line of the step that restarts the machine.
RESTART_DELAY = 5
# How long `stop` waits for a step to take its change back.
END_SECONDS = 300
# step -> (what it does, whether it restarts the machine)
STEPS = {
    "survey": ("read the hardware, the firmware settings and which disks are in use", False),
    "check": ("check whether the machine is ready for Chutes", False),
    "why": (
        "read what the kernel said about errors and TDX before the last restart, and the processor's register for TDX",
        False,
    ),
    "kernel-options": ("turn on Intel TDX in Ubuntu's start options and restart once", True),
    "agreement": ("read what you agreed to, with serial numbers and network settings", False),
    "test": ("run the test you agreed to", False),
}
TEST_STEPS = ("agreement", "test")
PUBLIC_KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]{60,80}={0,2}")


def at(path: Path) -> Path:
    return system.ROOT / path


def write(path: Path, text: str, mode: int, *check: str) -> None:
    """Put a complete file in place at once; `check` is a tool that must accept it first."""
    target = at(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # sudo skips names with a dot, so it never reads this one.
    temporary = target.with_name(target.name + ".new")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(temporary, mode)
    if check:
        system.run(*check, str(temporary))
    os.replace(temporary, target)


def read_state() -> dict[str, Any] | None:
    try:
        return json.loads(at(STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def is_on() -> bool:
    return at(STATE).exists() or at(HOME).exists()


def key_and_addresses(site: dict[str, Any]) -> tuple[str, list[str]]:
    key, addresses = site["access_key"], site["access_addresses"]
    if key is None or not addresses:
        raise SetupError("this version has no key for Chutes, so it can't give access")
    if not PUBLIC_KEY.fullmatch(key):
        raise SetupError("Chutes' key in this version isn't one plain ed25519 key")
    for address in addresses:
        network = ipaddress.ip_network(address)
        if network.num_addresses > 256 or not network.is_global:
            raise SetupError("Chutes' addresses in this version are too wide or not public")
    return key, addresses


def fingerprint(key: str) -> str:
    """The key's short form, as ssh-keygen -l shows it."""
    digest = hashlib.sha256(base64.b64decode(key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


# ---------------------------------------------------------------- the files


def key_line(key: str, addresses: list[str], expires: datetime, command: str) -> str:
    """One key: only from `addresses`, only until `expires`, no shell, no forwarding. The end time
    is in the machine's own time zone, which every sshd understands. Only the step `test` gets more
    than its name: the package."""
    until = expires.astimezone().strftime("%Y%m%d%H%M%S")
    asked = '\\"$SSH_ORIGINAL_COMMAND\\"'
    session = (
        f"case {asked} in test) echo test; exec cat;; *) printf %s {asked};; esac | "
        f"sudo -n {command} session"
    )
    return (
        f'restrict,from="{",".join(addresses)}",expiry-time="{until}",command="{session}" '
        f"{key} {ACCOUNT}\n"
    )


def end_script() -> str:
    """First the key goes, so nothing new starts; then what is still open. A step that is changing
    something takes the change back when systemd stops it. Prints what was written down meanwhile."""
    return f"""#!/bin/sh
# Ends the access Chutes was given to prepare this machine. Written by chutes-setup; run by
# `chutes-setup stop` and by {EXPIRY}.timer.
before=$(cat /{LOGS}/history.log 2>/dev/null | wc -l)
rm -rf /{HOME} /{SUDOERS} /{AGREEMENT}
manager=user@$(id -u {ACCOUNT} 2>/dev/null).service
systemctl stop {STEP_UNIT}.service 2>/dev/null
rm -f /{STATE}
loginctl terminate-user {ACCOUNT} 2>/dev/null
# systemd's own helper for the account ends by itself; killed, it would stay in the list of failed units.
timeout 20 systemctl stop "$manager" 2>/dev/null
pkill -KILL -u {ACCOUNT} 2>/dev/null
# Once more: a connection that was open until now could have started a step.
systemctl stop {STEP_UNIT}.service 2>/dev/null
rm -rf /{STATE} /{AGREEMENT} /{TEST_WORK}
userdel -f {ACCOUNT} 2>/dev/null
systemctl stop {EXPIRY}.timer 2>/dev/null
rm -f /{STAMP}
echo "$(date -u +%FT%TZ) access ended" >> /{LOGS}/history.log
rm -f /{UNITS}/{EXPIRY}.service /{UNITS}/{EXPIRY}.timer \\
  /{UNITS}/timers.target.wants/{EXPIRY}.timer /{END_SCRIPT}
systemctl daemon-reload
tail -n "+$((before + 1))" /{LOGS}/history.log
! id {ACCOUNT} >/dev/null 2>&1
"""


def expiry_units(expires: datetime) -> dict[Path, str]:
    when = expires.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return {
        UNITS / f"{EXPIRY}.service": (
            "[Unit]\nDescription=End the access Chutes was given to prepare this machine\n\n"
            f"[Service]\nType=oneshot\nExecStart=/{END_SCRIPT}\n"
        ),
        # Persistent: a machine that was off at that time ends the access when it starts.
        UNITS / f"{EXPIRY}.timer": (
            "[Unit]\nDescription=When Chutes' access ends\n\n"
            f"[Timer]\nOnCalendar={when}\nPersistent=true\nAccuracySec=1s\n\n"
            "[Install]\nWantedBy=timers.target\n"
        ),
    }


def sudo_rule(command: str) -> str:
    return f"{ACCOUNT} ALL=(root) NOPASSWD: {command} session\n"


# ---------------------------------------------------------------- can Chutes connect


def ssh_settings(address: str | None = None) -> list[str]:
    """The SSH server's effective settings; with `address`, those for Chutes' account from there. The
    server answers only while /run/sshd exists, which Ubuntu makes when the first connection starts
    it."""
    if system.has("sshd"):
        at(Path("run/sshd")).mkdir(mode=0o755, exist_ok=True)
    who = ("-C", f"user={ACCOUNT},host={address},addr={address}") if address else ()
    return (system.output("sshd", "-T", *who) or "").splitlines()


def ssh_port(settings: list[str]) -> int:
    ports = [int(line.split()[1]) for line in settings if line.startswith("port ")]
    return 22 if 22 in ports or not ports else ports[0]


def setting(settings: list[str], name: str) -> str:
    """One of the SSH server's settings, all its lines together."""
    found = [line.partition(" ")[2] for line in settings if line.startswith(f"{name} ")]
    return " ".join(found).strip()


def takes_passwords(settings: list[str]) -> bool:
    return setting(settings, "passwordauthentication") == "yes"


def blocked(settings: list[str], addresses: list[str]) -> list[str]:
    """What on this machine keeps Chutes out, and what to do."""
    port = ssh_port(settings)
    found = []

    def change(what: str) -> None:
        found.append(f"{what} in /etc/ssh/sshd_config, then run: sudo systemctl reload ssh")

    def add(what: str, line: str) -> None:
        found.append(
            f'{what} At the end of /etc/ssh/sshd_config, add the line "Match User {ACCOUNT}" and '
            f'below it the line "{line}", then run: sudo systemctl reload ssh'
        )

    allowed_users = setting(settings, "allowusers")
    if allowed_users and ACCOUNT not in allowed_users.split():
        change(f"Your SSH server lets in only the users in its list. Add {ACCOUNT} to AllowUsers")
    allowed_groups = setting(settings, "allowgroups")
    if allowed_groups and ACCOUNT not in allowed_groups.split():
        change(f"Your SSH server lets in only some groups. Add {ACCOUNT} to AllowGroups")
    if ACCOUNT in setting(settings, "denyusers").split():
        change(f"Your SSH server refuses {ACCOUNT}. Take it out of DenyUsers")
    if setting(settings, "pubkeyauthentication") == "no":
        add("Your SSH server takes no keys.", "PubkeyAuthentication yes")
    files = setting(settings, "authorizedkeysfile")
    if files and ".ssh/authorized_keys" not in files.replace("%h/", "").split():
        add(
            "Your SSH server reads keys from another file.",
            "AuthorizedKeysFile .ssh/authorized_keys",
        )
    if setting(settings, "authenticationmethods") not in {"", "any", "publickey"}:
        add("Your SSH server wants more than a key.", "AuthenticationMethods publickey")
    firewall = system.output("ufw", "status") or ""
    named = r"(?:22|OpenSSH)" if port == 22 else str(port)
    if "Status: active" in firewall and not re.search(rf"^{named}\b.*ALLOW", firewall, re.M):
        rules = " && ".join(
            f"sudo ufw allow from {address} to any port {port} proto tcp" for address in addresses
        )
        found.append(f"The firewall on this machine blocks SSH. Run: {rules}")
    return found


def leftovers(settings: list[str], addresses: list[str], *, router: bool) -> list[str]:
    """What the owner changed for the access and can change back now."""
    found = []
    if router:
        found.append(
            "If your router sends a port to this machine's SSH, you can close that port now."
        )
    folder = at(Path("etc/ssh"))
    for path in (folder / "sshd_config", *sorted(folder.glob("sshd_config.d/*.conf"))):
        if ACCOUNT in system.read(path):
            found.append(
                f"You can take {ACCOUNT} out of /etc/ssh/{path.relative_to(folder)}, together with "
                f'the lines below "Match User {ACCOUNT}" if you added some.'
            )
    firewall = system.output("ufw", "status") or ""
    port = ssh_port(settings)
    for address in addresses:
        plain = re.escape(address.removesuffix("/32"))
        if re.search(rf"(?<![\d.]){plain}(?![\d.])", firewall):
            found.append(
                "You can remove the firewall rule: "
                f"sudo ufw delete allow from {address} to any port {port} proto tcp"
            )
    if at(START_OPTIONS).exists():
        found.append(
            f"Ubuntu still starts with Intel TDX on. To turn it off: sudo rm /{START_OPTIONS} && "
            "sudo update-grub"
        )
    return found


def host_key() -> str:
    """This machine's public SSH key, by which Chutes recognizes it."""
    fields = system.read(at(Path("etc/ssh/ssh_host_ed25519_key.pub"))).split()
    if len(fields) < 2 or not PUBLIC_KEY.fullmatch(" ".join(fields[:2])):
        raise SetupError(
            "this machine has no ed25519 SSH key. Run: sudo ssh-keygen -A, then start again"
        )
    return " ".join(fields[:2])


# ---------------------------------------------------------------- start and end


def record(text: str) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with at(LOGS / "history.log").open("a", encoding="utf-8") as handle:
        handle.write(f"{now} {text}\n")


def end_time(hours: int) -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=hours)


def start(site: dict[str, Any], *, may_restart: bool, expires: datetime) -> None:
    """Give the access. When anything fails, all of it is taken back."""
    key, addresses = key_and_addresses(site)
    end()  # an earlier end that was cut off can have left the account
    at(AGREEMENT).unlink(missing_ok=True)  # an earlier yes never counts for a new access
    if system.output("getent", "passwd", ACCOUNT):
        raise SetupError(
            f"this machine already has an account named {ACCOUNT}, and this program didn't make it. "
            f"If you don't need it, remove it: sudo userdel {ACCOUNT}"
        )
    command = system.own_command()
    at(LOGS).mkdir(mode=0o700, parents=True, exist_ok=True)
    # The way to end it exists before the way in.
    write(END_SCRIPT, end_script(), 0o755)
    for path, text in expiry_units(expires).items():
        write(path, text, 0o644)
    try:
        system.run("systemctl", "daemon-reload")
        system.run("systemctl", "enable", "--now", f"{EXPIRY}.timer")
        state = {"expires_at": expires.isoformat(), "may_restart": may_restart}
        write(STATE, json.dumps(state, indent=2) + "\n", 0o600)
        # A home and key file owned by root: the account can't add a key of its own.
        system.run(
            *("useradd", "--system", "--no-create-home", "--home-dir", f"/{HOME}"),
            *("--shell", "/bin/sh", "--password", "*", ACCOUNT),
        )
        write(SUDOERS, sudo_rule(command), 0o440, "visudo", "-c", "-q", "-f")
        at(HOME / ".ssh").mkdir(mode=0o755, parents=True)
        line = key_line(key, addresses, expires, command)
        write(HOME / ".ssh" / "authorized_keys", line, 0o644)
        may = "may restart the machine once" if may_restart else "may only look"
        record(f"access started until {expires.isoformat()}, {may}")
    except BaseException:
        end()
        raise


def end() -> str | None:
    """End the access. Returns what was written down meanwhile, or None when there was no access."""
    script = at(END_SCRIPT)
    return system.run(str(script)) if script.is_file() else None


def history() -> list[str]:
    return system.read(at(LOGS / "history.log")).splitlines()


# ---------------------------------------------------------------- Chutes' side of the key


def allowed(step: str, state: dict[str, Any] | None, now: datetime) -> None:
    """Refuse everything but the known steps, within the time and what the owner agreed to."""
    if state is None or now >= datetime.fromisoformat(state["expires_at"]):
        raise SetupError("the owner's permission has ended")
    if step not in STEPS:
        raise SetupError(f"unknown step; the steps are: {', '.join(STEPS)}")
    if step in TEST_STEPS and not at(AGREEMENT).exists():
        raise SetupError("the owner didn't agree to a test")
    if STEPS[step][1] and state.get("restarted"):
        raise SetupError(
            "the machine was restarted once, as agreed. Another restart needs a new yes: the owner "
            "runs sudo chutes-setup again"
        )
    if STEPS[step][1] and not state.get("may_restart"):
        raise SetupError(f"the owner didn't agree to '{step}'")


@contextlib.contextmanager
def alone() -> Iterator[None]:
    """One connection at a time, from its first word until its step has ended. A second one is refused."""
    at(LOCK).parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(at(LOCK), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("another step still runs") from None
        # The step of a connection that was lost runs on without it.
        if system.unit_active(f"{STEP_UNIT}.service"):
            raise SetupError("another step still runs")
        yield
    finally:
        os.close(descriptor)


def session(receive: Callable[[BinaryIO], None]) -> int:
    """All the key can do: one step, named on standard input. 0 when the step says it is done.
    `receive` takes the package that follows the word `test`."""
    stream = sys.stdin.buffer
    asked = stream.readline(200).decode("ascii", "replace").strip()
    try:
        with alone():
            return one_step(asked, stream, receive)
    except SetupError as error:
        record(f"refused {asked[:40]!r}: {error}")
        raise


def one_step(asked: str, stream: BinaryIO, receive: Callable[[BinaryIO], None]) -> int:
    allowed(asked, read_state(), datetime.now(timezone.utc))
    if asked == "test":
        receive(stream)
    elif stream.read(1):
        raise SetupError("a step is one word")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log = at(LOGS / f"{stamp}-{asked}.log")
    # Its own unit: a lost connection doesn't stop a step half-way, `chutes-setup stop` does, and
    # two steps can't run at once.
    system.run(
        *("systemd-run", "--quiet", "--collect", f"--unit={STEP_UNIT}"),
        *(f"--property=StandardOutput=append:{log}", f"--property=StandardError=append:{log}"),
        # `stop` asks the step alone, and gives it time to take a change back.
        *("--property=KillMode=mixed", f"--property=TimeoutStopSec={END_SECONDS}"),
        *(system.own_command(), "step", asked),
    )
    record(f"step {asked}, output in {log.name}")
    return 0 if follow(log).endswith(f"\n{finished(asked)}\n") else 1


def finished(step: str) -> str:
    return f"step {step}: done"


def follow(log: Path) -> str:
    """Show a step's output while it runs. Returns the end of it."""
    position, end_of_text, active = 0, "", True
    while active:
        active = system.unit_active(f"{STEP_UNIT}.service")
        if log.is_file():
            with log.open(encoding="utf-8", errors="replace") as handle:
                handle.seek(position)
                text = handle.read()
                position = handle.tell()
            print(text, end="", flush=True)
            end_of_text = (end_of_text + text)[-200:]
        if active:
            time.sleep(1)
    return end_of_text


# ---------------------------------------------------------------- the steps


def step(name: str, more: dict[str, Callable[[], None]]) -> None:
    """Run one step of `session` (in its own unit, its output in the log). `more`: the test's steps."""
    allowed(name, read_state(), datetime.now(timezone.utc))
    if name == "kernel-options":
        kernel_options()
        return
    if name in more:
        more[name]()
    elif name == "survey":
        print(json.dumps(survey.collect(), indent=1))
    elif name == "check":
        check(folders=False)
    else:
        why()
    print(f"\n{finished(name)}", flush=True)


def check(*, folders: bool = True) -> None:
    """The machine in words, and one line for Chutes' own script. `folders`: name the folders that
    disks are mounted at, on the owner's own screen only."""
    found = machine.look()
    print("\n".join(machine.describe(found, folders)))
    for problem in [found.refusal] if found.refusal else found.changes():
        print(f"To change: {problem}")
    print(f"\nresult: {found.result()}")


def why() -> None:
    print("The kernel's lines before the last restart that this program knows:")
    log = system.output("journalctl", "-k", "-b", "-1", "-o", "cat", "--no-pager")
    print("\n".join(kernel.news(log or "")))
    keys = machine.tdx_keys()
    said = (
        "can't be read" if keys is None else f"{keys} (0 means that Intel TDX is off in the BIOS)"
    )
    print(f"The processor's keys for Intel TDX, register 0x87: {said}")
    crashes = [path for path in at(Path("var/lib/systemd/pstore")).glob("*")]
    print(f"Crash records: {len(crashes)}")
    print(f"Start options now: {' '.join(survey.kernel_options()) or 'none of interest'}")


def kernel_options() -> None:
    """Set the start options a TDX machine needs, and restart it once.

    `stop` before the restart takes the options back. It never cuts update-grub off, because a menu
    that is half written could keep the machine from starting.
    """
    tdx = machine.look().tdx
    if tdx != "options":
        raise SetupError(f"the start options aren't what is missing here (TDX: {tdx})")
    if not system.has("update-grub") or not at(GRUB_MENU).is_file():
        raise SetupError(f"Ubuntu's start menu (/{GRUB_MENU}) isn't there, so nothing was changed")
    ended: list[int] = []
    signal.signal(signal.SIGTERM, lambda number, _frame: ended.append(number))
    wanted = " ".join(machine.KERNEL_OPTIONS)
    line = f'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT {wanted}"\n'
    try:
        write(START_OPTIONS, line, 0o644)
        system.run("update-grub")
        if wanted not in system.read(at(GRUB_MENU)):
            raise SetupError("the start menu didn't take the options")
        state = read_state()
        if state is not None and not ended:
            # One restart for one yes, whatever the machine starts with afterwards.
            used = {**state, "may_restart": False, "restarted": True}
            write(STATE, json.dumps(used, indent=2) + "\n", 0o600)
            print(f"Ubuntu starts with {wanted} from now on (/{START_OPTIONS}).")
            print("The machine restarts now.")
            print(f"\n{finished('kernel-options')}", flush=True)
        for _tenth in range(RESTART_DELAY * 10):
            if ended:
                break
            time.sleep(0.1)
        if ended or state is None:
            raise SetupError("the access was ended before the restart")
    except BaseException:
        take_back(wanted)
        raise
    system.run("systemctl", "reboot")


def take_back(wanted: str) -> None:
    """Undo the start options, and write it down."""
    at(START_OPTIONS).unlink(missing_ok=True)
    try:
        system.run("update-grub")
        left = wanted in system.read(at(GRUB_MENU))
    except SetupError:
        left = True
    said = f"took back Ubuntu's start options (/{START_OPTIONS})"
    if left:
        said += ", but the start menu still has them. Run: sudo update-grub"
    print(f"Chutes-setup {said}.", flush=True)
    record(said)
