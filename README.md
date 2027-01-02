# pi-forge

Public 64-bit images for Raspberry Pi 3 Model B v1.2 and Pi 4, with a 32 GB
or larger microSD card.

> **Disclaimer:** [NNTin/ao](https://github.com/NNTin/ao) is based on
> [OrchestratorInc/agent-orchestrator](https://github.com/OrchestratorInc/agent-orchestrator),
> is meant for NNTin's personal use, and adds Authentik. It is not an official
> Orchestrator release.

- **pi-forge AO**: Raspberry Pi OS Lite with the NNTin AO ARM64 host bundle and
  a local-only systemd service. The AO source revision is recorded in the
  release.
- **pi-forge EMEET**: Raspberry Pi OS Lite with emeet-pixyd for the EMEET PIXY
  camera, without AO (see [EMEET camera](#emeet-camera-on-raspberry-pi-os)).
- **pi-forge NixOS AO**: NixOS with the same NNTin AO host bundle and a
  local-only systemd service (see [NixOS images](#nixos-images)).
- **pi-forge NixOS EMEET**: NixOS with emeet-pixyd and
  [emeet-onvif-bridge](https://github.com/NNTin/emeet-onvif-bridge), an ONVIF
  camera for Frigate (see [NixOS images](#nixos-images)).
- **Raspberry Pi OS Lite (64-bit)**: the plain OS. pi-forge does not build it;
  the Imager repository lists Raspberry Pi's official entry, which downloads
  straight from Raspberry Pi.

pi-forge does not publish a plain NixOS image. The official one is described in
the [NixOS wiki](https://wiki.nixos.org/wiki/NixOS_on_ARM/Raspberry_Pi); it has
no cloud-init, so it ignores the Wi-Fi, user and SSH settings from Imager.

Every image says which one it is in `/etc/pi-forge/image.json`: its name, the
release it was built for (a `v*` tag or `nightly`), the pi-forge commit and the
build time, for example

```json
{"built": "2026-12-31T02:41:07Z", "commit": "12ccb25…", "name": "pi-forge-nixos-ao-rpi4", "release": "nightly"}
```

It is the same on every device that runs the image.

Every image also has `pi-forge-agent`, which reports the Pi to the [network
install](#network-install) server on the LAN and reboots it for an install
when the control page asks. It is **off** until you enable it, with a network
install that sets `agent: {enabled: true}` or with
`sudo pi-forge-agent enroll http://<server>:8067`: until then nothing of it
runs, and the image holds no key or setting of it. Each device makes its own
key. See [The agent](netinstall/control/README.md#the-agent).

The images contain no device credentials, Wi-Fi configuration, SSH private
keys or tunnel credentials. Configure a unique username, Wi-Fi and SSH public
key using Raspberry Pi Imager when flashing. Do not use shared passwords or
publish customized images. The first release is a prerelease until tested on
each supported model.

## Flashing with customization

1. Install a current Raspberry Pi Imager 2.x. Under **App Options → Content
   Repository → Use custom URL**, enter the permanent manifest URL:
   `https://nntin.xyz/pi-forge/imager/pi-forge-combined.rpi-imager-manifest`.
   Apply and restart Imager if prompted. Alternatively launch
   `rpi-imager --repo https://nntin.xyz/pi-forge/imager/pi-forge-combined.rpi-imager-manifest`.
2. Select your Pi model and an image from the OS list: pi-forge AO, pi-forge
   EMEET, pi-forge NixOS AO, pi-forge NixOS EMEET or Raspberry Pi OS Lite
   (64-bit). pi-forge entries carry the release version in their name. Do
   **not** select the downloaded `.img.xz` using **Use custom**: this bypasses
   the metadata needed for customization.
3. Configure a unique hostname, a user with a password, Wi-Fi, and SSH with
   your public key in Imager's customization screens before writing. Pi 3
   Model B requires 2.4 GHz Wi-Fi. Protect the card and any customized
   configuration.

**A user and a password are required.** The pi-forge images have no default
login, so their manifest entries declare `user_required`, as Raspberry Pi does
for its own images ([pi-forge#114](https://github.com/NNTin/pi-forge/issues/114)):
Imager writes a pi-forge image only with a user name and a password, even if
you sign in with an SSH key only. Releases before this change don't declare it,
and the website leaves them as they were.

With Imager 2.0.11 and later, sudo asks for the login user's password unless
you tick **Enable passwordless sudo** on the user screen. The pi-forge entries
offer that option; Raspberry Pi's own Lite entry decides for itself. This
follows from Imager's source. The [boot test](#boot-test) checks both choices
in an emulated first boot of the Raspberry Pi OS images; neither has been
tested on a flashed Pi.

**Interfaces and USB gadget: Raspberry Pi OS only.** On the pi-forge AO and
EMEET images, Imager's interfaces screen turns on I2C, SPI, 1-Wire and the
serial port, and, on a Pi 4, the USB gadget (Ethernet over the USB-C port).
Imager writes them to the `rpi:` section of the `user-data`, which only
Raspberry Pi OS applies: its cloud-init module `cc_raspberry_pi` sets them with
`raspi-config` and `rpi-usb-gadget` on the first boot, then restarts the Pi for
the firmware to apply `config.txt`. NixOS has neither, so the NixOS entries
don't declare these capabilities and Imager doesn't offer them there. The
boards' entries declare what each can do: the Pi 4 `i2c`, `spi`, `onewire`,
`serial` and `usb_otg`; the Pi 3 Model B the same without `usb_otg`, as its USB
ports are host ports only. Neither declares `serial_on_console_only`: on any
board but a Pi 5, `cc_raspberry_pi` turns the UART on with the console, so
Imager's serial choices are "Console & Hardware" and "Hardware".

The images patch one line of the cloud-init that Raspberry Pi's archive ships
(25.2-1~bpo13+1+rpt20): `cc_raspberry_pi` allows `rpi-usb-gadget on` 120 s,
not 15 s. With 15 s the command can time out on the first boot
([rpi-imager#1403](https://github.com/raspberrypi/rpi-imager/issues/1403)), and
the module then fails before it sets the interfaces, and doesn't restart the
Pi. Upstream cloud-init allows 30 s since
[cloud-init#6823](https://github.com/canonical/cloud-init/pull/6823); that was
too short for the AO image's first boot in the boot test's emulated Pi 3, and
`rpi-usb-gadget` 1.0.6 alone may wait 15 s on NetworkManager. The patch is
`os/raspios/stage-common/00-patches`; the build fails once it no longer
applies, that is once the archive's cloud-init changes that line.

What was tested: each image's check that it has `raspi-config`,
`rpi-usb-gadget` and a cloud-init that runs `cc_raspberry_pi`, and a
[boot test](#boot-test) with every interface, serial "Console & Hardware" and
the USB gadget, in QEMU's emulated Pi 3 Model B. It checks, after the restart,
what `cc_raspberry_pi` changed (`raspi-config`'s view, `dtparam=i2c_arm=on`,
`dtparam=spi=on`, the `w1-gpio` overlay, `enable_uart=1`, the serial console in
`cmdline.txt`, and the gadget's state). What was not tested: any of it on a Pi
or with Imager itself, devices on the buses, serial traffic, and a USB host
seeing the gadget. The emulated board has none of the buses and applies none of
the overlays.

The [pi-forge website](https://nntin.xyz/pi-forge/) updates the manifest to the
newest published pi-forge release, including prereleases, and refreshes the
official Raspberry Pi OS Lite entry weekly. Imager downloads the selected image
and verifies its decompressed SHA-256. First boot still needs hardware testing.

## Network install

A Raspberry Pi 4 on wired Ethernet can also get a pi-forge image over the LAN,
without Imager: a server pod on a Kubernetes node of the same LAN segment
writes the image and the device's settings, the cloud-init files Imager would
write, to the Pi's SD card or USB drive. It was tested on one Pi 4, onto its SD
card; Raspberry Pi 3 is not supported. Requirements, the boot order, the device
settings, the Helm chart and the known limitations are in
[netinstall/README.md](netinstall/README.md).

The [control page](netinstall/control/README.md), behind Authentik, lists the
pi-forge Pis on the LAN, with the image each runs, its links and its last
check-in, and rolls out new images to the Pi 4s that can be network installed.
A rollout wipes the disk, AO's data in `/var/lib/ao` included. Its guide covers
provisioning the device settings, enrolling Pis, rollouts, the agent and the
security model; it was tested on one Pi 4, over LAN, on Wi-Fi only and without
internet access.

## Website

`site/` holds the website. `site/build.py` verifies the newest published release
and writes the Imager manifests and `release.json`. [Astro](https://astro.build)
renders the MDX pages in `site/src/pages/`, which hold the page text, from that
file. With Node (version in `site/.nvmrc`) and a signed-in `gh`, run from the
repository root:

```sh
(cd site && npm ci)
python3 -m unittest discover -s site -p 'test_*.py'
python3 site/build.py site/generated
(cd site && npm run build)
```

The home page's feature table is `site/features.json`: one row per shipped
feature, one cell per board and operating system (`✓` included by default, `○`
optional, chosen in Raspberry Pi Imager, `–` not available). The website reads
it from the tag of the release it shows, not from `main`, so a change shows
with the next release, and a release whose tag has no such file shows no
table. Update it in the pull request that changes an image's features.

The result is in `public/` and is served under `/pi-forge/`. One test measures
the pages at 320 px width in Chrome or Chromium (set `CHROME` if it is not on
`PATH`); without a browser it is skipped, except in CI, where it fails.

The **Deploy website** workflow (`.github/workflows/pages.yml`) builds and
deploys the site on pushes to `main`, by hand and weekly. A release deploys
when its image workflow run for the tag push succeeds (`workflow_run`); the
workflow publishes with `GITHUB_TOKEN`, which starts no `release` event. A
release published by hand with a personal token deploys through
`release: published`. Pages runs for pull request, manual or nightly image
runs are skipped, and the site never shows the [nightly](#nightly-prerelease). The Raspberry Pi OS Lite entry is Raspberry Pi's official one, fetched
at every build, so it changes on Raspberry Pi's schedule, not with pi-forge
releases; the weekly run keeps it current.

## Building and releases

Push a `v*` tag to run the **Build Raspberry Pi images** workflow
(`.github/workflows/images.yml`) and publish a prerelease with both OS families:
the compressed pi-forge AO, pi-forge EMEET, NixOS AO and NixOS EMEET images, an
Imager manifest for each family and SHA-256 checksums. Pull requests run the
checks of both OS families, but build no image and no AO bundle and publish
nothing. The Raspberry Pi OS build uses the official pi-gen ARM64 stages and an
ARM64 GitHub-hosted runner. The AO bundle contains the fork-built daemon, ACP
runtime and tmux. The workflow builds it once, for both OS families.

The GitHub release includes exact source revisions. Verify the SHA-256 checksum
before flashing. Each compressed image must be smaller than 2 GiB.

### Pipeline

`images.yml` has the jobs both OS families share: `source` decides what the
run builds and publishes, `release-notes` checks the notes, `ao` builds the AO
bundle from NNTin/ao and `release` publishes. In between it calls
`.github/workflows/build-os.yml` once per OS, which has the same four jobs for
Raspberry Pi OS (`raspios`) and NixOS (`nixos`):

| Job | What it does |
| --- | --- |
| `check` | Runs the unit tests and the checks of the OS, and reads the build matrix. Raspberry Pi OS: shellcheck on the scripts and workflow steps, and the tests of `pi-forge-agent`, also against the server's device API. NixOS: the pins against the flake, the evaluation of every image and the VM tests. |
| `build` | One job per image: writes its [identity](#shared-code), builds the image with it and with `pi-forge-agent` (Raspberry Pi OS: built with Go in the job; NixOS: by the flake), and uploads it once, with its checksum line, as the artifact `image-<os>-<image>`. |
| `verify` | One job per image: downloads it and runs `os/<os>/verify-image.sh`, which also checks that the identity names the image, the run's tag and its commit, and that `pi-forge-agent` is a static ARM64 program that is off, with no state in the image. Raspberry Pi OS: also boots the image in QEMU (see [Boot test](#boot-test)). |
| `package` | Writes the Imager manifest of the OS and its part of `SHA256SUMS`, as the artifact `package-<os>`. |

The images of an OS are the entries of `os/<os>/matrix.json`: for Raspberry Pi
OS the variants `ao` and `emeet`, each built by its own pi-gen run (Raspberry
Pi OS Lite and the stage of the variant) and each for Pi 3 and Pi 4; for NixOS
the boards `rpi3` and `rpi4` with each variant. What differs between the OSes
is in the composite actions `os/<os>/actions/{check,build,verify,package}`,
which take the same inputs for both. The `release` job merges the two
`SHA256SUMS` parts and the line of `AO_REVISION` into `SHA256SUMS` and
publishes only if the result is exactly the expected set of assets.

| Run | Jobs of each OS | Publishes |
| --- | --- | --- |
| Pull request | `check` of both OSes | nothing |
| Manual run with an image family | all four, for the OSes of the family | nothing |
| `v*` tag push | all four, both OSes | the release of the tag |
| Schedule, or manual run with **nightly** | all four, both OSes | `nightly`, on the default branch only |

### Shared code

`os/raspios/` and `os/nixos/` hold what one operating system needs, `shared/`
what both need:

- **Pins.** `shared/pins.json` holds the NNTin/ao commit of the AO bundle, the
  pi-gen commit, and the emeet-pixyd commit of
  [NNTin/emeet-pixyd](https://github.com/NNTin/emeet-pixyd) with its version
  label (see [Updating the emeet-pixyd pin](#updating-the-emeet-pixyd-pin)).
  The workflow and the scripts read it with
  `python3 shared/pins.py get NAME.FIELD`, for example `get ao.revision`. Nix
  cannot read a flake input from a file, so the emeet-pixyd commit is also in
  `os/nixos/flake.nix` and `flake.lock`; `python3 shared/pins.py check` fails
  when they differ, and CI runs it.
- **Service settings.** `shared/services.json` holds what both operating
  systems set for the AO and emeet-pixyd services: accounts, port, listen
  address, `PATH`, `ExecStart`, restart policy and when they start. The NixOS
  modules read it with `builtins.fromJSON`. The workflow renders the Raspberry
  Pi OS units from it with `os/raspios/render-unit.py` and the templates
  `os/raspios/*.service.in`, which hold what only Raspberry Pi OS sets.
- **Imager's cloud-init files.** `shared/imager_cloudinit.py` writes the
  `user-data` and `network-config` that Raspberry Pi Imager writes for a
  hostname, a user, SSH keys, passwordless sudo, Wi-Fi, time zone and
  keyboard layout. The Raspberry Pi OS boot test and the network install
  ([netinstall/README.md](netinstall/README.md#the-device-settings)) both use
  it.
- **Image identity.** `shared/image_identity.py` writes and checks
  `/etc/pi-forge/image.json`. The build job of `build-os.yml` writes it for
  its image, with the run's tag (`v0.0.0-test` for a run that publishes
  nothing) and commit; Raspberry Pi OS installs it with the sub-stage
  `os/raspios/stage-common`, which every variant's stage gets, and NixOS
  takes it as the flake input `image-identity`. It holds those four fields
  and nothing else.
- **Image checks.** `os/raspios/verify-image.sh` and
  `os/nixos/verify-image.sh` check a built image as root. Both source
  `shared/image-checks.sh` for the checks every image must pass: under 2 GiB,
  no credentials, SSH host keys or machine ID, the image identity of the
  image, the run's tag and commit, AO only in the AO images and emeet-pixyd
  only in the EMEET images. Both also check that `vcgencmd` is there.
- **Udev rules.** `os/raspios/70-emeet-pixy.rules` is a copy of the rules that
  emeet-pixyd's NixOS module sets on the NixOS images. The flake check
  `emeet-udev-rules` fails when the two differ.

Run the unit tests of `shared/`, `os/` and `netinstall/` with one command;
the tests of `shared/`, the NixOS tests and the chart's need PyYAML. A second command runs shellcheck on the shell scripts in `os/` and
`shared/` and on the `run:` script of every workflow and action step:

```sh
python3 shared/run-tests.py
python3 shared/lint-shell.py
```

### Boot test

The `verify` job of each Raspberry Pi OS image also boots the image in QEMU
with `os/raspios/boot-test.py`
([pi-forge#48](https://github.com/NNTin/pi-forge/issues/48)), as the VM tests
do for NixOS. It runs three boot tests, each from a fresh copy, with the
`user-data` and `network-config` that Raspberry Pi Imager 2.x writes for a
hostname, a user, an SSH public key and a Wi-Fi network: once with **Enable
passwordless sudo** ticked, once without, and once with it and the `rpi:`
section of every interface, serial "Console & Hardware" and the USB gadget
(`--interfaces`, [pi-forge#114](https://github.com/NNTin/pi-forge/issues/114)).
The key pair is generated for each boot. After the first boot the script logs
in over SSH with that key and checks, as the login user:

- the login and the hostname;
- `sudo -n`: it runs as root without a password, or asks for one, as chosen;
- the SSH host keys: the image has none, and the keys sshd presents are those
  the first boot wrote to `/etc/ssh`;
- pi-forge AO: `ao.service` is active, has not restarted, and runs the daemon
  of the pinned NNTin/ao commit, the one in `AO_REVISION`;
- pi-forge EMEET: one emeet-pixyd runs, as `emeet-pixyd.service` of the `pixy`
  account's user manager, and answers on `127.0.0.1:8090`. No camera is
  attached, so this shows that the service started, not that a camera works;
- with passwordless sudo, `pi-forge-agent`: after the first boot it is off,
  has no state and has sent nothing. The script serves the network install
  server's device API with fakes behind it
  (`netinstall/server/fake_device_api.py`) on the runner, which the guest
  reaches at `10.0.2.2`; `sudo pi-forge-agent enroll` enrolls with it, the
  script approves the key, and the agent's report must have the guest's
  `/proc/device-tree/model`, its image identity and its wired link;
- with `--interfaces`, what `cc_raspberry_pi` set on the first boot. It
  restarts the guest once it has applied the `rpi:` section; QEMU runs with
  `-no-reboot`, so the restart ends it, and the script boots the card again
  with the `cmdline.txt` the first boot left, as the firmware would, and runs
  the checks in that boot. Before the first boot the image's `config.txt` must
  have none of the section's lines. After it: cloud-init's semaphore of the
  module, `raspi-config nonint get_i2c`, `get_spi`, `get_onewire`,
  `get_serial_cons` and `get_serial_hw`, the lines `dtparam=i2c_arm=on`,
  `dtparam=spi=on`, `dtoverlay=w1-gpio` and `enable_uart=1` in `config.txt`,
  `console=serial0,115200` in `cmdline.txt`, and the USB gadget: `rpi-usb-gadget
  status`, its `dtoverlay=dwc2,dr_mode=peripheral`, its gadget module in its
  module list (`g_ether` in 1.0.6, trixie's package, `libcomposite` from 1.1.0)
  and its units enabled. `config.txt` is read as the emulated board's firmware
  reads it: lines before any filter or under `[all]` or `[pi3]`, not, for
  example, the Compute Module 5's `dtoverlay=dwc2,dr_mode=host` under `[cm5]`.
  It doesn't check that the board has those buses: the
  script passes the device tree without the overlays `config.txt` names, and the
  emulated Pi 3 Model B has no USB device controller (`cc_raspberry_pi` forces
  `rpi-usb-gadget` on for any board). If cloud-init finishes and the guest
  doesn't restart, the test fails with `cloud-init status --long` and the lines
  of `/var/log/cloud-init.log` about the module, instead of waiting for the
  time limit.

Every step has a time limit, and so has each boot test as a whole (40
minutes, 60 with `--interfaces`, which boots twice): a boot that hangs fails
the job
([pi-forge#31](https://github.com/NNTin/pi-forge/issues/31)). The job log has
the serial console of the guest, and the run summary how long each boot took.

**This is an emulated boot, not a test on hardware.** GitHub's
`ubuntu-24.04-arm` runners have no KVM, so QEMU emulates the processor, and one
boot with its checks takes 6 to 12 minutes, depending on the runner. The
machine is QEMU's `raspi3b`, a Raspberry Pi 3 Model B. QEMU emulates no
Raspberry Pi firmware, so the script does the firmware's part: it reads
`kernel8.img`, `bcm2710-rpi-3-b.dtb`, `initramfs8` and `cmdline.txt` from the boot partition and passes them to QEMU. The kernel,
its modules, the initramfs and everything after it are those of the image. To
`cmdline.txt` the script adds the serial console of a Pi 3 (`ttyS0`, as
`enable_uart=1` gives it), which is the test's log, and two switches that keep
the initramfs and systemd from starting the watchdog: QEMU has no watchdog
timer and resets the machine when one is started.

In 3 of 16 emulated boots, `systemd-logind` never connected to the system bus: every login then waits 25 seconds, and the `pixy` user manager
fails, emeet-pixyd with it. Restarting logind in such a guest repairs both, so
the files of the image are not the cause; why logind and dbus-daemon miss each
other is not known, and neither is whether it can happen on a Pi. The script
checks for it right after the first login. It then discards the boot, says so
in a warning, and boots the image once more from a fresh copy, which takes
about as long again. If logind is missing in that boot too, the test fails.

The test shows nothing about a Pi 4 (the runners' QEMU 8.2 has no `raspi4b`),
the firmware and what it makes of `config.txt`, Wi-Fi, Bluetooth, HDMI, the watchdog or a
camera, and nothing about the speed of a real Pi.

### Nightly prerelease

The same workflow also publishes a rolling prerelease with the tag `nightly`,
titled **pi-forge nightly**
([pi-forge#41](https://github.com/NNTin/pi-forge/issues/41)). It is built every
day from the head of the repository's default branch (looked up at run time,
currently `main`), not from a release tag. It contains the same images and assets as a
tagged release, built by the same jobs from the same pins and AO bundle:
`SHA256SUMS`, `AO_REVISION` and both Imager manifests, whose download URLs are
under `releases/download/nightly/`. Its notes name the source commit and the
build date and list the commits since the newest `v*` release; there is no
`releases/nightly.md`.

The nightly is untested and unversioned. Only the newest one exists: each new
nightly deletes the previous release and its tag and publishes them again, but
only once every image has built and been verified, and after the new assets are
uploaded. A failed run leaves the previous nightly in place. A run whose commit
the published nightly already has ends without building. Nightly runs queue one
behind another, so two never publish at once. The nightly is never marked
Latest, and neither the website nor the Imager repository offers it; use a `v*`
release unless you want to try the newest changes.

To start one by hand, run the workflow with **nightly** ticked. Only a run on
the default branch publishes; on any other branch it builds every image and
publishes nothing, which tests the build.

### Building emeet-pixyd

The **Build emeet-pixyd** workflow (`.github/workflows/emeet-pixyd.yml`,
[emeet-onvif-bridge#16](https://github.com/NNTin/emeet-onvif-bridge/issues/16))
builds emeet-pixyd natively from one commit of a repository, on
`ubuntu-24.04-arm` for linux/arm64 and on `ubuntu-24.04` for linux/amd64. The
image workflow calls it once per run with the pinned commit of
`shared/pins.json`: the Raspberry Pi OS EMEET image installs its linux/arm64
binary, after checking that the binary reports the pinned label. The NixOS
images build the same commit from source with their flake. The **Pin
emeet-pixyd** workflow calls it too, and other repositories' CI can call it for
a daemon built from a branch or a fork.

Inputs: `repository` (default `NNTin/emeet-pixyd`), `ref` (a branch, tag or
commit; empty for the repository's default branch) and `version` (the label the
binary reports; empty for `git describe --tags --always` of the commit). It
builds like the upstream release: a static binary (`CGO_ENABLED=0`) with
`-trimpath`, `-s -w` and that version in `main.buildVersion`. The image workflow
passes the pinned label as `version`. Each runner
uploads the artifact `emeet-pixyd-linux-ARCH-SHA` (ARCH `arm64` or `amd64`, SHA
the full commit), kept for 14 days, with:

- `emeet-pixyd`, the binary;
- `openapi.json`, the API description that this binary served;
- `LICENSE`, the licence of that commit, which the image installs as
  `/usr/share/doc/emeet-pixyd/copyright`.

Before the upload, each job smoke-tests the binary: `emeet-pixyd --version` must
print the version, and the daemon, started on a runner without a camera, must
serve `/openapi.json` on loopback within about 30 seconds, with that version and at
least one path. The daemon serves its API while it looks for a camera. Nothing
else of the daemon is tested, and nothing with a camera.

A pull request that changes the workflow runs it with the defaults. Start it by
hand under **Actions → Build emeet-pixyd → Run workflow** (once it is on the
default branch), or call it from another repository:

```yaml
jobs:
  emeet-pixyd:
    uses: NNTin/pi-forge/.github/workflows/emeet-pixyd.yml@main
    with:
      repository: NNTin/emeet-pixyd   # optional
      ref: my-branch                  # optional
  test:
    needs: emeet-pixyd
    runs-on: ubuntu-24.04-arm
    steps:
      - uses: actions/download-artifact@v8
        with:
          name: ${{ needs.emeet-pixyd.outputs.artifact-arm64 }}
          path: emeet-pixyd
      # Artifacts do not keep the executable bit.
      - run: chmod +x emeet-pixyd/emeet-pixyd && emeet-pixyd/emeet-pixyd --version
```

The called workflow needs no secrets and only `contents: read`. Its outputs are
`sha`, `version`, `artifact-arm64` and `artifact-amd64`. Pin `@main` to a commit
of pi-forge for a reproducible call.

### Updating the emeet-pixyd pin

Every EMEET image builds emeet-pixyd from one commit of
[NNTin/emeet-pixyd](https://github.com/NNTin/emeet-pixyd), our fork of
LarsArtmann/emeet-pixyd
([#69](https://github.com/NNTin/pi-forge/issues/69)), so
`emeet-pixyd --version` is the same on all of them. The fork makes no releases
and gets no tags from pi-forge: pi-forge keeps the pin. `shared/pins.json` holds
`emeet-pixyd.repository` (`NNTin/emeet-pixyd`), `emeet-pixyd.commit` (the full
SHA) and `emeet-pixyd.version`, the label `git describe --tags --always` gives
that commit, such as `v0.7.0-721-g4a4352d`. Both images' binaries report it:
the Raspberry Pi OS build checks it, the NixOS package
(`os/nixos/packages/emeet-pixyd.nix`) sets it, the flake check
`emeet-pixyd-version` runs it, and both `verify-image.sh` scripts start the
binary in the image and compare it with the pin. The label is fixed when the
pin is made: image builds pass it to **Build emeet-pixyd** as `version` and never
run `git describe`, so a tag the fork gets later does not break them.

To pin another commit, run **Actions → Pin emeet-pixyd → Run workflow**
(`.github/workflows/emeet-pixyd-pin.yml`) on `main`, with a branch or commit of
the fork as `ref` (default `master`). The workflow:

1. resolves the ref to one commit, builds it for linux/arm64 and linux/amd64
   and smoke-tests both binaries, with **Build emeet-pixyd**;
2. writes that commit and its label to `shared/pins.json` and
   `os/nixos/flake.nix` (`python3 shared/pins.py set-emeet-pixyd COMMIT LABEL`),
   locks it in `flake.lock` (`nix flake update emeet-pixyd`) and fails unless
   `python3 shared/pins.py check` passes and only those three files changed;
3. as the pi-forge pin GitHub App, pushes the branch `emeet-pixyd-pin/SHA` and
   opens a pull request with them against the branch it ran on, listing the
   fork's commits since the previous pin;
4. on the default branch, turns on auto-merge (squash) for it, provided the
   branch requires status checks: the pull request merges itself once its
   required checks have passed.

Merging that pull request is the update. Nothing is written to the fork. A
pull request that changes the workflow or `shared/pins.py` runs it without
opening anything and without the App.

The App opens the pull request because GitHub starts no workflow for a pull
request opened with `GITHUB_TOKEN`; one opened by the App gets its CI like any
other. CI checks the pins and the flake: the NixOS checks build the new commit
from source for x86_64 and run the VM tests with it. It builds no image and no
Raspberry Pi OS binary: for that, run **Build Raspberry Pi images** on the pull
request's branch with the image family `both` and **nightly** unticked, which
publishes nothing.

Without required status checks on the default branch, auto-merge would merge
before CI has run, so the workflow then leaves the pull request open with a
warning. On any other branch it never merges.

What the workflow needs:

- A GitHub App installed on this repository only, with the repository
  permissions **Contents: Read and write** and **Pull requests: Read and
  write** (and the mandatory **Metadata: Read-only**), no webhook. The workflow
  asks for a token with only those two write permissions.
- The repository variable `PIN_APP_CLIENT_ID`, the App's client ID, and the
  repository secret `PIN_APP_PRIVATE_KEY`, a private key of the App.
- For auto-merge: **Allow auto-merge** in the repository settings, and a branch
  ruleset (or protection rule) on the default branch that requires the status
  checks of the image workflow's pull request run.

## AO usage

This applies to pi-forge AO and pi-forge NixOS AO. The AO service runs as the unprivileged `ao` system account with its data in
`/var/lib/ao`. Check it with `sudo systemctl status ao` and inspect logs with
`sudo journalctl -u ao`. The binary is `/opt/ao-host/resources/daemon/ao`.
Remote listener activation, Authentik and Cloudflare setup are not automated
yet; a healthy local daemon alone does not establish client connectivity. Do not
expose an AO listener until it is configured and authenticated.

Back up `/var/lib/ao` before replacing a card or upgrading. An image reflash
overwrites the card and therefore destroys its data.

Remote provisioning is future work.

## EMEET camera on Raspberry Pi OS

emeet-pixyd runs as a systemd user service of the locked `pixy` account, which
starts at boot. Do not use this name for the login user in Imager. The daemon
does not check for updates and does not switch camera modes on its own.

Its web page has no authentication and listens on the Pi's `127.0.0.1:8090`
only. Enable SSH in Imager, forward the port from your computer and open
<http://localhost:8090>:

```sh
ssh -L 8090:127.0.0.1:8090 user@pi
```

On the Pi, `sudo journalctl _SYSTEMD_USER_UNIT=emeet-pixyd.service` shows the
logs. To use the command line client, point it at the service's socket:

```sh
sudo -u pixy env EMEET_PIXYD_STATE_DIR="/run/user/$(id -u pixy)/emeet-pixyd" emeet-pixyd status
```

The image has not been tested with a real camera or Raspberry Pi.

## NixOS images

The **Build Raspberry Pi images** workflow builds board-specific NixOS AO and
NixOS EMEET images for Pi 3 Model B v1.2 and Pi 4. The AO images bundle the
NNTin AO host, the EMEET images emeet-pixyd for the EMEET PIXY camera, built
from source from the pinned commit of
[NNTin/emeet-pixyd](https://github.com/NNTin/emeet-pixyd). The NixOS Base configurations are only evaluated and used by the
first-boot test. A manual run builds the Raspberry Pi OS images by default;
choose the `nixos` or `both` image family to build the four NixOS images. Each
image and its checksum line are in the workflow artifact
`image-nixos-<image>`; use one only when its "Verify" job has passed. Tagged
releases also include the NixOS images and their Imager manifest.

The bundled AO programs, and the agent tools AO downloads into
`/var/lib/ao/.local/bin`, are built for a standard Linux loader, which the AO
images provide with [nix-ld](https://github.com/nix-community/nix-ld). Not every
agent tool has been tried. The bundle is at `/opt/ao-host`.

The flake's `ao-host` input is a placeholder: every configuration evaluates, but
an `ao` image only builds with the bundle from the workflow's `ao` job, in a
directory holding `ao-host-linux-arm64.tar.gz` and `ao-revision`. The
`image-identity` input is a placeholder too: an image builds only with a
directory holding the image's `image.json`, which `shared/image_identity.py
write` writes and the build checks against the image's name:

```sh
python3 shared/image_identity.py write /path/to/identity/image.json --name pi-forge-nixos-ao-rpi4 \
  --release v0.0.0-test --commit "$(git rev-parse HEAD)" --built "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
nix build './os/nixos#images.rpi4-ao' --override-input ao-host path:/path/to/bundle \
  --override-input image-identity path:/path/to/identity
```

The images have `vcgencmd` from Raspberry Pi's
[utils](https://github.com/raspberrypi/utils), as Raspberry Pi OS has it.

1. Download and extract the workflow artifacts for your board. Keep the
   `.img.xz` files compressed and verify their checksums.
2. From the repository root, generate a manifest that points to the local images.

   ```sh
   python3 shared/create-imager-manifest.py --nixos /path/to/downloaded-images
   ```

3. In Raspberry Pi Imager 2.1 or later, open **App Options → Content
   Repository → Use custom file** and choose the generated
   `pi-forge-nixos.rpi-imager-manifest`. Select the board and its image from
   the OS list to get the customization screens.
4. Set the hostname, username, local password and Wi-Fi network. Tick
   **Enable passwordless sudo** if you want sudo without a password; otherwise
   sudo asks for this password. Enable SSH with your public key, with password
   authentication, or both; leave it off for no SSH. Set the time zone and
   keyboard layout if you want them. Do not use the username `ao` on the AO image or
   `pixy` on the EMEET image: they are the service accounts.

On first boot, NixOS applies the hostname and user settings, imports the
Wi-Fi connection into NetworkManager and generates the device's SSH host keys.
The hostname is always Imager's: NetworkManager never sets one from the
router's DHCP or DNS ([pi-forge#81](https://github.com/NNTin/pi-forge/issues/81)).
cloud-init cannot apply Imager's time zone, keyboard and SSH choices on NixOS,
so `pi-forge-imager` (`os/nixos/files/pi_forge_imager.py`) reads the
cloud-config that cloud-init records for the card and applies them, as
Raspberry Pi OS does:

- **Time zone** (`timezone:`): set with `timedatectl` on first boot.
  `/etc/localtime` is the device's (`time.timeZone = null`), so it is kept
  across reboots and NixOS activations.
- **Keyboard** (`keyboard: {layout}`): the console keymap, converted from the
  layout with systemd's `kbd-model-map` as `systemd-localed` does (`gb` is `uk`),
  and the X layout, both in `/etc/vconsole.conf`, which is the device's
  (created once from `console.keyMap`, never replaced by NixOS) and read on
  every boot. The images have no X
  server; the layout is recorded there for one. A layout without a console
  keymap leaves the console's. `localectl status` shows it, and
  `localectl set-keymap` changes it later.
- **SSH on or off**: SSH is on when the user-data's `runcmd` holds Imager's
  `systemctl enable --now ssh` (`ssh`, `ssh.service`, `sshd` or
  `sshd.service`, as a list or a string) or when it gives a user SSH public
  keys (`ssh_authorized_keys` at the top level, under `user:` or under
  `users:`). Imager writes both when you enable SSH. Otherwise sshd does not
  start, at first boot or after, as on Raspberry Pi OS until that `runcmd`;
  a condition on `sshd.service` keeps it off even when asked to start. The host
  keys are still generated on first boot.
- **SSH password login** (`ssh_pwauth: true`): sshd accepts the user's
  password, through a drop-in in `/run/pi-forge-imager` that `sshd_config`
  includes before its key-only default. Without it, SSH accepts public keys
  only. Root login stays off either way.

The time zone and keyboard are applied once per cloud-init instance, as
cloud-init's own modules are, so a later change on the device is kept; SSH is
decided on every boot. SSH is limited to directly attached networks and
any extra CIDRs in `allowed-subnets` on the firmware partition, with SSH on or
off. The EMEET web UI uses the same network allowlist. The AO images do not
open AO's port 3001. The pi-forge agent needs no SSH, so rollouts work with
SSH off.

What Imager writes for Raspberry Pi OS only stays ignored on NixOS: its
`packages: [avahi-daemon]` (the images run avahi already), `apt:`, the rest of
`runcmd` (its passwordless sudo rule, which cloud-init's `sudo:` already
gives, and its `rfkill`) and the `rpi:` section. Imager doesn't offer the
interfaces and the USB gadget for the NixOS images: their manifest entries
don't declare them, as only Raspberry Pi OS applies `rpi:`. Raspberry Pi
Connect is not supported.
Keep the customized card private because the firmware partition holds the
Imager settings.

Run the first-boot test from the repository root with
`nix build --print-build-logs ./os/nixos#checks.x86_64-linux.imager-first-boot`.
The test boots three NixOS VMs, each with an Imager-style FAT partition whose
user-data `shared/imager_cloudinit.py` renders as Imager would, and checks the
hostname and NetworkManager Wi-Fi profile before and after a reboot. The first
has SSH with a key: key login works and password login is refused, and its time
zone and keyboard are applied and kept after an activation and a reboot. The
second has SSH password login, with root login refused. The third has SSH off:
sshd doesn't run, even when started, port 22 is closed and the agent's path unit
is still active. Its DHCP server hands out another hostname, as a router may,
and the test checks that neither the first boot nor a new lease takes it.
`nix build --print-build-logs ./os/nixos#checks.x86_64-linux.emeet-pixyd-user`
boots a VM without a camera and checks that only the `pixy` service account
runs emeet-pixyd, also after another user logs in.
`checks.x86_64-linux.emeet-pixyd-version` builds the pinned emeet-pixyd and
checks that it, and the package of both EMEET configurations, report the label
of `shared/pins.json`.
`checks.x86_64-linux.emeet-onvif-bridge` evaluates the bridge and the firewall
of the EMEET images, and `checks.x86_64-linux.emeet-onvif-bridge-vm` starts the
bridge and go2rtc next to emeet-pixyd in a VM without a camera: the device
creates its password and Frigate login key, ONVIF snapshots ask for the
password, the follower stays off without the follower file, and with it the
bridge logs in over HTTPS to a stand-in for authentik and Frigate.
`checks.x86_64-linux.emeet-onvif-bridge-upstream-vm` runs the bridge's own VM
test (snapshots, RTSP and privacy mode with its fake emeet-pixyd) with the
images' nixpkgs and go2rtc, which the bridge is built with.
`checks.x86_64-linux.image-identity` evaluates every image configuration: each
has its identity and `vcgencmd`. `checks.x86_64-linux.pi-forge-agent` checks
that each has `pi-forge-agent` with the settings of `shared/services.json`,
its service wanted by nothing and its path unit enabled, and
`checks.x86_64-linux.pi-forge-agent-vm` boots VMs with it next to the network
install server's device API with fakes behind it: the agent is off and quiet
until it is enrolled, with a proof as cloud-init writes it and by hand, then
reports, refuses a rollout without network boot first, and logs a stopped
server once. `checks.x86_64-linux.image-identity-package`
builds the identity: a valid one of the image passes, one of another image and
the placeholder fail.
`checks.x86_64-linux.ao-service` evaluates the AO service and firewall of the
AO images, and `checks.x86_64-linux.ao-service-vm` starts that service in a VM
with a stand-in for the ARM64 daemon. The image workflow also checks the
board-specific SD images in its verify jobs; for the AO images it runs the bundled
daemon, Node and tmux inside the image. The NixOS images have not been tested on
a Raspberry Pi.

### ONVIF and RTSP on the NixOS EMEET images

The NixOS EMEET images also run
[emeet-onvif-bridge](https://github.com/NNTin/emeet-onvif-bridge), pinned to a
commit in `os/nixos/flake.nix`. It makes the camera an ONVIF camera with PTZ
for Frigate or another NVR: ONVIF and snapshots on TCP port 8000, and the
picture as MJPEG over RTSP on port 8554 (`rtsp://<host>:8554/pixy`), served by
go2rtc, the only reader of emeet-pixyd's stream. Both ports use the same LAN
allowlist as SSH; go2rtc's API stays on loopback.

The user is `onvif`. The password is created on first boot, unique to the
device, and kept on updates; neither the image nor this repository holds it.
Read it for the NVR's camera settings with
`sudo cat /var/lib/pi-forge/onvif-password`. To use a password of your own,
write it to that file (root only, mode 0600) and run
`sudo systemctl restart emeet-onvif-bridge-go2rtc emeet-onvif-bridge`.

The NixOS images have no `/etc/nixos`: the system comes from this flake. A
running device follows a change by reflashing, which also creates a new
password and HTTPS certificate, or by switching it to the configuration of its
board, which keeps the device's state (see
[Updating a running NixOS device](#updating-a-running-nixos-device)).

### Frigate's camera switch as the privacy switch

The bridge can follow the camera's on/off switch in Frigate: off puts the
camera into privacy mode, on opens the lens. It reads the switch through
Frigate's API and logs in with a key that the Pi makes itself (an OAuth2 client
assertion, `private_key_jwt`): the identity provider in front of Frigate (for
example authentik) trusts the Pi's public key, and no secret is in the image or
this repository.

On first boot the Pi creates an EC P-256 key at
`/var/lib/pi-forge/frigate-jwt.key` (root, 0600), kept on updates, and writes
its public half as a JWK, with the key's RFC 7638 thumbprint as `kid`, to
`/var/lib/pi-forge/frigate-jwt.pub.jwk`. Give that JWK to the identity
provider, as the key of the OAuth2 client the Pi uses:

```sh
sudo cat /var/lib/pi-forge/frigate-jwt.pub.jwk
```

The follower stays off, and the camera's mode is left alone, until the
administrator writes the device-local file
`/var/lib/pi-forge/frigate-follower.env` (root, 0600). It holds everything
specific to the deployment, in systemd's `KEY=VALUE` format:

```sh
sudo install -m 0600 /dev/stdin /var/lib/pi-forge/frigate-follower.env <<'EOF'
EMEET_ONVIF_BRIDGE_FRIGATE_URL=https://frigate.example
EMEET_ONVIF_BRIDGE_FRIGATE_TOKEN_URL=https://auth.example/application/o/token/
EMEET_ONVIF_BRIDGE_FRIGATE_CLIENT_ID=the-client-id
EMEET_ONVIF_BRIDGE_FRIGATE_CAMERA=pixy
# Optional: only Frigate's node may reach ONVIF (8000) and RTSP (8554).
PI_FORGE_FRIGATE_NODE=192.0.2.20
EOF
sudo systemctl restart pi-forge-lan emeet-onvif-bridge
```

The bridge signs its assertions with the key (`FRIGATE_AUTH=client-assertion`,
set by the image) and gets the key only through systemd's `LoadCredential`.
Other `EMEET_ONVIF_BRIDGE_*` settings that the image does not pass as flags
can go in the same file, such as the assertion's claims or
`EMEET_ONVIF_BRIDGE_GESTURE_PRESETS=true`, which lists two presets that switch
the camera's gesture control on and off (Frigate reads presets when it
starts). `PI_FORGE_FRIGATE_NODE` takes
addresses or CIDRs separated by spaces or commas; they must be in the LAN
allowlist too. Invalid entries are ignored and logged by `pi-forge-lan`; with
no valid entry, 8000 and 8554 are closed. Without the setting, they stay open
to the whole LAN allowlist.
Once the follower is on, a Frigate that cannot be read for 30 seconds puts the
camera into privacy.

The Pi connects out to the Frigate and identity provider hosts over HTTPS. The
firewall filters only incoming connections, and the bridge trusts the CA
certificates of NixOS; the VM test logs in over HTTPS from the bridge's
sandbox. Names resolve with the DNS servers NetworkManager gets from the
network, which the VM test does not cover (it uses `/etc/hosts`).

A reflash makes a new key: register the new JWK, and write the follower file
again. To revoke the Pi, remove its key or its client from the identity
provider; the bridge then cannot read Frigate and keeps the camera in privacy.
To switch the follower off on the Pi, remove the follower file and restart
`emeet-onvif-bridge`.

### Updating a running NixOS device

This was done once, on a Pi 4 with the NixOS EMEET image, to add
emeet-onvif-bridge. The device has no Git and its Nix does not enable flakes,
so copy the source and enable them per command; the Pi builds its own system
(the vendor kernel comes from the nixos-raspberrypi cache):

```sh
git archive origin/main | ssh <user>@<host> 'rm -rf ~/pi-forge-deploy && mkdir ~/pi-forge-deploy && tar -x -C ~/pi-forge-deploy'
ssh <user>@<host>
export NIX_CONFIG='experimental-features = nix-command flakes'
flake="path:$HOME/pi-forge-deploy?dir=os/nixos"
# The image identity the device has: it keeps naming the image it was flashed with.
mkdir -p ~/pi-forge-identity && cp /etc/pi-forge/image.json ~/pi-forge-identity/
identity=(--override-input image-identity "path:$HOME/pi-forge-identity")
# Build first and see what changes.
new=$(nix build --no-link --print-out-paths "${identity[@]}" \
  "$flake#nixosConfigurations.rpi4-emeet.config.system.build.toplevel")
nix store diff-closures /run/current-system "$new"
# Switch in a detached unit, so activation finishes even if SSH drops.
sudo systemd-run --unit=pi-forge-switch --collect --setenv=HOME=/root \
  --setenv=PATH=/run/wrappers/bin:/run/current-system/sw/bin --setenv=NIX_CONFIG="$NIX_CONFIG" \
  nixos-rebuild switch --flake "$flake#rpi4-emeet" "${identity[@]}"
journalctl -fu pi-forge-switch
rm -rf ~/pi-forge-deploy ~/pi-forge-identity
```

A device flashed with an image older than the identity (v0.3.1 and before) has
no `/etc/pi-forge/image.json`: write one on your computer with
`shared/image_identity.py write`, naming the image and release it was flashed
with, and copy it to `~/pi-forge-identity/image.json` instead.

Use the configuration of the device's board and variant (`rpi3-emeet`,
`rpi4-ao`...). The `path:` URL with `?dir=` keeps the whole tree, which the
flake reads from (`shared/`). The switch reloads nftables, which empties the
LAN allowlist; `pi-forge-lan` fills it again on every nftables reload or
restart.

A switch replaces only what NixOS manages. emeet-pixyd, a user service, kept
running. State in home directories stays, including systemd user drop-ins: a
drop-in under `~pixy/.config/systemd/user/emeet-pixyd.service.d/` that points
emeet-pixyd at another build, such as one used to test a fork, keeps overriding
the pinned emeet-pixyd until it is removed.
`sudo systemctl --user -M pixy@ show emeet-pixyd -p DropInPaths -p ExecStart`
shows it.

A switch from a system older than `pi-forge-imager`
([pi-forge#115](https://github.com/NNTin/pi-forge/issues/115)) applies the card's
Imager settings that were ignored before. SSH then follows the card's
user-data: it stays on where Imager enabled SSH or gave an SSH key, and goes off
where it did neither, which is also what it does when only keys added by hand
let you in. Before the switch, check that
`sudo cat /var/lib/cloud/instance/cloud-config.txt` has the `systemctl enable
--now ssh` runcmd or an `ssh_authorized_keys` entry. Afterwards,
`sudo journalctl -u pi-forge-imager` says what it applied. The time
zone and keyboard of the user-data are applied once, replacing ones set by hand.
