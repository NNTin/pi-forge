# The EMEET udev rules of both operating systems must be the same. NixOS takes
# them from emeet-pixyd's NixOS module, of the pinned emeet-pixyd; Raspberry
# Pi OS installs os/raspios/70-emeet-pixy.rules, a copy of them. This reads the
# rules of the real emeet image configurations and fails when the two differ,
# as they may after a change of the emeet-pixyd pin. Nothing of the images is
# built, so this runs on x86_64.
{
  lib,
  pkgs,
  configurations,
}:
let
  # EMEET's USB vendor ID: every rule for the camera matches it.
  isEmeetRule = lib.hasInfix ''ATTRS{idVendor}=="328f"'';
  rulesIn = text: lib.filter isEmeetRule (map lib.trim (lib.splitString "\n" text));
  raspios = rulesIn (builtins.readFile ../../raspios/70-emeet-pixy.rules);
  problems =
    config:
    let
      nixos = rulesIn config.services.udev.extraRules;
    in
    lib.optional (raspios == [ ]) "os/raspios/70-emeet-pixy.rules has no EMEET rule"
    ++ map (rule: "only on Raspberry Pi OS: ${rule}") (lib.subtractLists nixos raspios)
    ++ map (rule: "only on NixOS: ${rule}") (lib.subtractLists raspios nixos);
  failures = lib.concatLists (
    lib.mapAttrsToList (
      name: config: map (problem: "${name}: ${problem}") (problems config)
    ) configurations
  );
in
pkgs.runCommand "pi-forge-emeet-udev-rules" { } (
  if failures == [ ] then
    "touch $out"
  else
    ''
      printf '%s\n' ${lib.escapeShellArgs failures} >&2
      exit 1
    ''
)
