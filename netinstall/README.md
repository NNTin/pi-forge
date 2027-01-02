# Network install

Network install puts a pi-forge release image and a device's settings onto a Raspberry Pi 4's SD card or USB drive over
the LAN, without Raspberry Pi Imager and without moving the card by hand
([#30](https://github.com/NNTin/pi-forge/issues/30)). A pod on a Kubernetes node runs dnsmasq as proxyDHCP and TFTP
server with `hostNetwork`, and an HTTP service. A Pi 4 that boots from the network and has a pending install loads [the
installer](#the-installer) over TFTP. The installer gets the device's settings and its release image from the pod,
writes them to the SD card or USB drive and reports back. Every other device gets no answer and boots its own disk.

An install is a fresh install: it wipes the disk and writes the image, with the same cloud-init files Imager writes. It
neither updates a running system nor keeps its data, so back up what the device keeps, such as `/var/lib/ao` on the AO
images, before you install it again.

**Tested** on one Raspberry Pi 4, onto its SD card: see [Tested hardware](#tested-hardware) and its
[known limitations](#known-limitations). Raspberry Pi 3 is not supported.

To set it up:

1. Check the [requirements](#requirements).
2. Set the Pi's [boot order](#the-boot-order) to network first.
3. Install [the chart](#the-chart) on a node of the Pi's LAN segment, and keep it [LAN only](#trust).
4. Add the device to [the device settings](#the-device-settings) and reboot it.

To see the Pis and roll out new images from a browser, add [the control page](control/README.md).

| Path | What it is |
| --- | --- |
| `server/` | The container image: Alpine with dnsmasq 2.91, Python with PyYAML, the server and the installer |
| `control/` | The [control page](control/README.md)'s image: Alpine with Python, the page and the server's modules it reads the objects with |
| `agent/` | [The agent](#the-agent) `pi-forge-agent`, in every image: Go, standard library only |
| `chart/` | The Helm chart `pi-forge-netinstall` |
| `devices.example.yaml` | The device settings of the Secret, with placeholders only: [The device settings](#the-device-settings) |
| `../os/nixos/netinstall/` | The installer ([#55](https://github.com/NNTin/pi-forge/issues/55)): `nix build .#packages.aarch64-linux.netinstall-installer` in `os/nixos` |
| `../.github/workflows/netinstall.yml` | Builds and tests all of them; publishes the image and the chart from `v*` tags and the default branch's nightly and dispatches only |

## Requirements

- **A Raspberry Pi 4 on wired Ethernet.** The bootloader boots from the network through the Ethernet port only, never
  over Wi-Fi.
- **The LAN segment shared with the cluster node.** The Pi asks for its boot server by DHCP broadcast, which no router
  forwards: the node that runs the pod must be wired to the same segment as the Pi. The chart's `nodeSelector` keeps the
  pod on that node.
- **The router keeping DHCP.** The pod hands out no addresses and serves no DNS. The router gives the Pi its address as
  before, and the pod adds only the boot server, for devices with a pending install. Change nothing on the router.
- **An SD card or a USB drive in the Pi:** the kind the device's `disk` names, exactly one of it, and at least as large as
  the image once extracted. The installer refuses, and writes nothing, otherwise.
- **The cluster:** a Kubernetes node that admits a `hostNetwork` pod with the capabilities [the chart](#the-chart) lists,
  Helm, and HTTPS from the node to GitHub. The pod downloads the images from GitHub releases; no image is hosted locally.

## Topology

```mermaid
flowchart LR
  GH[GitHub Releases: images, SHA256SUMS, Imager manifests]
  subgraph LAN [LAN segment]
    R[Router: DHCP addresses]
    subgraph POD [Kubernetes node: hostNetwork pod]
      D[dnsmasq: proxyDHCP + TFTP installer]
      H[HTTP: device settings, image cache, install record]
    end
    P[Pi 4: EEPROM network first, SD card or USB drive]
  end
  S[(Secret: device settings)] --> H
  C[(ConfigMap: installed tokens)] <--> H
  P -- DHCP --> R
  P -- proxyDHCP, TFTP --> D
  P -- settings, image, done --> H
  H -- download on first request --> GH
```

An install, from the Pi's reboot to its new system:

```mermaid
sequenceDiagram
  participant Pi as Pi 4
  participant R as Router
  participant D as Pod: dnsmasq
  participant H as Pod: HTTP
  participant GH as GitHub Releases
  Pi->>R: DHCP discover
  R-->>Pi: address
  D-->>Pi: boot server (only if an install is pending)
  Pi->>D: TFTP: firmware, kernel, initramfs
  Pi->>H: ask for this device's install
  H->>GH: download image, check SHA256SUMS (if not cached)
  H-->>Pi: image, cloud-init files, token
  Pi->>Pi: write disk, check extract_sha256, write cloud-init
  Pi->>H: done (token)
  H->>H: record token in ConfigMap
  Pi->>Pi: reboot: no answer from the pod, boots its local disk
```

## The boot order

Whether a Pi installs is decided by the pod's answer alone, so every Pi asks the network first. Its EEPROM holds the boot
order, which stays through every install:

```ini
BOOT_ORDER=0xf412
DHCP_TIMEOUT=10000
DHCP_REQ_TIMEOUT=500
```

`0xf412` is read from the right: network, then SD card, then USB drive, then start again. With no install pending the
pod stays silent and the Pi boots its SD card, or its USB drive when there is no bootable card; for `disk: usb`, leave no
bootable SD card in the Pi. The two timeouts make that fall back faster than the bootloader's defaults, with which the
Pi booted its card about 43 s later than without network boot ([measured](#measured-on-the-spare-pi-4)). With these
it boots its card about 6.5 s later: 1.5 s measured with `DHCP_TIMEOUT=5000`, plus the 5 s that 10000 adds.

Don't set `DHCP_TIMEOUT` lower. The bootloader resets the Ethernet PHY at every boot, and the time the link takes to
come up again counts against `DHCP_TIMEOUT`: 3.8 to 6.9 s on the tested Pi. With `DHCP_TIMEOUT=5000`, one reboot in
five ran out of time before the Pi sent its DHCP request, and the Pi booted its SD card even with an install pending
([missed network boots](#missed-network-boots)).

### Over SSH

On a Pi 4 that runs Raspberry Pi OS, such as pi-forge AO or pi-forge EMEET. The NixOS images don't include
`rpi-eeprom-config`; set the boot order before a Pi gets one. Save the current configuration, then edit a copy:

```sh
rpi-eeprom-config --out bootconf.backup.txt
cp bootconf.backup.txt bootconf.txt
nano bootconf.txt
```

In `bootconf.txt`, set the three lines above under `[all]`, replacing any `BOOT_ORDER`, `DHCP_TIMEOUT` or
`DHCP_REQ_TIMEOUT` already there. Apply it, and reboot so that the bootloader writes it to the EEPROM:

```sh
sudo rpi-eeprom-config --apply bootconf.txt
sudo reboot
```

After the reboot, `rpi-eeprom-config` prints the new configuration. Copy `bootconf.backup.txt` off the Pi: the next
install wipes its disk.

A Pi set to network first before [#83](https://github.com/NNTin/pi-forge/issues/83) has `DHCP_TIMEOUT=5000`. Set it to
10000 the same way, from Raspberry Pi OS.

`--apply` puts the configuration onto the newest bootloader release the OS's `rpi-eeprom` package holds, so it may also
update the bootloader. The tested Pi kept its bootloader 2025-12-08: its configuration went onto that release's image,
`firmware-2711/default/pieeprom-2025-12-08.bin` of [raspberrypi/rpi-eeprom](https://github.com/raspberrypi/rpi-eeprom),
which `rpi-eeprom-config` takes as an extra argument after the configuration file.

### On a blank Pi

A Pi 4 without an OS gets one first, to run the step above. Not tested on hardware:

1. **Bootloader.** In Raspberry Pi Imager, choose Raspberry Pi 4, then **Misc utility images**, **Bootloader (Pi 4
   family)** and **SD Card Boot**, and write it to a spare SD card. Boot the Pi from it and wait until the green LED
   blinks rapidly, or the screen shows PASS, then power the Pi off and remove the card. The Pi now has a current
   bootloader with Raspberry Pi's default configuration. Imager's **Network Boot** variant is not network first: it boots
   the SD card first.
2. **Network first.** Write a Raspberry Pi OS image, such as pi-forge AO, with Imager and SSH enabled, boot the Pi from
   it, and set the boot order [over SSH](#over-ssh).

### Restoring the previous boot order

Apply the saved configuration again, on a Pi that runs Raspberry Pi OS:

```sh
sudo rpi-eeprom-config --apply bootconf.backup.txt
sudo reboot
```

Without a saved configuration, Imager's **SD Card Boot** image of [step 1](#on-a-blank-pi) brings back Raspberry Pi's
default. Either way the Pi no longer asks the network first, so remove it from the device settings too. Not tested on
hardware.

## The chart

CI publishes the chart `pi-forge-netinstall` as `oci://ghcr.io/nntin/charts/pi-forge-netinstall`, with the server
image `ghcr.io/nntin/pi-forge-netinstall` and the [control page](#the-control-page)'s image
`ghcr.io/nntin/pi-forge-control` pinned by digest (see [Publishing](#publishing)).
The version is `X.Y.Z` for the tag `vX.Y.Z`, or `0.0.0-nightly.g<commit>` for a commit of the default branch; the
[package page](https://github.com/NNTin/pi-forge/pkgs/container/charts%2Fpi-forge-netinstall) lists them. Name the
version you install.

Write a values file for the node, here with placeholders:

```yaml
nodeSelector:
  kubernetes.io/hostname: node-1
interface: eth0
subnet: 192.168.1.0/24
devicesSecret: pi-forge-devices
```

Install it into a namespace of its own, whose Pod Security admission allows `hostNetwork` and added capabilities: the
`privileged` level. Then follow the pod's log:

```sh
kubectl create namespace pi-forge
kubectl label namespace pi-forge pod-security.kubernetes.io/enforce=privileged
helm install netinstall oci://ghcr.io/nntin/charts/pi-forge-netinstall --version VERSION \
  --namespace pi-forge --values values.yaml
kubectl -n pi-forge logs deploy/netinstall -f
```

The pod starts without the device Secret and answers nobody until it exists. Upgrade with `helm upgrade` and the same
arguments; every upgrade replaces the pod and empties the image cache, but keeps the install record.

| Value | Default | What it is |
| --- | --- | --- |
| `interface` | required | The node's wired LAN interface. dnsmasq and the HTTP service listen on it only: with `hostNetwork`, listening everywhere would also answer on Wi-Fi, VPN and pod interfaces. |
| `subnet` | the network of the interface's IPv4 address | The LAN, such as `192.168.1.0/24`. The server refuses to start when the interface is on another network, and the HTTP service answers clients of this network only. |
| `nodeSelector` | `{}`: any node | The node on the Pis' LAN segment. |
| `devicesSecret` | empty | The Secret with [the device settings](#the-device-settings). Optional: the server picks it up once it exists, and every change of it, without a restart. |
| `httpPort` | `8067` | The TCP port of the HTTP service on the interface's address. |
| `cache.sizeLimit` | `10Gi` | The image cache, an `emptyDir`. The server keeps the images within it; the four Pi 4 images of one release take about 4.2 GiB. |
| `image.repository`, `image.tag`, `image.digest`, `image.pullPolicy` | `ghcr.io/nntin/pi-forge-netinstall`, the chart's `appVersion`, empty, `IfNotPresent` | The server image. A published chart pins its digest, and the tag is then only informative. |
| `imagePullSecrets` | `[]` | Pull secrets of the image, such as `[{name: ghcr-read}]`. |
| `resources` | requests 10m CPU and 32Mi, limit 256Mi | The server container's resources. |
| `control.enabled` | `false` | The [control page](#the-control-page): its Deployment, Service, service account, Role and the rollouts Secret. |
| `control.publicHost` | required with the page | The page's public host name, such as `pi-forge.example.org`: every form it accepts has the `Origin` `https://<publicHost>`. |
| `control.group` | required with the page | The Authentik group the page requires; members of `authentik Admins` may always. |
| `control.port` | `8080` | The TCP port of the page and its Service; 1024 or above. |
| `control.image.*`, `control.resources` | `ghcr.io/nntin/pi-forge-control`, the chart's `appVersion`; requests 10m CPU and 32Mi, limit 128Mi | The page's image, pinned by digest in a published chart, and its resources. |

The pod:

- runs with `hostNetwork`, one replica and `strategy: Recreate`: two pods cannot hold the same ports;
- drops every capability and adds `NET_BIND_SERVICE`, `NET_RAW`, `NET_ADMIN`, `SETUID` and `SETGID`, with a read-only
  root file system and no privilege escalation. Each of the five is needed: without any one of them dnsmasq does not
  start (measured);
- has `fsGroup: 101` and mounts the Secret with mode `0440`, so that the server reads it as dnsmasq's user;
- uses `emptyDir`, Secret and projected volumes only.

The install record, ConfigMap `<release>-installed`, has no `data` in the chart and the annotation
`helm.sh/resource-policy: keep`: an upgrade never changes what the server recorded, and Helm keeps it on uninstall. The
[device view](#the-device-view), ConfigMap `<release>-devices-view`, has no `data` in the chart either, but no `keep`:
the server writes it again from the settings. The [agents](#the-device-api), ConfigMap `<release>-agents`, and the
approvals, ConfigMap `<release>-approvals`, have no `data` in the chart and `keep`: the server keeps the enrolled keys in
the one, the control page its decisions in the other. The server's service account may get and update the record, the
view and the agents, get the approvals and the Secret `<release>-rollouts` that the control page writes
([rollouts](#rollouts)), each by name, and nothing else. Without the control page the chart creates no rollouts Secret:
without it there are no rollouts. With the page it creates the Secret without `data` and with `keep`, like the record:
removing a rollout that is done would install its device again with its older settings.

**Objects the chart owns.** With `control.enabled` the chart owns the Secret `<release>-rollouts`, and it always owns
the ConfigMap `<release>-approvals`, like the record, the view and the agents. Helm refuses to install or upgrade
over an object of the same name that it didn't create: delete a hand-made one first, or let Helm adopt it with the
label `app.kubernetes.io/managed-by=Helm` and the annotations `meta.helm.sh/release-name=<release>` and
`meta.helm.sh/release-namespace=<namespace>`. Adopting keeps its data; deleting it removes its rollouts or decisions.

**NNTin's cluster.** [NNTin/lair.nntin.xyz](https://github.com/NNTin/lair.nntin.xyz) deploys the chart with Flux
([lair#31](https://github.com/NNTin/lair.nntin.xyz/issues/31)): the HelmRelease `netinstall` in namespace `pi-forge`
follows the chart's OCI tag `deploy`, which every publish moves. Its values, the host firewall and how to run a chart
from a working tree there (suspend the HelmRelease first) are in its
[`docs/pi-forge/deployment.md`](https://github.com/NNTin/lair.nntin.xyz/blob/develop/docs/pi-forge/deployment.md). The
device Secret comes from pi-forge: [`apply`](#the-device-settings) creates and updates it.

## The control page

The control page ([#88](https://github.com/NNTin/pi-forge/issues/88)) lists every Pi and starts
[rollouts](#rollouts) from the browser. It runs in its own pod when the chart's `control.enabled` is set, and is the
only part of pi-forge reachable from the internet: it reads no device secret and talks to no Pi. Devices use the LAN
[device API](#the-device-api). How to use it, provision and enroll devices, which Pis can get a rollout, the agent's
opt-in and the security model: [control/README.md](control/README.md).

## The device settings

The settings of every device are in one Kubernetes Secret ([#56](https://github.com/NNTin/pi-forge/issues/56)): its key
`devices.yaml`, which the chart's `devicesSecret` names. Real values never go into this repository or into an image;
[`devices.example.yaml`](devices.example.yaml) shows every field with placeholders. Keep the real file out of Git, with
mode 0600, such as `~/.config/pi-forge/devices.yaml`, and check it before you apply it (both need PyYAML, `apply` also
`kubectl`):

```sh
python3 shared/netinstall_devices.py check ~/.config/pi-forge/devices.yaml
python3 shared/netinstall_devices.py apply ~/.config/pi-forge/devices.yaml
```

`check` lists the devices, or names the device and the field of each problem. `apply` checks the file the same way,
refuses it unless it is a regular file of mode exactly 0600, and creates or updates the Secret `pi-forge-devices`, key
`devices.yaml`, in the namespace `pi-forge` with `kubectl apply --server-side`, which keeps no copy of the data in an
annotation. A client-side `kubectl apply` of before, such as lair's, left such a copy in
`kubectl.kubernetes.io/last-applied-configuration`, which server-side apply keeps: `apply` then removes that annotation
with `kubectl patch`, and leaves the Secret's other annotations alone. Without
`FILE` it applies `~/.config/pi-forge/devices.yaml`; `--kubeconfig` and `--context` go to `kubectl`. The Secret reaches
`kubectl` on its standard input, never on its command line. Neither command ever prints a password hash, a Wi-Fi network
or passphrase, an install token or a key, and `apply` doesn't show `kubectl`'s output, which may quote the object.
`shared/netinstall_devices.py` holds the schema; the server reads the Secret with it.

`defaults` holds what devices share, `devices` each device by its key, the MAC of its Ethernet port in lower case and
quoted ([#54](https://github.com/NNTin/pi-forge/issues/54)). A device's own value replaces the default as a whole, all of
`user`, `ssh`, `wifi` or `interfaces` included; `null` removes it. Unknown fields are refused. The settings besides
`image`, `channel`, `disk`, `agent` and `install_token` are the supported settings of Imager's registry,
`shared/imager_settings.py`, under their `devices_field`
([#113](https://github.com/NNTin/pi-forge/issues/113)); the checks are Imager's.

**Capabilities.** A setting that Imager offers only for some images, by their manifest's capabilities, applies only
where they allow it. `check` and `apply` take the capabilities that `shared/create-imager-manifest.py` declares for
each family (`OS_CAPABILITIES`) and for the Raspberry Pi 4 (`DEVICE_CAPABILITIES`): a family that declares
`user_required` needs `user.password_hash` for each of its devices, and the error says to add one, such as
`mkpasswd -m yescrypt` prints. Both families declare it since [#114](https://github.com/NNTin/pi-forge/issues/114), as
Imager does for images without a default login, so every device needs one. The server checks the same against the
release it installs ([#116](https://github.com/NNTin/pi-forge/issues/116)).

| Field | Value |
| --- | --- |
| `image` | `pi-forge-ao`, `pi-forge-emeet`, `pi-forge-nixos-ao-rpi4` or `pi-forge-nixos-emeet-rpi4`. The Raspberry Pi 3 images are refused. |
| `channel` | A `v*` release tag, `latest` (the newest `v*` release) or `nightly`. |
| `disk` | `sd` or `usb`. |
| `hostname` | Per device only. Lower-case letters, digits and hyphens, unique. |
| `user.name`, `user.password_hash` | The login user, and optionally a crypt(3) hash such as `mkpasswd -m yescrypt` prints. A plain `password` is refused. The hash is required for an image whose family declares `user_required` (below). |
| `ssh.enabled`, `ssh.password_authentication` | Optional. SSH is on unless `enabled` is `false`; password login is off unless `true`, and needs `user.password_hash`. |
| `ssh_authorized_keys` | Up to 16 SSH public keys. Required while SSH is on without password login; not written while SSH is off. |
| `passwordless_sudo` | `true` or `false` (the default). |
| `wifi.ssid`, `wifi.password`, `wifi.country` | Optional. Leave `password` out for an open network, or say `open: true`. |
| `wifi.hidden`, `wifi.wpa3_only` | Optional, `false` unless `true`. WPA3-only takes a passphrase of 8 to 128 printable ASCII characters and no 64-hex key, as Imager does. |
| `interfaces.i2c`, `.spi`, `.onewire`, `.usb_gadget` | Optional, `false` unless `true`. For Raspberry Pi OS images (`cloudinit-rpi`) only: a NixOS image with one of them on is refused. |
| `interfaces.serial` | Optional: `disabled` (the default), `default`, `console_and_hardware` or `hardware`, Raspberry Pi OS only. `console` needs a board with `serial_on_console_only`, which the Raspberry Pi 4 is not. |
| `timezone`, `keyboard` | Optional, as Imager offers them. |
| `agent.enabled` | `true` or `false` (the default): whether the install sets up the device's pi-forge agent ([#86](https://github.com/NNTin/pi-forge/issues/86)). |
| `install_token` | Per device only: changing it installs the device again. |

**The install token** also tells the server that an install report comes from the device's installer, and not from a
LAN peer that knows only the MAC ([#57](https://github.com/NNTin/pi-forge/issues/57#issuecomment-8201537714)): the token
has to be at least 22 characters of letters, digits and `. _ ~ -`, and differ between devices. Make one with
`python3 -c 'import secrets; print(secrets.token_urlsafe(16))'` and treat it as secret.

**Rendering.** `shared/imager_cloudinit.py` writes the `user-data` and `network-config` that Raspberry Pi Imager 2.1.0
writes for the same choices, for the image's `init_format`: `cloudinit-rpi` for Raspberry Pi OS and `cloudinit` for
NixOS, which reads them through NoCloud. It ports every setting `shared/imager_settings.py` supports
([#112](https://github.com/NNTin/pi-forge/issues/112)), all but Raspberry Pi Connect and secure boot signing. Imager
writes the same files for both formats unless it adds the `rpi:` section of the interfaces and the USB gadget, which
only `cloudinit-rpi` carries: for `cloudinit` the port refuses those settings instead of dropping them. It refuses too
what Imager would write otherwise or drop, with an error that names the setting and holds no value: SSH keys or password
login with SSH off, a Wi-Fi setting without a network, WPA3-only with a 64-hex key, and `user_required` without a user
name and a password hash. The device settings give every one of them
([#113](https://github.com/NNTin/pi-forge/issues/113)); the golden files in `shared/testdata/netinstall/expected/`,
rendered from `shared/testdata/netinstall/devices.yaml`, cover each, and the reference test compares them with Imager's
own generator. The Raspberry Pi OS boot test writes its files with the same code.

As Imager does, the installer appends the Wi-Fi country to the boot partition's `cmdline.txt` as
`cfg80211.ieee80211_regdom=CC`, a two-letter code in the case given, after trimming the file and without a newline; the
server sends what to append as `cmdline_append` (`imager_cloudinit.cmdline_append`). A boot partition without
`cmdline.txt` gets one that holds the parameter alone, as Imager writes it. The NixOS images take the country from
`network-config`, through `pi-forge-network`; whether their boot reads `cmdline.txt` is not tested. Unlike Imager, the
installer leaves `meta-data` as the image has it, and adds no `ds=nocloud;i=ID` to `cmdline.txt`: Imager adds a new
instance ID, which a freshly written image doesn't need.

**The reference test** ([#111](https://github.com/NNTin/pi-forge/issues/111)). Imager's own generator is the reference
for the port, so a port mistake can't hide in a hand-written golden file. On every pull request, the job "Compare
imager_cloudinit with Imager's generator" of `.github/workflows/images.yml`:

1. checks out [raspberrypi/rpi-imager](https://github.com/raspberrypi/rpi-imager) at the commit `shared/pins.json`
   pins (v2.1.0, `59702384`), after checking that the tag still names it;
2. builds the harness in `shared/imager-oracle/` with Qt 6 base and two build jobs. The harness is
   `src/customization_generator.cpp` with Imager's bundled sha256crypt and yescrypt, against QtCore alone; nothing else
   of Imager is built or run;
3. runs `shared/imager_reference.py`. It maps each case's settings to Imager's keys with
   `imager_settings.imager_customization`, has the harness write `user-data` (with the `#cloud-config` line Imager
   adds when it writes the card), `network-config` and what Imager appends to `cmdline.txt`, and fails with a diff
   unless `imager_cloudinit.files` and `imager_cloudinit.cmdline_append` write the same bytes.

   The cases are those of `shared/imager-oracle/cases.json`, each for `cloudinit-rpi` and `cloudinit` but those of the
   `rpi:` section, which run for `cloudinit-rpi` alone, and every device of `shared/testdata/netinstall/devices.yaml`,
   whose golden files in `expected/` must be the harness's output too. So must the golden files of the cases marked
   `golden`, in `shared/testdata/imager/expected/`: a Raspberry Pi OS device with every interface, and a NixOS device
   with SSH password login. The password goes in already hashed, so the output is the same on every run.

The harness also hashes the cases' passwords with Imager's `cryptPassword`. The test checks each hash against
`imager_settings.password_hashing` for its release date: yescrypt `$y$jB5$` (N = 2¹⁴, r = 8) with 16 salt characters from
2023-01-01 on, sha256-crypt `$5$` with 10 before. It also checks that the hash verifies with libxcrypt's `crypt` for the
password without its CR and LF.

To run it locally, with Qt 6 base (`qt6-base-dev`), cmake and a C++ compiler, from the repository's root, in a scratch
directory outside it:

```sh
commit=$(python3 shared/pins.py get rpi-imager.commit)
git init -q /tmp/rpi-imager
git -C /tmp/rpi-imager fetch -q --depth 1 https://github.com/raspberrypi/rpi-imager.git "$commit"
git -C /tmp/rpi-imager checkout -q FETCH_HEAD
cmake -S shared/imager-oracle -B /tmp/imager-oracle -DRPI_IMAGER_SOURCE_DIR=/tmp/rpi-imager
cmake --build /tmp/imager-oracle -j2
python3 shared/imager_reference.py /tmp/imager-oracle/imager-oracle
```

It needs PyYAML, as the unit tests do. A new case goes in `cases.json`: the settings are fields of
`imager_cloudinit.Settings`. `shared/test_imager_reference.py` checks the cases file, the comparison and the hash
checks without the harness.

NixOS images apply the hostname, the user, its keys and sudo choice, the Wi-Fi network, the time zone, the keyboard,
SSH on or off and SSH password login, the same as with Imager. `packages`, `apt` and the rest of `runcmd` are Raspberry
Pi OS's and stay ignored ([NixOS images](../README.md#nixos-images)).

### Installing a device

1. **Find the MAC** of the Pi's Ethernet port: `cat /sys/class/net/eth0/address` on a Pi that runs an OS, or the
   router's list of DHCP clients.
2. **Add the device** under `devices`, with its `hostname` and a new `install_token`, and check the file.
3. **Create or update the Secret** that `devicesSecret` names, `pi-forge-devices` in the namespace `pi-forge`:

   ```sh
   python3 shared/netinstall_devices.py apply ~/.config/pi-forge/devices.yaml
   ```
4. **Reboot the Pi** about a minute later: the kubelet updates the mounted Secret within about a minute, and the server
   reads it within 5 s after. A Pi that reboots before that gets no answer and boots its disk; reboot it again.

In the test, an install took 9 to 12 minutes from the reboot until SSH answered on the new system, most of it writing
the image while the pod downloaded it from GitHub ([installs](#installs)). The pod's log shows each step: `GET /install`
when the installer asks, then `POST /install/done`. The record `<release>-installed` then holds the token's hash under
the MAC, with `-` for `:`, and `"done": true`:

```sh
kubectl -n pi-forge get configmap netinstall-installed -o yaml
```

The installer then reboots the Pi, and the pod no longer answers it. When an install fails, the installer reports the
reason to the pod, which logs it, and shows it on the Pi's console without rebooting. After three failed attempts with
one token, the pod no longer answers the device until its token changes ([who gets an install](#who-gets-an-install)).

### Reinstalling

Set a new `install_token` for the device, update the Secret and reboot the Pi. Change `image`, `channel` or `disk` in
the same edit; without a new token, a change applies only from the device's next install. `channel: latest` installs the
release that is newest at the time of the install.

A reinstall wipes the disk and gives the device new SSH host keys: remove its old key on your computer with
`ssh-keygen -R HOSTNAME`. To install a device no more, remove it from the settings: a device that isn't listed gets no
answer.

## Trust

The LAN is trusted. The HTTP service serves each device's settings to any client of the LAN that asks with the device's
MAC, without authentication: the cloud-init files hold the user's password hash, the Wi-Fi passphrase, the SSH public
keys and the install token. A MAC is no secret, so every device on the LAN can read them. The install token protects
only the reports: without it, a LAN peer can't mark a device installed.

The service must never be reachable from outside the LAN:

- Don't give it a Service, an Ingress, a route, a port forward or a tunnel. The chart creates none.
- Allow UDP 67, 69 and 4011 and TCP `httpPort` on the node from the wired LAN only, with the node's firewall. The
  server answers other clients with `403` and dnsmasq listens on `interface` only, but neither replaces the firewall.
  On NNTin's cluster, lair's `tools/pi-forge/host-firewall.sh` does this.
- Give deploy access to trusted people only: a `hostNetwork` pod with `NET_ADMIN` can change the node's network.

Keep the device settings like any credential: the Secret, the file it comes from, and the install tokens. A password
hash is readable by the whole LAN, so leave `password_hash` out, and sign in with an SSH key, unless the account needs a
password. The images and the installer hold no secrets and no device identity; every install gets its own SSH host
keys at first boot.

The control page, the device API and the Kubernetes objects between them: [security
model](control/README.md#security-model).

## Tested hardware

Network install was tested on one Raspberry Pi 4 Model B Rev 1.1, bootloader 2025-12-08, wired to the LAN of the
cluster node, by an agent over SSH ([#54](https://github.com/NNTin/pi-forge/issues/54),
[#58](https://github.com/NNTin/pi-forge/issues/58)):

- the boot order set over SSH on Raspberry Pi OS ([measured](#measured-on-the-spare-pi-4));
- the published chart, deployed by Flux;
- all four Pi 4 images, `pi-forge-ao`, `pi-forge-emeet`, `pi-forge-nixos-ao-rpi4` and `pi-forge-nixos-emeet-rpi4`, from
  `nightly` and from `v0.3.1`, onto its SD card: hostname, user and SSH key, passwordless sudo, Wi-Fi settings and the
  image's service checked after each install ([End-to-end test](#end-to-end-test-on-the-spare-pi-4));
- reinstalling by a new token, and no reinstall after a pod restart or with the pod down
  ([reinstall rules](#reinstall-rules));
- network boot on every reboot with `DHCP_TIMEOUT=10000`, 45 of 45, where 5000 missed one in five
  ([missed network boots](#missed-network-boots)).

Not tested on hardware: `disk: usb`, the [blank Pi](#on-a-blank-pi) and [restoring](#restoring-the-previous-boot-order)
the boot order, the `latest` channel, more than one Pi, and the rest that [the end-to-end test](#reinstall-rules)
lists. Only the Pi 4 is supported: Raspberry Pi 3 needs a one-time OTP setting or a `bootcode.bin` SD card to boot from
the network, and the device settings refuse its images.

### Known limitations

- **A reinstall is no secure erase.** The installer writes only the image's bytes; whoever reads the raw disk may still
  find old data past them ([the installer](#the-installer)).

## The server

`server/pi_forge_netinstall.py serve` runs as root only to start dnsmasq, then as dnsmasq's user (100, group 101). At
start it reads the IPv4 address of the interface given by the chart's `interface` value (and refuses to start when that
is not on the chart's `subnet`, if set), copies the installer to the TFTP root, writes its `cmdline.txt` with
`pi_forge.server=ADDRESS:PORT`, and starts dnsmasq with this configuration (here for an interface with 192.168.1.23/24):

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
dhcp-hostsfile=/run/pi-forge/install-hosts
dhcp-ignore=tag:!pi-forge-install
pxe-service=tag:pi-forge-install,0,"Raspberry Pi Boot"
enable-tftp
tftp-root=/srv/tftp
```

- **No addresses, no DNS.** `proxy` mode only adds the boot server to the router's DHCP answers; `port=0` turns DNS off.
- **Only devices with a pending install get an answer.** `install-hosts` lists them as `MAC,set:pi-forge-install`;
  `dhcp-ignore` keeps proxy mode from answering every other PXE client with an offer without a boot service. The server
  rewrites the file whenever that set changes and sends dnsmasq SIGHUP. It starts empty, and stays empty until the server
  has read the install record: without the record it can't tell an installed device from a new one.
- **Users.** dnsmasq drops to its user `dnsmasq` after binding. The server follows once dnsmasq started, with no
  capability left, so that it may signal dnsmasq: the pod may not add `KILL`. The chart's `fsGroup` is that user's group,
  so the server can still read the device Secret and the service account token (measured on the cluster: the kubelet
  makes them `0440` and `0640`, group 101).

The modules of `server/`: `dnsmasq_config.py` (the configuration and `install-hosts`), `install_state.py` (tokens,
record, attempts), `devices_view.py` (the [device view](#the-device-view)), `kube_api.py` (the ConfigMaps through the
Kubernetes API), `releases.py` (channels), `image_cache.py`
(the cache) and `http_service.py`. `fake_services.py` fakes GitHub and the Kubernetes API for the tests and is not in the
image. The device settings' schema and the cloud-init rendering are `shared/netinstall_devices.py` and
`shared/imager_cloudinit.py`, which the image build copies from `shared/`:
`docker build --build-context shared=shared netinstall/server`.

### Who gets an install

A device has a **pending install** when its `install_token` in the [device settings](#the-device-settings) differs from
the token its install record holds as done. Changing the token installs the device again.

- **The install record** is the ConfigMap `<release>-installed`. Each device has one entry under its MAC, with `-` for
  `:` as ConfigMap keys need: `{"token_sha256": "…", "attempts": 1, "done": true, "install": {…}}`. It holds the token's
  SHA-256, never the token: the ConfigMap is no Secret. The server reads it at start and writes it through the API, so a
  pod restart never installs a device again. An entry the server can't read blocks its device until someone fixes or
  removes it; the server reads the record again every 30 s, so an edit takes effect without a restart. An entry may also
  hold `refused`: why the server last refused the install of the device's settings with this token, as
  [the release check](#the-http-service) found; the next install handed out, or "done", clears it. Entries
  without it, from older servers, stay valid. A server rolled back to before
  [#116](https://github.com/NNTin/pi-forge/issues/116) reads an entry with `refused` as invalid until it is edited, as
  with earlier optional fields.
- **What was installed.** `install` describes the last attempt, written when it starts, and once "done" what the device
  runs ([#87](https://github.com/NNTin/pi-forge/issues/87)):

  ```json
  {"image": "pi-forge-nixos-ao-rpi4", "channel": "latest", "release": "v0.3.1", "commit": "…",
   "image_sha256": "…", "disk": "sd", "finished": "2026-12-30T10:38:00Z"}
  ```

  `channel` is the one the settings asked for and `release` the tag it resolved to, `nightly` for the nightly.
  `commit` is the release's commit: the nightly's target, or the commit of a `v*` tag; it is `null` when GitHub
  doesn't tell. A lookup that failed is not kept for 5 minutes: an install of that release tries it again, at most
  once a minute, while other installs carry on without waiting for GitHub. `image_sha256` is the `.img.xz`'s SHA-256 from `SHA256SUMS`, `finished` the server's time (UTC) of
  the "done" report, `null` until then. Entries without `install`, from older servers, keep working; "done" for such an
  attempt stores only `finished`.
- **Attempts.** An attempt is an install the server handed out (`GET /install`). It ends with "done", or it failed: the
  installer reported the failure, or it never reported and the device asked again. After **three** attempts with the
  same token that didn't end in "done", the device gets no answer until its token changes. The record holds the attempts
  too, so a restart gives a failing device no new ones. An attempt that the record can't store is not handed out.
- **Reports need the token.** "done" and "failed" change nothing, and get `403`, unless they carry the device's current
  `install_token`: a LAN peer that knows only the MAC can't mark a device installed
  ([#57](https://github.com/NNTin/pi-forge/issues/57#issuecomment-8201537714)). A report with an old token, from an
  install that started before the token changed, is refused the same way.
- **Settings changes.** The server reads the Secret's `devices.yaml` again every 5 s when it changed, as the kubelet
  updates the mounted Secret within about a minute; no restart is needed. A missing or invalid Secret means no devices:
  nobody gets an answer until it is valid. The log names each problem's device and field, never a value.

### The device view

The control page ([#86](https://github.com/NNTin/pi-forge/issues/86)) shows the device settings from the ConfigMap
`<release>-devices-view`, never from the device Secret: the page is the only part reachable from the internet, and the
Secret holds password hashes, Wi-Fi passphrases, SSH keys and install tokens. The server rewrites the view whenever the
settings change, within 5 s of the kubelet's update, and tries again every 5 s while it can't. With every read of the
record, every 30 s, it also compares the view with the ConfigMap and writes it again if someone else changed or cleared
it. It has one key for the
settings and one per device, under its MAC with `-` for `:`:

```text
settings           {"devices": 2, "state": "valid"}
dc-a6-32-00-00-01  {"agent": false, "channel": "latest", "disk": "sd", "hostname": "pi-forge-example-1",
                    "image": "pi-forge-nixos-ao-rpi4", "valid": true,
                    "timezone": "Europe/Berlin", "keyboard": "de", "user": {"name": "pi-forge"},
                    "passwordless_sudo": true, "ssh": {"enabled": true, "password_authentication": false},
                    "wifi": {"ssid": "Example network", "open": false, "country": "DE", "hidden": false,
                             "wpa3_only": false},
                    "interfaces": {"i2c": false, "spi": false, "onewire": false, "serial": "disabled",
                                   "usb_gadget": false},
                    "password_set": false, "wifi_passphrase_set": true,
                    "ssh_key_fingerprints": ["SHA256:kmYcvdi2GkPeWxB6XLjrZB8JHsy2Hm8luHMFp9GMvqk"]}
```

`state` is `missing` (no Secret), `invalid` or `valid`: the server installs devices only while it is `valid`. A device's
`valid` tells whether its own settings are: a device with a broken field, a broken default, or a host name or token
that another device has too is not. A field that is missing or not valid is `null`, and so is `wifi` for a device
without Wi-Fi.

Besides these, the view holds the settings for the page to pre-fill
([#113](https://github.com/NNTin/pi-forge/issues/113)): every setting that the registry, `shared/imager_settings.py`,
marks as shown, under its `devices.yaml` field. Of the others it holds only a fact: whether a password hash and a Wi-Fi
passphrase are set (`password_set`, `wifi_passphrase_set`), and the SSH keys by their SHA-256 fingerprints
(`ssh_key_fingerprints`, as `ssh-keygen -l` prints them, without the comment). It never holds an install token or its
hash, a password hash, a Wi-Fi passphrase or an SSH key. **It shows the Wi-Fi network's name (SSID)**: this reverses
that part of [#104](https://github.com/NNTin/pi-forge/issues/104), which kept it out of the view, so that the page can
pre-fill it (pi-forge#109).

### Rollouts

The control page rolls out an image by writing the Secret `<release>-rollouts`, never the device Secret. It has one key
per device, its MAC with `-` for `:`, holding JSON:

```json
{"image": "pi-forge-emeet", "channel": "nightly", "install_token": "…",
 "wifi": {"ssid": "…", "password": "…", "country": "DE"},
 "hostname": "pi-forge-new", "ssh": {"enabled": false}, "interfaces": {"i2c": true, "serial": null}}
```

`image`, `channel` and `install_token` are required. Every supported setting of the registry is optional, under its
field in `devices.yaml` (`ROLLOUT_OPTIONAL_FIELDS`: `hostname`, `timezone`, `keyboard`, `user.name`,
`user.password_hash`, `passwordless_sudo`, `ssh.enabled`, `ssh.password_authentication`, `ssh_authorized_keys`, the
`wifi` fields and the `interfaces`; [#104](https://github.com/NNTin/pi-forge/issues/104),
[#113](https://github.com/NNTin/pi-forge/issues/113)), each by itself:

- left out, the device keeps the value of its settings;
- a value sets it;
- `false`, `disabled` or `null` turns it off: `"wifi": null` (or `wifi.ssid` null) is no Wi-Fi, `"ssh": null` or
  `ssh.enabled` false is SSH off, an interface `false` or `null` is off, `passwordless_sudo` `null` is off, and `null`
  removes a value such as `timezone` or `user.password_hash`.

The control page's rollout form ([#117](https://github.com/NNTin/pi-forge/issues/117)) writes exactly these fields, and
only those you change: it offers the settings of the image's manifest entry in the channel's release, through the same
gating function as the release check below ([the rollout form](control/README.md#the-rollout-form)). A login password typed
on the page is stored as `user.password_hash` only, hashed as Imager does for the release
([#118](https://github.com/NNTin/pi-forge/issues/118), [the login password](control/README.md#the-login-password)).

A rollout's `wifi.ssid` keeps the device's passphrase, `hidden` and `wpa3_only` only for the device's own network:
another network gets them only from the rollout. A network without a passphrase is open, as in the settings, and
`wifi.open: true` says so explicitly. The rollouts of before, with `image`, `channel`,
`install_token` and `wifi` only, stay valid and mean what they meant, but for an open network on the device's own SSID,
which now keeps its passphrase. A value may hold up to 16 SSH keys: `MAX_VALUE` is 20 KiB, and a larger rollout is
`invalid`.

The server reads it through the Kubernetes API every 5 s, as it reads the record, so a rollout arms within seconds; a
missing Secret is no rollouts. Until it has read the record and the rollouts once, the server answers nobody: without
the rollouts, a device that a rollout installed would look pending with its older settings. When a read fails, the
rollouts read last stay in use.

- **Merge.** For a device of the device settings, the rollout's `image`, `channel` and `install_token`, and each
  setting it gives, replace the settings' values. Every other field, `disk` and `agent` included, comes from the device
  settings only. A rollout for any other MAC is ignored and logged. The merged settings must pass the
  [device settings' checks](#the-device-settings), a Pi 4 image, a channel, a host name that no other device's
  settings or rollout has, and a token that no other device's settings or rollout has, nor the device's own settings:
  their install would count as the rollout's. A rollout that fails them is `invalid`, with its errors in the record, and the device gets no answer until
  the rollout is fixed or removed: neither its rollout's nor its older settings. The errors say what is wrong without
  the value, and name no unknown field, so a token put into the wrong field never reaches the record or the log.
- **Superseded.** When the server first applies a rollout, it records the SHA-256 of the device settings'
  `install_token`. Once the settings have another token, they win: the rollout is ignored and marked `superseded`, and
  stays so until the page replaces or removes it.
- **After "done"** the rollout stays applied. Removing it would make the settings' older token pending again and install
  the device with its old settings: removing a rollout always returns the device to its settings, so the page removes
  only rollouts that haven't started installing.
- **One rollout from the next** is told apart by its token, as in the device settings: a new `image` or `channel` with
  the same token applies only from the device's next install.
- **State**, in the record under `<mac>.rollout`, next to the device's entry:
  `{"token_sha256": "…", "secret_token_sha256": "…", "state": "armed", "errors": []}`. `state` is `armed` (the server
  answers the device's network boot), `installing` (`GET /install` handed out its install), `done`, `failed` (every
  attempt failed, or the last one never reported: within 2 hours, or before the server restarted), `superseded` or
  `invalid`. A rollout arms, new or from `invalid`, only once **the release check** below allows its merged settings
  for the release its channel resolves to; settings it doesn't allow make it `invalid`, with the errors, so the agent
  is never told to reboot for an install that can't happen. While the server can't reach the release (GitHub down or
  rate-limited), the rollout stays as it is: a new one has no state yet (the page shows it as *requested*), and the
  server tries again after a minute, logging `rollout-waiting` once per reason. An `armed` rollout isn't checked again
  until its install, nor is one an older server armed. A failure report with attempts left arms it again; a late "done" makes a failed rollout done. `token_sha256` is the
  SHA-256 of the rollout's token; the record never holds a token. Older servers skip these keys.

### The HTTP service

On the interface's address and `httpPort` (8067), for clients of the LAN only: any other address gets `403`, besides
the host firewall's own rule (NNTin/lair.nntin.xyz#31). There is no Service, Ingress or route.

| Request | Answer |
| --- | --- |
| `GET /healthz` | `200` while dnsmasq runs; not logged |
| `GET /install?mac=…&serial=…` | The device's install, see [the pod's HTTP interface](#the-pods-http-interface) |
| `GET /images/SHA256/NAME.img.xz?mac=…` | The image of an install, from the cache |
| `POST /install/done`, `POST /install/failed` | The installer's reports |
| `GET /agent/challenge`, `POST /agent/enroll`, `POST /agent/report`, `GET /agent/commands`, `POST /agent/commands` | [The device API](#the-device-api) of the agents |

**Channels.** `channel` is a `v*` tag, `nightly`, or `latest`: the newest published `v*` release by `published_at`,
as the website chooses its release. The pi-forge releases are prereleases, so GitHub's own latest release doesn't apply.
The server reads a channel's release from the GitHub API without credentials and keeps it for 5 minutes. From the
release it takes the image's `.img.xz` asset, its SHA-256 from `SHA256SUMS`, and `extract_sha256` and `extract_size`
from the Imager manifest that lists it; the manifests are checked against `SHA256SUMS` too. A release without the image
(such as v0.2.0 and older for the current image names) is no install: `404` with the reason. GitHub unreachable is `503`,
which the installer tries again, and costs no attempt.

**The release check** ([#116](https://github.com/NNTin/pi-forge/issues/116)). A channel such as `nightly` can change
between the control page and the install, so the server checks a device's merged settings against the release it
resolved (`netinstall_devices.release_problems`), through the registry's gating function (`imager_settings.offer`):
the manifest entry's `init_format`, OS `capabilities` and `release_date`, and the device capabilities of the
Raspberry Pi 4's entry (tag `pi4-64bit`) in the manifest's `imager.devices`.

- Every setting the settings set must be offered, and so must the chosen serial mode.
- With `user_required`, the settings need a user name and a `password_hash`.
- A yescrypt hash (`$y$`, `$gy$`) needs a `release_date` of 2023-01-01 or later, as Imager's `osUsesYescrypt` picks the
  hash: an earlier or missing date gets sha256-crypt (`$5$`) from Imager.
- A manifest without capabilities, as of the releases before [#114](https://github.com/NNTin/pi-forge/issues/114),
  offers the settings that need none and refuses the rest. An unknown capability is kept, offers nothing, and is logged
  once per release as `capability-unknown`. Capabilities that aren't a list of names, or a `release_date` that isn't
  text, make the image one the server can't check, which is no install.

It runs when a rollout arms, and again when `GET /install` hands out an install, after the release is resolved. A
failure there is `404` with the errors: the Pi boots its own disk and keeps its system, no attempt is counted, the
rollout that applies becomes `invalid`, settings without a rollout keep the errors in their record entry
(`refused`) for the page, and `install-refused` is logged with them. The errors name the field and the release,
never a value.

**The image cache** is an `emptyDir` (`cache.sizeLimit`):

- The first request for an image, `GET /install`, starts its download from the release. Every later request shares
  that one download, while it runs and after.
- The download is checked against `SHA256SUMS` while it arrives, and becomes the cached file only when size and hash
  match. Readers get the bytes as they arrive, except the last one, which comes only after the check: the installer
  gives up after a minute without data, which a whole download would exceed, and a download that doesn't match ends
  every transfer short, so no installer gets a complete image that wasn't checked. It also checks `extract_sha256` of
  what it wrote.
- An image stays cached while a device that was handed it has not finished: its install is pending, or its last
  attempt still runs. The others are dropped once nobody reads them: an install done, a last attempt that reported its
  failure, a new token, a new nightly, a channel that moved on.
- The cache never holds more than `cache.sizeLimit`, past which the kubelet would evict the pod: an install whose image
  doesn't fit gets `507`. A new pod, or a restarted container, starts with an empty cache.

**Logs.** One JSON line per request (`"event": "request"`) with the method, path, client, status and the device key,
and what the request did: the release and attempt of an install, the bytes of an image, whether "done" was recorded, the
reason of a failure. The server never logs a token, an enrollment proof, a password hash, a Wi-Fi network or
passphrase, or a key, and neither do its errors; the cloud-init files go to the installer only.

### The device API

The pi-forge agent ([#89](https://github.com/NNTin/pi-forge/issues/89)) on an installed device talks to the server
under `/agent/`, on the same address and port, for clients of the LAN only, like the rest of the HTTP service. Every
request but the challenge is signed with the device's ed25519 key:

- `X-Pi-Forge-Key`: the 32 bytes of the public key, in base64. The server knows a key by its fingerprint, the SHA-256
  of these bytes in hex.
- `X-Pi-Forge-Challenge`: a challenge from `GET /agent/challenge`, `{"challenge": "…", "expires_in": 60}`. It is valid
  for 60 s by the server's clock, never the device's (a Pi has no real-time clock, and without internet access no
  NTP), and for one request: a replayed, unknown or expired challenge gets `401`, and so does a wrong signature.
- `X-Pi-Forge-Signature`: the 64 bytes of the signature, in base64, over

  ```text
  pi-forge-agent-v1\n<METHOD>\n<PATH>\n<SHA-256 of the body in hex>\n<CHALLENGE>
  ```

  With openssl: `openssl pkeyutl -sign -rawin -inkey key.pem -in message | base64 -w0`.

| Request | Body | Answer |
| --- | --- | --- |
| `GET /agent/challenge` | none | `200`, a challenge |
| `POST /agent/enroll` | `{"public_key": "…", "macs": ["dc:a6:32:…"], "hostname": "…", "proof": "…"}`, `proof` optional, at most 4 KiB | `200` `{"status": "approved"}` or `{"status": "pending"}`; `403` `{"status": "rejected"}`; `409` when an enrolled key names other MACs; `429` when 20 keys are pending, or too many enrollments without a proof come at once: new keys, and changes of pending keys (a burst of 5, then one per 10 s) |
| `POST /agent/report` | Any of `image` and each of `links` (objects of up to 16 short values), `model`, `boot_order`, `uptime` (seconds) and `agent_version`, at most 8 KiB | `204`; `429` for more than one report per 10 s |
| `GET /agent/commands` | none | `200` `{"commands": [{"id": "…", "command": "reboot-for-install"}]}`, or no commands |
| `POST /agent/commands` | `{"id": "…", "result": "accepted"}`, or `"refused"` with a `reason`, at most 1 KiB | `204`; `409` when the id is not the command of the device's rollout |

POST bodies are JSON (`Content-Type: application/json`) with a `Content-Length`, unknown fields are refused, and the
answers are JSON and unsigned. Nothing secret goes either way but the proof, which the server never stores or logs.
`503` while the server has not read the agents and the approvals, or can't write the agents.

- **Approval.** An unknown, pending or rejected key may only enroll; report and commands need an approved key (`403`).
  The control page approves and rejects keys in the ConfigMap `<release>-approvals`, `{fingerprint: "approved"}` or
  `"rejected"`, which the server reads every 5 s. A rejection always wins: the server drops the key from the agents and
  refuses it from then on. A key is also approved by a valid enrollment proof. The MACs of a key, which choose its
  device, are those of its first enrollment: the control page approves them, so a key never names other MACs later.
- **Enrollment proof.** When a device's settings enable the agent (`agent.enabled`), its `GET /install` adds a
  `write_files` entry to the user-data, which cloud-init writes on the first boot, NixOS images included:
  `/var/lib/pi-forge-agent/enrollment.json`, mode `0600`, with `{"enrollment_proof": "…", "server": "ADDRESS:PORT"}`.
  The proof is new for every install, 256 random bits, and the record keeps its SHA-256 only, with the device's entry.
  An enroll with it approves the key for that device, once: the record forgets the hash then, and a new install hands
  out a new proof. When the server can't store the key after that, it puts the hash back, so the agent's next try is
  approved by it, but only while the device's entry is still that of the same attempt: after a newer attempt, with or
  without the agent, a new token or a report, the proof stays used. With the agent off, the user-data is exactly Imager's.
- **The agents**, ConfigMap `<release>-agents`, which only the server writes: one key per fingerprint,
  `{"public_key": "…", "macs": […], "hostname": "…", "enrolled": "…", "proof_device": "dc:a6:32:…" or null, "report":
  {…} or null, "reported": "…" or null}`, with the server's times. A key's device is that of its proof, or else the one
  device of the device settings among its MACs.
- **Commands.** The only command is "reboot for install", for an approved key whose device has an `armed`
  [rollout](#rollouts); its id is the SHA-256 of the rollout's token. The agent's answer goes into the rollout's state
  in the record, `"agent": {"result": "accepted", "reason": null, "time": "…"}`, and a refusal with its reason.
- **What the control page reads of a report.** `image`: `name`, `release` (a `v*` tag or `nightly`) and `commit`;
  `model`, the board as `/proc/device-tree/model` names it, such as `Raspberry Pi 4 Model B Rev 1.1`; `links`, each with
  `kind` (`wired` or `wifi`) and `up` (`true` or `false`), and no network name; `boot_order`, the EEPROM's
  `BOOT_ORDER` such as `0xf412`. Network first is a lowest digit of 2. The page ignores everything else in a report.
  Only a `model` of `Raspberry Pi 4 …` makes a device a Pi 4: without `model` the board is unknown, and the page
  offers the device no rollout.
- **Logs.** One line per request, with the key's fingerprint and status, the MACs and host name of an enrollment,
  whether it carried a valid proof, and the device and result of a command; never the proof.

## The agent

`pi-forge-agent` ([#89](https://github.com/NNTin/pi-forge/issues/89), `agent/`) is in every image, Raspberry Pi OS and
NixOS, Pi 3 and Pi 4: a static Go program with the standard library only, which reports the Pi to the server's
[device API](#the-device-api) and carries out its [rollouts](#rollouts). It is **off until you enable it**: the image
enables only `pi-forge-agent.path`, which starts `pi-forge-agent.service` once `/var/lib/pi-forge-agent/agent.json` or
`enrollment.json` is there. Until then nothing runs, nothing is sent, and the image holds no state of it. It opens no
listener, talks to the one server it is given on the LAN, and needs neither internet access nor a set clock: the
server's challenges, not times, make each request fresh.

Enable it in one of two ways:

- **With a network install**: `agent: {enabled: true}` in the [device settings](#the-device-settings). The install's
  cloud-init writes `enrollment.json` with a one-time proof; the agent enrolls with it, which approves its key, and
  deletes the file.
- **By hand**, on a Pi flashed with Imager, or one installed without the agent:

  ```sh
  sudo pi-forge-agent enroll http://<server>:8067
  ```

  It prints the key's fingerprint and its status. On the control page, check that the pending key has that
  fingerprint, then approve it. `--new-key` makes a new key, such as after a rejection or for other MACs.
  `sudo pi-forge-agent status` shows the configuration, the fingerprint and a rollout in progress.

What it does once enabled:

- **Its key** is ed25519, made on the device at the first enroll, `/var/lib/pi-forge-agent/key.pem`, root's alone
  (`0600`, in a `0700` directory). The MACs of its first enrollment never change for that key. They are the hardware's
  own addresses: when `addr_assign_type` says that the address in use was set or is random, as NetworkManager sets
  Wi-Fi's while it scans on NixOS, the agent takes the interface's permanent address (`ETHTOOL_GPERMADDR`, the
  `permaddr` of `ip link`), and without one leaves that link's MAC out.
- **Reports** at boot and then every 5 minutes: the image identity `/etc/pi-forge/image.json`, `model` exactly as
  `/proc/device-tree/model` has it, the links (each wired and Wi-Fi interface, whether it is up and its IPv4 address,
  never a network name), the Pi 4's EEPROM `BOOT_ORDER` from `vcgencmd bootloader_config`, the uptime and the agent's
  version. What it can't read, such as the model of a machine without a device tree, it leaves out.
- **Commands**: it polls every 30 seconds and carries out only "reboot for install". It reboots only on wired Ethernet
  (a link up with an address) and with a boot order that starts with network boot (lowest digit 2, such as `0xf412`);
  otherwise it refuses and says why, but only once that reason has held for 2 minutes. At boot, links come up one by one,
  so a Pi with Wi-Fi and Ethernet is briefly on Wi-Fi only: until a reason holds, the rollout stays armed. It records
  the reboot in `rollout.json` before it answers "accepted", and reboots only once the server has that answer; a reboot
  it can't record it refuses. If the Pi comes up on the same system while the rollout is still armed, it reboots again,
  at most twice, then reports that the network boot failed.
- **When the server is unreachable** it backs off, from 10 seconds to 10 minutes, and logs a failure once until the
  server answers again. It never holds up the boot: nothing waits for its service.

### Tests of the agent

- `agent/*_test.go`, run by Raspberry Pi OS / Check and by the NixOS package's build: every rule above, against fakes of
  the device, the clock and the server; the signature against the server's own (`agent/testdata/signature.json`,
  checked against `server/agents.py` by `agent/test_signature.py`); the device files on a fake root.
- The agent against the server's own HTTP service and device API with fakes behind them
  (`server/fake_device_api.py`), in Raspberry Pi OS / Check: enrolled by hand and approved, with a proof, a used
  proof, a rollout accepted and one refused.
- `checks.x86_64-linux.pi-forge-agent-vm`, in NixOS / Check: VMs with the agent's module and that device API. After
  boot the agent is off and sends nothing; enabled with a proof as cloud-init writes it, and by hand with `enroll`, it
  reports; a rollout is refused for want of a boot order; a stopped server is logged once.
- The Raspberry Pi OS boot test (`../os/raspios/boot-test.py`, the image workflow only): the image's agent is off
  after the first boot in QEMU's emulated Pi 3, then `sudo pi-forge-agent enroll` against that device API, and its
  report has the guest's model, identity and wired link. Both `verify-image.sh` check the static ARM64 program, that it
  is off, its units and that the image has no state of it.

**On a Pi.** Tested on the spare Pi 4 with the control page: see
[Control page test on the spare Pi 4](#control-page-test-on-the-spare-pi-4).

## The installer

The installer ([#55](https://github.com/NNTin/pi-forge/issues/55)) writes a pi-forge release image and its cloud-init
files to a Pi 4's SD card or USB drive. It has the Pi 4 boot files of `boot-files.nix` with its own initramfs
(`installer-initrd.nix`): `installer-init.sh` as `/init`, static busybox, the static Go program `pi-forge-install`
(`pi-forge-install/`, standard library only) and the kernel modules the kernel doesn't have built in (`mmc_block`,
`nls_cp437`, `nls_iso8859-1` for the rpi4 kernel). It is no release asset: the server image serves it over TFTP.

It holds no secrets and no device identity. It gets the device's settings from the pod over the LAN at install time,
keeps them in RAM only, and prints none of their values: the cloud-init files hold the password hash and the Wi-Fi
passphrase.

What it does:

1. **Address.** `/init` loads the modules, waits for `eth0` and gets an address with `udhcpc`.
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
   image's own files stay unless the settings replace them. For a Wi-Fi country it then appends
   `cfg80211.ieee80211_regdom=CC` to `cmdline.txt`, as Imager does ([rendering](#the-device-settings)).
6. **Done.** It reports the token to the pod as done, then reboots. The pod no longer answers the device, so it boots its
   new disk.

**Failures.** The installer reports every failure to the pod with its reason, then stays up and repeats the reason on
the console (serial and HDMI) every minute. It never reboots after a failure, so a broken install can't loop. If the pod
can't record "done", the installer treats that as a failure too: rebooting would install the device again.

### The pod's HTTP interface

The installer talks only to the server on its kernel command line (`pi_forge.server=ADDRESS:PORT`) and fetches nothing
from anywhere else. It follows a redirect only to that same server, and fails on any other. The server serves:

- `GET /install?mac=dc:a6:32:04:aa:0e&serial=10000000ad0e968c`: the device's install, as JSON. `serial` is for the log;
  the MAC is the key. A device without a pending install gets `404` and a line of text, which becomes the reason: not in
  the settings, installed with its token, three failed attempts, or settings that the release doesn't allow
  ([the release check](#the-http-service)). A `5xx` answer is tried again, 5 times, 3 s apart:
  `503` while the server can't reach GitHub or the install record, `507` when the image doesn't fit the cache.

  ```json
  {
    "token": "Xq3dV0yJmB7nT2sKpLw9aA",
    "image": {
      "url": "/images/<SHA-256 of the .img.xz>/pi-forge-nixos-ao-rpi4.img.xz?mac=dc:a6:32:04:aa:0e",
      "extract_sha256": "<64 lower-case hex digits, from the Imager manifest>",
      "extract_size": 4294967296
    },
    "disk": "usb",
    "cloud_init": {
      "user-data": "#cloud-config\n...",
      "network-config": "network:\n  version: 2\n..."
    },
    "cmdline_append": " cfg80211.ieee80211_regdom=DE"
  }
  ```

  - `token`: 1 to 128 printable ASCII characters without spaces. The device Secret's `install_token`, which
    [the device settings](#the-device-settings) hold to at least 22 characters.
  - `image.url`: an `http` URL on the server itself, or a path on it. The image is `.img.xz`.
  - `disk`: `sd` or `usb`.
  - `cloud_init`: file name to contents, rendered by [#56](https://github.com/NNTin/pi-forge/issues/56). Only
    `user-data`, `network-config` and `meta-data`, each at most 1 MiB.
  - `cmdline_append`: what Imager appends to `cmdline.txt` for the Wi-Fi country, or empty (or left out) for nothing.
    The installer takes only `" cfg80211.ieee80211_regdom="` and two ASCII letters, and refuses anything else.
  - Unknown fields are refused: the installer and the server ship in one image.
- `POST /install/done` with `{"mac": "...", "serial": "...", "token": "..."}`: the install is on the disk. Any `2xx`
  answer counts. `403` when the token is not the device's current `install_token`.
- `POST /install/failed` with `{"mac": "...", "serial": "...", "token": "...", "reason": "..."}`: the install failed.
  `token` is empty when the installer failed before it had settings; a non-empty one must be the device's current
  `install_token`. The reason is one readable line, such as
  `refused: there are 2 USB drives (sda, sdb); leave only the target USB drive connected`.

Both reports are JSON (`Content-Type: application/json`) and are tried again like `GET /install`.

### Tests

- The server's unit tests (`server/test_*.py`, run by `shared/run-tests.py`): the token logic and its record, what
  the record says was installed and the records of older servers, a pod restart, the failure limit, the Secret's
  changes, the device view and that it holds no secret, rollouts (the merge, unknown MACs, superseded, the states), the release check at arm and at install,
  the device API (signatures, challenges and replays, approvals, the pending cap, the proof once, commands), channel
  resolution and release commits and the cache against a fake GitHub, the Kubernetes client against a fake API, the
  dnsmasq configuration, and the HTTP service end to end, with a check that no secret value reaches the log. The chart's (`chart/test_chart.py`) render it with `helm template`.
- `netinstall.yml`'s container test starts the image on the runner as the chart starts it, against
  `fake_services.py` over TLS: the ports, the installer over TFTP, `GET /install`, the image against `SHA256SUMS`, a
  refused and an accepted "done", the record with the installed release, the device view, and a restart that answers
  the installed device no more; a rollout from armed to done; and the device API with openssl's ed25519: the proof in
  the user-data, enrollment with it and its reuse, a replayed challenge, a report in the agents, the command of a
  rollout and its acknowledgement, and a rejection; and the release check: a rollout onto a release whose manifests
  declare no capabilities is `invalid` at arm, with its errors, and the device gets no install. No secret, no password
  hash and no proof is in the log, the record, the view or the agents.
- The control page's unit tests (`control/test_*.py`), against fake Kubernetes objects: the identity headers and the
  group, the `Origin` and the CSRF token on every form, the rules of a network install and every reason against one,
  the rollout state machine and when a rollout can be cancelled or replaced, the writes of the rollouts and the
  approvals, and a check that no page, answer or log line holds a token, a token's hash, a proof, a key, a Wi-Fi
  passphrase or the device Secret, which the page never reads. The rollout form
  ([#117](https://github.com/NNTin/pi-forge/issues/117)): a Raspberry Pi OS entry (the interfaces offered), a NixOS
  entry (not offered, with the reason), an entry with `secure_boot` and `rpi_connect` (excluded) and one with an unknown
  capability (flagged); keep, set and clear written to the Secret as `merge_rollout` takes them; refused fields; a
  release that can't be read or changed since the confirmation; and the contract test, which serves a fixture manifest
  for every capability and `init_format` the registry supports and fails when a setting it offers has no field. The chart's tests check that the page is off by default, its RBAC, its hardened
  pod and its `ClusterIP` Service, and that the chart has no route.
- `netinstall.yml`'s control page test starts its image as the chart starts it (read-only, as `nobody`, no
  capability) against `fake_services.py`: requests without Authentik's headers or the group, a form without the
  `Origin`, with another one or with a wrong token, a rollout written to the Secret and its progress from the record,
  a cancel and an approval, the rollout form of a Raspberry Pi OS and a NixOS image, a rollout with settings and a
  refused one; neither its pages nor its log hold the token, a token's hash, a key or the passphrase. Chrome posts a
  rollout with settings, and the passphrase is in its POST body only, in no answer, URL or log line.
- `pi-forge-install`'s unit tests run in its Nix build: the settings' checks, the pod client against a fake pod, the disk
  scan on a fake `/sys/block`, the refusals, the write and read-back check, the stall watchdog and `run`'s failure
  reports.
- `checks.x86_64-linux.netinstall-installer-vm`, in NixOS / Check: the installer's initramfs, built for QEMU's x86_64
  kernel, boots in VMs with blank virtual disks (an SD card on SDHCI, USB drives on xHCI) against a fake pod with a 24 MiB
  test image. It installs onto a USB drive and onto the SD card. It checks that the disk holds the image byte for byte
  outside the boot partition, that `fsck.fat` finds the boot partition clean, the cloud-init files and the image's own
  `meta-data` in it, the Wi-Fi country appended to the image's `cmdline.txt` (and the file untouched without one), and
  that the other disk stayed blank. It also covers a missing disk, two USB drives, a disk smaller than `extract_size`, bytes that
  don't match `extract_sha256` and a device without an install: each is reported, and the installer stays up.
- `netinstall.yml` builds the Pi 4 installer on ARM, unit tests included.

**On a Pi.** The installer wrote all four Pi 4 images to the SD card of one Raspberry Pi 4, see
[End-to-end test on the spare Pi 4](#end-to-end-test-on-the-spare-pi-4). Not tested on a Pi: `disk: usb`, the
refusals and failure reports (VMs only).

## Measured on the spare Pi 4

With the spike's stub installer, since replaced by the installer: it reported to the pod over HTTP and rebooted, and
wrote to no disk.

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
  answer within 3 ms. 5000 later turned out too short for the link to come up every time: see
  [missed network boots](#missed-network-boots).
- **Pod down.** The same as a silent pod: the router's offer has no boot server, and the Pi falls back.
- **Stub.** TFTP of the whole stub takes about 5 s; the stub reports at 6.2 to 7.2 s of kernel uptime.
- **Pod permissions.** All five capabilities are needed: without `NET_RAW` or `NET_ADMIN` dnsmasq refuses to start,
  without `SETUID` and `SETGID` it cannot drop to its user, and the node's unprivileged ports start at 1024. RKE2's
  networking did not interfere with the `hostNetwork` pod, and the host firewall let the Pi reach UDP 67, 69 and TCP 8067.
  dnsmasq answered on `enp89s0` only, never on Wi-Fi.
- **Not tested:** the stub's `poweroff`, the pod going down during a TFTP transfer, and more than one Pi.

## End-to-end test on the spare Pi 4

[#58](https://github.com/NNTin/pi-forge/issues/58), on 2026-12-30, by an agent over SSH. The same Pi 4 and bootloader as
[above](#measured-on-the-spare-pi-4), installing onto its 64 GB SD card (`disk: sd`). The server was the published chart
`pi-forge-netinstall` `0.0.0-nightly.ga2b3e69c00d2`, deployed by Flux in namespace `pi-forge` on the cluster node
(NNTin/lair.nntin.xyz#31). `nightly` was the nightly release of a2b3e69 (published 2026-12-30 10:38 UTC), the tag was
`v0.3.1`. The device Secret held test values only: a test user with the agent's SSH key and a throwaway password hash,
and a Wi-Fi network that doesn't exist (`pi-forge-test-58`).

**Boot order.** Still network first from #54 (`BOOT_ORDER=0xf412`, `DHCP_TIMEOUT=5000`, `DHCP_REQ_TIMEOUT=500`),
checked with `rpi-eeprom-config` before the first and after the last install; it was not changed.

### Installs

Each run set a new `install_token` and rebooted the Pi with `systemctl reboot`. Times are from the reboot: the
installer's `GET /install`, its "done" report, and SSH answering with the new system's host key. Every install was the
first of its image in the pod, so the pod downloaded the image from GitHub while it served it.

| Run | Image | Channel | `.img.xz` | Settings | `GET /install` | Download from GitHub | Done | SSH up | Result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| R1 | `pi-forge-nixos-ao-rpi4` | `v0.3.1` | 1.48 GB | sudo on, Wi-Fi | 29 s | 4 min 17 s | 9 min 57 s | 11 min 19 s | Installed; hostname wrong on first boot ([#81](https://github.com/NNTin/pi-forge/issues/81)) |
| R2 | `pi-forge-ao` | `nightly` | 0.70 GB | sudo off | 30 s | 1 min 55 s | 7 min 41 s | 8 min 59 s | Pass |
| R3 | `pi-forge-emeet` | `v0.3.1` | 0.79 GB | sudo on, Wi-Fi | 28 s | 2 min 22 s | 8 min 55 s | 10 min 21 s | Pass |
| R4 | `pi-forge-nixos-emeet-rpi4` | `nightly` | 1.54 GB | sudo off | 28 s | 4 min 42 s | 10 min 28 s | 11 min 41 s | Installed; hostname wrong on first boot (#81) |
| R5 | `pi-forge-nixos-ao-rpi4` | `nightly` | 1.48 GB | sudo on, Wi-Fi | 31 s | 4 min 08 s | 9 min 52 s | 11 min 21 s | Installed; hostname wrong on first boot (#81) |
| R6 | `pi-forge-nixos-emeet-rpi4` | `v0.3.1` | 1.54 GB | sudo on | 31 s | 3 min 05 s | 10 min 26 s | 11 min 44 s | Installed; hostname wrong on first boot (#81) |
| R7 | `pi-forge-ao` | `v0.3.1` | 0.70 GB | sudo on, Wi-Fi | 28 s | 1 min 36 s | 7 min 40 s | 9 min 14 s | Pass |

Every install took one attempt, verified the written bytes against `extract_sha256`, and was recorded as done. After
"done" the pod dropped the image from its cache.

Checked over SSH after each install, as the configured user with the configured key:

- **Hostname and `.local`.** `/etc/hostname` held the configured name every time, and the Avahi name resolved to the Pi
  both on the Pi and from the cluster node (an mDNS query from the pod). On the Raspberry Pi OS images the running
  hostname was right too. On the NixOS images, the first boot ran with the name the router's DHCP hands out for the Pi's
  MAC, left over from an earlier install, until one or two more reboots: [#81](https://github.com/NNTin/pi-forge/issues/81),
  since fixed ([first-boot hostname](#first-boot-hostname)).
- **Passwordless sudo.** On: `sudo -n true` works (Raspberry Pi OS R3, R7; NixOS R5, R6). Off: `sudo -n` asks for a
  password, and sudo works with the user's password (Raspberry Pi OS R2, NixOS R4). The check runs in a fresh session
  before any other sudo, as Raspberry Pi OS caches sudo credentials globally (`timestamp_type=global`); R1's reading was
  taken after a sudo with the password and doesn't count.
- **Wi-Fi.** When set, NetworkManager had a Wi-Fi connection with the test SSID and a PSK (Raspberry Pi OS:
  `netplan-wlan0-…`, NixOS: `pi-forge-…`). When not set, there was none. The test network doesn't exist, so nothing
  connected.
- **Service.** AO: `ao.service` active, port 3001 answering. EMEET: `emeet-pixyd` running as user `pixy` (lingering),
  port 8090 on loopback answering `200`. No camera was attached, so that shows only that the daemon runs.
- **Host keys.** Every install had new SSH host keys, different from the previous install's and from each other.

### First-boot hostname

[#81](https://github.com/NNTin/pi-forge/issues/81), on 2026-12-30, on the same Pi and its SD card. NixOS runs
systemd-hostnamed with `/etc/static/hostname`, which exists only with a `networking.hostName`; the images leave it empty,
so that cloud-init writes `/etc/hostname`. hostnamed therefore reported no static hostname, and NetworkManager, which asks
it, set the name the router hands out: the DHCP `host_name`, or without one the name the router's DNS gives the Pi's
address (`from address lookup` in NetworkManager's debug log). Once cloud-init had set the device's `hostname` on the first
boot, NetworkManager set the router's name again about 25 s later. Later boots start with the name from `/etc/hostname`,
which systemd sets before NetworkManager starts. An SD card from Imager boots the same way, so it was affected too (not
tested on hardware; the VM test `imager-first-boot` covers it).

`os/nixos/modules/base.nix` now points hostnamed at `/etc/hostname` and sets NetworkManager's `hostname-mode=none`. The
images were built from the fix on the Pi and installed by the pod from a release served on the LAN for the test, with
the router naming the Pi `pi-forge-netinstall` and then `pi-forge-nt-f1`:

| Image | `hostname` | First boot: running, static (`hostnamectl`), `/etc/hostname` | `.local`, host key comment, TLS certificate |
| --- | --- | --- | --- |
| `pi-forge-nixos-emeet-rpi4` | `pi-forge-nt-f1` | `pi-forge-nt-f1`; the router's name in no journal line | `pi-forge-nt-f1.local`, `root@pi-forge-nt-f1`, `CN=pi-forge-nt-f1` |
| `pi-forge-nixos-ao-rpi4` | `pi-forge-nt-f2` | `pi-forge-nt-f2`; the router's name in no journal line | `pi-forge-nt-f2.local`, `root@pi-forge-nt-f2`; `ao.service` active |

On the EMEET install the name stayed after `nmcli device reapply eth0` and a reboot. Before the fix, the nightly `pi-forge-nixos-emeet-rpi4`
ran its first boot as `pi-forge-netinstall`, both after the install and in a first boot repeated with `cloud-init clean`
and without `/etc/hostname`; with only the hostnamed change, NetworkManager still used the router's name until about 25 s
after cloud-init.

### Reinstall rules

| Case | What happened |
| --- | --- |
| Token changed | Installed, R1 to R7. |
| Pod restarted after an install (pod deleted, Deployment made a new one) | The new pod read the install record and didn't answer the Pi: on reboot dnsmasq logged `proxy-ignored`, no `GET /install`, the Pi booted its disk with the same host key in 61 s. |
| Pod down (HelmRelease suspended, replicas 0), with a new token pending | The Pi booted its own disk with the same host key in 37 s and 41 s, as the 38 to 40 s of #54. After the pod came back, the next reboot installed. |
| Reboot with nothing pending, pod up | NixOS AO 3 times: 57 to 64 s; NixOS EMEET 5 times: 63 to 71 s, once 134 s. Each sent PXE and got no answer. |

**Missed network boots.** Twice the Pi skipped network boot: two reboots in a row of the R4 install (NixOS EMEET
nightly), with R5's token pending, sent dnsmasq no DHCP request, and the Pi booted its SD card (`boot-mode` 1) in 65 and
66 s. The third reboot installed R5. The other 16 reboots of an installed system with the pod up sent their request (5 of 5
from NixOS EMEET v0.3.1), so this didn't follow an image. A pending install is then installed on a later reboot only.
The cause was found later: the Ethernet link took longer to come up than `DHCP_TIMEOUT=5000` allows
([missed network boots](#missed-network-boots)).

**Not tested:** `disk: usb`, a device with Wi-Fi only, real Wi-Fi credentials, a camera, the `latest` channel, a
power cut during an install, more than one Pi, and Raspberry Pi 3.

### Missed network boots

[#83](https://github.com/NNTin/pi-forge/issues/83), on 2026-12-30, on the same Pi and bootloader 2025-12-08 (kept), by
an agent over SSH, without a serial console. Each reboot was `systemctl reboot` of the installed system, with the
published chart's pod up. The bootloader sends its DHCP request before it can know of an install, so a reboot with
nothing pending shows it too: dnsmasq logs it as `PXE(enp89s0) <MAC> proxy-ignored`. A second pod on the node logged
every frame from the Pi's MAC, and the bootloader's own log came over the LAN through its `NETCONSOLE` setting
(`NETCONSOLE=6665@<Pi's address>/,6666@/`, for the test only). Every EEPROM change went onto the image of the running
version, as [above](#measured-on-the-spare-pi-4).

| EEPROM, besides `BOOT_ORDER=0xf412` and `DHCP_REQ_TIMEOUT=500` | Installed system | Reboots | No DHCP request, booted the SD card |
| --- | --- | --- | --- |
| `DHCP_TIMEOUT=5000` | pi-forge AO `v0.3.1` | 30 | 6 |
| `DHCP_TIMEOUT=5000`, `NETCONSOLE` | pi-forge AO `v0.3.1` | 10 | 2 |
| `DHCP_TIMEOUT=10000`, `NETCONSOLE` | pi-forge AO `v0.3.1` | 25 | 0 |
| `DHCP_TIMEOUT=10000` | pi-forge NixOS EMEET `nightly` | 20 | 0 |

- **The link comes up within `DHCP_TIMEOUT`.** At shutdown the OS leaves `eth0` up. At every boot the bootloader
  resets the PHY, waits for the 1 Gbit/s link and only then sends its DHCP request, all within `DHCP_TIMEOUT`. The
  request reached the node 0.3 to 1.0 s before the bootloader logged `Stopping network` with 5000, and 3.1 to 6.2 s
  before with 10000: the link took 3.8 to 6.9 s (median 4.3 s), and 5 of those 25 boots took more than 5 s.
- **A miss** is a boot whose link took longer than `DHCP_TIMEOUT`. The attempt ended before the Pi sent anything: the
  bootloader's first line on the LAN was `Stopping network` with `RX: 0`, and the SD card's lines followed once the
  link was up. The firmware's log (`vclog --msg`) started at the same time as on a boot that sent its request, so the
  bootloader didn't skip the network entry, it ran out of time.
- **Not an image.** Raspberry Pi OS missed too, 6 of 30. The [end-to-end test](#reinstall-rules) saw 2 misses in 18
  reboots, both from NixOS.
- **The cost.** With 10000 the firmware's log starts 5.0 s later (its first timestamp 15.5 s instead of 10.5 s), so
  a reboot with nothing pending takes about 5 s longer. With 10000 the bootloader also repeats its request after 2 s,
  which leaves room for one lost frame.
- **The bootloader release.** The release notes after 2025-12-08, up to 2026-12-15, list no change to Ethernet, link
  or DHCP handling, and `DHCP_TIMEOUT` explains the misses, so the Pi kept 2025-12-08 rather than the 2026-11-17 its OS
  offers.
- **Checking a Pi.** For every reboot, the pod's log should have a `PXE(…)` line with the Pi's MAC. If one is missing,
  the link took longer than `DHCP_TIMEOUT`, and a larger value fixes that.

**Not tested:** a cold power-on (no physical access), `reboot -f`, turning off Energy Efficient Ethernet (on, and
active, on `eth0`), another switch or router, a 100 Mbit/s link, and another Pi: the link time depends on both ends.

## Control page test on the spare Pi 4

[#90](https://github.com/NNTin/pi-forge/issues/90), on 2027-01-01, by an agent, against the live deployment: the
published chart `0.0.0-nightly.g5f0902e132b4`, deployed by Flux in namespace `pi-forge`, and the page at
`https://pi-forge.nntin.xyz` behind Authentik (NNTin/lair.nntin.xyz#37). The Pi was the same Raspberry Pi 4 Model B
Rev 1.1 as above, with bootloader 2025-12-08, `BOOT_ORDER=0xf412`, `DHCP_TIMEOUT=10000` and `DHCP_REQ_TIMEOUT=500`,
installing onto its SD card. `nightly` was the nightly release of 5f0902e, the only release with the agent.

- **The device settings** came from pi-forge for the first time: `apply` of a private
  `~/.config/pi-forge/devices.yaml` (mode 0600) replaced the Secret that lair's tool had made. The Secret then had one
  field manager, `pi-forge-devices` (server-side apply), and no `kubectl.kubernetes.io/last-applied-configuration`.
- **Page actions** were signed in through Authentik as a service account that agents get with their GitHub token
  (NNTin/lair.nntin.xyz#38): first in no group, then in `pi-forge` (NNTin/lair.nntin.xyz#39). No request reached the
  page any other way. That client sends `Origin` itself; the owner's first form from a browser was refused, see
  [the browser's Origin](#the-browsers-origin).

### Runs

Times are from the reboot (settings) or from the page's "Wipe and install" (page). Each run was the first of its
image in the pod, so the pod downloaded it from GitHub while it served it.

| Run | From | Image | Channel | Agent | Armed, accepted | `GET /install` | Done | Agent enrolled | Result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| L1 | settings, new token | `pi-forge-nixos-ao-rpi4` | `nightly` | on | – | 30 s | 10 min 02 s | 11 min 16 s, by the proof | Pass |
| L2 | page | `pi-forge-emeet` | `v0.3.1` | none in v0.3.1 | 5 s, 28 s | 1 min 01 s | 9 min 24 s | – | Pass; the page's image was stale, fixed below |
| L3 | settings, new token | `pi-forge-ao` | `nightly` | off | – | 29 s | 7 min 40 s | by hand, see below | Pass; L2's rollout *superseded* |
| L4 | page | `pi-forge-nixos-emeet-rpi4` | `nightly` | on | 5 s, 30 s | 1 min 00 s | 11 min 00 s | 12 min 08 s, by the proof | Pass |
| W1 | page, with Wi-Fi, from a browser | `pi-forge-ao` | `nightly` | on | 5 s, 31 s | 1 min 00 s | 8 min 10 s | 9 min 23 s, by the proof | Pass |

Every install took one attempt. L2 and L4 ran with the Pi's internet blocked.

### LAN

- **Network install with the agent.** L1 installed with `agent: {enabled: true}`. At the first boot the agent enrolled
  with the install's proof and was approved without the page (`"proof_valid": true`, nothing in the approvals). Its
  report had the image identity, `model` `Raspberry Pi 4 Model B Rev 1.1`, `eth0` wired and up, `wlan0` down and
  `boot_order` `0xf412`, read with `vcgencmd` on NixOS. The Pi's clock read 2026-03-17 at that boot, and the agent
  didn't need it.
- **On the page** the device showed `pi-forge-nixos-ao-rpi4 nightly, 5f0902e132b4 (from the agent)`, links LAN,
  network install "yes", its approved key under the device and no pending key. The boot order wasn't shown; the page
  now shows it.
- **Rollouts from the page.** L2 chose another image and channel. The confirmation named the wipe and `/var/lib/ao`
  and asked for the host name. The page then showed, every 10 s: *requested*, *armed* (5 s), *rebooting* once the
  agent accepted "reboot for install" at its next poll (28 s), *installing* (1 min 09 s, without Cancel), and *done*
  (9 min 28 s).
- **The new image afterwards.** L4's new system reported 1 min 08 s after "done", and the page switched to
  `pi-forge-nixos-emeet-rpi4 nightly`. After L2, whose v0.3.1 image has no agent, the page kept showing the wiped
  system's image from its last report, with network install "yes" and a rollout form. The install record had the
  right image, release and commit. Fixed: a report from before the last install is now
  [stale](control/README.md#using-the-page).
- **Settings win.** L3's new `install_token` in the device settings marked L2's finished rollout *superseded* within
  the server's next read, as [rollouts](#rollouts) describe.

### Imager-flashed Pi

L3 installed `pi-forge-ao` with the agent off, so its cloud-init files were exactly Imager's and the agent was off,
as on a Pi flashed with Imager: `pi-forge-agent.path` active, the service inactive, and no `/var/lib/pi-forge-agent`.
Over SSH, `sudo pi-forge-agent enroll http://192.168.0.152:8067` printed the key's fingerprint and "pending". The page
listed one pending key with the same fingerprint, host name and MACs. Approved on the page, the key was approved at
the agent's next try, 43 s later, and it reported. The Pi wasn't actually flashed with Imager: there was no physical
access.

### Without internet access

An nftables table on the Pi itself, never on the router, dropped all its output except to the LAN (`192.168.0.0/24`,
broadcast and multicast) and to IPv6 link-local and multicast addresses, and dropped forwarding. GitHub over IPv4 and
IPv6 and `1.1.1.1` were then unreachable, while the netinstall server and the router answered.

- On L1's system, from 13:09 UTC: the agent kept reporting every 5 minutes, and L2's rollout armed, rebooted and
  installed.
- On L3's system, from 15:51 UTC: the agent enrolled by hand, reported, accepted L4's rollout, and L4 installed. Its
  `nftables` package came from Debian before the block, as the image has no `nft`.

The installer and a new system's first boot talk to the netinstall server only, so the block wasn't needed there.
Each block went with the system that the next rollout wiped, so none is left. Enrolling with a proof without internet
wasn't tested: the block can't be in place before a new system's first boot.

### Wi-Fi only

The device settings hold a Wi-Fi network that doesn't exist (`pi-forge-test-58`, from #58). The owner gave the Pi
their real Wi-Fi with W1, a rollout from their browser with the page's Wi-Fi fields
([#104](https://github.com/NNTin/pi-forge/issues/104)), after [#107](https://github.com/NNTin/pi-forge/pull/107) was
deployed: the rollout log says only `"wifi": true`, and the values went to the rollouts Secret and the Pi's
network-config only. W1's system came up on both links, eth0 `192.168.0.58` and wlan0 `192.168.0.59`, and the page
showed "LAN and Wi-Fi", network install "yes".

Then the owner unplugged the Ethernet cable once, at about 19:48 UTC, with the Pi on:

- **Reports over Wi-Fi.** The route to the netinstall server (`192.168.0.152`) moved to wlan0, and the agent's next
  report, at 19:50:45, reached the LAN address over Wi-Fi. The page showed the links as "Wi-Fi", network install
  "no: Wi-Fi only", and no rollout form.
- **No rollout from the page.** A `POST /rollouts/start` with a valid form and token got `409` "pi-forge-netinstall
  can't be network installed: Wi-Fi only", and the Secret kept its entry.
- **A forced command, refused by the agent.** A rollout with a new token written straight into the rollouts Secret, as
  if the page had not checked, armed, and the agent refused the reboot 2 min 16 s later: "the Pi is on Wi-Fi only: a
  network install needs wired Ethernet". The page showed it under the armed rollout, and the Pi kept running (up 20
  min). W1's exact entry then went back into the Secret, and the rollout was done again, so no token was left pending.
- **A boot from the installed system.** `systemctl reboot` with the cable out: the Pi booted its installed system
  from the SD card (root `/dev/mmcblk0p2`, bootloader boot mode 1, SD card), with eth0 down. SSH answered over Wi-Fi
  43 s after the reboot command; `systemd-analyze` gave 2.4 s for the kernel and 17.8 s for userspace. The agent reported
  5 s later, still Wi-Fi only. The network-first boot order (`0xf412`) didn't hold it up noticeably without a link.

The owner plugged the cable back in at about 20:39 UTC. eth0 took `192.168.0.58` again, the route to the server went
back to eth0, and the next report (20:42:06) showed "LAN and Wi-Fi", network install "yes", with the rollout form.

### Security

- **The device API,** from the Pi's LAN address, with a throwaway key and a made-up MAC:
  - no headers: `401`;
  - a wrong signature, or a signature for another path: `401`;
  - a new key with a made-up proof: `200` `pending` (`"proof_valid": false` in the log, not the proof);
  - the same request again: `401`, the challenge used;
  - report and both commands with the pending key: `403`;
  - a report after its challenge expired (62 s): `401`.

  The key was then rejected on the page, and the server dropped it.
- **Not through `pi-forge.nntin.xyz`.** Signed out, every path, `/agent/*`, `/install` and `/images/…` included,
  redirected to Authentik, also with client-sent `X-authentik-*` headers. Signed in, the page answered `404` to the
  device API's and the installer's paths, `GET` and `POST`. From a pod, neither the page's `ClusterIP` nor the node's port 8067 answered, and the node's
  8067 didn't answer over IPv6 from the LAN. A test from outside the home network wasn't possible from here.
- **Authentik.** Signed out: `302` to `auth.nntin.xyz`. Signed in without the group: `403` "nntin-bot-pi-forge is not
  in the group pi-forge", also with `X-authentik-groups: pi-forge|authentik Admins` sent along. In the group: `200`,
  and the page's log named the account for every approval, rejection, forgotten key and rollout.
- **No secret.** None of 12 values appeared in the page's HTML, its confirmation, the server's and the page's logs of
  the test, or the view, the agents and the approvals: the settings' install token and its hash, the rollouts' tokens
  and their hashes, the record's token and proof hashes, the SSH key, the Wi-Fi settings, and the agents' public keys
  (absent from the page; the agents ConfigMap holds them by design).

### The browser's Origin

The owner's first form from a browser, a rollout, got `403` "the request does not come from this page". The page
answered with `Referrer-Policy: no-referrer`, under which a browser sends a form's POST with `Origin: null`, and the
page accepts only its own origin. So no form of the page had worked from a browser since #88; the tests and the agent
client above send `Origin` themselves. Measured with Chromium 161 against a page with the same CSP: `no-referrer`
sends `Origin: null`, `same-origin` the page's origin. Fixed in
[#107](https://github.com/NNTin/pi-forge/pull/107): `Referrer-Policy: same-origin`.

The control page's container test in `netinstall.yml` now also posts the forms from Chrome
([`control/browser/check.py`](control/browser/check.py)): Chrome loads `https://pi-forge.example.org/` from a small
TLS proxy in the place of Traefik and Authentik, which adds the identity headers and passes everything else through,
so nothing but the browser sets `Origin`. It rolls out an image and cancels it, and then shows that it catches this
bug: with the page's `Referrer-Policy` turned into `no-referrer`, the browser sends `Origin: null` and the page
refuses the rollout. Against the page before #107, its first rollout already fails with `403`.

### The agent's MACs

On both NixOS images, NetworkManager had given `wlan0` a random address for its scans (`addr_assign_type` 3), and the
agent enrolled with it: `fa:59:2b:fb:fe:11` on L1, `96:b3:38:28:a6:88` on L4, while the hardware's was
`dc:a6:32:04:aa:0f`. A key keeps its first MACs, so the page listed passing MACs for the Pi. Raspberry Pi OS (L3) used
the hardware's. Fixed: the agent now takes the [permanent address](#the-agent). Its ioctl, built for ARM64 and run on
the Pi, read `dc:a6:32:04:aa:0e` and `dc:a6:32:04:aa:0f`.

### State after the test

- **Image.** `pi-forge-ao` from `nightly` (5f0902e132b4), Raspberry Pi OS with AO, on the SD card, installed by W1.
  LAN on eth0 (`192.168.0.58`) and the owner's Wi-Fi on wlan0 (`192.168.0.59`).
  The page lists it with its hardware MACs only, `dc:a6:32:04:aa:0e` and `dc:a6:32:04:aa:0f`, and one key.
- **Boot order.** `BOOT_ORDER=0xf412`, network first, unchanged by the test.
- **Agent.** Key `da446f588e3641cd…`, approved by its enrollment proof, reporting every 5 minutes. The keys of the
  wiped systems (`273e6954…`, `0edf010d…`, `47c7cb1c…`) and the probe key (`83614129…`) are rejected.
- **SSH host key.** ED25519 `SHA256:29mRwTls1JKwBfX2vxlpgbDKml+SGKFD8EGKBM6gEgo`.
- **Settings.** The device settings file outside Git stays the source of truth: `pi-forge-ao`, `nightly`, the agent
  on, with L3's token, which is done. The rollouts Secret holds W1's done entry, Wi-Fi included, which supersedes that
  token. Don't remove the entry by hand: the settings' older token would be pending again and reinstall the Pi.
- **Nothing else left.** No nftables block on the Pi, and the HelmRelease was never paused.

## Publishing

`netinstall.yml` builds the installer, both images and the chart on every pull request and pushes nothing. Only these runs
publish, after every job passed:

- a `vX.Y.Z` tag push, as version `X.Y.Z`;
- the scheduled run on the default branch, and a manual dispatch on the default branch, as
  `0.0.0-nightly.g<commit>`, once per commit.

They push `ghcr.io/nntin/pi-forge-netinstall:<version>` and `ghcr.io/nntin/pi-forge-control:<version>`, then
`oci://ghcr.io/nntin/charts/pi-forge-netinstall` with both images pinned by digest, then move the chart's OCI tag `deploy`, which the cluster's Flux follows, to it. A version
that is already published is left as it is, and so is `deploy`. Pull requests, other tags, and dispatches on other
branches or tags publish nothing; `shared/test_netinstall_workflow.py` tests which run publishes what.

**Deploy `main` now.** The schedule (03:23 UTC) can start hours late. To deploy the current `main` without waiting,
dispatch the workflow on it:

```sh
gh workflow run netinstall.yml --ref main
```

The dispatch takes no inputs and publishes exactly what the nightly would publish for that commit: the same version,
the same publish job, and `deploy` moved the same way. If the nightly or an earlier dispatch already published the
commit, the run builds and tests it, publishes nothing and leaves `deploy` as it is, so dispatching twice, or a
dispatch followed by the schedule, does no harm. Runs of the default branch run one at a time, whatever started them:
a new run waits until the running one has finished and never cancels it; a run that is still waiting is replaced by a
newer one, which builds the same or a later commit.

**Tags and the default branch.** Runs of different refs publish different versions, so a tag push and the default
branch may push their image and chart at the same time; neither ever waits for, replaces or cancels the other's push.
Only the move of `deploy` is shared: the last version published wins, whatever its ref. The moves of all refs run one
at a time in the job `deploy` and are never cancelled, so each ends with `deploy` on its version. If two publishes
finish while a move runs, GitHub replaces the first one's waiting move with the second's. That move would have been
overwritten by the second anyway, so `deploy` still ends on the last version published. The first run then shows its
`deploy` job as cancelled, but its version is published. A tag published after the nightly therefore becomes `deploy`
until the next commit of the default branch is published, and the reverse holds too.
