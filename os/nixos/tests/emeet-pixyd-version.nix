# emeet-pixyd reports the version label of shared/pins.json on NixOS, as it
# does on Raspberry Pi OS. This builds the pinned commit for x86_64 with the
# fork's package expression, so a vendorHash that no longer fits fails here,
# runs `emeet-pixyd --version` and checks that both emeet image configurations
# install a package of that label. The images themselves are not built.
{
  lib,
  pkgs,
  emeet-pixyd,
  configurations,
}:
let
  pin = (builtins.fromJSON (builtins.readFile ../../../shared/pins.json)).emeet-pixyd;
  package = import ../packages/emeet-pixyd.nix {
    inherit emeet-pixyd;
    inherit (pkgs.stdenv.hostPlatform) system;
  };
  failures = lib.concatLists (
    lib.mapAttrsToList (
      name: config:
      let
        installed = config.hardware.emeet-pixy.package;
      in
      lib.optional (installed.version != pin.version)
        "${name} installs emeet-pixyd ${installed.version}, the pin is ${pin.version}"
    ) configurations
  );
in
assert lib.assertMsg (failures == [ ]) (lib.concatStringsSep "\n" failures);
pkgs.runCommand "pi-forge-emeet-pixyd-version" { } ''
  reported=$(${lib.getExe' package "emeet-pixyd"} --version)
  echo "$reported"
  if [ "$reported" != "emeet-pixyd ${pin.version}" ]; then
    echo "pi-forge: emeet-pixyd reports '$reported', the pin is 'emeet-pixyd ${pin.version}'" >&2
    exit 1
  fi
  touch $out
''
