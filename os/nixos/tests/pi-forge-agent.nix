# Evaluate every image configuration: each has pi-forge-agent (pi-forge#89),
# disabled until configured. Nothing wants its service; its path unit, wanted
# by paths.target, starts it once agent.json or enrollment.json is in its state
# directory. The settings are those of shared/services.json, as on Raspberry
# Pi OS. Nothing of the images is built, so this runs on x86_64;
# verify-image.sh checks the built images, pi-forge-agent-vm.nix a running one.
{
  lib,
  pkgs,
  configurations,
}:
let
  settings = (builtins.fromJSON (builtins.readFile ../../../shared/services.json)).pi-forge-agent;
  state = "/var/lib/${settings.state_directory}";
  problems =
    config:
    let
      service = config.systemd.services.pi-forge-agent or null;
      path = config.systemd.paths.pi-forge-agent or null;
      serviceConfig = if service == null then { } else service.serviceConfig;
      packages = map lib.getName config.environment.systemPackages;
    in
    lib.attrNames (
      lib.filterAttrs (_: found: found) {
        "pi-forge-agent is not installed" = !(lib.elem "pi-forge-agent" packages);
        "pi-forge-agent.service is missing" = service == null;
        "pi-forge-agent.service is enabled: something wants it" =
          service != null && (service.wantedBy != [ ] || service.requiredBy != [ ] || service.upheldBy != [ ]);
        "pi-forge-agent.service does not run the agent" =
          !(lib.hasSuffix "/bin/pi-forge-agent run" (serviceConfig.ExecStart or ""));
        "pi-forge-agent.service does not use the shared settings" =
          service != null
          && (
            service.after != settings.after
            || serviceConfig.Restart or null != settings.restart
            || serviceConfig.RestartSec or null != settings.restart_sec
            || serviceConfig.StateDirectory or null != settings.state_directory
          );
        "pi-forge-agent.service makes files others may read" =
          serviceConfig.StateDirectoryMode or null != "0700" || serviceConfig.UMask or null != "0077";
        # It never blocks boot: nothing waits for it, and it waits for no
        # online target.
        "pi-forge-agent.service holds up the boot" =
          service != null
          && (
            service.before != [ ]
            || lib.any (lib.hasPrefix "network-online") (service.after ++ service.wants ++ service.requires)
            || serviceConfig.Type or null != "simple"
          );
        "pi-forge-agent.service cannot run vcgencmd" = service != null && !(lib.elem "/run/current-system/sw" service.path);
        "pi-forge-agent.path is missing" = path == null;
        "pi-forge-agent.path is not enabled" = path != null && path.wantedBy != settings.wanted_by;
        "pi-forge-agent.path does not wait for the agent's configuration" =
          path != null
          && (
            path.pathConfig.PathExists or null != [
              "${state}/agent.json"
              "${state}/enrollment.json"
            ]
            || path.pathConfig.Unit or null != "pi-forge-agent.service"
          );
        # systemd makes the state directory when the service first starts;
        # nothing makes it, or anything in it, at boot.
        "the system makes state of the agent at boot" = lib.any (lib.hasInfix state) config.systemd.tmpfiles.rules;
      }
    );
  failures = lib.concatLists (
    lib.mapAttrsToList (
      name: config: map (problem: "${name}: ${problem}") (problems config)
    ) configurations
  );
in
pkgs.runCommand "pi-forge-agent-settings" { } (
  if failures == [ ] then
    "touch $out"
  else
    ''
      printf '%s\n' ${lib.escapeShellArgs failures} >&2
      exit 1
    ''
)
