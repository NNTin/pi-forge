"""Rollouts: the Secret <release>-rollouts that the control page writes
(pi-forge#87), and their state in the install record.

The Secret has one key per device, its MAC with - for : as in the install
record, whose value is a JSON object:

    {"image": "pi-forge-nixos-ao-rpi4", "channel": "v0.3.1", "install_token": "...",
     "wifi": {"ssid": "...", "password": "...", "country": "DE"},
     "ssh": {"enabled": false}, "interfaces": {"i2c": true}}

The server reads it through the Kubernetes API, as it reads the record, so
that a rollout arms within seconds; a missing Secret is no rollouts. For a
device of the device settings, the rollout's three fields replace those of
the settings. It may also give any supported Imager setting, by its field in
devices.yaml (pi-forge#104, pi-forge#113): left out, the settings' own value
stays; a value sets it; false, disabled or null turns it off
(netinstall_devices.merge_rollout). Its hostname, like its install_token,
must not be another device's, in the settings or in their rollouts. A
rollout for any other MAC is ignored and logged. Install_state applies them;
this module only reads them.

A rollout is told apart from the next by the SHA-256 of its install_token:
as in the device settings, changing image or channel without a new token
applies from the device's next install only.

Its state is in the install record under the key <mac>.rollout:

    {"token_sha256": "<hex>", "secret_token_sha256": "<hex>", "state": "armed", "errors": [],
     "agent": {"result": "accepted", "reason": null, "time": "2026-12-30T10:38:00Z"}}

secret_token_sha256 is the SHA-256 of the device settings' install_token
when the server first applied the rollout: once the settings have another
token, they win and the rollout is superseded. errors are those of an
invalid rollout; they never hold a token. agent, when present, is the
device agent's last answer to the command "reboot for install": accepted,
or refused with the reason it gave.
"""
import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import json
import re

from kube_api import KubernetesError

_KEY = re.compile(r"[0-9a-f]{2}(-[0-9a-f]{2}){5}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# The largest value of a rollout, about 16 KiB of SSH keys and 4 KiB for the
# rest: netinstall_devices.MAX_SSH_KEYS (16) keys fit, RSA 4096 keys with
# their comments too, with every other setting at its longest. A larger
# value is no rollout (values None), which merge_rollout refuses.
MAX_VALUE = 20 * 1024

# The states of a rollout.
ARMED = "armed"              # the server answers the device's network boot
INSTALLING = "installing"    # GET /install handed out its install
DONE = "done"                # the installer reported done
FAILED = "failed"            # every attempt failed: no more answers
SUPERSEDED = "superseded"    # the device settings got a new install_token
INVALID = "invalid"          # its merged settings are not valid: the device gets nothing
STATES = (ARMED, INSTALLING, DONE, FAILED, SUPERSEDED, INVALID)


@dataclass(frozen=True)
class Rollout:
    """One rollout as the Secret holds it. values is the decoded JSON, which
    netinstall_devices.merge_rollout checks; identity is the SHA-256 of its
    install_token, or of the whole value when that has none."""

    mac: str
    values: object = field(repr=False)
    identity: str
    # Its value is larger than MAX_VALUE, so values is None.
    too_large: bool = False


def parse(secret, log):
    """{MAC: Rollout} of the Secret's object (None: no Secret, no rollouts).
    A key that is no MAC is logged and ignored; a value that is no small
    JSON object has values None, which merge_rollout refuses, and one larger
    than MAX_VALUE is too_large."""
    rollouts = {}
    for key, encoded in ((secret or {}).get("data") or {}).items():
        if not _KEY.fullmatch(key):
            log("rollout-ignored", key=key[:64], reason="the key is not a MAC with - for :")
            continue
        mac = key.replace("-", ":")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raw = b""
        values = None
        if 0 < len(raw) <= MAX_VALUE:
            try:
                values = json.loads(raw)
            except ValueError:
                values = None
        token = values.get("install_token") if isinstance(values, dict) else None
        identity = hashlib.sha256(token.encode() if isinstance(token, str) else raw).hexdigest()
        rollouts[mac] = Rollout(mac=mac, values=values, identity=identity, too_large=len(raw) > MAX_VALUE)
    return rollouts


class RolloutsSecret:
    """The Secret of the rollouts, read through the API."""

    def __init__(self, kube, name, log):
        self.kube, self.name, self.log = kube, name, log

    def read(self):
        """{MAC: Rollout}; KubernetesError when the API can't tell."""
        try:
            secret = self.kube.get_secret(self.name)
        except KubernetesError as error:
            if error.status == 404:
                return {}
            raise
        return parse(secret, self.log)


ACCEPTED, REFUSED = "accepted", "refused"
MAX_REASON = 500
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


@dataclass(frozen=True)
class AgentAnswer:
    """The agent's answer to the command of a rollout; reason only when refused."""

    result: str
    reason: str
    time: str

    def to_json(self):
        return {"result": self.result, "reason": self.reason or None, "time": self.time}

    @classmethod
    def from_json(cls, value):
        if not isinstance(value, dict) or set(value) != {"result", "reason", "time"}:
            raise ValueError("agent is not an answer of the agent")
        if value["result"] not in (ACCEPTED, REFUSED):
            raise ValueError("agent.result is not accepted or refused")
        reason = value["reason"]
        if reason is not None and not (isinstance(reason, str) and len(reason) <= MAX_REASON):
            raise ValueError("agent.reason is not a text or null")
        if not isinstance(value["time"], str) or not _TIME.fullmatch(value["time"]):
            raise ValueError("agent.time is not a time")
        return cls(value["result"], reason or "", value["time"])


@dataclass(frozen=True)
class RolloutState:
    """A rollout's state in the install record."""

    token_sha256: str
    secret_token_sha256: str
    state: str
    errors: tuple = ()
    agent: AgentAnswer = None

    def to_text(self):
        value = {"token_sha256": self.token_sha256, "secret_token_sha256": self.secret_token_sha256,
                 "state": self.state, "errors": list(self.errors)}
        if self.agent is not None:
            value["agent"] = self.agent.to_json()
        return json.dumps(value, sort_keys=True)

    @classmethod
    def from_text(cls, text):
        """The state of the ConfigMap's value; ValueError if it is not one."""
        value = json.loads(text)
        required = {"token_sha256", "secret_token_sha256", "state", "errors"}
        if not isinstance(value, dict) or not required <= set(value) <= required | {"agent"}:
            raise ValueError("not a rollout state")
        for name in ("token_sha256", "secret_token_sha256"):
            if not isinstance(value[name], str) or not _SHA256.fullmatch(value[name]):
                raise ValueError(f"{name} is not a SHA-256")
        if value["state"] not in STATES:
            raise ValueError("state is not a rollout state")
        errors = value["errors"]
        if not isinstance(errors, list) or not all(isinstance(error, str) for error in errors):
            raise ValueError("errors is not a list of texts")
        agent = AgentAnswer.from_json(value["agent"]) if "agent" in value else None
        return cls(value["token_sha256"], value["secret_token_sha256"], value["state"], tuple(errors), agent)
