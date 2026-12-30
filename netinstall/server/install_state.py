"""Which device gets an install: the install tokens, the record and the limit.

A device has a pending install when its install_token in the device
settings differs from the one its record holds as done. dnsmasq answers
exactly the devices with a pending install that have attempts left; every
other device gets no answer and boots its own disk.

The install record is the chart's ConfigMap <release>-installed. Each device
has one entry, under its MAC with - for : (ConfigMap keys allow no colon):

    {"token_sha256": "<hex>", "attempts": 2, "done": false, "install": {...}}

It holds the SHA-256 of the token, never the token itself: the ConfigMap is
no Secret, and the token is what proves that a report comes from the
device's installer. Changing the token in the settings starts afresh.

install describes the last attempt, and once it is done, what the device
runs (pi-forge#87):

    {"image": "pi-forge-nixos-ao-rpi4", "channel": "latest",
     "release": "v0.3.1", "commit": "<hex>" or null,
     "image_sha256": "<hex>", "disk": "sd",
     "finished": "2026-12-30T10:38:00Z" or null}

channel is the one the settings asked for, release the tag it resolved to
(nightly for nightly), commit that of the release when GitHub told it, and
image_sha256 the SHA-256 of the .img.xz. finished is the time of the done
report. Entries without install, from older servers, are still valid; so
is a done report for an attempt the record has no install of, which stores
only finished.

An attempt is an install the server handed out (GET /install). It ends
with done, or it failed: the installer reported the failure, or it never
reported and the device asked again. After MAX_ATTEMPTS attempts with one
token that did not end in done, the device gets no answer until its token
changes. The record holds the attempts too, so a pod restart neither
installs a done device again nor gives a failing one new attempts.

done and failed reports change nothing unless they carry the device's
current install token: a LAN peer that knows only the MAC cannot mark a
device installed.
"""
from dataclasses import dataclass, replace
import hashlib
import hmac
from http import HTTPStatus
import json
import re
import threading
import time

from kube_api import Conflict, KubernetesError

MAX_ATTEMPTS = 3
_MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
_KEY = re.compile(r"[0-9a-f]{2}(-[0-9a-f]{2}){5}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def token_sha256(token):
    return hashlib.sha256(token.encode()).hexdigest()


def record_key(mac):
    return mac.replace(":", "-")


@dataclass(frozen=True)
class Install:
    """What an attempt installs; empty strings are unknown (null in JSON)."""

    image: str = ""
    channel: str = ""
    release: str = ""
    commit: str = ""
    image_sha256: str = ""
    disk: str = ""
    finished: str = ""

    FIELDS = ("image", "channel", "release", "commit", "image_sha256", "disk", "finished")

    @classmethod
    def of(cls, device, image):
        """The install of a device's settings with a ReleaseImage."""
        return cls(image=device.image.name, channel=device.channel, release=image.tag, commit=image.commit,
                   image_sha256=image.sha256, disk=device.disk)

    def to_json(self):
        return {name: getattr(self, name) or None for name in self.FIELDS}

    @classmethod
    def from_json(cls, value):
        if not isinstance(value, dict) or set(value) != set(cls.FIELDS):
            raise ValueError("install is not an install of the record")
        for name in cls.FIELDS:
            if value[name] is not None and not (isinstance(value[name], str) and value[name]):
                raise ValueError(f"install.{name} is not a text or null")
        for name, pattern in (("commit", _COMMIT), ("image_sha256", _SHA256), ("finished", _TIME)):
            if value[name] is not None and not pattern.fullmatch(value[name]):
                raise ValueError(f"install.{name} is not valid")
        return cls(**{name: value[name] or "" for name in cls.FIELDS})


@dataclass(frozen=True)
class Entry:
    """A device's install record."""

    token_sha256: str
    attempts: int = 0
    done: bool = False
    install: Install = None

    REQUIRED = ("token_sha256", "attempts", "done")
    OPTIONAL = ("install",)

    def to_text(self):
        value = {"token_sha256": self.token_sha256, "attempts": self.attempts, "done": self.done}
        if self.install is not None:
            value["install"] = self.install.to_json()
        return json.dumps(value, sort_keys=True)

    @classmethod
    def from_text(cls, text):
        """The entry of the ConfigMap's value; ValueError if it is not one."""
        value = json.loads(text)
        if (not isinstance(value, dict) or not set(cls.REQUIRED) <= set(value)
                or not set(value) <= {*cls.REQUIRED, *cls.OPTIONAL}):
            raise ValueError("not an install record entry")
        digest, attempts, done = value["token_sha256"], value["attempts"], value["done"]
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError("token_sha256 is not a SHA-256")
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
            raise ValueError("attempts is not a count")
        if not isinstance(done, bool):
            raise ValueError("done is not true or false")
        install = Install.from_json(value["install"]) if "install" in value else None
        return cls(digest, attempts, done, install)


class InstallRecord:
    """The ConfigMap of the install record, as the server last read or wrote it."""

    def __init__(self, kube, name, log):
        self.kube, self.name, self.log = kube, name, log
        self.loaded = False
        self.entries = {}
        # Devices whose entry is not valid: they get no answer.
        self.invalid = set()
        self._object = None

    def load(self):
        self._apply(self.kube.get_configmap(self.name))

    def _apply(self, configmap):
        entries, invalid = {}, set()
        for key, text in (configmap.get("data") or {}).items():
            if not _KEY.fullmatch(key):
                continue
            mac = key.replace("-", ":")
            try:
                entries[mac] = Entry.from_text(text)
            except ValueError as error:
                invalid.add(mac)
                if mac not in self.invalid:
                    self.log("record-invalid", device=mac, error=str(error))
        self._object, self.entries, self.invalid, self.loaded = configmap, entries, invalid, True

    def update(self, mac, change):
        """Store change(entry or None) as the device's entry.

        When the ConfigMap changed since it was read, it is read again and
        change applied to the new entry.
        """
        for _ in range(3):
            configmap = dict(self._object)
            data = dict(configmap.get("data") or {})
            data[record_key(mac)] = change(self.entries.get(mac)).to_text()
            configmap["data"] = data
            try:
                self._apply(self.kube.replace_configmap(configmap))
                return self.entries[mac]
            except Conflict:
                self.load()
        raise KubernetesError(f"the ConfigMap {self.name} kept changing while it was updated")


class Refused(Exception):
    """The request cannot succeed as it is; text is one line for the installer."""

    def __init__(self, status, text):
        super().__init__(text)
        self.status, self.text = status, text


class Unavailable(Refused):
    """The request may succeed when tried again."""

    def __init__(self, text):
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, text)


# The states of a device.
UNKNOWN = "unknown"
PENDING = "pending"
INSTALLED = "installed"
FAILED = "failed"
INVALID = "invalid"


class Installs:
    """The device settings and the install record, and whom dnsmasq answers."""

    def __init__(self, record, hosts, log, clock=time.time):
        self.record, self.hosts, self.log, self.clock = record, hosts, log, clock
        self.devices = {}
        # (token SHA-256, image SHA-256) of each device's last attempt.
        self.handed = {}
        self.lock = threading.RLock()

    def set_devices(self, devices):
        with self.lock:
            self.devices = dict(devices)
            # A new token, or no device: the attempt it was handed for is over.
            for mac in list(self.handed):
                device = self.devices.get(mac)
                if device is None or token_sha256(device.install_token) != self.handed[mac][0]:
                    del self.handed[mac]
            self.refresh()

    def load_record(self):
        """Read the install record; KubernetesError when that fails."""
        with self.lock:
            self.record.load()
            self.refresh()

    def state(self, mac):
        """(state, attempts with the current token) of a device."""
        with self.lock:
            device = self.devices.get(mac)
            if device is None:
                return UNKNOWN, 0
            if mac in self.record.invalid:
                return INVALID, 0
            entry = self.record.entries.get(mac)
            if entry is None or entry.token_sha256 != token_sha256(device.install_token):
                return PENDING, 0
            if entry.done:
                return INSTALLED, entry.attempts
            if entry.attempts >= MAX_ATTEMPTS:
                return FAILED, entry.attempts
            return PENDING, entry.attempts

    def answering(self):
        """The devices dnsmasq answers: nobody until the record is read."""
        with self.lock:
            if not self.record.loaded:
                return []
            return sorted(mac for mac in self.devices if self.state(mac)[0] == PENDING)

    def refresh(self):
        """Write dnsmasq's file of the devices it answers."""
        with self.lock:
            answering = self.answering()
            if self.hosts.set(answering):
                self.log("answering", devices=answering)

    def wanted_images(self):
        """The images of the devices' last attempts, but for installed devices.

        A device whose last attempt is running is FAILED already: the
        attempt was counted when it started. Its image stays wanted until it
        reports the failure, or its token changes.
        """
        with self.lock:
            return {image for mac, (_, image) in self.handed.items() if self.state(mac)[0] in (PENDING, FAILED)}

    def begin(self, mac):
        """The device's settings, when it may start an install attempt."""
        with self.lock:
            if not self.record.loaded:
                raise Unavailable("the server has not read its install record yet")
            state, attempts = self.state(mac)
            if state == UNKNOWN:
                raise Refused(HTTPStatus.NOT_FOUND, f"{mac} is not in the device settings")
            if state == INVALID:
                raise Refused(HTTPStatus.NOT_FOUND, f"the install record of {mac} is not valid; "
                                                    "fix or remove its entry in the ConfigMap")
            if state == INSTALLED:
                raise Refused(HTTPStatus.NOT_FOUND, f"{mac} is installed with its install_token; "
                                                    "change the token to install it again")
            if state == FAILED:
                raise Refused(HTTPStatus.NOT_FOUND, f"{mac} failed {attempts} install attempts with its "
                                                    "install_token; change the token to try again")
            return self.devices[mac]

    def start(self, mac, device, image):
        """Record an attempt with the settings begin returned and the
        ReleaseImage it installs; its number."""
        with self.lock:
            current = self.begin(mac)
            if current.install_token != device.install_token:
                raise Unavailable("the device settings changed meanwhile; ask again")
            digest = token_sha256(device.install_token)
            install = Install.of(device, image)

            def attempt(entry):
                if entry is None or entry.token_sha256 != digest:
                    return Entry(digest, attempts=1, install=install)
                return replace(entry, attempts=entry.attempts + 1, install=install)

            entry = self._update(mac, attempt)
            self.handed[mac] = (digest, image.sha256)
            self.refresh()
            return entry.attempts

    def _check_token(self, mac, token):
        device = self.devices.get(mac)
        if device is None:
            raise Refused(HTTPStatus.NOT_FOUND, f"{mac} is not in the device settings")
        if not hmac.compare_digest(token.encode(), device.install_token.encode()):
            raise Refused(HTTPStatus.FORBIDDEN, f"the token is not the install token of {mac}")
        return device

    def done(self, mac, token):
        """Record the install as done; False when it already was."""
        with self.lock:
            if not self.record.loaded:
                raise Unavailable("the server has not read its install record yet")
            self._check_token(mac, token)
            digest = token_sha256(token)
            entry = self.record.entries.get(mac)
            if entry is not None and entry.token_sha256 == digest and entry.done:
                return False

            finished = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))

            def finish(entry):
                if entry is None or entry.token_sha256 != digest:
                    return Entry(digest, attempts=1, done=True, install=Install(finished=finished))
                return replace(entry, done=True, install=replace(entry.install or Install(), finished=finished))

            self._update(mac, finish)
            self.refresh()
            return True

    def failed(self, mac, token):
        """Check a failure report's token; the attempts so far with it.

        The attempt was counted when it started, so the report changes
        nothing in the record. After the last attempt, the device's image is
        no longer wanted.
        """
        with self.lock:
            self._check_token(mac, token)
            if self.state(mac)[0] == FAILED:
                self.handed.pop(mac, None)
            entry = self.record.entries.get(mac)
            if entry is None or entry.token_sha256 != token_sha256(token):
                return 0
            return entry.attempts

    def _update(self, mac, change):
        try:
            return self.record.update(mac, change)
        except KubernetesError as error:
            self.log("record-failed", device=mac, error=str(error))
            raise Unavailable("the server cannot update its install record") from None
