## Images

- pi-forge AO (`pi-forge-ao.img.xz`): Raspberry Pi OS Lite 64-bit with NNTin AO.
- pi-forge EMEET (`pi-forge-emeet.img.xz`): Raspberry Pi OS Lite 64-bit with emeet-pixyd for the EMEET PIXY camera.
- pi-forge NixOS AO for Raspberry Pi 3 Model B v1.2 (`pi-forge-nixos-ao-rpi3.img.xz`) and Pi 4 (`pi-forge-nixos-ao-rpi4.img.xz`): NixOS with NNTin AO.
- pi-forge NixOS EMEET for Raspberry Pi 3 Model B v1.2 (`pi-forge-nixos-emeet-rpi3.img.xz`) and Pi 4 (`pi-forge-nixos-emeet-rpi4.img.xz`): NixOS with emeet-pixyd.

Both EMEET images build emeet-pixyd with a pi-forge patch, so that a viewer that stops reading does not keep the only video stream ([README](https://github.com/NNTin/pi-forge#building-and-releases)).

For plain Raspberry Pi OS Lite, use Raspberry Pi's official image.

## EMEET camera page

The camera page of the EMEET images has no login. On pi-forge EMEET it listens on the Pi only and is reached through an SSH tunnel: run this on your computer, with your username and the Pi's hostname in place of `user` and `pi`, keep it open and browse to `http://localhost:8090`.

```sh
ssh -L 8090:127.0.0.1:8090 user@pi
```

The same tunnel works on pi-forge NixOS EMEET. The NixOS EMEET images also serve the page over HTTPS on port 443 to the networks the Pi is attached to and the networks listed in `allowed-subnets` on the firmware partition. Anyone on those networks can view and control the camera. The certificate is self-signed and made by each device at first boot, so the browser warns about it ([#20](https://github.com/NNTin/pi-forge/issues/20)).

## Using the images

Verify SHA256SUMS before flashing. Open pi-forge.rpi-imager-manifest
for Raspberry Pi OS or pi-forge-nixos.rpi-imager-manifest for NixOS
in Raspberry Pi Imager, then select your board and image. Set the
hostname and credentials for each device. AO_REVISION records the
source revision used for the AO bundle.

These prerelease images still require hardware validation.
