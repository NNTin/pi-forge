{
  config,
  lib,
  pkgs,
  piForge,
  ...
}:
let
  python = pkgs.python3.withPackages (ps: [ ps.pyyaml ]);

  # The two first-boot tools, with their shebang pointing at a Python that has PyYAML.
  tools = pkgs.runCommand "pi-forge-tools" { } ''
    install -d $out/bin
    for pair in pi_forge_network:pi-forge-network pi_forge_lan:pi-forge-lan; do
      substitute ${../files}/''${pair%%:*}.py $out/bin/''${pair##*:} \
        --replace-fail '#!/usr/bin/env python3' '#!${python}/bin/python3'
      chmod 755 $out/bin/''${pair##*:}
    done
  '';

  firmware = "/boot/firmware";
  lanPorts = config.services.pi-forge.lanOnlyPorts;
in
{
  options.services.pi-forge.lanOnlyPorts = lib.mkOption {
    type = lib.types.listOf lib.types.port;
    default = [ ];
    description = ''
      TCP ports reachable only from the LAN allowlist (the networks the Pi is
      attached to plus /boot/firmware/allowed-subnets). Everything else is
      dropped, including for IPv6.
    '';
  };

  config = {
    system.stateVersion = lib.trivial.release;
    image.baseName = lib.mkForce "pi-forge-nixos-${piForge.variant}-${piForge.board}";
    sdImage.compressImage = false;
    boot.zfs.forceImportRoot = false;

    networking.hostName = lib.mkDefault "pi-forge";
    # Imager's network-config names the interfaces eth0 and wlan0.
    networking.usePredictableInterfaceNames = false;
    networking.networkmanager.enable = true;
    hardware.enableRedistributableFirmware = lib.mkDefault true;
    hardware.wirelessRegulatoryDatabase = true;
    services.avahi = {
      enable = true;
      nssmdns4 = true;
      publish = {
        enable = true;
        addresses = true;
      };
    };

    # ---- Accounts: created on first boot from Imager's user-data. ----
    # No credentials and no SSH host keys are part of the image; sshd creates
    # the host keys on first start.
    users.mutableUsers = true;
    users.allowNoPasswordLogin = true;
    users.users.root.hashedPassword = "!";
    # Groups named in Imager's user-data that NixOS does not have by default.
    users.groups = {
      sudo = { };
      plugdev = { };
      gpio = { };
      i2c = { };
      spi = { };
      games = { };
      lpadmin = { };
    };
    # cloud-init writes the user's sudo rule to /etc/sudoers.d; NixOS's sudoers
    # does not include that directory by default. Imager passes /bin/bash.
    security.sudo.extraConfig = "@includedir /etc/sudoers.d";
    systemd.tmpfiles.rules = [
      "d /etc/sudoers.d 0750 root root -"
      "L+ /bin/bash - - - - /run/current-system/sw/bin/bash"
    ];

    # Key-only SSH. cloud-init cannot edit NixOS's read-only sshd_config, so
    # Imager's "password authentication" choice is not honoured: set a public key.
    services.openssh = {
      enable = true;
      settings = {
        PasswordAuthentication = false;
        KbdInteractiveAuthentication = false;
        PermitRootLogin = "no";
      };
    };
    services.pi-forge.lanOnlyPorts = [ 22 ];

    # ---- First boot: Imager's user-data through cloud-init (NoCloud). ----
    # Imager writes user-data and network-config onto the FAT firmware
    # partition; the image ships the meta-data that NoCloud requires.
    services.cloud-init = {
      enable = true;
      network.enable = false;
      settings = {
        datasource_list = [ "NoCloud" ];
        datasource.NoCloud.fs_label = config.sdImage.firmwarePartitionName;
        # Networking is configured by NetworkManager and pi-forge-network.
        network.config = "disabled";
        users = lib.mkForce [ "default" ];
        # Imager sets only name, password and keys on this default user and
        # inherits its groups and sudo rule, as on Raspberry Pi OS.
        system_info = lib.mkForce {
          distro = "nixos";
          network.renderers = [ "networkd" ];
          default_user = {
            name = "pi";
            gecos = "pi-forge";
            lock_passwd = true;
            shell = "/run/current-system/sw/bin/bash";
            groups = [
              "wheel"
              "networkmanager"
              "video"
              "audio"
              "input"
              "dialout"
            ];
            sudo = [ "ALL=(ALL) NOPASSWD:ALL" ];
          };
        };
        # NixOS owns the host keys and sshd_config.
        ssh_deletekeys = false;
        ssh_genkeytypes = [ ];
        cloud_init_modules = lib.mkForce [
          "migrator"
          "seed_random"
          "write-files"
          "update_hostname"
          "users-groups"
        ];
        cloud_config_modules = lib.mkForce [
          "ssh"
          "runcmd"
        ];
        cloud_final_modules = lib.mkForce [
          "scripts-user"
          "ssh-authkey-fingerprints"
          "final-message"
        ];
      };
    };
    sdImage.populateFirmwareCommands = lib.mkAfter ''
      printf 'instance-id: pi-forge\n' > firmware/meta-data
      cat > firmware/allowed-subnets <<'EOF'
      # Extra networks allowed to reach this Pi (SSH and the web UI), one CIDR
      # per line, for example 10.0.0.0/24. The network the Pi is attached to is
      # always allowed. Edit this file on the boot partition, then reboot.
      EOF
    '';

    # Wi-Fi from Imager's network-config, before NetworkManager starts.
    systemd.services.pi-forge-network = {
      description = "Apply the Wi-Fi settings from the boot partition";
      before = [ "NetworkManager.service" ];
      wantedBy = [ "NetworkManager.service" ];
      unitConfig.RequiresMountsFor = firmware;
      path = [ pkgs.iw ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${tools}/bin/pi-forge-network --config ${firmware}/network-config";
      };
    };

    # ---- LAN only: the Pi's own subnet, plus allowed-subnets. ----
    networking.nftables.enable = true;
    networking.firewall.enable = true;
    networking.firewall.allowedTCPPorts = lanPorts;
    networking.nftables.tables.pi_forge_lan = {
      family = "inet";
      content = ''
        set lan4 { type ipv4_addr; flags interval; auto-merge; }
        set lan6 { type ipv6_addr; flags interval; auto-merge; }
        chain input {
          type filter hook input priority filter - 10; policy accept;
          iifname "lo" accept
          tcp dport { ${lib.concatMapStringsSep ", " toString lanPorts} } meta nfproto ipv4 ip saddr != @lan4 drop
          tcp dport { ${lib.concatMapStringsSep ", " toString lanPorts} } meta nfproto ipv6 ip6 saddr != @lan6 drop
        }
      '';
    };
    systemd.services.pi-forge-lan = {
      description = "Fill the LAN allowlist of the firewall";
      after = [ "nftables.service" ];
      wants = [ "nftables.service" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.RequiresMountsFor = firmware;
      path = [
        pkgs.iproute2
        pkgs.nftables
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${tools}/bin/pi-forge-lan";
      };
    };
    networking.networkmanager.dispatcherScripts = [
      {
        type = "basic";
        source = pkgs.writeShellScript "pi-forge-lan-dispatch" ''
          case "$2" in
            up|dhcp4-change|dhcp6-change|down)
              PATH=${
                lib.makeBinPath [
                  pkgs.iproute2
                  pkgs.nftables
                ]
              }:$PATH ${tools}/bin/pi-forge-lan || true ;;
          esac
        '';
      }
    ];
  };
}
