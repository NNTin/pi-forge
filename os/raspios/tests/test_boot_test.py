"""os/raspios/boot-test.py: the first boot of a Raspberry Pi OS image in QEMU.

QEMU runs in the image workflow only (the verify job of every Raspberry Pi OS
image). These tests cover what needs no machine: the files the script writes
for the first boot, how it reads the image and starts QEMU, and, with
stand-ins for QEMU and the guest (fake_tools.py), every check and every time
limit of the test.
"""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock
import urllib.request

TESTS = Path(__file__).resolve().parent
RASPIOS = TESTS.parent
ROOT = RASPIOS.parent.parent
SCRIPT = RASPIOS / "boot-test.py"
FAKE_TOOLS = TESTS / "fake_tools.py"

spec = importlib.util.spec_from_file_location("boot_test", SCRIPT)
boot_test = importlib.util.module_from_spec(spec)
sys.modules["boot_test"] = boot_test  # dataclasses look the module up
spec.loader.exec_module(boot_test)

# The verify action, which runs the script, and the job that runs the action.
from workflow_steps import BUILD_OS, action, job_block, steps  # noqa: E402  (boot-test.py adds shared/ to the path)

Failure = boot_test.Failure
NotYet = boot_test.NotYet

# The NNTin/ao commit the daemon of the guest must be of.
REVISION = boot_test.pins.load()["ao"]["revision"]
HOST_KEY = ["ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIHostKeyOfTheFirstBoot"]
CMDLINE = "console=serial0,115200 console=tty1 root=PARTUUID=2c066f07-02 rootfstype=ext4 fsck.repair=yes rootwait resize\n"
# As the pinned pi-gen writes it, in part: the filters for other boards
# included, such as the host mode of a Compute Module 5's USB.
CONFIG = (
    "# For more options see http://rptl.io/configtxt\n#dtparam=i2c_arm=on\n#dtparam=spi=on\ndtparam=audio=on\n"
    "auto_initramfs=1\narm_64bit=1\n\n[cm4]\notg_mode=1\n\n[cm5]\ndtoverlay=dwc2,dr_mode=host\n\n[all]\n"
)
# The boot files after cc_raspberry_pi applied the rpi: section of the
# interfaces case, and the first boot removed `resize`.
RESTARTED_CMDLINE = "console=serial0,115200 console=tty1 root=PARTUUID=2c066f07-02 rootfstype=ext4 fsck.repair=yes rootwait\n"
RESTARTED_CONFIG = (
    CONFIG.replace("#dtparam=i2c_arm=on", "dtparam=i2c_arm=on").replace("#dtparam=spi=on", "dtparam=spi=on")
    + "dtoverlay=w1-gpio\nenable_uart=1\ndtoverlay=dwc2,dr_mode=peripheral\n"
)
RESTART = {"config.txt": RESTARTED_CONFIG, "cmdline.txt": RESTARTED_CMDLINE}
PIXY_CGROUP = "0::/user.slice/user-999.slice/user@999.service/app.slice/emeet-pixyd.service\n"

# Limits that let a test of a time limit end in about a second.
QUICK = boot_test.Limits(
    total=30, tool=10, decompress=10, boot=1, command=1, login=0.5, first_boot=1, service=0.5, agent=0.5,
    poll=0.05, stop=1, restart=0.3,
)

# What the agent of a healthy guest reports, and the guest's own files.
FINGERPRINT = "5a" * 32
MODEL = "Raspberry Pi 3 Model B Rev 1.2"
IDENTITY = {"built": "2026-12-31T02:41:07Z", "commit": "0" * 40, "name": "pi-forge-ao", "release": "nightly"}
REPORT = {
    "agent_version": "0.1.0", "image": IDENTITY, "model": MODEL, "uptime": 312,
    "links": [{"kind": "wired", "name": "eth0", "up": True, "address": "10.0.2.15"}],
}
AGENT_STATE = "/var/lib/pi-forge-agent"


class FakeDeviceApi:
    """Stands in for boot_test.DeviceApi: once a key is approved, the agent
    of that key has reported `report`, unless that is None."""

    def __init__(self, requests=None, report=REPORT):
        self.url = "http://10.0.2.2:18067"
        self.requests = requests or {}
        self.report = report
        self.approved = []
        self.stopped = False

    def state(self):
        agents = {key: {"report": self.report} for key in self.approved if self.report is not None}
        return {"agents": agents, "answers": [], "requests": self.requests}

    def approve(self, fingerprint):
        self.approved.append(fingerprint)

    def stop(self):
        self.stopped = True


def answer(pattern, stdout="", *, code=0, stderr="", seconds=0):
    """What the guest answers to the commands the pattern matches."""
    return [pattern, code, stdout, stderr, seconds]


# busctl in a guest whose systemd-logind has no connection to the system bus.
LOGIND_ON_THE_BUS = "busctl --system --no-pager status org.freedesktop.login1"
NO_LOGIND = answer(
    f"^{re.escape(LOGIND_ON_THE_BUS)}$",
    code=1, stderr="Failed to get credentials: No such device or address\n",
)


def disk_image(*entries):
    """A disk with an MBR partition table: (type, first sector, sectors)."""
    sector = bytearray(512)
    for index, entry in enumerate(entries):
        struct.pack_into("<4xB3xII", sector, 446 + 16 * index, *entry)
    sector[510:512] = b"\x55\xaa"
    return bytes(sector) + bytes(5 * 512)


def healthy_guest(sudo):
    """The answers of a guest that passes every check."""
    if sudo:
        sudo_answers = [answer(r"^sudo -n true$"), answer(r"^sudo -n id -u$", "0\n")]
    else:
        sudo_answers = [
            answer(r"^sudo -n true$", code=1, stderr="sudo: a password is required\n"),
            answer(r"^id -nG$", "imager-test adm sudo video\n"),
        ]
    return sudo_answers + [
        answer(r"^id -un$", "imager-test\n"),
        answer(f"^{re.escape(LOGIND_ON_THE_BUS)}$", "PID=601\nUID=0\n"),
        answer(r"cloud-init status --wait --long$", "....status: done\nextended_status: done\nerrors: []\n"),
        answer(r"is-system-running --wait$", "running\n"),
        answer(r"^hostname$", "imager-firstboot\n"),
        answer(r"^cat /etc/hostname$", "imager-firstboot\n"),
        answer(r"^cat /etc/ssh/ssh_host_", f"ssh-rsa AAAAB3RsaKey root@host\n{' '.join(HOST_KEY)} root@host\n"),
        # ao
        answer(r"^systemctl show ao\.service ", "ActiveState=active\nSubState=running\nMainPID=612\nNRestarts=0\n"),
        answer(r"^ps -o user= -o args= -p 612$", "ao       /opt/ao-host/resources/daemon/ao daemon\n"),
        answer(r"^cat /opt/ao-host/REVISION$", f"{REVISION}\n"),
        answer(r"^/opt/ao-host/resources/daemon/ao version$", f"0.16.1 commit {REVISION[:12]} built 2026-12-23T00:15:03Z\n"),
        # emeet
        answer(r"^id -u pixy$", "999\n"),
        answer(r"^systemctl show user@999\.service -p ActiveState$", "ActiveState=active\n"),
        answer(r"^systemctl status user@999\.service ", "user@999.service - User Manager for UID 999\n"),
        answer(r"^ps -C emeet-pixyd ", "pixy         740\n"),
        answer(r"^cat /proc/740/cgroup$", PIXY_CGROUP),
        answer(r"(?s)^python3 -c .* http://127\.0\.0\.1:8090/api/stream$",
               "503\n{\"title\":\"Service Unavailable\",\"status\":503,\"detail\":\"no camera device\",\"code\":\"stream.no_device\",\"family\":\"infrastructure\"}\n"),
        # pi-forge-agent: off after the first boot, then enrolled.
        answer(r"^systemctl is-enabled pi-forge-agent\.path pi-forge-agent\.service$", "enabled\nstatic\n"),
        answer(r"^systemctl is-active pi-forge-agent\.service$", "inactive\n", code=3),
        answer(f"^test -e {AGENT_STATE}$", code=1),
        answer(r"^sudo -n pi-forge-agent enroll http://10\.0\.2\.2:18067$",
               f"Key fingerprint: {FINGERPRINT}\nStatus: pending. On the control page, check that this Pi's "
               "pending key has this fingerprint, then approve it.\n"),
        answer(r"^tr -d '\\000' < /proc/device-tree/model$", MODEL),
        answer(r"^cat /etc/pi-forge/image\.json$", json.dumps(IDENTITY) + "\n"),
        answer(f"^sudo -n stat -c '%n %U %a' {AGENT_STATE} {AGENT_STATE}/key\\.pem$",
               f"{AGENT_STATE} root 700\n{AGENT_STATE}/key.pem root 600\n"),
        answer(r"^systemctl show pi-forge-agent\.service -p ActiveState$", "ActiveState=active\n"),
        # The rpi: section of the interfaces case, once applied.
        answer(r"^sudo -n ls /var/lib/cloud/instance/sem$", "config_locale\nconfig_raspberry_pi\nconfig_timezone\n"),
        answer(r"^sudo -n raspi-config nonint get_(i2c|spi|onewire|serial_cons|serial_hw)$", "0\n"),
        answer(r"^cat /boot/firmware/config\.txt$", RESTARTED_CONFIG),
        answer(r"^cat /boot/firmware/cmdline\.txt$", RESTARTED_CMDLINE),
        answer(r"^sudo -n rpi-usb-gadget status$",
               "\x1b[33mUSB Gadget mode is on\x1b[0m\n:: NetworkManager:\n  iface:        usb0\n"),
        # rpi-usb-gadget 1.0.6, the trixie package: g_ether and the ICS watcher.
        answer(r"^cat /etc/modules-load\.d/usb-gadget\.conf$", "g_ether\n"),
        answer(r"^systemctl list-unit-files --no-legend --plain 'rpi-usb-gadget\*\.service'$",
               "rpi-usb-gadget-ics.service enabled enabled\n"),
    ]


class PureFunctionsTest(unittest.TestCase):
    def test_user_data_is_what_imager_writes_with_passwordless_sudo(self):
        self.assertEqual(
            boot_test.seed("ssh-ed25519 AAAA test", True)["user-data"],
            "#cloud-config\n"
            "manage_resolv_conf: false\n"
            "\n"
            'hostname: "imager-firstboot"\n'
            "manage_etc_hosts: true\n"
            "packages:\n"
            "- avahi-daemon\n"
            "apt:\n"
            "  preserve_sources_list: true\n"
            "  conf: |\n"
            "    Acquire {\n"
            '      Check-Date "false";\n'
            "    };\n"
            "user:\n"
            '  name: "imager-test"\n'
            "  shell: /bin/bash\n"
            "  lock_passwd: true\n"
            "  ssh_authorized_keys:\n"
            '    - "ssh-ed25519 AAAA test"\n'
            "  sudo: ALL=(ALL) NOPASSWD:ALL\n"
            "ssh_pwauth: false\n"
            "runcmd:\n"
            "  - [ systemctl, enable, --now, ssh ]\n"
            "  - [ sh, -c, \"echo 'imager-test ALL=(ALL) NOPASSWD:ALL' >'/etc/sudoers.d/010_imager-test-nopasswd'\" ]\n"
            "  - [ sh, -c, \"chmod 0440 '/etc/sudoers.d/010_imager-test-nopasswd'\" ]\n",
        )

    def test_user_data_without_passwordless_sudo_removes_the_default_rule(self):
        with_sudo = boot_test.seed("ssh-ed25519 AAAA test", True)["user-data"].splitlines()
        without = boot_test.seed("ssh-ed25519 AAAA test", False)["user-data"].splitlines()
        # `sudo: null` instead of the rule, and no sudoers file.
        self.assertEqual(
            without,
            [line.replace("sudo: ALL=(ALL) NOPASSWD:ALL", "sudo: null") for line in with_sudo if "sudoers" not in line],
        )
        self.assertIn("  sudo: null", without)
        self.assertNotIn("NOPASSWD", "\n".join(without))

    def test_the_interfaces_case_adds_imagers_rpi_section(self):
        plain = boot_test.seed("ssh-ed25519 AAAA test", True)["user-data"]
        rpi = boot_test.seed("ssh-ed25519 AAAA test", True, interfaces=True)["user-data"]
        section = textwrap.dedent("""\
            rpi:
              enable_usb_gadget: true
              interfaces:
                i2c: true
                spi: true
                onewire: true
                serial:
                  console: true
                  hardware: true
        """)
        self.assertNotIn("rpi:", plain)
        self.assertIn(section, rpi)
        self.assertEqual(rpi.replace(section, "", 1), plain)

    def test_the_settings_of_config_txt_and_those_of_the_rpi_section(self):
        # Only what applies to every board: not the lines under [cm4] or [cm5].
        self.assertEqual(boot_test.config_lines(RESTARTED_CONFIG), [
            "dtparam=i2c_arm=on", "dtparam=spi=on", "dtparam=audio=on", "auto_initramfs=1", "arm_64bit=1",
            "dtoverlay=w1-gpio", "enable_uart=1", "dtoverlay=dwc2,dr_mode=peripheral",
        ])
        self.assertEqual(boot_test.rpi_section_lines(CONFIG), [])
        self.assertEqual(boot_test.rpi_section_lines(RESTARTED_CONFIG), [
            "dtparam=i2c_arm=on", "dtparam=spi=on", "dtoverlay=w1-gpio", "enable_uart=1",
            "dtoverlay=dwc2,dr_mode=peripheral",
        ])
        # Commented out, another overlay, or a line for another board is not
        # the rpi: section's; any mode of the USB controller's overlay is.
        self.assertEqual(
            boot_test.rpi_section_lines("#enable_uart=1\ndtoverlay=dwc2x\n dtoverlay=dwc2 \n"
                                        "[pi5]\nenable_uart=1\n[all]\ndtparam=spi=on\ndtoverlay=dwc2,dr_mode=host\n"),
            ["dtoverlay=dwc2", "dtparam=spi=on", "dtoverlay=dwc2,dr_mode=host"],
        )

    def test_config_txt_is_read_for_the_emulated_board_as_its_firmware_reads_it(self):
        # Before any filter, [all] and [pi3] apply to a Pi 3 Model B; [cm5],
        # [pi4] and [pi5] do not. Filters are matched in any case.
        config = ("enable_uart=1\n[cm5]\ndtoverlay=dwc2,dr_mode=host\n[pi4]\ndtparam=spi=on\n[PI3]\n"
                  "dtoverlay=w1-gpio\n[pi5]\ndtparam=i2c_arm=on\n[all]\narm_64bit=1\n")
        self.assertEqual(boot_test.config_lines(config), ["enable_uart=1", "dtoverlay=w1-gpio", "arm_64bit=1"])

    def test_no_credential_is_in_the_script(self):
        # The key pair is made for each boot (AGENTS.md).
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"ssh-(ed25519|rsa) AAAA|BEGIN [A-Z ]*PRIVATE KEY")
        self.assertIn('"ssh-keygen", "-q", "-t", "ed25519"', text)

    def test_network_config_is_the_one_of_the_nixos_first_boot_test(self):
        fixture = ROOT / "os/nixos/tests/fixtures/network-config"
        self.assertEqual(boot_test.seed("ssh-ed25519 AAAA test", True)["network-config"],
                         fixture.read_text(encoding="utf-8"))

    def test_partitions_are_read_from_the_mbr(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "image.img"
            image.write_bytes(disk_image((0x0C, 16384, 1048576), (0x83, 1064960, 5750784)))
            self.assertEqual(
                boot_test.partitions(image),
                [
                    boot_test.Partition(0x0C, 16384 * 512, 1048576 * 512),
                    boot_test.Partition(0x83, 1064960 * 512, 5750784 * 512),
                ],
            )
            image.write_bytes(bytes(4096))
            with self.assertRaisesRegex(Failure, "has no MBR partition table"):
                boot_test.partitions(image)

    def test_an_image_needs_a_boot_and_a_root_partition(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "image.img"
            for entries in ([(0x83, 8, 8)], [(0x83, 8, 8), (0x0C, 16, 8)], [(0x0C, 8, 8), (0x83, 16, 8), (0x83, 24, 8)]):
                with self.subTest(entries=entries):
                    image.write_bytes(disk_image(*entries))
                    with self.assertRaisesRegex(Failure, "expected a FAT boot partition and a Linux root"):
                        boot_test.Image(image, QUICK)

    def test_the_sd_card_grows_to_a_power_of_two(self):
        for size, expected in ((1, 1), (2, 2), (3, 4), (4096, 4096), (3489660928, 2**32), (2**32 + 1, 2**33)):
            self.assertEqual(boot_test.power_of_two(size), expected)

    def test_the_kernel_gets_cmdline_txt_with_the_serial_console_of_a_pi_3(self):
        self.assertEqual(
            boot_test.kernel_command_line(CMDLINE),
            # Every word of cmdline.txt, the serial console last...
            "console=tty1 root=PARTUUID=2c066f07-02 rootfstype=ext4 fsck.repair=yes rootwait resize "
            "console=ttyS0,115200 "
            # ...and what the test adds.
            "8250.nr_uarts=1 watchdog_disarm=0 systemd.watchdog_sec=off",
        )

    def test_a_cmdline_txt_without_a_root_or_a_serial_console_fails(self):
        with self.assertRaisesRegex(Failure, "names no root file system"):
            boot_test.kernel_command_line("console=serial0,115200 console=tty1 quiet\n")
        with self.assertRaisesRegex(Failure, "has no console=serial0"):
            boot_test.kernel_command_line("console=tty1 root=/dev/mmcblk0p2\n")

    def test_the_initramfs_is_loaded_when_config_txt_says_so(self):
        self.assertTrue(boot_test.uses_initramfs(CONFIG))
        self.assertTrue(boot_test.uses_initramfs("auto_initramfs = 1\n"))
        for config in ("", "#auto_initramfs=1\n", "auto_initramfs=0\n"):
            self.assertFalse(boot_test.uses_initramfs(config), config)

    def test_qemu_emulates_a_pi_3_and_exposes_only_ssh_to_this_machine(self):
        command = boot_test.qemu_command(
            "image.img", kernel="kernel8.img", device_tree="bcm2710-rpi-3-b.dtb", initramfs="initramfs8",
            command_line="root=/dev/mmcblk0p2 rootwait", console="console.log", ssh_port=2222,
        )
        self.assertEqual(command[0], "qemu-system-aarch64")
        self.assertEqual(command.count("-serial"), 2)
        first = command.index("-serial")
        # The second serial port is the console; the first is Bluetooth's.
        self.assertEqual(command[first:first + 4], ["-serial", "null", "-serial", "file:console.log"])
        del command[first:first + 2]
        options = dict(zip(command[1::2], command[2::2]))
        self.assertEqual(options["-machine"], "raspi3b")
        self.assertEqual(options["-kernel"], "kernel8.img")
        self.assertEqual(options["-dtb"], "bcm2710-rpi-3-b.dtb")
        self.assertEqual(options["-append"], "root=/dev/mmcblk0p2 rootwait")
        self.assertEqual(options["-drive"], "file=image.img,if=sd,format=raw")
        self.assertEqual(options["-netdev"], "user,id=net0,hostfwd=tcp:127.0.0.1:2222-:22")
        self.assertEqual(options["-serial"], "file:console.log")
        self.assertEqual(command[-2:], ["-initrd", "initramfs8"])
        self.assertIn("-no-reboot", command)
        # The runners have no KVM, and raspi3b could not use it.
        self.assertNotIn("kvm", " ".join(command))

    def test_qemu_gets_no_initramfs_when_the_image_uses_none(self):
        command = boot_test.qemu_command(
            "image.img", kernel="k", device_tree="d", initramfs=None, command_line="root=x", console="c", ssh_port=1,
        )
        self.assertNotIn("-initrd", command)

    def test_waiting_ends_with_the_last_reason(self):
        reasons = iter(["first", "second"] + ["last"] * 1000)

        def probe():
            raise NotYet(next(reasons))

        with self.assertRaisesRegex(Failure, r"^the unit is not up within 0\.2 s: last$"):
            boot_test.wait_until(probe, what="the unit is not up", timeout=0.2, poll=0.01)

    def test_waiting_ends_at_once_with_any_other_failure(self):
        def probe():
            raise Failure("the connection is lost")

        started = time.monotonic()
        with self.assertRaisesRegex(Failure, "^the connection is lost$"):
            boot_test.wait_until(probe, what="x", timeout=30, poll=0.01)
        self.assertLess(time.monotonic() - started, 5)

    def test_waiting_ends_at_once_when_what_it_needs_is_gone(self):
        def gone():
            raise Failure("QEMU ended")

        started = time.monotonic()
        with self.assertRaisesRegex(Failure, "^QEMU ended$"):
            boot_test.wait_until(lambda: None, what="x", timeout=30, poll=0.01, alive=gone)
        self.assertLess(time.monotonic() - started, 5)

    def test_waiting_does_not_swallow_the_end_of_the_whole_test(self):
        def probe():
            raise boot_test.Stopped("out of time")

        with self.assertRaises(boot_test.Stopped):
            boot_test.wait_until(probe, what="x", timeout=5, poll=0.01)


class FakeMachineCase(unittest.TestCase):
    """An image to boot, with stand-ins for QEMU, the image tools and the guest."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.state = self.temp / "state"
        self.work = self.temp / "work"
        bin_directory = self.temp / "bin"
        bin_directory.mkdir()
        for tool in ("mtype", "mcopy", "debugfs", "qemu-system-aarch64", "ssh-keyscan", "ssh"):
            (bin_directory / tool).symlink_to(FAKE_TOOLS)

        raw = self.temp / "pi-forge-test.img"
        raw.write_bytes(disk_image((0x0C, 2, 2), (0x83, 4, 2)))
        subprocess.run(["xz", "-k", str(raw)], check=True)
        self.image = raw.with_name(raw.name + ".xz")

        self.scenario = {
            "boot_files": {
                "cmdline.txt": CMDLINE, "config.txt": CONFIG,
                "kernel8.img": "kernel", "bcm2710-rpi-3-b.dtb": "device tree", "initramfs8": "initramfs",
            },
            "etc_ssh": [".", "..", "moduli", "ssh_config", "sshd_config", "sshd_config.d"],
            "qemu": {"exit": None},
            "keyscan": {"silent_calls": 2, "keys": [HOST_KEY]},
            "guest": [],
        }
        self.environment = {
            "PATH": f"{bin_directory}:{os.environ['PATH']}",
            "FAKE_SCENARIO": str(self.temp / "scenario.json"),
            "FAKE_STATE": str(self.state),
        }
        # The device API of the agent's check, for the boots in this process.
        self.apis = []

        def device_api():
            api = FakeDeviceApi(**self.api)
            self.apis.append(api)
            return api

        self.api = {}
        patcher = mock.patch.object(boot_test, "DeviceApi", device_api)
        patcher.start()
        self.addCleanup(patcher.stop)
        saved = {name: os.environ.get(name) for name in self.environment}
        os.environ.update(self.environment)
        self.addCleanup(lambda: [
            os.environ.pop(name) if value is None else os.environ.__setitem__(name, value)
            for name, value in saved.items()
        ])

    def write_scenario(self, guest, sudo):
        """Start a boot afresh; `guest` answers come before those of a healthy guest."""
        for directory in (self.state, self.work):
            shutil.rmtree(directory, ignore_errors=True)
            directory.mkdir()
        self.scenario["guest"] = [*guest, *healthy_guest(sudo)]
        (self.temp / "scenario.json").write_text(json.dumps(self.scenario), encoding="utf-8")

    def assert_qemu_stopped(self):
        pid_file = self.state / "qemu-pid"
        if pid_file.exists():
            with self.assertRaises(ProcessLookupError, msg="QEMU still runs after the test"):
                os.kill(int(pid_file.read_text()), 0)


@unittest.skipUnless(shutil.which("xz") and shutil.which("ssh-keygen"), "needs xz and ssh-keygen")
class BootTest(FakeMachineCase):
    """The whole test: every check and every time limit."""

    def boot(self, variant="ao", sudo=True, guest=(), limits=QUICK, interfaces=False):
        """Run the test; return what it printed."""
        self.write_scenario(guest, sudo)
        options = boot_test.Options(image=self.image, variant=variant, passwordless_sudo=sudo, ao_revision=REVISION,
                                    interfaces=interfaces)
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                boot_test.boot_test(options, limits, self.work)
        finally:
            self.assert_qemu_stopped()
        return output.getvalue()

    def assert_fails(self, message, **arguments):
        with self.assertRaises(Failure) as raised:
            self.boot(**arguments)
        self.assertIn(message, str(raised.exception))
        return str(raised.exception)

    def ssh_calls(self):
        return [json.loads(line) for line in (self.state / "ssh-calls").read_text().splitlines()]

    # ------------------------------------------------------------ passes

    def test_the_ao_image_passes(self):
        output = self.boot("ao", sudo=True)
        for line in (
            "ok: the image has no SSH host keys",
            "ok: wrote user-data and network-config as Raspberry Pi Imager does: user imager-test, "
            "hostname imager-firstboot, passwordless sudo on",
            "ok: SSH login as imager-test with the key",
            "ok: cloud-init is done and reports no errors",
            "ok: the boot finished, the system is running",
            "ok: the hostname is imager-firstboot",
            "ok: passwordless sudo is on, and `sudo -n` runs as root",
            "ok: the first boot generated the SSH host keys that sshd presents (ssh-ed25519)",
            "ok: ao.service is active and runs `/opt/ao-host/resources/daemon/ao daemon` as ao",
            f"ok: the daemon is of AO_REVISION {REVISION}: 0.16.1 commit {REVISION[:12]} built",
            "ok: pi-forge-agent is off after the first boot: its path unit waits, its service has not run, "
            "it has no state and has sent nothing",
            f"ok: `sudo -n pi-forge-agent enroll http://10.0.2.2:18067` enrolled key {FINGERPRINT}, pending",
            f"ok: the agent reports model '{MODEL}', image pi-forge-ao nightly, wired link eth0 10.0.2.15, "
            "agent version 0.1.0, boot order none",
            "ok: pi-forge-agent.service runs, and its key, made on the device, is root's alone",
        ):
            self.assertIn(line, output)
        self.assertNotIn("emeet", output)
        # The control page's part: the fingerprint the agent printed is approved.
        (api,) = self.apis
        self.assertEqual(api.approved, [FINGERPRINT])
        self.assertTrue(api.stopped)

    def test_the_emeet_image_passes_without_passwordless_sudo(self):
        output = self.boot("emeet", sudo=False)
        # Without root there is no enrolling the agent: no device API, no check.
        self.assertEqual(self.apis, [])
        self.assertNotIn("pi-forge-agent", output)
        for line in (
            "passwordless sudo off",
            "ok: passwordless sudo is off: `sudo -n` wants a password, and the user is in the sudo group",
            "ok: one emeet-pixyd runs, as pixy, in emeet-pixyd.service of the user manager of pixy",
            "ok: it answers on http://127.0.0.1:8090/api/stream: 503, no camera device",
        ):
            self.assertIn(line, output)
        self.assertNotIn("ao.service", output)

    def test_the_image_boots_with_its_own_kernel_and_the_seed_of_this_boot(self):
        self.boot()
        qemu = json.loads((self.state / "qemu-arguments").read_text())

        def option(name):
            return qemu[qemu.index(name) + 1]

        self.assertEqual(Path(option("-kernel")).read_text(), "kernel")
        self.assertEqual(Path(option("-dtb")).read_text(), "device tree")
        self.assertEqual(Path(option("-initrd")).read_text(), "initramfs")
        self.assertEqual(option("-append"), boot_test.kernel_command_line(CMDLINE))
        raw = self.work / "image.img"
        self.assertEqual(option("-drive"), f"file={raw},if=sd,format=raw")
        self.assertEqual(raw.stat().st_size, 4096)  # 3072 bytes, grown

        public_key = (self.work / "login-key.pub").read_text().strip()
        self.assertTrue(public_key.startswith("ssh-ed25519 "))
        seed = boot_test.seed(public_key, True)
        self.assertEqual((self.state / "written-user-data").read_text(), seed["user-data"])
        self.assertEqual((self.state / "written-network-config").read_text(), seed["network-config"])

    def test_every_ssh_call_is_bounded_and_checks_the_host_key(self):
        self.boot()
        calls = self.ssh_calls()
        self.assertGreater(len(calls), 8)
        for call in calls:
            with self.subTest(command=call[-1]):
                self.assertEqual(call[0], "-n")
                self.assertEqual(call[-2], "imager-test@127.0.0.1")
                self.assertEqual(call[call.index("-i") + 1], str(self.work / "login-key"))
                for option in (
                    "BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes",
                    f"UserKnownHostsFile={self.work / 'known_hosts'}",
                    "ConnectTimeout=30", "ServerAliveInterval=15", "ServerAliveCountMax=4",
                ):
                    self.assertIn(option, call)
                # ssh says why it gave up.
                self.assertNotIn("LogLevel", " ".join(call))
        self.assertEqual((self.work / "known_hosts").read_text(), f"[127.0.0.1]:2222 {' '.join(HOST_KEY)}\n")

    # ------------------------------------------- Imager's rpi: section

    def boot_interfaces(self, **arguments):
        """The interfaces case, in a guest that restarts after its first boot."""
        self.scenario["qemu"] = {"exit": None, "restart": RESTART}
        return self.boot(interfaces=True, **arguments)

    def qemu_calls(self):
        return [json.loads(line) for line in (self.state / "qemu-calls").read_text().splitlines()]

    def test_every_interface_and_the_usb_gadget_pass(self):
        output = self.boot_interfaces(variant="emeet")
        for line in (
            "ok: the image's config.txt has, for the board, none of dtparam=i2c_arm=on, dtparam=spi=on, "
            "dtoverlay=w1-gpio, enable_uart=1 and no dtoverlay=dwc2 overlay",
            "ok: wrote user-data and network-config as Raspberry Pi Imager does: user imager-test, hostname "
            "imager-firstboot, passwordless sudo on, every interface, serial Console & Hardware and the USB gadget",
            "ok: the first boot restarted the guest ('reboot: Restarting system', QEMU ended with exit code 0)",
            "ok: cloud-init ran cc_raspberry_pi, and raspi-config says I2C, SPI, 1-Wire, the serial console and the "
            "UART are on",
            "ok: config.txt has dtparam=i2c_arm=on, dtparam=spi=on, dtoverlay=w1-gpio, enable_uart=1, and "
            "cmdline.txt the serial console console=serial0,115200",
            "ok: the USB gadget is on: `rpi-usb-gadget status` says so, config.txt has "
            "dtoverlay=dwc2,dr_mode=peripheral, /etc/modules-load.d/usb-gadget.conf loads g_ether, and "
            "rpi-usb-gadget-ics.service enabled",
            # The other checks run after the restart as in any boot.
            "ok: passwordless sudo is on, and `sudo -n` runs as root",
            "ok: one emeet-pixyd runs, as pixy",
            "ok: pi-forge-agent.service runs",
        ):
            self.assertIn(line, output)
        self.assertEqual(output.count("Starting QEMU: "), 2)
        self.assertLess(output.index("ok: the first boot restarted the guest"), output.index("ok: sshd answers"))
        # The first boot with the image's cmdline.txt, the second with the one
        # the first boot left, each with its own console.
        first, second = self.qemu_calls()

        def option(call, name):
            return call[call.index(name) + 1]

        self.assertEqual(option(first, "-append"), boot_test.kernel_command_line(CMDLINE))
        self.assertEqual(option(second, "-append"), boot_test.kernel_command_line(RESTARTED_CMDLINE))
        self.assertEqual([arg for arg in first if arg.startswith("file:")], [f"file:{self.work / 'console.log'}"])
        self.assertEqual([arg for arg in second if arg.startswith("file:")],
                         [f"file:{self.work / 'console-restarted.log'}"])
        self.assertEqual(first[:first.index("-append")], second[:second.index("-append")])
        self.assertIn("rpi:\n  enable_usb_gadget: true\n", (self.state / "written-user-data").read_text())
        self.assertIn("reboot: Restarting system", (self.work / "console.log").read_text())

    def test_the_interfaces_case_reports_the_restart_as_a_phase(self):
        self.scenario["qemu"] = {"exit": None, "restart": RESTART}
        self.write_scenario((), True)
        options = boot_test.Options(image=self.image, variant="ao", passwordless_sudo=True, ao_revision=REVISION,
                                    interfaces=True)
        with contextlib.redirect_stdout(io.StringIO()):
            times = boot_test.boot_test(options, QUICK, self.work)
        self.assert_qemu_stopped()
        self.assertEqual(list(times), ["prepare", "boot until the restart", "boot", "checks"])

    def test_the_usb_gadget_of_rpi_usb_gadget_1_1(self):
        # A configfs gadget (libcomposite) and a unit of its own.
        output = self.boot_interfaces(guest=[
            answer(r"^cat /etc/modules-load\.d/usb-gadget\.conf$", "libcomposite\n"),
            answer(r"^systemctl list-unit-files ", "rpi-usb-gadget-ics.service enabled enabled\n"
                                                   "rpi-usb-gadget.service enabled enabled\n"),
        ])
        self.assertIn("/etc/modules-load.d/usb-gadget.conf loads libcomposite, and rpi-usb-gadget-ics.service, "
                      "rpi-usb-gadget.service enabled", output)

    def test_a_host_mode_of_the_usb_controller_for_another_board_is_no_gadget(self):
        # The image's config.txt (CONFIG) has dtoverlay=dwc2,dr_mode=host
        # under [cm5]: it doesn't apply to the board, so the test boots.
        self.assertIn("[cm5]\ndtoverlay=dwc2,dr_mode=host\n", CONFIG)
        self.assertIn("ok: the first boot restarted the guest", self.boot_interfaces())

    def test_a_host_mode_of_the_usb_controller_for_every_board_fails_before_it_boots(self):
        self.scenario["boot_files"]["config.txt"] = CONFIG + "dtoverlay=dwc2,dr_mode=host\n"  # under [all]
        self.scenario["qemu"] = {"exit": None, "restart": RESTART}
        with self.assertRaises(Failure) as raised:
            self.boot(interfaces=True)
        self.assertEqual(str(raised.exception), "the image's config.txt already has dtoverlay=dwc2,dr_mode=host")
        self.assertFalse((self.state / "qemu-arguments").exists())

    def test_an_image_whose_config_txt_has_the_rpi_section_already_fails_before_it_boots(self):
        for line in ("enable_uart=1", "dtoverlay=dwc2"):
            with self.subTest(line=line):
                self.scenario["boot_files"]["config.txt"] = CONFIG + f"{line}\n"  # under [all]
                self.scenario["qemu"] = {"exit": None, "restart": RESTART}
                with self.assertRaises(Failure) as raised:
                    self.boot(interfaces=True)
                self.assertEqual(str(raised.exception), f"the image's config.txt already has {line}")
                self.assertFalse((self.state / "qemu-arguments").exists())

    def test_a_guest_that_never_restarts_fails_within_the_limit(self):
        started = time.monotonic()
        with self.assertRaises(Failure) as raised:
            self.boot(interfaces=True)
        self.assertIn("the guest did not restart (cc_raspberry_pi restarts it once it has applied the rpi: section) "
                      "within 2 s: the guest is still running, cloud-init is not reachable", str(raised.exception))
        self.assertLess(time.monotonic() - started, 10)

    def test_a_cloud_init_that_finishes_without_the_restart_fails_with_what_it_logged(self):
        # cc_raspberry_pi failed: cloud-init says so, and the test shows why.
        log = ("2027-01-02 05:40:01,123 - cc_raspberry_pi.py[DEBUG]: Enable rpi-usb-gadget mode: True\n"
               "2027-01-02 05:40:16,456 - util.py[WARNING]: Running module raspberry_pi failed\n"
               "Traceback (most recent call last):\n"
               "subprocess.TimeoutExpired: Command '['/usr/bin/rpi-usb-gadget', 'on', '-f']' timed out after 15 seconds\n")
        guest = [
            answer(r"^cloud-init status$", "status: error\n", code=1),
            answer(r"^cloud-init status --long$", "status: error\nerrors:\n\t- Running module raspberry_pi failed\n",
                   code=1),
            answer(r"^sudo -n grep -E 'raspberry_pi\|.*' /var/log/cloud-init\.log$", log),
        ]
        started = time.monotonic()
        with self.assertRaises(Failure) as raised:
            self.boot(interfaces=True, guest=guest)
        message = str(raised.exception)
        self.assertTrue(message.startswith("cloud-init finished (error) and the guest did not restart within 0.3 s:\n"
                                           "status: error\nerrors:\n\t- Running module raspberry_pi failed\n"
                                           "cloud-init.log:\n"), message)
        self.assertIn("timed out after 15 seconds", message)
        self.assertLess(time.monotonic() - started, 10)
        # sudo for the log, which only root may read; the login key and the host key checked.
        grep = [call for call in self.ssh_calls() if call[-1].startswith("sudo -n grep")]
        self.assertEqual(len(grep), 1)
        self.assertIn("StrictHostKeyChecking=yes", grep[0])

    def test_the_restart_is_awaited_while_cloud_init_runs(self):
        with self.assertRaises(Failure) as raised:
            self.boot(interfaces=True, guest=[answer(r"^cloud-init status$", "status: running\n")])
        self.assertIn("within 2 s: the guest is still running, cloud-init is running", str(raised.exception))

    def test_a_guest_that_stops_without_restarting_fails(self):
        self.scenario["qemu"] = {"exit": None, "restart": RESTART, "restart_line": False}
        with self.assertRaises(Failure) as raised:
            self.boot(interfaces=True)
        self.assertEqual(str(raised.exception), "QEMU ended with exit code 0 before the guest restarted: (no output)")
        self.assertEqual(len(self.qemu_calls()), 1)

    def test_what_cc_raspberry_pi_did_not_set_fails(self):
        for guest, message in (
            ([answer(r"^sudo -n ls /var/lib/cloud/instance/sem$", "config_locale\n")],
             "cloud-init has not run cc_raspberry_pi: no semaphore of it among ['config_locale']"),
            ([answer(r"^sudo -n raspi-config nonint get_spi$", "1\n"),
              answer(r"^sudo -n raspi-config nonint get_serial_hw$", "1\n")],
             "raspi-config says these are off: SPI (get_spi says '1'), the UART (get_serial_hw says '1')"),
            ([answer(r"^cat /boot/firmware/config\.txt$", CONFIG + "#dtoverlay=w1-gpio\ndtparam=i2c_arm=on\n")],
             "config.txt lacks dtparam=spi=on, dtoverlay=w1-gpio, enable_uart=1"),
            # The lines, but for another board only.
            ([answer(r"^cat /boot/firmware/config\.txt$", RESTARTED_CONFIG.replace("dtoverlay=w1-gpio", "[pi5]\ndtoverlay=w1-gpio"))],
             "config.txt lacks dtoverlay=w1-gpio, enable_uart=1"),
            ([answer(r"^cat /boot/firmware/cmdline\.txt$", "console=tty1 root=PARTUUID=2c066f07-02 rootwait\n")],
             "cmdline.txt has no serial console console=serial0,115200: console=tty1 root=PARTUUID=2c066f07-02 "
             "rootwait"),
            ([answer(r"^cat /boot/firmware/config\.txt$", CONFIG + "\n".join(boot_test.INTERFACE_LINES))],
             "config.txt has no dtoverlay=dwc2,dr_mode=peripheral for the board, for the USB gadget: no overlay"),
            # Only the Compute Module 5's host mode, which is not for the board.
            ([answer(r"^cat /boot/firmware/config\.txt$", RESTARTED_CONFIG.replace(
                "dtoverlay=dwc2,dr_mode=peripheral\n", "[cm5]\ndtoverlay=dwc2,dr_mode=peripheral\n"))],
             "config.txt has no dtoverlay=dwc2,dr_mode=peripheral for the board, for the USB gadget: no overlay"),
            ([answer(r"^sudo -n rpi-usb-gadget status$", "USB Gadget mode is off\n")],
             "`rpi-usb-gadget status` does not say it is on: USB Gadget mode is off"),
            ([answer(r"^cat /etc/modules-load\.d/usb-gadget\.conf$", code=1, stderr="No such file or directory\n")],
             "`cat /etc/modules-load.d/usb-gadget.conf` failed in the guest with exit code 1"),
            ([answer(r"^cat /etc/modules-load\.d/usb-gadget\.conf$", "i2c-dev\n")],
             "/etc/modules-load.d/usb-gadget.conf loads no gadget module (g_ether or libcomposite)"),
            ([answer(r"^systemctl list-unit-files ", "rpi-usb-gadget-ics.service disabled enabled\n"
                                                     "rpi-usb-gadget.service enabled enabled\n")],
             "the USB gadget's units are not all enabled: {'rpi-usb-gadget-ics.service': 'disabled'}"),
            ([answer(r"^systemctl list-unit-files ", "")], "the image has no rpi-usb-gadget-ics.service: {}"),
        ):
            with self.subTest(message=message):
                with self.assertRaises(Failure) as raised:
                    self.boot_interfaces(guest=guest)
                self.assertIn(message, str(raised.exception))
                self.assert_qemu_stopped()

    def test_a_discarded_boot_of_the_interfaces_case_keeps_both_consoles_and_starts_from_a_new_card(self):
        self.scenario["guest_once"] = [NO_LOGIND]
        output = self.boot_interfaces()
        self.assertIn("Discarding this boot and booting the image once more.", output)
        self.assertEqual(output.count("ok: the first boot restarted the guest"), 2)
        self.assertEqual(output.count("Starting QEMU: "), 4)
        self.assertLessEqual(
            {"console-discarded.log", "console-restarted-discarded.log", "console.log", "console-restarted.log"},
            {path.name for path in self.work.iterdir()},
        )

    # --------------------------------------------------------- the boot

    def test_an_image_with_host_keys_fails_before_it_boots(self):
        self.scenario["etc_ssh"] += ["ssh_host_ed25519_key", "ssh_host_ed25519_key.pub"]
        self.assert_fails("the image ships SSH host keys: ['ssh_host_ed25519_key', 'ssh_host_ed25519_key.pub']")
        self.assertFalse((self.state / "qemu-arguments").exists())

    def test_an_unreadable_etc_ssh_fails(self):
        self.scenario["etc_ssh"] = []
        self.assert_fails("cannot read /etc/ssh of the image")

    def test_an_image_without_a_kernel_fails(self):
        del self.scenario["boot_files"]["kernel8.img"]
        self.assert_fails("copying kernel8.img from the boot partition failed with exit code 1")

    def test_a_boot_that_hangs_fails_within_the_limit(self):
        self.scenario["keyscan"]["silent_calls"] = 10**6
        started = time.monotonic()
        self.assert_fails("sshd did not answer within 1 s")
        self.assertLess(time.monotonic() - started, 10)

    def test_a_guest_that_powers_off_fails_at_once(self):
        self.scenario["qemu"] = {"exit": 1}
        self.scenario["keyscan"]["silent_calls"] = 10**6
        message = self.assert_fails("QEMU ended with exit code 1 while the guest was needed", limits=boot_test.Limits(poll=0.05))
        self.assertIn("the fake machine gives up", message)

    def test_qemu_that_ignores_sigterm_is_killed(self):
        self.scenario["qemu"] = {"exit": None, "ignore_sigterm": True}
        self.boot()  # asserts that QEMU is gone

    def test_a_missing_qemu_fails(self):
        (self.temp / "bin/qemu-system-aarch64").unlink()
        os.environ["PATH"] = f"{self.temp / 'bin'}:/usr/bin:/bin"
        if shutil.which("qemu-system-aarch64"):
            self.skipTest("QEMU is installed")
        self.assert_fails("not installed: qemu-system-aarch64")
        self.assertEqual(list(self.work.iterdir()), [], "the image was decompressed first")

    # -------------------------------------------------------- the checks

    def test_a_login_the_guest_refuses_fails(self):
        # What a user-data without the SSH key leads to.
        refused = answer(r"^id -un$", code=255, stderr="imager-test@127.0.0.1: Permission denied (publickey).\n")
        started = time.monotonic()
        self.assert_fails(
            "the SSH login as imager-test with the key failed with exit code 255: "
            "imager-test@127.0.0.1: Permission denied (publickey).",
            guest=[refused], limits=boot_test.Limits(poll=0.05),
        )
        # At once: a refused key is not waited for.
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual([call[-1] for call in self.ssh_calls()], ["id -un"])

    def test_a_guest_too_busy_for_the_first_login_is_waited_for(self):
        self.scenario["guest_once"] = [
            answer(r"^id -un$", code=255, stderr="Timeout, server 127.0.0.1 not responding.\n"),
        ]
        output = self.boot()
        self.assertIn("ok: SSH login as imager-test with the key", output)
        self.assertEqual([call[-1] for call in self.ssh_calls()][:2], ["id -un", "id -un"])

    def test_a_guest_that_never_completes_the_login_fails_within_the_limit(self):
        silent = answer(r"^id -un$", code=255, stderr="Timeout, server 127.0.0.1 not responding.\n")
        self.assert_fails(
            "no SSH login as imager-test within 0.5 s: ssh exited with 255: Timeout, server 127.0.0.1 not responding.",
            guest=[silent],
        )

    def test_a_login_as_another_user_fails(self):
        self.assert_fails("logged in as 'pi', not as imager-test", guest=[answer(r"^id -un$", "pi\n")])

    def test_an_ssh_command_that_hangs_fails_within_the_limit(self):
        started = time.monotonic()
        self.assert_fails("`hostname` in the guest did not finish within 1 s", guest=[answer(r"^hostname$", seconds=30)])
        self.assertLess(time.monotonic() - started, 10)

    def test_a_lost_connection_fails(self):
        lost = answer(r"^cat /etc/hostname$", code=255, stderr="Connection to 127.0.0.1 timed out\n")
        self.assert_fails("no SSH connection for `cat /etc/hostname`: Connection to 127.0.0.1 timed out", guest=[lost])

    def test_a_boot_without_logind_on_the_bus_is_discarded_and_the_image_boots_once_more(self):
        self.scenario["guest_once"] = [NO_LOGIND]
        output = self.boot(variant="emeet")
        self.assertIn(
            "WARNING: systemd-logind is not on the system bus: Failed to get credentials: No such device or address. "
            "Discarding this boot and booting the image once more.\n",
            output,
        )
        self.assertEqual(output.count("Starting QEMU: "), 2)
        self.assertEqual(output.count("ok: wrote user-data and network-config"), 2, "the second boot is a first boot")
        self.assertIn("ok: systemd-logind is on the system bus\n", output)
        self.assertIn("ok: one emeet-pixyd runs, as pixy", output)
        # Nothing of the discarded boot is left but its console.
        self.assertEqual(
            sorted(path.name for path in self.work.iterdir()),
            ["bcm2710-rpi-3-b.dtb", "console-discarded.log", "console.log", "image.img", "initramfs8", "kernel8.img",
             "known_hosts", "login-key", "login-key.pub", "network-config", "qemu.log", "user-data"],
        )
        # No check ran in the discarded boot after the one that found the fault.
        commands = [call[-1] for call in self.ssh_calls()]
        self.assertEqual(commands[:3], ["id -un", LOGIND_ON_THE_BUS, "id -un"])

    def test_the_time_of_a_discarded_boot_is_reported(self):
        self.scenario["guest_once"] = [NO_LOGIND]
        self.write_scenario((), True)
        options = boot_test.Options(image=self.image, variant="ao", passwordless_sudo=True, ao_revision=REVISION)
        with contextlib.redirect_stdout(io.StringIO()):
            times = boot_test.boot_test(options, QUICK, self.work)
        self.assert_qemu_stopped()
        self.assertEqual(list(times), ["discarded boot", "prepare", "boot", "checks"])

    def test_logind_missing_in_the_second_boot_too_fails(self):
        self.assert_fails(
            "systemd-logind is not on the system bus: Failed to get credentials: No such device or address "
            "(in the second boot as in the first)",
            guest=[NO_LOGIND],
        )
        self.assertEqual((self.state / "keyscan-calls").read_text(), "4", "the image booted more or less than twice")

    def test_cloud_init_errors_fail(self):
        for code, status in (
            (1, "status: error\nerrors:\n- apt failed\n"),
            (2, "status: done\nerrors:\n- apt failed\n"),
            (0, "status: running\nerrors: []\n"),
            (1, "status: done\nerrors: []\n"),
        ):
            with self.subTest(code=code, status=status):
                self.assert_fails(
                    "cloud-init did not finish the first boot without errors: " + status.strip(),
                    guest=[answer(r"cloud-init status", status, code=code)],
                )

    def test_cloud_init_warnings_pass_and_are_shown(self):
        # What Raspberry Pi OS itself causes: its cloud.cfg names a module it does not ship.
        warned = answer(
            r"cloud-init status", code=2,
            stdout="...status: done\nextended_status: degraded done\nerrors: []\nrecoverable_errors:\n"
                   "WARNING:\n\t- Could not find module named cc_netplan_nm_patch\n",
        )
        output = self.boot(guest=[warned])
        self.assertIn(
            "ok: cloud-init is done and reports no errors\nrecoverable_errors:\nWARNING:\n"
            "\t- Could not find module named cc_netplan_nm_patch\nok: the boot finished",
            output,
        )

    def test_cloud_init_that_never_finishes_fails(self):
        self.assert_fails("cloud-init did not finish the first boot", guest=[answer(r"cloud-init status", "....", code=124)])

    def test_a_boot_that_never_finishes_fails(self):
        self.assert_fails(
            "the boot did not finish within 1 s: the system is starting",
            guest=[answer(r"is-system-running", "starting\n", code=124)],
        )

    def test_a_degraded_system_passes_and_lists_the_failed_units(self):
        output = self.boot(guest=[
            answer(r"is-system-running", "degraded\n", code=1),
            answer(r"^systemctl --failed", "hciuart.service loaded failed failed Configure Bluetooth Modems\n"),
        ])
        self.assertIn("ok: the boot finished, the system is degraded\nhciuart.service loaded failed", output)

    def test_another_hostname_fails(self):
        self.assert_fails(
            "`hostname` says 'raspberrypi', the user-data sets imager-firstboot",
            guest=[answer(r"^hostname$", "raspberrypi\n")],
        )
        self.assert_fails(
            "`cat /etc/hostname` says 'raspberrypi'", guest=[answer(r"^cat /etc/hostname$", "raspberrypi\n")],
        )

    def test_sudo_that_wants_a_password_fails_when_passwordless_sudo_is_on(self):
        wants = answer(r"^sudo -n true$", code=1, stderr="sudo: a password is required\n")
        self.assert_fails(
            "passwordless sudo is on, but `sudo -n true` failed: sudo: a password is required", sudo=True, guest=[wants],
        )

    def test_sudo_without_a_password_fails_when_passwordless_sudo_is_off(self):
        self.assert_fails(
            "passwordless sudo is off, but `sudo -n true` worked without a password",
            sudo=False, guest=[answer(r"^sudo -n true$")],
        )

    def test_sudo_that_fails_for_another_reason_fails(self):
        self.assert_fails(
            "`sudo -n true` did not fail for want of a password: bash: sudo: command not found",
            sudo=False, guest=[answer(r"^sudo -n true$", code=127, stderr="bash: sudo: command not found\n")],
        )
        self.assert_fails(
            "imager-test is not in the sudo group", sudo=False, guest=[answer(r"^id -nG$", "imager-test adm\n")],
        )

    def test_a_host_key_that_is_not_in_etc_ssh_fails(self):
        self.assert_fails(
            "sshd presents host keys that are not in /etc/ssh: [('ssh-ed25519', 'AAAAC3NzaC1lZDI1NTE5AAAAIHostKeyOfTheFirstBoot')]",
            guest=[answer(r"^cat /etc/ssh/ssh_host_", "ssh-ed25519 AAAAOther root@host\n")],
        )

    def test_an_ao_service_that_is_not_running_fails(self):
        status = answer(r"^systemctl status ao\.service", "ao.service - NNTin AO host\n   Loaded: loaded (disabled)\n", code=3)
        for properties in (
            "ActiveState=inactive\nSubState=dead\nMainPID=0\nNRestarts=0\n",
            "ActiveState=activating\nSubState=auto-restart\nMainPID=0\nNRestarts=3\n",
            "ActiveState=active\nSubState=running\nMainPID=612\nNRestarts=1\n",
        ):
            with self.subTest(properties=properties):
                message = self.assert_fails(
                    "ao.service is not active and running without a restart",
                    guest=[answer(r"^systemctl show ao\.service ", properties), status],
                )
                self.assertIn("Loaded: loaded (disabled)", message)

    def test_an_ao_service_that_runs_something_else_fails(self):
        self.assert_fails(
            "ao.service runs ['root', '/usr/local/bin/ao daemon'], not `/opt/ao-host/resources/daemon/ao daemon` as ao",
            guest=[answer(r"^ps -o user= -o args= -p 612$", "root     /usr/local/bin/ao daemon\n")],
        )

    def test_an_ao_daemon_of_another_revision_fails(self):
        other = "0" * 40
        self.assert_fails(
            f"/opt/ao-host/REVISION is {other}, AO_REVISION is {REVISION}",
            guest=[answer(r"^cat /opt/ao-host/REVISION$", other + "\n")],
        )
        for version in ("0.16.1 commit 000000000000 built 2026-12-23\n", "0.16.1\n"):
            with self.subTest(version=version):
                self.assert_fails(
                    f"the daemon is not of AO_REVISION {REVISION}", guest=[answer(r"daemon/ao version$", version)],
                )

    def test_emeet_pixyd_that_does_not_start_fails_within_the_limit(self):
        started = time.monotonic()
        message = self.assert_fails(
            "emeet-pixyd did not start within 0.5 s: expected one emeet-pixyd process, of pixy, found: []",
            variant="emeet", guest=[answer(r"^ps -C emeet-pixyd ", code=1)],
        )
        self.assertLess(time.monotonic() - started, 10)
        # With the status of the user manager, which has its journal.
        self.assertTrue(message.endswith("\nuser@999.service - User Manager for UID 999"), message)

    def test_a_user_manager_that_failed_fails_at_once(self):
        started = time.monotonic()
        message = self.assert_fails(
            "user@999.service, the user manager of pixy, failed\n",
            variant="emeet", limits=boot_test.Limits(poll=0.05),
            guest=[
                answer(r"^systemctl show user@999\.service ", "ActiveState=failed\n"),
                answer(r"^systemctl status user@999\.service ", "Active: failed (Result: timeout)\n", code=3),
            ],
        )
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("Active: failed (Result: timeout)", message)

    def test_emeet_pixyd_of_a_login_user_fails(self):
        self.assert_fails(
            "expected one emeet-pixyd process, of pixy, found: [['pixy', '740'], ['imager-test', '901']]",
            variant="emeet", guest=[answer(r"^ps -C emeet-pixyd ", "pixy 740\nimager-test 901\n")],
        )

    def test_emeet_pixyd_outside_the_user_manager_of_pixy_fails(self):
        self.assert_fails(
            "emeet-pixyd did not start within 0.5 s: emeet-pixyd runs in 0::/system.slice/emeet-pixyd.service, "
            "not in 0::/user.slice/user-999.slice/user@999.service",
            variant="emeet", guest=[answer(r"^cat /proc/740/cgroup$", "0::/system.slice/emeet-pixyd.service\n")],
        )

    def test_emeet_pixyd_that_does_not_answer_fails(self):
        refused = answer(r"^python3 -c ", code=1, stderr="urllib.error.URLError: <urlopen error [Errno 111] Connection refused>\n")
        self.assert_fails("Connection refused", variant="emeet", guest=[refused])
        self.assert_fails(
            "does not answer 503 and `no camera device`: '200\\nok'",
            variant="emeet", guest=[answer(r"^python3 -c ", "200\nok\n")],
        )


    # --------------------------------------------------------- the agent

    def test_the_emeet_image_checks_the_agent_with_passwordless_sudo(self):
        output = self.boot("emeet", sudo=True)
        self.assertIn("ok: pi-forge-agent.service runs, and its key, made on the device, is root's alone", output)

    def test_an_agent_path_unit_that_is_not_enabled_fails(self):
        self.assert_fails(
            "pi-forge-agent.path must be enabled and pi-forge-agent.service only started by it (static): "
            "disabled\nstatic",
            guest=[answer(r"^systemctl is-enabled pi-forge-agent", "disabled\nstatic\n", code=1)],
        )

    def test_an_agent_service_that_is_enabled_fails(self):
        self.assert_fails(
            "only started by it (static): enabled\nenabled",
            guest=[answer(r"^systemctl is-enabled pi-forge-agent", "enabled\nenabled\n")],
        )

    def test_an_agent_that_runs_before_it_is_configured_fails(self):
        self.assert_fails(
            "pi-forge-agent.service is 'active' before the agent is configured",
            guest=[answer(r"^systemctl is-active pi-forge-agent\.service$", "active\n")],
        )

    def test_agent_state_in_the_image_fails(self):
        self.assert_fails(
            f"{AGENT_STATE} is there before the agent is configured",
            guest=[answer(f"^test -e {AGENT_STATE}$")],
        )

    def test_an_agent_that_talks_before_it_is_configured_fails(self):
        self.api = {"requests": {"GET /agent/challenge": 1}}
        self.assert_fails("the device API had requests before the agent was configured: {'GET /agent/challenge': 1}")
        self.assertEqual(self.apis[0].approved, [])

    def test_an_enrollment_that_fails_or_is_not_pending_fails(self):
        for stdout, code in (
            ("The server at 10.0.2.2:18067 did not answer: connection refused.\n", 1),
            (f"Key fingerprint: {FINGERPRINT}\nStatus: rejected.\n", 1),
            ("Status: pending.\n", 0),
        ):
            with self.subTest(stdout=stdout):
                self.apis.clear()
                self.assert_fails(
                    "`sudo -n pi-forge-agent enroll http://10.0.2.2:18067` did not enroll a pending key",
                    guest=[answer(r"^sudo -n pi-forge-agent enroll ", stdout, code=code)],
                )
                self.assertEqual(self.apis[0].approved, [])
                self.assertTrue(self.apis[0].stopped)

    def test_an_agent_that_never_reports_fails_within_the_limit(self):
        self.api = {"report": None}
        started = time.monotonic()
        self.assert_fails(
            f"the agent did not report once its key was approved within 0.5 s: key {FINGERPRINT} has not reported"
        )
        self.assertLess(time.monotonic() - started, 15)
        self.assertTrue(self.apis[0].stopped)

    def test_a_report_without_what_the_control_page_needs_fails(self):
        for report, problem in (
            ({**REPORT, "model": "Raspberry Pi 3"}, f"model 'Raspberry Pi 3', the device tree says '{MODEL}'"),
            ({key: value for key, value in REPORT.items() if key != "model"}, "model None"),
            ({**REPORT, "image": {**IDENTITY, "release": "v0.4.0"}}, "image {"),
            ({**REPORT, "links": [{"kind": "wifi", "name": "wlan0", "up": True, "address": "192.0.2.4"}]},
             "no wired link that is up with an address"),
            ({**REPORT, "links": [{"kind": "wired", "name": "eth0", "up": False, "address": None}]},
             "no wired link that is up with an address"),
            ({key: value for key, value in REPORT.items() if key != "agent_version"}, "no agent version"),
        ):
            with self.subTest(problem=problem):
                self.api = {"report": report}
                self.assert_fails(f"the agent's report is wrong: {problem}")

    def test_an_agent_key_that_others_may_read_fails(self):
        self.assert_fails(
            "the agent's state is not root's alone",
            guest=[answer(r"^sudo -n stat -c ", f"{AGENT_STATE} root 700\n{AGENT_STATE}/key.pem root 644\n")],
        )

    def test_an_agent_service_that_is_not_running_once_enrolled_fails(self):
        self.assert_fails(
            "pi-forge-agent.service is not active once the agent is enrolled: {'ActiveState': 'failed'}",
            guest=[answer(r"^systemctl show pi-forge-agent\.service ", "ActiveState=failed\n")],
        )


@unittest.skipUnless(importlib.util.find_spec("cryptography") and importlib.util.find_spec("yaml"),
                     "needs cryptography and PyYAML")
class DeviceApiTest(unittest.TestCase):
    """The device API that the boot test serves to the guest: the server's own."""

    def setUp(self):
        self.api = boot_test.DeviceApi()
        self.addCleanup(self.api.stop)
        sys.path.insert(0, str(ROOT / "netinstall/server"))
        import agents
        self.agents = agents

    def request(self, method, path, body=b"", key=None):
        """A request to the device API as the agent sends it, signed with key."""
        port = self.api.server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        headers = {}
        if key:
            challenge = json.load(urllib.request.urlopen(f"{base}/agent/challenge", timeout=10))["challenge"]
            message = self.agents.signed_message(method, path, body, challenge)
            headers = {
                "X-Pi-Forge-Key": base64.b64encode(key.public_key().public_bytes_raw()).decode(),
                "X-Pi-Forge-Challenge": challenge,
                "X-Pi-Forge-Signature": base64.b64encode(key.sign(message)).decode(),
                "Content-Type": "application/json",
            }
        request = urllib.request.Request(f"{base}{path}", data=body if method == "POST" else None,
                                         headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, answer.read()

    def test_the_guest_finds_it_on_this_machine_through_qemu(self):
        self.assertEqual(self.api.url, f"http://10.0.2.2:{self.api.server.server_address[1]}")
        self.assertEqual(self.api.state(), {"agents": {}, "answers": [], "requests": {}})

    def test_an_approved_key_reports(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        enroll = json.dumps({
            "public_key": base64.b64encode(key.public_key().public_bytes_raw()).decode(),
            "macs": ["b8:27:eb:00:00:01"], "hostname": "imager-firstboot",
        }).encode()
        self.assertEqual(self.request("POST", "/agent/enroll", enroll, key), (200, b'{"status": "pending"}'))
        fingerprint = hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest()
        self.api.approve(fingerprint)
        report = json.dumps(REPORT).encode()
        self.assertEqual(self.request("POST", "/agent/report", report, key)[0], 204)
        agent = self.api.state()["agents"][fingerprint]
        self.assertEqual(agent["report"], REPORT)
        self.assertEqual(agent["hostname"], "imager-firstboot")


@unittest.skipUnless(shutil.which("xz") and shutil.which("ssh-keygen"), "needs xz and ssh-keygen")
class CommandLineTest(FakeMachineCase):
    """The script as the verify action runs it."""

    def run_script(self, *arguments, sudo="on", guest=(), github=False):
        self.scenario["keyscan"]["silent_calls"] = 0
        self.write_scenario(guest, sudo == "on")
        environment = {**os.environ, "TMPDIR": str(self.work)}
        for name in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY"):
            environment.pop(name, None)
        if github:
            environment.update(GITHUB_ACTIONS="true", GITHUB_STEP_SUMMARY=str(self.temp / "summary.md"))
        result = subprocess.run(
            [sys.executable, str(SCRIPT), str(self.image), *arguments, "--passwordless-sudo", sudo],
            capture_output=True, text=True, env=environment, timeout=60,
        )
        self.assert_qemu_stopped()
        self.assertEqual(list(self.work.iterdir()), [], "the work directory is left behind")
        return result

    # The runs that pass are without passwordless sudo: with it, the script
    # serves the real device API, which the fake guest's agent never reports
    # to (BootTest checks the agent with a stand-in for it).
    def test_a_passing_test_reports_how_long_each_phase_took(self):
        result = self.run_script("ao", sudo="off", github=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertRegex(
            result.stdout,
            r"\nBoot test of pi-forge-test\.img\.xz, passwordless sudo off: passed in \d+ s "
            r"\(prepare \d+ s, boot \d+ s, checks \d+ s\)\n"
            r"This was an emulated boot: it shows nothing about real hardware\.\n$",
        )
        self.assertIn("::group::Serial console of the guest\n", result.stdout)
        self.assertRegex(
            (self.temp / "summary.md").read_text(),
            r"^- Boot test of pi-forge-test\.img\.xz, passwordless sudo off: passed in \d+ s \(.*\)\n$",
        )

    def test_a_discarded_boot_is_a_warning_and_counts_in_the_time(self):
        self.scenario["guest_once"] = [NO_LOGIND]
        result = self.run_script("emeet", sudo="off", github=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "::warning title=Boot test::systemd-logind is not on the system bus: "
            "Failed to get credentials: No such device or address. "
            "Discarding this boot and booting the image once more.\n",
            result.stdout,
        )
        self.assertRegex(
            result.stdout,
            r"passwordless sudo off: passed in \d+ s \(discarded boot \d+ s, prepare \d+ s, boot \d+ s, checks \d+ s\)\n",
        )
        discarded = result.stdout.index("::group::Serial console of the discarded boot\n")
        self.assertLess(discarded, result.stdout.index("::group::Serial console of the guest\n"))

    def test_a_failing_test_says_why_and_exits_with_1(self):
        result = self.run_script("emeet", sudo="off", guest=[answer(r"^sudo -n true$")], github=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "FAIL: passwordless sudo is off, but `sudo -n true` worked without a password\n")
        self.assertIn(
            "::error title=Boot test of pi-forge-test.img.xz, passwordless sudo off::"
            "passwordless sudo is off, but `sudo -n true` worked without a password\n",
            result.stdout,
        )
        self.assertRegex(
            (self.temp / "summary.md").read_text(),
            r"^- Boot test of pi-forge-test\.img\.xz, passwordless sudo off: \*\*failed\*\* after \d+ s\n$",
        )

    @unittest.skipUnless(importlib.util.find_spec("cryptography") and importlib.util.find_spec("yaml"),
                         "needs cryptography and PyYAML")
    def test_with_passwordless_sudo_the_guest_enrolls_with_the_device_api_on_this_machine(self):
        # The real device API, on a port of its own: the guest is told its
        # address in QEMU's user network. This guest's agent fails to enroll.
        result = self.run_script("ao", guest=[answer(
            r"^sudo -n pi-forge-agent enroll http://10\.0\.2\.2:[0-9]+$",
            "The server at 10.0.2.2 did not answer: connection refused.\n", code=1,
        )])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertRegex(
            result.stderr,
            r"^FAIL: `sudo -n pi-forge-agent enroll http://10\.0\.2\.2:[0-9]+` did not enroll a pending key",
        )
        self.assertIn("ok: pi-forge-agent is off after the first boot", result.stdout)

    def test_the_whole_test_has_a_time_limit(self):
        # A command that hangs longer than the limit of the whole test.
        started = time.monotonic()
        result = self.run_script("emeet", "--timeout", "2", guest=[answer(r"^id -un$", seconds=30)])
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "FAIL: the boot test did not finish within its time limit\n")

    def test_the_daemon_must_be_of_the_pinned_commit(self):
        result = self.run_script("ao", guest=[answer(r"daemon/ao version$", "0.16.1 commit 000000000000 built\n")])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"FAIL: the daemon is not of AO_REVISION {REVISION}", result.stderr)

    def test_the_arguments_are_checked(self):
        for arguments in (["base"], ["ao", "--passwordless-sudo", "maybe"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_script(*arguments).returncode, 2)

    def test_the_interfaces_need_passwordless_sudo(self):
        result = self.run_script("ao", "--interfaces", sudo="off")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--interfaces needs --passwordless-sudo on: raspi-config runs as root", result.stderr)
        self.assertFalse((self.state / "qemu-arguments").exists())

    def test_a_missing_image_fails(self):
        self.image.unlink()
        result = self.run_script("emeet")
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAIL: cannot decompress", result.stderr)


class VerifyActionTest(unittest.TestCase):
    """os/raspios/actions/verify: the checks of the image, then the boots."""

    @classmethod
    def setUpClass(cls):
        cls.steps = steps(action("raspios", "verify"))

    def test_the_image_boots_for_each_sudo_choice_and_with_every_interface_after_its_contents_are_checked(self):
        self.assertEqual(
            [step.name for step in self.steps],
            [
                "Verify the image",
                "Install QEMU and mtools",
                "Boot the image with passwordless sudo",
                "Boot the image without passwordless sudo",
                "Boot the image with every interface and the USB gadget",
            ],
        )
        for step, options in zip(self.steps[2:], ("on", "off", "on --interfaces")):
            self.assertEqual(
                step.script, f'python3 os/raspios/boot-test.py "$IMAGE" "$VARIANT" --passwordless-sudo {options}\n'
            )

    def test_the_boots_need_no_root(self):
        install = self.steps[1].script
        self.assertIn(
            "sudo apt-get install -y -q --no-install-recommends qemu-system-arm mtools python3-cryptography python3-yaml\n",
            install,
        )
        for step in self.steps[2:]:
            self.assertNotIn("sudo ", step.script.replace("--passwordless-sudo", ""))

    def test_every_boot_test_fits_the_time_limit_of_the_job(self):
        # Each boot test ends within its own limit, so the job's is never what ends it.
        (minutes,) = re.findall(r"timeout-minutes: (\d+)", job_block(BUILD_OS, "verify"))
        totals = [boot_test.INTERFACES_TOTAL if "--interfaces" in step.script else boot_test.Limits.total
                  for step in self.steps[2:]]
        self.assertLess(sum(totals) / 60 + 5, int(minutes))

    def test_a_discarded_boot_and_the_one_after_it_fit_the_whole_test(self):
        limits = boot_test.Limits()
        self.assertLess(2 * limits.boot, limits.total)
        # The interfaces case boots twice in each try.
        self.assertLess(3 * limits.boot, boot_test.INTERFACES_TOTAL)

    def test_no_step_may_take_longer_than_the_whole_test(self):
        limits = boot_test.Limits()
        for name in ("tool", "decompress", "boot", "command", "login", "first_boot", "service", "agent"):
            self.assertLess(getattr(limits, name), limits.total, name)


if __name__ == "__main__":
    unittest.main()
