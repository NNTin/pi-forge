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
- **pi-forge NixOS EMEET**: NixOS with emeet-pixyd (see
  [NixOS images](#nixos-images)).
- **Raspberry Pi OS Lite (64-bit)**: the plain OS. pi-forge does not build it;
  the Imager repository lists Raspberry Pi's official entry, which downloads
  straight from Raspberry Pi.

pi-forge does not publish a plain NixOS image. The official one is described in
the [NixOS wiki](https://wiki.nixos.org/wiki/NixOS_on_ARM/Raspberry_Pi); it has
no cloud-init, so it ignores the Wi-Fi, user and SSH settings from Imager.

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
   EMEET, pi-forge NixOS EMEET or Raspberry Pi OS Lite (64-bit). pi-forge
   entries carry the release version in their name. Do **not** select the downloaded `.img.xz`
   using **Use custom**: this bypasses the metadata needed for customization.
3. Configure a unique hostname and user, Wi-Fi, and SSH with your public key
   in Imager's customization screens before writing. Pi 3 Model B requires
   2.4 GHz Wi-Fi. Protect the card and any customized configuration.

The [pi-forge website](https://nntin.xyz/pi-forge/) updates the manifest to the
newest published pi-forge release, including prereleases, and refreshes the
official Raspberry Pi OS Lite entry weekly. Imager downloads the selected image
and verifies its decompressed SHA-256. First boot still needs hardware testing.

## Building and releases

Push a `v*` tag to run the **Build Raspberry Pi images** workflow
(`.github/workflows/images.yml`) and publish a prerelease with both OS families:
the compressed pi-forge AO, pi-forge EMEET and NixOS EMEET images, an Imager
manifest for each family and SHA-256 checksums. Pull requests build and
validate the AO and EMEET images and test the NixOS configurations, but do not build NixOS SD images or publish. The
workflow pins pi-gen and the AO source commit. The Raspberry Pi OS build uses the official pi-gen ARM64 stages and an ARM64 GitHub-hosted runner.
The AO bundle contains the fork-built daemon, ACP runtime and tmux. The EMEET
image uses the upstream ARM64 release of emeet-pixyd named, with its SHA-256,
in `image/emeet-pixyd.pin`; its version must match `nixos/flake.nix`.

The GitHub release includes exact source revisions. Verify the SHA-256 checksum
before flashing. Each compressed image must be smaller than 2 GiB.

## AO usage

The AO service runs as the unprivileged `ao` system account with its data in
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

The **Build Raspberry Pi images** workflow builds board-specific NixOS EMEET
images for Pi 3 Model B v1.2 and Pi 4. They bundle
[emeet-pixyd](https://github.com/LarsArtmann/emeet-pixyd) for the EMEET PIXY
camera. The NixOS Base configurations are only evaluated and used by the
first-boot test. A manual run builds the Raspberry Pi OS image by default;
choose the `nixos` or `both` image family to build both NixOS images. The images
and checksums are available in the workflow artifacts after verification. Tagged
releases also include the NixOS images and their Imager manifest.

1. Download and extract the workflow artifacts for your board. Keep the
   `.img.xz` files compressed and verify their checksums.
2. From the repository root, generate a manifest that points to the local images.

   ```sh
   python3 image/create-imager-manifest.py --nixos /path/to/downloaded-images
   ```

3. In Raspberry Pi Imager 2.1 or later, open **App Options → Content
   Repository → Use custom file** and choose the generated
   `pi-forge-nixos.rpi-imager-manifest`. Select the board and its image from
   the OS list to get the customization screens.
4. Set the hostname, username, local password and Wi-Fi network. For SSH,
   select public-key authentication and provide your public key. Reserve the
   username `pixy` for the camera service on the EMEET image.

On first boot, NixOS applies the hostname and user settings, imports the
Wi-Fi connection into NetworkManager and generates the device's SSH host keys.
SSH accepts public keys only and is limited to directly attached networks and
any extra CIDRs in `allowed-subnets` on the firmware partition. The EMEET web
UI uses the same network allowlist. Imager's Raspberry Pi OS hardware,
Raspberry Pi Connect and regional settings are configured separately in NixOS.
Keep the customized card private because the firmware partition holds the
Imager settings.

Run the first-boot test from the repository root with
`nix build --print-build-logs ./nixos#checks.x86_64-linux.imager-first-boot`.
The test gives a NixOS VM an Imager-style FAT partition and checks the hostname,
SSH login, and NetworkManager Wi-Fi profile before and after a reboot.
`nix build --print-build-logs ./nixos#checks.x86_64-linux.emeet-pixyd-user`
boots a VM without a camera and checks that only the `pixy` service account
runs emeet-pixyd, also after another user logs in. The image workflow also
checks the board-specific SD images before upload.
