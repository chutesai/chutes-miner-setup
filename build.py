"""Build the file miner.sh installs: chutes-setup with its own Python.

    python3 build.py archive --out DIR [--cache DIR] [--site FILE]
    python3 build.py pin ARCHIVE [--installer FILE]

``archive`` writes chutes-setup-<version>-linux-x86_64.tar.gz: the program's own files as they are
here, a start script, and CPython from python-build-standalone, pinned by SHA-256 in release.json.
The program uses only Python's own library, so nothing else is in it. The members have a fixed
order, owner, mode and time: the same sources always give the same bytes.

``--site`` puts another site.json in, for a test with a key made for it. Without it, a site.json
that names no key for Chutes is refused.

``pin`` writes the archive's version and SHA-256 into miner.sh.
"""

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGE = HERE / "chutes_setup"
# Parts of Python this program doesn't use: windows and editors, tests, headers, the installer.
UNUSED = re.compile(
    r"python/(?:include|share)/|"
    r"python/bin/(?!python3\.12$)|"
    r"python/lib/(?:libpython|tcl|tk|itcl|thread|pkgconfig|libtcl|libtk)|"
    r"python/lib/python3\.12/(?:idlelib|tkinter|turtledemo|turtle\.py|ensurepip|test|lib2to3|"
    r"pydoc_data|config-3|site-packages)|"
    r"python/lib/python3\.12/lib-dynload/(?:_tkinter|_test|_ctypes_test|_xxtest)"
)
START = """#!/bin/sh
# Start chutes-setup with the Python beside it. -I: nothing from the environment or the user's own
# Python packages; -B: write no files.
root=$(dirname "$(dirname "$(readlink -f "$0")")")
exec "$root/python/bin/python3.12" -I -B -c 'import sys
root = sys.argv.pop(1)
sys.argv[0] = root + "/bin/chutes-setup"
sys.path.insert(0, root)
from chutes_setup.main import main
sys.exit(main())' "$root" "$@"
"""


def version() -> str:
    text = (PACKAGE / "__init__.py").read_text(encoding="utf-8")
    return re.search(r'^VERSION = "([0-9A-Za-z.-]+)"$', text, re.MULTILINE).group(1)


def fetch(pin: dict[str, str], cache: Path) -> bytes:
    path = cache / pin["sha256"]
    if not path.is_file():
        cache.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(pin["url"], timeout=60) as response:
            path.write_bytes(response.read())
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != pin["sha256"]:
        path.unlink()
        raise SystemExit(f"build.py: {pin['url']} isn't the pinned file")
    return data


def python_files(data: bytes) -> dict[str, tuple[str, bytes | str, int]]:
    """path -> (file or link, its bytes or its target, mode)."""
    found = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive.getmembers():
            if member.isdir() or UNUSED.match(member.name):
                continue
            if ".." in member.name.split("/") or not member.name.startswith("python/"):
                raise SystemExit(f"build.py: the Python archive has the path {member.name}")
            if member.issym():
                found[member.name] = ("link", member.linkname, 0o777)
            else:
                content = archive.extractfile(member).read()
                found[member.name] = ("file", content, 0o755 if member.mode & 0o111 else 0o644)
    return found


def pack(files: dict[str, tuple[str, bytes | str, int]], epoch: int) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        folders = {str(parent) for path in files for parent in Path(path).parents} - {"."}
        for path in sorted(folders | set(files)):
            info = tarfile.TarInfo(path)
            info.mtime = epoch
            if path in folders:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                archive.addfile(info)
                continue
            kind, content, info.mode = files[path]
            if kind == "link":
                info.type, info.linkname = tarfile.SYMTYPE, content
                archive.addfile(info)
            else:
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
    packed = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=packed, compresslevel=9, mtime=0) as stream:
        stream.write(raw.getvalue())
    return packed.getvalue()


def build(out: Path, cache: Path, site: Path | None) -> Path:
    release = json.loads((HERE / "release.json").read_text(encoding="utf-8"))
    settings = (site or PACKAGE / "site.json").read_bytes()
    if json.loads(settings)["access_key"] is None:
        raise SystemExit("build.py: site.json names no key for Chutes, so nobody could be let in")
    files = python_files(fetch(release["python"], cache))
    for source in sorted(PACKAGE.glob("*.py")):
        files[f"chutes_setup/{source.name}"] = ("file", source.read_bytes(), 0o644)
    files["chutes_setup/site.json"] = ("file", settings, 0o644)
    files["bin/chutes-setup"] = ("file", START.encode(), 0o755)
    for name in ("README.md", "LICENSE", "release.json"):
        files[name] = ("file", (HERE / name).read_bytes(), 0o644)
    name = f"chutes-setup-{version()}-linux-x86_64"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{name}.tar.gz"
    path.write_bytes(
        pack({f"{name}/{key}": value for key, value in files.items()}, release["source_date_epoch"])
    )
    with tempfile.TemporaryDirectory() as scratch:
        with tarfile.open(path) as archive:
            archive.extractall(scratch, filter="tar")
        said = subprocess.run(
            [f"{scratch}/{name}/bin/chutes-setup", "--version"],
            capture_output=True, text=True, check=True, env={},
        ).stdout.strip()  # fmt: skip
        if said != f"chutes-setup {version()}":
            raise SystemExit(f"build.py: the built program says {said!r}")
    print(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}")
    return path


def pin(archive: Path, installer: Path) -> None:
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    text = installer.read_text(encoding="utf-8")
    for name, value in (("VERSION", version()), ("SHA256", digest)):
        text, count = re.subn(rf"^{name}=.*$", f"{name}={value}", text, flags=re.MULTILINE)
        if count != 1:
            raise SystemExit(f"build.py: {installer} has {count} lines {name}=")
    installer.write_text(text, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    archive = commands.add_parser("archive")
    archive.add_argument("--out", type=Path, required=True)
    archive.add_argument(
        "--cache", type=Path, default=Path.home() / ".cache" / "chutes-setup-build"
    )
    archive.add_argument("--site", type=Path)
    pinned = commands.add_parser("pin")
    pinned.add_argument("archive", type=Path)
    pinned.add_argument("--installer", type=Path, default=HERE / "miner.sh")
    chosen = parser.parse_args()
    if chosen.command == "archive":
        build(chosen.out, chosen.cache, chosen.site)
    else:
        pin(chosen.archive, chosen.installer)


if __name__ == "__main__":
    main()
