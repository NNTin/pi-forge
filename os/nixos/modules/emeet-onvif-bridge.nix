{
  config,
  lib,
  pkgs,
  emeet-onvif-bridge,
  ...
}:
let
  # emeet-pixyd's loopback address and port, as modules/emeet-pixyd.nix sets them.
  pixyd = (builtins.fromJSON (builtins.readFile ../../../shared/services.json)).emeet-pixyd;
  # Created on the device, never part of the image (verify-image.sh checks
  # that /var/lib/pi-forge is absent).
  passwordFile = "/var/lib/pi-forge/onvif-password";
  # The key that signs the bridge's logins to Frigate (client assertions),
  # its public JWK for the identity provider, and the device-local settings
  # of the Frigate follower, written by the administrator.
  frigateKey = "/var/lib/pi-forge/frigate-jwt.key";
  frigateJwk = "/var/lib/pi-forge/frigate-jwt.pub.jwk";
  followerEnv = "/var/lib/pi-forge/frigate-follower.env";
  bridge = lib.getExe config.services.emeet-onvif-bridge.package;
  units = [
    "emeet-onvif-bridge.service"
    "emeet-onvif-bridge-go2rtc.service"
  ];
in
{
  # emeet-onvif-bridge gives Frigate (or another NVR) an ONVIF camera with PTZ,
  # snapshots and an RTSP stream. go2rtc is the only reader of emeet-pixyd's
  # MJPEG stream and serves it as RTSP; the bridge drives emeet-pixyd's API.
  imports = [ emeet-onvif-bridge.nixosModules.default ];

  config = {
    services.emeet-onvif-bridge = {
      enable = true;
      inherit passwordFile;
      pixydUrl = "http://${pixyd.listen_address}:${toString pixyd.port}";
      # The ports are opened for the LAN allowlist below, not for everyone.
      openFirewall = false;
    };

    # ONVIF and snapshots (8000) and RTSP (8554), both behind the password.
    # go2rtc's API stays on loopback.
    services.pi-forge.lanOnlyPorts = [
      8000
      8554
    ];
    # ...and, when the follower file names Frigate's node
    # (PI_FORGE_FRIGATE_NODE), to that node only.
    services.pi-forge.frigateOnlyPorts = {
      ports = [
        8000
        8554
      ];
      file = followerEnv;
    };

    # Frigate's camera switch is the privacy switch (emeet-onvif-bridge's
    # follower). Everything specific to a deployment (Frigate's URL, the token
    # endpoint, the client id, the camera) is in the device-local follower file,
    # never in the image; while it is missing, the follower is off and the
    # camera's mode is left alone. Settings in the file override these.
    systemd.services.emeet-onvif-bridge.serviceConfig = {
      EnvironmentFile = "-${followerEnv}";
      Environment = [
        "EMEET_ONVIF_BRIDGE_FRIGATE_AUTH=client-assertion"
        # %d: the credentials directory, see LoadCredential.
        "EMEET_ONVIF_BRIDGE_FRIGATE_KEY_FILE=%d/frigate-key"
      ];
      LoadCredential = [ "frigate-key:${frigateKey}" ];
    };

    # This device's login key for Frigate: created on first boot and kept on
    # updates, so a reflash makes a new one that must be registered again.
    # Only the public JWK is readable by others.
    systemd.services.emeet-onvif-bridge-frigate-key = {
      description = "Create this device's key for logging in to Frigate";
      before = [ "emeet-onvif-bridge.service" ];
      requiredBy = [ "emeet-onvif-bridge.service" ];
      path = [
        pkgs.coreutils
        pkgs.openssl
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        StateDirectory = "pi-forge";
      };
      script = ''
        set -eu
        umask 077
        if [ ! -s ${frigateKey} ]; then
          openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out ${frigateKey}.new
          mv ${frigateKey}.new ${frigateKey}
        fi
        chown root:root ${frigateKey}
        chmod 0600 ${frigateKey}
        # From the key, so it matches a key the administrator put in its place.
        # The kid is the key's RFC 7638 thumbprint, which the bridge uses too.
        ${bridge} jwk ${frigateKey} > ${frigateJwk}.new
        chmod 0644 ${frigateJwk}.new
        mv ${frigateJwk}.new ${frigateJwk}
      '';
    };

    # A password unique to this device, created on first boot and kept on
    # updates. The administrator reads it with sudo for Frigate's camera
    # settings, or replaces the file with a password of their own.
    systemd.services.emeet-onvif-bridge-password = {
      description = "Create this device's ONVIF and RTSP password";
      before = units;
      requiredBy = units;
      path = [ pkgs.coreutils ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        StateDirectory = "pi-forge";
      };
      script = ''
        set -eu
        file=${passwordFile}
        if [ -s "$file" ]; then exit 0; fi
        umask 077
        # 18 random bytes: 24 base64url characters, no padding.
        head -c 18 /dev/urandom | basenc --base64url > "$file.new"
        mv "$file.new" "$file"
      '';
    };
  };
}
