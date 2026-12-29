# The stub installer of the network install spike (pi-forge#54): the files a
# Raspberry Pi 4 loads over TFTP. The Pi 4 firmware, config.txt, the vendor
# kernel of the rpi4 images and an initramfs whose only program is
# stub-init.sh. The server adds cmdline.txt with its own address at start
# (netinstall/server). Sub-issue 2 (pi-forge#55) replaces the initramfs with
# the real installer.
#
#   nix build .#packages.aarch64-linux.netinstall-stub
{
  lib,
  pkgs,
  # The configuration of an rpi4 image: its kernel, modules and firmware.
  config,
}:
let
  kernel = config.boot.kernelPackages.kernel;
  firmware = config.boot.loader.raspberry-pi.firmwarePackage;
  # Static with musl, so the initramfs holds busybox alone: a static glibc
  # busybox still refers to glibc, which then lands in the initramfs.
  busybox = pkgs.busybox.override {
    enableStatic = true;
    useMusl = true;
  };

  # The kernel has the Pi 4's Ethernet (GENET), its MDIO bus and its PHY
  # built in, so the initramfs needs no modules; the build checks it.
  builtinModules = [
    "genet"
    "mdio-bcm-unimac"
    "broadcom"
  ];

  # writeScript keeps the shebang #!/bin/sh, busybox's: patching it to a
  # store shell would pull bash and glibc into the initramfs.
  init = pkgs.writeScript "pi-forge-stub-init" (
    builtins.replaceStrings [ "@path@" ] [ (lib.makeBinPath [ busybox ]) ] (builtins.readFile ./stub-init.sh)
  );

  initrd = pkgs.makeInitrd {
    name = "pi-forge-netinstall-stub-initrd";
    contents = [
      {
        object = init;
        symlink = "/init";
      }
      {
        object = "${busybox}/bin/sh";
        symlink = "/bin/sh";
      }
    ];
  };

  configTxt = pkgs.writeText "config.txt" ''
    # pi-forge stub installer (pi-forge#54), loaded over TFTP.
    [pi4]
    arm_64bit=1
    kernel=kernel8.img
    initramfs initrd.img followkernel
    enable_uart=1
    [all]
  '';
in
pkgs.runCommand "pi-forge-netinstall-stub" { } ''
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
  cp ${initrd}/initrd $out/initrd.img
  head -n 1 ${init} | grep -qx '#!/bin/sh'
  # Every byte goes over TFTP: keep the initramfs small.
  size=$(stat -c %s $out/initrd.img)
  if [ "$size" -gt 5000000 ]; then
    echo "initrd.img is $size bytes; something pulled a large closure into it" >&2
    exit 1
  fi
  cp ${configTxt} $out/config.txt
  # The server appends pi_forge.server=ADDRESS:PORT and pi_forge.after.
  # panic=10: a stub that panics restarts instead of waiting for someone to
  # power the Pi off and on.
  echo "console=serial0,115200 console=tty1 rdinit=/init loglevel=6 panic=10" >$out/cmdline.txt
  test -s $out/bcm2711-rpi-4-b.dtb
  ls -l $out
''
