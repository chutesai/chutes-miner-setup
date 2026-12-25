"""Can this machine reach what a Chutes machine needs, and how fast does it download?

It connects to the hosts below, asks two of them for a name and for the time, and downloads parts of
two public files without keeping them. It also asks Google's name server which address the question
came from, to propose the machine's outside address. Nothing about the machine is sent.
"""

from __future__ import annotations

import http.client
import os
import re
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

SECONDS = 10
# One download test: this many connections, for at most this long and this much together.
STREAMS = 4
DOWNLOAD_SECONDS = 8
DOWNLOAD_BYTES = 250 * 1000**2
CHUNK = 256 * 1024
INTEL = "api.trustedservices.intel.com"
MODELS = "huggingface.co"
MODEL_FILE = f"https://{MODELS}/openai-community/gpt2/resolve/main/model.safetensors"
# Hugging Face sends downloads on to its own delivery hosts.
MODEL_HOSTS = ("huggingface.co", ".huggingface.co", ".hf.co")
NAME_SERVER = "8.8.8.8"
TIME_SERVER = "ntp.ubuntu.com"
# Google's name server answers this name with the address the question came from.
OWN_ADDRESS = ("o-o.myaddr.l.google.com", "216.239.32.10")


# ---------------------------------------------------------------- one connection each


def why(error: BaseException) -> str:
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, BaseException):
        error = error.reason
    if isinstance(error, socket.gaierror):
        return "its name isn't found"
    if isinstance(error, TimeoutError):
        return "no answer"
    if isinstance(error, ConnectionError):
        return "the connection is refused or cut"
    if isinstance(error, ssl.SSLError):
        return "something between changes the encrypted connection"
    return "no connection"


def https(host: str, port: int, authority: str | None = None) -> None:
    """A verified TLS connection; `authority` is the only certificate authority accepted, if set."""
    context = ssl.create_default_context(cadata=authority)
    with socket.create_connection((host, port), timeout=SECONDS) as connection:
        with context.wrap_socket(connection, server_hostname=host):
            pass


def ask_name(name: str, kind: int, server: str) -> bytes:
    labels = b"".join(bytes([len(part)]) + part.encode("ascii") for part in name.split("."))
    query = os.urandom(2) + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    query += labels + b"\x00" + struct.pack(">HH", kind, 1)
    return ask(query, server, 53)


def ask(message: bytes, host: str, port: int) -> bytes:
    """One UDP question, asked up to three times."""
    address = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        connection.settimeout(SECONDS / 3)
        connection.connect(address)
        for _attempt in range(3):
            connection.send(message)
            try:
                return connection.recv(4096)
            except TimeoutError:
                continue
    raise TimeoutError


def clock() -> None:
    if len(ask(b"\x1b" + bytes(47), TIME_SERVER, 123)) < 48:
        raise ConnectionError


def targets(site: dict[str, Any]) -> dict[str, tuple[str, Any]]:
    """name -> (what it is for, the check)."""
    storage = urlsplit(site["speed_file"]).hostname or ""
    validator = urlsplit(site["validator"])
    return {
        "storage": (f"{storage}, Chutes' software", lambda: https(storage, 443)),
        "site": (
            f"{validator.hostname}, the {site['name']} server",
            lambda: https(str(validator.hostname), 443, site["validator_ca"]),
        ),
        "intel": (f"{INTEL}, the TDX certificates", lambda: https(INTEL, 443)),
        "models": (f"{MODELS}, models", lambda: https(MODELS, 443)),
        "names": (f"{NAME_SERVER}, names (UDP 53)", lambda: ask_name(MODELS, 1, NAME_SERVER)),
        "clock": (f"{TIME_SERVER}, the time (UDP 123)", clock),
    }


def connections(site: dict[str, Any]) -> dict[str, str]:
    """name -> "ok", or what is wrong."""

    def check(probe: Any) -> str:
        try:
            probe()
            return "ok"
        except OSError as error:
            return why(error)

    checks = targets(site)
    with ThreadPoolExecutor(len(checks)) as pool:
        results = pool.map(check, [probe for _what, probe in checks.values()])
        return dict(zip(checks, results, strict=True))


def outside_address() -> str | None:
    """The address this machine goes out from, if the name server can be asked."""
    try:
        answer = ask_name(OWN_ADDRESS[0], 16, OWN_ADDRESS[1])
    except OSError:
        return None
    found = re.search(rb"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])", answer)
    return found.group(0).decode("ascii") if found else None


# ---------------------------------------------------------------- download speed


class SameHosts(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only over HTTPS and only to the hosts named."""

    def __init__(self, hosts: tuple[str, ...]) -> None:
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        new = urlsplit(newurl)
        host = new.hostname or ""
        if new.scheme != "https" or not any(
            host == name or (name.startswith(".") and host.endswith(name)) for name in self.hosts
        ):
            raise ConnectionError
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_speed(url: str, hosts: tuple[str, ...]) -> int:
    """Megabits a second over STREAMS connections; the bytes are thrown away. The file can be smaller
    than DOWNLOAD_BYTES: each connection loads its own part of it."""
    opener = urllib.request.build_opener(SameHosts(hosts))
    lock, stop = threading.Lock(), threading.Event()
    request = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
    with opener.open(request, timeout=SECONDS) as response:
        size = re.fullmatch(r"bytes 0-0/([0-9]+)", response.headers.get("Content-Range") or "")
    if size is None:
        raise ConnectionError
    share = min(DOWNLOAD_BYTES, int(size.group(1))) // STREAMS
    arrivals: list[tuple[float, int]] = []

    def stream(number: int) -> None:
        wanted = f"bytes={number * share}-{(number + 1) * share - 1}"
        request = urllib.request.Request(url, headers={"Range": wanted})
        with opener.open(request, timeout=SECONDS) as response:
            if response.status != 206:
                raise ConnectionError
            left = share
            while left > 0 and not stop.is_set():
                block = response.read(min(CHUNK, left))
                if not block:
                    break
                left -= len(block)
                with lock:
                    arrivals.append((time.monotonic(), len(block)))

    timer = threading.Timer(DOWNLOAD_SECONDS, stop.set)
    timer.daemon = True
    timer.start()
    try:
        with ThreadPoolExecutor(STREAMS) as pool:
            for finished in [pool.submit(stream, number) for number in range(STREAMS)]:
                finished.result()
    finally:
        timer.cancel()
        stop.set()
    first = min(when for when, _size in arrivals)
    seconds = max(when for when, _size in arrivals) - first
    return round(sum(size for _when, size in arrivals) * 8 / 1e6 / max(seconds, 0.001))


def speeds(site: dict[str, Any], reached: dict[str, str]) -> dict[str, int | None]:
    """name -> Mbit/s, or None when it can't be measured (the file is gone, for example); only for the
    hosts that answered."""
    storage = (urlsplit(site["speed_file"]).hostname or "",)
    found: dict[str, int | None] = {}
    for name, url, hosts in (
        ("storage", site["speed_file"], storage),
        ("models", MODEL_FILE, MODEL_HOSTS),
    ):
        if reached.get(name) != "ok":
            continue
        try:
            found[name] = download_speed(url, hosts)
        except (OSError, ValueError, http.client.HTTPException):
            found[name] = None
    return found


def state(result: dict[str, Any], name: str) -> str:
    """One host in words: what is wrong, or "ok" with the speed where one is measured."""
    reached, speed = result["connections"][name], result["mbit_per_second"]
    if name not in speed:
        return reached
    measured = "speed not measured" if speed[name] is None else f"{speed[name]} Mbit/s"
    return f"{reached}, {measured}"


ANNOUNCEMENT = (
    f"This connects to seven addresses, and downloads for about {2 * DOWNLOAD_SECONDS} seconds (at most "
    f"{2 * DOWNLOAD_BYTES // 1000**2} MB) to measure the speed. Nothing about your machine is sent."
)


def test(site: dict[str, Any]) -> dict[str, Any]:
    reached = connections(site)
    return {
        "connections": reached,
        "mbit_per_second": speeds(site, reached),
    }


def describe(site: dict[str, Any], result: dict[str, Any]) -> list[str]:
    return [f"{what:<52} {state(result, name)}" for name, (what, _probe) in targets(site).items()]
