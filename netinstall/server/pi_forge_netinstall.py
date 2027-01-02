#!/usr/bin/env python3
"""The pi-forge network install server (pi-forge#30, #57).

    pi_forge_netinstall.py serve     run dnsmasq and the HTTP service
    pi_forge_netinstall.py health    exit 0 when the running server is healthy

It runs in a hostNetwork pod. At start it reads the IPv4 address of the LAN
interface, copies the installer to the TFTP root with a kernel command line
that names this server, and runs dnsmasq (proxyDHCP and TFTP, no DNS and no
addresses of its own: the router keeps handing those out) and the HTTP
service side by side. When either stops, the server stops.

dnsmasq answers only the devices with a pending install (install_state);
every other device gets no answer and boots its own disk. The server reads
the device settings from the mounted Secret, and again whenever the kubelet
updates it, and keeps the install record in a ConfigMap through the
Kubernetes API. It publishes the device view, the settings without their
secrets, in another ConfigMap whenever they change (devices_view), and reads
the control page's rollouts from a Secret every few seconds (rollouts). The
agents' device API (agents) keeps the keys and reports in a ConfigMap of its
own and reads the control page's approvals from another. The HTTP
service (http_service) hands each device its install and the release image
(releases, image_cache).

Settings come from the environment (the Helm chart sets them):

    PI_FORGE_INTERFACE       the LAN interface, such as enp89s0 (required)
    PI_FORGE_SUBNET          the LAN, such as 192.168.0.0/24: the server
                             refuses to start when the interface is on
                             another one. Empty: the interface's own.
    PI_FORGE_HTTP_PORT       the TCP port of the HTTP service (8067)
    PI_FORGE_INSTALL_RECORD  the name of the install record's ConfigMap
                             (required)
    PI_FORGE_DEVICES_VIEW    the name of the device view's ConfigMap
                             (required)
    PI_FORGE_ROLLOUTS        the name of the rollouts' Secret (required); it
                             may be missing
    PI_FORGE_AGENTS          the name of the agents' ConfigMap (required)
    PI_FORGE_APPROVALS       the name of the approvals' ConfigMap (required);
                             it may be missing
    PI_FORGE_DEVICES         the mounted device Secret; it may be missing
    PI_FORGE_CACHE           the image cache, an emptyDir
    PI_FORGE_CACHE_SIZE      its sizeLimit, such as 10Gi
    PI_FORGE_INSTALLER_DIR   the built installer (in the image)
    PI_FORGE_TFTP_ROOT       the directory dnsmasq serves (an emptyDir)
    PI_FORGE_RUN_DIR         the dnsmasq configuration and the health file
    PI_FORGE_GITHUB_API      https://api.github.com
    PI_FORGE_REPOSITORY      the repository of the releases: NNTin/pi-forge

The image has python3, PyYAML and dnsmasq; netinstall_devices and
imager_cloudinit come from shared/.
"""
from dataclasses import dataclass
import fcntl
import hashlib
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
import urllib.request

from agents import AgentRecord, Approvals, DeviceApi
import devices_view
from devices_view import DevicesView
import dnsmasq_config
from http_service import App, Server
from image_cache import ImageCache, parse_quantity
from install_state import InstallRecord, Installs
from kube_api import Kubernetes, KubernetesError
import netinstall_devices
from releases import GitHub, Releases
from rollouts import RolloutsSecret

SIOCGIFADDR = 0x8915
SIOCGIFNETMASK = 0x891B
INTERFACE = re.compile(r"[A-Za-z0-9_.:-]{1,15}")
CONFIGMAP_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
REPOSITORY = re.compile(r"[\w.-]+/[\w.-]+")
# dnsmasq drops to this user; the server follows, so that it may signal it.
DNSMASQ_USER = "dnsmasq"
# How often the server looks for new device settings: the kubelet updates
# a mounted Secret within about a minute of a change.
WATCH_INTERVAL = 5
# How often it reads the install record again, for edits of the ConfigMap.
RECORD_INTERVAL = 30


def log(event, **fields):
    """One JSON line on stdout: what the pod's log shows."""
    print(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **fields}), flush=True)


@dataclass(frozen=True)
class Settings:
    interface: str
    subnet: object
    http_port: int
    install_record: str
    devices_view: str
    rollouts: str
    agents: str
    approvals: str
    devices: Path
    cache: Path
    cache_size: int
    installer_dir: Path
    tftp_root: Path
    run_dir: Path
    github_api: str
    repository: str

    @classmethod
    def from_env(cls, env):
        interface = env.get("PI_FORGE_INTERFACE", "")
        if not INTERFACE.fullmatch(interface):
            raise ValueError(f"PI_FORGE_INTERFACE must name a network interface, not {interface!r}")
        subnet = None
        if env.get("PI_FORGE_SUBNET"):
            try:
                subnet = ipaddress.IPv4Network(env["PI_FORGE_SUBNET"])
            except ValueError:
                raise ValueError(f"PI_FORGE_SUBNET must be an IPv4 network such as 192.168.0.0/24, "
                                 f"not {env['PI_FORGE_SUBNET']!r}") from None
        port_text = env.get("PI_FORGE_HTTP_PORT", "8067")
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError(f"PI_FORGE_HTTP_PORT must be a TCP port, not {port_text!r}")
        record = env.get("PI_FORGE_INSTALL_RECORD", "")
        if not CONFIGMAP_NAME.fullmatch(record):
            raise ValueError(f"PI_FORGE_INSTALL_RECORD must name the install record's ConfigMap, not {record!r}")
        view = env.get("PI_FORGE_DEVICES_VIEW", "")
        if not CONFIGMAP_NAME.fullmatch(view):
            raise ValueError(f"PI_FORGE_DEVICES_VIEW must name the device view's ConfigMap, not {view!r}")
        names = {}
        for name, what in (("PI_FORGE_ROLLOUTS", "the rollouts' Secret"), ("PI_FORGE_AGENTS", "the agents' ConfigMap"),
                           ("PI_FORGE_APPROVALS", "the approvals' ConfigMap")):
            names[name] = env.get(name, "")
            if not CONFIGMAP_NAME.fullmatch(names[name]):
                raise ValueError(f"{name} must name {what}, not {names[name]!r}")
        cache_size = parse_quantity(env.get("PI_FORGE_CACHE_SIZE", "10Gi"))
        repository = env.get("PI_FORGE_REPOSITORY", "NNTin/pi-forge")
        if not REPOSITORY.fullmatch(repository):
            raise ValueError(f"PI_FORGE_REPOSITORY must be OWNER/REPO, not {repository!r}")
        github_api = env.get("PI_FORGE_GITHUB_API", "https://api.github.com")
        if not github_api.startswith("https://"):
            raise ValueError(f"PI_FORGE_GITHUB_API must be an https URL, not {github_api!r}")
        return cls(
            interface=interface,
            subnet=subnet,
            http_port=int(port_text),
            install_record=record,
            devices_view=view,
            rollouts=names["PI_FORGE_ROLLOUTS"],
            agents=names["PI_FORGE_AGENTS"],
            approvals=names["PI_FORGE_APPROVALS"],
            devices=Path(env.get("PI_FORGE_DEVICES", "/etc/pi-forge/devices")),
            cache=Path(env.get("PI_FORGE_CACHE", "/var/cache/pi-forge")),
            cache_size=cache_size,
            installer_dir=Path(env.get("PI_FORGE_INSTALLER_DIR", "/usr/share/pi-forge-netinstall/installer")),
            tftp_root=Path(env.get("PI_FORGE_TFTP_ROOT", "/srv/tftp")),
            run_dir=Path(env.get("PI_FORGE_RUN_DIR", "/run/pi-forge")),
            github_api=github_api,
            repository=repository,
        )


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


def lan(network, subnet):
    """The LAN the server serves: the interface's, which must be subnet if given."""
    if subnet is not None and network.network != subnet:
        raise RuntimeError(f"the interface is on {network.network}, not on the subnet {subnet}")
    return network.network


def installer_cmdline(address, port, base=""):
    """The installer's kernel command line: its base line and this server."""
    words = [word for word in base.split() if not word.startswith("pi_forge.server=")]
    return " ".join([*words, f"pi_forge.server={address}:{port}"]) + "\n"


def prepare_tftp_root(settings, address):
    """Copy the installer to the TFTP root and name this server in cmdline.txt."""
    root = settings.tftp_root
    if root.exists():
        for path in root.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
    root.mkdir(parents=True, exist_ok=True)
    base = ""
    if settings.installer_dir.is_dir():
        shutil.copytree(settings.installer_dir, root, dirs_exist_ok=True)
        base_file = settings.installer_dir / "cmdline.txt"
        if base_file.is_file():
            base = base_file.read_text(encoding="utf-8")
    else:
        log("installer-missing", installer_dir=str(settings.installer_dir))
    (root / "cmdline.txt").write_text(installer_cmdline(address, settings.http_port, base), encoding="utf-8")
    # dnsmasq serves files as the user nobody.
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)


@dataclass(frozen=True)
class Snapshot:
    """The device settings as one read found them.

    state is devices_view's MISSING, INVALID or VALID; devices, the
    {device key: Device} the server installs, is empty unless they are
    valid; summaries holds each device key's netinstall_devices.Summary.
    """

    state: str
    devices: dict
    summaries: dict

    def view(self):
        return devices_view.view_data(self.state, self.summaries)


class DeviceSettings:
    """The device settings of the mounted Secret, read again when they change.

    A missing or invalid Secret means no devices: nobody gets an install
    until it is valid. Its errors name devices and fields, never a value.
    """

    def __init__(self, directory):
        self.path = directory / netinstall_devices.SECRET_KEY
        self.digest = ""

    def read(self):
        """A Snapshot when the Secret changed since the last read, else None."""
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            data = None
        except OSError as error:
            log("settings-unreadable", error=error.strerror)
            data = None
        digest = "missing" if data is None else hashlib.sha256(data).hexdigest()
        if digest == self.digest:
            return None
        self.digest = digest
        if data is None:
            log("settings", devices=[], secret=False)
            return Snapshot(devices_view.MISSING, {}, {})
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            log("settings-invalid", errors=["the Secret is not UTF-8"])
            return Snapshot(devices_view.INVALID, {}, {})
        evaluation = netinstall_devices.evaluate(text)
        if evaluation.errors:
            log("settings-invalid", errors=evaluation.errors)
            return Snapshot(devices_view.INVALID, {}, evaluation.summaries)
        log("settings", devices=sorted(evaluation.devices), secret=True)
        return Snapshot(devices_view.VALID, evaluation.devices, evaluation.summaries)


def watch(device_settings, rollouts, installs, view, device_api, cache, stopping, interval=WATCH_INTERVAL,
          record_interval=RECORD_INTERVAL, clock=time.monotonic):
    """Read the install record every record_interval seconds, the rollouts
    and the approvals every round, the releases of the rollouts that wait
    to arm too, and the device settings whenever they
    change, and publish their view; drop the images nobody needs.

    The record is read again so that an edit of the ConfigMap, such as a
    fixed or removed entry, takes effect without a restart; the view is
    compared with its ConfigMap then too, and written again when someone
    else changed it. The rollouts and approvals are read every round, so
    that a rollout arms within seconds; when they can't be, the last ones
    read stay in use. A view that cannot be written, and the agents'
    ConfigMap until it is read, are tried again every round. Only a change
    is logged."""
    errors = {}

    def attempt(what, action, unexpected=False):
        """Run action; a KubernetesError is logged once, until it changes or
        action works. With unexpected, so is any other exception, by its
        class only, as the watcher logs it: its text may hold a value."""
        try:
            action()
        except KubernetesError as error:
            problem = (f"{what}-unavailable", str(error))
        except Exception as error:  # noqa: BLE001 - the rest of the round still runs
            if not unexpected:
                raise
            problem = (f"{what}-failed", error.__class__.__name__)
        else:
            errors.pop(what, None)
            return True
        if errors.get(what) != problem:
            log(problem[0], error=problem[1])
        errors[what] = problem
        return False

    record_seen = None
    record_read = None
    while True:
        try:
            now = clock()
            if not installs.record.loaded or record_read is None or now - record_read >= record_interval:
                # On failure the last record read stays in use.
                if attempt("record", installs.load_record):
                    record_read = now
                    view.recheck()
                    seen = (installs.record.entries, installs.record.invalid)
                    if seen != record_seen:
                        log("record", devices=sorted(installs.record.entries), invalid=sorted(installs.record.invalid),
                            name=installs.record.name)
                    record_seen = seen
            snapshot = device_settings.read()
            if snapshot is not None:
                installs.set_devices(snapshot.devices)
                view.set(snapshot.view())
            attempt("rollouts", lambda: installs.set_rollouts(rollouts.read()))
            # Arms the rollouts whose releases allow them (pi-forge#116). A
            # failure leaves the rest of the round to run.
            attempt("releases", installs.check_releases, unexpected=True)
            attempt("devices-view", view.flush)
            attempt("agents", device_api.load)
            attempt("approvals", lambda: device_api.set_approvals(device_api.approvals_reader.read()))
            # Also writes rollout states that failed before, and signals
            # dnsmasq again when the last signal failed.
            installs.sync()
            cache.keep(installs.wanted_images())
        except Exception as error:  # noqa: BLE001 - the watcher must keep running
            log("watch-failed", error=error.__class__.__name__)
        if stopping.wait(interval):
            return


def drop_privileges(user=DNSMASQ_USER):
    """Become dnsmasq's user once dnsmasq has started: the server needs no
    capability of its own, and may then signal dnsmasq. CAP_KILL, which a
    root server would need for that, is not among the pod's capabilities.
    The pod's fsGroup is dnsmasq's group, so the server can still read the
    device Secret and the service account token."""
    if os.getuid() != 0:
        return
    entry = pwd.getpwnam(user)
    os.setgroups([])
    os.setgid(entry.pw_gid)
    os.setuid(entry.pw_uid)


def serve(env=os.environ):
    settings = Settings.from_env(env)
    network = interface_network(settings.interface)
    subnet = lan(network, settings.subnet)
    address = str(network.ip)
    kube = Kubernetes.in_cluster(env)
    log(
        "start",
        interface=settings.interface,
        address=address,
        network=str(subnet),
        http_port=settings.http_port,
        install_record=settings.install_record,
        devices_view=settings.devices_view,
        rollouts=settings.rollouts,
        agents=settings.agents,
        approvals=settings.approvals,
        cache_size=settings.cache_size,
        repository=settings.repository,
    )
    prepare_tftp_root(settings, address)
    settings.run_dir.mkdir(parents=True, exist_ok=True)
    hosts = dnsmasq_config.Hosts(settings.run_dir / "install-hosts", log)
    hosts.set(())
    # The server rewrites it after dropping to dnsmasq's user, which cannot
    # be its owner without CHOWN.
    hosts.path.chmod(0o666)
    config = settings.run_dir / "dnsmasq.conf"
    config.write_text(dnsmasq_config.config(network, settings.tftp_root, settings.run_dir, hosts.path),
                      encoding="utf-8")
    sys.stdout.write(config.read_text(encoding="utf-8"))
    sys.stdout.flush()

    dnsmasq = subprocess.Popen(["dnsmasq", f"--conf-file={config}"])
    hosts.started(lambda: dnsmasq.send_signal(signal.SIGHUP))
    # The cache volume is root's; the server fills it as dnsmasq's user. Its
    # owner may change its mode without a capability, not its owner.
    settings.cache.mkdir(parents=True, exist_ok=True)
    settings.cache.chmod(0o1777)
    github = GitHub(settings.github_api, settings.repository)
    releases = Releases(github, log=log)
    installs = Installs(InstallRecord(kube, settings.install_record, log), hosts, log, releases)
    cache = ImageCache(settings.cache, settings.cache_size, github.open, log)
    device_api = DeviceApi(AgentRecord(kube, settings.agents, log), Approvals(kube, settings.approvals, log), installs,
                           log)
    app = App(installs, releases, cache, device_api, f"{address}:{settings.http_port}", subnet,
              lambda: dnsmasq.poll() is None, log)
    httpd = Server((address, settings.http_port), app)
    (settings.run_dir / "http-address").write_text(f"{address}:{settings.http_port}\n", encoding="utf-8")
    drop_privileges()
    cache.wipe()

    stopping = threading.Event()
    view = DevicesView(kube, settings.devices_view, log)
    rollouts = RolloutsSecret(kube, settings.rollouts, log)
    threading.Thread(target=watch, args=(DeviceSettings(settings.devices), rollouts, installs, view, device_api, cache,
                                         stopping), daemon=True).start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log("listening", http=f"{address}:{settings.http_port}")

    def stop(signum, _frame):
        log("stop", signal=signal.Signals(signum).name)
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping.is_set() and dnsmasq.poll() is None:
        stopping.wait(1)
    stopping.set()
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
    run_dir = Path(env.get("PI_FORGE_RUN_DIR", "/run/pi-forge"))
    try:
        address = (run_dir / "http-address").read_text(encoding="utf-8").strip()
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
