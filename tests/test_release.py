"""The build, and the install script in a scratch place."""

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
from chutes_setup import VERSION
from conftest import SOURCE

NAME = f"chutes-setup-{VERSION}-linux-x86_64"


# ---------------------------------------------------------------- the build


def test_the_same_files_give_the_same_bytes(builder):
    files = {"a/x": ("file", b"1", 0o755), "a/b/y": ("link", "../x", 0o777)}
    packed = builder.pack(files, 1798156800)
    assert packed == builder.pack(dict(reversed(files.items())), 1798156800)
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        members = archive.getmembers()
    assert [member.name for member in members] == ["a", "a/b", "a/b/y", "a/x"]
    assert {(member.uid, member.gid, member.mtime) for member in members} == {(0, 0, 1798156800)}


def test_no_release_without_a_key(builder, tmp_path):
    site = json.loads((SOURCE / "chutes_setup/site.json").read_text())
    (tmp_path / "site.json").write_text(json.dumps({**site, "access_key": None}))
    with pytest.raises(SystemExit, match="names no key"):
        builder.build(tmp_path, tmp_path, tmp_path / "site.json")


# ---------------------------------------------------------------- the install script


@pytest.fixture
def install(tmp_path, builder):
    """miner.sh with its two places moved into a scratch directory, and a release beside it."""
    program = b'#!/bin/sh\necho "started $*"\n'
    release = tmp_path / "release"
    release.mkdir()
    archive = release / f"{NAME}.tar.gz"
    archive.write_bytes(builder.pack({f"{NAME}/bin/chutes-setup": ("file", program, 0o755)}, 1))
    script = tmp_path / "miner.sh"
    text = (SOURCE / "miner.sh").read_text()
    for name, value in (("DIR", tmp_path / "opt"), ("LINK", tmp_path / "bin/chutes-setup")):
        text, count = re.subn(rf"^{name}=.*$", f"{name}={value}", text, flags=re.MULTILINE)
        assert count == 1
    script.write_text(
        text.replace('mkdir -p "$DIR" /usr/local/bin', f'mkdir -p "$DIR" {tmp_path}/bin')
    )
    builder.pin(archive, script)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
    (tools / "sudo").chmod(0o755)

    def run(
        *arguments: str, source: str = str(release), path: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", str(script), *arguments],
            env={
                "PATH": path or f"{tools}:{os.environ['PATH']}",
                "CHUTES_SETUP_DOWNLOAD": source,
            },
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    run.home = tmp_path
    run.archive = archive
    return run


def test_install_again_and_uninstall(install):
    first = install()
    assert first.returncode == 0, first.stderr
    assert "There is no terminal here" in first.stdout and "SHA-256 checked" in first.stdout
    link = install.home / "bin/chutes-setup"
    assert subprocess.run([link, "x"], capture_output=True, text=True).stdout == "started x\n"
    assert "already installed" in install().stdout
    assert [path.name for path in (install.home / "opt").iterdir()] == [NAME]
    removed = install("--uninstall")
    assert removed.returncode == 0 and "chutes-setup is removed." in removed.stdout
    # Nothing about records when there are none.
    assert ("/var/log/chutes-assist" in removed.stdout) == Path("/var/log/chutes-assist").is_dir()
    assert not link.exists() and not (install.home / "opt").exists()


def test_another_file_is_not_installed(install):
    install.archive.write_bytes(install.archive.read_bytes() + b"x")
    result = install()
    assert result.returncode == 1 and "isn't the one this script expects" in result.stderr
    assert not (install.home / "opt").exists() and not list((install.home / "bin").iterdir())


@pytest.mark.parametrize("tool", ["curl", "wget"])
def test_a_download_that_is_too_long_stops_behind_sudo(install, tool):
    """sudo can lift a limit that was set before it, so the limit has to be set behind it."""
    tools = install.home / "tools"
    seen = install.home / "seen"
    (tools / "sudo").write_text(f'#!/bin/sh\necho "sudo $(ulimit -f) $*" >> {seen}\nexec "$@"\n')
    out = '"$out"'
    (tools / tool).write_text(
        f'#!/bin/sh\necho "download $(ulimit -f)" >> {seen}\n'
        'for word in "$@"; do case $before in -o | -O) out=$word ;; esac; before=$word; done\n'
        f"exec head -c 200000000 /dev/zero > {out}\n"
    )
    (tools / tool).chmod(0o755)
    if tool == "wget":  # and no curl
        for name in ("sh", "uname", "getconf", "tar", "gzip", "sha256sum", "mktemp", "readlink", "id",
                     "cut", "cat", "mkdir", "rm", "rmdir", "tee", "head", "true"):  # fmt: skip
            if not (tools / name).exists():
                (tools / name).symlink_to(shutil.which(name))
    result = install(source="https://example.com/x", path=str(tools) if tool == "wget" else None)
    assert result.returncode == 1 and "the download failed" in result.stderr
    lines = seen.read_text().splitlines()
    assert "download 120000" in lines
    assert all(line.startswith("sudo unlimited ") for line in lines if line.startswith("sudo"))
    assert not (install.home / "opt").exists()


def test_another_program_is_not_replaced(install):
    (install.home / "bin").mkdir()
    (install.home / "bin/chutes-setup").write_text("mine")
    result = install()
    assert result.returncode == 1 and "is another program" in result.stderr
    assert (install.home / "bin/chutes-setup").read_text() == "mine"


def test_a_plain_http_source_and_an_unknown_option_are_refused(install):
    assert "must be an https://" in install(source="http://example.com").stderr
    assert "unknown option" in install("--yes").stderr


def test_the_script_in_the_repository_is_for_this_version():
    text = (SOURCE / "miner.sh").read_text()
    assert f"\nVERSION={VERSION}\n" in text
    # Empty until the release file is built.
    assert len(re.findall(r"^SHA256=(?:[0-9a-f]{64})?$", text, re.MULTILINE)) == 1
