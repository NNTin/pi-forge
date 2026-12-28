# Evaluate emeet-onvif-bridge in the real emeet image configurations: enabled,
# pointed at emeet-pixyd, its ports open to the LAN allowlist only, and its
# password created on the device before either service starts. Nothing of the
# images is built, so this runs on x86_64.
{
  lib,
  pkgs,
  configurations,
}:
let
  problems =
    config:
    let
      cfg = config.services.emeet-onvif-bridge;
      firewall = config.networking.firewall;
      lanOnly = config.services.pi-forge.lanOnlyPorts;
      services = config.systemd.services;
      password = services.emeet-onvif-bridge-password;
      frigateKey = services.emeet-onvif-bridge-frigate-key;
      bridge = services.emeet-onvif-bridge.serviceConfig;
      lanTable = config.networking.nftables.tables.pi_forge_lan.content;
      units = [
        "emeet-onvif-bridge.service"
        "emeet-onvif-bridge-go2rtc.service"
      ];
      opens =
        port: rules:
        lib.elem port rules.allowedTCPPorts
        || lib.any (range: range.from <= port && port <= range.to) rules.allowedTCPPortRanges;
      openAnywhere = port: lib.any (opens port) ([ firewall ] ++ lib.attrValues firewall.interfaces);
      # The pi_forge_lan table filters only the LAN-only ports, so every other
      # open port would be reachable from anywhere.
      notLanOnly = lib.filter (port: !lib.elem port lanOnly) (
        firewall.allowedTCPPorts ++ lib.concatMap (i: i.allowedTCPPorts) (lib.attrValues firewall.interfaces)
      );
    in
    lib.attrNames (
      lib.filterAttrs (_: found: found) {
        "emeet-onvif-bridge is not enabled" = !cfg.enable;
        "go2rtc is not enabled" = !cfg.go2rtc.enable;
        "the bridge does not use emeet-pixyd on 127.0.0.1:8090" = cfg.pixydUrl != "http://127.0.0.1:8090";
        "the password file is not device state under /var/lib/pi-forge" =
          !lib.hasPrefix "/var/lib/pi-forge/" cfg.passwordFile;
        "openFirewall is set, which opens the ports to every network" = cfg.openFirewall;
        "the firewall is disabled" = !firewall.enable;
        "port 8000 (ONVIF) is not LAN-only" = !lib.elem cfg.port lanOnly || cfg.port != 8000;
        "port 8554 (RTSP) is not LAN-only" = !lib.elem cfg.rtsp.port lanOnly || cfg.rtsp.port != 8554;
        "the LAN filter does not list port 8000" =
          !lib.hasInfix "8000" config.networking.nftables.tables.pi_forge_lan.content;
        "an open TCP port is not LAN-only: ${toString notLanOnly}" = notLanOnly != [ ];
        "go2rtc's API port is open" = openAnywhere cfg.go2rtc.apiPort;
        "emeet-pixyd's port 8090 is open" = openAnywhere 8090;
        "the password unit is not a oneshot" = (password.serviceConfig.Type or null) != "oneshot";
        "the password unit does not run before both services" = !lib.all (u: lib.elem u password.before) units;
        "both services do not require the password unit" = !lib.all (u: lib.elem u password.requiredBy) units;
        "the key unit does not run before the bridge" =
          !lib.elem "emeet-onvif-bridge.service" frigateKey.before
          || !lib.elem "emeet-onvif-bridge.service" frigateKey.requiredBy;
        "the key is not passed with LoadCredential" =
          !lib.elem "frigate-key:/var/lib/pi-forge/frigate-jwt.key" bridge.LoadCredential;
        "the follower file is not an optional EnvironmentFile" =
          bridge.EnvironmentFile != "-/var/lib/pi-forge/frigate-follower.env";
        # Deployment settings come from the device-local file only.
        "Frigate settings are part of the image" =
          cfg.frigate.url != null || cfg.frigate.tokenUrl != null || cfg.frigate.clientId != null;
        "8000 and 8554 are not limited to Frigate's node" =
          config.services.pi-forge.frigateOnlyPorts.ports != [
            8000
            8554
          ]
          || !lib.hasInfix "{ 8000, 8554 } meta nfproto ipv4 ip saddr != @frigate4 drop" lanTable
          || !lib.hasInfix "{ 8000, 8554 } meta nfproto ipv6 ip6 saddr != @frigate6 drop" lanTable;
        "pi-forge-lan does not read the follower file" =
          !lib.hasInfix "--frigate-file /var/lib/pi-forge/frigate-follower.env" services.pi-forge-lan.serviceConfig.ExecStart;
        # Outbound HTTPS to Frigate and authentik: nothing filters output.
        "the LAN table filters outgoing traffic" = lib.hasInfix "hook output" lanTable;
      }
    );
  failures = lib.concatLists (
    lib.mapAttrsToList (
      name: config: map (problem: "${name}: ${problem}") (problems config)
    ) configurations
  );
in
pkgs.runCommand "pi-forge-emeet-onvif-bridge" { } (
  if failures == [ ] then
    "touch $out"
  else
    ''
      printf '%s\n' ${lib.escapeShellArgs failures} >&2
      exit 1
    ''
)
