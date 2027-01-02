# The network installer (pi-forge#55) in VMs. A NixOS VM plays the LAN: its
# dnsmasq hands out addresses as the router does, and a fake pod serves the
# installer's settings, a small test image and the reports. Each case boots
# the installer itself, kernel and initramfs, in a VM of its own with blank
# virtual disks: an SD card and USB drives.
#
# The initramfs is that of the Pi 4 installer, built for QEMU's x86_64
# kernel: the same init, pi-forge-install and busybox, with the drivers of
# the VM's network and disks instead of the Pi's.
{ initrd, kernel }:
{ hostPkgs, nodes, ... }:
let
  # A release image in small: an MBR with a FAT boot partition, which holds
  # the image's own meta-data and cmdline.txt, and a second partition of
  # pseudo-random bytes, compressed as images.yml compresses the images
  # (xz -6, CRC64) in blocks of 1 MiB, so that the installer's xzcat decodes
  # several.
  testImage =
    hostPkgs.runCommand "pi-forge-installer-test-image"
      {
        nativeBuildInputs = with hostPkgs; [
          dosfstools
          mtools
          python3
          util-linux
          xz
        ];
      }
      ''
        set -euo pipefail
        truncate -s 24M image.img
        sfdisk --quiet image.img <<EOF
        label: dos
        start=2048, size=16384, type=c
        start=18432, type=83
        EOF
        mkfs.vfat -C -n FIRMWARE -i 55550001 boot.img 8192
        echo "instance-id: pi-forge-test-image" >meta-data
        echo "console=serial0,115200 console=tty1 root=PARTUUID=55550001-02 rootwait" >cmdline.txt
        mcopy -i boot.img meta-data cmdline.txt ::
        dd if=boot.img of=image.img bs=1M seek=1 conv=notrunc status=none
        python3 -c 'import random, sys; sys.stdout.buffer.write(random.Random(55).randbytes(15 << 20))' |
          dd of=image.img bs=1M seek=9 conv=notrunc status=none
        mkdir $out
        xz -6 --check=crc64 --block-size=1MiB -T2 -c image.img >$out/test.img.xz
        python3 - image.img >$out/manifest.json <<'EOF'
        import hashlib, json, os, sys
        data = open(sys.argv[1], "rb").read()
        json.dump({"extract_sha256": hashlib.sha256(data).hexdigest(), "extract_size": len(data)}, sys.stdout)
        EOF
        cat $out/manifest.json
      '';

  fakePod = hostPkgs.writers.writePython3 "netinstall-fake-pod" {
    flakeIgnore = [ "E501" ];
  } (builtins.readFile ./netinstall-fake-pod.py);

  port = 8067;
in
{
  name = "pi-forge-netinstall-installer";
  requiredFeatures.kvm = false;
  # Seven boots of the installer; the check job itself ends after 45 minutes.
  globalTimeout = 25 * 60;

  nodes.pod =
    { ... }:
    {
      virtualisation.vlans = [ 1 ];
      networking.firewall.enable = false;
      services.dnsmasq = {
        enable = true;
        resolveLocalQueries = false;
        settings = {
          port = 0;
          interface = "eth1";
          bind-interfaces = true;
          dhcp-range = "192.168.1.100,192.168.1.150,1h";
          log-dhcp = true;
        };
      };
      systemd.services.fake-pod = {
        wantedBy = [ "multi-user.target" ];
        after = [ "network-online.target" ];
        wants = [ "network-online.target" ];
        serviceConfig = {
          ExecStart = "${fakePod} ${nodes.pod.networking.primaryIPAddress} ${toString port} ${testImage} /var/lib/fake-pod";
          StateDirectory = "fake-pod";
          DynamicUser = true;
          Restart = "on-failure";
        };
      };
    };

  testScript = ''
    import hashlib
    import json
    import lzma
    import re
    import struct
    import subprocess
    import tempfile
    import time
    from pathlib import Path

    server = "${nodes.pod.networking.primaryIPAddress}:${toString port}"
    manifest = json.loads(Path("${testImage}/manifest.json").read_text())
    size = manifest["extract_size"]
    disks = Path(tempfile.mkdtemp(prefix="pi-forge-installer-disks-"))
    mib = 1 << 20

    USER_DATA = "#cloud-config\nhostname: netinstall-test\n"
    CMDLINE = "console=serial0,115200 console=tty1 root=PARTUUID=55550001-02 rootwait"
    # What Imager appends to cmdline.txt for a Wi-Fi country (pi-forge#112).
    REGULATORY_DOMAIN = " cfg80211.ieee80211_regdom=DE"
    NETWORK_CONFIG = "network:\n  version: 2\n  ethernets:\n    eth0:\n      dhcp4: true\n"

    pod.start()
    pod.wait_for_unit("dnsmasq.service")
    pod.wait_for_unit("fake-pod.service")
    pod.wait_for_open_port(${toString port}, "${nodes.pod.networking.primaryIPAddress}")

    def blank(name, megabytes):
        path = disks / name
        with path.open("wb") as disk:
            disk.truncate(megabytes * mib)
        return path

    def is_blank(path):
        with path.open("rb") as disk:
            while chunk := disk.read(mib):
                if chunk.strip(b"\0"):
                    return False
        return True

    image = lzma.decompress(Path("${testImage}/test.img.xz").read_bytes())
    assert len(image) == size and hashlib.sha256(image).hexdigest() == manifest["extract_sha256"]

    # The boot partition, from the image's MBR: the installer changes it
    # when it writes the cloud-init files, after its extract_sha256 check.
    boot_start, boot_sectors = struct.unpack_from("<II", image, 446 + 8)
    boot = slice(boot_start * 512, (boot_start + boot_sectors) * 512)

    def first_difference(data, expected, offset):
        return offset + next(i for i in range(len(expected)) if i >= len(data) or data[i] != expected[i])

    def assert_holds_image(path):
        """The disk holds the image, but for the files written to its boot partition."""
        data = path.read_bytes()
        for part in (slice(0, boot.start), slice(boot.stop, size)):
            if data[part] != image[part]:
                raise AssertionError(
                    f"{path} differs from the image at byte {first_difference(data[part], image[part], part.start)}, "
                    f"outside the boot partition; blank: {is_blank(path)}"
                )
        partition = disks / f"{path.stem}-boot.img"
        partition.write_bytes(data[boot])
        subprocess.run(["${hostPkgs.dosfstools}/bin/fsck.fat", "-n", str(partition)], check=True)

    def fat_file(path, name):
        return subprocess.run(
            ["${hostPkgs.mtools}/bin/mtype", "-i", f"{path}@@{boot.start}", f"::{name}"],
            check=True, capture_output=True, text=True, env={"MTOOLS_SKIP_CHECK": "1"},
        ).stdout

    def install_settings(disk, cmdline_append="", **image):
        return {
            "token": f"token-{disk}",
            "image": {
                "url": "/images/test.img.xz",
                "extract_sha256": manifest["extract_sha256"],
                "extract_size": size,
                **image,
            },
            "disk": disk,
            "cloud_init": {"user-data": USER_DATA, "network-config": NETWORK_CONFIG},
            "cmdline_append": cmdline_append,
        }

    def set_installs(installs):
        """The pod's installs, by MAC; it forgets the reports so far."""
        path = disks / "installs.json"
        path.write_text(json.dumps(installs))
        pod.copy_from_host(str(path), "/var/lib/fake-pod/installs.json")
        pod.succeed("chmod 644 /var/lib/fake-pod/installs.json; rm -f /var/lib/fake-pod/reports.jsonl")

    def reports():
        text = pod.succeed("cat /var/lib/fake-pod/reports.jsonl 2>/dev/null || true")
        return [json.loads(line) for line in text.splitlines()]

    case_number = 0

    def boot_installer(sd=None, usb=()):
        """The installer's VM with the given disk files; returns it and its MAC."""
        global case_number
        case_number += 1
        mac = f"52:54:00:55:00:{case_number:02x}"
        drives = ""
        if sd is not None:
            drives += f" -device sdhci-pci -drive if=none,id=sd,format=raw,file={sd} -device sd-card,drive=sd"
        if usb:
            drives += " -device qemu-xhci,id=xhci"
            for n, path in enumerate(usb):
                drives += f" -drive if=none,id=usb{n},format=raw,file={path} -device usb-storage,bus=xhci.0,drive=usb{n}"
        command = (
            "${hostPkgs.qemu_test}/bin/qemu-system-x86_64 -machine accel=kvm:tcg -m 512"
            " -kernel ${kernel}/bzImage -initrd ${initrd}/initrd"
            f" -append 'console=ttyS0 rdinit=/init loglevel=6 panic=10 pi_forge.server={server}'"
            f" -netdev vde,id=lan,sock=$QEMU_VDE_SOCKET_1 -device virtio-net-pci,netdev=lan,mac={mac}"
            f"{drives}"
        )
        machine = create_machine(command, name=f"installer{case_number}")
        return machine, mac

    def outcome(machine):
        """None once the installer reboots after an install, else the reason it failed."""
        machine.wait_for_console_text("installed; rebooting into the new disk|INSTALL FAILED: ", timeout=300)
        failed = re.search(r"INSTALL FAILED: (.*)", machine.get_console_log())
        return failed.group(1).strip() if failed else None

    def expect_install(target, other, disk, cmdline_append=""):
        """Installs onto target; other must stay blank."""
        machine, mac = (
            boot_installer(sd=target, usb=[other]) if disk == "sd" else boot_installer(sd=other, usb=[target])
        )
        set_installs({mac: install_settings(disk, cmdline_append)})
        machine.start()
        reason = outcome(machine)
        assert reason is None, f"the install failed: {reason}"
        # -no-reboot: QEMU exits when the installer reboots.
        machine.wait_for_shutdown()
        assert_holds_image(target)
        assert fat_file(target, "user-data") == USER_DATA
        assert fat_file(target, "network-config") == NETWORK_CONFIG
        # The image's own meta-data stays.
        assert fat_file(target, "meta-data") == "instance-id: pi-forge-test-image\n"
        # As Imager writes it: trimmed, the parameter appended, no newline;
        # without one, the image's own.
        cmdline = fat_file(target, "cmdline.txt")
        expected = CMDLINE + cmdline_append if cmdline_append else CMDLINE + "\n"
        assert cmdline == expected, f"cmdline.txt is {cmdline!r}, not {expected!r}"
        assert is_blank(other), f"{other} was written"
        sent = reports()
        assert [r["path"] for r in sent] == ["/install/done"], sent
        assert sent[0]["content_type"] == "application/json"
        assert sent[0]["body"]["mac"] == mac and sent[0]["body"]["token"] == f"token-{disk}", sent
        log = machine.get_console_log()
        assert "user-data" in log and "hostname: netinstall-test" not in log, "the console shows cloud-init contents"

    def expect_failure(reason, disk, sd=None, usb=(), **image):
        """The installer refuses or fails, reports why and stays up."""
        machine, mac = boot_installer(sd=sd, usb=usb)
        install = install_settings(disk, **image)
        set_installs({mac: install})
        machine.start()
        got = outcome(machine)
        assert got == reason, f"the installer ended with {got!r}, not {reason!r}"
        sent = reports()
        assert len(sent) == 1 and sent[0]["path"] == "/install/failed", sent
        assert sent[0]["body"]["reason"] == reason, sent
        assert sent[0]["body"]["token"] == install["token"], sent
        # No reboot: QEMU (-no-reboot) is still running a while later.
        time.sleep(10)
        assert machine.process is not None and machine.process.poll() is None, "the installer rebooted"
        machine.crash()

    def expect_refusal(reason, disk, sd=None, usb=()):
        """A refused install writes to no disk."""
        expect_failure(reason, disk, sd=sd, usb=usb)
        for path in ([sd] if sd is not None else []) + list(usb):
            assert is_blank(path), f"{path} was written"

    with subtest("installs onto the USB drive and leaves the SD card alone"):
        expect_install(blank("usb1.img", 64), blank("sd1.img", 64), "usb", REGULATORY_DOMAIN)

    with subtest("installs onto the SD card and leaves the USB drive alone"):
        expect_install(blank("sd2.img", 64), blank("usb2.img", 64), "sd")

    with subtest("refuses a missing disk"):
        expect_refusal(
            "refused: the settings name the USB drive, but there is no USB drive",
            "usb",
            sd=blank("sd3.img", 64),
        )

    with subtest("refuses more than one matching disk"):
        expect_refusal(
            "refused: there are 2 USB drives (sda, sdb); leave only the target USB drive connected",
            "usb",
            sd=blank("sd4.img", 64),
            usb=[blank("usb4a.img", 64), blank("usb4b.img", 64)],
        )

    with subtest("refuses a disk smaller than extract_size"):
        expect_refusal(
            f"refused: the USB drive sda holds {16 * mib} bytes, but the image needs {size}",
            "usb",
            usb=[blank("usb5.img", 16)],
        )

    with subtest("reports bytes that do not match extract_sha256"):
        wrong = "0" * 64
        expect_failure(
            f"the bytes on /dev/mmcblk0 have sha256 {manifest['extract_sha256']}, not the extract_sha256 {wrong}",
            "sd",
            sd=blank("sd6.img", 64),
            extract_sha256=wrong,
        )

    with subtest("reports a device the pod has no install for"):
        machine, mac = boot_installer(sd=blank("sd7.img", 64))
        set_installs({})
        machine.start()
        reason = f"the pod has no install for {mac}: HTTP 404: no pending install for {mac}"
        got = outcome(machine)
        assert got == reason, f"the installer ended with {got!r}, not {reason!r}"
        sent = reports()
        assert len(sent) == 1 and sent[0]["body"] == {"mac": mac, "token": "", "reason": reason}, sent
        machine.crash()
  '';
}
