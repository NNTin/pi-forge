# Evaluate the AO service of the real ao image configurations. Nothing of the
# images is built, so this runs on x86_64 and without the AO bundle.
{
  lib,
  pkgs,
  configurations,
}:
let
  problems =
    config:
    let
      service = config.systemd.services.ao;
      firewall = config.networking.firewall;
      opens3001 =
        rules:
        lib.elem 3001 rules.allowedTCPPorts
        || lib.any (range: range.from <= 3001 && 3001 <= range.to) rules.allowedTCPPortRanges;
    in
    lib.attrNames (
      lib.filterAttrs (_: found: found) {
        "ao.service does not run as ao" = (service.serviceConfig.User or null) != "ao";
        "ao.service is not started at boot" = !(lib.elem "multi-user.target" service.wantedBy);
        "ao.service does not set NIX_LD" = (service.environment.NIX_LD or "") == "";
        "ao.service does not set NIX_LD_LIBRARY_PATH" =
          (service.environment.NIX_LD_LIBRARY_PATH or "") == "";
        "nix-ld is not enabled" = !config.programs.nix-ld.enable;
        "the firewall is disabled" = !firewall.enable;
        "port 3001 is open in the firewall" = lib.any opens3001 (
          [ firewall ] ++ lib.attrValues firewall.interfaces
        );
      }
    );
  failures = lib.concatLists (
    lib.mapAttrsToList (
      name: config: map (problem: "${name}: ${problem}") (problems config)
    ) configurations
  );
in
pkgs.runCommand "pi-forge-ao-service" { } (
  if failures == [ ] then
    "touch $out"
  else
    ''
      printf '%s\n' ${lib.escapeShellArgs failures} >&2
      exit 1
    ''
)
