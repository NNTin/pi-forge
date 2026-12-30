{ image, nixos-raspberrypi }:
{ hostPkgs, ... }:
let
  firmware = image.fileSystems."/boot/firmware";
  label = image.sdImage.firmwarePartitionName;
in
{
  name = "pi-forge-imager-first-boot";
  requiredFeatures.kvm = false;
  # The script takes about a minute. A reply lost on the driver's console
  # cannot be bounded by a timeout inside the VM, so this limit catches it.
  globalTimeout = 5 * 60;

  node.specialArgs = {
    inherit nixos-raspberrypi;
    piForge = {
      board = "rpi4";
      variant = "base";
    };
  };

  nodes.pi =
    { lib, ... }:
    {
      imports = [ ../modules/base.nix ];

      # Use the shared image module with QEMU's kernel and the image's FAT mount.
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
        virtualisation = {
          cores = 2;
          fileSystems."/boot/firmware" = {
            inherit (firmware) device fsType options;
          };
          qemu.options = [ "-drive file=firmware.img,format=raw,if=virtio,readonly=on" ];
        };
      };
    };

  testScript = ''
    import os
    import shutil
    import subprocess

    # Like a router that remembers a name for the Pi's MAC, QEMU's DHCP server
    # hands out a hostname, which must not replace Imager's (pi-forge#81).
    router_name = "pi-forge-router-name"
    os.environ["QEMU_NET_OPTS"] = f"hostname={router_name}"

    seed = pi.state_dir / "firmware.img"
    key = pi.state_dir / "imager-key"
    user_data = pi.state_dir / "user-data"
    meta_data = pi.state_dir / "meta-data"
    network_config = pi.state_dir / "network-config"
    known_hosts = pi.state_dir / "known_hosts"

    subprocess.run(
        ["${hostPkgs.openssh}/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key],
        check=True,
    )
    public_key = key.with_suffix(".pub").read_text().strip()
    user_data.write_text(
        "#cloud-config\n"
        "hostname: imager-firstboot\n"
        "user:\n"
        "  name: imager-test\n"
        "  shell: /bin/bash\n"
        "  lock_passwd: true\n"
        "  sudo: ALL=(ALL) NOPASSWD:ALL\n"
        "  ssh_authorized_keys:\n"
        f"    - \"{public_key}\"\n"
        "ssh_pwauth: false\n"
        "runcmd:\n"
        "  - [systemctl, enable, --now, ssh]\n"
    )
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

    def check_hostname():
        assert pi.succeed("hostname").strip() == "imager-firstboot"
        assert pi.succeed("cat /etc/hostname").strip() == "imager-firstboot"
        # hostnamed, which NetworkManager asks, reads the same /etc/hostname.
        assert pi.succeed("hostnamectl --static").strip() == "imager-firstboot"
        pi.fail(f"journalctl -b -t systemd-hostnamed | grep -F {router_name}")

    def check_router_name_ignored():
        # The lease carries the router's name; a new lease must not apply it.
        pi.wait_until_succeeds(
            f"nmcli -f DHCP4 device show eth0 | grep -F 'host_name = {router_name}'", timeout=30
        )
        pi.succeed("nmcli device disconnect eth0 && nmcli device connect eth0")
        pi.wait_until_succeeds(
            f"nmcli -f DHCP4 device show eth0 | grep -F 'host_name = {router_name}'", timeout=30
        )
        check_hostname()

    def check_provisioning():
        pi.wait_for_unit("cloud-final.service")
        pi.wait_for_unit("avahi-daemon.service")
        pi.wait_for_open_port(22)
        check_hostname()
        pi.wait_until_succeeds("journalctl -b -u avahi-daemon | grep -F 'Host name is imager-firstboot.local'")
        pi.succeed(
            "profile=$(basename /etc/NetworkManager/system-connections/pi-forge-*.nmconnection .nmconnection); "
            "test \"$(stat -c %a /etc/NetworkManager/system-connections/$profile.nmconnection)\" = 600 && "
            "nmcli -g 802-11-wireless.ssid connection show \"$profile\" | grep -Fx 'Example SSID'"
        )

    def ssh_login():
        pi.copy_from_host(str(key), "/run/imager-key")
        pi.copy_from_host(str(known_hosts), "/run/imager-known-hosts")
        pi.succeed("chmod 600 /run/imager-key")
        # -n: the remote command reads no input, and the backdoor shell's stdin
        # is the driver's console, so keep ssh off it.
        # ConnectTimeout and ServerAlive* make ssh give up on a dead connection
        # within about 25 seconds; timeout= ends the whole call with exit code
        # 124. With LogLevel=VERBOSE, ssh's last step before exiting logs
        # "Transferred: ..." to the serial log, so a hang shows which side stopped.
        assert pi.succeed(
            "ssh -n -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes "
            "-o UserKnownHostsFile=/run/imager-known-hosts -i /run/imager-key "
            "-o ConnectTimeout=10 -o ServerAliveInterval=5 -o ServerAliveCountMax=3 "
            "-o LogLevel=VERBOSE "
            "imager-test@127.0.0.1 'sudo -n true && id -un'",
            timeout=60,
        ).strip() == "imager-test"

    def lan4():
        return pi.succeed("nft list set inet pi_forge_lan lan4")

    def check_allowlist(after):
        # The VM's own subnet; empty sets would drop SSH from the LAN.
        pi.wait_until_succeeds(
            "nft list set inet pi_forge_lan lan4 | grep -q 'elements = '", timeout=30
        )
        print(f"allowlist {after}:", lan4())
        assert pi.succeed("systemctl is-active pi-forge-lan.service").strip() == "active"

    pi.start()
    check_provisioning()
    check_router_name_ignored()
    check_allowlist("after boot")
    # nixos-rebuild switch reloads or restarts nftables, which recreates the
    # table with empty sets: pi-forge-lan must fill them again.
    pi.succeed("systemctl reload nftables.service")
    check_allowlist("after an nftables reload")
    pi.succeed("systemctl restart nftables.service")
    check_allowlist("after an nftables restart")
    host_key = pi.succeed("cat /etc/ssh/ssh_host_ed25519_key.pub").strip()
    known_hosts.write_text(f"127.0.0.1 {host_key}\n")
    ssh_login()

    pi.shutdown()
    pi.start()
    check_provisioning()
    ssh_login()
  '';
}
