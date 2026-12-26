# chutes-setup

Prepares a GPU machine for [vms.chutes.ai](https://vms.chutes.ai). Run this on the machine:

```sh
curl -fsSL https://vms.chutes.ai/miner.sh | sh
```

It needs Ubuntu 22.04, 24.04 or 26.04 on x86-64, an SSH server, and root or sudo. Whether Intel TDX is on in the BIOS, the
program reads from the processor itself (register `0x87`, only reading), so an older kernel doesn't matter for that. When the
register can't be read, the program says that it can't tell.

## What happens

1. `miner.sh` downloads one file from this repository's releases, checks its SHA-256, and unpacks it into
   `/opt/chutes-setup`. The file holds this program and its own Python. The command is `/usr/local/bin/chutes-setup`.
2. `chutes-setup` reads the hardware, the firmware settings and the disks, and shows them in plain words.
3. After you press Enter, it connects to the hosts below, measures the download speed, and asks Google's name server
   (`216.239.32.10`) which address the machine goes out from.
4. It says what has to change before Chutes can use the machine, if anything.
5. It asks what it can't find out: the country, the address and ports from outside, and whether you can see the machine's
   screen from far away.
6. On a machine that can be tested, it asks whether Chutes may do that once with its own system, and which data disks may be
   erased for it. It shows what is on them first. You can say no to the test and still let Chutes look at the machine.
7. It shows what you agree to, with the address and the key Chutes connects with. With your yes it gives Chutes the access
   described below.
8. It shows a short text for Chutes: how to connect, what the machine is, and your answers. Then it asks whether to send
   it. With your yes, exactly this text goes to `https://vms.chutes.ai/api/miner/reports`, and you get a code for it.
   Chutes deletes it there after 30 days. With a no nothing is sent. You can send the text yourself then, in a private
   message, because it shows your machine's address.

## The access

| | |
|---|---|
| Who | One SSH key of Chutes, only from the addresses in `chutes_setup/site.json` |
| How long | 72 hours, or 7 days with a test, or until you run `sudo chutes-setup stop` |
| What | The steps in the table below, by name. The key opens no shell, copies no files and forwards no ports |
| With a test | One more thing, see below: a program of Chutes runs with full rights |
| Records | `/var/log/chutes-assist`: every step, and all it sent |

| Step | What it does | Needs |
|---|---|---|
| `survey` | Reads the hardware, the firmware settings and which disks are in use | the access |
| `check` | Says whether the machine is ready | the access |
| `why` | Reads what the kernel said about errors and TDX before the last restart, and the processor's register for TDX. It sends only the kinds of lines listed in `chutes_setup/kernel.py`, and the number of all others | the access |
| `kernel-options` | Adds `intel_iommu=on kvm_intel.tdx=1 nohibernate` to Ubuntu's start options (`/etc/default/grub.d/90-chutes.cfg`) and restarts the machine | your yes to a restart |

One yes is good for one restart: another one needs a new yes. If you run `stop` while `kernel-options` works, it takes the
start options back before the access ends, and `stop` says so.

The steps run as root through one sudo rule for `chutes-setup session`, which
refuses every other word. The access is a system account, `chutes-assist`, whose home and key file belong to root.

## The test

Chutes can test a machine with Intel TDX, Ubuntu 22.04, 24.04 or 26.04, eight GPUs of one type and an NVMe data disk that Ubuntu doesn't use. If
yours is different, `chutes-setup` says why there is no test yet, and Chutes can still look at it.

Only after your yes to a test, there are two more steps:

| Step | What it does |
|---|---|
| `agreement` | Reads what you agreed to, with the disks' serial numbers and the machine's network settings |
| `test` | Takes a package from Chutes and runs the program in it with full rights (root) |

**A yes to a test is a different kind of yes.** The other steps can do nothing but what is in this repository. The package's
program is not in this repository, and its limits are what Chutes promises in the text you agree to: only the disks you named,
at most 20 hours, and your Ubuntu again at the end. What the machine itself makes sure of (`chutes_setup/trial.py`):

- The package has to be signed with `package_key` in `chutes_setup/site.json`, for this purpose. SSH's own `ssh-keygen -Y verify`
  checks it before anything in the package is opened. Only one connection at a time can send one.
- It has to be made for this machine and this one yes, and it has an end time. Each package is good for one run, and one yes is
  good for one test.
- A copy of every package stays in `/var/log/chutes-assist`, so that you can read what ran.
- `sudo chutes-setup stop` takes the yes back at any time before the test starts.

The machine restarts into Chutes' system, during the test up to three more times, and at the end back into your Ubuntu. If its
board has a watchdog, Chutes can use it for these starts: it resets the machine when Chutes' system hangs while it starts, but not
in every case. Chutes switches it off again, at the latest when your Ubuntu is back.

**The way to the internet.** Chutes' system can use the machine's network cards, or a WireGuard tunnel that is set up in Ubuntu
(wg-quick, netplan or systemd-networkd). With a tunnel, a copy of its keys goes from your Ubuntu into Chutes' system on the same
machine, and nowhere else. The copy is erased at the end, and the keys in your Ubuntu stay. Chutes' system can't use other tunnels
yet.

What you agreed to stays word for word, with the date, in `/var/log/chutes-assist`. `sudo chutes-setup status` shows it.

## Commands

| Command | |
|---|---|
| `sudo chutes-setup` | Start the setup |
| `sudo chutes-setup check` | Show what the machine is and what is missing |
| `sudo chutes-setup survey` | Write the full description to a file and show it |
| `sudo chutes-setup status` | Show whether Chutes has access, what it did, and what you agreed to |
| `sudo chutes-setup stop` | End the access, and the yes to a test, now |

To remove the program and the access: `curl -fsSL https://vms.chutes.ai/miner.sh | sh -s -- --uninstall`. The records in
`/var/log/chutes-assist` stay. So do the start options, once the machine has restarted with them; `stop` shows how to turn
them off.

## What the survey leaves out

Hostname, addresses, MAC, gateway, DNS, user names, folder names, keys, serial numbers, UUIDs and the address of the management
controller. The steps `check` and `why` leave them out, too. Only `agreement`, after a yes to a test, reads the serial numbers of
the disks you named and the network settings, because Chutes' system needs them to start on this machine. With a WireGuard tunnel it
also reads the tunnel's name, the addresses of both ends, and the network card and gateway below it, never a key.
The text you send holds the address and port you typed and the machine's public SSH host key, because Chutes needs them to
connect. When the machine goes out through a tunnel, it also names the kind and the address the machine goes out from.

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
