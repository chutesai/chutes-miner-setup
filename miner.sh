#!/bin/sh
# Install chutes-setup, the program that prepares a GPU machine for vms.chutes.ai, and start it.
#
#   curl -fsSL https://vms.chutes.ai/miner.sh | sh
#   curl -fsSL https://vms.chutes.ai/miner.sh | sh -s -- --uninstall
#
# It downloads one file from the release below, checks its SHA-256 against the value pinned here
# before anything in it runs, unpacks it into /opt/chutes-setup, and links
# /usr/local/bin/chutes-setup. The file brings its own Python. Root owns all of it, because
# chutes-setup reads disks and firmware settings as root; without root this script uses sudo.
#
# Options: --uninstall, --no-start (install only), --help.
# Environment: CHUTES_SETUP_DOWNLOAD, an https:// address or a local directory that holds the file,
# in place of the release (the pinned SHA-256 is checked all the same).
set -eu
umask 022

VERSION=0.2.1
SHA256=153d908e768b89831cb27c8749d9b238e9ba8cf3c8436de2e22eaff5417c652f
RELEASES=https://github.com/chutesai/chutes-miner-setup/releases/download
DIR=/opt/chutes-setup
LINK=/usr/local/bin/chutes-setup

say() { printf '%s\n' "$*"; }
die() { printf 'miner.sh: %s\n' "$*" >&2; exit 1; }
has() { command -v "$1" >/dev/null 2>&1; }

usage() {
  say "Install chutes-setup $VERSION, which prepares a GPU machine for vms.chutes.ai, and start it."
  say ""
  say "  curl -fsSL https://vms.chutes.ai/miner.sh | sh"
  say "  curl -fsSL https://vms.chutes.ai/miner.sh | sh -s -- [--uninstall] [--no-start]"
}

check_system() {
  if [ "$(uname -s)" != Linux ] || [ "$(uname -m)" != x86_64 ]; then
    die "this is for the GPU machine itself: Linux on x86-64. This is $(uname -s) on $(uname -m)."
  fi
  if ! getconf GNU_LIBC_VERSION >/dev/null 2>&1; then
    die "this system has no glibc. Please use Ubuntu 22.04, 24.04 or 26.04."
  fi
  # shellcheck disable=SC1091 # read on the machine
  system=$(. /etc/os-release 2>/dev/null && printf '%s %s' "${ID:-}" "${VERSION_ID:-}") || system=unknown
  case $system in
    "ubuntu 22.04" | "ubuntu 24.04" | "ubuntu 26.04") ;;
    *) say "Note: this is made for Ubuntu 22.04, 24.04 and 26.04. This system is $system." ;;
  esac
  for tool in tar gzip sha256sum mktemp readlink; do
    if ! has "$tool"; then die "this needs the program $tool"; fi
  done
  if ! has curl && ! has wget; then die "this needs curl or wget"; fi
}

become_root() {
  if [ "$(id -u)" = 0 ]; then
    as_root=
  elif has sudo; then
    as_root=sudo
    say "It asks for your sudo password now, if your system wants one."
    sudo true || die "sudo didn't work; nothing was changed"
  else
    die "please run this as root"
  fi
}

cleanup() {
  if [ -n "${tmp:-}" ]; then $as_root rm -rf "$tmp"; fi
  $as_root rmdir "$DIR" 2>/dev/null || true
}

# No more than 60 MB (ulimit counts blocks of 512 bytes), and no download that stands still. The
# limit is set behind sudo, because sudo can lift one that was set before it.
download() {
  if has curl; then
    set -- curl --proto '=https' --tlsv1.2 -fsSL --retry 3 --connect-timeout 20 \
      --speed-limit 1000 --speed-time 60 -o "$tmp/file" "$1"
  else
    set -- wget -q --https-only --timeout=60 -O "$tmp/file" "$1"
  fi
  $as_root sh -c 'ulimit -f 120000; exec "$@"' sh "$@"
}

fetch() {
  source=${CHUTES_SETUP_DOWNLOAD:-$RELEASES/v$VERSION}
  case $source in
    https://*)
      say "Downloading $source/$name.tar.gz"
      download "$source/$name.tar.gz" || die "the download failed; nothing was installed"
      ;;
    /*) $as_root cp "$source/$name.tar.gz" "$tmp/file" || die "$source has no $name.tar.gz" ;;
    *) die "CHUTES_SETUP_DOWNLOAD must be an https:// address or a full path" ;;
  esac
  got=$($as_root sha256sum "$tmp/file" | cut -d ' ' -f 1)
  if [ "$got" != "$SHA256" ]; then
    die "the file isn't the one this script expects (SHA-256 $got, not $SHA256); nothing was installed"
  fi
  say "SHA-256 checked: $SHA256"
  $as_root tar -xzf "$tmp/file" --no-same-owner -C "$tmp" || die "the file can't be unpacked; nothing was installed"
}

is_ours() {
  case $(readlink "$LINK" 2>/dev/null) in
    "$DIR"/*) return 0 ;;
  esac
  [ ! -e "$LINK" ] && [ ! -h "$LINK" ]
}

access_is_on() { [ -e /etc/chutes-assist.json ]; }

install_program() {
  name=chutes-setup-$VERSION-linux-x86_64
  if [ -z "$SHA256" ]; then die "this script has no release yet"; fi
  check_system
  say "chutes-setup $VERSION"
  say ""
  say "This script downloads one file (about 15 MB), checks it, and installs it in $DIR."
  say "Then it starts chutes-setup. That looks at this machine and asks you before it changes anything."
  say "It installs no system packages, erases nothing and doesn't restart the machine."
  say ""
  become_root
  if ! is_ours; then die "$LINK is another program; nothing was installed"; fi
  if [ -x "$DIR/$name/bin/chutes-setup" ] && [ "$(cat "$DIR/$name/.sha256" 2>/dev/null)" = "$SHA256" ]; then
    say "chutes-setup $VERSION is already installed."
  elif access_is_on; then
    die "Chutes has access to this machine now, with another version. End it first: sudo chutes-setup stop"
  else
    $as_root mkdir -p "$DIR" /usr/local/bin
    tmp=
    trap cleanup EXIT
    trap 'exit 1' HUP INT TERM
    tmp=$($as_root mktemp -d "$DIR/.new.XXXXXX")
    fetch
    printf '%s\n' "$SHA256" | $as_root tee "$tmp/$name/.sha256" >/dev/null
    # Only versions of this program are in $DIR: the one here replaces the others.
    for old in "$DIR"/chutes-setup-*; do
      if [ -d "$old" ]; then $as_root rm -rf "$old"; fi
    done
    $as_root mv "$tmp/$name" "$DIR/$name"
    $as_root ln -sfn "$DIR/$name/bin/chutes-setup" "$LINK"
    say "Installed. Remove it at any time: curl -fsSL https://vms.chutes.ai/miner.sh | sh -s -- --uninstall"
  fi
}

# Read the answers from the terminal: with "curl | sh", standard input is this script.
start_program() {
  if (: </dev/tty) 2>/dev/null; then
    say ""
    $as_root "$LINK" </dev/tty
  else
    say "There is no terminal here to answer questions. Start it with: sudo chutes-setup"
  fi
}

uninstall_program() {
  become_root
  if access_is_on && [ -h "$LINK" ] && is_ours; then
    $as_root "$LINK" stop
  elif [ -x /usr/local/sbin/chutes-assist-end ]; then
    $as_root /usr/local/sbin/chutes-assist-end
    say "Chutes' access has ended."
  fi
  if [ -h "$LINK" ] && is_ours; then $as_root rm -f "$LINK"; fi
  $as_root rm -rf "$DIR"
  say "chutes-setup is removed."
  if [ -d /var/log/chutes-assist ]; then
    say "What Chutes did is still in /var/log/chutes-assist. To remove that too: sudo rm -r /var/log/chutes-assist"
  fi
}

main() {
  action=install
  start=1
  for arg in "$@"; do
    case $arg in
      --uninstall) action=uninstall ;;
      --no-start) start=0 ;;
      -h | --help) usage; exit 0 ;;
      *) die "unknown option $arg (see --help)" ;;
    esac
  done
  if [ "$action" = uninstall ]; then
    uninstall_program
    exit 0
  fi
  install_program
  if [ "$start" = 1 ]; then start_program; fi
}

main "$@"
