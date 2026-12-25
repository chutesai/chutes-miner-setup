"""The command `chutes-setup`.

Without a word after it, it looks at this machine, asks what it can't find out, and, with the
owner's yes, gives Chutes the limited access of access.py. It ends with a short text to send.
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

from chutes_setup import VERSION, access, machine, network, report, survey, system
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


def ask_outside(
    public: str | None, found: str | None, ssh: list[str], chutes: list[str]
) -> tuple[str, int, str]:
    """The address and port Chutes connects to, and what the owner says about the other ports."""
    inside_port = access.ssh_port(ssh)
    if public is not None:
        print(f"  This machine has its own public address, {public}.")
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


def ask_disks(found: list[machine.Disk]) -> str:
    free = [disk.name for disk in found if disk.kept is None]
    if not free:
        print("  No free data disk was found.")
        return "none"

    def names(typed: str) -> str | None:
        chosen = typed.replace(",", " ").split()
        if chosen == ["none"]:
            return "none"
        return " ".join(chosen) if chosen and set(chosen) <= set(free) else None

    wanted = [disk.name for disk in machine.proposed(found)]
    return ask(
        "Which disks may Chutes use later? Everything on them will be lost then",
        " ".join(wanted) or "none",
        names,
        f"Please type names from this list, or none: {' '.join(free)}",
    )


def explain_access(settings: dict[str, Any], may_restart: bool, disks: str) -> None:
    key, addresses = access.key_and_addresses(settings)
    print(f"  Chutes connects only from {network_text(addresses)}, with the key")
    print(f"  {access.fingerprint(key)}")
    if settings["access_page"]:
        print(f"  The same two are on {settings['access_page']}")
    print(f"  For {access.HOURS} hours Chutes can:")
    for what, restarts in access.STEPS.values():
        if may_restart or not restarts:
            print(f"    - {what}")
    print("  Chutes can't do anything else: no shell, no files, no wallet.")
    if disks != "none":
        print("  No disk is erased. For that, Chutes asks you again later.")
    print(f"  You can read every step, and all it sent, in /{access.LOGS}.")
    print("  You can end the access at any time: sudo chutes-setup stop")


def setup() -> None:
    settings = site()
    print(f"Chutes machine setup {VERSION}")
    if access.is_on():
        status()
        if not agree("Start again from the beginning? This ends the access Chutes has now."):
            print(f"\nThis is the text for Chutes again:\n\n{system.read(access.at(REPORT))}")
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

    title(3, "Is it ready?")
    changes = found.changes()
    if changes:
        print("  Not yet. To change:")
        for change in changes:
            print(f"    - {change}")
        if found.result() == "owner":
            print("  After that, start this again: sudo chutes-setup")
            print("  (After a new Ubuntu, paste the install line again.)")
    else:
        print("  Yes. Chutes prepares this type of machine together with you.")

    title(4, "A few questions (press Enter for the answer in brackets)")
    country = ask_country()
    public = public_address()
    host, port, ports = ask_outside(public, outside, ssh, settings["access_addresses"])
    console = ask_console()
    disks = ask_disks(found.disks)

    title(5, "Access for Chutes")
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
    explain_access(settings, may_restart, disks)
    until = None
    if agree("  Do you agree?"):
        until = access.start(settings, may_restart=may_restart).isoformat()
    text = report.report(
        found,
        host=host,
        port=port,
        host_key=host_key,
        until=until,
        may_restart=may_restart,
        answers={
            "country": country,
            "ports": ports,
            "console": console,
            "disks for Chutes later": disks,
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
    print("Please send this text to Chutes in a private message. It shows your machine's address.")
    print(f"\n{text}")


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


def stop() -> None:
    settings, router = access.ssh_settings(), public_address() is None
    if access.at(access.END_SCRIPT).is_file():
        print("Ending the access. This can take a minute, if a step has to take a change back.")
    done = access.end()
    if done is None:
        print("Chutes has no access to this machine.")
        return
    for line in done.splitlines():
        print(f"  {line}")
    print("Chutes' access has ended, and its account is gone.")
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
            return access.session()
        elif chosen.command == "step":
            access.step(chosen.name)
        else:
            {"status": status, "stop": stop}[chosen.command]()
    except SetupError as error:
        print(f"\nStopped: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    return 0
