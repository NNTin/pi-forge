#!/usr/bin/env python3
"""The pi-forge network install server: the spike of pi-forge#54.

    pi_forge_netinstall.py serve     run dnsmasq and the HTTP endpoint
    pi_forge_netinstall.py health    exit 0 when the running server is healthy

It runs in a hostNetwork pod. At start it reads the IPv4 address of the LAN
interface, writes the dnsmasq configuration (proxyDHCP and TFTP, no DNS and no
addresses of its own: the router keeps handing those out) and the stub's
kernel command line, which names this server, and then runs dnsmasq and a
small HTTP server side by side. When either stops, the server stops.

The HTTP endpoint has two paths:

    GET /healthz                       200 while dnsmasq runs
    GET /stub-up?serial=...&mac=...    the stub installer reports that it
                                       booted; logged as one JSON line, 204

A device gets the stub once per pod start: after its stub-up the server stops
answering its MAC, so the next boot falls back to the device's own disk.

Settings come from the environment (the Helm chart sets them):

    PI_FORGE_INTERFACE   the LAN interface, such as enp89s0 (required)
    PI_FORGE_HTTP_PORT   the TCP port of the HTTP endpoint (8067)
    PI_FORGE_STUB_MACS   the MACs that get the stub, separated by commas or
                         spaces; every other device gets no answer and boots
                         from its local disk. Empty: nobody gets an answer.
    PI_FORGE_STUB_AFTER  what the stub does once it reported: poweroff (the
                         default) or reboot
    PI_FORGE_STUB_DIR    the built stub installer (in the image)
    PI_FORGE_TFTP_ROOT   the directory dnsmasq serves (an emptyDir)
    PI_FORGE_RUN_DIR     the dnsmasq configuration and the health file
    PI_FORGE_DEVICES     the mounted device Secret; it may be missing

Only the standard library: the image has python3 and dnsmasq, nothing else.
"""
from dataclasses import dataclass
import fcntl
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
import urllib.request

SIOCGIFADDR = 0x8915
SIOCGIFNETMASK = 0x891B
MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
# The Pi 4's serial number: 16 hex digits in the device tree, 8 in the
# bootloader's TFTP prefix. Accept 8 to 16.
SERIAL = re.compile(r"^[0-9a-f]{8,16}$")
UPTIME = re.compile(r"^[0-9]{1,7}(\.[0-9]{1,3})?$")
STUB_AFTER = ("poweroff", "reboot")
# dnsmasq drops to this user; the server follows, so that it may signal it.
DNSMASQ_USER = "dnsmasq"
INTERFACE = re.compile(r"^[A-Za-z0-9_.:-]{1,15}$")
# The menu entry the Pi 4 bootloader looks for; CSA 0 is what it sends.
PXE_SERVICE = '0,"Raspberry Pi Boot"'
STUB_TAG = "pi-forge-stub"


def log(event, **fields):
    """One JSON line on stdout: what the pod's log shows."""
    print(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **fields}), flush=True)


@dataclass(frozen=True)
class Settings:
    interface: str
    http_port: int
    stub_macs: tuple
    stub_after: str
    stub_dir: Path
    tftp_root: Path
    run_dir: Path
    devices: Path

    @classmethod
    def from_env(cls, env):
        interface = env.get("PI_FORGE_INTERFACE", "")
        if not INTERFACE.match(interface):
            raise ValueError(f"PI_FORGE_INTERFACE must name a network interface, not {interface!r}")
        port_text = env.get("PI_FORGE_HTTP_PORT", "8067")
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError(f"PI_FORGE_HTTP_PORT must be a TCP port, not {port_text!r}")
        stub_after = env.get("PI_FORGE_STUB_AFTER", "poweroff")
        if stub_after not in STUB_AFTER:
            raise ValueError(f"PI_FORGE_STUB_AFTER must be poweroff or reboot, not {stub_after!r}")
        return cls(
            interface=interface,
            http_port=int(port_text),
            stub_macs=parse_macs(env.get("PI_FORGE_STUB_MACS", "")),
            stub_after=stub_after,
            stub_dir=Path(env.get("PI_FORGE_STUB_DIR", "/usr/share/pi-forge-netinstall/stub")),
            tftp_root=Path(env.get("PI_FORGE_TFTP_ROOT", "/srv/tftp")),
            run_dir=Path(env.get("PI_FORGE_RUN_DIR", "/run/pi-forge")),
            devices=Path(env.get("PI_FORGE_DEVICES", "/etc/pi-forge/devices")),
        )


def parse_macs(text):
    """The MACs of a comma or space separated list, lower case, in order."""
    macs = []
    for item in re.split(r"[\s,]+", text.strip()):
        if not item:
            continue
        mac = item.lower().replace("-", ":")
        if not MAC.match(mac):
            raise ValueError(f"not a MAC address: {item!r}")
        if mac not in macs:
            macs.append(mac)
    return tuple(macs)


def interface_network(interface):
    """The IPv4 interface (address and prefix) of a network interface."""
    name = struct.pack("256s", interface.encode()[:15])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            address = fcntl.ioctl(sock.fileno(), SIOCGIFADDR, name)[20:24]
            netmask = fcntl.ioctl(sock.fileno(), SIOCGIFNETMASK, name)[20:24]
        except OSError as error:
            raise RuntimeError(f"{interface} has no IPv4 address: {error}") from error
    return ipaddress.IPv4Interface(f"{socket.inet_ntoa(address)}/{socket.inet_ntoa(netmask)}")


def has_devices(directory):
    """Whether the device Secret is mounted: a missing optional Secret is an
    empty directory but for the kubelet's own ..data entries."""
    return directory.is_dir() and any(not path.name.startswith(".") for path in directory.iterdir())


def dnsmasq_config(settings, network):
    """The dnsmasq configuration: proxyDHCP and TFTP on one interface."""
    lines = [
        "# Written by pi_forge_netinstall.py at start; see netinstall/README.md.",
        # No DNS server.
        "port=0",
        # The interface's IPv4 address only: with interface= dnsmasq would
        # also bind TFTP to loopback and to the interface's IPv6 addresses.
        # DHCP still runs on that one interface.
        f"listen-address={network.ip}",
        "bind-interfaces",
        "keep-in-foreground",
        "log-facility=-",
        "log-dhcp",
        # No PID file: dnsmasq would need CHOWN for it.
        "pid-file=",
        # Proxy mode: the router keeps handing out the addresses; dnsmasq
        # only adds the boot server to its answers.
        f"dhcp-range={network.network.network_address},proxy",
        # Proxy mode leases nothing, but dnsmasq opens the file anyway, and
        # the root file system is read-only.
        f"dhcp-leasefile={settings.run_dir}/dnsmasq.leases",
        # Only the devices in this file get the boot server. Everyone else,
        # PCs with network boot included, gets no answer from this pod. The
        # server rewrites it and dnsmasq rereads it on SIGHUP.
        f"dhcp-hostsfile={hosts_file(settings)}",
        # Without this, proxy mode answers every PXE client with an offer
        # that has no boot service, measured on the spare Pi 4 (#54): the
        # untagged ones must get nothing at all.
        f"dhcp-ignore=tag:!{STUB_TAG}",
        f"pxe-service=tag:{STUB_TAG},{PXE_SERVICE}",
        "enable-tftp",
        # The Pi 4 asks for <serial>/start4.elf first and falls back to the
        # root; log-dhcp and the TFTP log show both requests.
        f"tftp-root={settings.tftp_root}",
    ]
    return "\n".join(lines) + "\n"


def hosts_file(settings):
    return settings.run_dir / "stub-hosts"


def hosts_lines(macs):
    """The dhcp-hostsfile entries of the devices that get the stub."""
    return "".join(f"{mac},set:{STUB_TAG}\n" for mac in macs)


class Pending:
    """The devices that still get the stub, and the dnsmasq file that lists them."""

    def __init__(self, path, macs, reload=lambda: None):
        self.path, self.macs, self.reload = path, list(macs), reload
        self.lock = threading.Lock()

    def write(self):
        self.path.write_text(hosts_lines(self.macs), encoding="utf-8")

    def done(self, mac):
        """Stop answering a device; whether it was pending."""
        with self.lock:
            if mac not in self.macs:
                return False
            self.macs.remove(mac)
            self.write()
            try:
                self.reload()
            except OSError as error:
                log("reload-failed", error=str(error))
            return True


def stub_cmdline(address, port, base="", after="poweroff"):
    """The stub's kernel command line: its base line, this server and what it does at the end."""
    words = [word for word in base.split() if not word.startswith(("pi_forge.server=", "pi_forge.after="))]
    return " ".join([*words, f"pi_forge.server={address}:{port}", f"pi_forge.after={after}"]) + "\n"


def prepare_tftp_root(settings, address):
    """Copy the stub to the TFTP root and name this server in cmdline.txt."""
    root = settings.tftp_root
    if root.exists():
        for path in root.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
    root.mkdir(parents=True, exist_ok=True)
    base = ""
    if settings.stub_dir.is_dir():
        shutil.copytree(settings.stub_dir, root, dirs_exist_ok=True)
        base_file = settings.stub_dir / "cmdline.txt"
        if base_file.is_file():
            base = base_file.read_text(encoding="utf-8")
    else:
        log("stub-missing", stub_dir=str(settings.stub_dir))
    (root / "cmdline.txt").write_text(
        stub_cmdline(address, settings.http_port, base, settings.stub_after), encoding="utf-8"
    )
    # dnsmasq serves files as the user nobody.
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)


def stub_report(query, client):
    """The log fields of a /stub-up request, or None when it is invalid."""
    values = parse_qs(query, keep_blank_values=True)
    serial = values.get("serial", [""])[0].strip().lower()
    mac = values.get("mac", [""])[0].strip().lower()
    uptime = values.get("uptime", [""])[0].strip()
    if not SERIAL.match(serial) or not MAC.match(mac) or (uptime and not UPTIME.match(uptime)):
        return None
    report = {"serial": serial, "mac": mac, "client": client}
    if uptime:
        # Seconds since the stub's kernel started.
        report["uptime"] = float(uptime)
    return report


class Handler(BaseHTTPRequestHandler):
    server_version = "pi-forge-netinstall"
    sys_version = ""
    healthy = staticmethod(lambda: True)
    pending = Pending(Path(os.devnull), ())

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/healthz":
            if self.healthy():
                self.reply(HTTPStatus.OK, b"ok\n")
            else:
                self.reply(HTTPStatus.SERVICE_UNAVAILABLE, b"dnsmasq is not running\n")
        elif url.path == "/stub-up":
            report = stub_report(url.query, self.client_address[0])
            if report is None:
                log("stub-up-invalid", client=self.client_address[0], query=url.query[:200])
                self.reply(HTTPStatus.BAD_REQUEST, b"serial and mac are required\n")
            else:
                log("stub-up", **report)
                if self.pending.done(report["mac"]):
                    log("stub-done", mac=report["mac"], answering=list(self.pending.macs))
                self.reply(HTTPStatus.NO_CONTENT, b"")
        else:
            self.reply(HTTPStatus.NOT_FOUND, b"not found\n")

    def reply(self, status, body):
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_error(self, format, *args):  # noqa: A002 - the name of the base class
        # Malformed requests: a bad request line, a URI too long.
        log("http-error", client=self.client_address[0], error=format % args)

    def log_message(self, format, *args):  # noqa: A002 - the name of the base class
        # Health checks every few seconds would drown the log. A malformed
        # request line is logged before the request has a path.
        if not getattr(self, "path", "").startswith("/healthz"):
            log("http", client=self.client_address[0], request=format % args)


def drop_privileges(user=DNSMASQ_USER):
    """Become dnsmasq's user once dnsmasq has started: the server needs no
    capability of its own, and may then signal dnsmasq. CAP_KILL, which a
    root server would need for that, is not among the pod's capabilities."""
    if os.getuid() != 0:
        return
    entry = pwd.getpwnam(user)
    os.setgroups([])
    os.setgid(entry.pw_gid)
    os.setuid(entry.pw_uid)


def serve(env=os.environ):
    settings = Settings.from_env(env)
    network = interface_network(settings.interface)
    address = str(network.ip)
    log(
        "start",
        interface=settings.interface,
        address=address,
        network=str(network.network),
        http_port=settings.http_port,
        stub_macs=list(settings.stub_macs),
        stub_after=settings.stub_after,
        devices_secret=has_devices(settings.devices),
    )
    prepare_tftp_root(settings, address)
    settings.run_dir.mkdir(parents=True, exist_ok=True)
    pending = Pending(hosts_file(settings), settings.stub_macs)
    pending.write()
    # The server rewrites it after dropping to dnsmasq's user, which cannot
    # be its owner without CHOWN.
    pending.path.chmod(0o666)
    config = settings.run_dir / "dnsmasq.conf"
    config.write_text(dnsmasq_config(settings, network), encoding="utf-8")
    sys.stdout.write(config.read_text(encoding="utf-8"))
    sys.stdout.flush()

    dnsmasq = subprocess.Popen(["dnsmasq", f"--conf-file={config}"])
    Handler.healthy = staticmethod(lambda: dnsmasq.poll() is None)
    pending.reload = lambda: dnsmasq.send_signal(signal.SIGHUP)
    Handler.pending = pending
    httpd = ThreadingHTTPServer((address, settings.http_port), Handler)
    (settings.run_dir / "http-address").write_text(f"{address}:{settings.http_port}\n", encoding="utf-8")
    drop_privileges()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log("listening", http=f"{address}:{settings.http_port}")

    stopping = threading.Event()

    def stop(signum, _frame):
        log("stop", signal=signal.Signals(signum).name)
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping.is_set() and dnsmasq.poll() is None:
        stopping.wait(1)
    httpd.shutdown()
    if dnsmasq.poll() is None:
        dnsmasq.terminate()
        try:
            dnsmasq.wait(10)
        except subprocess.TimeoutExpired:
            dnsmasq.kill()
        return 0
    log("dnsmasq-exited", returncode=dnsmasq.returncode)
    return 1


def health(env=os.environ):
    """Exit status 0 when /healthz of the running server answers 200."""
    settings = Settings.from_env(env)
    try:
        address = (settings.run_dir / "http-address").read_text(encoding="utf-8").strip()
        with urllib.request.urlopen(f"http://{address}/healthz", timeout=3) as response:
            return 0 if response.status == 200 else 1
    except (OSError, ValueError) as error:
        print(f"unhealthy: {error}", file=sys.stderr)
        return 1


def main(argv):
    commands = {"serve": serve, "health": health}
    if len(argv) != 2 or argv[1] not in commands:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    try:
        return commands[argv[1]]()
    except (ValueError, RuntimeError) as error:
        print(f"pi-forge-netinstall: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
