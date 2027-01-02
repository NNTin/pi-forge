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

refused, when present, holds why the server last refused the install of
the device's settings with this token: the release its channel resolved to
doesn't allow them (pi-forge#116). The errors name fields and the release,
never a value; the next install handed out, or done, clears them.

proof_sha256 is the SHA-256 of the enrollment proof that the last attempt
handed the device's agent, when its settings enable the agent; it is gone
once the agent used it, or with the next attempt. The proof itself is in
no record and no log.

An attempt is an install the server handed out (GET /install). It ends
with done, or it failed: the installer reported the failure, or it never
reported and the device asked again. After MAX_ATTEMPTS attempts with one
token that did not end in done, the device gets no answer until its token
changes. The record holds the attempts too, so a pod restart neither
installs a done device again nor gives a failing one new attempts.

done and failed reports change nothing unless they carry the device's
current install token: a LAN peer that knows only the MAC cannot mark a
device installed.

A device's settings are those of the device settings, or, while the control
page's rollout for it applies, those with the rollout's image, channel and
install_token (rollouts); the rollout's state is in the record too, under
<key>.rollout.

Before the server hands out an install, it checks the settings against the
release it resolved (netinstall_devices.release_problems): a rollout when
it arms, and every install when GET /install hands it out (pi-forge#116).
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
import netinstall_devices
from releases import ReleaseError
import rollouts
from rollouts import RolloutState

MAX_ATTEMPTS = 3
# A last attempt that has not reported after this many seconds is over: its
# rollout failed. The server forgets running attempts when it restarts.
LAST_ATTEMPT_TIMEOUT = 2 * 3600
# A rollout whose release the server could not reach is checked again after
# this many seconds, and one its release doesn't allow after RELEASE_RECHECK,
# the time the server keeps a release: GitHub's API allows 60 requests an
# hour without credentials, which rounds every few seconds would spend.
RELEASE_RETRY = 60
RELEASE_RECHECK = 300
_MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
_KEY = re.compile(r"[0-9a-f]{2}(-[0-9a-f]{2}){5}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def token_sha256(token):
    return hashlib.sha256(token.encode()).hexdigest()


def record_key(mac):
    return mac.replace(":", "-")


ROLLOUT_SUFFIX = "rollout"


def rollout_key(mac):
    return f"{record_key(mac)}.{ROLLOUT_SUFFIX}"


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


class _Changed(Exception):
    """The entry is not the one use_proof left any more."""


@dataclass(frozen=True)
class UsedProof:
    """An enrollment proof that use_proof used: the device, and its entry as
    use_proof wrote it, without the proof's hash."""

    mac: str
    entry: object


@dataclass(frozen=True)
class Entry:
    """A device's install record."""

    token_sha256: str
    attempts: int = 0
    done: bool = False
    install: Install = None
    # Empty: no enrollment proof is waiting.
    proof_sha256: str = ""
    # Why the release refused the settings' last install, if it did.
    refused: tuple = ()

    REQUIRED = ("token_sha256", "attempts", "done")
    OPTIONAL = ("install", "proof_sha256", "refused")

    def to_text(self):
        value = {"token_sha256": self.token_sha256, "attempts": self.attempts, "done": self.done}
        if self.install is not None:
            value["install"] = self.install.to_json()
        if self.proof_sha256:
            value["proof_sha256"] = self.proof_sha256
        if self.refused:
            value["refused"] = list(self.refused)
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
        proof = value.get("proof_sha256", "")
        if not isinstance(proof, str) or (proof and not _SHA256.fullmatch(proof)):
            raise ValueError("proof_sha256 is not a SHA-256")
        refused = value.get("refused", [])
        if not isinstance(refused, list) or not all(isinstance(error, str) for error in refused):
            raise ValueError("refused is not a list of texts")
        return cls(digest, attempts, done, install, proof, tuple(refused))


class InstallRecord:
    """The ConfigMap of the install record, as the server last read or wrote it.

    It holds each device's Entry under its record key, and the state of its
    rollout (rollouts.RolloutState) under the record key and .rollout.
    """

    def __init__(self, kube, name, log):
        self.kube, self.name, self.log = kube, name, log
        self.loaded = False
        self.entries = {}
        self.rollouts = {}
        # Devices whose entry or rollout state is not valid: they get no answer.
        self.invalid = set()
        self._object = None

    def load(self):
        self._apply(self.kube.get_configmap(self.name))

    def _apply(self, configmap):
        entries, rollout_states, invalid = {}, {}, set()
        for key, text in (configmap.get("data") or {}).items():
            base, _, suffix = key.partition(".")
            if not _KEY.fullmatch(base) or suffix not in ("", ROLLOUT_SUFFIX):
                continue
            mac = base.replace("-", ":")
            try:
                if suffix:
                    rollout_states[mac] = RolloutState.from_text(text)
                else:
                    entries[mac] = Entry.from_text(text)
            except ValueError as error:
                invalid.add(mac)
                if mac not in self.invalid:
                    self.log("record-invalid", device=mac, error=str(error))
        self._object, self.entries, self.rollouts, self.invalid, self.loaded = (
            configmap, entries, rollout_states, invalid, True)

    def update(self, mac, change=None, rollout_change=None):
        """Store change(entry or None) as the device's entry, and
        rollout_change(state or None) as its rollout state (None removes it),
        in one write; the new entry.

        When the ConfigMap changed since it was read, it is read again and
        the changes applied to what it holds then.
        """
        for _ in range(3):
            configmap = dict(self._object)
            data = dict(configmap.get("data") or {})
            if change is not None:
                data[record_key(mac)] = change(self.entries.get(mac)).to_text()
            if rollout_change is not None:
                rollout_state = rollout_change(self.rollouts.get(mac))
                if rollout_state is None:
                    data.pop(rollout_key(mac), None)
                else:
                    data[rollout_key(mac)] = rollout_state.to_text()
            configmap["data"] = data
            try:
                self._apply(self.kube.replace_configmap(configmap))
                return self.entries.get(mac)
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
# Its rollout is not valid: it gets nothing until the rollout is fixed or removed.
ROLLOUT_INVALID = "rollout-invalid"


class Installs:
    """The device settings, the rollouts and the install record, and whom
    dnsmasq answers.

    devices are the settings each device installs: those of the device
    settings, with its rollout merged in while the rollout applies. A
    rollout applies once its state is in the record, for as long as the
    rollouts Secret holds it and the device settings keep the install_token
    they had then. The record's rollout states move with the installs:
    armed while the device is answered, installing once GET /install handed
    out its install, then done or failed; superseded when the device
    settings got a new token, invalid while the merged settings are not
    valid.

    A rollout arms, as a new one or from invalid, only once the release
    its channel resolves to allows its merged settings: check_releases
    resolves the releases that rollouts wait for, without holding the lock,
    and the next sync applies what it found. A release that doesn't allow
    them makes the rollout invalid, and it is checked again after
    RELEASE_RECHECK seconds; one the server can't reach yet leaves it as it
    is (the page shows a new one as requested), and is tried again after
    RELEASE_RETRY seconds. releases resolves a channel's image
    (releases.Releases.image).
    """

    def __init__(self, record, hosts, log, releases, clock=time.time):
        self.record, self.hosts, self.log, self.releases, self.clock = record, hosts, log, releases, clock
        # The device settings, and the rollouts: None until they are read.
        self.settings = {}
        self.rollouts = None
        self.devices = {}
        self.blocked = {}
        # (token SHA-256, image SHA-256, start by clock) of each device's last attempt.
        self.handed = {}
        self.ignored = set()
        # The merged settings of each rollout that waits for its release's
        # check, and what check_releases found, for the sync it runs.
        self.awaiting = {}
        self.release_checks = {}
        # (the merged settings, when to check them again) of each rollout
        # whose release was unreachable or didn't allow them, and why the
        # server couldn't reach it, by device.
        self.next_check = {}
        self.waiting = {}
        self.lock = threading.RLock()

    # ------------------------------------------------------------ inputs

    def set_devices(self, devices):
        with self.lock:
            self.settings = dict(devices)
            self.sync()

    def set_rollouts(self, rollouts_by_mac):
        with self.lock:
            if self.rollouts is None or rollouts_by_mac != self.rollouts:
                self.log("rollouts", devices=sorted(rollouts_by_mac))
            self.rollouts = dict(rollouts_by_mac)
            self.sync()

    def load_record(self):
        """Read the install record; KubernetesError when that fails."""
        with self.lock:
            self.record.load()
            self.sync()

    # ---------------------------------------------------------- rollouts

    def sync(self):
        """Bring the record's rollout states in line with the rollouts, the
        device settings and the installs, and dnsmasq's answers with all of
        them. A write that fails is logged and tried again on the next call."""
        with self.lock:
            if self.record.loaded and self.rollouts is not None:
                for mac in sorted(set(self.record.rollouts) - set(self.rollouts)):
                    # Removed: the device has its settings again.
                    self._set_rollout(mac, None)
                for mac in set(self.next_check) - set(self.rollouts):
                    self.next_check.pop(mac)
                    self.waiting.pop(mac, None)
                for mac, rollout in sorted(self.rollouts.items()):
                    self._sync_rollout(mac, rollout)
                self._derive()
                for mac, recorded in sorted(self.record.rollouts.items()):
                    if not self._applies(mac):
                        continue
                    state = self.state(mac)[0]
                    if recorded.state == rollouts.ARMED and state in (INSTALLED, FAILED):
                        self._set_rollout(mac, replace(recorded, state=rollouts.DONE if state == INSTALLED
                                                       else rollouts.FAILED))
                    elif recorded.state == rollouts.INSTALLING and state == FAILED and not self._running(mac):
                        # The last attempt never reported: the device gets no
                        # more answers, so the rollout failed. A late "done"
                        # still makes it done.
                        self._set_rollout(mac, replace(recorded, state=rollouts.FAILED))
            self._derive()
            self.refresh()

    def _sync_rollout(self, mac, rollout):
        device = self.settings.get(mac)
        if device is None:
            if mac not in self.ignored:
                self.log("rollout-ignored", device=mac, reason="not in the device settings")
                self.ignored.add(mac)
            return
        self.ignored.discard(mac)
        secret_digest = token_sha256(device.install_token)
        recorded = self.record.rollouts.get(mac)
        same = recorded is not None and recorded.token_sha256 == rollout.identity
        if same and recorded.state == rollouts.SUPERSEDED:
            return
        if same and recorded.secret_token_sha256 != secret_digest:
            # The device settings won.
            self._set_rollout(mac, replace(recorded, state=rollouts.SUPERSEDED, errors=()))
            return
        merged, errors = self._rollout_errors(mac, device, rollout)
        errors = tuple(errors)
        arming = not errors and (not same or recorded.state == rollouts.INVALID)
        if arming:
            # It would arm: only if the release it installs allows it.
            errors = self._release_check(mac, merged)
            if errors is None:
                return
        if not same:
            state = rollouts.INVALID if errors else rollouts.ARMED
            written = self._set_rollout(mac, RolloutState(rollout.identity, secret_digest, state, errors))
        elif errors and (recorded.state != rollouts.INVALID or recorded.errors != errors):
            written = self._set_rollout(mac, replace(recorded, state=rollouts.INVALID, errors=errors))
        elif not errors and recorded.state == rollouts.INVALID:
            written = self._set_rollout(mac, replace(recorded, state=rollouts.ARMED, errors=()))
        else:
            written = True
        if arming and (errors or not written):
            # Still not armed: the next round checks its release again.
            self.awaiting[mac] = merged

    def _rollout_errors(self, mac, device, rollout):
        """(the rollout's merged settings or None, why they are not valid),
        as the device settings' check would say: its fields, and a token or
        a hostname that another device's settings or rollout has too."""
        if rollout.too_large:
            return None, [f"rollout {mac}: is larger than {rollouts.MAX_VALUE} bytes; it may hold at most "
                          f"{netinstall_devices.MAX_SSH_KEYS} SSH keys"]
        try:
            merged = netinstall_devices.merge_rollout(device, rollout.values)
        except netinstall_devices.SchemaError as error:
            return None, error.errors
        conflicts = netinstall_devices.rollout_conflicts(
            mac, merged, self.settings, {key: other.values for key, other in (self.rollouts or {}).items()})
        if conflicts:
            return merged, conflicts
        if merged.install_token == device.install_token:
            # The device's entry would count as the rollout's install.
            return merged, [f"rollout {mac}: install_token: the same value as the device settings' own; use a new one"]
        return merged, []

    def _release_check(self, mac, merged):
        """The errors check_releases found for the rollout's merged
        settings, () when their release allows them; None while it has not
        checked them, and then they wait for it."""
        found = self.release_checks.get(mac)
        if found is not None and found[0] == merged:
            return found[1]
        self.awaiting[mac] = merged
        return None

    def check_releases(self):
        """Check the rollouts that wait to arm against the releases their
        channels resolve to, then sync. The releases are resolved without
        the lock: reading one may take GitHub a while."""
        with self.lock:
            now = self.clock()
            due = {mac: merged for mac, merged in self.awaiting.items() if self._due(mac, merged, now)}
            self.awaiting = {}
        found, unreachable = {}, {}
        for mac, merged in sorted(due.items()):
            try:
                image = self.releases.image(merged.channel, merged.image.asset, merged.image.init_format)
            except ReleaseError as error:
                if error.transient:
                    unreachable[mac] = str(error)
                    continue
                found[mac] = (merged, (f"rollout {mac}: image: {merged.image.name} ({merged.channel}): {error}",))
                continue
            found[mac] = (merged, tuple(f"rollout {mac}: {problem}"
                                        for problem in netinstall_devices.release_problems(merged, image)))
        with self.lock:
            for mac, reason in unreachable.items():
                self.next_check[mac] = (due[mac], now + RELEASE_RETRY)
                if self.waiting.get(mac) != reason:
                    self.log("rollout-waiting", device=mac, reason=reason)
                self.waiting[mac] = reason
            for mac, (merged, errors) in found.items():
                self.waiting.pop(mac, None)
                if errors:
                    self.next_check[mac] = (merged, now + RELEASE_RECHECK)
                else:
                    self.next_check.pop(mac, None)
            # What was found applies to this sync only: a later one checks
            # the release again.
            self.release_checks = found
            try:
                self.sync()
            finally:
                self.release_checks = {}

    def _due(self, mac, merged, now):
        """Whether to check the rollout's release now: not while the server
        waits to check these settings again."""
        waiting = self.next_check.get(mac)
        return waiting is None or waiting[0] != merged or waiting[1] <= now

    def refuse(self, mac, device, image, problems):
        """Record that the install of the settings begin returned was
        refused, since the release image it resolved to doesn't allow them
        (problems, from netinstall_devices.release_problems): the rollout
        that applies becomes invalid, or the device settings' record entry
        holds the errors, for the page. Log install-refused; the errors.
        A record that can't be written is logged: the install is refused
        all the same."""
        with self.lock:
            current = self.devices.get(mac)
            unchanged = current is not None and current.install_token == device.install_token
            if self._applies(mac):
                errors = tuple(f"rollout {mac}: {problem}" for problem in problems)
                if unchanged:
                    recorded = self.record.rollouts[mac]
                    self._set_rollout(mac, replace(recorded, state=rollouts.INVALID, errors=errors))
            else:
                errors = tuple(f"device {mac}: {problem}" for problem in problems)
                digest = token_sha256(device.install_token)

                def refused(entry):
                    if entry is None or entry.token_sha256 != digest:
                        return Entry(digest, refused=errors)
                    return replace(entry, refused=errors)

                if unchanged and (self.record.entries.get(mac) is None
                                  or self.record.entries[mac].refused != errors):
                    try:
                        self.record.update(mac, refused)
                    except KubernetesError as error:
                        self.log("record-failed", device=mac, error=str(error))
            self.log("install-refused", device=mac, image=device.image.name, channel=device.channel,
                     release=image.tag, errors=list(errors))
            self._derive()
            self.refresh()
            return errors

    def _running(self, mac):
        """Whether the device's last attempt may still report."""
        handed = self.handed.get(mac)
        return handed is not None and self.clock() - handed[2] < LAST_ATTEMPT_TIMEOUT

    def _applies(self, mac):
        """Whether the device's rollout is in the record and not superseded:
        the rollout, not the device settings, says what the device installs."""
        rollout = (self.rollouts or {}).get(mac)
        recorded = self.record.rollouts.get(mac)
        device = self.settings.get(mac)
        return (rollout is not None and recorded is not None and device is not None
                and recorded.token_sha256 == rollout.identity
                and recorded.secret_token_sha256 == token_sha256(device.install_token)
                and recorded.state != rollouts.SUPERSEDED)

    def _derive(self):
        """The devices' settings, with the rollouts that apply."""
        devices, blocked = {}, {}
        for mac, device in self.settings.items():
            if not self._applies(mac):
                devices[mac] = device
                continue
            recorded = self.record.rollouts[mac]
            try:
                if recorded.state == rollouts.INVALID:
                    raise netinstall_devices.SchemaError(recorded.errors)
                devices[mac] = netinstall_devices.merge_rollout(device, self.rollouts[mac].values)
            except netinstall_devices.SchemaError as error:
                blocked[mac] = error.errors
        self.devices, self.blocked = devices, blocked
        # A new token, or no device: the attempt it was handed for is over.
        for mac in list(self.handed):
            device = self.devices.get(mac)
            if device is None or token_sha256(device.install_token) != self.handed[mac][0]:
                del self.handed[mac]

    def _set_rollout(self, mac, state):
        """Store the device's rollout state (None removes it); False when the record can't."""
        if self.record.rollouts.get(mac) == state:
            return True
        try:
            self.record.update(mac, rollout_change=lambda _: state)
        except KubernetesError as error:
            self.log("record-failed", device=mac, error=str(error))
            return False
        self.log("rollout", device=mac, state=state.state if state else "removed")
        return True

    def _rollout_progress(self, mac, state):
        """The change of a rollout state that an install event makes, or None."""
        if not self._applies(mac):
            return None
        recorded = self.record.rollouts[mac]
        if recorded.state == state:
            return None
        return lambda _: replace(recorded, state=state)

    def rollout_state(self, mac):
        """The state of the device's rollout while it applies, else None."""
        with self.lock:
            return self.record.rollouts[mac].state if self._applies(mac) else None

    # ----------------------------------------------------------- installs

    def state(self, mac):
        """(state, attempts with the current token) of a device."""
        with self.lock:
            if mac in self.blocked:
                return ROLLOUT_INVALID, 0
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
        """The devices dnsmasq answers: nobody until the record and the
        rollouts are read. Without the rollouts, a device that a rollout
        installed would look pending with its older settings."""
        with self.lock:
            if not self.record.loaded or self.rollouts is None:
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
            return {image for mac, (_, image, _) in self.handed.items() if self.state(mac)[0] in (PENDING, FAILED)}

    def begin(self, mac):
        """The device's settings, when it may start an install attempt."""
        with self.lock:
            self._ready()
            state, attempts = self.state(mac)
            if state == UNKNOWN:
                raise Refused(HTTPStatus.NOT_FOUND, f"{mac} is not in the device settings")
            if state == ROLLOUT_INVALID:
                raise Refused(HTTPStatus.NOT_FOUND, f"the rollout of {mac} is not valid; fix or remove it")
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

    def start(self, mac, device, image, proof_sha256=""):
        """Record an attempt with the settings begin returned, the
        ReleaseImage it installs and the SHA-256 of the enrollment proof it
        hands out, if any; its number."""
        with self.lock:
            current = self.begin(mac)
            if current.install_token != device.install_token:
                raise Unavailable("the device settings changed meanwhile; ask again")
            digest = token_sha256(device.install_token)
            install = Install.of(device, image)

            def attempt(entry):
                if entry is None or entry.token_sha256 != digest:
                    return Entry(digest, attempts=1, install=install, proof_sha256=proof_sha256)
                return replace(entry, attempts=entry.attempts + 1, install=install, proof_sha256=proof_sha256,
                               refused=())

            entry = self._update(mac, attempt, self._rollout_progress(mac, rollouts.INSTALLING))
            self.handed[mac] = (digest, image.sha256, self.clock())
            self.refresh()
            return entry.attempts

    def _check_token(self, mac, token):
        device = self.devices.get(mac)
        if device is None:
            raise Refused(HTTPStatus.NOT_FOUND, f"{mac} is not in the device settings")
        if not hmac.compare_digest(token.encode(), device.install_token.encode()):
            raise Refused(HTTPStatus.FORBIDDEN, f"the token is not the install token of {mac}")
        return device

    def _ready(self):
        if not self.record.loaded or self.rollouts is None:
            raise Unavailable("the server has not read its install record and the rollouts yet")

    def done(self, mac, token):
        """Record the install as done; False when it already was."""
        with self.lock:
            self._ready()
            self._check_token(mac, token)
            digest = token_sha256(token)
            entry = self.record.entries.get(mac)
            if entry is not None and entry.token_sha256 == digest and entry.done:
                return False

            finished = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))

            def finish(entry):
                if entry is None or entry.token_sha256 != digest:
                    return Entry(digest, attempts=1, done=True, install=Install(finished=finished))
                return replace(entry, done=True, install=replace(entry.install or Install(), finished=finished),
                               refused=())

            self._update(mac, finish, self._rollout_progress(mac, rollouts.DONE))
            self.refresh()
            return True

    def failed(self, mac, token):
        """Check a failure report's token; the attempts so far with it.

        The attempt was counted when it started, so the report changes
        nothing in the entry. After the last attempt, the device's image is
        no longer wanted, and its rollout failed; before it, the device is
        answered again and its rollout armed.
        """
        with self.lock:
            self._ready()
            self._check_token(mac, token)
            last = self.state(mac)[0] == FAILED
            if last:
                self.handed.pop(mac, None)
            if self._rollout_progress(mac, rollouts.FAILED if last else rollouts.ARMED) is not None:
                # The report itself changes nothing: a failed write is only logged.
                recorded = self.record.rollouts[mac]
                self._set_rollout(mac, replace(recorded, state=rollouts.FAILED if last else rollouts.ARMED))
            entry = self.record.entries.get(mac)
            if entry is None or entry.token_sha256 != token_sha256(token):
                return 0
            return entry.attempts

    def use_proof(self, proof):
        """The UsedProof of the install that handed out the enrollment proof,
        which is then used up; None for a proof no install handed out, or one
        used."""
        with self.lock:
            self._ready()
            digest = token_sha256(proof)
            matches = [mac for mac, entry in sorted(self.record.entries.items())
                       if entry.proof_sha256 and hmac.compare_digest(entry.proof_sha256, digest)]
            if not matches:
                return None
            mac = matches[0]
            entry = self._update(mac, lambda entry: replace(entry, proof_sha256=""))
            return UsedProof(mac, entry)

    def restore_proof(self, used, proof):
        """Give the entry the enrollment proof back that use_proof used, while
        it is still the entry use_proof left: the same attempt, and nothing
        newer, such as another attempt with or without a proof, a new token
        or a report. Unavailable when the record can't be written."""
        digest = token_sha256(proof)

        def restore(entry):
            if entry != used.entry:
                raise _Changed()
            return replace(entry, proof_sha256=digest)

        with self.lock:
            if self.record.entries.get(used.mac) != used.entry:
                return
            try:
                self._update(used.mac, restore)
            except _Changed:
                pass

    def rollout_command(self, mac):
        """The id of the command "reboot for install" for the device: the
        SHA-256 of its rollout's token, while the rollout is armed; else None."""
        with self.lock:
            if self.rollout_state(mac) != rollouts.ARMED:
                return None
            return self.record.rollouts[mac].token_sha256

    def acknowledge(self, mac, command, result, reason, time_text):
        """Record the agent's answer to the command with the rollout; False
        when the command is not that of the device's rollout."""
        with self.lock:
            self._ready()
            if not self._applies(mac) or not hmac.compare_digest(self.record.rollouts[mac].token_sha256, command):
                return False
            answer = rollouts.AgentAnswer(result=result, reason=reason, time=time_text)
            self._update(mac, rollout_change=lambda recorded: replace(recorded, agent=answer))
            return True

    def _update(self, mac, change=None, rollout_change=None):
        try:
            return self.record.update(mac, change, rollout_change)
        except KubernetesError as error:
            self.log("record-failed", device=mac, error=str(error))
            raise Unavailable("the server cannot update its install record") from None
