"""The device API of the pi-forge agents (pi-forge#87), on the HTTP
service's address and port, for LAN clients only:

    GET  /agent/challenge   a one-time challenge; the only unsigned request
    POST /agent/enroll      a device's key, MACs and host name, and an
                            optional enrollment proof
    POST /agent/report      what the device runs: image, board, links, boot
                            order, uptime and agent version
    GET  /agent/commands    the commands for the device: at most "reboot
                            for install"
    POST /agent/commands    the agent's answer to a command

Signatures. Every request but challenge carries the device's ed25519 public
key, a challenge and a signature, in the headers X-Pi-Forge-Key (the 32
bytes of the key in base64), X-Pi-Forge-Challenge and X-Pi-Forge-Signature
(64 bytes in base64), over

    pi-forge-agent-v1\\n<METHOD>\\n<PATH>\\n<SHA-256 of the body, hex>\\n<CHALLENGE>

A challenge is valid for CHALLENGE_TTL seconds by the server's clock, never
the device's (a Pi without internet access may have no NTP, and has no
real-time clock), and for one request: any use takes it, so a replayed or
expired one is refused.

Keys. A key is known by its fingerprint, the SHA-256 of its 32 bytes in
hex. Only approved keys may report and get commands; any other key may only
enroll. A key is approved by the ConfigMap <release>-approvals, which the
control page writes ({fingerprint: "approved" or "rejected"}), or by an
enrollment proof that a network install handed out. A rejection always
wins. The server keeps the keys, pending enrollments and last reports in the
ConfigMap <release>-agents, one key per fingerprint; it drops a rejected key.
Pending keys are capped at MAX_PENDING, new ones are rate-limited, and
bodies are small.

Answers are JSON and unsigned: the LAN is trusted, as for the rest of the
HTTP service (netinstall/README.md, Trust). Nothing secret goes either way
but the proof in enroll, which is never stored or logged: the record holds
its SHA-256 only.
"""
import base64
import binascii
from dataclasses import dataclass, field, replace
import hashlib
from http import HTTPStatus
import json
import re
import secrets
import threading
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from install_state import Refused, Unavailable
from kube_api import Conflict, KubernetesError
import netinstall_devices
import rollouts

PREFIX = "/agent/"
SIGNATURE_CONTEXT = b"pi-forge-agent-v1"
CHALLENGE_TTL = 60
MAX_CHALLENGES = 256
MAX_PENDING = 20
# New enrollments without a valid proof: a burst of ENROLL_BURST, then one
# every ENROLL_INTERVAL seconds.
ENROLL_BURST = 5
ENROLL_INTERVAL = 10.0
# A key's reports are stored at most this often.
REPORT_INTERVAL = 10.0
MAX_BODY = {"enroll": 4 << 10, "report": 8 << 10, "commands": 1 << 10}
MAX_MACS = 8
MAX_PROOF = 128
REBOOT_FOR_INSTALL = "reboot-for-install"
APPROVED, REJECTED, PENDING = "approved", "rejected", "pending"

_MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_PROOF = re.compile(r"[A-Za-z0-9._~-]{22,128}")
_TEXT = re.compile(r"[\x20-\x7e]*")


def utc(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def fingerprint(public_key):
    """The fingerprint of a key's 32 bytes."""
    return hashlib.sha256(public_key).hexdigest()


def signed_message(method, path, body, challenge):
    """What a request's signature covers."""
    return b"\n".join([SIGNATURE_CONTEXT, method.encode(), path.encode(),
                       hashlib.sha256(body).hexdigest().encode(), challenge.encode()])


def new_proof():
    """A one-time enrollment proof: 256 random bits."""
    return secrets.token_urlsafe(32)


def _b64(text, length):
    try:
        value = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return value if len(value) == length else None


# ------------------------------------------------------------ challenges

class Challenges:
    """One-time challenges, valid for ttl seconds by the server's clock."""

    def __init__(self, ttl=CHALLENGE_TTL, limit=MAX_CHALLENGES, clock=time.monotonic):
        self.ttl, self.limit, self.clock = ttl, limit, clock
        self.issued = {}
        self.lock = threading.Lock()

    def issue(self):
        with self.lock:
            now = self.clock()
            self._expire(now)
            while len(self.issued) >= self.limit:
                # The oldest goes first.
                del self.issued[next(iter(self.issued))]
            challenge = secrets.token_urlsafe(32)
            self.issued[challenge] = now + self.ttl
            return challenge

    def take(self, challenge):
        """Whether the challenge was issued and has not expired; it is used up either way."""
        with self.lock:
            expires = self.issued.pop(challenge, None)
            return expires is not None and self.clock() < expires

    def _expire(self, now):
        for challenge in [challenge for challenge, expires in self.issued.items() if expires <= now]:
            del self.issued[challenge]


class RateLimit:
    """A token bucket: burst requests at once, then one every interval seconds."""

    def __init__(self, burst, interval, clock=time.monotonic):
        self.burst, self.interval, self.clock = burst, interval, clock
        self.tokens, self.updated = float(burst), clock()
        self.lock = threading.Lock()

    def allow(self):
        with self.lock:
            now = self.clock()
            self.tokens = min(self.burst, self.tokens + (now - self.updated) / self.interval)
            self.updated = now
            if self.tokens < 1:
                return False
            self.tokens -= 1
            return True


# -------------------------------------------------------------- records

@dataclass(frozen=True)
class Agent:
    """A key as the ConfigMap <release>-agents holds it.

    proof_device is the device whose enrollment proof approved the key;
    report the last report, at reported (the server's time)."""

    public_key: str
    macs: tuple
    hostname: str
    enrolled: str
    proof_device: str = ""
    report: dict = None
    reported: str = ""

    FIELDS = ("public_key", "macs", "hostname", "enrolled", "proof_device", "report", "reported")

    def to_text(self):
        return json.dumps({
            "public_key": self.public_key, "macs": list(self.macs), "hostname": self.hostname,
            "enrolled": self.enrolled, "proof_device": self.proof_device or None, "report": self.report,
            "reported": self.reported or None,
        }, sort_keys=True)

    @classmethod
    def from_text(cls, text):
        value = json.loads(text)
        if not isinstance(value, dict) or set(value) != set(cls.FIELDS):
            raise ValueError("not an agent")
        if _b64(value["public_key"], 32) is None:
            raise ValueError("public_key is not an ed25519 key")
        macs = value["macs"]
        if not isinstance(macs, list) or not all(isinstance(mac, str) and _MAC.fullmatch(mac) for mac in macs):
            raise ValueError("macs is not a list of MACs")
        for name in ("hostname", "enrolled"):
            if not isinstance(value[name], str):
                raise ValueError(f"{name} is not a text")
        for name in ("proof_device", "reported"):
            if value[name] is not None and not isinstance(value[name], str):
                raise ValueError(f"{name} is not a text or null")
        if value["report"] is not None and not isinstance(value["report"], dict):
            raise ValueError("report is not an object or null")
        return cls(value["public_key"], tuple(macs), value["hostname"], value["enrolled"],
                   value["proof_device"] or "", value["report"], value["reported"] or "")


class AgentRecord:
    """The ConfigMap <release>-agents, which only the server writes."""

    def __init__(self, kube, name, log):
        self.kube, self.name, self.log = kube, name, log
        self.loaded = False
        self.agents = {}
        self._object = None

    def load(self):
        configmap = self.kube.get_configmap(self.name)
        agents = {}
        for key, text in (configmap.get("data") or {}).items():
            if not FINGERPRINT.fullmatch(key):
                continue
            try:
                agents[key] = Agent.from_text(text)
            except ValueError as error:
                # Dropped at the next write: the key enrolls again.
                self.log("agents-invalid", key=key, error=str(error))
        self._object, self.agents, self.loaded = configmap, agents, True

    def update(self, key, agent):
        """Store agent under key; None removes it."""
        for _ in range(3):
            configmap = dict(self._object)
            data = {name: value for name, value in (configmap.get("data") or {}).items()
                    if not FINGERPRINT.fullmatch(name) or name in self.agents}
            if agent is None:
                data.pop(key, None)
            else:
                data[key] = agent.to_text()
            configmap["data"] = data
            try:
                self._object = self.kube.replace_configmap(configmap)
            except Conflict:
                self.load()
                continue
            if agent is None:
                self.agents.pop(key, None)
            else:
                self.agents[key] = agent
            return
        raise KubernetesError(f"the ConfigMap {self.name} kept changing while it was updated")


class Approvals:
    """The ConfigMap <release>-approvals that the control page writes:
    {fingerprint: approved or rejected}. A missing ConfigMap approves nothing."""

    def __init__(self, kube, name, log):
        self.kube, self.name, self.log = kube, name, log
        self.ignored = set()

    def read(self):
        """{fingerprint: decision}; KubernetesError when the API can't tell."""
        try:
            configmap = self.kube.get_configmap(self.name)
        except KubernetesError as error:
            if error.status == 404:
                return {}
            raise
        decisions = {}
        for key, value in (configmap.get("data") or {}).items():
            decision = value.strip()
            if FINGERPRINT.fullmatch(key) and decision in (APPROVED, REJECTED):
                decisions[key] = decision
            elif key not in self.ignored:
                self.log("approval-ignored", key=key[:80], reason="not a fingerprint with approved or rejected")
                self.ignored.add(key)
        return decisions


def key_status(decision, agent):
    """approved, rejected or pending: the control page's decision on a key,
    or else approved by an enrollment proof, or else pending (also for an
    unknown key, agent None). The control page shows keys the same way."""
    if decision:
        return decision
    return APPROVED if agent is not None and agent.proof_device else PENDING


def agent_device(agent, known):
    """The device of a key: the one its enrollment proof was for, else the
    one MAC among its MACs that known (the device settings' MACs) holds; or
    None."""
    if agent is None:
        return None
    if agent.proof_device:
        return agent.proof_device
    matches = [mac for mac in agent.macs if mac in known]
    return matches[0] if len(matches) == 1 else None


# ------------------------------------------------------------ the API

@dataclass
class Request:
    """A device API request as the HTTP service read it."""

    method: str
    path: str
    headers: object
    body: bytes = b""
    # For the log; never a secret.
    fields: dict = field(default_factory=dict)


class DeviceApi:
    """The answers of the device API; see the module's description."""

    def __init__(self, agents, approvals, installs, log, clock=time.time, monotonic=time.monotonic):
        self.agents, self.approvals_reader, self.installs, self.log = agents, approvals, installs, log
        self.clock, self.monotonic = clock, monotonic
        self.challenges = Challenges(clock=monotonic)
        self.enrollments = RateLimit(ENROLL_BURST, ENROLL_INTERVAL, clock=monotonic)
        self.approvals = None
        self.last_report = {}
        self.lock = threading.RLock()

    # The watcher's side.

    def load(self):
        """Read the agents' ConfigMap until it is read; KubernetesError when that fails."""
        with self.lock:
            if not self.agents.loaded:
                self.agents.load()

    def set_approvals(self, approvals):
        """Take the approvals the control page wrote, and drop the rejected keys."""
        with self.lock:
            if approvals != self.approvals:
                self.log("approvals", approved=sum(1 for d in approvals.values() if d == APPROVED),
                         rejected=sum(1 for d in approvals.values() if d == REJECTED))
            self.approvals = dict(approvals)
            if self.agents.loaded:
                for key in sorted(self.agents.agents):
                    if self.approvals.get(key) == REJECTED:
                        try:
                            self.agents.update(key, None)
                            self.log("agent-removed", key=key, reason="rejected")
                        except KubernetesError as error:
                            self.log("agents-failed", key=key, error=str(error))

    def status(self, key):
        """approved, rejected or pending (also for an unknown key)."""
        return key_status((self.approvals or {}).get(key), self.agents.agents.get(key))

    def device(self, key):
        """The device of an approved key; see agent_device."""
        return agent_device(self.agents.agents.get(key), self.installs.settings)

    # The requests.

    def handle(self, request):
        """(status, JSON value or None) of a request under /agent/; Refused for a refusal."""
        name = request.path[len(PREFIX):]
        routes = {("GET", "challenge"): self.challenge, ("POST", "enroll"): self.enroll,
                  ("POST", "report"): self.report, ("GET", "commands"): self.commands,
                  ("POST", "commands"): self.answer}
        route = routes.get((request.method, name))
        if route is None:
            if name in {path for _, path in routes}:
                raise Refused(HTTPStatus.METHOD_NOT_ALLOWED, f"{request.method} is not allowed on {request.path}")
            raise Refused(HTTPStatus.NOT_FOUND, "not found")
        if name != "challenge":
            with self.lock:
                if not self.agents.loaded or self.approvals is None:
                    raise Unavailable("the server has not read the agents and the approvals yet")
            request.fields["key"] = self.verify(request)
        with self.lock:
            return route(request)

    def verify(self, request):
        """The fingerprint of the request's key, once its signature checks out."""
        headers = request.headers
        key = _b64(headers.get("X-Pi-Forge-Key", ""), 32)
        signature = _b64(headers.get("X-Pi-Forge-Signature", ""), 64)
        challenge = headers.get("X-Pi-Forge-Challenge", "")
        if key is None or signature is None or not _CHALLENGE.fullmatch(challenge):
            raise Refused(HTTPStatus.UNAUTHORIZED, "the request needs X-Pi-Forge-Key, X-Pi-Forge-Challenge and "
                                                   "X-Pi-Forge-Signature")
        if not self.challenges.take(challenge):
            raise Refused(HTTPStatus.UNAUTHORIZED, "the challenge is unknown, used or expired; get a new one")
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(
                signature, signed_message(request.method, request.path, request.body, challenge))
        except (InvalidSignature, ValueError):
            raise Refused(HTTPStatus.UNAUTHORIZED, "the signature does not match the key") from None
        return fingerprint(key)

    def challenge(self, request):
        return HTTPStatus.OK, {"challenge": self.challenges.issue(), "expires_in": CHALLENGE_TTL}

    def enroll(self, request):
        key = request.fields["key"]
        value = _json(request.body, {"public_key", "macs", "hostname", "proof"}, {"public_key", "macs", "hostname"})
        if value["public_key"] != request.headers.get("X-Pi-Forge-Key"):
            raise Refused(HTTPStatus.BAD_REQUEST, "public_key must be the key of X-Pi-Forge-Key")
        macs = value["macs"]
        if (not isinstance(macs, list) or not 1 <= len(macs) <= MAX_MACS
                or not all(isinstance(mac, str) and _MAC.fullmatch(mac) for mac in macs)):
            raise Refused(HTTPStatus.BAD_REQUEST, f"macs must be 1 to {MAX_MACS} MACs in lower case")
        hostname = value["hostname"]
        if not isinstance(hostname, str) or not netinstall_devices.HOSTNAME.fullmatch(hostname):
            raise Refused(HTTPStatus.BAD_REQUEST, "hostname must be a host name")
        proof = value.get("proof")
        if proof is not None and (not isinstance(proof, str) or not _PROOF.fullmatch(proof)):
            raise Refused(HTTPStatus.BAD_REQUEST, "proof must be the enrollment proof of the install")
        request.fields.update(macs=list(macs), hostname=hostname, proof=proof is not None)

        if self.status(key) == REJECTED:
            request.fields["key_status"] = REJECTED
            return HTTPStatus.FORBIDDEN, {"status": REJECTED}
        current = self.agents.agents.get(key)
        if current is not None and set(macs) != set(current.macs):
            # The MACs choose the device of a key that the control page
            # approved: they are what it approved, so they never change.
            raise Refused(HTTPStatus.CONFLICT, "the MACs of an enrolled key don't change; enroll a new key")
        used = self.installs.use_proof(proof) if proof is not None else None
        proof_device = used.mac if used else None
        if proof is not None:
            request.fields["proof_valid"] = proof_device is not None
        agent = current or Agent(public_key=value["public_key"], macs=(), hostname="", enrolled=utc(self.clock()))
        agent = replace(agent, macs=agent.macs or tuple(macs), hostname=hostname,
                        proof_device=proof_device or agent.proof_device)
        if agent == current:
            # Nothing to write.
            return self._enrolled(request, key)
        if proof_device is None and (current is None or self.status(key) == PENDING):
            # A new key, or a pending key's change, without a proof: each is
            # a write of the agents, so they are capped and rate-limited.
            if current is None:
                pending = sum(1 for other in self.agents.agents if self.status(other) == PENDING)
                if pending >= MAX_PENDING:
                    raise Refused(HTTPStatus.TOO_MANY_REQUESTS, f"{MAX_PENDING} keys are pending already; "
                                                                "approve or reject them first")
            if not self.enrollments.allow():
                raise Refused(HTTPStatus.TOO_MANY_REQUESTS, "too many enrollments at once; try again later")
        try:
            self._store(key, agent)
        except Unavailable:
            if used is not None:
                # The proof was used for a key that isn't stored: give it
                # back, so that the agent's next try is approved by it.
                self._restore_proof(used, proof)
            raise
        return self._enrolled(request, key)

    def _enrolled(self, request, key):
        status = self.status(key)
        request.fields["key_status"] = status
        return HTTPStatus.OK, {"status": status}

    def report(self, request):
        key = self.approved(request)
        value = _json(request.body, set(REPORT_FIELDS), set())
        for name, check in REPORT_FIELDS.items():
            if name in value and not check(value[name]):
                raise Refused(HTTPStatus.BAD_REQUEST, f"{name} is not valid")
        now = self.monotonic()
        last = self.last_report.get(key)
        if last is not None and now - last < REPORT_INTERVAL:
            raise Refused(HTTPStatus.TOO_MANY_REQUESTS, f"one report per {REPORT_INTERVAL:g} s")
        self._store(key, replace(self.agents.agents[key], report=value, reported=utc(self.clock())))
        self.last_report[key] = now
        return HTTPStatus.NO_CONTENT, None

    def commands(self, request):
        key = self.approved(request)
        if request.body:
            raise Refused(HTTPStatus.BAD_REQUEST, "GET /agent/commands has no body")
        device = self.device(key)
        request.fields["device"] = device
        command = self.installs.rollout_command(device) if device else None
        commands = [{"id": command, "command": REBOOT_FOR_INSTALL}] if command else []
        request.fields["commands"] = len(commands)
        return HTTPStatus.OK, {"commands": commands}

    def answer(self, request):
        key = self.approved(request)
        value = _json(request.body, {"id", "result", "reason"}, {"id", "result"})
        command, result, reason = value["id"], value["result"], value.get("reason")
        if not isinstance(command, str) or not FINGERPRINT.fullmatch(command):
            raise Refused(HTTPStatus.BAD_REQUEST, "id must be the id of a command")
        if result not in (rollouts.ACCEPTED, rollouts.REFUSED):
            raise Refused(HTTPStatus.BAD_REQUEST, "result must be accepted or refused")
        if reason is not None and (result != rollouts.REFUSED or not isinstance(reason, str)
                                   or len(reason) > rollouts.MAX_REASON or not _TEXT.fullmatch(reason)):
            raise Refused(HTTPStatus.BAD_REQUEST, f"reason must be up to {rollouts.MAX_REASON} printable ASCII "
                                                  "characters, for a refusal only")
        device = self.device(key)
        request.fields.update(device=device, result=result)
        if device is None or not self.installs.acknowledge(device, command, result, reason or "", utc(self.clock())):
            raise Refused(HTTPStatus.CONFLICT, "the command is not that of the device's rollout")
        return HTTPStatus.NO_CONTENT, None

    def approved(self, request):
        key = request.fields["key"]
        status = self.status(key)
        request.fields["key_status"] = status
        if status != APPROVED or key not in self.agents.agents:
            raise Refused(HTTPStatus.FORBIDDEN, "the key is not approved; enroll it")
        return key

    def _restore_proof(self, used, proof):
        try:
            self.installs.restore_proof(used, proof)
        except Unavailable:
            # Spent then: the key needs the control page's approval.
            self.log("proof-restore-failed", device=used.mac)

    def _store(self, key, agent):
        try:
            self.agents.update(key, agent)
        except KubernetesError as error:
            self.log("agents-failed", key=key, error=str(error))
            raise Unavailable("the server cannot update the agents") from None


def _json(body, allowed, required):
    try:
        value = json.loads(body)
    except ValueError:
        raise Refused(HTTPStatus.BAD_REQUEST, "the body is not JSON") from None
    if not isinstance(value, dict):
        raise Refused(HTTPStatus.BAD_REQUEST, "the body must be a JSON object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise Refused(HTTPStatus.BAD_REQUEST, f"the body has unknown fields: {', '.join(unknown)}")
    missing = sorted(required - set(value))
    if missing:
        raise Refused(HTTPStatus.BAD_REQUEST, f"the body needs {', '.join(missing)}")
    return value


def _text(value, limit=200):
    return isinstance(value, str) and len(value) <= limit and bool(_TEXT.fullmatch(value))


def _scalars(value, limit=16):
    """An object of up to limit short texts, numbers, booleans or nulls."""
    return (isinstance(value, dict) and len(value) <= limit
            and all(_text(name, 64) and (value_ is None or isinstance(value_, (bool, int, float)) or _text(value_))
                    for name, value_ in value.items()))


# What a report may hold, each optional: the image's identity, the board
# (as /proc/device-tree/model names it, which tells a Pi 3 from a Pi 4 for the
# control page), the network links, the boot order, the uptime in seconds
# and the agent's version.
REPORT_FIELDS = {
    "model": lambda value: _text(value, 64),
    "image": _scalars,
    "links": lambda value: isinstance(value, list) and len(value) <= 16 and all(_scalars(link) for link in value),
    "boot_order": lambda value: _text(value, 64),
    "uptime": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0,
    "agent_version": lambda value: _text(value, 64),
}
