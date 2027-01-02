#!/usr/bin/env python3
"""Boot a built Raspberry Pi OS image in QEMU and check its first boot.

    boot-test.py IMAGE.img.xz ao|emeet --passwordless-sudo on|off [--interfaces]
                 [--timeout SECONDS] [--ssh-port PORT]

The image boots as Raspberry Pi Imager leaves it on a card: with a user-data
and a network-config on the boot partition that name a user, an SSH public
key, a hostname and the passwordless sudo choice. The key pair is made here,
for this one boot. After the first boot the script logs in over SSH with
that key and checks, as the login user and without root:

  - the login itself and the hostname;
  - `sudo -n`, which must work or ask for a password as the choice says;
  - the SSH host keys: none in the image, and those sshd presents are the
    ones the first boot wrote;
  - ao: ao.service is active and runs the daemon of the pinned NNTin/ao
    commit (shared/pins.json), which the release names in AO_REVISION;
  - emeet: emeet-pixyd runs under the user manager of the pixy account and
    answers on its port. No camera is attached;
  - with passwordless sudo, pi-forge-agent (pi-forge#89): it is off after
    the first boot, with no state, and has sent nothing; enabled with `sudo
    pi-forge-agent enroll`, it reports to the network install server's
    device API with fakes behind it (netinstall/server/fake_device_api.py),
    which this script serves on this machine, once its key is approved.

With --interfaces (and passwordless sudo, for raspi-config) the user-data
also has Imager's rpi: section with every interface, serial "Console &
Hardware" and the USB gadget (pi-forge#114). cc_raspberry_pi applies it
through raspi-config and rpi-usb-gadget on the first boot, then restarts the
Pi for the firmware to apply config.txt. Here the restart ends QEMU, and the
test boots the card again with its new cmdline.txt, as the firmware would.
Before the first boot the image's config.txt must set none of it; after the
second the test checks, with raspi-config and in the files, what
cc_raspberry_pi changed: dtparam=i2c_arm=on, dtparam=spi=on, the w1-gpio
overlay, enable_uart=1, the serial console in cmdline.txt, and the USB
gadget's state (rpi-usb-gadget status, its module list, its overlay and its
units). It doesn't check that the emulated board has those buses: this
script passes the device tree as it is, without the overlays config.txt
names, and the Pi 3 Model B that QEMU emulates has no USB device controller
(rpi-usb-gadget is forced on for any board, as cc_raspberry_pi calls it).

The machine is QEMU's raspi3b, a Raspberry Pi 3 Model B. QEMU emulates no
Raspberry Pi firmware, so this script does the firmware's part: it reads the
kernel, the device tree, the initramfs and cmdline.txt from the boot
partition and passes them to QEMU. Kernel, modules, initramfs and user space
are those of the image. To cmdline.txt it adds the serial console of a Pi 3,
which is the log of the test, and what keeps the watchdog off, which QEMU
does not emulate (kernel_command_line). This is an emulated boot: it says
nothing about real hardware, and nothing about a Pi 4, which the QEMU of the
runners lacks. QEMU's user network gives the guest this machine as 10.0.2.2,
where the guest finds the device API.

Every step has a time limit, and so has the whole test (--timeout): a boot
that hangs fails the test. It needs qemu-system-aarch64, mtools, debugfs,
xz and the OpenSSH client, and no root; the agent's check needs the Python
packages of the device API, cryptography and PyYAML.
"""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time

SHARED = Path(__file__).resolve().parent.parent.parent / "shared"
NETINSTALL_SERVER = SHARED.parent / "netinstall/server"
SERVICES = json.loads((SHARED / "services.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(SHARED))
import imager_cloudinit  # noqa: E402
import pins  # noqa: E402

# What the firmware of a Pi 3 Model B loads from the boot partition of a
# 64-bit image: config.txt has arm_64bit=1 and auto_initramfs=1.
KERNEL = "kernel8.img"
DEVICE_TREE = "bcm2710-rpi-3-b.dtb"
INITRAMFS = "initramfs8"

LOGIN_USER = "imager-test"
HOSTNAME = "imager-firstboot"

# The interfaces case (--interfaces). What cc_raspberry_pi writes to
# config.txt through raspi-config for I2C, SPI, 1-Wire and the UART of the
# serial port ("Console & Hardware" turns on both).
INTERFACE_LINES = ("dtparam=i2c_arm=on", "dtparam=spi=on", "dtoverlay=w1-gpio", "enable_uart=1")
# raspi-config's view of the same, and of the serial console: 0 is on.
RASPI_CONFIG_STATES = {
    "get_i2c": "I2C", "get_spi": "SPI", "get_onewire": "1-Wire", "get_serial_cons": "the serial console",
    "get_serial_hw": "the UART",
}
# What raspi-config puts on cmdline.txt for the serial console.
SERIAL_CONSOLE = "console=serial0,115200"
# The config.txt filters whose lines the firmware of the emulated board, a
# Pi 3 Model B, applies; a line before any filter applies to every board.
# The image's config.txt has lines for others, such as a host mode for the
# USB of a Compute Module 5 under [cm5].
BOARD_FILTERS = ("[all]", "[pi3]")
# The USB controller's overlay: a line of it that applies to the board
# before the first boot would hide rpi-usb-gadget's.
DWC2_OVERLAY = "dtoverlay=dwc2"
# What `rpi-usb-gadget on` appends to config.txt, in 1.0.6 (the trixie
# package) as in 1.1.0.
GADGET_OVERLAY = "dtoverlay=dwc2,dr_mode=peripheral"
# Its module list, which `rpi-usb-gadget status` reads, with its module:
# g_ether up to 1.0.6, libcomposite (a configfs gadget) from 1.1.0.
GADGET_MODULES = "/etc/modules-load.d/usb-gadget.conf"
GADGET_KERNEL_MODULES = ("g_ether", "libcomposite")
# Its units: the ICS watcher in every version, the gadget's own from 1.1.0.
GADGET_UNITS = "rpi-usb-gadget*.service"
GADGET_ICS_UNIT = "rpi-usb-gadget-ics.service"
# What the kernel prints when the guest restarts, even with `quiet`.
RESTART_LINE = "reboot: Restarting system"
# The serial consoles of a test, and what each is called when its boot is
# discarded (EmulationFault).
CONSOLE = "console.log"
RESTARTED_CONSOLE = "console-restarted.log"
DISCARDED_CONSOLES = {CONSOLE: "console-discarded.log", RESTARTED_CONSOLE: "console-restarted-discarded.log"}

SECTOR = 512
FAT_TYPES = {0x0B, 0x0C, 0x0E}
LINUX_TYPE = 0x83


class Failure(Exception):
    """A check that failed or a step that ran out of time."""


class NotYet(Failure):
    """What wait_until waits for is not there yet; the message says why."""


class EmulationFault(Failure):
    """The emulated boot went wrong in a way the test knows of emulation.

    The image then boots once more from a fresh copy; a fault in that boot
    too is a failure like any other.
    """


class Stopped(Exception):
    """The whole test ran out of time or was told to end.

    Not a Failure: nothing that waits for a check to pass may wait on.
    """


@dataclass(frozen=True)
class Limits:
    """The time limits, in seconds."""

    # The whole test, a discarded boot and the one after it included. The
    # slowest boots measured take 564 s until sshd answers, and two of them
    # with their checks about 22 minutes; two boots that each take all of
    # `boot` fit as well.
    total: float = 40 * 60
    tool: float = 60             # one call of mtools, debugfs or ssh-keygen
    decompress: float = 5 * 60   # xz
    boot: float = 18 * 60        # from the start of QEMU until sshd answers
    command: float = 2 * 60      # one command over SSH
    login: float = 3 * 60        # the first login, once sshd answers
    first_boot: float = 10 * 60  # cloud-init and systemd finishing the boot
    service: float = 3 * 60      # a service of a user manager coming up
    # The agent's first report once its key is approved: it asks again
    # after a minute while its key is pending.
    agent: float = 4 * 60
    poll: float = 5              # between two tries of something awaited
    stop: float = 15             # QEMU ending after SIGTERM
    # The interfaces case: the restart cc_raspberry_pi asks for, once
    # cloud-init says it has finished.
    restart: float = 2 * 60


# The whole test of the interfaces case, which boots the image twice: until
# cc_raspberry_pi restarts it, and again. Three boots that each take all of
# `boot` fit: the two of a try that is discarded, and the first of the next.
INTERFACES_TOTAL = 60 * 60


def say(message):
    print(message, flush=True)


def run(command, *, what, timeout, check=True, env=None):
    """Run a local command within its time limit; it reads no input."""
    try:
        result = subprocess.run(
            [str(word) for word in command], capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=timeout, env=env,
        )
    except FileNotFoundError:
        raise Failure(f"{command[0]} is not installed") from None
    except subprocess.TimeoutExpired:
        raise Failure(f"{what} did not finish within {timeout:g} s") from None
    if check and result.returncode:
        raise Failure(f"{what} failed with exit code {result.returncode}: {output_of(result)}")
    return result


def output_of(result):
    return (result.stdout + result.stderr).strip() or "(no output)"


def wait_until(probe, *, what, timeout, poll, alive=None):
    """Call probe() until it returns something true, and return that.

    probe() raises NotYet to say why it is not there yet; the last reason is
    in the failure when the time is up. Any other failure ends the wait, and
    so does what alive() raises, which runs before every try.
    """
    deadline = time.monotonic() + timeout
    while True:
        if alive:
            alive()
        try:
            found = probe()
            reason = "not yet"
        except NotYet as wait:
            found, reason = None, str(wait)
        if found:
            return found
        if time.monotonic() + poll > deadline:
            raise Failure(f"{what} within {timeout:g} s: {reason}")
        time.sleep(poll)


def find_tool(name):
    """The path of a program. debugfs is not in the PATH of every user."""
    return shutil.which(name, path=f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin")


def require_tools():
    """Fail now, not after the boot, if a program the test runs is missing."""
    tools = ("xz", "mtype", "mcopy", "debugfs", "ssh-keygen", "qemu-system-aarch64", "ssh-keyscan", "ssh")
    missing = [tool for tool in tools if not find_tool(tool)]
    if missing:
        raise Failure(f"not installed: {', '.join(missing)}")


# ------------------------------------------------------------- the seed

def seed(public_key, passwordless_sudo, interfaces=False):
    """The user-data and network-config Imager writes for the test's settings.

    shared/imager_cloudinit.py renders them, as for a network install: a
    hostname, a user without a password, SSH with that one public key, the
    passwordless sudo choice, and a Wi-Fi network. The network does not
    exist; the guest's Ethernet is eth0. With interfaces, the rpi: section
    turns on every interface, serial "Console & Hardware" and the USB gadget.
    """
    rpi = dict(i2c=True, spi=True, onewire=True, serial="console_and_hardware", usb_gadget=True) if interfaces else {}
    settings = imager_cloudinit.Settings(
        hostname=HOSTNAME, user=LOGIN_USER, ssh_enabled=True, ssh_keys=(public_key,),
        passwordless_sudo=passwordless_sudo,
        wifi_ssid="Example SSID", wifi_password="example-passphrase-not-real", wifi_country="DE",
        **rpi,
    )
    return imager_cloudinit.files(settings, imager_cloudinit.RASPBERRY_PI_OS)


# ------------------------------------------------------------ the image

@dataclass(frozen=True)
class Partition:
    type: int
    start: int  # bytes
    size: int   # bytes


def partitions(image):
    """The primary partitions of a disk image with an MBR partition table."""
    with open(image, "rb") as disk:
        sector = disk.read(SECTOR)
    if len(sector) < SECTOR or sector[510:512] != b"\x55\xaa":
        raise Failure(f"{image} has no MBR partition table")
    found = []
    for index in range(4):
        kind, start, size = struct.unpack_from("<4xB3xII", sector, 446 + 16 * index)
        if kind:
            found.append(Partition(kind, start * SECTOR, size * SECTOR))
    return found


def power_of_two(size):
    """The smallest power of two that is not below size."""
    return 1 << max(size - 1, 0).bit_length()


class Image:
    """A decompressed image: its boot partition (FAT) and its root (ext4)."""

    def __init__(self, path, limits):
        self.path = Path(path)
        self.limits = limits
        found = partitions(self.path)
        if len(found) != 2 or found[0].type not in FAT_TYPES or found[1].type != LINUX_TYPE:
            raise Failure(f"expected a FAT boot partition and a Linux root partition, found: {found}")
        self.boot, self.root = found

    def mtools(self, tool, *arguments, what):
        # Without the check, mtools rejects a partition whose size is not a
        # whole number of the cylinders it assumes.
        return run(
            [tool, "-i", f"{self.path}@@{self.boot.start}", *arguments], what=what,
            timeout=self.limits.tool, env={**os.environ, "MTOOLS_SKIP_CHECK": "1"},
        )

    def read_text(self, name):
        """A text file of the boot partition."""
        return self.mtools("mtype", f"::{name}", what=f"reading {name} from the boot partition").stdout

    def extract(self, name, directory):
        """Copy a file of the boot partition to the directory."""
        target = Path(directory) / name
        self.mtools("mcopy", "-n", f"::{name}", target, what=f"copying {name} from the boot partition")
        return target

    def write(self, source, name):
        """Write a file to the boot partition, replacing the one that is there."""
        self.mtools("mcopy", "-o", source, f"::{name}", what=f"writing {name} to the boot partition")

    def root_names(self, directory):
        """The names in a directory of the root file system."""
        listing = run(
            [find_tool("debugfs"), "-R", f"ls -p {directory}", f"{self.path}?offset={self.root.start}"],
            what=f"listing {directory} of the root file system", timeout=self.limits.tool,
        ).stdout
        # One entry per line: /inode/mode/uid/gid/name/size/
        return [fields[5] for fields in (line.split("/") for line in listing.splitlines()) if len(fields) >= 7]

    def grow_to_power_of_two(self):
        """Extend the image, as raspi3b requires of an SD card; return the size."""
        size = power_of_two(self.path.stat().st_size)
        os.truncate(self.path, size)  # sparse: no data is written
        return size


def shipped_host_keys(image):
    """The SSH host keys in the image; an image must not have any."""
    names = image.root_names("/etc/ssh")
    if "sshd_config" not in names:
        raise Failure(f"cannot read /etc/ssh of the image: no sshd_config among {names}")
    return sorted(name for name in names if name.startswith("ssh_host_"))


# ----------------------------------------------------------------- QEMU

def uses_initramfs(config_txt):
    """Whether config.txt tells the firmware to load the initramfs."""
    return any(line.replace(" ", "") == "auto_initramfs=1" for line in config_txt.splitlines())


def config_lines(config_txt):
    """The settings of config.txt that the firmware of the emulated board
    applies: its lines without comments and blanks, before any filter or
    under [all] or [pi3]. Those under another filter, such as [cm5], are
    for other boards."""
    lines = []
    applies = True
    for line in (line.strip() for line in config_txt.splitlines()):
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            applies = line.lower() in BOARD_FILTERS
        elif applies:
            lines.append(line)
    return lines


def rpi_section_lines(config_txt):
    """The lines of config.txt for the board that the test's rpi: section
    makes cc_raspberry_pi write: the interfaces', and any overlay of the USB
    controller, whose mode rpi-usb-gadget sets."""
    return [line for line in config_lines(config_txt)
            if line in INTERFACE_LINES or line.split(",")[0] == DWC2_OVERLAY]


# What the test adds to cmdline.txt.
EXTRA_PARAMETERS = (
    # The firmware adds this when it enables the mini UART (enable_uart=1).
    "8250.nr_uarts=1",
    # QEMU has no watchdog timer: it resets the machine the moment the
    # watchdog is started. The initramfs starts it to disarm it, and systemd
    # to use it, so both are told to leave it alone. The image's own switch
    # (raspberrypi-sys-mods, rpi_wd) and systemd's.
    "watchdog_disarm=0",
    "systemd.watchdog_sec=off",
)


def kernel_command_line(cmdline_txt):
    """cmdline.txt as the kernel gets it.

    The firmware replaces serial0 by the name of the first UART: on a Pi 3
    the mini UART, ttyS0, because the PL011 serves Bluetooth. The test has
    no display, so the serial console also goes last, which makes it
    /dev/console: the log then has the messages of the initramfs and of
    systemd beside those of the kernel.
    """
    words = cmdline_txt.split()
    if not any(word.startswith("root=") for word in words):
        raise Failure(f"cmdline.txt names no root file system: {cmdline_txt.strip()!r}")
    serial = [word.replace("serial0", "ttyS0", 1) for word in words if word.startswith("console=serial0")]
    if not serial:
        raise Failure(f"cmdline.txt has no console=serial0: {cmdline_txt.strip()!r}")
    others = [word for word in words if not word.startswith("console=serial0")]
    return " ".join([*others, *serial, *EXTRA_PARAMETERS])


def qemu_command(image, *, kernel, device_tree, initramfs, command_line, console, ssh_port):
    """The command that boots the image on an emulated Pi 3 Model B."""
    command = [
        "qemu-system-aarch64",
        "-machine", "raspi3b",
        "-kernel", kernel,
        "-dtb", device_tree,
        "-append", command_line,
        "-drive", f"file={image},if=sd,format=raw",
        # The board has no network device of its own in QEMU: a USB one,
        # as the Ethernet of a Pi 3 is, and eth0 in the guest. Only its SSH
        # port is reachable, and only from this machine.
        "-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
        "-device", "usb-net,netdev=net0",
        "-display", "none",
        "-monitor", "none",
        # The serial ports of the board: the PL011, which the device tree
        # gives to Bluetooth, and the mini UART, the console.
        "-serial", "null",
        "-serial", f"file:{console}",
        # A guest that restarts or powers off ends QEMU.
        "-no-reboot",
    ]
    if initramfs:
        command += ["-initrd", initramfs]
    return [str(word) for word in command]


@dataclass(frozen=True)
class Firmware:
    """The firmware's part, which the test does: what it loads from the
    boot partition and passes to QEMU, for one boot or, when the guest
    restarts, another."""

    image: Path
    kernel: Path
    device_tree: Path
    initramfs: Path
    ssh_port: int

    def command(self, cmdline_txt, console):
        """The QEMU command of a boot with this cmdline.txt, its serial console in the file console."""
        return qemu_command(
            self.image, kernel=self.kernel, device_tree=self.device_tree, initramfs=self.initramfs,
            command_line=kernel_command_line(cmdline_txt), console=console, ssh_port=self.ssh_port,
        )


class Machine:
    """A running QEMU; its output is in the log file."""

    def __init__(self, command, log, limits):
        self.limits = limits
        self.log = Path(log)
        with self.log.open("wb") as output:
            try:
                self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=output)
            except FileNotFoundError:
                raise Failure(f"{command[0]} is not installed") from None

    def require_running(self):
        code = self.process.poll()
        if code is not None:
            output = self.log.read_text(encoding="utf-8", errors="replace").strip() or "(no output)"
            raise Failure(f"QEMU ended with exit code {code} while the guest was needed: {output}")

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=self.limits.stop)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


# ------------------------------------------------------------ the guest

class Guest:
    """The booted image, reached over SSH as the login user."""

    def __init__(self, *, port, key, known_hosts, limits, user=LOGIN_USER):
        self.user = user
        self.port = port
        self.key = Path(key)
        self.known_hosts = Path(known_hosts)
        self.limits = limits

    def scan_host_keys(self):
        """The host keys sshd presents, as (type, key) pairs.

        They are saved as the known hosts: every later connection must meet
        one of them.
        """
        try:
            result = run(
                ["ssh-keyscan", "-T", "10", "-p", self.port, "127.0.0.1"],
                what="scanning the SSH host keys", timeout=self.limits.tool, check=False,
            )
        except Failure as failure:
            raise NotYet(str(failure)) from None
        lines = [line for line in result.stdout.splitlines() if line and not line.startswith("#")]
        if not lines:
            raise NotYet(f"ssh-keyscan found no host key: {output_of(result)}")
        self.known_hosts.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        return {tuple(line.split()[1:3]) for line in lines}

    def ssh(self, command, *, timeout=None):
        """Run a command in the guest; the result is that of ssh.

        -n: the command reads no input. BatchMode: ssh never asks. With
        ConnectTimeout and ServerAlive*, ssh gives up on a guest that does
        not answer for a minute, and says so; an emulated guest under load
        can be silent for many seconds. The time limit ends the call in any
        case (pi-forge#31).
        """
        timeout = self.limits.command if timeout is None else timeout
        return run(
            [
                "ssh", "-n", "-F", "none", "-i", self.key, "-p", self.port,
                "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={self.known_hosts}",
                "-o", "GlobalKnownHostsFile=/dev/null",
                "-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
                f"{self.user}@127.0.0.1", command,
            ],
            what=f"`{command}` in the guest", timeout=timeout, check=False,
        )

    def run(self, command, *, timeout=None):
        """Run a command in the guest; it may fail, the connection may not."""
        result = self.ssh(command, timeout=timeout)
        if result.returncode == 255:
            raise Failure(f"no SSH connection for `{command}`: {output_of(result)}")
        return result

    def output(self, command, *, timeout=None):
        """What a command prints in the guest; it must succeed."""
        result = self.run(command, timeout=timeout)
        if result.returncode:
            raise Failure(f"`{command}` failed in the guest with exit code {result.returncode}: {output_of(result)}")
        return result.stdout.strip()


def wait_for_sshd(machine, guest):
    """Wait until sshd answers; return the host keys it presents."""
    return wait_until(
        guest.scan_host_keys, what="sshd did not answer", timeout=guest.limits.boot, poll=guest.limits.poll,
        alive=machine.require_running,
    )


# ----------------------------------------------------------- the checks

def check_login(guest):
    """Log in with the key. sshd answers while the first boot still runs."""

    def login():
        result = guest.ssh("id -un")
        # 255 is a failure of ssh itself. A refused key is final; a guest
        # too busy to complete the login may do so at the next try.
        if result.returncode == 255 and "Permission denied" not in result.stderr:
            raise NotYet(f"ssh exited with 255: {output_of(result)}")
        return result

    result = wait_until(
        login, what=f"no SSH login as {guest.user}", timeout=guest.limits.login, poll=guest.limits.poll
    )
    if result.returncode:
        raise Failure(
            f"the SSH login as {guest.user} with the key failed with exit code {result.returncode}: "
            f"{output_of(result)}"
        )
    if result.stdout.strip() != guest.user:
        raise Failure(f"logged in as {result.stdout.strip()!r}, not as {guest.user}")
    say(f"ok: SSH login as {guest.user} with the key")


def require_logind(guest):
    """systemd-logind must be on the system bus, or the boot is of no use.

    In 3 of 16 emulated boots it never got there: it takes most of a minute
    to start, is `active` after that, and has no connection to the bus. Every login then waits 25 s for it, and the user manager of a
    lingering account fails, emeet-pixyd with it. Restarting logind in such
    a guest repairs both, so the files of the image are not the cause; why
    logind and dbus-daemon miss each other is not known, and neither is
    whether a Pi can be slow enough for it.
    """
    result = guest.run("busctl --system --no-pager status org.freedesktop.login1")
    if result.returncode:
        raise EmulationFault(f"systemd-logind is not on the system bus: {output_of(result)}")
    say("ok: systemd-logind is on the system bus")


def wait_for_first_boot(guest):
    """Wait until cloud-init and systemd have finished the first boot."""
    limit = guest.limits.first_boot
    result = guest.run(f"timeout {limit:g} cloud-init status --wait --long", timeout=limit + guest.limits.command)
    # While it waits, cloud-init prints dots in front of the status. It
    # exits with 2 when it is done but has warnings, such as the one for a
    # module that the cloud.cfg of Raspberry Pi OS names and does not ship.
    status = re.search(r"^\.*status: (\w+)$", result.stdout, re.M)
    done = status and status[1] == "done" and re.search(r"^errors: \[\]$", result.stdout, re.M)
    if result.returncode not in (0, 2) or not done:
        raise Failure(f"cloud-init did not finish the first boot without errors: {output_of(result)}")
    say("ok: cloud-init is done and reports no errors")
    if result.returncode == 2:
        say(result.stdout[result.stdout.find("recoverable_errors:"):].rstrip())

    # Not before every job of the boot has run: a unit that is not active
    # then will not become so. `degraded` is not a failure of the image:
    # units of hardware QEMU lacks may fail.
    result = guest.run(f"timeout {limit:g} systemctl is-system-running --wait", timeout=limit + guest.limits.command)
    state = result.stdout.strip()
    if state not in ("running", "degraded"):
        raise Failure(f"the boot did not finish within {limit:g} s: the system is {state or output_of(result)}")
    say(f"ok: the boot finished, the system is {state}")
    if state == "degraded":
        say(guest.run("systemctl --failed --no-legend --plain").stdout.rstrip())


def check_hostname(guest):
    for command in ("hostname", "cat /etc/hostname"):
        name = guest.output(command)
        if name != HOSTNAME:
            raise Failure(f"`{command}` says {name!r}, the user-data sets {HOSTNAME}")
    say(f"ok: the hostname is {HOSTNAME}")


def check_sudo(guest, passwordless):
    result = guest.run("sudo -n true")
    if passwordless:
        if result.returncode:
            raise Failure(f"passwordless sudo is on, but `sudo -n true` failed: {output_of(result)}")
        uid = guest.output("sudo -n id -u")
        if uid != "0":
            raise Failure(f"`sudo -n id -u` says {uid!r}, not 0")
        say("ok: passwordless sudo is on, and `sudo -n` runs as root")
        return
    if result.returncode == 0:
        raise Failure("passwordless sudo is off, but `sudo -n true` worked without a password")
    if "a password is required" not in result.stderr:
        raise Failure(f"`sudo -n true` did not fail for want of a password: {output_of(result)}")
    # Imager keeps the user in the sudo group: sudo asks for the password.
    groups = guest.output("id -nG").split()
    if "sudo" not in groups:
        raise Failure(f"{guest.user} is not in the sudo group: {groups}")
    say("ok: passwordless sudo is off: `sudo -n` wants a password, and the user is in the sudo group")


def check_host_keys(guest, presented):
    """The keys sshd presents are those the first boot wrote to /etc/ssh.

    The image had none (shipped_host_keys), so the first boot made them.
    """
    written = {
        tuple(line.split()[:2]) for line in guest.output("cat /etc/ssh/ssh_host_*_key.pub").splitlines() if line
    }
    if not presented or not presented <= written:
        raise Failure(f"sshd presents host keys that are not in /etc/ssh: {sorted(presented - written)}")
    types = ", ".join(sorted(kind for kind, _ in presented))
    say(f"ok: the first boot generated the SSH host keys that sshd presents ({types})")


def unit_properties(guest, unit, *names):
    arguments = " ".join(f"-p {name}" for name in names)
    lines = guest.output(f"systemctl show {unit} {arguments}").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def check_ao(guest, revision):
    """ao.service is active and runs the daemon of the NNTin/ao commit."""
    service = SERVICES["ao"]
    daemon = service["exec_start"].split()[0]
    unit = unit_properties(guest, "ao.service", "ActiveState", "SubState", "MainPID", "NRestarts")
    if (unit.get("ActiveState"), unit.get("SubState")) != ("active", "running") or unit.get("NRestarts") != "0":
        status = guest.run("systemctl status ao.service --no-pager --lines=30")
        raise Failure(f"ao.service is not active and running without a restart: {unit}\n{output_of(status)}")
    process = guest.output(f"ps -o user= -o args= -p {unit['MainPID']}").split(None, 1)
    if process != [service["user"], service["exec_start"]]:
        raise Failure(f"ao.service runs {process}, not `{service['exec_start']}` as {service['user']}")
    say(f"ok: ao.service is active and runs `{service['exec_start']}` as {service['user']}")

    recorded = guest.output("cat /opt/ao-host/REVISION")
    if recorded != revision:
        raise Failure(f"/opt/ao-host/REVISION is {recorded}, AO_REVISION is {revision}")
    # Such as: 0.16.1 commit 1746bc5f95e1 built 2026-12-23T00:15:03Z
    version = guest.output(f"{daemon} version")
    commit = re.search(r"\bcommit ([0-9a-f]{7,40})\b", version)
    if not commit or not revision.startswith(commit[1]):
        raise Failure(f"the daemon is not of AO_REVISION {revision}: `{daemon} version` says {version!r}")
    say(f"ok: the daemon is of AO_REVISION {revision}: {version}")


# Prints the status and the body of the answer, whatever the status.
HTTP_GET = """\
import sys, urllib.error, urllib.request
try:
    answer = urllib.request.urlopen(sys.argv[1], timeout=10)
except urllib.error.HTTPError as error:
    answer = error
print(answer.status)
print(answer.read(4096).decode(errors="replace"))
"""


def check_emeet(guest):
    """emeet-pixyd runs under the user manager of the pixy account.

    No camera is attached: this checks that the service started and answers,
    not what it does with a camera.
    """
    service = SERVICES["emeet-pixyd"]
    account = service["user"]
    uid = guest.output(f"id -u {account}")
    manager = f"user@{uid}.service"
    cgroup = f"0::/user.slice/user-{uid}.slice/{manager}/app.slice/emeet-pixyd.service"
    url = f"http://{service['listen_address']}:{service['port']}/api/stream"

    def started():
        if unit_properties(guest, manager, "ActiveState").get("ActiveState") == "failed":
            raise Failure(f"{manager}, the user manager of {account}, failed")
        listed = guest.run("ps -C emeet-pixyd -o user= -o pid=").stdout
        processes = [line.split() for line in listed.splitlines()]
        if len(processes) != 1 or processes[0][0] != account:
            raise NotYet(f"expected one emeet-pixyd process, of {account}, found: {processes}")
        found = guest.run(f"cat /proc/{processes[0][1]}/cgroup")
        if found.stdout.strip() != cgroup:
            raise NotYet(f"emeet-pixyd runs in {output_of(found)}, not in {cgroup}")
        answer = guest.run(f"python3 -c {shlex.quote(HTTP_GET)} {url}")
        if not answer.stdout.startswith("503\n") or "no camera device" not in answer.stdout:
            raise NotYet(f"{url} does not answer 503 and `no camera device`: {output_of(answer)!r}")
        return True

    # The user manager of a lingering account starts beside the boot.
    try:
        wait_until(started, what="emeet-pixyd did not start", timeout=guest.limits.service, poll=guest.limits.poll)
    except Failure as failure:
        # The login user is in the adm group: the status has the journal.
        status = guest.run(f"systemctl status {manager} --no-pager --full --lines=40")
        raise Failure(f"{failure}\n{output_of(status)}") from None
    say(f"ok: one emeet-pixyd runs, as {account}, in emeet-pixyd.service of the user manager of {account}")
    say(f"ok: it answers on {url}: 503, no camera device")


# The guest's address of this machine in QEMU's user network.
HOST_IN_GUEST = "10.0.2.2"
AGENT_STATE = "/var/lib/pi-forge-agent"


class DeviceApi:
    """The network install server's device API with fakes behind it, served
    in a thread of this process on this machine's loopback."""

    def __init__(self):
        if str(NETINSTALL_SERVER) not in sys.path:
            sys.path.insert(0, str(NETINSTALL_SERVER))
        try:
            import fake_device_api
        except ImportError as error:
            raise Failure(f"the device API cannot start: {error} (it needs cryptography and PyYAML)") from None
        self.server = fake_device_api.start("127.0.0.1", 0)
        self.url = f"http://{HOST_IN_GUEST}:{self.server.server_address[1]}"

    def state(self):
        return self.server.fake.state()

    def approve(self, fingerprint):
        self.server.fake.control("/fake/approve", {"fingerprint": fingerprint, "decision": "approved"})

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def check_agent(guest, api):
    """pi-forge-agent is off after the first boot; enabled by hand, it reports.

    Disabled until configured: its path unit is enabled, its service is
    started by that alone, and has not run. `sudo pi-forge-agent enroll`
    enables it and prints the key's fingerprint, which the control page
    approves; then it reports this Pi to the device API.
    """
    units = guest.run("systemctl is-enabled pi-forge-agent.path pi-forge-agent.service")
    if units.stdout.split() != ["enabled", "static"]:
        raise Failure("pi-forge-agent.path must be enabled and pi-forge-agent.service only started by it "
                      f"(static): {output_of(units)}")
    active = guest.run("systemctl is-active pi-forge-agent.service").stdout.strip()
    if active != "inactive":
        raise Failure(f"pi-forge-agent.service is {active!r} before the agent is configured")
    if guest.run(f"test -e {AGENT_STATE}").returncode == 0:
        raise Failure(f"{AGENT_STATE} is there before the agent is configured")
    requests = api.state()["requests"]
    if requests:
        raise Failure(f"the device API had requests before the agent was configured: {requests}")
    say("ok: pi-forge-agent is off after the first boot: its path unit waits, its service has not run, "
        "it has no state and has sent nothing")

    command = f"sudo -n pi-forge-agent enroll {api.url}"
    enrolled = guest.run(command)
    found = re.search(r"^Key fingerprint: ([0-9a-f]{64})$", enrolled.stdout, re.MULTILINE)
    if enrolled.returncode or not found or "Status: pending." not in enrolled.stdout:
        raise Failure(f"`{command}` did not enroll a pending key: {output_of(enrolled)}")
    fingerprint = found[1]
    say(f"ok: `{command}` enrolled key {fingerprint}, pending")
    api.approve(fingerprint)

    def reported():
        agent = api.state()["agents"].get(fingerprint)
        if not agent or agent.get("report") is None:
            raise NotYet(f"key {fingerprint} has not reported")
        return agent

    agent = wait_until(reported, what="the agent did not report once its key was approved",
                       timeout=guest.limits.agent, poll=guest.limits.poll)
    report = agent["report"]
    # What the control page needs of a report: the model exactly as the
    # device tree has it, the image identity, and the wired link.
    model = guest.output("tr -d '\\000' < /proc/device-tree/model")
    image = json.loads(guest.output("cat /etc/pi-forge/image.json"))
    wired = [link for link in report.get("links", []) if link.get("kind") == "wired" and link.get("up")
             and link.get("address")]
    problems = [
        problem for problem, found in (
            (f"model {report.get('model')!r}, the device tree says {model!r}", report.get("model") != model),
            (f"image {report.get('image')!r}, /etc/pi-forge/image.json says {image!r}", report.get("image") != image),
            (f"no wired link that is up with an address: {report.get('links')!r}", not wired),
            ("no agent version", not report.get("agent_version")),
        ) if found
    ]
    if problems:
        raise Failure(f"the agent's report is wrong: {'; '.join(problems)}")
    say(f"ok: the agent reports model {model!r}, image {image['name']} {image['release']}, wired link "
        f"{wired[0]['name']} {wired[0]['address']}, agent version {report['agent_version']}, "
        f"boot order {report.get('boot_order', 'none')}")

    modes = guest.output(f"sudo -n stat -c '%n %U %a' {AGENT_STATE} {AGENT_STATE}/key.pem").splitlines()
    if modes != [f"{AGENT_STATE} root 700", f"{AGENT_STATE}/key.pem root 600"]:
        raise Failure(f"the agent's state is not root's alone: {modes}")
    unit = unit_properties(guest, "pi-forge-agent.service", "ActiveState")
    if unit.get("ActiveState") != "active":
        raise Failure(f"pi-forge-agent.service is not active once the agent is enrolled: {unit}")
    say("ok: pi-forge-agent.service runs, and its key, made on the device, is root's alone")


# ------------------------------------------------- Imager's rpi: section

# What of cloud-init's log tells why cc_raspberry_pi did not restart the guest.
RPI_LOG_PATTERN = "raspberry_pi|raspi-config|rpi-usb-gadget|Traceback|Error|Timeout"


def cloud_init_state(guest):
    """What `cloud-init status` says in the guest, or None while it can't be asked."""
    try:
        guest.scan_host_keys()
    except NotYet:
        return None
    result = guest.ssh("cloud-init status")
    if result.returncode == 255:
        return None
    status = re.search(r"^status: (\w+)$", result.stdout, re.M)
    return status[1] if status else None


def why_not_restarted(guest):
    """cloud-init's status and the lines of its log on cc_raspberry_pi."""
    status = guest.ssh("cloud-init status --long")
    log = guest.ssh(f"sudo -n grep -E '{RPI_LOG_PATTERN}' /var/log/cloud-init.log")
    lines = log.stdout.splitlines()[-60:] if log.returncode == 0 else [output_of(log)]
    return "\n".join([output_of(status), "cloud-init.log:", *lines])


def boot_until_restart(firmware, cmdline_txt, key, work, limits):
    """The first boot of the interfaces case, until cc_raspberry_pi restarts the guest.

    cc_raspberry_pi restarts the Pi once it has applied the rpi: section,
    for the firmware to apply config.txt. QEMU runs with -no-reboot, so the
    restart ends it: the kernel's last words on the console say that it
    restarted, not that it powered off or stopped. Meanwhile the test asks
    cloud-init over SSH how far it is: once it has finished, the restart
    must follow within limits.restart, or the test fails with what
    cloud-init says and logged about cc_raspberry_pi.
    """
    console = work / CONSOLE
    command = firmware.command(cmdline_txt, console)
    say(f"Starting QEMU: {shlex.join(command)}")
    machine = Machine(command, work / "qemu.log", limits)
    guest = Guest(port=firmware.ssh_port, key=key, known_hosts=work / "known_hosts", limits=limits)
    finished = []

    def restarted():
        code = machine.process.poll()
        if code is not None:
            return f"exit code {code}"
        state = cloud_init_state(guest)
        if state in ("done", "error", "degraded"):
            finished.append(time.monotonic())
            if finished[-1] - finished[0] >= limits.restart:
                raise Failure(f"cloud-init finished ({state}) and the guest did not restart within "
                              f"{limits.restart:g} s:\n{why_not_restarted(guest)}")
            raise NotYet(f"cloud-init has finished ({state}), the restart is due")
        raise NotYet(f"the guest is still running, cloud-init is {state or 'not reachable'}")

    try:
        ended = wait_until(
            restarted, what="the guest did not restart (cc_raspberry_pi restarts it once it has applied the "
            "rpi: section)", timeout=limits.boot + limits.first_boot, poll=limits.poll,
        )
    finally:
        machine.stop()
    if RESTART_LINE not in console.read_text(encoding="utf-8", errors="replace"):
        log = machine.log.read_text(encoding="utf-8", errors="replace").strip() or "(no output)"
        raise Failure(f"QEMU ended with {ended} before the guest restarted: {log}")
    say(f"ok: the first boot restarted the guest ({RESTART_LINE!r}, QEMU ended with {ended})")


def check_rpi_section(guest):
    """What cc_raspberry_pi set on the first boot: the interfaces and the
    serial port through raspi-config, the USB gadget through rpi-usb-gadget.

    Configuration only: the emulated board has none of the buses, and no
    USB device controller for the gadget.
    """
    sem = guest.output("sudo -n ls /var/lib/cloud/instance/sem").split()
    if not any(name.startswith("config_") and name.endswith("raspberry_pi") for name in sem):
        raise Failure(f"cloud-init has not run cc_raspberry_pi: no semaphore of it among {sem}")
    off = []
    for function, what in RASPI_CONFIG_STATES.items():
        state = guest.output(f"sudo -n raspi-config nonint {function}")
        if state != "0":
            off.append(f"{what} ({function} says {state!r})")
    if off:
        raise Failure(f"raspi-config says these are off: {', '.join(off)}")
    say("ok: cloud-init ran cc_raspberry_pi, and raspi-config says I2C, SPI, 1-Wire, the serial console and the "
        "UART are on")

    lines = config_lines(guest.output("cat /boot/firmware/config.txt"))
    missing = [line for line in INTERFACE_LINES if line not in lines]
    if missing:
        raise Failure(f"config.txt lacks {', '.join(missing)}: {lines}")
    cmdline = guest.output("cat /boot/firmware/cmdline.txt").split()
    if SERIAL_CONSOLE not in cmdline:
        raise Failure(f"cmdline.txt has no serial console {SERIAL_CONSOLE}: {' '.join(cmdline)}")
    say(f"ok: config.txt has {', '.join(INTERFACE_LINES)}, and cmdline.txt the serial console {SERIAL_CONSOLE}")

    if GADGET_OVERLAY not in lines:
        overlays = [line for line in lines if line.split(",")[0] == DWC2_OVERLAY]
        raise Failure(f"config.txt has no {GADGET_OVERLAY} for the board, for the USB gadget: {overlays or 'no overlay'}")
    status = guest.output("sudo -n rpi-usb-gadget status")
    if "USB Gadget mode is on" not in status:
        raise Failure(f"`rpi-usb-gadget status` does not say it is on: {status}")
    modules = [name for name in guest.output(f"cat {GADGET_MODULES}").split() if name in GADGET_KERNEL_MODULES]
    if not modules:
        raise Failure(f"{GADGET_MODULES} loads no gadget module ({' or '.join(GADGET_KERNEL_MODULES)})")
    units = dict(
        line.split()[:2] for line in guest.output(
            f"systemctl list-unit-files --no-legend --plain '{GADGET_UNITS}'").splitlines() if line.strip()
    )
    if GADGET_ICS_UNIT not in units:
        raise Failure(f"the image has no {GADGET_ICS_UNIT}: {units}")
    disabled = {unit: state for unit, state in units.items() if state != "enabled"}
    if disabled:
        raise Failure(f"the USB gadget's units are not all enabled: {disabled}")
    say(f"ok: the USB gadget is on: `rpi-usb-gadget status` says so, config.txt has {GADGET_OVERLAY}, "
        f"{GADGET_MODULES} loads {', '.join(modules)}, and {', '.join(sorted(units))} enabled")


# ------------------------------------------------------------- the test

@dataclass(frozen=True)
class Options:
    image: Path
    variant: str
    passwordless_sudo: bool
    ao_revision: str  # the NNTin/ao commit of the AO bundle
    ssh_port: int = 2222
    # The rpi: section with every interface and the USB gadget.
    interfaces: bool = False


def prepare(options, work, limits):
    """Decompress the image and leave it as Imager leaves a card.

    Returns the private key, the image and the firmware's part.
    """
    require_tools()
    raw = work / "image.img"
    with raw.open("wb") as output:
        try:
            subprocess.run(
                ["xz", "-dc", str(options.image)], stdout=output, stdin=subprocess.DEVNULL,
                check=True, timeout=limits.decompress,
            )
        except FileNotFoundError:
            raise Failure("xz is not installed") from None
        except subprocess.TimeoutExpired:
            raise Failure(f"decompressing {options.image} did not finish within {limits.decompress:g} s") from None
        except subprocess.CalledProcessError as error:
            raise Failure(f"cannot decompress {options.image}: xz exited with {error.returncode}") from None
    image = Image(raw, limits)

    shipped = shipped_host_keys(image)
    if shipped:
        raise Failure(f"the image ships SSH host keys: {shipped}")
    say("ok: the image has no SSH host keys")

    key = work / "login-key"
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "pi-forge boot test", "-f", key],
        what="generating the login key", timeout=limits.tool)
    public_key = key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    config_txt = image.read_text("config.txt")
    if options.interfaces:
        # Else the test could not tell what cc_raspberry_pi wrote.
        already = rpi_section_lines(config_txt)
        if already:
            raise Failure(f"the image's config.txt already has {', '.join(already)}")
        say(f"ok: the image's config.txt has, for the board, none of {', '.join(INTERFACE_LINES)} and no "
            f"{DWC2_OVERLAY} overlay")
    for name, content in seed(public_key, options.passwordless_sudo, options.interfaces).items():
        (work / name).write_text(content, encoding="utf-8")
        image.write(work / name, name)
    rpi = ", every interface, serial Console & Hardware and the USB gadget" if options.interfaces else ""
    say(f"ok: wrote user-data and network-config as Raspberry Pi Imager does: user {LOGIN_USER}, "
        f"hostname {HOSTNAME}, passwordless sudo {'on' if options.passwordless_sudo else 'off'}{rpi}")

    firmware = Firmware(
        image=raw,
        kernel=image.extract(KERNEL, work),
        device_tree=image.extract(DEVICE_TREE, work),
        initramfs=image.extract(INITRAMFS, work) if uses_initramfs(config_txt) else None,
        ssh_port=options.ssh_port,
    )
    # Fail now, not after the boot, on a cmdline.txt the kernel can't have.
    kernel_command_line(image.read_text("cmdline.txt"))
    size = image.grow_to_power_of_two()
    say(f"ok: the SD card of the guest is {size / 2**30:g} GiB")
    return key, image, firmware


def boot_test(options, limits, work):
    """Boot the image and run the checks; returns the seconds of each phase.

    A boot that ends with an EmulationFault is discarded, and the image
    boots once more as it came: every check passes in one and the same boot.
    """
    began = time.monotonic()
    try:
        return first_boot(options, limits, work)
    except EmulationFault as fault:
        warn(f"{fault}. Discarding this boot and booting the image once more.")
    discard(work)
    times = {"discarded boot": time.monotonic() - began}
    try:
        times.update(first_boot(options, limits, work))
    except EmulationFault as fault:
        raise Failure(f"{fault} (in the second boot as in the first)") from None
    return times


def warn(message):
    say(f"WARNING: {message}")
    if os.environ.get("GITHUB_ACTIONS"):
        say(f"::warning title=Boot test::{message.splitlines()[0]}")


def discard(work):
    """Empty the work directory but for the consoles of the discarded boot."""
    for path in work.iterdir():
        if path.name in DISCARDED_CONSOLES:
            path.rename(work / DISCARDED_CONSOLES[path.name])
        else:
            path.unlink()


def first_boot(options, limits, work):
    """One first boot of the image with all its checks."""
    times = {}
    started = time.monotonic()

    def phase(name):
        nonlocal started
        now = time.monotonic()
        times[name] = now - started
        started = now

    key, image, firmware = prepare(options, work, limits)
    phase("prepare")

    # Enrolling the agent needs root: only the boot with passwordless sudo
    # checks it. Its device API runs from before the boot, to see that the
    # agent is quiet until it is enrolled.
    api = DeviceApi() if options.passwordless_sudo else None
    try:
        console = work / CONSOLE
        if options.interfaces:
            boot_until_restart(firmware, image.read_text("cmdline.txt"), key, work, limits)
            phase("boot until the restart")
            console = work / RESTARTED_CONSOLE
        # After a restart, cmdline.txt as the first boot left it.
        command = firmware.command(image.read_text("cmdline.txt"), console)
        say(f"Starting QEMU: {shlex.join(command)}")
        machine = Machine(command, work / "qemu.log", limits)
        try:
            guest = Guest(port=options.ssh_port, key=key, known_hosts=work / "known_hosts", limits=limits)
            presented = wait_for_sshd(machine, guest)
            phase("boot")
            say(f"ok: sshd answers after {times['boot']:.0f} s")

            check_login(guest)
            require_logind(guest)
            wait_for_first_boot(guest)
            check_hostname(guest)
            check_sudo(guest, options.passwordless_sudo)
            check_host_keys(guest, presented)
            if options.variant == "ao":
                check_ao(guest, options.ao_revision)
            else:
                check_emeet(guest)
            if api:
                check_agent(guest, api)
            if options.interfaces:
                check_rpi_section(guest)
            machine.require_running()
            phase("checks")
        finally:
            machine.stop()
    finally:
        if api:
            api.stop()
    return times


def print_console(work):
    """The serial console of the guest, folded in the log of a workflow."""
    titles = {
        DISCARDED_CONSOLES[CONSOLE]: "Serial console of the discarded boot",
        DISCARDED_CONSOLES[RESTARTED_CONSOLE]: "Serial console of the discarded boot, after the restart",
        CONSOLE: "Serial console of the guest",
        RESTARTED_CONSOLE: "Serial console of the guest, after the restart",
    }
    for name, title in titles.items():
        console = work / name
        if console.is_file():
            say(f"::group::{title}")
            say(console.read_text(encoding="utf-8", errors="replace").rstrip())
            say("::endgroup::")


def report(line):
    """Print a result, and add it to the summary of the workflow run."""
    say(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"- {line}\n")


def stop_test(signal_number, _frame):
    if signal_number == signal.SIGALRM:
        raise Stopped("the boot test did not finish within its time limit")
    raise Stopped(f"the boot test was stopped by signal {signal_number}")


def main(argv):
    parser = argparse.ArgumentParser(description="Boot a Raspberry Pi OS image in QEMU and check its first boot.")
    parser.add_argument("image", type=Path, help="the .img.xz")
    parser.add_argument("variant", choices=("ao", "emeet"))
    parser.add_argument("--passwordless-sudo", choices=("on", "off"), required=True,
                        help="the passwordless sudo choice of the user-data")
    parser.add_argument("--interfaces", action="store_true",
                        help="also turn on every interface, serial Console & Hardware and the USB gadget "
                             "(needs --passwordless-sudo on)")
    parser.add_argument("--timeout", type=float,
                        help=f"seconds the whole test may take (default: {Limits.total:g}, "
                             f"{INTERFACES_TOTAL:g} with --interfaces)")
    parser.add_argument("--ssh-port", type=int, default=Options.ssh_port,
                        help="the local port for the guest's SSH (default: %(default)s)")
    arguments = parser.parse_args(argv)
    if arguments.interfaces and arguments.passwordless_sudo != "on":
        parser.error("--interfaces needs --passwordless-sudo on: raspi-config runs as root")

    try:
        revision = pins.load()["ao"]["revision"]
    except pins.PinError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    options = Options(
        image=arguments.image, variant=arguments.variant,
        passwordless_sudo=arguments.passwordless_sudo == "on", ao_revision=revision,
        ssh_port=arguments.ssh_port, interfaces=arguments.interfaces,
    )
    total = arguments.timeout or (INTERFACES_TOTAL if arguments.interfaces else Limits.total)
    limits = Limits(total=total)
    name = f"{options.image.name}, passwordless sudo {arguments.passwordless_sudo}"
    if options.interfaces:
        name += ", every interface and the USB gadget"

    # The limit of the whole test, whatever a step is waiting for.
    for number in (signal.SIGALRM, signal.SIGTERM):
        signal.signal(number, stop_test)
    signal.setitimer(signal.ITIMER_REAL, limits.total)
    began = time.monotonic()
    work = Path(tempfile.mkdtemp(prefix="pi-forge-boot-"))
    failure = times = None
    try:
        times = boot_test(options, limits, work)
    except (Failure, Stopped) as error:
        failure = error
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        print_console(work)
        shutil.rmtree(work, ignore_errors=True)

    if failure:
        print(f"FAIL: {failure}", file=sys.stderr, flush=True)
        if os.environ.get("GITHUB_ACTIONS"):
            say(f"::error title=Boot test of {name}::{str(failure).splitlines()[0]}")
        report(f"Boot test of {name}: **failed** after {time.monotonic() - began:.0f} s")
        return 1
    phases = ", ".join(f"{phase} {seconds:.0f} s" for phase, seconds in times.items())
    report(f"Boot test of {name}: passed in {sum(times.values()):.0f} s ({phases})")
    say("This was an emulated boot: it shows nothing about real hardware.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
