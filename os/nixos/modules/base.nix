{
  config,
  lib,
  pkgs,
  nixos-raspberrypi,
  piForge,
  ...
}:
let
  python = pkgs.python3.withPackages (ps: [ ps.pyyaml ]);

  # The first-boot tools, with their shebang pointing at a Python that has PyYAML.
  tools = pkgs.runCommand "pi-forge-tools" { } ''
    install -d $out/bin
    for pair in pi_forge_network:pi-forge-network pi_forge_lan:pi-forge-lan pi_forge_imager:pi-forge-imager; do
      substitute ${../files}/''${pair%%:*}.py $out/bin/''${pair##*:} \
        --replace-fail '#!/usr/bin/env python3' '#!${python}/bin/python3'
      chmod 755 $out/bin/''${pair##*:}
    done
  '';

  firmware = "/boot/firmware";
  # What pi-forge-imager writes on every boot (os/nixos/files/pi_forge_imager.py).
  imagerRuntime = "/run/pi-forge-imager";
  lanPorts = config.services.pi-forge.lanOnlyPorts;
  frigateOnly = config.services.pi-forge.frigateOnlyPorts;
  portSet = ports: "{ ${lib.concatMapStringsSep ", " toString ports} }";
  lanTool = lib.escapeShellArgs (
    [ "${tools}/bin/pi-forge-lan" ]
    ++ lib.optionals (frigateOnly.ports != [ ]) [
      "--frigate-file"
      frigateOnly.file
    ]
  );
in
{
  options.services.pi-forge.frigateOnlyPorts = {
    ports = lib.mkOption {
      type = lib.types.listOf lib.types.port;
      default = [ ];
      description = ''
        LAN-only ports that are further limited to Frigate's node when `file`
        names it (PI_FORGE_FRIGATE_NODE=, addresses or CIDRs separated by
        spaces or commas). Without that setting they are LAN-only like the
        others.
      '';
    };
    file = lib.mkOption {
      type = lib.types.str;
      default = "";
      description = "Device-local KEY=VALUE file that may set PI_FORGE_FRIGATE_NODE.";
    };
  };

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

    # Keep nixpkgs pinned without putting its source tree (which contains SSH
    # test keys) in the runtime closure.
    nix.registry.nixpkgs.to = lib.mkForce {
      type = "github";
      owner = "NixOS";
      repo = "nixpkgs";
      inherit (nixos-raspberrypi.inputs.nixpkgs) rev;
    };

    # Leave /etc/hostname writable so Imager's hostname survives a reboot.
    networking.hostName = lib.mkDefault "";
    # NixOS points systemd-hostnamed at /etc/static/hostname, which exists only
    # with a networking.hostName. Without one, hostnamed and NetworkManager
    # would never see the hostname cloud-init writes to /etc/hostname (pi-forge#81).
    systemd.services.systemd-hostnamed.environment = lib.mkIf (config.networking.hostName == "") {
      SYSTEMD_ETC_HOSTNAME = lib.mkForce "/etc/hostname";
    };
    # Imager's network-config names the interfaces eth0 and wlan0.
    networking.usePredictableInterfaceNames = false;
    networking.networkmanager.enable = true;
    # The hostname is the one Imager sets, never one from the router: by default
    # NetworkManager sets the router's DHCP hostname, or the name its DNS gives
    # the Pi's address, until it sees a static hostname, and sets it again after
    # cloud-init applies Imager's on first boot (pi-forge#81).
    networking.networkmanager.settings.main.hostname-mode = "none";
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
    # Publish the hostname cloud-init assigns on first boot.
    systemd.services.avahi-daemon.after = [ "cloud-init.service" ];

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
      # Imager's keyboard (pi-forge-imager): the device's /etc/vconsole.conf,
      # created once and kept.
      "C /etc/vconsole.conf - - - - ${pkgs.writeText "vconsole.conf" "KEYMAP=${config.console.keyMap}\n"}"
      # systemd-localed discards a keymap it cannot find, and does not find
      # kbd's through /etc/kbd, whose files are symlinks
      # (https://github.com/NixOS/nixpkgs/issues/286283): without this,
      # localectl reports no keymap and `localectl set-keymap` fails. The
      # console itself loads the keymap with kbd's loadkeys, which reads /etc/kbd.
      "L /usr/share/keymaps - - - - ${pkgs.kbd}/share/keymaps"
    ];
    # The FAT partition can hold the Wi-Fi passphrase and user password hash.
    # The board module also supplies its automount options at this priority.
    fileSystems."${firmware}".options = lib.mkForce [ "umask=0077" ];

    # ---- SSH: on, key-only or with passwords, as Imager's user-data says. ----
    # pi-forge-imager decides on every boot from the cloud-config cloud-init
    # recorded: SSH is on only when the runcmd holds Imager's `systemctl
    # enable --now ssh` or the user-data gives SSH public keys. Otherwise sshd
    # does not start, as on Raspberry Pi OS until that runcmd: cloud-init wants
    # sshd.service, so a condition keeps it off, not a missing wantedBy.
    services.openssh = {
      enable = true;
      settings = {
        # Set below, after pi-forge-imager's drop-in: sshd takes the first value.
        PasswordAuthentication = null;
        KbdInteractiveAuthentication = false;
        PermitRootLogin = "no";
      };
      # The drop-in holds only PasswordAuthentication: yes for `ssh_pwauth:
      # true`, else no. It comes after NixOS's other settings, so it cannot
      # change them (root login stays off), and before the key-only default,
      # which applies when it is missing.
      extraConfig = ''
        Include ${imagerRuntime}/sshd_config.d/*.conf
        PasswordAuthentication no
      '';
    };
    systemd.services.sshd = {
      wants = [ "pi-forge-imager.service" ];
      after = [ "pi-forge-imager.service" ];
      unitConfig.ConditionPathExists = "${imagerRuntime}/ssh-enabled";
    };
    # sshd asks PAM for a password only when the drop-in allows passwords.
    # NixOS enables PAM's password check only for PasswordAuthentication = true.
    security.pam.services.sshd.unixAuth = lib.mkForce true;
    # sshd-keygen, which nothing here changes, still creates the host keys on
    # first boot, with SSH off too.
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
        # A singular user: entry selects and extends default_user. Without
        # such an entry, there is no login account to provision.
        users = lib.mkForce [ ];
        disable_root = true;
        # Imager's user: entry extends this default user and keeps its groups.
        # Imager 2.0.11 and later also write `sudo: null` unless "Enable
        # passwordless sudo" is ticked, which drops the NOPASSWD rule below:
        # the user is then in wheel and sudo asks for the Imager password.
        # With a password, Imager sets lock_passwd: false and passwd; with only
        # an SSH key, the account stays locked and has no password for sudo.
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
        # NixOS owns the host keys and sshd_config; pi-forge-imager applies
        # ssh_pwauth and reads the runcmd's SSH choice. timezone, keyboard,
        # packages (avahi-daemon, which NixOS has), apt, rpi and runcmd are no
        # modules here: Imager's runcmd and apt target Raspberry Pi OS.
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
        ];
        cloud_final_modules = lib.mkForce [
          "ssh-authkey-fingerprints"
          "final-message"
        ];
      };
    };
    systemd.services.cloud-init-local = {
      unitConfig.RequiresMountsFor = firmware;
      before = [ "NetworkManager.service" ];
    };

    # ---- Time zone, keyboard and SSH from Imager's user-data. ----
    # cloud-init's NixOS distro ignores timezone: and has no keyboard module,
    # and its runcmd is not run (Imager's names Raspberry Pi OS's ssh.service).
    # pi-forge-imager reads the cloud-config cloud-init recorded: after
    # cloud-init's init stage, which records it and creates the user, and
    # before sshd. The time zone and the keyboard are set once per instance,
    # as cloud-init would, in files NixOS leaves mutable, so they are kept
    # across reboots and activations, and later changes on the device too.
    time.timeZone = null;
    # /etc/vconsole.conf, which systemd-vconsole-setup reads on every boot, is
    # the device's: seeded once with console.keyMap and never replaced. This is
    # what i18n.imperativeLocale does for it, but at this nixpkgs that option
    # fails to evaluate with a console (its tmpfiles rule interpolates the
    # function that writes vconsole.conf), and it is not needed for locale.conf.
    # Its tmpfiles rule is with the others, under Accounts.
    environment.etc."vconsole.conf".enable = lib.mkForce false;
    # NixOS points localed at /etc/static/vconsole.conf, which is then absent.
    systemd.services.systemd-localed.environment.SYSTEMD_ETC_VCONSOLE_CONF = lib.mkForce "/etc/vconsole.conf";
    systemd.services.pi-forge-imager = {
      description = "Apply Imager's time zone, keyboard and SSH settings";
      documentation = [ "https://github.com/NNTin/pi-forge/blob/main/README.md#nixos-images" ];
      after = [ "cloud-init.service" ];
      before = [ "sshd.service" ];
      wantedBy = [ "multi-user.target" ];
      # timedatectl and systemctl.
      path = [ config.systemd.package ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        RuntimeDirectory = "pi-forge-imager";
        # sshd reads the drop-in whenever it reloads.
        RuntimeDirectoryPreserve = true;
        ExecStart = lib.escapeShellArgs [
          "${tools}/bin/pi-forge-imager"
          "--runtime"
          imagerRuntime
          "--kbd-model-map"
          "${config.systemd.package}/share/systemd/kbd-model-map"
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
        ${lib.optionalString (frigateOnly.ports != [ ]) ''
          set frigate4 { type ipv4_addr; flags interval; auto-merge; }
          set frigate6 { type ipv6_addr; flags interval; auto-merge; }
        ''}
        chain input {
          type filter hook input priority filter - 10; policy accept;
          iifname "lo" accept
          tcp dport ${portSet lanPorts} meta nfproto ipv4 ip saddr != @lan4 drop
          tcp dport ${portSet lanPorts} meta nfproto ipv6 ip6 saddr != @lan6 drop
          ${lib.optionalString (frigateOnly.ports != [ ]) ''
            tcp dport ${portSet frigateOnly.ports} meta nfproto ipv4 ip saddr != @frigate4 drop
            tcp dport ${portSet frigateOnly.ports} meta nfproto ipv6 ip6 saddr != @frigate6 drop
          ''}
        }
      '';
    };
    systemd.services.pi-forge-lan = {
      description = "Fill the LAN allowlist of the firewall";
      after = [ "nftables.service" ];
      wants = [ "nftables.service" ];
      wantedBy = [ "multi-user.target" ];
      # Starting, restarting or reloading nftables (as nixos-rebuild switch
      # does) recreates the table with empty sets, which would drop SSH from
      # the LAN. Follow nftables: restart with it and refill on its reloads.
      partOf = [ "nftables.service" ];
      unitConfig = {
        RequiresMountsFor = firmware;
        ReloadPropagatedFrom = "nftables.service";
      };
      path = [
        pkgs.iproute2
        pkgs.nftables
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = lanTool;
        ExecReload = lanTool;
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
              }:$PATH ${lanTool} || true ;;
          esac
        '';
      }
    ];
  };
}
