# Network install server (spike)

The first step of the Raspberry Pi 4 network install ([#30](https://github.com/NNTin/pi-forge/issues/30)):
the spike of [#54](https://github.com/NNTin/pi-forge/issues/54). A pod on the cluster node runs dnsmasq as proxyDHCP and
TFTP server with `hostNetwork`. A Pi 4 that boots from the network loads a stub installer over TFTP, reports to the pod
over HTTP and powers off. The stub writes nothing to any disk. Sub-issues #55 to #57 grow this into the real installer
and server.

**Not yet tested on a Raspberry Pi.** The image and chart are tested in CI and on the cluster: dnsmasq starts with only
the capabilities below and listens on the node. Whether a Pi 4 boots the stub, and how it behaves when the pod is silent
or down, is the hardware half of #54.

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
dhcp-host=dc:a6:32:00:00:01,set:pi-forge-stub
pxe-service=tag:pi-forge-stub,0,"Raspberry Pi Boot"
enable-tftp
tftp-root=/srv/tftp
```

- **No addresses, no DNS.** `proxy` mode only adds the boot server to the router's DHCP answers; `port=0` turns DNS off.
- **Only listed devices get an answer.** Until the device Secret exists (#56), the chart's `stub.macs` lists the MACs
  that get the stub. Its default is empty: nobody gets an answer, and every device boots from its own disk.
- **HTTP.** On the interface's address and `httpPort` (8067): `GET /healthz`, and `GET /stub-up?serial=…&mac=…`, which
  the stub sends and the pod logs as one JSON line (`"event": "stub-up"`).

## The chart

Values: `image`, `imagePullSecrets`, `interface` (required), `httpPort` (8067), `devicesSecret` (optional: the pod starts
without it), `cache.sizeLimit` (an `emptyDir`), `stub.macs`. The pod:

- runs with `hostNetwork`, one replica and `strategy: Recreate`;
- drops every capability and adds `NET_BIND_SERVICE`, `NET_RAW`, `NET_ADMIN`, `SETUID` and `SETGID`, with a read-only
  root file system and no privilege escalation;
- uses `emptyDir`, Secret and projected volumes only.

The install record, ConfigMap `<release>-installed`, has no `data` in the chart and the annotation
`helm.sh/resource-policy: keep`. The server's service account may get and update that ConfigMap and nothing else.

Deploy it from a working tree as `docs/pi-forge/deployment.md` in NNTin/lair.nntin.xyz describes: suspend the
HelmRelease first, use the release name `netinstall` and the namespace `pi-forge`.

## The stub installer

Built from the rpi4 image configuration of the flake, so it has the images' vendor kernel and firmware:
`start4.elf`, `fixup4.dat`, the `bcm2711-*.dtb` device trees, `config.txt`, `kernel8.img` (gzip), `initrd.img` and
`cmdline.txt`. The initramfs runs `stub-init.sh`: it waits for `eth0` (its driver is built into the kernel), gets an address with `udhcpc`, sends
`/stub-up` with the serial number from the device tree and the MAC of `eth0`, and powers off.

## Publishing

`netinstall.yml` builds the stub, the image and the chart on every pull request and pushes nothing. Only these runs
publish, after every job passed:

- a `vX.Y.Z` tag push, as version `X.Y.Z`;
- the scheduled run on the default branch, as `0.0.0-nightly.g<commit>`, once per commit.

They push `ghcr.io/nntin/pi-forge-netinstall:<version>`, then `oci://ghcr.io/nntin/charts/pi-forge-netinstall` with
that image pinned by digest, then move the chart's OCI tag `deploy`, which the cluster's Flux follows, to it.
