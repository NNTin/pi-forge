# Evaluate every image configuration: each has the image identity
# /etc/pi-forge/image.json of its own name, and vcgencmd (pi-forge#89).
# Nothing of the images is built, so this runs on x86_64 and without an
# identity; packages/image-identity.nix checks the identity when an image is
# built, and verify-image.sh checks it in the built image.
{
  lib,
  pkgs,
  configurations,
}:
let
  problems =
    config:
    let
      identity = config.environment.etc."pi-forge/image.json" or null;
      packages = map lib.getName config.environment.systemPackages;
    in
    lib.attrNames (
      lib.filterAttrs (_: found: found) {
        "/etc/pi-forge/image.json is missing" = identity == null || !identity.enable;
        "/etc/pi-forge/image.json is not built by packages/image-identity.nix" =
          identity != null && lib.getName identity.source != "pi-forge-image-identity";
        "/etc/pi-forge/image.json may be changed on the device" =
          identity != null && identity.mode != "symlink";
        "vcgencmd (raspberrypi-utils) is not installed" = !(lib.elem "raspberrypi-utils" packages);
      }
    );
  failures = lib.concatLists (
    lib.mapAttrsToList (
      name: config: map (problem: "${name}: ${problem}") (problems config)
    ) configurations
  );
in
pkgs.runCommand "pi-forge-image-identity" { } (
  if failures == [ ] then
    "touch $out"
  else
    ''
      printf '%s\n' ${lib.escapeShellArgs failures} >&2
      exit 1
    ''
)
