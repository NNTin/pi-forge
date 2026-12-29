# emeet-pixyd of the emeet images: the package of the flake input emeet-pixyd,
# the commit of NNTin/emeet-pixyd that shared/pins.json pins, built from source
# by the fork's own package expression (package.nix, with its vendorHash).
#
# The fork's flake sets the version to its commit, so the binary would report
# the full SHA. It reports the label of shared/pins.json instead
# (emeet-pixyd.version), as the Raspberry Pi OS binary of the same commit
# does, so every EMEET image reports the same `emeet-pixyd --version`.
{ emeet-pixyd, system }:
let
  pin = (builtins.fromJSON (builtins.readFile ../../../shared/pins.json)).emeet-pixyd;
in
emeet-pixyd.packages.${system}.emeet-pixyd.override { inherit (pin) version; }
