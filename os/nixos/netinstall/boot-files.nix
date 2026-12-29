# The files a Raspberry Pi 4 loads over TFTP for a network boot: the Pi 4
# firmware, config.txt, the vendor kernel of the rpi4 images (gzip) and an
# initramfs, with a base cmdline.txt. The server rewrites cmdline.txt at
# start with its own address (netinstall/server). The stub installer
# (pi-forge#54) and the installer (pi-forge#55) differ only in their
# initramfs.
{
  lib,
  pkgs,
  # The configuration of an rpi4 image: its kernel, modules and firmware.
  config,
  name,
  # What config.txt's first line says this is.
  description,
  # The initramfs file: initrd.img.
  initrd,
  # Every byte goes over TFTP: the build fails above this size.
  maxInitrdSize,
}:
let
  kernel = config.boot.kernelPackages.kernel;
  firmware = config.boot.loader.raspberry-pi.firmwarePackage;

  # The kernel has the Pi 4's Ethernet (GENET), its MDIO bus and its PHY
  # built in, so the initramfs needs no modules to reach the network; the
  # build checks it.
  builtinModules = [
    "genet"
    "mdio-bcm-unimac"
    "broadcom"
  ];

  configTxt = pkgs.writeText "config.txt" ''
    # ${description}, loaded over TFTP.
    [pi4]
    arm_64bit=1
    kernel=kernel8.img
    initramfs initrd.img followkernel
    enable_uart=1
    [all]
  '';
in
pkgs.runCommand name { } ''
  set -euo pipefail
  fw=${firmware}/share/raspberrypi/boot
  mkdir -p $out
  cp $fw/start4.elf $fw/fixup4.dat $out/
  # The firmware picks the device tree of the board it runs on.
  cp $fw/bcm2711-*.dtb $out/
  for module in ${lib.escapeShellArgs builtinModules}; do
    grep -q "/$module\.ko$" ${config.system.modulesTree}/lib/modules/*/modules.builtin ||
      { echo "the kernel has no built-in $module" >&2; exit 1; }
  done
  # The firmware loads a gzip-compressed kernel, as Raspberry Pi OS ships it:
  # less to send over TFTP.
  gzip -9 -n -c ${kernel}/${config.system.boot.loader.kernelFile} >$out/kernel8.img
  cp ${initrd} $out/initrd.img
  size=$(stat -c %s $out/initrd.img)
  if [ "$size" -gt ${toString maxInitrdSize} ]; then
    echo "initrd.img is $size bytes; something pulled a large closure into it" >&2
    exit 1
  fi
  cp ${configTxt} $out/config.txt
  # The server appends pi_forge.server=ADDRESS:PORT and pi_forge.after.
  # panic=10: an initramfs that panics restarts instead of waiting for
  # someone to power the Pi off and on.
  echo "console=serial0,115200 console=tty1 rdinit=/init loglevel=6 panic=10" >$out/cmdline.txt
  test -s $out/bcm2711-rpi-4-b.dtb
  ls -l $out
''
