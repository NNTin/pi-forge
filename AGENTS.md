# pi-forge

This public repository builds Raspberry Pi images for Raspberry Pi 3 Model B
v1.2 and Pi 4. Release these images:

- pi-forge AO: Raspberry Pi OS with the NNTin AO fork.
- pi-forge EMEET: Raspberry Pi OS with emeet-pixyd.
- pi-forge NixOS AO, one for Pi 3 and one for Pi 4.
- pi-forge NixOS EMEET, one for Pi 3 and one for Pi 4.

Raspberry Pi OS Lite comes from upstream: the Imager manifest lists Raspberry
Pi's official entry, so do not build or release an unmodified base image. Keep
the image build and AO source revisions explicit.

Images and release assets are public. Never embed Wi-Fi credentials, SSH private
keys, SSH host keys, access tokens, Cloudflare credentials, or device-specific
identity. Configure each device after flashing and generate unique host keys at
first boot. Do not enable an unauthenticated AO remote listener.

The AO variant must build the ARM64 host from NNTin/ao, not silently substitute
an upstream daemon. Both AO variants use the one bundle that the image
workflow builds. Preserve the existing device's AO data on updates.
Do not claim compatibility with actual hardware, client authentication, or
remote networking without testing it.
