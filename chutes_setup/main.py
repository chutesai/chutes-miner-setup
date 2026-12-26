"""The command `chutes-setup`.

Without a word after it, it looks at this machine, asks what it can't find out, and, with the
owner's yes, gives Chutes the limited access of access.py, with or without the test of trial.py. It
ends with a short text to send.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from chutes_setup import (
    VERSION,
    access,
    machine,
    network,
    report,
    send,
    survey,
    system,
    trial,
)
from chutes_setup.system import SetupError

REPORT = access.LOGS / "report.txt"


def site() -> dict[str, Any]:
    return json.loads((Path(__file__).parent / "site.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- questions


def ask(question: str, default: str, accept: Callable[[str], str | None], hint: str) -> str:
    """One question; Enter takes the default. `accept` gives the answer's clean form, or None."""
    for _attempt in range(4):
        try:
            typed = input(f"{question} [{default}]: ").strip()
        except EOFError:
            raise SetupError("nobody can answer here: start it in a terminal") from None
        answer = accept(typed or default)
        if answer is not None:
            return answer
        print(f"  {hint}")
    raise SetupError("no answer that can be used; start it again")


def yes_or_no(typed: str) -> str | None:
    word = typed.lower()
    return {"yes": "yes", "y": "yes", "no": "no", "n": "no"}.get(word)


def agree(question: str) -> bool:
    return ask(question, "no", yes_or_no, "Please type yes or no.") == "yes"


def port_number(typed: str) -> str | None:
    return typed if typed.isdecimal() and 0 < int(typed) < 65536 else None


def title(number: int, text: str) -> None:
    print(f"\n{number}. {text}")


# ---------------------------------------------------------------- the setup


def own_addresses() -> list[str]:
    try:
        _route, link = survey.uplink()
    except (survey.Unavailable, KeyError, IndexError, ValueError):
        return []
    return [item["local"] for item in link.get("addr_info", []) if item.get("family") == "inet"]


def ask_country() -> str:
    return ask("In which country is the machine?", "skip", lambda typed: typed, "").replace(
        "skip", "not given"
    )


def public_address() -> str | None:
    return next((a for a in own_addresses() if ipaddress.ip_address(a).is_global), None)


def ask_name() -> str:
    """How Chutes can answer. A name only: no link, no mail program's angle brackets."""
    return ask(
        "Under which name can Chutes answer you on Discord?",
        "none",
        lambda typed: report.name(typed),
        "Please type your Discord username, for example miner_7, or press Enter.",
    )


def ask_outside(
    public: str | None, found: str | None, ssh: list[str], chutes: list[str]
) -> tuple[str, int, str]:
    """The address and port Chutes connects to, and what the owner says about the other ports."""
    inside_port = access.ssh_port(ssh)
    if public is not None:
        print(f"  This machine has its own public address, {public}.")
        print(f"  Please let the ports {report.PORTS}, in from outside.")
        ports = "own public address"
    else:
        print("  This machine is behind a router (it has only a private address).")
        print("  On the router, please set up two things:")
        print(f"    - Send the ports {report.PORTS}, to this machine, with the same numbers.")
        print(
            f"    - Send one more TCP port to its SSH (port {inside_port} here), and let only this"
        )
        print(f"      address in there: {network_text(chutes)}. That is Chutes.")
        if access.takes_passwords(ssh):
            print(
                "      This machine's SSH takes passwords. Without this limit, anybody can try some."
            )
        ports = ""
    host = ask(
        "  Which address do people outside use for this machine?",
        public or found or "unknown",
        lambda typed: "unknown" if typed == "unknown" else report.outside_host(typed),
        "Please type a public address, like the one a what-is-my-IP page shows, or a host name.",
    )
    port = ask(
        "  Which port do people outside use for this machine's SSH?"
        if public
        else "  Which port on your router goes to SSH on this machine?",
        str(inside_port),
        port_number,
        "Please type a number from 1 to 65535.",
    )
    if not ports:
        forwarded = ask(
            f"  Does your router send the ports {report.PORTS}, to this machine?",
            "later",
            lambda typed: "later" if typed == "later" else yes_or_no(typed),
            "Please type yes, no or later.",
        )
        ports = f"forwarded {forwarded}"
    print("  Chutes doesn't check these ports.")
    return host, int(port), f"{report.PORTS}, {ports}, not checked"


def network_text(addresses: list[str]) -> str:
    return ", ".join(address.removesuffix("/32") for address in addresses)


def ask_console() -> str:
    return ask(
        "If the machine doesn't start again, can you still see its screen, for example with iDRAC, "
        "iLO or IPMI?",
        "no",
        yes_or_no,
        "Please type yes or no.",
    )


def ask_test(
    settings: dict[str, Any], found: machine.Machine, name: str, way: str
) -> tuple[list[machine.Disk], bool, str]:
    """The disks Chutes may erase for a test, whether it may stop the owner's own programs, and the owner's name."""
    nothing: tuple[list[machine.Disk], bool, str] = ([], False, name)
    if why := trial.not_here(found, way):
        print(f"  No test is possible yet: {why}. Chutes can still look at the machine.")
        return nothing
    if trial.package_key(settings) is None:
        print("  This version can't run a test.")
        return nothing
    disks = trial.offered(found)
    # Beside a RAID Chutes' start files have no place, so they need a data disk of their own.
    least = 1 if found.beside_ubuntu() else 2
    if len(disks) < least:
        needed = "an NVMe data disk" if least == 1 else "two NVMe data disks"
        print(f"  No test is possible here: it needs {needed} that Ubuntu doesn't use.")
        return nothing
    print(
        f"  Chutes can test this machine once with its own system, for at most {trial.TEST_HOURS} hours."
    )
    print("  You don't have to agree to a test. Then Chutes only looks at the machine.")
    print("  Chutes erases the data disks that you name for the test. These are there:")
    trial.show_disks(disks)
    if least == 2:
        print("  The test needs two of them: see 3.")
    wanted = [disk.name for disk in machine.proposed(found.disks) if disk in disks]
    names = ask(
        "  Which disks may Chutes erase for the test? Type none for no test",
        " ".join(wanted) if len(wanted) >= least else "none",
        lambda typed: trial.choice(typed, disks, found.disks, least),
        f"Please type names from this list, or none: {' '.join(disk.name for disk in disks)}",
    )
    if names == "none":
        return nothing
    if name == "none":
        print("  For a test Chutes has to agree on a time with you.")
        name = ask_name()
        if name == "none":
            print("  Without a name there is no test.")
            return nothing
    stop = ask(
        "  If your virtual machines or containers still run then, may Chutes stop them?",
        "yes",
        yes_or_no,
        "Please type yes or no.",
    )
    return [disk for disk in disks if disk.name in names.split()], stop == "yes", name


def explain_access(settings: dict[str, Any], may_restart: bool) -> None:
    key, addresses = access.key_and_addresses(settings)
    print(f"  Chutes connects only from {network_text(addresses)}, with the key")
    print(f"  {access.fingerprint(key)}")
    if settings["access_page"]:
        print(f"  The same two are on {settings['access_page']}")
    print(f"  For {access.HOURS} hours Chutes can:")
    for name, (what, restarts) in access.STEPS.items():
        if name not in access.TEST_STEPS and (may_restart or not restarts):
            print(f"    - {what}")
    print("  Chutes can't do anything else: no test, no shell, no files, no wallet.")
    print(f"  You can read every step, and all it sent, in /{access.LOGS}.")
    print("  You can end the access at any time: sudo chutes-setup stop")


def setup() -> None:
    settings = site()
    print(f"Chutes machine setup {VERSION}")
    if access.is_on():
        status()
        if not agree("Start again from the beginning? This ends the access Chutes has now."):
            text = system.read(access.at(REPORT))
            print(f"\nThis is the text for Chutes again:\n\n{text}\n")
            offer_to_send(settings, text)
            return
        access.end()
    print("It looks at this machine first. It changes nothing before you say yes.")

    title(1, "Your machine")
    found = machine.look()
    for line in machine.describe(found):
        print(f"  {line}")
    if found.refusal:
        raise SetupError(found.refusal)
    ssh = access.ssh_settings()
    if not ssh:
        raise SetupError(
            "no SSH server is installed, so Chutes can't connect. Run: sudo apt install "
            "openssh-server, then: sudo chutes-setup"
        )
    host_key = access.host_key()

    title(2, "The internet connection")
    print(f"  {network.ANNOUNCEMENT}")
    tested, outside = None, None
    if ask("  Start?", "yes", yes_or_no, "Please type yes or no.") == "yes":
        tested = network.test(settings)
        outside = network.outside_address()
        for line in network.describe(settings, tested):
            print(f"  {line}")
    way = trial.way_out()
    if said := trial.way_in_words(way):
        print(f"  {said}")

    title(3, "Is it ready?")
    changes = found.changes()
    if changes:
        print("  Not yet. To change:")
        for change in changes:
            print(f"    - {change}")
        if found.result() == "owner":
            print("  After that, start this again: sudo chutes-setup")
            print("  (After a new Ubuntu, paste the install line again.)")
    elif found.known() and not found.amd:
        print("  Yes. Chutes prepares this type of machine together with you.")
    kernel = (
        machine.NEWER_KERNELS.get(found.ubuntu.split()[-1]) if found.tdx == "bios-only" else None
    )
    if kernel:
        print(
            "  You don't have to change your Ubuntu for that. If you want to use Intel TDX in it yourself, it needs"
        )
        print(f"  a newer kernel and a restart: sudo apt install {kernel}")
        print("  After that, start this again: sudo chutes-setup")
    if not found.known():
        print(
            "  This version doesn't know this type of GPU. Chutes looks at your machine first, and then"
        )
        print("  tells you how it goes on.")
    elif found.amd:
        print(
            "  This version prepares machines with Intel processors. Chutes looks at your AMD machine"
        )
        print("  first, and then tells you how it goes on.")

    if not found.beside_ubuntu():
        on = " on ".join(found.root) or "a disk this version can't read"
        print(
            f"  One more thing: Ubuntu is on {on}. So a test needs two data disks: one of them is for Chutes'"
        )
        print("  start files. Please don't change this Ubuntu.")

    title(4, "A few questions (press Enter for the answer in brackets)")
    country = ask_country()
    name = ask_name()
    public = public_address()
    host, port, ports = ask_outside(public, outside, ssh, settings["access_addresses"])
    console = ask_console()

    title(5, "The test")
    disks, may_stop, name = ask_test(settings, found, name, way)

    title(6, "What you agree to")
    may_restart = False
    if found.result() == "kernel-options":
        print("  Intel TDX protects the memory of virtual machines. Chutes needs it.")
        if found.running:
            print(f"  A restart stops what runs here: {', '.join(found.running)}.")
        if console == "no":
            print("  If the machine doesn't come back, somebody has to start it again by hand.")
        may_restart = agree(
            "  May Chutes turn on Intel TDX in Ubuntu and restart the machine once?"
        )
    until = None
    if disks:
        end = access.end_time(24 * trial.DAYS)
        key, addresses = access.key_and_addresses(settings)
        text = trial.words(
            until=end,
            may_restart=may_restart,
            disks=disks,
            may_stop=may_stop,
            addresses=network_text(addresses),
            fingerprint=access.fingerprint(key),
            package_fingerprint=access.fingerprint(trial.package_key(settings)),
            name=name,
            tunnel=way == "wireguard",
        )
        print("\n".join(f"  {line}".rstrip() for line in text.splitlines()))
        if settings["access_page"]:
            print(f"  The address and both keys are also on {settings['access_page']}")
        if agree("  Do you agree to all of this?"):
            access.start(settings, may_restart=may_restart, expires=end)
            try:
                trial.agreed(text, disks, may_stop, end)
            except BaseException:
                access.end()  # no access with half a yes
                raise
            until = end.isoformat()
        else:
            disks = []
            print("  Then there is no test. Chutes can still look at the machine:")
    if until is None:
        explain_access(settings, may_restart)
        if agree("  Do you agree?"):
            end = access.end_time(access.HOURS)
            access.start(settings, may_restart=may_restart, expires=end)
            until = end.isoformat()
    text = report.report(
        found,
        host=host,
        port=port,
        host_key=host_key,
        until=until,
        may_restart=may_restart,
        answers={
            **({} if name == "none" else {"answer to": name}),
            "country": country,
            **({} if way == "card" else {"way out": report.way(way, outside)}),
            "ports": ports,
            "console": console,
            "test": "yes" if disks else "no",
            **(
                {
                    "disks for the test": " ".join(disk.name for disk in disks),
                    "may stop programs": "yes" if may_stop else "no",
                }
                if disks
                else {}
            ),
        },
        network=tested,
    )
    if until is not None:
        access.write(REPORT, text + "\n", 0o600)
        print(f"\nDone. Chutes has access until {until}.")
        addresses = settings["access_addresses"]
        for_chutes = access.ssh_settings(network_text(addresses[:1]))
        for problem in access.blocked(for_chutes, addresses):
            print(f"Chutes can't connect yet. {problem}")
    else:
        print("\nChutes has no access. Nothing was changed.")
    if until is not None and public is None:
        print("After the access has ended, you can close the port for SSH on your router again.")

    title(7, "The text for Chutes")
    print(f"\n{text}\n")
    offer_to_send(settings, text)


def offer_to_send(settings: dict[str, Any], text: str) -> None:
    """Nothing leaves this machine without the yes here."""
    host = urlsplit(settings["report_url"]).hostname
    shows = "" if "\nconnect: no access given\n" in text else "It shows your machine's address. "
    print(f"This tool can send the text to Chutes now, to {host}. {shows}Chutes deletes it there")
    print("after 30 days.")
    question = "Send this text to Chutes now?"
    if ask(question, "yes", yes_or_no, "Please type yes or no.") == "yes":
        try:
            print(f"Sent. Your code is {send.send(settings['report_url'], text)}.")
            return
        except send.NotSent as problem:
            print(f"It couldn't be sent: {problem}.")
    else:
        print("Nothing was sent.")
    print("Please send this text to Chutes yourself, in a private message.")


# ---------------------------------------------------------------- the other commands


def status() -> None:
    state = access.read_state()
    if state is None:
        print("Chutes has no access to this machine.")
    else:
        may = "yes, once" if state.get("may_restart") else "no"
        if state.get("restarted"):
            may = "no, it did that once already"
        print(f"Chutes has access until {state['expires_at']}. It may restart the machine: {may}.")
    done = access.history()
    if done:
        print(f"What happened (every step, and all it sent, is in /{access.LOGS}):")
        for line in done[-20:]:
            print(f"  {line}")
    if words := trial.last_words():
        print(f"\n{words}")
        if trial.read() is None:
            print("\nThis is over.")


def stop() -> None:
    settings, router = access.ssh_settings(), public_address() is None
    test = trial.read()
    if access.at(access.END_SCRIPT).is_file():
        print("Ending the access. This can take a minute, if a step has to take a change back.")
    done = access.end()
    if done is None:
        print("Chutes has no access to this machine.")
        return
    for line in done.splitlines():
        print(f"  {line}")
    print("Chutes' access has ended, and its account is gone.")
    if test and not test["started_at"]:
        print("There will be no test, and no disk is erased.")
    for text in access.leftovers(settings, site()["access_addresses"], router=router):
        print(text)


def show_survey(output: str | None) -> None:
    text = json.dumps(survey.collect(), indent=1)
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = Path(output or f"chutes-survey-{now}.json")
    with path.open("x", encoding="utf-8") as handle:
        handle.write(text + "\n")
    if owner := os.environ.get("SUDO_UID"):
        os.chown(path, int(owner), int(os.environ.get("SUDO_GID", owner)))
    print(f"{text}\n\nWritten to {path}. Nothing was changed and nothing was sent.")


def arguments(words: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="chutes-setup",
        description="Look at this GPU machine, and let Chutes prepare it for vms.chutes.ai. "
        "Without a command it starts the setup.",
    )
    parser.add_argument("--version", action="version", version=f"chutes-setup {VERSION}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("check", help="show what the machine is and what is missing")
    described = commands.add_parser("survey", help="write the full description to a file")
    described.add_argument("--output", help="the file to write")
    commands.add_parser("status", help="show whether Chutes has access, and what it did")
    commands.add_parser("stop", help="end Chutes' access now")
    # For the access itself, not for people: left out of the list above.
    commands.add_parser("session")
    commands.add_parser("step").add_argument("name")
    return parser.parse_args(words)


def main() -> int:
    chosen = arguments(sys.argv[1:])
    try:
        system.as_root()
        if chosen.command is None:
            setup()
        elif chosen.command == "check":
            access.check()
        elif chosen.command == "survey":
            show_survey(chosen.output)
        elif chosen.command == "session":
            return access.session(lambda stream: trial.receive(stream, site()))
        elif chosen.command == "step":
            access.step(chosen.name, {"agreement": trial.show_agreement, "test": trial.run})
        else:
            {"status": status, "stop": stop}[chosen.command]()
    except SetupError as error:
        print(f"\nStopped: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        where = f" ({error.filename})" if error.filename else ""
        print(f"\nStopped: {error.strerror}{where}", file=sys.stderr)
        if access.is_on():
            print("Chutes still has access. To end it: sudo chutes-setup stop", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    return 0
