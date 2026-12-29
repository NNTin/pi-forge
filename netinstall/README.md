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
| `../os/nixos/netinstall/` | The stub installer: `nix build .#packages.aarch64-linux.netinstall-stub` in `os/nixos` |
| `../.github/workflows/netinstall.yml` | Builds and tests all three; publishes them from `v*` tags and the nightly only |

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
