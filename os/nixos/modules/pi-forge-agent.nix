# pi-forge-agent (pi-forge#89), as on Raspberry Pi OS
# (os/raspios/pi-forge-agent.service.in and pi-forge-agent.path.in). Both read
# the service's settings from shared/services.json.
#
# Disabled until configured: nothing wants the service. The path unit starts
# it once `pi-forge-agent enroll` has written agent.json, or a network install
# has written enrollment.json with cloud-init. The image holds no state of
# the agent: it makes its key on the device.
{ lib, pkgs, ... }:
let
  agent = pkgs.callPackage ../packages/pi-forge-agent.nix { };
  settings = (builtins.fromJSON (builtins.readFile ../../../shared/services.json)).pi-forge-agent;
  state = "/var/lib/${settings.state_directory}";
in
{
  config = {
    # `sudo pi-forge-agent enroll http://<server>:8067` and `status`.
    environment.systemPackages = [ agent ];

    systemd.services.pi-forge-agent = {
      description = settings.description;
      documentation = [ "https://github.com/NNTin/pi-forge/blob/main/netinstall/README.md#the-agent" ];
      after = settings.after;
      # vcgencmd and systemctl, which Raspberry Pi OS has in /usr/bin.
      path = [ "/run/current-system/sw" ];
      serviceConfig = {
        Type = "simple";
        ExecStart = "${lib.getExe agent} run";
        Restart = settings.restart;
        RestartSec = settings.restart_sec;
        StateDirectory = settings.state_directory;
        StateDirectoryMode = "0700";
        UMask = "0077";
        NoNewPrivileges = true;
        ProtectSystem = "full";
        ProtectHome = true;
        PrivateTmp = true;
      };
    };

    systemd.paths.pi-forge-agent = {
      description = "Start the pi-forge agent once it is configured";
      wantedBy = settings.wanted_by;
      pathConfig = {
        PathExists = [
          "${state}/agent.json"
          "${state}/enrollment.json"
        ];
        Unit = "pi-forge-agent.service";
      };
    };
  };
}
