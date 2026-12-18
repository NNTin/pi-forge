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

## Building and releases

Push a `v*` tag to run the image workflow and publish a prerelease with both
compressed images and SHA-256 checksums. Pull requests build and validate but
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

The image selector website and remote provisioning are future work.
