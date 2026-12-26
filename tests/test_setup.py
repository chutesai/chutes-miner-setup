"""The questions, the access and its limits, and the text the owner sends."""

import contextlib
import http.client
import http.server
import io
import json
import os
import re
import signal
import socket
import subprocess
import threading
from datetime import datetime, timedelta, timezone

import pytest
from chutes_setup import access, machine, main, network, report, send
from chutes_setup.system import SetupError
from conftest import HOST_KEY, KEY, PRIVATE

MOMENT = datetime.now(timezone.utc)
NETWORK = {
    "connections": dict.fromkeys(("storage", "site", "intel", "models", "names", "clock"), "ok"),
    "mbit_per_second": {"storage": 690, "models": 655},
}
RESTART = "restart the machine once?"


@pytest.fixture
def ask(box, site, monkeypatch, capsys):
    """Run the setup with typed answers; returns (what was on the screen, the questions). Without a test:
    that is in test_trial.py."""
    monkeypatch.setattr(network, "test", lambda settings: NETWORK)
    monkeypatch.setattr(network, "outside_address", lambda: "8.8.8.8")

    def run(*answers: str, name: str = "", send: str = "no") -> tuple[str, list[str]]:
        typed, asked = list(answers), []

        def answer(question: str) -> str:
            if question.startswith("Under which name"):
                return name
            if question.startswith("Send this text"):
                return send
            asked.append(question)
            return typed.pop(0) or ("none" if "Which disks" in question else "")

        monkeypatch.setattr("builtins.input", answer)
        main.setup()
        assert typed == []
        return capsys.readouterr().out, asked

    return run


def files(box) -> list[str]:
    return sorted(str(p.relative_to(box.root)) for p in box.root.rglob("*assist*") if p.is_file())


# ---------------------------------------------------------------- the questions


def test_enter_everywhere_gives_no_access_and_changes_nothing(box, ask):
    screen, asked = ask("", "", "", "", "", "", "", "")
    assert len(asked) == 8 and "Nothing was changed" in screen
    assert files(box) == [] and box.changes == []
    assert "connect: no access given" in screen and "country: not given" in screen


def test_a_ready_machine_is_not_asked_for_a_restart(box, ask):
    screen, asked = ask("", "Hong Kong", "", "2222", "yes", "yes", "", "yes")
    assert not any(RESTART in question for question in asked)
    assert "BIOS" not in screen and "restart once" not in screen
    assert json.loads((box.root / access.STATE).read_text())["may_restart"] is False
    # What to set up on the router, and whom Chutes comes as.
    assert "let only this\n      address in there: 8.8.4.4. That is Chutes." in screen
    assert "Chutes connects only from 8.8.4.4, with the key\n  SHA256:" in screen
    assert "  The same two are on https://vms.chutes.ai/docs/miner-setup/\n" in screen
    assert "passwords" not in screen
    assert "you can close the port for SSH on your router again" in screen
    assert "Nothing was sent.\nPlease send this text to Chutes yourself, in a private" in screen
    for line in (
        "connect: 8.8.8.8 port 2222",
        f"host key: {HOST_KEY}",
        "country: Hong Kong",
        "ports: 31000 to 31999, TCP and UDP, forwarded yes, not checked",
        "test: no",
        "result: ready",
    ):
        assert line in screen


def test_passwords_are_named_and_a_site_without_a_page_names_none(box, ask, site):
    box.tools["sshd"] = "port 22\npasswordauthentication yes\n"
    site["access_page"] = None
    screen, _ = ask("", "", "", "", "", "", "", "yes")
    assert "Without this limit, anybody can try some." in screen
    assert "The same two" not in screen


def test_the_restart_has_its_own_question(box, ask):
    box.tdx_off()
    box.put(box.proc / "100/comm", "conmon\n")
    screen, asked = ask("no", "", "", "", "", "no", "none", "yes", "yes")
    assert RESTART in asked[-2]
    assert "A restart stops what runs here: 1 container." in screen
    assert "somebody has to start it again by hand" in screen
    assert json.loads((box.root / access.STATE).read_text())["may_restart"] is True
    assert "may restart: yes" in screen and "internet: not tested" in screen


def test_a_public_machine_is_not_asked_about_forwarding(box, ask):
    box.addresses = [{"family": "inet", "local": "8.8.4.4", "prefixlen": 24}]
    screen, asked = ask("", "", "", "", "", "", "yes")
    assert not any("router" in question for question in asked) and "router" not in screen
    # "These ports" are named here, too.
    assert "Please let the ports 31000 to 31999, TCP and UDP, in from outside." in screen
    assert "connect: 8.8.4.4 port 22" in screen and "own public address, not checked" in screen


def test_wrong_answers_are_asked_again(box, ask):
    screen, asked = ask(
        "", "", "10.0.0.7", "me; rm -rf", "8.8.8.8", "99999", "22", "", "", "sda", "", ""
    )
    assert screen.count("Please type a public address") == 2
    assert "Please type names from this list, or none: nvme0n1 nvme1n1" in screen


def test_without_an_ssh_server_nothing_starts(box, ask):
    box.tools["sshd"] = None
    with pytest.raises(SetupError, match="apt install openssh-server"):
        ask()
    assert files(box) == []


def test_a_second_run_shows_the_text_again(box, ask):
    first, _ = ask("", "", "", "", "", "", "", "yes")
    again, asked = ask("")
    text = first[first.index(report.FIRST) :].strip()
    assert len(asked) == 1 and text in again and "Chutes has access until" in again
    assert (box.root / access.STATE).exists()


def test_a_second_run_can_start_again(box, ask):
    ask("", "", "", "", "", "", "", "yes")
    screen, _ = ask("yes", "", "", "", "", "", "", "", "")
    assert "Chutes has no access. Nothing was changed." in screen
    assert not (box.root / access.STATE).exists()


# ---------------------------------------------------------------- sending the text


class Website(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((self.path, dict(self.headers), body))
        code, headers, answer = self.server.answer
        self.send_response(code)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *_words):
        pass


@pytest.fixture
def website(site):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Website)
    server.seen, server.answer = [], (201, {}, b'{"reference": "K7QF-2M9D"}')
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site["report_url"] = f"http://127.0.0.1:{server.server_port}/api/miner/reports"
    yield server
    server.shutdown()


def shown_text(screen: str) -> str:
    return screen[screen.index(report.FIRST) : screen.index(report.LAST) + len(report.LAST)]


def test_on_a_yes_exactly_the_shown_text_is_sent(box, ask, website):
    answers = ("", "", "", "", "", "", "", "yes")
    screen, _ = ask(*answers, name="@miner_7", send="")  # Enter is the yes offered
    assert "Sent. Your code is K7QF-2M9D." in screen and "private message" not in screen
    before = screen[: screen.index("Sent.")]
    assert "to Chutes now, to 127.0.0.1. It shows your machine's address. Chutes deletes" in before
    assert "\nafter 30 days.\n" in before
    [(path, headers, body)] = website.seen
    assert path == "/api/miner/reports" and json.loads(body) == {"report": shown_text(screen)}
    assert "\nanswer to: miner_7\n" in shown_text(screen)
    assert headers["Content-Type"] == "application/json"
    assert not {"Cookie", "Origin", "Authorization"} & set(headers)


@pytest.mark.parametrize(
    ("device", "says"),
    [("3182", "Yes. Chutes prepares this type"), ("233b", "doesn't know this type of GPU")],
)
def test_a_type_of_gpu_that_chutes_does_not_know(box, ask, device, says):
    for path in (box.sys / "bus/pci/devices").glob("*/device"):
        path.write_text(f"0x{device}\n")
    answers = [""] * (8 if device == "3182" else 7)  # no question about a test
    screen, _ = ask(*answers)
    sentences = {"Yes. Chutes prepares this type", "doesn't know this type of GPU"}
    assert {each for each in sentences if each in screen} == {says}


def test_ubuntu_on_a_mirror(box, ask):
    screen, _ = ask("", "", "", "", "", "", "", "")
    assert "One more thing" not in screen and "\nubuntu is on: ext4 on lvm\n" in screen
    disks = box.disks()
    disks[0]["children"][1]["children"][0]["type"] = "raid1"
    box.tools["lsblk"] = json.dumps({"blockdevices": disks})
    screen, _ = ask("", "", "", "", "", "", "", "")
    assert "One more thing: Ubuntu is on ext4 on raid1. So a test needs two data disks" in screen
    assert (
        "Please don't change this Ubuntu." in screen and "\nubuntu is on: ext4 on raid1\n" in screen
    )


def test_on_a_no_nothing_is_sent(box, ask, website):
    screen, _ = ask("", "", "", "", "", "", "", "", send="no")
    assert website.seen == [] and "Nothing was sent." in screen
    assert "answer to" not in screen and "shows your machine's address" not in screen


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ((404, {}, b'{"detail": "x"}'), "answer 404"),
        ((400, {}, b""), "answer 400"),
        ((429, {"Retry-After": "60"}, b""), "the website is busy"),
        ((302, {"Location": "/elsewhere"}, b""), "answer 302"),
        ((201, {}, b"<html>"), "doesn't know"),
        ((201, {}, b'{"reference": "\\u001b[2J"}'), "doesn't know"),
        ((201, {}, b"[]"), "doesn't know"),
        ((201, {}, b'{"reference": 7}'), "doesn't know"),
    ],
)
def test_when_it_cannot_be_sent_the_owner_does_it(box, ask, website, answer, why):
    website.answer = answer
    screen, _ = ask("", "", "", "", "", "", "", "", send="yes")
    assert "It couldn't be sent: " in screen and why in screen and "\x1b" not in screen
    assert "Please send this text to Chutes yourself, in a private message." in screen
    assert len(website.seen) == 1  # one try, and no redirect is followed


BROKEN = [
    b"hello, no HTTP here\x1b[2J\r\n\r\n",
    b"HTTP/1.1 abc \x1b[2J\r\n\r\n",
    b"HTTP/1.1 201 Created\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n{",
    b"HTTP/1.1 201 Created\r\nX: " + b"a" * 70000 + b"\r\n\r\n",
    b"HTTP/1.1 201 Created\r\n" + b"X: a\r\n" * 200 + b"\r\n",
    b"",
]


@pytest.mark.parametrize("answer", BROKEN, ids=["words", "line", "chunk", "long", "many", "none"])
def test_an_answer_that_is_no_proper_http(box, ask, site, answer):
    def serve():
        with contextlib.suppress(OSError):
            connection, _ = server.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(answer)

    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(target=serve, daemon=True).start()
        site["report_url"] = f"http://127.0.0.1:{server.getsockname()[1]}/x"
        screen, _ = ask("", "", "", "", "", "", "", "", send="yes")
    assert "It couldn't be sent: no answer from the website." in screen and "\x1b" not in screen
    assert "Please send this text to Chutes yourself, in a private message." in screen


def test_no_website_at_all(site):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{free.getsockname()[1]}/x"
    with pytest.raises(send.NotSent, match="no answer"):
        send.send(url, "text")


@pytest.mark.parametrize(
    ("typed", "kept"),
    [
        ("miner_7", "miner_7"),
        ("@miner.7", "miner.7"),
        ("Miner 7#1234", "Miner 7#1234"),
        ("https://x.y/z", None),
        ("<@123>", None),
        ("a" * 41, None),
        ("a\nresult: ready", None),
        ("", None),
    ],
)
def test_a_name_is_a_name(typed, kept):
    assert report.name(typed) == kept


def test_the_public_address_for_the_text_is_ours_and_encrypted():
    assert main.site()["report_url"] == "https://vms.chutes.ai/api/miner/reports"


def test_status_reads_the_record_of_an_older_program(box, capsys):
    box.put(box.root / access.STATE, json.dumps({"expires_at": "2026-12-28T12:00:00+00:00"}))
    main.status()
    assert "It may restart the machine: no." in capsys.readouterr().out


def test_stop_names_what_the_owner_can_change_back(box, ask, capsys):
    ask("", "", "", "", "", "", "", "yes")
    box.tools |= {
        "ufw": "Status: active\n22/tcp ALLOW 8.8.4.4\n",
    }
    box.put(box.root / access.START_OPTIONS)
    box.put(box.root / "etc/ssh/sshd_config", "AllowUsers root chutes-assist\n")
    box.put(box.root / "etc/ssh/sshd_config.d/10-own.conf", "Match User chutes-assist\n")
    box.put(box.root / "etc/ssh/sshd_config.d/20-other.conf", "PasswordAuthentication no\n")
    main.stop()
    said = capsys.readouterr().out
    for text in (
        "access ended",
        "If your router sends a port to this machine's SSH, you can close that port now.",
        "take chutes-assist out of /etc/ssh/sshd_config,",
        "take chutes-assist out of /etc/ssh/sshd_config.d/10-own.conf,",
        "sudo ufw delete allow from 8.8.4.4/32 to any port 22 proto tcp",
        "Ubuntu still starts with Intel TDX on.",
    ):
        assert text in said
    assert "20-other" not in said
    main.stop()
    assert capsys.readouterr().out == "Chutes has no access to this machine.\n"
    # With an address of its own, no router and no rule there is nothing to change back.
    (box.root / access.START_OPTIONS).unlink()
    for path in (box.root / "etc/ssh").rglob("sshd_config*"):
        path.is_file() and path.unlink()
    for path in (box.root / "etc/ssh/sshd_config.d").glob("*"):
        path.unlink()
    # Another machine's address that only contains Chutes' one.
    box.tools["ufw"] = "Status: active\n22/tcp ALLOW 18.8.4.43\n22/tcp ALLOW 8.8.4.40\n"
    assert access.leftovers(["port 22"], ["8.8.4.4/32"], router=False) == []


# ---------------------------------------------------------------- the text for Chutes


def test_the_text_fits_a_chat_message_and_holds_nothing_private(box, ask):
    box.tdx_off()
    screen, _ = ask("", "C" * 200, "", "", "", "", "", "yes", "yes")
    text = screen[screen.index(report.FIRST) :]
    assert len(text) < report.MAX_CHARACTERS
    # Its own address and host key are what the owner sends; everything else stays.
    assert [value for value in PRIVATE if value in text] == []


@pytest.mark.parametrize(
    ("typed", "kept"),
    [
        ("8.8.8.8", "8.8.8.8"),
        ("GPU7.Example.com", "gpu7.example.com"),
        ("10.0.0.7", None),
        ("127.0.0.1", None),
        ("-oProxyCommand=x", None),
        ("localhost", None),
        ("a b.com", None),
    ],
)
def test_outside_host(typed, kept):
    assert report.outside_host(typed) == kept


# ---------------------------------------------------------------- the access


def test_the_access_is_one_key_for_one_command(box, site):
    until = access.end_time(72)
    access.start(site, may_restart=False, expires=until)
    line = (box.root / access.HOME / ".ssh/authorized_keys").read_text()
    assert line.startswith('restrict,from="8.8.4.4/32",expiry-time="') and line.count("\n") == 1
    assert 'sudo -n /opt/chutes-setup/x/bin/chutes-setup session" ' in line
    assert line.rstrip().endswith(f"{KEY} chutes-assist")
    rule = "chutes-assist ALL=(root) NOPASSWD: /opt/chutes-setup/x/bin/chutes-setup session\n"
    assert (box.root / access.SUDOERS).read_text() == rule
    assert (box.root / access.STATE).stat().st_mode & 0o077 == 0
    timer = (box.root / access.UNITS / f"{access.EXPIRY}.timer").read_text()
    assert "Persistent=true" in timer and f"{until:%Y-%m-%d %H:%M:%S} UTC" in timer
    names = [change[0] for change in box.changes]
    # The timer that ends it runs before the account exists.
    assert names.index("systemctl") < names.index("useradd") < names.index("visudo")
    account = box.changes[names.index("useradd")]
    assert account[account.index("--password") + 1] == "*" and "--no-create-home" in account


def test_a_failed_start_is_taken_back(box, site, monkeypatch):
    def run(*argv: str) -> None:
        box.run(*argv)
        if argv[0] == "visudo":
            raise SetupError("visudo failed")

    monkeypatch.setattr("chutes_setup.system.run", run)
    with pytest.raises(SetupError, match="visudo failed"):
        access.start(site, may_restart=False, expires=MOMENT)
    assert box.changes[-1] == (str(box.root / access.END_SCRIPT),)
    assert not (box.root / access.STATE).exists()


def test_the_key_in_the_repository_can_be_used():
    settings = main.site()
    if settings["access_key"] is not None:
        key, addresses = access.key_and_addresses(settings)
        assert access.fingerprint(key).startswith("SHA256:") and len(addresses) == 1


def test_somebody_elses_account_is_not_touched(box, site):
    box.tools["getent"] = "chutes-assist:x:1001:1001::/home/x:/bin/sh\n"
    with pytest.raises(SetupError, match="already has an account named chutes-assist"):
        access.start(site, may_restart=False, expires=MOMENT)
    assert box.changes == [] and files(box) == []


def test_an_end_that_was_cut_off_is_finished_first(box, site):
    there = ["chutes-assist:x:997:997::/var/lib/chutes-assist:/bin/sh\n"]
    box.tools["getent"] = lambda argv: there[0] if there else None
    box.put(box.root / access.END_SCRIPT, "the end of the earlier access")

    def run(*argv: str) -> str:
        if argv[0].endswith("chutes-assist-end"):
            there.clear()
        return box.run(*argv)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("chutes_setup.system.run", run)
        access.start(site, may_restart=False, expires=MOMENT)
    assert box.changes[0] == (str(box.root / access.END_SCRIPT),)
    assert access.read_state()["may_restart"] is False


def test_the_fingerprint_is_the_one_ssh_keygen_shows(tmp_path):
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "key")], check=True
    )
    public = tmp_path / "key.pub"
    shown = subprocess.run(
        ["ssh-keygen", "-lf", str(public)], capture_output=True, text=True, check=True
    )
    assert access.fingerprint(public.read_text()) == shown.stdout.split()[1]


@pytest.mark.parametrize(
    ("key", "addresses"),
    [
        (None, ["8.8.4.4/32"]),
        (KEY, []),
        ('command="x" ' + KEY, ["8.8.4.4/32"]),
        (KEY + "\n" + KEY, ["8.8.4.4/32"]),
        (KEY, ["0.0.0.0/0"]),
        (KEY, ["10.0.0.1/32"]),
    ],
)
def test_no_access_with_a_missing_or_too_wide_key(site, key, addresses):
    with pytest.raises(SetupError):
        access.key_and_addresses({**site, "access_key": key, "access_addresses": addresses})


@pytest.mark.parametrize(
    ("step", "state", "refused"),
    [
        ("survey", {"hours": 1, "may_restart": False}, None),
        ("kernel-options", {"hours": 1, "may_restart": True}, None),
        ("kernel-options", {"hours": 1, "may_restart": False}, "didn't agree"),
        ("kernel-options", {"hours": 1}, "didn't agree"),
        ("kernel-options", {"hours": 1, "may_restart": True, "restarted": True}, "a new yes"),
        ("survey", {"hours": -1, "may_restart": True}, "has ended"),
        ("survey", None, "has ended"),
        ("join", {"hours": 1, "may_restart": True}, "unknown step"),
        ("survey; reboot", {"hours": 1, "may_restart": True}, "unknown step"),
        ("", {"hours": 1, "may_restart": True}, "unknown step"),
    ],
)
def test_the_key_can_only_ask_for_the_agreed_steps(step, state, refused):
    if state is not None:
        state = {**state, "expires_at": (MOMENT + timedelta(hours=state["hours"])).isoformat()}
    if refused is None:
        access.allowed(step, state, MOMENT)
    else:
        with pytest.raises(SetupError, match=refused):
            access.allowed(step, state, MOMENT)


def test_a_refused_step_is_written_down(box, monkeypatch):
    box.put(box.root / access.LOGS / "history.log")
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"shell \x1b[2J\xff\nx")))
    with pytest.raises(SetupError):
        access.session(lambda stream: None)
    [line] = access.history()
    assert r"refused 'shell \x1b[2J" in line


def test_the_end_leaves_nothing_of_systemds_behind(tmp_path):
    """Run with stand-ins: the account's helper ends before anything of the account is killed."""
    root, calls = tmp_path / "root", tmp_path / "calls"
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("systemctl", "loginctl", "pkill", "userdel"):
        (tools / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {calls}\n')
        (tools / name).chmod(0o755)
    (tools / "id").write_text('#!/bin/sh\n[ "$1" = -u ] && echo 994\n')
    (tools / "id").chmod(0o755)
    for path in (access.STAMP, access.LOGS / "history.log", access.STATE):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("")
    script = re.sub(r" /(?=(?:etc|var|usr)/)", f" {root}/", access.end_script())
    subprocess.run(
        ["sh", "-c", script], env={"PATH": f"{tools}:/usr/bin:/bin"}, capture_output=True
    )
    assert not (root / access.STAMP).exists() and not (root / access.STATE).exists()
    said = calls.read_text().splitlines()
    assert said.index("systemctl stop user@994.service") < said.index(
        "pkill -KILL -u chutes-assist"
    )


def test_the_end_script_is_plain_shell(tmp_path):
    script = tmp_path / "end"
    script.write_text(access.end_script())
    subprocess.run(["sh", "-n", str(script)], check=True)
    # The key goes first, so nothing new can start. A running step ends before its permission does.
    lines = script.read_text().splitlines()
    gone = "/var/lib/chutes-assist /etc/sudoers.d/chutes-assist /etc/chutes-test.json"
    assert lines[4] == f"rm -rf {gone}"
    assert lines[6].startswith("systemctl stop chutes-assist-step.service")
    assert lines[7] == "rm -f /etc/chutes-assist.json"
    # And once more after the second stop, in case a step wrote its state in between.
    last_stop = max(n for n, line in enumerate(lines) if "stop chutes-assist-step" in line)
    assert last_stop > 6 and lines[last_stop + 1] == (
        "rm -rf /etc/chutes-assist.json /etc/chutes-test.json /var/lib/chutes-test"
    )


@pytest.mark.parametrize(
    ("settings", "firewall", "text"),
    [
        ("port 22\nallowusers root\n", None, "AllowUsers"),
        ("port 22\nallowusers root\nallowusers chutes-assist\n", None, None),
        ("port 22\nallowgroups admin\n", None, "AllowGroups"),
        ("port 22\ndenyusers chutes-assist\n", None, "DenyUsers"),
        ("port 22\npubkeyauthentication no\n", None, '"PubkeyAuthentication yes"'),
        ("port 22\nauthorizedkeysfile /etc/ssh/keys/%u\n", None, "from another file"),
        ("port 22\nauthorizedkeysfile .ssh/authorized_keys .ssh/authorized_keys2\n", None, None),
        ("port 22\nauthenticationmethods publickey,password\n", None, "more than a key"),
        ("port 22\nauthenticationmethods any\npubkeyauthentication yes\n", None, None),
        ("port 22\n", "Status: active\n80/tcp ALLOW Anywhere\n", "to any port 22 proto tcp"),
        ("port 2200\n", "Status: active\n22/tcp ALLOW Anywhere\n", "to any port 2200 proto tcp"),
        ("port 22\n", "Status: active\nOpenSSH ALLOW Anywhere\n", None),
        ("port 22\n", "Status: inactive\n", None),
    ],
)
def test_what_keeps_chutes_out(box, settings, firewall, text):
    box.tools["ufw"] = firewall
    found = access.blocked(settings.splitlines(), ["8.8.4.4/32"])
    assert (found == []) if text is None else (text in found[0])


# ---------------------------------------------------------------- the start options


@pytest.fixture
def started(box, monkeypatch):
    monkeypatch.setattr(access, "RESTART_DELAY", 0)
    box.tdx_off()
    box.put(box.root / access.GRUB_MENU, "linux /vmlinuz\n")
    box.put(box.root / access.LOGS / "history.log")
    state = {"expires_at": (MOMENT + timedelta(hours=1)).isoformat(), "may_restart": True}
    box.put(box.root / access.STATE, json.dumps(state))
    return box


def test_kernel_options_then_one_restart(started, capsys):
    access.step("kernel-options", {})
    assert (
        "intel_iommu=on kvm_intel.tdx=1 nohibernate"
        in (started.root / access.START_OPTIONS).read_text()
    )
    assert started.changes == [("update-grub",), ("systemctl", "reboot")]
    assert capsys.readouterr().out.endswith("\nstep kernel-options: done\n")


def test_one_yes_is_good_for_one_restart(started, capsys):
    access.step("kernel-options", {})
    # The machine came back from another disk: nothing of the options is there.
    (started.root / access.START_OPTIONS).unlink()
    assert machine.look().result() == "kernel-options"
    with pytest.raises(SetupError, match="Another restart needs a new yes"):
        access.step("kernel-options", {})
    assert started.changes.count(("systemctl", "reboot")) == 1
    capsys.readouterr()
    main.status()
    assert "no, it did that once already" in capsys.readouterr().out


def test_no_restart_when_the_menu_does_not_take_them(started, monkeypatch):
    monkeypatch.setattr("chutes_setup.system.run", lambda *argv: started.changes.append(argv))
    with pytest.raises(SetupError, match="didn't take"):
        access.step("kernel-options", {})
    assert started.changes == [("update-grub",), ("update-grub",)]
    assert not (started.root / access.START_OPTIONS).exists()
    # Nothing was restarted, so the yes still counts.
    assert access.read_state()["may_restart"] is True


@pytest.mark.parametrize("moment", ["update-grub", "before the restart"])
def test_stop_in_the_middle_takes_the_options_back(started, monkeypatch, capsys, moment):
    def end() -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    def run(*argv: str) -> str:
        if argv == ("update-grub",) and not started.changes:
            if moment == "update-grub":
                end()
            else:
                monkeypatch.setattr(access, "RESTART_DELAY", 5)
                threading.Timer(0.3, end).start()
        return started.run(*argv)

    monkeypatch.setattr("chutes_setup.system.run", run)
    before = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SetupError, match="ended before the restart"):
            access.step("kernel-options", {})
    finally:
        signal.signal(signal.SIGTERM, before)
    # update-grub ran to its end, and once more without the options.
    assert started.changes == [("update-grub",), ("update-grub",)]
    assert not (started.root / access.START_OPTIONS).exists()
    assert "tdx" not in (started.root / access.GRUB_MENU).read_text()
    [line] = access.history()
    assert line.endswith("took back Ubuntu's start options (/etc/default/grub.d/90-chutes.cfg)")
    assert "took back" in capsys.readouterr().out


def test_a_step_without_its_state_restarts_nothing(started, monkeypatch):
    def run(*argv: str) -> str:
        (started.root / access.STATE).unlink(missing_ok=True)
        return started.run(*argv)

    monkeypatch.setattr("chutes_setup.system.run", run)
    with pytest.raises(SetupError, match="ended before the restart"):
        access.step("kernel-options", {})
    assert ("systemctl", "reboot") not in started.changes
    assert access.read_state() is None and not (started.root / access.START_OPTIONS).exists()


def test_a_menu_that_keeps_them_is_named(started, monkeypatch):
    calls = []

    def run(*argv: str) -> str:
        calls.append(argv)
        if len(calls) == 1:
            started.put(started.root / access.GRUB_MENU, "half a menu")
            return ""
        raise SetupError("update-grub failed")

    monkeypatch.setattr("chutes_setup.system.run", run)
    with pytest.raises(SetupError, match="didn't take"):
        access.step("kernel-options", {})
    assert "still has them. Run: sudo update-grub" in access.history()[0]


@pytest.mark.parametrize(
    ("change", "text"),
    [
        (
            lambda b: b.put(b.sys / "module/kvm_intel/parameters/tdx", "Y\n"),
            "aren't what is missing",
        ),
        (lambda b: b.put(b.proc / "cmdline", " ".join(machine.KERNEL_OPTIONS)), "still-off"),
        (lambda b: b.put(b.root / access.START_OPTIONS), r"TDX: set\)"),
        (lambda b: (b.root / access.GRUB_MENU).unlink(), "start menu"),
    ],
)
def test_kernel_options_are_refused(started, change, text):
    change(started)
    with pytest.raises(SetupError, match=text):
        access.step("kernel-options", {})
    assert started.changes == []


@pytest.mark.parametrize("ready", [True, False])
def test_the_check_ends_with_one_result(box, capsys, ready):
    if not ready:
        box.tdx_off()
    access.check()
    assert capsys.readouterr().out.endswith(f"\nresult: {'ready' if ready else 'kernel-options'}\n")


# ---------------------------------------------------------------- the internet


def test_the_download_follows_only_known_hosts():
    handler = network.SameHosts(network.MODEL_HOSTS)
    request = network.urllib.request.Request(network.MODEL_FILE)
    new = handler.redirect_request(request, None, 302, "", {}, "https://us.aws.cdn.hf.co/x")
    assert new.full_url == "https://us.aws.cdn.hf.co/x"
    for other in ("http://cdn.hf.co/x", "https://hf.co.example.com/x", "https://10.0.0.1/x"):
        with pytest.raises(ConnectionError):
            handler.redirect_request(request, None, 302, "", {}, other)


def test_the_connections_say_what_is_wrong(site, monkeypatch):
    def fail(error):
        def probe():
            raise error

        return probe

    checks = {
        "storage": ("s", lambda: None),
        "models": ("m", fail(TimeoutError())),
        "names": ("n", fail(network.socket.gaierror())),
    }
    monkeypatch.setattr(network, "targets", lambda settings: checks)
    reached = network.connections(site)
    assert reached == {"storage": "ok", "models": "no answer", "names": "its name isn't found"}
    monkeypatch.setattr(network, "download_speed", lambda url, hosts: 700)
    result = {"connections": reached, "mbit_per_second": network.speeds(site, reached)}
    assert result["mbit_per_second"] == {"storage": 700}
    assert network.describe(site, result)[0].endswith("ok, 700 Mbit/s")


@pytest.fixture
def download(monkeypatch):
    """A web server's answers for one file of `size` bytes; None: the file isn't there."""

    def serve(size):
        asked = []

        class Opener:
            def open(self, request, timeout):
                wanted = request.get_header("Range").removeprefix("bytes=")
                asked.append(wanted)
                if size is None:
                    raise network.urllib.error.HTTPError(request.full_url, 404, "", {}, None)
                first, last = map(int, wanted.split("-"))
                assert last < size
                answer = io.BytesIO(bytes(last - first + 1))
                answer.status = 206
                answer.headers = {"Content-Range": f"bytes {wanted}/{size}"}
                return answer

        monkeypatch.setattr(network.urllib.request, "build_opener", lambda *handlers: Opener())
        return asked

    return serve


def test_a_small_file_is_loaded_in_equal_parts(download):
    asked = download(4_000_000)
    assert network.download_speed("https://storage.example.com/x", ("storage.example.com",)) > 0
    parts = ["0-999999", "1000000-1999999", "2000000-2999999", "3000000-3999999"]
    assert asked[0] == "0-0" and sorted(asked[1:]) == parts


def test_a_missing_file_costs_the_speed_only(site, download, monkeypatch):
    download(None)
    monkeypatch.setattr(network, "connections", lambda settings: NETWORK["connections"])
    result = network.test(site)
    assert result["mbit_per_second"] == {"storage": None, "models": None}
    assert network.describe(site, result)[0].endswith(" ok, speed not measured")


def test_a_broken_answer_costs_the_speed_only(site, monkeypatch):
    def broken(url, hosts):
        raise http.client.BadStatusLine("x")

    monkeypatch.setattr(network, "download_speed", broken)
    assert network.speeds(site, NETWORK["connections"]) == {"storage": None, "models": None}


def test_the_text_says_when_no_speed_was_measured(box):
    result = {**NETWORK, "mbit_per_second": {"storage": None, "models": 655}}
    text = report.report(
        machine.look(), host=None, port=None, host_key=None, until=None, may_restart=False,
        answers={}, network=result,
    )  # fmt: skip
    assert "internet: storage ok, speed not measured; site ok; intel ok; models ok, 655" in text


def test_the_announcement_names_the_most_it_downloads():
    assert "seven addresses" in network.ANNOUNCEMENT and "at most 500 MB" in network.ANNOUNCEMENT
    assert len(network.targets(main.site())) + 1 == 7
    assert 2 * network.DOWNLOAD_BYTES == 500 * 1000**2
