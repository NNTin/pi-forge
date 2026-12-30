# The stub installer of the network install spike (pi-forge#54): the Pi 4
# boot files of boot-files.nix with an initramfs whose only program is
# stub-init.sh. It writes to no disk. The server image ships it until the
# server serves installs (pi-forge#57), which then ships the installer of
# installer.nix instead.
#
#   nix build .#packages.aarch64-linux.netinstall-stub
{
  lib,
  pkgs,
  # The configuration of an rpi4 image: its kernel, modules and firmware.
  config,
}:
let
  # Static with musl, so the initramfs holds busybox alone: a static glibc
  # busybox still refers to glibc, which then lands in the initramfs.
  busybox = pkgs.busybox.override {
    enableStatic = true;
    useMusl = true;
  };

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
in
assert lib.hasPrefix "#!/bin/sh\n" (builtins.readFile ./stub-init.sh);
import ./boot-files.nix {
  inherit lib pkgs config;
  name = "pi-forge-netinstall-stub";
  description = "pi-forge stub installer (pi-forge#54)";
  initrd = "${initrd}/initrd";
  maxInitrdSize = 5000000;
}
