# chutes-setup

Prepares a GPU machine for [vms.chutes.ai](https://vms.chutes.ai). Run this on the machine:

```sh
curl -fsSL https://vms.chutes.ai/miner.sh | sh
```

It needs Ubuntu 22.04, 24.04 or 26.04 on x86-64, an SSH server, and root or sudo. Intel TDX itself needs Ubuntu 26.04;
on an older one the program says so.

## What happens

1. `miner.sh` downloads one file from this repository's releases, checks its SHA-256, and unpacks it into
   `/opt/chutes-setup`. The file holds this program and its own Python. The command is `/usr/local/bin/chutes-setup`.
2. `chutes-setup` reads the hardware, the firmware settings and the disks, and shows them in plain words.
3. After you press Enter, it connects to the hosts below, measures the download speed, and asks Google's name server
   (`216.239.32.10`) which address the machine goes out from.
4. It says what has to change before Chutes can use the machine, if anything.
5. It asks what it can't find out: the country, the address and ports from outside, whether you can see the machine's
   screen from far away, and the disks.
6. It shows the address and the key Chutes connects with. With your yes it gives Chutes the access described below.
7. It prints a short text for you to send to Chutes in a private message, because it shows your machine's address.

## The access

| | |
|---|---|
| Who | One SSH key of Chutes, only from the addresses in `chutes_setup/site.json` |
| How long | 72 hours, or until you run `sudo chutes-setup stop` |
| What | The steps in the table below, by name. The key opens no shell, copies no files and forwards no ports |
| Records | `/var/log/chutes-assist`: every step, and all it sent |

| Step | What it does | Needs |
|---|---|---|
| `survey` | Reads the hardware, the firmware settings and which disks are in use | the access |
| `check` | Says whether the machine is ready | the access |
| `why` | Reads what the kernel said about errors and TDX before the last restart. It sends only the kinds of lines listed in `chutes_setup/kernel.py`, and the number of all others | the access |
| `kernel-options` | Adds `intel_iommu=on kvm_intel.tdx=1 nohibernate` to Ubuntu's start options (`/etc/default/grub.d/90-chutes.cfg`) and restarts the machine | your yes to a restart |

One yes is good for one restart: another one needs a new yes. If you run `stop` while `kernel-options` works, it takes the
start options back before the access ends, and `stop` says so.

This version has no step that erases a disk. The steps run as root through one sudo rule for `chutes-setup session`, which
refuses every other word. The access is a system account, `chutes-assist`, whose home and key file belong to root.

## Commands

| Command | |
|---|---|
| `sudo chutes-setup` | Start the setup |
| `sudo chutes-setup check` | Show what the machine is and what is missing |
| `sudo chutes-setup survey` | Write the full description to a file and show it |
| `sudo chutes-setup status` | Show whether Chutes has access, and what it did |
| `sudo chutes-setup stop` | End the access now |

To remove the program and the access: `curl -fsSL https://vms.chutes.ai/miner.sh | sh -s -- --uninstall`. The records in
`/var/log/chutes-assist` stay. So do the start options, once the machine has restarted with them; `stop` shows how to turn
them off.

## What the survey leaves out

Hostname, addresses, MAC, gateway, DNS, user names, folder names, keys, serial numbers, UUIDs and the address of the management
controller. The steps `check` and `why` leave them out, too.
The text you send holds the address and port you typed and the machine's public SSH host key, because Chutes needs them to
connect.

## The network

Outgoing connections a machine needs:

| Host | Port | For |
|---|---|---|
| `storage.googleapis.com` | TCP 443 | Chutes' software |
| `34.72.151.153` | TCP 443 | The vms.chutes.ai server |
| `api.trustedservices.intel.com` | TCP 443 | The TDX certificates |
| `huggingface.co`, `*.hf.co` | TCP 443 | Models |
| `8.8.8.8` | UDP and TCP 53 | Names |
| `ntp.ubuntu.com`, `*.ubuntu.pool.ntp.org` | UDP 123 | The time |

Programs that customers run connect to other hosts, too, so outgoing connections should be open.

Incoming: TCP and UDP 31000 to 31999, with the same numbers outside and inside. And one port to the machine's SSH while
Chutes has access: let only the address in that `chutes-setup` shows, and close the port again afterwards.

## Build

`python3.12 build.py archive --out out` builds the release file. The Python in it is pinned by SHA-256 in `release.json`, and the
same sources give the same bytes. `python3.12 build.py pin out/chutes-setup-<version>-linux-x86_64.tar.gz` writes its SHA-256
into `miner.sh`.
