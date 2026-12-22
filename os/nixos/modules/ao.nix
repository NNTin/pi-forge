# The NNTin AO host, as on the Raspberry Pi OS AO image (os/raspios/ao.service
# and os/raspios/stage-ao).
{
  config,
  pkgs,
  ao-host,
  ...
}:
let
  bundle = import ../packages/ao-host.nix { inherit pkgs ao-host; };
  home = "/var/lib/ao";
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

    users.users.ao = {
      isSystemUser = true;
      group = "ao";
      inherit home;
      createHome = true;
    };
    users.groups.ao = { };

    systemd.tmpfiles.rules = [ "L+ /opt/ao-host - - - - ${bundle}" ];

    systemd.services.ao = {
      description = "NNTin AO host";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [ bundle ];
      # systemd appends /bin (and /sbin) to each entry.
      path = [
        "${home}/.local"
        "${home}/.ao"
        "/opt/ao-host/resources/acp-runtime/node"
        "/opt/ao-host/resources/tmux"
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
        HOME = home;
        AO_PORT = "3001";
        # AO opens terminals with $SHELL. The account's shell is nologin.
        SHELL = "/run/current-system/sw/bin/bash";
        # A service does not inherit the login-shell variables that nix-ld sets.
        NIX_LD = config.environment.sessionVariables.NIX_LD;
        NIX_LD_LIBRARY_PATH = config.environment.sessionVariables.NIX_LD_LIBRARY_PATH;
      };
      serviceConfig = {
        Type = "simple";
        User = "ao";
        Group = "ao";
        ExecStart = "/opt/ao-host/resources/daemon/ao daemon";
        Restart = "on-failure";
        RestartSec = 5;
      };
    };
  };
}
