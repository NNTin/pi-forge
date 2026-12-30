# The network installer for the Raspberry Pi 4 (pi-forge#55): the Pi 4 boot
# files of boot-files.nix with the initramfs of installer-initrd.nix, built
# for the vendor kernel of the rpi4 images. The server image ships it once
# the server serves installs (pi-forge#57); it is no release asset.
#
#   nix build .#packages.aarch64-linux.netinstall-installer
{
  lib,
  pkgs,
  # The configuration of an rpi4 image: its kernel, modules and firmware.
  config,
}:
let
  initrd = import ./installer-initrd.nix {
    inherit lib pkgs;
    kernel = config.boot.kernelPackages.kernel;
    # The Pi 4's SD card controller (EMMC2). Its Ethernet is built in, see
    # boot-files.nix, and so is the PCIe bus of its USB controller.
    extraModules = [ "sdhci_iproc" ];
  };
in
import ./boot-files.nix {
  inherit lib pkgs config;
  name = "pi-forge-netinstall-installer";
  description = "pi-forge network installer (pi-forge#55)";
  initrd = "${initrd}/initrd";
  maxInitrdSize = 8000000;
}
