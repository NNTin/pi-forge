# Network install server (spike)

The first step of the Raspberry Pi 4 network install ([#30](https://github.com/NNTin/pi-forge/issues/30)):
the spike of [#54](https://github.com/NNTin/pi-forge/issues/54). A pod on the cluster node runs dnsmasq as proxyDHCP and
TFTP server with `hostNetwork`. A Pi 4 that boots from the network loads a stub installer over TFTP, reports to the pod
over HTTP and powers off or reboots. The stub writes nothing to any disk. Sub-issues #55 to #57 grow this into the real
installer and server.

**Tested on one Raspberry Pi 4** (Model B Rev 1.1, bootloader 2025-12-08) on the cluster node's LAN, see
[Measured on the spare Pi 4](#measured-on-the-spare-pi-4). Only the stub's `reboot` ending ran on the Pi: after
`poweroff` nobody could have switched it on again.

| Path | What it is |
| --- | --- |
| `server/` | The container image: Alpine with dnsmasq 2.91 and `pi_forge_netinstall.py` |
| `chart/` | The Helm chart `pi-forge-netinstall`, which [NNTin/lair.nntin.xyz](https://github.com/NNTin/lair.nntin.xyz) deploys |
| `devices.example.yaml` | The device settings of the Secret, with placeholders only: [The device settings](#the-device-settings) |
| `../os/nixos/netinstall/` | The stub installer and the installer ([#55](https://github.com/NNTin/pi-forge/issues/55)): `nix build .#packages.aarch64-linux.netinstall-stub` or `.#packages.aarch64-linux.netinstall-installer` in `os/nixos` |
| `../.github/workflows/netinstall.yml` | Builds and tests all of them; publishes the image and the chart from `v*` tags and the nightly only |

## The server

At start, `pi_forge_netinstall.py serve` reads the IPv4 address of the interface given by the chart's `interface` value,
copies the stub to the TFTP root, writes its `cmdline.txt` with `pi_forge.server=ADDRESS:PORT`, and starts dnsmasq with
this configuration (here for an interface with 192.168.1.23/24, with one device):

```ini
port=0
listen-address=192.168.1.23
bind-interfaces
keep-in-foreground
log-facility=-
log-dhcp
pid-file=
dhcp-range=192.168.1.0,proxy
dhcp-leasefile=/run/pi-forge/dnsmasq.leases
dhcp-hostsfile=/run/pi-forge/stub-hosts
dhcp-ignore=tag:!pi-forge-stub
pxe-service=tag:pi-forge-stub,0,"Raspberry Pi Boot"
enable-tftp
tftp-root=/srv/tftp
```

- **No addresses, no DNS.** `proxy` mode only adds the boot server to the router's DHCP answers; `port=0` turns DNS off.
- **Only listed devices get an answer.** Until the device Secret exists (#56), the chart's `stub.macs` lists the MACs
  that get the stub; the server writes them to `stub-hosts` as `MAC,set:pi-forge-stub`. Its default is empty: nobody
  gets an answer, and every device boots from its own disk. `dhcp-ignore` is needed for that: without it, proxy mode
  answers every PXE client with an offer without a boot service.
- **Once per pod start.** After a device's stub-up the server removes it from `stub-hosts` and sends dnsmasq SIGHUP, so
  its next boot gets no answer and falls back to its own disk (`"event": "stub-done"`).
- **HTTP.** On the interface's address and `httpPort` (8067): `GET /healthz`, and `GET /stub-up?serial=…&mac=…&uptime=…`,
  which the stub sends and the pod logs as one JSON line (`"event": "stub-up"`).
- **Users.** dnsmasq drops to its user `dnsmasq` after binding. The server follows once dnsmasq started, with no
  capability left, so that it may signal dnsmasq: the pod may not add `KILL`.

## The chart

Values: `image`, `imagePullSecrets`, `interface` (required), `httpPort` (8067), `devicesSecret` (optional: the pod starts
without it), `cache.sizeLimit` (an `emptyDir`), `stub.macs`, `stub.after` (`poweroff`, the default, or `reboot`). The pod:

- runs with `hostNetwork`, one replica and `strategy: Recreate`;
- drops every capability and adds `NET_BIND_SERVICE`, `NET_RAW`, `NET_ADMIN`, `SETUID` and `SETGID`, with a read-only
  root file system and no privilege escalation. Each of the five is needed: without any one of them dnsmasq does not
  start (measured);
- uses `emptyDir`, Secret and projected volumes only.

The install record, ConfigMap `<release>-installed`, has no `data` in the chart and the annotation
`helm.sh/resource-policy: keep`. The server's service account may get and update that ConfigMap and nothing else.

Deploy it from a working tree as `docs/pi-forge/deployment.md` in NNTin/lair.nntin.xyz describes: suspend the
HelmRelease first, use the release name `netinstall` and the namespace `pi-forge`. The deploy role cannot scale; to stop
the pod, uninstall the release.

## The stub installer

Built from the rpi4 image configuration of the flake, so it has the images' vendor kernel and firmware:
`start4.elf`, `fixup4.dat`, the `bcm2711-*.dtb` device trees, `config.txt`, `kernel8.img` (gzip), `initrd.img` and
`cmdline.txt`. The initramfs runs `stub-init.sh`: it waits for `eth0` (its driver is built into the kernel), gets an
address with `udhcpc`, sends `/stub-up` with the serial number from the device tree, the MAC of `eth0` and its uptime,
and then does what `pi_forge.after` on its command line says: `poweroff` or `reboot`. It restarts on a kernel panic
(`panic=10`).

## The installer

The installer ([#55](https://github.com/NNTin/pi-forge/issues/55)) writes a pi-forge release image and its cloud-init
files to a Pi 4's SD card or USB drive. It has the stub's boot files (`boot-files.nix`) with its own initramfs
(`installer-initrd.nix`): `installer-init.sh` as `/init`, static busybox, the static Go program `pi-forge-install`
(`pi-forge-install/`, standard library only) and the kernel modules the kernel doesn't have built in (`mmc_block`,
`nls_cp437`, `nls_iso8859-1` for the rpi4 kernel). It is no release asset: the server image ships the stub until the
server serves installs ([#57](https://github.com/NNTin/pi-forge/issues/57)), which then ships the installer instead.

It holds no secrets and no device identity. It gets the device's settings from the pod over the LAN at install time,
keeps them in RAM only, and prints none of their values: the cloud-init files hold the password hash and the Wi-Fi
passphrase.

What it does:

1. **Address.** `/init` loads the modules, waits for `eth0` and gets an address with `udhcpc`, as the stub does.
2. **Settings.** It asks the pod for this device's install, by the MAC of `eth0`: the device key of #54.
3. **Disk.** It waits until the disks have stayed the same for 5 s (30 s at most) and takes the one disk of the kind the
   settings name: `sd` is an `mmcblk` disk whose card type is `SD`, `usb` is an `sd*` disk on a USB bus. A disk of size
   0, such as an empty card reader, doesn't count. It refuses, and writes nothing, when there is no such disk, more than
   one, a read-only one, or one smaller than `extract_size`.
4. **Image.** It downloads the image from the pod and writes it to the disk while `xzcat` decompresses it. The image must
   be exactly `extract_size` bytes. It then drops the disk's cache, reads the bytes back from the disk and checks them
   against `extract_sha256`.

   **Past `extract_size`** the installer writes nothing. On a disk larger than the image, the old bytes there stay in
   place, an old GPT's backup header at the disk's last sectors included. That is harmless: the images have an MBR
   partition table without a protective GPT entry (`0xee`), so the firmware and the kernel read only the MBR and ignore
   any GPT header, and every partition of the image ends within `extract_size`. When the image grows its root partition
   at first boot, the old bytes become free space of the new file system, which overwrites them as it fills. They are
   never part of a file of the new system. A reinstall is not a secure erase, though: whoever reads the raw disk can still
   find old data there, so wipe a disk that held secrets before it changes hands.
5. **cloud-init.** It checks that the first MBR partition is FAT, re-reads the partition table, mounts that partition
   and writes the settings' files to it: `user-data`, `network-config` and `meta-data`, as many as the settings hold. The
   image's own files stay unless the settings replace them.
6. **Done.** It reports the token to the pod as done, then reboots. The pod no longer answers the device, so it boots its
   new disk.

**Failures.** The installer reports every failure to the pod with its reason, then stays up and repeats the reason on
the console (serial and HDMI) every minute. It never reboots after a failure, so a broken install can't loop. If the pod
can't record "done", the installer treats that as a failure too: rebooting would install the device again.

### The pod's HTTP interface

The installer talks only to the server on its kernel command line (`pi_forge.server=ADDRESS:PORT`) and fetches nothing
from anywhere else. It follows a redirect only to that same server, and fails on any other. The server ([#57](https://github.com/NNTin/pi-forge/issues/57)) serves:

- `GET /install?mac=dc:a6:32:04:aa:0e&serial=10000000ad0e968c`: the device's install, as JSON. `serial` is for the log;
  the MAC is the key. A device without a pending install gets `404` and a line of text, which becomes the reason. A `5xx`
  answer is tried again, 5 times, 3 s apart.

  ```json
  {
    "token": "Xq3dV0yJmB7nT2sKpLw9aA",
    "image": {
      "url": "/images/pi-forge-nixos-ao-rpi4.img.xz",
      "extract_sha256": "<64 lower-case hex digits, from the Imager manifest>",
      "extract_size": 4294967296
    },
    "disk": "usb",
    "cloud_init": {
      "user-data": "#cloud-config\n...",
      "network-config": "network:\n  version: 2\n..."
    }
  }
  ```

  - `token`: 1 to 128 printable ASCII characters without spaces. The device Secret's `install_token`, which
    [the device settings](#the-device-settings) hold to at least 22 characters.
  - `image.url`: an `http` URL on the server itself, or a path on it. The image is `.img.xz`.
  - `disk`: `sd` or `usb`.
  - `cloud_init`: file name to contents, rendered by [#56](https://github.com/NNTin/pi-forge/issues/56). Only
    `user-data`, `network-config` and `meta-data`, each at most 1 MiB.
  - Unknown fields are refused: the installer and the server ship in one image.
- `POST /install/done` with `{"mac": "...", "serial": "...", "token": "..."}`: the install is on the disk. Any `2xx`
  answer counts.
- `POST /install/failed` with `{"mac": "...", "serial": "...", "token": "...", "reason": "..."}`: the install failed.
  `token` is empty when the installer failed before it had settings. The reason is one readable line, such as
  `refused: there are 2 USB drives (sda, sdb); leave only the target USB drive connected`.

Both reports are JSON (`Content-Type: application/json`) and are tried again like `GET /install`.

### Tests

- `pi-forge-install`'s unit tests run in its Nix build: the settings' checks, the pod client against a fake pod, the disk
  scan on a fake `/sys/block`, the refusals, the write and read-back check, the stall watchdog and `run`'s failure
  reports.
- `checks.x86_64-linux.netinstall-installer-vm`, in NixOS / Check: the installer's initramfs, built for QEMU's x86_64
  kernel, boots in VMs with blank virtual disks (an SD card on SDHCI, USB drives on xHCI) against a fake pod with a 24 MiB
  test image. It installs onto a USB drive and onto the SD card. It checks that the disk holds the image byte for byte
  outside the boot partition, that `fsck.fat` finds the boot partition clean, the cloud-init files and the image's own
  `meta-data` in it, and that the other disk stayed blank. It also covers a missing disk, two USB drives, a disk smaller than `extract_size`, bytes that
  don't match `extract_sha256` and a device without an install: each is reported, and the installer stays up.
- `netinstall.yml` builds the Pi 4 installer on ARM, unit tests included.

**Not tested on a Pi.** The installer has run in VMs only. On the spare Pi 4, a read-only look at `/sys/block` under
Raspberry Pi OS showed the SD card as the disk scan expects it (`mmcblk0`, card type `SD`, under
`emmc2bus/fe340000.mmc`). An install on the Pi is the end-to-end test of [#58](https://github.com/NNTin/pi-forge/issues/58).

## The device settings

The settings of every device are in one Kubernetes Secret ([#56](https://github.com/NNTin/pi-forge/issues/56)): its key
`devices.yaml`, which the chart's `devicesSecret` names. In NNTin/lair.nntin.xyz, `tools/pi-forge/provision-secrets.py`
turns `~/.config/pi-forge/devices.yaml` (mode 0600) into the Secret `pi-forge-devices`, unchanged. Real values never go
into this repository or into an image; [`devices.example.yaml`](devices.example.yaml) shows every field with
placeholders. Check a file before you apply it:

```sh
python3 shared/netinstall_devices.py check ~/.config/pi-forge/devices.yaml
```

It lists the devices, or names the device and the field of each problem. It never prints a password hash, a Wi-Fi
network or passphrase, an install token or a key. `shared/netinstall_devices.py` holds the schema; the server reads the
Secret with it from [#57](https://github.com/NNTin/pi-forge/issues/57) on.

`defaults` holds what devices share, `devices` each device by its key, the MAC of its Ethernet port in lower case and
quoted ([#54](https://github.com/NNTin/pi-forge/issues/54)). A device's own value replaces the default as a whole, all of
`user` or `wifi` included; `null` removes it. Unknown fields are refused.

| Field | Value |
| --- | --- |
| `image` | `pi-forge-ao`, `pi-forge-emeet`, `pi-forge-nixos-ao-rpi4` or `pi-forge-nixos-emeet-rpi4`. The Raspberry Pi 3 images are refused. |
| `channel` | A `v*` release tag, `latest` (the newest `v*` release) or `nightly`. |
| `disk` | `sd` or `usb`. |
| `hostname` | Per device only. Lower-case letters, digits and hyphens, unique. |
| `user.name`, `user.password_hash` | The login user, and optionally a crypt(3) hash such as `mkpasswd -m yescrypt` prints. A plain `password` is refused. |
| `ssh_authorized_keys` | One or more SSH public keys. SSH takes keys only. |
| `passwordless_sudo` | `true` or `false` (the default). |
| `wifi.ssid`, `wifi.password`, `wifi.country` | Optional. Leave `password` out for an open network. |
| `timezone`, `keyboard` | Optional, as Imager offers them. |
| `install_token` | Per device only: changing it installs the device again. |

**The install token** also tells the server that an install report comes from the device's installer, and not from a
LAN peer that knows only the MAC ([#57](https://github.com/NNTin/pi-forge/issues/57#issuecomment-8201537714)): the token
has to be at least 22 characters of letters, digits and `. _ ~ -`, and differ between devices. Make one with
`python3 -c 'import secrets; print(secrets.token_urlsafe(16))'` and treat it as secret.

**Rendering.** `shared/imager_cloudinit.py` writes the `user-data` and `network-config` that Raspberry Pi Imager 2.1.0
writes for the same choices, for the image's `init_format`: `cloudinit-rpi` for Raspberry Pi OS and `cloudinit` for
NixOS, which reads them through NoCloud. Imager writes the same files for both formats unless it adds a `rpi:` section
for interfaces, which the Secret doesn't offer. The Raspberry Pi OS boot test writes its files with the same code. The
golden files in `shared/testdata/netinstall/expected/` come from Imager's own generator, compiled from
[raspberrypi/rpi-imager](https://github.com/raspberrypi/rpi-imager) at `59702384`; the port matched it on 5000 random
settings. Unlike Imager, the installer leaves `meta-data` and `cmdline.txt` as the image has them: Imager adds a new
instance ID, which a freshly written image doesn't need, and the Wi-Fi country, which `network-config` also holds.

NixOS images apply the hostname, the user, its keys and sudo choice, and the Wi-Fi network. Their cloud-init runs no
`timezone`, `keyboard`, `packages` or `runcmd` (`os/nixos/modules/base.nix`), the same as with Imager.

## Measured on the spare Pi 4

Raspberry Pi 4 Model B Rev 1.1 (`c03111`), bootloader 2025-12-08 (`2226a853`), Raspberry Pi OS on its SD card, wired
to the router's LAN with the cluster node (192.168.0.0/24). Times are from `systemctl reboot` until SSH answers again,
with a packet log on the node.

**EEPROM.** Applied with `rpi-eeprom-config --apply` onto the image of the running version, from
[raspberrypi/rpi-eeprom](https://github.com/raspberrypi/rpi-eeprom) at `cb1a22e`, so that the firmware stayed the same:

```ini
BOOT_UART=0
WAKE_ON_GPIO=1
POWER_OFF_ON_HALT=0
FREEZE_VERSION=0
BOOT_ORDER=0xf412
DHCP_TIMEOUT=5000
DHCP_REQ_TIMEOUT=500
```

`0xf412` is network, then SD card, then USB, then start again. The update the OS offers was not needed for network
boot.

| Case | Default timeouts | `DHCP_TIMEOUT=5000`, `DHCP_REQ_TIMEOUT=500` |
| --- | --- | --- |
| SD card first (no network boot) | 35.6, 36.9 s | – |
| Network first, pod up, device not listed | 78.2 s (silent); 80.1, 80.1, 79.0, 78.2 s (offer without boot service, before `dhcp-ignore`) | 38.1, 38.0, 37.5 s |
| Network first, pod down | 79.0, 78.2 s | 38.1, 38.8, 40.5 s |
| Network first, stub, reboot, then silent | 110.2, 109.6, 110.5 s; 3 of 3 booted | 62.7, 61.6, 64.5 s; 3 of 3 booted |

- **Router DHCP coexists.** The Pi's PXE DISCOVER gets the pod's proxy offer in the same millisecond, and 3 ms later the
  Pi requests its address from the router (192.168.0.1) while it loads from the pod. The stub's own `udhcpc` gets the
  router's address too.
- **Device key: the MAC.** The DHCP request has the MAC and, in option 97, `RPi4`, the board revision, the MAC's last four
  bytes and only the low 32 bits of the serial number (`ad0e968c`). The TFTP prefix the bootloader asks for first,
  `ad0e968c/start4.elf`, has the same 32 bits and comes after the pod has answered. The answer or silence has to be
  decided on the DHCP request, so the MAC is the key; the stub reports the full serial number (`10000000ad0e968c`).
- **Silent pod.** With the default `DHCP_TIMEOUT` (45 s) the Pi boots its SD card about 43 s later than without network
  boot; with 5000 and 500 about 1.5 s later. The stub still booted every time with those, as the router and the pod
  answer within 3 ms.
- **Pod down.** The same as a silent pod: the router's offer has no boot server, and the Pi falls back.
- **Stub.** TFTP of the whole stub takes about 5 s; the stub reports at 6.2 to 7.2 s of kernel uptime.
- **Pod permissions.** All five capabilities are needed: without `NET_RAW` or `NET_ADMIN` dnsmasq refuses to start,
  without `SETUID` and `SETGID` it cannot drop to its user, and the node's unprivileged ports start at 1024. RKE2's
  networking did not interfere with the `hostNetwork` pod, and the host firewall let the Pi reach UDP 67, 69 and TCP 8067.
  dnsmasq answered on `enp89s0` only, never on Wi-Fi.
- **Not tested:** the stub's `poweroff`, the pod going down during a TFTP transfer, and more than one Pi.

## Publishing

`netinstall.yml` builds the stub, the image and the chart on every pull request and pushes nothing. Only these runs
publish, after every job passed:

- a `vX.Y.Z` tag push, as version `X.Y.Z`;
- the scheduled run on the default branch, as `0.0.0-nightly.g<commit>`, once per commit.

They push `ghcr.io/nntin/pi-forge-netinstall:<version>`, then `oci://ghcr.io/nntin/charts/pi-forge-netinstall` with
that image pinned by digest, then move the chart's OCI tag `deploy`, which the cluster's Flux follows, to it.
