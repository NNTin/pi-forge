# The NNTin AO host, as on the Raspberry Pi OS AO image (os/raspios/stage-ao).
# Both read the service's settings from shared/services.json; what is set
# here beyond them is for NixOS only.
{
  config,
  lib,
  pkgs,
  ao-host,
  ...
}:
let
  bundle = import ../packages/ao-host.nix { inherit pkgs ao-host; };
  settings = (builtins.fromJSON (builtins.readFile ../../../shared/services.json)).ao;
in
{
  config = {
    # The bundle's programs, and the agent tools AO later downloads into
    # ~/.local/bin, are built for a standard Linux loader.
    programs.nix-ld = {
      enable = true;
      # Beyond glibc, the bundled Node needs libstdc++ and libgcc_s. The module
      # adds its default set (zlib, OpenSSL, curl and more) for agent tools.
      libraries = [ pkgs.stdenv.cc.cc ];
    };

    users.users.${settings.user} = {
      isSystemUser = true;
      group = settings.group;
      home = settings.home;
      createHome = true;
    };
    users.groups.${settings.group} = { };

    systemd.tmpfiles.rules = [ "L+ /opt/ao-host - - - - ${bundle}" ];

    systemd.services.ao = {
      description = settings.description;
      after = settings.after;
      wants = settings.wants;
      wantedBy = settings.wanted_by;
      restartTriggers = [ bundle ];
      # The shared settings name the bin directories; NixOS appends /bin (and
      # /sbin) to each entry of `path` itself.
      path = map (lib.removeSuffix "/bin") settings.path ++ [
        pkgs.bash
        pkgs.git
        pkgs.openssh
        pkgs.curl
        pkgs.python3
        pkgs.diffutils
        pkgs.gawk
        pkgs.gnutar
        pkgs.gzip
        pkgs.procps
        pkgs.unzip
        pkgs.which
        pkgs.xz
        # What /usr/bin is on Raspberry Pi OS: everything installed system-wide.
        "/run/current-system/sw"
      ];
      environment = {
        HOME = settings.home;
        AO_PORT = toString settings.port;
        # AO opens terminals with $SHELL. The account's shell is nologin.
        SHELL = "/run/current-system/sw/bin/bash";
        # A service does not inherit the login-shell variables that nix-ld sets.
        NIX_LD = config.environment.sessionVariables.NIX_LD;
        NIX_LD_LIBRARY_PATH = config.environment.sessionVariables.NIX_LD_LIBRARY_PATH;
      };
      serviceConfig = {
        Type = settings.type;
        User = settings.user;
        Group = settings.group;
        ExecStart = settings.exec_start;
        Restart = settings.restart;
        RestartSec = settings.restart_sec;
      };
    };
  };
}
