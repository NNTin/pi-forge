"""agents: the device API's signatures, challenges, keys, enrollment proofs,
reports and commands (pi-forge#87, requirements 5 and 6)."""
import base64
import copy
from http import HTTPStatus
import json
import unittest
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from test_install_state import InstallsFixture, ONE, RECORD, TWO, devices, release_image  # sets the path

import agents  # noqa: E402
from agents import (  # noqa: E402
    AgentRecord, Approvals, Challenges, DeviceApi, RateLimit, Request, fingerprint, signed_message,
)
from install_state import Refused, Unavailable, token_sha256  # noqa: E402
from kube_api import KubernetesError  # noqa: E402
from rollouts import parse  # noqa: E402
from test_rollouts import rollout, secret  # noqa: E402

AGENTS, APPROVALS = "netinstall-agents", "netinstall-approvals"
SERVER = "192.168.1.23:8067"
PROOF = "proof-SECRET-" + "p" * 30
# 2026-12-30T10:38:00Z
NOW = 1798627080


class Device:
    """An agent's key, and the requests it signs."""

    def __init__(self):
        self.private = Ed25519PrivateKey.generate()
        self.raw = self.private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.public_key = base64.b64encode(self.raw).decode()
        self.fingerprint = fingerprint(self.raw)

    def request(self, api, method, name, body=None, challenge=None, sign=None):
        data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        challenge = challenge or api.challenges.issue()
        path = agents.PREFIX + name
        signature = (sign or self.private).sign(signed_message(method, path, data, challenge))
        headers = {"X-Pi-Forge-Key": self.public_key, "X-Pi-Forge-Challenge": challenge,
                   "X-Pi-Forge-Signature": base64.b64encode(signature).decode()}
        return Request(method=method, path=path, headers=headers, body=data)

    def enrollment(self, macs=(ONE,), hostname="pi-forge-example-1", proof=None):
        body = {"public_key": self.public_key, "macs": list(macs), "hostname": hostname}
        if proof is not None:
            body["proof"] = proof
        return body


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class DeviceApiTest(InstallsFixture):
    def setUp(self):
        super().setUp()
        self.kube.configmaps[AGENTS] = {"metadata": {"name": AGENTS, "resourceVersion": "1"}}
        self.monotonic = Clock(1000.0)
        self.api = self.new_api()
        self.device = Device()

    def new_api(self):
        api = DeviceApi(AgentRecord(self.kube, AGENTS, self.log), Approvals(self.kube, APPROVALS, self.log),
                        self.installs, self.log, clock=lambda: NOW, monotonic=self.monotonic)
        api.load()
        api.set_approvals(api.approvals_reader.read())
        return api

    def call(self, request, api=None):
        """(status, value) of the request; a refusal's status and text."""
        try:
            return (api or self.api).handle(request)
        except Refused as refused:
            return refused.status, refused.text

    def send(self, method, name, body=None, device=None, **options):
        device = device or self.device
        return self.call(device.request(self.api, method, name, body, **options))

    def approve(self, *devices, decision="approved"):
        self.kube.configmaps[APPROVALS] = {"metadata": {"name": APPROVALS},
                                           "data": {device.fingerprint: decision for device in devices}}
        self.api.set_approvals(self.api.approvals_reader.read())

    def stored(self, device=None):
        text = self.kube.configmaps[AGENTS].get("data", {}).get((device or self.device).fingerprint)
        return json.loads(text) if text else None

    def tearDown(self):
        # No log line holds a proof, a signature, a challenge or a token.
        text = json.dumps(self.logs)
        for secret_value in (PROOF, "rollout-token-SECRET"):
            self.assertNotIn(secret_value, text)
        self.assertNotIn("X-Pi-Forge-Signature", text)

    # ------------------------------------------------------- signatures

    def test_a_signed_request(self):
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment()), (HTTPStatus.OK, {"status": "pending"}))

    def test_the_signature_covers_method_path_body_and_challenge(self):
        api = self.api
        status, text = self.send("POST", "enroll", self.device.enrollment(), sign=Ed25519PrivateKey.generate())
        self.assertEqual((status, text), (HTTPStatus.UNAUTHORIZED, "the signature does not match the key"))
        # Signed for one thing, sent as another.
        tampered = {
            "body": lambda request: setattr(request, "body", request.body.replace(b"pi-forge-example-1", b"pi-other")),
            "path": lambda request: setattr(request, "path", "/agent/report"),
            "method": lambda request: setattr(request, "method", "GET"),
            "challenge": lambda request: request.headers.update({"X-Pi-Forge-Challenge": api.challenges.issue()}),
        }
        for what, tamper in tampered.items():
            with self.subTest(what):
                request = self.device.request(api, "POST", "enroll", self.device.enrollment())
                tamper(request)
                # A GET of enroll is not even routed.
                expected = HTTPStatus.METHOD_NOT_ALLOWED if what == "method" else HTTPStatus.UNAUTHORIZED
                self.assertEqual(self.call(request)[0], expected)
        self.assertIsNone(self.stored())

    def test_requests_without_a_signature(self):
        request = self.device.request(self.api, "POST", "enroll", self.device.enrollment())
        for header in ("X-Pi-Forge-Key", "X-Pi-Forge-Challenge", "X-Pi-Forge-Signature"):
            with self.subTest(header=header):
                headers = {name: value for name, value in request.headers.items() if name != header}
                status, text = self.call(Request("POST", request.path, headers, request.body))
                self.assertEqual(status, HTTPStatus.UNAUTHORIZED)
        headers = {**request.headers, "X-Pi-Forge-Key": base64.b64encode(b"short").decode()}
        self.assertEqual(self.call(Request("POST", request.path, headers, request.body))[0], HTTPStatus.UNAUTHORIZED)

    def test_a_challenge_is_used_once(self):
        request = self.device.request(self.api, "POST", "enroll", self.device.enrollment())
        self.assertEqual(self.call(request)[0], HTTPStatus.OK)
        # A replay of the same request.
        self.assertEqual(self.call(copy.deepcopy(request)),
                         (HTTPStatus.UNAUTHORIZED, "the challenge is unknown, used or expired; get a new one"))

    def test_a_failed_signature_uses_up_the_challenge(self):
        challenge = self.api.challenges.issue()
        self.send("POST", "enroll", self.device.enrollment(), challenge=challenge, sign=Ed25519PrivateKey.generate())
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(), challenge=challenge)[0],
                         HTTPStatus.UNAUTHORIZED)

    def test_challenges_expire_by_the_servers_clock(self):
        challenge = self.api.challenges.issue()
        self.monotonic.now += agents.CHALLENGE_TTL
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(), challenge=challenge)[0],
                         HTTPStatus.UNAUTHORIZED)
        # Just before the end it is valid; nothing of the device's clock counts.
        challenge = self.api.challenges.issue()
        self.monotonic.now += agents.CHALLENGE_TTL - 1
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(), challenge=challenge)[0], HTTPStatus.OK)

    def test_unknown_challenges(self):
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(), challenge="x" * 43)[0],
                         HTTPStatus.UNAUTHORIZED)

    def test_the_challenge_endpoint(self):
        status, value = self.call(Request("GET", "/agent/challenge", {}))
        self.assertEqual((status, value["expires_in"]), (HTTPStatus.OK, agents.CHALLENGE_TTL))
        self.assertRegex(value["challenge"], r"^[A-Za-z0-9_-]{43}$")

    def test_challenges_are_capped(self):
        challenges = Challenges(ttl=60, limit=3, clock=Clock())
        issued = [challenges.issue() for _ in range(4)]
        self.assertFalse(challenges.take(issued[0]))
        self.assertTrue(all(challenges.take(challenge) for challenge in issued[1:]))

    # ------------------------------------------------------------ keys

    def test_unknown_and_pending_keys_may_only_enroll(self):
        for name, method, body in (("report", "POST", {"uptime": 1}), ("commands", "GET", None),
                                   ("commands", "POST", {"id": "a" * 64, "result": "accepted"})):
            with self.subTest(name=name, method=method):
                self.assertEqual(self.send(method, name, body),
                                 (HTTPStatus.FORBIDDEN, "the key is not approved; enroll it"))
        self.send("POST", "enroll", self.device.enrollment())
        self.assertEqual(self.send("POST", "report", {"uptime": 1})[0], HTTPStatus.FORBIDDEN)

    def test_enroll_stores_a_pending_key(self):
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(macs=(ONE, "b8:27:eb:00:00:01")))[1],
                         {"status": "pending"})
        self.assertEqual(self.stored(), {
            "public_key": self.device.public_key, "macs": [ONE, "b8:27:eb:00:00:01"],
            "hostname": "pi-forge-example-1", "enrolled": "2026-12-30T10:38:00Z", "proof_device": None,
            "report": None, "reported": None})

    def test_approvals_come_from_the_control_page(self):
        self.send("POST", "enroll", self.device.enrollment())
        self.approve(self.device)
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment())[1], {"status": "approved"})
        self.assertEqual(self.send("POST", "report", {"uptime": 5})[0], HTTPStatus.NO_CONTENT)

    def test_a_rejected_key_is_dropped_and_may_not_enroll(self):
        self.send("POST", "enroll", self.device.enrollment())
        self.approve(self.device, decision="rejected")
        self.assertIsNone(self.stored())
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment()), (HTTPStatus.FORBIDDEN, {"status": "rejected"}))
        self.assertIsNone(self.stored())

    def test_bad_approvals_are_ignored(self):
        self.kube.configmaps[APPROVALS] = {"metadata": {"name": APPROVALS},
                                           "data": {"pi-1": "approved", self.device.fingerprint: "maybe"}}
        self.assertEqual(self.api.approvals_reader.read(), {})
        self.assertEqual([line["event"] for line in self.logs if line["event"] == "approval-ignored"],
                         ["approval-ignored", "approval-ignored"])

    def test_pending_keys_are_capped(self):
        self.api.enrollments = RateLimit(100, 1, clock=self.monotonic)
        for _ in range(agents.MAX_PENDING):
            self.assertEqual(self.send_new()[0], HTTPStatus.OK)
        status, text = self.send_new()
        self.assertEqual(status, HTTPStatus.TOO_MANY_REQUESTS)
        self.assertIn("20 keys are pending already", text)
        # A pending key may enroll again; rejecting one frees a place.
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment())[0], HTTPStatus.TOO_MANY_REQUESTS)
        first = next(iter(self.api.agents.agents))
        self.kube.configmaps[APPROVALS] = {"metadata": {"name": APPROVALS}, "data": {first: "rejected"}}
        self.api.set_approvals(self.api.approvals_reader.read())
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment())[0], HTTPStatus.OK)

    def send_new(self):
        device = Device()
        return self.send("POST", "enroll", device.enrollment(), device=device)

    def test_new_keys_are_rate_limited(self):
        for _ in range(agents.ENROLL_BURST):
            self.assertEqual(self.send_new()[0], HTTPStatus.OK)
        self.assertEqual(self.send_new(), (HTTPStatus.TOO_MANY_REQUESTS, "too many enrollments at once; try again later"))
        self.monotonic.now += agents.ENROLL_INTERVAL
        self.assertEqual(self.send_new()[0], HTTPStatus.OK)
        # A key that is known already is not limited.
        self.assertEqual(self.send_new()[0], HTTPStatus.TOO_MANY_REQUESTS)

    def test_re_enrolls_of_pending_keys_are_rate_limited(self):
        # Each changed re-enroll of a pending key writes the agents: limited
        # like new keys. One that changes nothing writes nothing, and isn't.
        self.send("POST", "enroll", self.device.enrollment())
        writes = self.kube.configmaps[AGENTS]["metadata"]["resourceVersion"]
        for _ in range(3 * agents.ENROLL_BURST):
            self.assertEqual(self.send("POST", "enroll", self.device.enrollment())[1], {"status": "pending"})
        self.assertEqual(self.kube.configmaps[AGENTS]["metadata"]["resourceVersion"], writes)
        answers = [self.send("POST", "enroll", self.device.enrollment(hostname=f"pi-forge-{n}"))
                   for n in range(agents.ENROLL_BURST)]
        self.assertEqual([status for status, _ in answers], [HTTPStatus.OK] * (agents.ENROLL_BURST - 1)
                         + [HTTPStatus.TOO_MANY_REQUESTS])
        self.assertEqual(answers[-1][1], "too many enrollments at once; try again later")
        self.assertEqual(self.stored()["hostname"], f"pi-forge-{agents.ENROLL_BURST - 2}")
        self.monotonic.now += agents.ENROLL_INTERVAL
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(hostname="pi-forge-later"))[0],
                         HTTPStatus.OK)
        # An approved key is not limited.
        self.approve(self.device)
        for n in range(2 * agents.ENROLL_BURST):
            self.assertEqual(self.send("POST", "enroll", self.device.enrollment(hostname=f"pi-forge-a{n}"))[1],
                             {"status": "approved"})

    def test_enroll_checks_its_body(self):
        cases = {
            "another key": {**self.device.enrollment(), "public_key": Device().public_key},
            "no MACs": self.device.enrollment(macs=()),
            "a MAC in upper case": self.device.enrollment(macs=("DC:A6:32:00:00:01",)),
            "too many MACs": self.device.enrollment(macs=[f"dc:a6:32:00:00:{n:02x}" for n in range(9)]),
            "no host name": self.device.enrollment(hostname="Not A Host"),
            "a bad proof": self.device.enrollment(proof="x"),
            "an unknown field": {**self.device.enrollment(), "token": "x"},
            "no hostname": {key: value for key, value in self.device.enrollment().items() if key != "hostname"},
        }
        for what, body in cases.items():
            with self.subTest(what):
                self.assertEqual(self.send("POST", "enroll", body)[0], HTTPStatus.BAD_REQUEST)
        self.assertEqual(self.send("POST", "enroll", b"{")[0], HTTPStatus.BAD_REQUEST)
        self.assertIsNone(self.stored())

    def test_unavailable_until_the_agents_and_approvals_are_read(self):
        api = DeviceApi(AgentRecord(self.kube, AGENTS, self.log), Approvals(self.kube, APPROVALS, self.log),
                        self.installs, self.log)
        with self.assertRaises(Unavailable):
            api.handle(self.device.request(api, "POST", "enroll", self.device.enrollment()))
        # The challenge works.
        self.assertEqual(api.handle(Request("GET", "/agent/challenge", {}))[0], HTTPStatus.OK)

    def test_paths_and_methods(self):
        self.assertEqual(self.call(Request("GET", "/agent/enroll", {}))[0], HTTPStatus.METHOD_NOT_ALLOWED)
        self.assertEqual(self.call(Request("GET", "/agent/other", {}))[0], HTTPStatus.NOT_FOUND)
        self.assertEqual(self.call(Request("GET", "/agent/challenge/x", {}))[0], HTTPStatus.NOT_FOUND)

    # ------------------------------------------------- enrollment proof

    def install(self, mac=ONE):
        """What GET /install does for a device with the agent on: its proof."""
        self.installs.set_devices(devices_with_agent())
        device = self.installs.begin(mac)
        self.installs.start(mac, device, release_image(mac, device), proof_sha256=token_sha256(PROOF))
        return device

    def test_a_proof_approves_the_key_for_its_device(self):
        self.install(TWO)
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(macs=(TWO,), proof=PROOF))[1],
                         {"status": "approved"})
        self.assertEqual(self.stored()["proof_device"], TWO)
        # The record kept its hash only, and now not even that.
        self.assertNotIn(PROOF, json.dumps(self.kube.configmaps))
        self.assertNotIn("proof_sha256", self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-02"])
        self.assertEqual(self.send("POST", "report", {"uptime": 1})[0], HTTPStatus.NO_CONTENT)

    def test_a_proof_is_used_once(self):
        self.install()
        self.send("POST", "enroll", self.device.enrollment(proof=PROOF))
        other = Device()
        self.assertEqual(self.send("POST", "enroll", other.enrollment(proof=PROOF), device=other)[1],
                         {"status": "pending"})
        self.assertEqual(self.stored(other)["proof_device"], None)

    def test_a_new_attempt_replaces_the_proof(self):
        device = self.install()
        self.installs.start(ONE, device, release_image(ONE, device), proof_sha256=token_sha256("another-proof-" + "q" * 20))
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[1], {"status": "pending"})

    def test_a_proof_no_install_handed_out(self):
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[1], {"status": "pending"})

    def test_a_rejection_beats_a_proof(self):
        self.install()
        self.send("POST", "enroll", self.device.enrollment(proof=PROOF))
        self.approve(self.device, decision="rejected")
        self.assertEqual(self.send("POST", "report", {"uptime": 1})[0], HTTPStatus.FORBIDDEN)

    def test_a_proof_whose_record_cannot_be_written_is_not_used(self):
        self.install()
        self.kube.failures = 1
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[0],
                         HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[1], {"status": "approved"})

    def test_a_proof_whose_agent_cannot_be_stored_is_given_back(self):
        self.install()
        failure = KubernetesError("HTTP 500: etcdserver: timeout", 500)
        with mock.patch.object(self.api.agents, "update", side_effect=failure):
            self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[0],
                             HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertIsNone(self.stored())
        entry = json.loads(self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01"])
        self.assertEqual(entry["proof_sha256"], token_sha256(PROOF))
        # The agent's next try is approved by it, once.
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[1], {"status": "approved"})
        other = Device()
        self.assertEqual(self.send("POST", "enroll", other.enrollment(proof=PROOF), device=other)[1],
                         {"status": "pending"})

    def test_a_proof_that_cannot_be_given_back_stays_used(self):
        self.install()
        failure = KubernetesError("HTTP 500: etcdserver: timeout", 500)
        with mock.patch.object(self.api.agents, "update", side_effect=failure), \
                mock.patch.object(self.installs, "restore_proof", side_effect=Unavailable("no record")):
            self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[0],
                             HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual([line for line in self.logs if line["event"] == "proof-restore-failed"],
                         [{"event": "proof-restore-failed", "device": ONE}])
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[1], {"status": "pending"})

    def recorded_proof(self, mac=ONE):
        return json.loads(self.kube.configmaps[RECORD]["data"][mac.replace(":", "-")]).get("proof_sha256")

    def test_the_proof_goes_back_to_the_same_attempt_only(self):
        newer = "proof-newer-" + "n" * 30
        plain = devices()
        cases = {
            # A newer attempt with the agent off: its entry has no proof
            # either, and must keep none.
            "a newer attempt without the agent": lambda: self.installs.start(
                ONE, plain[ONE], release_image(ONE, plain[ONE])),
            "a newer attempt with its own proof": lambda: self.installs.start(
                ONE, self.installs.begin(ONE), release_image(ONE, self.installs.begin(ONE)),
                proof_sha256=token_sha256(newer)),
            "the attempt's report": lambda: self.installs.done(ONE, plain[ONE].install_token),
        }
        for what, change in cases.items():
            with self.subTest(what):
                self.kube.configmaps[RECORD]["data"] = {}
                self.installs.load_record()
                self.install()
                used = self.installs.use_proof(PROOF)
                self.assertEqual(used.mac, ONE)
                if what == "a newer attempt without the agent":
                    self.installs.set_devices(plain)
                change()
                expected = self.recorded_proof()
                self.installs.restore_proof(used, PROOF)
                self.assertEqual(self.recorded_proof(), expected)
                self.assertNotEqual(self.recorded_proof(), token_sha256(PROOF))
        # Nothing newer: the same attempt gets it back.
        self.kube.configmaps[RECORD]["data"] = {}
        self.installs.load_record()
        self.install()
        used = self.installs.use_proof(PROOF)
        self.installs.restore_proof(used, PROOF)
        self.assertEqual(self.recorded_proof(), token_sha256(PROOF))

    def test_a_proof_is_not_given_back_onto_an_entry_that_changed_meanwhile(self):
        # The record changed in the ConfigMap after the server read it: the
        # write conflicts, the server reads it again, and sees the change.
        self.install()
        used = self.installs.use_proof(PROOF)
        configmap = self.kube.configmaps[RECORD]
        changed = json.loads(configmap["data"]["dc-a6-32-00-00-01"])
        changed["attempts"] += 1
        configmap["data"]["dc-a6-32-00-00-01"] = json.dumps(changed)
        configmap["metadata"]["resourceVersion"] = str(int(configmap["metadata"]["resourceVersion"]) + 1)
        self.installs.restore_proof(used, PROOF)
        self.assertIsNone(self.recorded_proof())
        self.assertEqual(json.loads(self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01"])["attempts"],
                         changed["attempts"])

    def test_proof_requests_skip_the_rate_limit(self):
        self.api.enrollments = RateLimit(0, 1000, clock=self.monotonic)
        self.install()
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(proof=PROOF))[1], {"status": "approved"})

    # ---------------------------------------------------------- reports

    def approved(self):
        self.send("POST", "enroll", self.device.enrollment())
        self.approve(self.device)

    def test_a_report_is_stored_with_its_time(self):
        self.approved()
        report = {"image": {"name": "pi-forge-nixos-ao-rpi4", "release": "v0.3.1", "commit": "c" * 40},
                  "links": [{"name": "eth0", "kind": "wired", "up": True}, {"name": "wlan0", "kind": "wifi", "up": False}],
                  "boot_order": "0xf21", "uptime": 12.5, "agent_version": "0.1.0",
                  "model": "Raspberry Pi 4 Model B Rev 1.1"}
        self.assertEqual(self.send("POST", "report", report), (HTTPStatus.NO_CONTENT, None))
        self.assertEqual((self.stored()["report"], self.stored()["reported"]), (report, "2026-12-30T10:38:00Z"))

    def test_reports_are_rate_limited(self):
        self.approved()
        self.send("POST", "report", {"uptime": 1})
        self.assertEqual(self.send("POST", "report", {"uptime": 2})[0], HTTPStatus.TOO_MANY_REQUESTS)
        self.monotonic.now += agents.REPORT_INTERVAL
        self.assertEqual(self.send("POST", "report", {"uptime": 3})[0], HTTPStatus.NO_CONTENT)

    def test_reports_are_checked(self):
        self.approved()
        for body in ({"uptime": -1}, {"uptime": True}, {"boot_order": "x" * 65}, {"image": {"name": ["x"]}},
                     {"links": [{"name": "eth0"}] * 17}, {"agent_version": "\n"}, {"model": "x" * 65}, {"secret": "x"}, []):
            with self.subTest(body=body):
                self.assertEqual(self.send("POST", "report", body)[0], HTTPStatus.BAD_REQUEST)
        self.assertIsNone(self.stored()["report"])

    # --------------------------------------------------------- commands

    def armed(self, mac=ONE):
        """An approved key of device mac, which has an armed rollout."""
        self.attempt(mac)
        self.installs.done(mac, devices()[mac].install_token)
        self.rollouts = parse(secret(**{mac: rollout()}), self.log)
        self.installs.set_rollouts(self.rollouts)
        self.installs.check_releases()
        self.send("POST", "enroll", self.device.enrollment(macs=(mac, "b8:27:eb:00:00:01")))
        self.approve(self.device)
        return self.installs.record.rollouts[mac].token_sha256

    def test_reboot_for_install_only_with_an_armed_rollout(self):
        self.approved()
        self.assertEqual(self.send("GET", "commands"), (HTTPStatus.OK, {"commands": []}))
        command = self.armed()
        self.assertEqual(self.send("GET", "commands"),
                         (HTTPStatus.OK, {"commands": [{"id": command, "command": "reboot-for-install"}]}))
        # Installing: no more command.
        self.attempt()
        self.assertEqual(self.send("GET", "commands")[1], {"commands": []})

    def test_no_command_for_a_key_of_no_known_device(self):
        command = self.armed()
        self.assertTrue(command)
        other = Device()
        self.send("POST", "enroll", other.enrollment(macs=("b8:27:eb:00:00:02",)), device=other)
        self.approve(self.device, other)
        self.assertEqual(self.send("GET", "commands", device=other)[1], {"commands": []})

    def test_an_approved_key_cannot_take_another_devices_mac(self):
        # Device 2 has an armed rollout; the key of device 1 is approved.
        self.attempt(TWO)
        self.installs.done(TWO, devices()[TWO].install_token)
        self.rollouts = parse(secret(**{TWO: rollout()}), self.log)
        self.installs.set_rollouts(self.rollouts)
        self.installs.check_releases()
        command = self.installs.record.rollouts[TWO].token_sha256
        self.approved()
        refused = (HTTPStatus.CONFLICT, "the MACs of an enrolled key don't change; enroll a new key")
        for macs in ((TWO,), (ONE, TWO), ("b8:27:eb:00:00:01",)):
            with self.subTest(macs=macs):
                self.assertEqual(self.send("POST", "enroll", self.device.enrollment(macs=macs)), refused)
        self.assertEqual(self.stored()["macs"], [ONE])
        # Neither device 2's command nor its acknowledgement.
        self.assertEqual(self.send("GET", "commands")[1], {"commands": []})
        self.assertEqual(self.send("POST", "commands", {"id": command, "result": "refused", "reason": "no"})[0],
                         HTTPStatus.CONFLICT)
        self.assertNotIn("agent", json.loads(self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-02.rollout"]))
        # The same MACs enroll again, and a pending key's MACs don't change either.
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(macs=(ONE,)))[1], {"status": "approved"})
        other = Device()
        self.send("POST", "enroll", other.enrollment(macs=("b8:27:eb:00:00:02",)), device=other)
        self.assertEqual(self.send("POST", "enroll", other.enrollment(macs=(TWO,)), device=other), refused)

    def test_a_refused_enroll_leaves_the_proof(self):
        self.send("POST", "enroll", self.device.enrollment(macs=("b8:27:eb:00:00:01",)))
        self.install(TWO)
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment(macs=(TWO,), proof=PROOF))[0],
                         HTTPStatus.CONFLICT)
        self.assertIsNone(self.stored()["proof_device"])
        other = Device()
        self.assertEqual(self.send("POST", "enroll", other.enrollment(macs=(TWO,), proof=PROOF), device=other)[1],
                         {"status": "approved"})

    def test_the_answer_is_recorded_with_the_rollout(self):
        command = self.armed()
        self.assertEqual(self.send("POST", "commands", {"id": command, "result": "accepted"}),
                         (HTTPStatus.NO_CONTENT, None))
        state = json.loads(self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"])
        self.assertEqual(state["agent"], {"result": "accepted", "reason": None, "time": "2026-12-30T10:38:00Z"})
        self.assertEqual(state["state"], "armed")
        self.send("POST", "commands", {"id": command, "result": "refused", "reason": "the disk is in use"})
        state = json.loads(self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"])
        self.assertEqual(state["agent"], {"result": "refused", "reason": "the disk is in use",
                                          "time": "2026-12-30T10:38:00Z"})

    def test_answers_are_checked(self):
        command = self.armed()
        for body, status in (({"id": "b" * 64, "result": "accepted"}, HTTPStatus.CONFLICT),
                             ({"id": command, "result": "maybe"}, HTTPStatus.BAD_REQUEST),
                             ({"id": command, "result": "accepted", "reason": "x"}, HTTPStatus.BAD_REQUEST),
                             ({"id": command, "result": "refused", "reason": "x" * 501}, HTTPStatus.BAD_REQUEST),
                             ({"id": "x", "result": "accepted"}, HTTPStatus.BAD_REQUEST)):
            with self.subTest(body=body):
                self.assertEqual(self.send("POST", "commands", body)[0], status)
        self.assertNotIn("agent", json.loads(self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"]))

    def test_get_commands_has_no_body(self):
        self.approved()
        self.assertEqual(self.send("GET", "commands", {"x": 1})[0], HTTPStatus.BAD_REQUEST)

    # ---------------------------------------------------------- records

    def test_the_agents_survive_a_restart(self):
        self.approved()
        self.send("POST", "report", {"uptime": 1})
        api = self.new_api()
        self.assertEqual(api.agents.agents, self.api.agents.agents)
        self.assertEqual(api.status(self.device.fingerprint), "approved")

    def test_a_broken_agent_entry_is_dropped(self):
        self.kube.configmaps[AGENTS]["data"] = {"a" * 64: "{", "other": "kept"}
        self.api = self.new_api()
        self.assertEqual(self.api.agents.agents, {})
        self.assertEqual([line["event"] for line in self.logs if line["event"] == "agents-invalid"], ["agents-invalid"])
        self.send("POST", "enroll", self.device.enrollment())
        self.assertEqual(set(self.kube.configmaps[AGENTS]["data"]), {"other", self.device.fingerprint})

    def test_an_agent_write_that_fails(self):
        self.kube.failures = 1
        self.assertEqual(self.send("POST", "enroll", self.device.enrollment())[0], HTTPStatus.SERVICE_UNAVAILABLE)
        self.assertEqual([line["event"] for line in self.logs if line["event"] == "agents-failed"], ["agents-failed"])

    def test_a_missing_approvals_configmap_approves_nothing(self):
        self.assertEqual(self.api.approvals_reader.read(), {})
        self.kube.failures = 1
        with self.assertRaises(KubernetesError):
            self.api.approvals_reader.read()


def devices_with_agent():
    """The example's devices, with the agent on."""
    from test_install_state import EXAMPLE
    import netinstall_devices
    return netinstall_devices.load(EXAMPLE.replace("  agent:\n    enabled: false", "  agent:\n    enabled: true"))


if __name__ == "__main__":
    unittest.main()
