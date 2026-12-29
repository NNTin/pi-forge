{
  config,
  lib,
  pkgs,
  emeet-pixyd,
  ...
}:
let
  cfg = config.hardware.emeet-pixy;
  # The settings that the Raspberry Pi OS EMEET image uses too
  # (os/raspios/emeet-pixyd.service.in).
  settings = (builtins.fromJSON (builtins.readFile ../../../shared/services.json)).emeet-pixyd;
  tlsDir = "/var/lib/pi-forge/tls";
in
{
  # The daemon is a systemd *user* service for a graphical session; the module
  # below defines it. This appliance has no desktop, so the service account is
  # kept running (linger) and the unit is started with its user manager.
  imports = [ emeet-pixyd.nixosModules.default ];

  config = {
    hardware.emeet-pixy = {
      enable = true;
      # The pinned commit, reporting the label of shared/pins.json.
      package = import ../packages/emeet-pixyd.nix {
        inherit emeet-pixyd;
        inherit (pkgs.stdenv.hostPlatform) system;
      };
      user = settings.user;
      port = settings.port;
      # No call software runs on the Pi, so call detection has nothing to see:
      # the camera is controlled through the API and keeps its mode.
      auto = settings.auto;
      # The appliance makes no outbound connections of its own.
      updateCheck = settings.update_check;
    };

    # Service account: no password, no login. Do not use this name for the login
    # user in Imager.
    users.users.${settings.user} = {
      isNormalUser = true;
      description = "emeet-pixyd service account";
      hashedPassword = "!";
      shell = "${pkgs.shadow}/bin/nologin";
      extraGroups = settings.groups;
      linger = true;
    };

    services.pipewire = {
      enable = true;
      alsa.enable = true;
      pulse.enable = true;
      wireplumber.enable = true;
    };

    systemd.user.services.emeet-pixyd = {
      wantedBy = lib.mkForce settings.wanted_by;
      partOf = lib.mkForce [ ];
      # User units are global: without this, every other account with a user
      # manager (such as an SSH login) starts a daemon of its own, which cannot
      # take the service account's control socket and restarts in a loop.
      unitConfig.ConditionUser = cfg.user;
    };

    # The daemon binds loopback only (settings.listen_address; emeet-pixyd's
    # module offers no other address) and has no authentication. nginx makes it
    # reachable over HTTPS for the LAN allowlist (see base.nix): anyone on an
    # allowed network can view the camera and control it. A deliberate choice
    # for a home network; add authentication before widening the allowlist.
    services.pi-forge.lanOnlyPorts = [ 443 ];
    services.nginx = {
      enable = true;
      virtualHosts.pixy = {
        default = true;
        onlySSL = true;
        listen = [
          {
            addr = "0.0.0.0";
            port = 443;
            ssl = true;
          }
          {
            addr = "[::]";
            port = 443;
            ssl = true;
          }
        ];
        sslCertificate = "${tlsDir}/cert.pem";
        sslCertificateKey = "${tlsDir}/key.pem";
        locations."/" = {
          proxyPass = "http://${settings.listen_address}:${toString cfg.port}";
          proxyWebsockets = true;
          recommendedProxySettings = true;
          # The live preview and UI updates are long-lived streams.
          extraConfig = ''
            proxy_buffering off;
            proxy_read_timeout 1h;
          '';
        };
      };
    };

    # A certificate unique to this device, created on first boot (after the
    # hostname is set) and again if the hostname changes. Clients trust or pin it.
    systemd.services.pi-forge-tls = {
      description = "Create this device's HTTPS certificate";
      after = [ "cloud-init.service" ];
      wants = [ "cloud-init.service" ];
      before = [ "nginx.service" ];
      requiredBy = [ "nginx.service" ];
      path = [
        pkgs.openssl
        pkgs.hostname
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        StateDirectory = "pi-forge";
      };
      script = ''
        set -eu
        dir=${tlsDir}
        host="$(hostname)"
        if [ -f "$dir/cert.pem" ] && [ "$(cat "$dir/hostname" 2>/dev/null)" = "$host" ]; then exit 0; fi
        install -d -m 0750 -o root -g nginx "$dir"
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
          -keyout "$dir/key.pem" -out "$dir/cert.pem" -subj "/CN=$host" \
          -addext "subjectAltName=DNS:$host,DNS:$host.local"
        chown root:nginx "$dir/key.pem" "$dir/cert.pem"
        chmod 0640 "$dir/key.pem"
        chmod 0644 "$dir/cert.pem"
        printf '%s\n' "$host" > "$dir/hostname"
      '';
    };
  };
}
