# pi-forge

Public Raspberry Pi OS Lite 64-bit images for Raspberry Pi 3 Model B v1.2,
Pi 4 and Pi 5, with a 32 GB or larger microSD card.

- **Base**: Raspberry Pi OS Lite without AO.
- **AO**: the same OS with the NNTin AO ARM64 host bundle and a local-only
  systemd service. The AO source revision is recorded in the release.

The images contain no device credentials, Wi-Fi configuration, SSH private
keys or tunnel credentials. Configure a unique username, Wi-Fi and SSH public
key using Raspberry Pi Imager when flashing. Do not use shared passwords or
publish customized images. The first release is a prerelease until tested on
each supported model.

## Flashing with customization

1. Install a current Raspberry Pi Imager 2.x. Under **App Options → Content
   Repository → Use custom URL**, enter the permanent manifest URL:
   `https://nntin.xyz/pi-forge/imager/pi-forge.rpi-imager-manifest`.
   Apply and restart Imager if prompted. Alternatively launch
   `rpi-imager --repo https://nntin.xyz/pi-forge/imager/pi-forge.rpi-imager-manifest`.
3. Select your Pi model and either pi-forge Lite or pi-forge AO from the OS
   list. Do **not** select the downloaded `.img.xz` using **Use custom**:
   this bypasses the metadata needed for customization.
4. Configure a unique hostname and user, Wi-Fi, and SSH with your public key
   in Imager's customization screens before writing. Pi 3 Model B requires
   2.4 GHz Wi-Fi. Protect the card and any customized configuration.

The [pi-forge website](https://nntin.xyz/pi-forge/) updates the manifest to the
newest published release, including prereleases. Imager downloads the matching
release image and verifies its decompressed SHA-256. First boot still needs
hardware testing. The existing v0.1.0 release does not have a manifest.

## Building and releases

Push a `v*` tag to run the image workflow and publish a prerelease with both
compressed images, an Imager manifest and SHA-256 checksums. Pull requests build and validate but
do not publish. The workflow pins pi-gen and the AO source commit. The image
build uses the official pi-gen ARM64 stages and an ARM64 GitHub-hosted runner.
The AO bundle contains the fork-built daemon, ACP runtime and tmux.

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
