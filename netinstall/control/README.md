# The control page

The control page lists every pi-forge Raspberry Pi on the home network and rolls out new images to the ones that can be
network installed ([#86](https://github.com/NNTin/pi-forge/issues/86)). It shows what each Pi runs, whether it is on
LAN, Wi-Fi or both, when it last checked in and whether it can get a rollout. On NNTin's cluster it is
`https://pi-forge.nntin.xyz`, behind Authentik.

It is one part of three, all in this repository:

- **The page**, this directory, the only part reachable from the internet.
- **The network install server**, [`../server/`](../server/), which installs Pis over the LAN and serves the LAN-only
  [device API](../README.md#the-device-api).
- **The agent** `pi-forge-agent`, [`../agent/`](../agent/), in every image and off until you enable it: it reports its
  Pi to the server and reboots it for a rollout.

This page is the guide: [using the page](#using-the-page), [provisioning](#provisioning-the-device-settings),
[enrolling](#enrolling-a-pi), [rollouts](#rollouts), [the agent's opt-in and privacy](#the-agent), the
[security model](#security-model) and [what was tested](#what-was-tested). The network install itself, its chart, the
protocols and the measured tests are in [`../README.md`](../README.md), which this page links to rather than repeats.

```mermaid
flowchart LR
  U[Owner, browser] -- Cloudflare tunnel --> T[Traefik + Authentik forward-auth]
  T --> C[Control page: ClusterIP]
  subgraph LAN [Home network: wired and Wi-Fi]
    A[pi-forge-agent on each Pi]
    N[netinstall pod: hostNetwork, node LAN address :8067]
  end
  A -- signed device API, LAN only --> N
  C <--> K[(Kubernetes objects, namespace pi-forge)]
  N <--> K
  S[(Secret pi-forge-devices)] --> N
  O[Owner: netinstall_devices.py apply] --> S
```

The page and the netinstall server never talk to each other: they share only the [Kubernetes
objects](#kubernetes-objects). No Pi needs internet access for any of it.

## Hosting

The chart `pi-forge-netinstall` runs the page when `control.enabled` is set; its `control.*` values are in
[the chart](../README.md#the-chart). Here with placeholders:

```yaml
control:
  enabled: true
  publicHost: pi-forge.example.org
  group: pi-forge-admins
```

The chart makes the page a `ClusterIP` Service and nothing more: no Ingress, HTTPRoute or NetworkPolicy. The route,
Authentik and the rest are the cluster's. On NNTin's cluster they are
[NNTin/lair.nntin.xyz](https://github.com/NNTin/lair.nntin.xyz)'s:

- [lair#37](https://github.com/NNTin/lair.nntin.xyz/issues/37): the host `pi-forge.nntin.xyz` through the Cloudflare
  tunnel and Traefik, Authentik's forward-auth (lair's Mode B), the group `pi-forge` (members of `authentik Admins`
  may too), and the NetworkPolicy that admits only Traefik to the page.
- [lair#31](https://github.com/NNTin/lair.nntin.xyz/issues/31): the network install server, its HelmRelease, which
  Flux moves to every published chart, and the host firewall that keeps port 8067 on the LAN.
- [lair#38](https://github.com/NNTin/lair.nntin.xyz/issues/38) and
  [lair#39](https://github.com/NNTin/lair.nntin.xyz/issues/39): the Authentik service account with which agents sign
  in to the page for tests.

lair holds no Pi configuration: the device settings come from pi-forge
([provisioning](#provisioning-the-device-settings)).

## Using the page

- **Each Pi** shows its host name and MACs, its links (LAN, Wi-Fi, both) and boot order (such as `0xf412, network
  first`) from its agent's last report, the image, release and commit it runs from the agent or else from the install
  record, the last check-in, and whether it can be network installed, or [why not](#which-pis-can-get-one). Pis that
  only an agent knows, such as one flashed with Imager, are listed too; keys that share a MAC are one Pi. The page
  shows pi-forge Pis only: a device appears once it is in the device settings or its agent enrolled.
- **A report from before the last install** describes the system that the install wiped, such as after a rollout to
  an image without the agent, or with it off. The page then takes the image from the install record, shows the links
  and the boot order as unknown and the last check-in as "before its last install", and offers no rollout until the new
  system's agent reports ([measured](../README.md#lan)).
- **Keys.** Pending keys show their fingerprints, to approve or reject: compare it with the one the agent printed.
  Forgetting an approved key rejects it, so the server drops it and refuses it from then on; the device enrolls again
  with a new key.
- **Rollouts** of the Pis that can get one, and their progress: [rollouts](#rollouts).
- **After a restart** of the page's pod, reload the page before you send a form: the forms' tokens change with every
  start ([CSRF](#the-page-behind-authentik)).

## Provisioning the device settings

The device settings, one YAML file, say what each Pi gets when it is network installed: image, channel, disk, host
name, user, SSH keys, Wi-Fi, whether the agent is on, and its install token. They hold password hashes, Wi-Fi
passphrases and install tokens, so the real file never goes into Git or an image:

1. Keep it outside any repository, with mode 0600: `~/.config/pi-forge/devices.yaml`. Start from
   [`devices.example.yaml`](../devices.example.yaml), which has placeholders only.
2. Check it, then apply it to the cluster (both need PyYAML, `apply` also `kubectl`):

   ```sh
   python3 shared/netinstall_devices.py check ~/.config/pi-forge/devices.yaml
   python3 shared/netinstall_devices.py apply ~/.config/pi-forge/devices.yaml
   ```

   `apply` refuses a file whose mode isn't exactly 0600, and creates or updates the Secret `pi-forge-devices` in the
   namespace `pi-forge` by server-side apply. Neither command prints a secret.

The file stays the source of truth: change it and `apply` again, never edit the Secret by hand. The fields, the
defaults and the install token are in [the device settings](../README.md#the-device-settings); installing and
reinstalling from them in [installing a device](../README.md#installing-a-device).

**Adding a device installs it.** Every device has an `install_token`, and a token that its install record doesn't
hold as done is a pending install: at its next network boot, the Pi is wiped and installed with its settings
([who gets an install](../README.md#who-gets-an-install)). A Pi whose boot order isn't network first never asks, so it
keeps its system until its boot order changes.

## Enrolling a Pi

A Pi shows its image, links and check-ins once its agent reports, and the agent does nothing until you enable it.
Enable it one of two ways:

- **A network install** with `agent: {enabled: true}` in the device's settings. The install hands the new system a
  one-time enrollment proof; at its first boot the agent enrolls with it and its key is approved without the page.
- **Over SSH**, on a Pi flashed with Imager or installed with the agent off, with the netinstall server's LAN address:

  ```sh
  sudo pi-forge-agent enroll http://<server>:8067
  ```

  It prints the key's fingerprint and "pending". On the page, check that the pending key has that fingerprint, then
  approve it; the agent reports at its next try. `sudo pi-forge-agent status` shows its configuration, fingerprint and
  rollout.

**From Imager to rollouts.** An Imager-flashed Pi 4 can get rollouts once it meets [the rules](#which-pis-can-get-one):
set its boot order to network first [over SSH](../README.md#over-ssh) (Raspberry Pi OS only: the NixOS images lack
`rpi-eeprom-config`), enroll its agent, and add it to the device settings under its Ethernet MAC. Adding it
[installs it](#provisioning-the-device-settings) at its next reboot, so its first network install comes from the
settings, not from the page; with `agent: {enabled: true}` the new system enrolls by itself.

## Rollouts

A rollout installs another image, or the same one again, on a Pi from the page: choose the image and the channel,
confirm, and the Pi reboots into the network install.

**A rollout wipes the disk.** It is a network install, a fresh install and not an update: the Pi's SD card or USB
drive is overwritten with the image, and nothing on it is kept. On the AO images that includes AO's data in
`/var/lib/ao`. Back up what you need first; pi-forge has no backup or restore of AO data. The Pi gets new SSH host
keys, so remove its old one on your computer with `ssh-keygen -R HOSTNAME`. A reinstall is no secure erase either
([known limitations](../README.md#known-limitations)).

### Which Pis can get one

The page offers a rollout only to a Pi that the network install can reach, and says why for every other:

| Rule | Why | The page's reason otherwise |
| --- | --- | --- |
| In the device settings, with valid settings | A rollout replaces the image, the channel and the install token, and only the settings you change in its form; the rest, and the disk, come from the settings. | not in the device settings; its device settings are not valid |
| An agent report since its last install | The page knows a Pi's board, links and boot order only from its agent, and a report from before the last install describes a wiped system. | no agent report; no agent report since its last install |
| A Raspberry Pi 4, by the `model` the agent reports | The network install is for the Pi 4 only: a Raspberry Pi 3 needs a one-time OTP setting or a `bootcode.bin` SD card to boot from the network, and the device settings refuse the Pi 3 images. Without a `model` the page doesn't guess. | a Raspberry Pi 3: network install is for the Pi 4 only; not a Raspberry Pi 4; board model unknown |
| A wired link up | The bootloader boots from the network through the Ethernet port only, and the server answers the DHCP broadcast of the wired LAN segment. | Wi-Fi only; no wired link up |
| The boot order network first (lowest digit 2, such as `0xf412`) | Only a Pi that asks the network first at every boot hears the server's answer ([the boot order](../README.md#the-boot-order)). | boot order unknown; boot order not network first |

The page checks the rules again when it gets the form, and refuses a rollout for a Pi that no longer meets them
(`409`). The agent checks the last two itself before it reboots: on Wi-Fi only, or with a boot order that isn't network
first, it refuses and says why, and the Pi keeps running ([measured on Wi-Fi only](../README.md#wi-fi-only)).

### Starting one

For a Pi that can get one, choose one of the four Pi 4 images and a channel: `latest`, `nightly` or a published `v*`
release that has the image. The confirmation warns that the disk is wiped; when the image is an AO image or the Pi
runs one, it names `/var/lib/ao` and asks you to type the Pi's *current* host name, in a field of its own.
**Wipe and install** then writes the image, the channel, a new random `install_token` (`token_urlsafe(32)`, 43
characters) and the settings you changed into the rollouts Secret, and never shows, returns or logs the token.

### The rollout form

The confirmation offers every setting that the image's Imager manifest entry allows
([#117](https://github.com/NNTin/pi-forge/issues/117)), as Raspberry Pi Imager would when it writes that image. The page
resolves the channel to its release with the server's `releases.py`, as the server does, reads the image's manifest
entry (its `init_format`, OS `capabilities` and the Raspberry Pi 4's device capabilities) and keeps the release for
5 minutes. The form is generated from the registry, `shared/imager_settings.py`, through its gating function: the same
one with which the server checks a rollout when it arms it and when it hands out the install
([#116](https://github.com/NNTin/pi-forge/issues/116)). So the page never offers a setting that the server refuses for
that release.

- **Every field keeps the device's setting by default**, pre-filled from [the device
  view](../README.md#the-device-view): host name, time zone, keyboard, user name, passwordless sudo, SSH on or off and
  password login, the interfaces, and the Wi-Fi network, country, hidden and WPA3-only. On and off settings choose
  keep, on or off; serial keeps, or takes one of Imager's modes ("Console" only on a board with
  `serial_on_console_only`, which the Pi 4 isn't); text kept as it is keeps the device's, and an empty time zone or
  keyboard is "not set". The Wi-Fi is keep, set or none (no Wi-Fi).
- **Facts only:** whether a login password and a Wi-Fi passphrase are set, and the SSH keys by their SHA-256
  fingerprints. The passphrase field is always empty: empty keeps the device's passphrase for the same network, and an
  open network is an explicit choice. SSH keys go in a text area, one public key per line, checked as `devices.yaml`
  checks them; empty keeps the device's.
- **The login password** ([#118](https://github.com/NNTin/pi-forge/issues/118)) is a password and its confirmation,
  as on Imager's user page, both always empty, with "set" or "none" from the device view. Both empty keep the device's
  password hash; the same password in both sets it, and two that differ are refused. See [the login
  password](#the-login-password).
- **Each setting** says what it is, its default and what it does on the image's family.
- **The host name field** sets a new host name; it is not the AO wipe confirmation, which still asks for the current
  one. A host name that another device has, in the settings or in its rollout, is refused.
- **What isn't on the form**, and why: the settings the entry doesn't offer (the interfaces on a NixOS image: "needs a
  cloudinit-rpi image (Raspberry Pi OS)"), Secure boot signing and Raspberry Pi Connect as "not supported by pi-forge"
  with the owner's reasons ([#109](https://github.com/NNTin/pi-forge/issues/109)) when the entry declares them, and a capability pi-forge
  doesn't know as "not supported yet".
- **Another image** may allow other settings: choosing it reloads the confirmation (a button, as the page has no
  scripts).

With today's manifests, **a Raspberry Pi OS image** (`pi-forge-ao`, `pi-forge-emeet`) gets the host name, time zone,
keyboard, user name, passwordless sudo, SSH, SSH keys, SSH password login, the Wi-Fi (network, passphrase, open,
country, hidden, WPA3-only), I2C, SPI, 1-Wire, serial (disabled, default, console and hardware, hardware) and the USB
gadget. **A NixOS image** (`pi-forge-nixos-ao-rpi4`, `pi-forge-nixos-emeet-rpi4`) gets the same without the interfaces
and the USB gadget, which only Raspberry Pi OS applies. Both show `user_required` as a rule of the image, and the page
enforces it: a rollout whose merged settings would have no user name or no password hash is refused with `400`. The
device's password counts when the device view says it is set; when the device has none, or the view doesn't say, the
password fields are `required` and the rollout must give one. The server re-checks the same when it arms the rollout
and when it hands out the install ([#116](https://github.com/NNTin/pi-forge/issues/116)).

**The POST** carries every value in its body only, never in a URL, with the form's `Origin` and CSRF token. The page
checks each field against the release's entry again, as it resolves the channel then, and writes only the fields that
aren't kept into the rollout, named as in `devices.yaml`: a value sets a setting, and off or none turns it off
([rollouts](../README.md#rollouts)). A field that the entry doesn't allow, or that the page doesn't know, is refused
with `400`, never dropped. The log names the settings set, such as `"settings": ["hostname", "ssh.enabled",
"wifi.password"]`, never a value; a login password is `"password": true`, never its field or its hash. The page can't check the merged settings as a whole, which need the device's secrets
(such as SSH on without keys or password login): the server does, and a rollout that fails shows as *invalid* with its
errors.

### The login password

The page hashes a typed login password at once, as Imager's `cryptPassword` does when it writes a card (Imager v2.1.0,
the pin in `shared/pins.json`), in `shared/imager_password.py`:

- it strips CR and LF, which a pasted password can carry and a login never types;
- for an image whose manifest entry has a `release_date` of 2023-01-01 or later (`osUsesYescrypt`), yescrypt with 16
  salt characters and Imager's parameters, N = 2¹⁴ and r = 8: a hash `$y$jB5$…`;
- otherwise, or without a valid date, sha256-crypt `$5$` with 10 salt characters and the default 5000 rounds;
- the salt characters come from the system CSPRNG (Python's `secrets`), as Imager's from `QRandomGenerator::system()`.

libxcrypt hashes it, through `ctypes` (`crypt_rn`): Python 3.13 has no `crypt` module, and it is the library with
which Raspberry Pi OS and NixOS check a login. Its `crypt_gensalt` can't write Imager's yescrypt setting: its cost
reaches only libxcrypt's own parameter sets (by default `j9T`, N = 2¹² and r = 32), so the page writes the setting as
Imager's bundled `yescrypt_crypt` does, `$y$jB5$` and the 16 salt characters in yescrypt's encoding. The reference test
of [#111](https://github.com/NNTin/pi-forge/issues/111) checks these rules against Imager's own hashes. Alpine has no
libxcrypt, so the control image builds a pinned release of it (4.5.2, checked by its SHA-256) with only these two
methods, and its build checks that a hash of each verifies.

The password is in the POST body only, never in a URL. The page drops it once it is hashed: the rollout holds
`user.password_hash` only, and neither the password nor the hash is ever shown, returned or logged. A refused POST
echoes neither field.

**Reading the release never holds up the page's other actions.** The page resolves the release before it takes the
lock under which it writes, one action at a time: a release that GitHub is slow to answer holds up only that rollout,
never a cancel or a key decision. It then reads the objects again and checks the device again under the lock, so a
rollout is decided on the state as it is then: a device that started installing meanwhile gets no new rollout.

**When the release can't be read**, the page refuses the rollout (`503`, or `409` for a release that can't be
installed) and writes nothing. Without the manifest entry it can't tell which settings the image allows, so any field
it wrote, even the Wi-Fi of [#104](https://github.com/NNTin/pi-forge/issues/104), might be one the server refuses at
arm. And the server can't arm a rollout of a release it can't read either: refusing costs nothing that waiting wouldn't.

### Following one

The page refreshes every 10 s. A rollout shows as:

1. *requested* until the server reads it, within seconds;
2. *armed*: the server answers the Pi's next network boot and asks the agent to reboot;
3. *rebooting* once the agent accepted "reboot for install" at its next poll, within 30 s; or still *armed* with the
   agent's reason, if it refused;
4. *installing* once the installer asked for the install;
5. *done*, *failed*, *superseded* or *invalid*, with its errors.

Each rollout lists the settings it sets: the value of a shown setting, the SSH keys by their fingerprints, "set
with this rollout" for a Wi-Fi passphrase, and "Wi-Fi: none (removed with this rollout)" for a rollout without Wi-Fi. The page reads the rollouts Secret back for this and for the rollouts' state
only.

On the spare Pi 4, a rollout was *rebooting* about 30 s after the click and *done* 8 to 11 minutes later; the new
system's agent reported about a minute after that ([runs](../README.md#runs)).

- **Cancel** removes a rollout that is requested, armed, rebooting or invalid, never one that is installing or later.
  The page decides that from the record it reads; an install that the server hands out between that read and the
  write is cancelled all the same.
- **A new rollout** replaces one that is done, failed, superseded or invalid; cancel one that is requested, armed or
  rebooting first.
- **The settings win.** A new `install_token` in the device settings supersedes the Pi's rollout, done or not: the Pi
  goes back to its settings.
- **Done stays.** A rollout stays in the Secret after it is done, as the Pi's current settings. Don't remove a done
  rollout by hand: the settings' older token would be pending again and the Pi would install its old settings at its
  next reboot.

How the server merges, arms and records rollouts: [rollouts](../README.md#rollouts).

## The agent

`pi-forge-agent` is in every image, Raspberry Pi OS and NixOS, Pi 3 and Pi 4. The images are public, so it is opt-in:

- **Off until you enable it**, by a network install with `agent: {enabled: true}` or by `pi-forge-agent enroll`
  ([enrolling](#enrolling-a-pi)). Until then nothing of it runs, it sends nothing, and the image holds no key or
  setting of it.
- **Its own key.** It makes its ed25519 key on the Pi at its first enroll, readable by root only. The key is approved
  by the install's one-time proof or by you on the page.
- **What it sends**, to the one server it was given, on the LAN. When it enrolls: its public key, the Pi's MACs and
  host name. In each report: the image identity `/etc/pi-forge/image.json`, the board model, each wired and Wi-Fi
  interface by name, whether it is up and its IPv4 address, the EEPROM's boot order, the uptime and the agent's
  version. Never a Wi-Fi network name, and nothing of the Pi's files or of the services it runs.
- **What it does**: reports at boot and then every 5 minutes, and polls for commands every 30 s. Its one command is
  "reboot for install", for an armed rollout, which it refuses off wired Ethernet or without a network-first boot
  order.
- **No internet access and no set clock.** It talks only to the netinstall server's LAN address, opens no listener,
  and the server's one-time challenges, not the Pi's clock, make each request fresh. Tested with the Pi's internet
  blocked and with its clock months behind ([without internet access](../README.md#without-internet-access)).

The agent has no command to turn it off again. Forgetting its key on the page makes the server refuse it from then on;
a network install with the agent off in the settings wipes its key and configuration, and the new system's agent
stays off. Its details and tests:
[the agent](../README.md#the-agent).

## Security model

Two sides, which never talk to each other:

- **Public: the page only**, behind Authentik. It reads no device secret and talks to no Pi.
- **LAN: the network install server**, with the installer's HTTP service and the device API on the node's LAN address,
  port 8067. It is never behind Traefik, a tunnel or a port forward.

### The page behind Authentik

- **Forward-auth.** Traefik asks Authentik about every request, and passes on only a signed-in user's. The page trusts
  only the headers `X-authentik-username` and `X-authentik-groups` (groups separated by `|`) that Traefik adds, and
  requires the group `control.group` or `authentik Admins`. It refuses a request without them, with either twice, or
  without the group. Only `GET /healthz`, for the probes, needs no identity. The headers are safe to trust only because
  nothing but Traefik reaches the pod, by lair's NetworkPolicy. On NNTin's cluster, `X-authentik-*` headers that a
  client sends itself didn't get through, signed out or signed in ([security](../README.md#security)).
- **CSRF.** Every form, the only requests that change anything, needs the `Origin` `https://<control.publicHost>` and
  the form's token: an HMAC of the username with a key that the pod makes at start, so a token is valid for its user
  only and until the pod restarts. Every answer has `Referrer-Policy: same-origin`: under `no-referrer` a browser sends
  the page's own forms with `Origin: null`, which the page refuses ([#107](https://github.com/NNTin/pi-forge/pull/107),
  [the browser's Origin](../README.md#the-browsers-origin)).
- **No scripts.** Every answer has a Content-Security-Policy without scripts, and the page may not be framed.
- **No device paths.** The public host serves the page only: the device API's and the installer's paths get `404`
  there.
- **Least privilege.** One replica, as `nobody` (65534) with a read-only root file system, no privilege escalation,
  every capability dropped, the `RuntimeDefault` seccomp profile, no volume of its own and no `hostNetwork`. Its
  service account may touch only [its objects](#kubernetes-objects), each by name. It reads the release list, and a
  rollout's release with its `SHA256SUMS` and Imager manifests, from GitHub without credentials, and keeps each for
  5 minutes.
- **Logs.** One JSON line per request with the method, path, status and user, and one per change: the key and its
  decision, or the device, image, channel and release of a rollout, with the names of the settings it sets
  (`"settings": [...]`), and `"password": true` when it sets a login password. No token, login password, password
  hash, Wi-Fi passphrase, SSH key or other setting's value.

### The device API on the LAN

- **LAN only.** The server answers clients of the chart's `subnet` only, and the node's host firewall allows port 8067
  from the LAN only; pods can't reach it either ([trust](../README.md#trust)).
- **Signed challenges.** Every request but the challenge itself carries the device's ed25519 public key and its
  signature over the method, the path, the body's hash and a challenge from the server. A challenge is valid once and
  for 60 s by the server's clock: a replayed, unknown or expired challenge, or a wrong signature, gets `401`.
- **Approved keys only.** An unknown, pending or rejected key may only enroll; reports and commands need an approved
  key. A key is approved by the owner on the page or by its install's one-time enrollment proof, of which the server
  keeps only the SHA-256 and which works once. A key keeps the MACs of its first enrollment, so it can't claim another
  Pi later. A rejection always wins.
- **Nothing secret in it**, either way, but the proof, which the server never stores or logs.

The protocol: [the device API](../README.md#the-device-api).

The installer's part of the service is weaker by design: any LAN client that knows a device's MAC can read its
cloud-init files, password hash and Wi-Fi passphrase included, and the install token protects only the reports. The LAN
is trusted; see [trust](../README.md#trust).

### Kubernetes objects

All in the namespace `pi-forge`; `<release>` is the Helm release, `netinstall` on NNTin's cluster. Each has one writer:

| Object | Kind | Written by | Read by | Holds |
| --- | --- | --- | --- | --- |
| `pi-forge-devices` (the chart's `devicesSecret`) | Secret | the owner, with `netinstall_devices.py apply` | server | [The device settings](../README.md#the-device-settings): password hashes, Wi-Fi passphrases, SSH public keys, install tokens |
| `<release>-installed` | ConfigMap | server | page | The install record: per device the install token's SHA-256, attempts, what was installed, the rollout's state and the agent's answer, an enrollment proof's SHA-256 |
| `<release>-devices-view` | ConfigMap | server | page | Per device: host name, image, channel, disk, agent on or off, valid, and the shown Imager settings, the Wi-Fi SSID included; of the password hash, the passphrase and the SSH keys only whether they are set and the keys' fingerprints; no secret ([the device view](../README.md#the-device-view)) |
| `<release>-agents` | ConfigMap | server | page | Per key: public key, MACs, host name, enrollment time, last report |
| `<release>-approvals` | ConfigMap | page | server | Key fingerprints, approved or rejected |
| `<release>-rollouts` | Secret | page | server, and the page for its own state | Per device: image, channel, `install_token`, and optionally `wifi`, `user.password_hash` and any other supported Imager setting ([rollouts](../README.md#rollouts)) |

- **The page never reads `pi-forge-devices`**: it has no right to. It is the only part reachable from the internet, and
  that Secret holds every device's secrets.
- **Each by name.** The server's service account may get and update the record, the view and the agents, and get the
  approvals and the rollouts. The page's may get the view, the record and the agents, and get and update the
  approvals and the rollouts. Neither may create, list, watch or delete anything; the chart creates these objects,
  all but `pi-forge-devices` ([the chart](../README.md#the-chart)).
- **The record, the view and the agents hold no secret**: hashes of the tokens and proofs, never the values. The
  agents hold public keys by design, which the page doesn't show.
- **Who else.** Anyone who may read Secrets in the namespace, or deploy to it, can read the device settings and the
  rollouts. Give that access to trusted people only.

### The secrets the page handles

The page handles three device secrets, each write-only: the Wi-Fi passphrase
([#104](https://github.com/NNTin/pi-forge/issues/104)), the login password
([#118](https://github.com/NNTin/pi-forge/issues/118)), and that password's hash, the only form in which it is kept.

- **They travel only in the form's POST body**, and their fields are always empty.
- **The passphrase** goes into the rollouts Secret as typed. **The login password** is hashed at once, as Imager does
  ([the login password](#the-login-password)), and dropped: the rollouts Secret holds only `user.password_hash`, and
  the hash is kept as secret as the password.
- **Never shown, returned or logged**: a rollout shows each as "set with this rollout", the device view as set or
  not, and the log says `"password": true` at most. A refused POST echoes none of them.

The page reads the rollouts Secret back only for the rollouts' state and the settings they set. It still never reads
`pi-forge-devices`.

**The page shows the Wi-Fi network's name** (SSID), pre-filled from the device view and in a rollout's settings
([#113](https://github.com/NNTin/pi-forge/issues/113), [#117](https://github.com/NNTin/pi-forge/issues/117)): this
reverses that part of #104, which kept it off the page. SSH public keys, which the rollout form also takes, are no
secret, but the page shows them by their fingerprints only. The server merges the rollout's `wifi` over the device
settings' and writes it into the new system's `network-config`, like the settings' own Wi-Fi.

## What was tested

[#90](https://github.com/NNTin/pi-forge/issues/90), on 2027-01-01, against the live deployment at
`pi-forge.nntin.xyz`, on one spare Raspberry Pi 4 Model B Rev 1.1 with bootloader 2025-12-08, installing onto its SD
card: [control page test on the spare Pi 4](../README.md#control-page-test-on-the-spare-pi-4), with every measurement.

- **LAN:** network installs with the agent on and off, rollouts from the page to three images, a rollout superseded by
  the settings, the page's view of a wiped system.
- **Enrolling over SSH**, on an install with the agent off, whose cloud-init was exactly Imager's.
- **Without internet access**, blocked on the Pi: reports, enrolling by hand and rollouts.
- **Wi-Fi only**, with the Ethernet cable unplugged: reports over Wi-Fi, the page's refusal, the agent's refusal of a
  forced rollout, and a reboot that booted the installed system.
- **Wi-Fi from a rollout**, from the owner's browser.
- **Security:** the device API's refusals, the page's `404` for device paths, Authentik's refusal without the group,
  also with client-sent `X-authentik-*` headers, and no secret in the page, the logs or the ConfigMaps.

**Not tested:**

- a Raspberry Pi 3, with the agent or on the page: only the emulated Pi 3 of the [boot test](../../README.md#boot-test);
- a Pi actually flashed with Imager: no physical access;
- a cold power-on, another switch or router, a 100 Mbit/s link, another Pi 4, and more than one Pi
  ([missed network boots](../README.md#missed-network-boots));
- `disk: usb`, the `latest` channel and a power cut during an install ([tested hardware](../README.md#tested-hardware));
- enrolling by the install's proof without internet access;
- the page or port 8067 from outside the home network;
- browsers other than the owner's and the test's Chrome.

The unit tests, the chart's tests and the container tests of the page, including forms posted from Chrome:
[tests](../README.md#tests).

## The code

`pi_forge_control.py serve` runs the page; `control_state.py` reads and writes the objects with the server's
`kube_api.py`, `install_state.py`, `agents.py`, `rollouts.py`, `devices_view.py` and `releases.py`,
`rollout_form.py` makes the rollout form from the registry and reads its POST, hashing a login password with
`shared/imager_password.py` and `shared/libxcrypt.py`, and `control_web.py` serves it. `browser/check.py` posts the page's forms from Chrome in the container test. The image
build copies the server's modules:
`docker build --build-context server=netinstall/server --build-context shared=shared netinstall/control`.
