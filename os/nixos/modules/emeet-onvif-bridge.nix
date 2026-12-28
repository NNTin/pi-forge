{
  pkgs,
  emeet-onvif-bridge,
  ...
}:
let
  # emeet-pixyd's loopback address and port, as modules/emeet-pixyd.nix sets them.
  pixyd = (builtins.fromJSON (builtins.readFile ../../../shared/services.json)).emeet-pixyd;
  system = pkgs.stdenv.hostPlatform.system;
  # Created on the device, never part of the image (verify-image.sh checks
  # that /var/lib/pi-forge is absent).
  passwordFile = "/var/lib/pi-forge/onvif-password";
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
      # go2rtc of the nixpkgs the bridge is tested with (its VM test), not
      # of the image's older nixpkgs.
      go2rtc.package = emeet-onvif-bridge.inputs.nixpkgs.legacyPackages.${system}.go2rtc;
      # The ports are opened for the LAN allowlist below, not for everyone.
      openFirewall = false;
    };

    # ONVIF and snapshots (8000) and RTSP (8554), both behind the password.
    # go2rtc's API stays on loopback.
    services.pi-forge.lanOnlyPorts = [
      8000
      8554
    ];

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
