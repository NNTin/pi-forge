{ image, nixos-raspberrypi }:
{ hostPkgs, ... }:
let
  firmware = image.fileSystems."/boot/firmware";
  label = image.sdImage.firmwarePartitionName;

  # A Pi of the image: the shared image module with QEMU's kernel and the
  # image's FAT mount, whose card the test writes as Imager would.
  pi =
    extraModules:
    { lib, pkgs, ... }:
    {
      imports = [ ../modules/base.nix ] ++ extraModules;

      options = {
        image.baseName = lib.mkOption { type = lib.types.str; };
        sdImage.compressImage = lib.mkOption { type = lib.types.bool; };
        sdImage.firmwarePartitionName = lib.mkOption { type = lib.types.str; };
        sdImage.populateFirmwareCommands = lib.mkOption { type = lib.types.lines; };
      };

      config = {
        sdImage.firmwarePartitionName = label;
        # The test driver supplies a hostname by default.
        networking.hostName = lib.mkForce image.networking.hostName;
        # To log in with a password over SSH, inside the VM.
        environment.systemPackages = [ pkgs.sshpass ];
        # The images can switch (nixos-rebuild switch); test VMs cannot by
        # default. The test activates the system again, as a switch does.
        system.switch.enable = true;
        virtualisation = {
          cores = 2;
          fileSystems."/boot/firmware" = {
            inherit (firmware) device fsType options;
          };
          qemu.options = [ "-drive file=firmware.img,format=raw,if=virtio,readonly=on" ];
        };
      };
    };
in
{
  name = "pi-forge-imager-first-boot";
  requiredFeatures.kvm = false;
  # Three Pis, one after the other, each about a minute a boot. A reply lost
  # on the driver's console cannot be bounded by a timeout inside the VM, so
  # this limit catches it.
  globalTimeout = 20 * 60;

  node.specialArgs = {
    inherit nixos-raspberrypi;
    piForge = {
      board = "rpi4";
      variant = "base";
    };
  };

  # keys: SSH with a public key, as today, and a time zone and keyboard.
  # password: SSH with password login. sshoff: no SSH, with the agent.
  nodes.keys = pi [ ];
  nodes.password = pi [ ];
  nodes.sshoff = pi [ ../modules/pi-forge-agent.nix ];

  testScript = ''
    import importlib.util
    import os
    import re
    import shutil
    import subprocess

    # The user-data is what Imager writes for a NixOS image (init_format
    # cloudinit), rendered by the port that CI checks against Imager itself.
    spec = importlib.util.spec_from_file_location("imager_cloudinit", "${../../../shared/imager_cloudinit.py}")
    assert spec is not None and spec.loader is not None
    imager_cloudinit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(imager_cloudinit)
    Settings = imager_cloudinit.Settings

    # Like a router that remembers a name for the Pi's MAC, QEMU's DHCP server
    # hands out a hostname, which must not replace Imager's (pi-forge#81).
    router_name = "pi-forge-router-name"
    os.environ["QEMU_NET_OPTS"] = f"hostname={router_name}"

    work = keys.state_dir.parent
    key = work / "imager-key"
    subprocess.run(
        ["${hostPkgs.openssh}/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key],
        check=True,
    )
    public_key = key.with_suffix(".pub").read_text().strip()
    # A test password, hashed as Imager hashes one for a recent release.
    test_password = "imager-test-password"
    password_hash = subprocess.run(
        ["${hostPkgs.mkpasswd}/bin/mkpasswd", "--method=yescrypt", "--stdin"],
        input=test_password, capture_output=True, text=True, check=True,
    ).stdout.strip()
    user = dict(user="imager-test", password_hash=password_hash, user_required=True)

    def write_card(machine, settings):
        """The FAT partition as Imager writes it, with the image's meta-data."""
        seed = machine.state_dir / "firmware.img"
        user_data = machine.state_dir / "user-data"
        meta_data = machine.state_dir / "meta-data"
        network_config = machine.state_dir / "network-config"
        user_data.write_text(imager_cloudinit.user_data(settings, imager_cloudinit.NIXOS))
        print(f"{machine.name} user-data:\n" + user_data.read_text().replace(password_hash, "<hash>"))
        meta_data.write_text("instance-id: imager-test-instance\n")
        shutil.copyfile("${./fixtures/network-config}", network_config)
        subprocess.run(
            ["${hostPkgs.dosfstools}/bin/mkfs.vfat", "-C", "-n", "${label}", seed, "16384"],
            check=True,
        )
        subprocess.run(
            [
                "${hostPkgs.mtools}/bin/mcopy", "-i", seed, user_data, meta_data, network_config, "::",
            ],
            check=True,
        )

    def check_hostname(machine, hostname):
        assert machine.succeed("hostname").strip() == hostname
        assert machine.succeed("cat /etc/hostname").strip() == hostname
        # hostnamed, which NetworkManager asks, reads the same /etc/hostname.
        assert machine.succeed("hostnamectl --static").strip() == hostname
        machine.fail(f"journalctl -b -t systemd-hostnamed | grep -F {router_name}")

    def check_router_name_ignored(machine, hostname):
        # The lease carries the router's name; a new lease must not apply it.
        machine.wait_until_succeeds(
            f"nmcli -f DHCP4 device show eth0 | grep -F 'host_name = {router_name}'", timeout=30
        )
        machine.succeed("nmcli device disconnect eth0 && nmcli device connect eth0")
        machine.wait_until_succeeds(
            f"nmcli -f DHCP4 device show eth0 | grep -F 'host_name = {router_name}'", timeout=30
        )
        check_hostname(machine, hostname)

    def check_provisioning(machine, hostname):
        machine.wait_for_unit("cloud-final.service")
        machine.wait_for_unit("pi-forge-imager.service")
        machine.wait_for_unit("avahi-daemon.service")
        check_hostname(machine, hostname)
        machine.wait_until_succeeds(f"journalctl -b -u avahi-daemon | grep -F 'Host name is {hostname}.local'")
        machine.succeed(
            "profile=$(basename /etc/NetworkManager/system-connections/pi-forge-*.nmconnection .nmconnection); "
            "test \"$(stat -c %a /etc/NetworkManager/system-connections/$profile.nmconnection)\" = 600 && "
            "nmcli -g 802-11-wireless.ssid connection show \"$profile\" | grep -Fx 'Example SSID'"
        )
        # Host keys are made on the device at first boot, with SSH off too.
        machine.succeed("test -s /etc/ssh/ssh_host_ed25519_key")

    def sshd_settings(machine):
        # Older OpenSSH prints the keywords of sshd -T in lower case, newer in
        # the case of sshd_config(5).
        settings: dict[str, str] = {}
        for line in machine.succeed("sshd -T").splitlines():
            name, _, value = line.partition(" ")
            settings[name.lower()] = value
        return settings

    def check_sshd(machine, password_login):
        machine.wait_for_unit("sshd.service")
        machine.wait_for_open_port(22)
        settings = sshd_settings(machine)
        assert settings.get("passwordauthentication") == ("yes" if password_login else "no"), settings
        assert settings.get("kbdinteractiveauthentication") == "no", settings
        assert settings.get("permitrootlogin") == "no", settings

    # -n: the remote command reads no input, and the backdoor shell's stdin
    # is the driver's console, so keep ssh off it.
    # ConnectTimeout and ServerAlive* make ssh give up on a dead connection
    # within about 25 seconds; timeout= ends the whole call with exit code
    # 124. With LogLevel=VERBOSE, ssh's last step before exiting logs
    # "Transferred: ..." to the serial log, so a hang shows which side stopped.
    ssh_options = (
        "-n -o ConnectTimeout=10 -o ServerAliveInterval=5 -o ServerAliveCountMax=3 -o LogLevel=VERBOSE "
    )

    def key_login(machine):
        host_key = machine.succeed("cat /etc/ssh/ssh_host_ed25519_key.pub").strip()
        known_hosts = machine.state_dir / "known_hosts"
        known_hosts.write_text(f"127.0.0.1 {host_key}\n")
        machine.copy_from_host(str(key), "/run/imager-key")
        machine.copy_from_host(str(known_hosts), "/run/imager-known-hosts")
        machine.succeed("chmod 600 /run/imager-key")
        assert machine.succeed(
            "ssh " + ssh_options + "-o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes "
            "-o UserKnownHostsFile=/run/imager-known-hosts -i /run/imager-key "
            "imager-test@127.0.0.1 'sudo -n true && id -un'",
            timeout=60,
        ).strip() == "imager-test"

    def password_ssh(login):
        return (
            f"SSHPASS={test_password} sshpass -e ssh " + ssh_options
            + "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
            "-o PreferredAuthentications=password -o PubkeyAuthentication=no "
            f"{login}@127.0.0.1 id -un"
        )

    def password_login(machine):
        assert machine.succeed(password_ssh("imager-test"), timeout=60).strip() == "imager-test"

    def password_refused(machine, login="imager-test"):
        # sshd answers, and refuses: ssh exits 255 when it offers no password
        # login, sshpass 5 when it rejects the password.
        status, output = machine.execute(password_ssh(login) + " 2>&1", timeout=60)
        assert status in (5, 255) and "Permission denied" in output, (status, output)

    def check_ssh_off(machine):
        # sshd's condition keeps it off, also when something asks for it.
        machine.succeed("systemctl start sshd.service")
        assert machine.succeed("systemctl is-active sshd.service || true").strip() == "inactive"
        assert machine.succeed("systemctl show -p ConditionResult --value sshd.service").strip() == "no"
        machine.wait_for_closed_port(22)
        machine.fail("ss -Htln 'sport = :22' | grep -q .")
        machine.succeed("journalctl -b -u pi-forge-imager | grep -F 'SSH off'")

    def check_locale(machine, zone, layout, keymap):
        assert machine.succeed("timedatectl show -p Timezone --value").strip() == zone
        assert machine.succeed("readlink /etc/localtime").strip().endswith(f"zoneinfo/{zone}")
        conf = machine.succeed("cat /etc/vconsole.conf")
        for line in (f"KEYMAP={keymap}", f"XKBLAYOUT={layout}", "XKBMODEL=pc105"):
            assert line in conf.splitlines(), conf
        status = machine.succeed("localectl status")
        assert re.search(rf"VC Keymap: {re.escape(keymap)}\s*$", status, re.MULTILINE), status

    def check_german_keys(machine):
        # The console has the German keymap loaded: the key right of T is Z.
        machine.wait_until_succeeds("dumpkeys -C /dev/tty1 | grep -E '^keycode +21 = \\+?z( |$)'", timeout=30)

    def lan4(machine):
        return machine.succeed("nft list set inet pi_forge_lan lan4")

    def check_allowlist(machine, after):
        # The VM's own subnet; empty sets would drop SSH from the LAN.
        machine.wait_until_succeeds(
            "nft list set inet pi_forge_lan lan4 | grep -q 'elements = '", timeout=30
        )
        print(f"allowlist {after}:", lan4(machine))
        assert machine.succeed("systemctl is-active pi-forge-lan.service").strip() == "active"

    with subtest("SSH with a key, key-only, with a time zone and a keyboard"):
        write_card(keys, Settings(
            **user, hostname="imager-firstboot", timezone="Europe/Berlin", keyboard="de",
            passwordless_sudo=True, ssh_enabled=True, ssh_keys=(public_key,),
        ))
        keys.start()
        check_provisioning(keys, "imager-firstboot")
        check_router_name_ignored(keys, "imager-firstboot")
        check_allowlist(keys, "after boot")
        # nixos-rebuild switch reloads or restarts nftables, which recreates
        # the table with empty sets: pi-forge-lan must fill them again.
        keys.succeed("systemctl reload nftables.service")
        check_allowlist(keys, "after an nftables reload")
        keys.succeed("systemctl restart nftables.service")
        check_allowlist(keys, "after an nftables restart")
        check_sshd(keys, password_login=False)
        key_login(keys)
        password_refused(keys)
        check_locale(keys, "Europe/Berlin", "de", "de")
        check_german_keys(keys)
        # An activation, as nixos-rebuild switch runs it, keeps them.
        keys.succeed("/run/current-system/bin/switch-to-configuration test")
        check_locale(keys, "Europe/Berlin", "de", "de")
        check_sshd(keys, password_login=False)

        keys.shutdown()
        keys.start()
        check_provisioning(keys, "imager-firstboot")
        check_sshd(keys, password_login=False)
        key_login(keys)
        password_refused(keys)
        check_locale(keys, "Europe/Berlin", "de", "de")
        check_german_keys(keys)
        # Once per instance: a change on the device is kept after a reboot.
        keys.succeed("timedatectl set-timezone Europe/Paris")
        keys.succeed("localectl set-keymap --no-convert fr")
        keys.shutdown()
        keys.start()
        keys.wait_for_unit("pi-forge-imager.service")
        assert keys.succeed("timedatectl show -p Timezone --value").strip() == "Europe/Paris"
        keys.succeed("grep -Fx KEYMAP=fr /etc/vconsole.conf")
        keys.shutdown()

    with subtest("SSH with password login"):
        write_card(password, Settings(
            **user, hostname="imager-password", ssh_enabled=True, ssh_password_authentication=True,
        ))
        password.start()
        check_provisioning(password, "imager-password")
        check_sshd(password, password_login=True)
        password_login(password)
        # Root login stays off, and root has no password.
        password_refused(password, "root")
        # Without a time zone or keyboard, the image's stay.
        password.succeed("test ! -e /etc/localtime")
        password.succeed("grep -Fx KEYMAP=us /etc/vconsole.conf")
        password.shutdown()
        password.start()
        check_provisioning(password, "imager-password")
        check_sshd(password, password_login=True)
        password_login(password)
        password.shutdown()

    with subtest("SSH off, with the agent"):
        write_card(sshoff, Settings(
            **user, hostname="imager-ssh-off", timezone="America/New_York", keyboard="gb",
        ))
        sshoff.start()
        check_provisioning(sshoff, "imager-ssh-off")
        check_ssh_off(sshoff)
        check_locale(sshoff, "America/New_York", "gb", "uk")
        # The agent needs no SSH: its path unit waits for enrollment.
        sshoff.wait_for_unit("pi-forge-agent.path")
        deps = sshoff.succeed("systemctl show -p Requires,Wants,After,BindsTo pi-forge-agent.service")
        assert not re.search(r"\bsshd?\.service\b", deps), deps
        sshoff.shutdown()
        sshoff.start()
        check_provisioning(sshoff, "imager-ssh-off")
        check_ssh_off(sshoff)
        check_locale(sshoff, "America/New_York", "gb", "uk")
        sshoff.shutdown()
  '';
}
