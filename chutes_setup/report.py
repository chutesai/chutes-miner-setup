"""The short text the owner sends to Chutes: how to connect, and what the machine is.

It fits in one chat message. It holds no key, no password, no serial number and no wallet address.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from typing import Any

from chutes_setup import VERSION, machine
from chutes_setup.network import state

FIRST = "----- Chutes machine report -----"
LAST = "----- end of report -----"
MAX_CHARACTERS = 1900  # a Discord message holds 2000
PORTS = "31000 to 31999, TCP and UDP"
HOST_NAME = re.compile(
    r"(?=.{4,253}\Z)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
)


def outside_host(text: str) -> str | None:
    """A public IPv4 address or a host name; None for anything else."""
    try:
        return text if ipaddress.IPv4Address(text).is_global else None
    except ValueError:
        return text.lower() if HOST_NAME.fullmatch(text) else None


def plain(text: str, limit: int = 80) -> str:
    """One line of ordinary characters."""
    return " ".join(re.sub(r"[^\w .,:/()+='-]", " ", text).split())[:limit]


def checksum(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:12]


def report(
    found: machine.Machine,
    *,
    host: str | None,
    port: int | None,
    host_key: str | None,
    until: str | None,
    may_restart: bool,
    answers: dict[str, str],
    network: dict[str, Any] | None,
) -> str:
    lines = [f"version: chutes-setup {VERSION}"]
    if until is not None:
        lines += [
            f"connect: {host} port {port}",
            f"host key: {host_key}",
            f"access until: {until}",
            f"may restart: {'yes' if may_restart else 'no'}",
        ]
    else:
        lines += ["connect: no access given"]
    lines += [
        f"gpus: {found.gpu_text()}",
        f"processors: {found.processors} x {plain(found.processor)}, {found.threads} threads",
        f"memory: {found.memory_gib} GiB",
        f"system: {plain(found.ubuntu)}, kernel {plain(found.kernel)}",
        f"result: {found.result()}",
        f"tdx: {found.tdx}",
        f"bmc: {'yes' if found.bmc else 'no'}",
        f"running: {', '.join(found.running) or 'nothing'}",
        "disks: "
        + "; ".join(
            f"{disk.name} {machine.size_text(disk.size)} {plain(disk.model, 30)} "
            f"({disk.kept or ('empty' if disk.empty else 'has data')})"
            for disk in found.disks[:12]
        ),
    ]
    lines += [f"to change: {plain(change, 160)}" for change in found.changes()]
    if network is None:
        lines.append("internet: not tested")
    else:
        lines.append(
            "internet: "
            + "; ".join(f"{name} {state(network, name)}" for name in network["connections"])
        )
    lines += [f"{name}: {plain(answer)}" for name, answer in answers.items()]
    return "\n".join([FIRST, *lines, f"check: {checksum(lines)}", LAST])
