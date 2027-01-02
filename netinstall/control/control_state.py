"""What the control page knows and changes (pi-forge#88): the Kubernetes
objects of the netinstall chart, read and written through the API.

It reads

    <release>-devices-view  ConfigMap  the device settings without secrets
    <release>-installed     ConfigMap  the install record and rollout states
    <release>-agents        ConfigMap  the agents' keys and last reports

and reads and writes

    <release>-approvals     ConfigMap  {fingerprint: approved or rejected}
    <release>-rollouts      Secret     {MAC with - for :: {image, channel,
                                       install_token, and the settings the
                                       rollout sets}}

and nothing else: never the device Secret pi-forge-devices, which holds
password hashes, Wi-Fi passphrases, SSH keys and install tokens. The formats
are those of the netinstall server (netinstall/README.md), whose modules this
one uses to read them. It reads the Imager manifest entry of the image a
rollout installs from the release its channel resolves to, with the server's
releases.py, for the rollout form (rollout_form, pi-forge#117).

Nothing this module returns holds a secret: no install token or its hash,
no enrollment proof or its hash, no public key (the page shows keys by
fingerprint), no password hash and no Wi-Fi passphrase. The settings the
device view shows, the Wi-Fi SSID among them (pi-forge#113), are no secret.
A rollout's install_token is made here, written to the Secret and never read
back into anything the page shows: the page tells rollouts apart by the
record's state only. Of a rollout's settings the page shows the values of
the shown ones, and only that a passphrase is set.

A rollout, as the page shows it, is

    requested    in the Secret, but the record has no state of it yet
    armed        the server answers the device's network boot
    rebooting    armed, and the device's agent accepted "reboot for install"
    installing   the installer got its install
    done, failed, superseded, invalid   as the record says

It can be cancelled until it is installing, never after: removing a rollout
returns the device to its settings, which would install it again with its
older settings once the rollout started installing (README, Rollouts). A new
rollout replaces one that is done, failed, superseded or invalid; one that is
requested, armed or rebooting is cancelled first.
"""
import base64
from dataclasses import dataclass, field
from http import HTTPStatus
import json
import re
import secrets
import threading
import time

import agents
from agents import APPROVED, PENDING, REJECTED, AgentRecord, Approvals, agent_device, key_status
import devices_view
from install_state import InstallRecord, Refused, record_key
from kube_api import Conflict, KubernetesError
import netinstall_devices
from releases import ReleaseError, list_releases
import imager_settings
import rollout_form
import rollouts

# The images a rollout may install: the four Pi 4 images of the device
# settings. The AO images keep AO's data in /var/lib/ao, which a rollout wipes.
IMAGES = tuple(netinstall_devices.IMAGES)
AO_IMAGES = ("pi-forge-ao", "pi-forge-nixos-ao-rpi4")
AO_DATA = "/var/lib/ao"
CHANNELS = ("latest", "nightly")

REQUESTED = "requested"
REBOOTING = "rebooting"
CANCELLABLE = (REQUESTED, rollouts.ARMED, REBOOTING, rollouts.INVALID)
REPLACEABLE = (rollouts.DONE, rollouts.FAILED, rollouts.SUPERSEDED, rollouts.INVALID)

# A token as the device settings require it (#56): token_urlsafe(32) gives
# 43 characters, 256 random bits.
TOKEN_BYTES = 32

# The bootloader's BOOT_ORDER, read from the right: 2 is network boot.
BOOT_ORDER = re.compile(r"0x[0-9a-fA-F]{1,8}")
NETWORK_BOOT = 0x2
WIRED, WIFI = "wired", "wifi"
PI4_MODEL = "Raspberry Pi 4 "
PI3_MODEL = "Raspberry Pi 3 "


@dataclass(frozen=True)
class Names:
    """The names of the chart's objects."""

    devices_view: str
    install_record: str
    agents: str
    approvals: str
    rollouts: str


# What the device view holds of the Imager settings (pi-forge#113): each
# shown setting by its devices.yaml field, and the fact of each other one.
VIEW_SETTINGS = {path: setting for path, setting in netinstall_devices.SETTING_FIELDS.items()
                 if setting.secrecy == imager_settings.SHOWN}
VIEW_FACTS = {setting.fact: setting for setting in netinstall_devices.SETTING_FIELDS.values()
              if setting.secrecy != imager_settings.SHOWN}
# An SSH key's fingerprint, as ssh-keygen -l prints it.
KEY_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")


def _view_setting(setting, value):
    """A shown setting's value of the view, None when it is not set."""
    kind = setting.field.kind
    if value is None:
        return None
    if kind == imager_settings.BOOLEAN and isinstance(value, bool):
        return value
    if kind == imager_settings.CHOICE and value in {choice.value for choice in setting.field.choices}:
        return value
    if kind == imager_settings.TEXT and isinstance(value, str):
        return value
    raise ValueError(f"{setting.devices_field} is not valid")


def _view_fact(setting, value):
    """A fact of the view: whether it is set, or the SSH keys' fingerprints; None when unknown."""
    if value is None:
        return None
    if setting.field.kind == imager_settings.KEYS:
        if isinstance(value, list) and all(isinstance(item, str) and KEY_FINGERPRINT.fullmatch(item)
                                           for item in value):
            return tuple(value)
    elif isinstance(value, bool):
        return value
    raise ValueError(f"{setting.fact} is not valid")


@dataclass(frozen=True)
class ViewDevice:
    """A device of the device view; empty strings are unknown (null).

    settings holds every shown Imager setting by its devices.yaml field,
    such as wifi.ssid, and facts the fact of every other one, such as
    password_set; None when the view doesn't tell, as a view of before
    pi-forge#113 doesn't. Fields the page doesn't know are left out."""

    hostname: str
    image: str
    channel: str
    disk: str
    agent: bool
    valid: bool
    settings: dict = field(default_factory=dict)
    facts: dict = field(default_factory=dict)

    FIELDS = ("hostname", "image", "channel", "disk", "agent", "valid")

    @classmethod
    def from_text(cls, text):
        value = json.loads(text)
        if not isinstance(value, dict) or not set(cls.FIELDS) <= set(value):
            raise ValueError("not a device of the view")
        texts = ("hostname", "image", "channel", "disk")
        for name in texts:
            if value[name] is not None and not isinstance(value[name], str):
                raise ValueError(f"{name} is not a text or null")
        for name in ("agent", "valid"):
            if not isinstance(value[name], bool):
                raise ValueError(f"{name} is not true or false")
        settings = {}
        for path, setting in VIEW_SETTINGS.items():
            top, _, leaf = path.partition(".")
            item = value.get(top)
            if leaf:
                if item is not None and not isinstance(item, dict):
                    raise ValueError(f"{top} is not a mapping or null")
                item = (item or {}).get(leaf)
            settings[path] = _view_setting(setting, item)
        facts = {name: _view_fact(setting, value.get(name)) for name, setting in VIEW_FACTS.items()}
        return cls(**{name: value[name] or "" for name in texts}, agent=value["agent"], valid=value["valid"],
                   settings=settings, facts=facts)


def parse_view(configmap, log):
    """(settings state, {MAC: ViewDevice}) of the device view's ConfigMap.
    The state is missing, invalid or valid, or unknown while the server has
    not written the view."""
    state, devices = "unknown", {}
    for key, text in (configmap.get("data") or {}).items():
        try:
            if key == devices_view.SETTINGS_KEY:
                value = json.loads(text)
                if isinstance(value, dict) and value.get("state") in (devices_view.MISSING, devices_view.INVALID,
                                                                     devices_view.VALID):
                    state = value["state"]
                continue
            mac = key.replace("-", ":")
            if not netinstall_devices.MAC.fullmatch(mac):
                continue
            devices[mac] = ViewDevice.from_text(text)
        except ValueError as error:
            log("view-invalid", key=key[:64], error=str(error))
    return state, devices


@dataclass(frozen=True)
class Report:
    """What the control page reads of an agent's last report.

    A report (netinstall/README.md, The device API) has, each optional:
    image {name, release, commit}, the image identity; model, the board as
    /proc/device-tree/model names it; links [{kind: wired or wifi, up}];
    boot_order, the EEPROM's BOOT_ORDER such as 0xf412; uptime and
    agent_version. Anything else in it is ignored.
    """

    time: str
    image: str = ""
    release: str = ""
    commit: str = ""
    model: str = ""
    wired: bool = False
    wifi: bool = False
    boot_order: str = ""

    @classmethod
    def of(cls, report, reported):
        image = report.get("image") if isinstance(report.get("image"), dict) else {}
        links = [link for link in report.get("links") or [] if isinstance(link, dict)] \
            if isinstance(report.get("links"), list) else []

        def text(value):
            return value if isinstance(value, str) else ""

        def up(kind):
            return any(link.get("kind") == kind and link.get("up") is True for link in links)

        return cls(time=reported, image=text(image.get("name")), release=text(image.get("release")),
                   commit=text(image.get("commit")), model=text(report.get("model")), wired=up(WIRED), wifi=up(WIFI),
                   boot_order=text(report.get("boot_order")))

    @property
    def network_first(self):
        """Whether the boot order starts with network boot; None when unknown."""
        if not BOOT_ORDER.fullmatch(self.boot_order):
            return None
        return int(self.boot_order, 16) & 0xF == NETWORK_BOOT

    @property
    def pi3(self):
        return self.model.startswith(PI3_MODEL) or self.image in netinstall_devices.PI3_IMAGES

    @property
    def links(self):
        """LAN, Wi-Fi, both or none."""
        return {(True, True): "LAN and Wi-Fi", (True, False): "LAN", (False, True): "Wi-Fi"}.get(
            (self.wired, self.wifi), "none")


@dataclass(frozen=True)
class Key:
    """An agent's key, by its fingerprint; never the key itself."""

    fingerprint: str
    hostname: str
    macs: tuple
    enrolled: str
    status: str
    reported: str


@dataclass(frozen=True)
class Running:
    """What a device runs, and where the page learned it: agent or install record."""

    image: str
    release: str
    commit: str
    source: str


@dataclass(frozen=True)
class RolloutView:
    """A rollout as the page shows it: never its token. reason is the
    agent's refusal of "reboot for install", errors those of an invalid
    rollout (which hold no value of it)."""

    state: str
    image: str
    channel: str
    errors: tuple = ()
    reason: str = ""
    # ((label, text), ...) of the settings it sets (rollout_form.describe):
    # the values of the shown ones, never a passphrase or a password.
    settings: tuple = ()

    @property
    def cancellable(self):
        return self.state in CANCELLABLE

    @property
    def replaceable(self):
        return self.state in REPLACEABLE


def rollout_view(rollout, recorded):
    """The RolloutView of the Secret's rollouts.Rollout and the record's
    rollouts.RolloutState for the device (each may be None); None without a
    rollout in the Secret."""
    if rollout is None:
        return None
    values = rollout.values if isinstance(rollout.values, dict) else {}
    image = values.get("image") if isinstance(values.get("image"), str) else ""
    channel = values.get("channel") if isinstance(values.get("channel"), str) else ""
    settings = rollout_form.describe(values)
    if recorded is None or recorded.token_sha256 != rollout.identity:
        # The server has not applied this rollout yet.
        return RolloutView(REQUESTED, image, channel, settings=settings)
    if recorded.state == rollouts.ARMED and recorded.agent is not None:
        if recorded.agent.result == rollouts.ACCEPTED:
            return RolloutView(REBOOTING, image, channel, settings=settings)
        return RolloutView(rollouts.ARMED, image, channel, reason=recorded.agent.reason or "no reason given",
                           settings=settings)
    errors = recorded.errors if recorded.state == rollouts.INVALID else ()
    return RolloutView(recorded.state, image, channel, errors=tuple(errors), settings=settings)


@dataclass(frozen=True)
class Device:
    """A Pi as the page lists it. mac is its key in the device settings, or
    empty for a Pi that only an agent knows, such as one flashed with Imager.
    id names it on the page: its MAC with - for :, or agent- and its
    smallest MAC so. stale says that report, the agent's last, came before
    the device's last install finished: it describes the system that the
    install replaced, so neither running nor reasons use it."""

    id: str
    mac: str
    macs: tuple
    hostname: str
    view: ViewDevice
    keys: tuple
    report: Report
    running: Running
    reasons: tuple
    rollout: RolloutView
    stale: bool = False

    @property
    def installable(self):
        """Whether it can be network installed."""
        return not self.reasons

    @property
    def can_roll_out(self):
        return self.installable and (self.rollout is None or self.rollout.replaceable)

    def wipes_ao(self, image):
        """Whether a rollout of image wipes AO's data: image is an AO image,
        or the device runs one, by the agent, the install record or the
        device settings."""
        return (image in AO_IMAGES or (self.view is not None and self.view.image in AO_IMAGES)
                or (self.running is not None and self.running.image in AO_IMAGES))


def install_reasons(settings_state, view, report, stale=False):
    """Why a device can't be network installed; empty when it can. It can
    when the device view lists it with valid settings, and the agent's last
    report shows a Pi 4 by its model, with its wired link up and its boot
    order network first. A report without a model can't show a Pi 4. stale:
    the agent's last report came before the device's last install, and
    report is None."""
    reasons = []
    if view is None:
        reasons.append("not in the device settings")
    elif not view.valid or settings_state != devices_view.VALID:
        reasons.append("its device settings are not valid")
    if report is None:
        reasons.append("no agent report since its last install" if stale else "no agent report")
        return tuple(reasons)
    if report.pi3:
        reasons.append("a Raspberry Pi 3: network install is for the Pi 4 only")
    elif not report.model:
        # Fail closed: only the board's own model says that it is a Pi 4.
        reasons.append("board model unknown")
    elif not report.model.startswith(PI4_MODEL):
        reasons.append("not a Raspberry Pi 4")
    if not report.wired:
        reasons.append("Wi-Fi only" if report.wifi else "no wired link up")
    if report.network_first is None:
        reasons.append("boot order unknown")
    elif not report.network_first:
        reasons.append("boot order not network first")
    return tuple(reasons)


@dataclass(frozen=True)
class Snapshot:
    """Everything the page shows, read at one time."""

    settings_state: str
    devices: tuple
    pending: tuple

    def device(self, mac):
        return next((device for device in self.devices if device.mac == mac), None)

    def key(self, fingerprint):
        return next((key for device in self.devices for key in device.keys if key.fingerprint == fingerprint),
                    None) or next((key for key in self.pending if key.fingerprint == fingerprint), None)


def _stale(report, entry):
    """Whether report came before the last install that the record holds as
    done: from the system that install wiped. Both are the server's times,
    in the same format."""
    finished = entry.install.finished if entry is not None and entry.done and entry.install is not None else ""
    return bool(report is not None and finished and report.time and report.time < finished)


def _running(report, entry):
    if report is not None and report.image:
        return Running(report.image, report.release, report.commit, "agent")
    if entry is not None and entry.done and entry.install is not None and entry.install.image:
        install = entry.install
        return Running(install.image, install.release, install.commit, "install record")
    return None


def build(settings_state, view, record, agent_map, decisions, rollout_map):
    """The Snapshot of what the objects hold: view {MAC: ViewDevice}, the
    InstallRecord read, agent_map {fingerprint: agents.Agent}, decisions
    {fingerprint: approved or rejected}, rollout_map {MAC: rollouts.Rollout}."""
    keys = {}
    for fingerprint, agent in agent_map.items():
        status = key_status(decisions.get(fingerprint), agent)
        if status == REJECTED:
            # The server drops it at its next round.
            continue
        keys[fingerprint] = Key(fingerprint, agent.hostname, tuple(agent.macs), agent.enrolled, status,
                                agent.reported)

    # The approved keys of each device of the settings, and of every other
    # Pi, which only its agents know: keys that share a MAC are one Pi.
    by_mac = {mac: [] for mac in view}
    others = []
    for fingerprint, key in sorted(keys.items()):
        if key.status != APPROVED:
            continue
        mac = agent_device(agent_map[fingerprint], view)
        if mac in by_mac:
            by_mac[mac].append(key)
            continue
        group = next((group for group in others if set(group[0]) & set(key.macs)), None)
        if group is None:
            others.append((set(key.macs), [key]))
        else:
            group[0].update(key.macs)
            group[1].append(key)

    def report_of(device_keys):
        latest = max((key for key in device_keys if agent_map[key.fingerprint].report is not None and key.reported),
                     key=lambda key: key.reported, default=None)
        return Report.of(agent_map[latest.fingerprint].report, latest.reported) if latest else None

    devices = []
    for mac, device_view in sorted(view.items(), key=lambda item: (item[1].hostname, item[0])):
        device_keys = by_mac[mac]
        report = report_of(device_keys)
        macs = sorted({mac, *(m for key in device_keys for m in key.macs)})
        recorded = record.rollouts.get(mac)
        entry = record.entries.get(mac)
        stale = _stale(report, entry)
        current = None if stale else report
        devices.append(Device(
            id=record_key(mac), mac=mac, macs=tuple(macs), hostname=device_view.hostname, view=device_view,
            keys=tuple(device_keys), report=report, running=_running(current, entry),
            reasons=install_reasons(settings_state, device_view, current, stale),
            rollout=rollout_view(rollout_map.get(mac), recorded), stale=stale))
    for macs, device_keys in sorted(others, key=lambda group: min(group[0])):
        report = report_of(device_keys)
        hostname = max(device_keys, key=lambda key: key.enrolled).hostname
        devices.append(Device(
            id="agent-" + min(macs).replace(":", "-"), mac="", macs=tuple(sorted(macs)), hostname=hostname,
            view=None, keys=tuple(device_keys), report=report, running=_running(report, None),
            reasons=install_reasons(settings_state, None, report), rollout=None))
    pending = tuple(sorted((key for key in keys.values() if key.status == PENDING),
                           key=lambda key: (key.enrolled, key.fingerprint)))
    return Snapshot(settings_state, tuple(devices), pending)


class OnceLog:
    """The log, but a line that repeats one already logged is left out: the
    page reads the objects for every request, and a broken entry would
    otherwise be logged each time."""

    def __init__(self, log, limit=1024):
        self.log, self.limit = log, limit
        self.seen = set()
        self.lock = threading.Lock()

    def __call__(self, event, **fields):
        line = json.dumps({"event": event, **fields}, sort_keys=True, default=str)
        with self.lock:
            if line in self.seen:
                return
            if len(self.seen) >= self.limit:
                self.seen.clear()
            self.seen.add(line)
        self.log(event, **fields)


class ReleaseList:
    """The v* tags of the published releases, newest first, from GitHub
    without credentials, kept for ttl seconds: {tag: image asset names}.
    None when GitHub can't be reached and nothing was read before.

    As Releases does for a release's commit (releases.py), one request
    refreshes the list and the others meanwhile get the list read before:
    nobody waits for GitHub while holding the lock."""

    # After a failed read, try again this many seconds later at most.
    RETRY = 60

    def __init__(self, github, ttl=300, clock=time.monotonic, log=None):
        self.github, self.ttl, self.clock, self.log = github, ttl, clock, log
        self.tags, self.expires = None, None
        self.lock = threading.Lock()

    def get(self):
        with self.lock:
            now = self.clock()
            if self.expires is not None and now < self.expires:
                return self.tags
            # This request refreshes; the others get the last list until it is done.
            self.expires = now + min(self.ttl, self.RETRY)
            cached = self.tags
        try:
            releases = list_releases(self.github)
        except ReleaseError as error:
            if self.log:
                self.log("releases-unavailable", error=str(error))
            return cached
        tags = published_tags(releases)
        with self.lock:
            self.tags, self.expires = tags, self.clock() + self.ttl
        return tags


def published_tags(releases):
    """{tag: image asset names} of the published v* releases of GitHub's list, newest first."""
    published = [release for release in releases
                 if not release.get("draft") and release.get("published_at")
                 and netinstall_devices.CHANNEL.fullmatch(str(release.get("tag_name", "")))
                 and str(release["tag_name"]).startswith("v")]
    published.sort(key=lambda release: (release["published_at"], release.get("id", 0)), reverse=True)
    return {
        release["tag_name"]: frozenset(
            asset["name"] for asset in release.get("assets") or []
            if isinstance(asset, dict) and isinstance(asset.get("name"), str))
        for release in published
    }


@dataclass(frozen=True)
class Confirmation:
    """A rollout's confirmation: the Device, the image of the release its
    channel resolves to (releases.ReleaseImage) and the rollout form for
    that image's manifest entry."""

    device: Device
    release: object
    form: rollout_form.Form


class Control:
    """Reads the objects and carries out the page's actions. user, in each
    action, is the person's Authentik username, for the log.

    releases is the ReleaseList of the channels to choose from; images the
    server's releases.Releases, which resolves a channel to its release and
    reads the manifest entry of each image, and keeps each release for 5
    minutes."""

    def __init__(self, kube, names, releases, log, images):
        self.kube, self.names, self.releases, self.images = kube, names, releases, images
        self.log = log
        self.read_log = OnceLog(log)
        self.record = InstallRecord(kube, names.install_record, self.read_log)
        self.agents = AgentRecord(kube, names.agents, self.read_log)
        self.approvals = Approvals(kube, names.approvals, self.read_log)
        # One action at a time: the page has one replica.
        self.lock = threading.Lock()

    # -------------------------------------------------------------- reading

    def snapshot(self):
        """The Snapshot of the objects now; KubernetesError when the API
        can't tell."""
        return self._read()[0]

    def _read(self):
        """The Snapshot, and the rollouts Secret's object for a write (None
        when it is missing). The Secret holds the install tokens: it never
        leaves this class."""
        settings_state, view = parse_view(self.kube.get_configmap(self.names.devices_view), self.read_log)
        self.record.load()
        self.agents.load()
        decisions = self.approvals.read()
        try:
            secret = self.kube.get_secret(self.names.rollouts)
        except KubernetesError as error:
            if error.status != 404:
                raise
            secret = None
        rollout_map = rollouts.parse(secret, self.read_log) if secret is not None else {}
        return build(settings_state, view, self.record, self.agents.agents, decisions, rollout_map), secret

    def channels(self):
        """The channels a rollout may choose: latest, nightly and the v* tags
        GitHub lists, newest first; and whether GitHub's list is known."""
        tags = self.releases.get()
        return CHANNELS + tuple(tags or ()), tags is not None

    # ---------------------------------------------------------------- keys

    def approve(self, fingerprint, user):
        self._decide(fingerprint, APPROVED, (PENDING,), "approved", user)

    def reject(self, fingerprint, user):
        self._decide(fingerprint, REJECTED, (PENDING,), "rejected", user)

    def forget(self, fingerprint, user):
        """Forget an approved key: the server drops it and refuses it from
        then on, so the device enrolls with a new key."""
        self._decide(fingerprint, REJECTED, (APPROVED,), "forgotten", user)

    def _decide(self, fingerprint, decision, from_status, what, user):
        if not isinstance(fingerprint, str) or not agents.FINGERPRINT.fullmatch(fingerprint):
            raise Refused(HTTPStatus.BAD_REQUEST, "that is not a key fingerprint")
        with self.lock:
            key = self.snapshot().key(fingerprint)
            if key is None or key.status not in from_status:
                raise Refused(HTTPStatus.CONFLICT, f"the key is not {' or '.join(from_status)} any more; reload the page")
            for _ in range(3):
                configmap = self._get(self.kube.get_configmap, self.names.approvals, "ConfigMap")
                configmap["data"] = {**(configmap.get("data") or {}), fingerprint: decision}
                try:
                    self.kube.replace_configmap(configmap)
                except Conflict:
                    continue
                self.log("key", fingerprint=fingerprint, decision=what, user=user, macs=list(key.macs))
                return
            raise Refused(HTTPStatus.CONFLICT, "the approvals kept changing; try again")

    # ------------------------------------------------------------ rollouts

    def check_rollout(self, snapshot, mac, image, channel):
        """The Device that may get a rollout of image from channel; Refused
        with the reason otherwise."""
        device = self.check_device(snapshot, mac)
        self.check_image(image, channel)
        return device

    @staticmethod
    def check_device(snapshot, mac):
        """The Device in the snapshot that may get a rollout now; Refused
        with the reason otherwise. It reads nothing."""
        device = snapshot.device(mac) if isinstance(mac, str) else None
        if device is None:
            raise Refused(HTTPStatus.NOT_FOUND, "no such device in the device settings")
        if not device.installable:
            raise Refused(HTTPStatus.CONFLICT, f"{device.hostname} can't be network installed: "
                                               f"{'; '.join(device.reasons)}")
        if device.rollout is not None and not device.rollout.replaceable:
            if device.rollout.cancellable:
                raise Refused(HTTPStatus.CONFLICT, f"{device.hostname} has a rollout {device.rollout.state}; "
                                                   "cancel it first")
            raise Refused(HTTPStatus.CONFLICT, f"{device.hostname} is installing; wait until it is done or failed")
        return device

    def check_image(self, image, channel):
        """Refused unless image and channel may be rolled out: a v* channel
        must be a published release with the image, in GitHub's list."""
        if image not in IMAGES:
            raise Refused(HTTPStatus.BAD_REQUEST, f"choose one of the images {', '.join(IMAGES)}")
        if not isinstance(channel, str) or not netinstall_devices.CHANNEL.fullmatch(channel):
            raise Refused(HTTPStatus.BAD_REQUEST, "choose a channel: a v* tag, latest or nightly")
        if channel not in CHANNELS:
            tags = self.releases.get()
            if tags is None:
                raise Refused(HTTPStatus.SERVICE_UNAVAILABLE, "GitHub's list of releases can't be read; "
                                                              "choose latest or nightly, or try again later")
            if channel not in tags:
                raise Refused(HTTPStatus.BAD_REQUEST, f"there is no published release {channel}")
            if f"{image}.img.xz" not in tags[channel]:
                raise Refused(HTTPStatus.BAD_REQUEST, f"release {channel} has no {image}")

    def release_image(self, image, channel):
        """The releases.ReleaseImage of the image in the channel's release,
        with its manifest entry. Refused when it can't be read: without the
        entry the page can't tell which settings the image allows, so it
        writes no rollout that the server might refuse later (pi-forge#117).
        503 when trying again may help, 409 otherwise."""
        wanted = netinstall_devices.IMAGES[image]
        try:
            return self.images.image(channel, wanted.asset, wanted.init_format)
        except ReleaseError as error:
            if error.transient:
                raise Refused(HTTPStatus.SERVICE_UNAVAILABLE, (
                    f"the release of {channel} can't be read now, so the page can't tell which settings {image} "
                    "allows, and writes no rollout; try again shortly")) from None
            raise Refused(HTTPStatus.CONFLICT, f"{image} from {channel} can't be installed: {error}") from None

    @staticmethod
    def _confirmation(device, release):
        view = device.view
        form = rollout_form.build(netinstall_devices.release_offer(release), view.settings, view.facts,
                                  release.release_date)
        return Confirmation(device, release, form)

    def confirmation(self, mac, image, channel):
        """The Confirmation of a rollout of image from channel; Refused with
        the reason when the device may not get it, or the release can't be
        read."""
        device = self.check_rollout(self.snapshot(), mac, image, channel)
        return self._confirmation(device, self.release_image(image, channel))

    def start_rollout(self, mac, image, channel, wiped, confirmed_hostname, user, fields=None):
        """Write a new rollout for the device: image, channel, a new
        install_token, which nothing returns, and the settings of the
        rollout form that aren't kept (rollout_form.parse).

        wiped is the person's confirmation that the disk is wiped;
        confirmed_hostname, for the AO images, the device's current host
        name as they typed it. fields are the form's other fields {name:
        text}, checked against the manifest entry of the image in the
        release the channel resolves to now, through the registry's gating
        function as the server checks it (pi-forge#116): a field that the
        entry doesn't allow is refused, and so are settings without a user
        name or a password hash for an entry that declares user_required.
        A login password is hashed as Imager does for the entry's
        release_date, and only its hash written (pi-forge#118). Passphrases
        and password hashes are written and never shown, returned or
        logged; the log names the settings set, and says "password": true
        for a login password.

        The release is resolved before the lock is taken: reading it from
        GitHub may take up to GitHub's timeout, and cancelling a rollout or
        deciding a key must not wait for it. Under the lock, the objects are
        read again and the device checked again, so the rollout is decided
        on the state then."""
        self.check_rollout(self.snapshot(), mac, image, channel)
        release = self.release_image(image, channel)
        with self.lock:
            snapshot, secret = self._read()
            confirmation = self._confirmation(self.check_device(snapshot, mac), release)
            device = confirmation.device
            if not wiped:
                raise Refused(HTTPStatus.BAD_REQUEST, "confirm that the rollout wipes the disk")
            if device.wipes_ao(image) and confirmed_hostname != device.hostname:
                raise Refused(HTTPStatus.BAD_REQUEST, f"type the device's current host name to confirm that "
                                                      f"{AO_DATA} is wiped")
            settings = rollout_form.parse(confirmation.form, fields or {}, self._taken_hostnames(snapshot, secret, mac))
            token = secrets.token_urlsafe(TOKEN_BYTES)
            if not netinstall_devices.INSTALL_TOKEN.fullmatch(token):
                raise RuntimeError("the new install_token does not meet the device settings' rules")
            value = json.dumps({**rollout_form.nest(settings), "image": image, "channel": channel,
                                "install_token": token}, sort_keys=True)
            self._write_rollout(secret, mac, base64.b64encode(value.encode()).decode())
            self.log("rollout-requested", device=mac, hostname=device.hostname, image=image, channel=channel,
                     release=confirmation.release.tag, **rollout_form.logged(settings), user=user)

    def _taken_hostnames(self, snapshot, secret, mac):
        """The host names of the other devices, in the view and in their rollouts."""
        taken = {device.hostname for device in snapshot.devices if device.mac and device.mac != mac}
        for other, rollout in rollouts.parse(secret, self.read_log).items():
            if other != mac and isinstance(rollout.values, dict) and isinstance(rollout.values.get("hostname"), str):
                taken.add(rollout.values["hostname"])
        return taken

    def cancel_rollout(self, mac, user):
        with self.lock:
            snapshot, secret = self._read()
            device = snapshot.device(mac) if isinstance(mac, str) else None
            if device is None or device.rollout is None:
                raise Refused(HTTPStatus.CONFLICT, "the device has no rollout; reload the page")
            if not device.rollout.cancellable:
                raise Refused(HTTPStatus.CONFLICT, f"the rollout is {device.rollout.state}: a rollout can't be "
                                                   "cancelled once it is installing")
            self._write_rollout(secret, mac, None)
            self.log("rollout-cancelled", device=mac, hostname=device.hostname, state=device.rollout.state,
                     user=user)

    def _write_rollout(self, secret, mac, value):
        """Set the device's value in the rollouts Secret's object as it was
        read (None removes it); Refused when someone changed it since."""
        if secret is None:
            raise Refused(HTTPStatus.SERVICE_UNAVAILABLE, f"the Secret {self.names.rollouts} is missing; "
                                                          "the chart creates it")
        secret = dict(secret)
        data = dict(secret.get("data") or {})
        if value is None:
            data.pop(record_key(mac), None)
        else:
            data[record_key(mac)] = value
        secret["data"] = data
        try:
            self.kube.replace_secret(secret)
        except Conflict:
            raise Refused(HTTPStatus.CONFLICT, "the rollouts changed meanwhile; reload the page and try again") \
                from None

    def _get(self, get, name, kind):
        try:
            return get(name)
        except KubernetesError as error:
            if error.status == 404:
                raise Refused(HTTPStatus.SERVICE_UNAVAILABLE, f"the {kind} {name} is missing; the chart creates it") \
                    from None
            raise
