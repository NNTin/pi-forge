# The initramfs of the network installer (pi-forge#55): installer-init.sh as
# /init, static busybox, pi-forge-install and the kernel modules the install
# needs that the kernel does not have built in. installer.nix builds it for
# the Pi 4's vendor kernel; the VM test builds it for QEMU's x86_64 kernel,
# with the same init and program.
{
  lib,
  pkgs,
  kernel,
  # The kernel's drivers for the network and the disk controllers; those
  # below are added for every kernel.
  extraModules ? [ ],
}:
let
  # What every installer needs: the packet sockets of udhcpc, SD cards
  # (mmc_block), USB drives (xHCI, USB mass storage and UAS, SCSI disks) and
  # the FAT boot partition, with the code page and character set that
  # pi-forge-install mounts it with. Modules that a kernel has built in are
  # left out of the closure.
  modules = [
    "af_packet"
    "mmc_block"
    "xhci_pci"
    "usb_storage"
    "uas"
    "sd_mod"
    "vfat"
    "nls_cp437"
    "nls_iso8859-1"
  ]
  ++ extraModules;

  # Static with musl, so that busybox needs nothing else in the initramfs.
  busybox = pkgs.busybox.override {
    enableStatic = true;
    useMusl = true;
  };
  installer = pkgs.callPackage ./pi-forge-install.nix { };

  closure = pkgs.makeModulesClosure {
    kernel = lib.getOutput "modules" kernel;
    # No module of the list loads firmware.
    firmware = pkgs.emptyDirectory;
    rootModules = modules;
  };

  # The closure's modules, decompressed so that busybox's insmod loads them,
  # and the order to load them in (dependencies first) in `load`.
  kernelModules =
    pkgs.runCommand "pi-forge-installer-modules"
      {
        nativeBuildInputs = [
          pkgs.xz
          pkgs.zstd
        ];
      }
      ''
        set -euo pipefail
        mkdir -p $out
        touch $out/load
        if [ -e ${closure}/insmod-list ]; then
          while read -r module; do
            name=$(basename "$module")
            case "$name" in
            *.ko.xz) name=''${name%.xz}; xz -dc "$module" >"$out/$name" ;;
            *.ko.zst) name=''${name%.zst}; zstd -qdc "$module" >"$out/$name" ;;
            *.ko) cp "$module" "$out/$name" ;;
            *) echo "unexpected module file $module" >&2; exit 1 ;;
            esac
            echo "$name" >>$out/load
          done <${closure}/insmod-list
        fi
        echo "modules to load:"; cat $out/load
      '';

  # writeScript keeps the shebang #!/bin/sh, busybox's: patching it to a
  # store shell would pull bash and glibc into the initramfs.
  init = pkgs.writeScript "pi-forge-installer-init" (
    builtins.replaceStrings
      [ "@path@" "@modules@" ]
      [ (lib.makeBinPath [ busybox installer ]) "${kernelModules}" ]
      (builtins.readFile ./installer-init.sh)
  );
in
assert lib.hasPrefix "#!/bin/sh\n" (builtins.readFile ./installer-init.sh);
pkgs.makeInitrd {
  name = "pi-forge-netinstall-installer-initrd";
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
}
