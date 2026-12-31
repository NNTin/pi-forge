"""The agent's protocol against the server's own code (pi-forge#89).

testdata/signature.json is the vector that protocol_test.go checks the
agent's signatures against. Here it is checked
against netinstall/server/agents.py: its signed_message, and DeviceApi's
verify of a request signed with it. The fake device API that the agent's
integration and VM tests use is checked too: it is the server's HTTP
service and device API, so it answers as the server does."""
import base64
import hashlib
import json
from pathlib import Path
import sys
import unittest
from urllib import error, request

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "shared"))
sys.path.insert(0, str(HERE.parent / "server"))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

import agents  # noqa: E402
import fake_device_api  # noqa: E402

VECTOR = json.loads((HERE / "testdata/signature.json").read_text(encoding="utf-8"))


class VectorTest(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(VECTOR["seed"]))

    def test_the_messages_and_signatures_are_the_servers(self):
        self.assertGreaterEqual(len(VECTOR["cases"]), 2)
        for case in VECTOR["cases"]:
            with self.subTest(method=case["method"], path=case["path"]):
                message = agents.signed_message(case["method"], case["path"], case["body"].encode(), case["challenge"])
                self.assertEqual(message.decode(), case["message"])
                self.assertEqual(base64.b64encode(self.key.sign(message)).decode(), case["signature"])

    def test_the_key_and_its_fingerprint_are_the_servers(self):
        public = base64.b64decode(VECTOR["public_key"])
        self.assertEqual(agents.fingerprint(public), VECTOR["fingerprint"])
        self.assertEqual(hashlib.sha256(public).hexdigest(), VECTOR["fingerprint"])

    def test_the_server_verifies_a_request_signed_so(self):
        api = fake_device_api.FakeDeviceApi(echo=False).api
        case = VECTOR["cases"][0]
        challenge = api.challenges.issue()
        message = agents.signed_message(case["method"], case["path"], case["body"].encode(), challenge)
        headers = {"X-Pi-Forge-Key": VECTOR["public_key"], "X-Pi-Forge-Challenge": challenge,
                   "X-Pi-Forge-Signature": base64.b64encode(self.key.sign(message)).decode()}
        verified = api.verify(agents.Request(case["method"], case["path"], headers, case["body"].encode()))
        self.assertEqual(verified, VECTOR["fingerprint"])


class FakeDeviceApiTest(unittest.TestCase):
    """The fake answers a signed client as the server does."""

    def setUp(self):
        self.server = fake_device_api.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(VECTOR["seed"]))

    def send(self, method, path, body=None, signed=True):
        data = b"" if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if signed:
            challenge = json.loads(request.urlopen(self.base + "/agent/challenge").read())["challenge"]
            signature = self.key.sign(agents.signed_message(method, path, data, challenge))
            headers.update({"X-Pi-Forge-Key": VECTOR["public_key"], "X-Pi-Forge-Challenge": challenge,
                            "X-Pi-Forge-Signature": base64.b64encode(signature).decode()})
        try:
            answer = request.urlopen(request.Request(self.base + path, data=data if body is not None else None,
                                                     headers=headers, method=method))
        except error.HTTPError as refused:
            answer = refused
        text = answer.read()
        return answer.status, json.loads(text) if text.startswith(b"{") else text.decode()

    def enroll(self, proof=None):
        body = {"public_key": VECTOR["public_key"], "macs": ["dc:a6:32:00:00:01"], "hostname": "pi-forge-example-1"}
        if proof:
            body["proof"] = proof
        return self.send("POST", "/agent/enroll", body)

    def test_a_key_is_pending_until_approved_then_reports(self):
        self.assertEqual(self.enroll(), (200, {"status": "pending"}))
        self.assertEqual(self.send("POST", "/agent/report", {"uptime": 1})[0], 403)
        self.send("POST", "/fake/approve", {"fingerprint": VECTOR["fingerprint"]}, signed=False)
        self.assertEqual(self.enroll(), (200, {"status": "approved"}))
        report = {"agent_version": "0.1.0", "model": "Raspberry Pi 4 Model B Rev 1.1", "uptime": 42,
                  "links": [{"kind": "wired", "name": "eth0", "up": True, "address": "192.168.1.40"}]}
        self.assertEqual(self.send("POST", "/agent/report", report), (204, ""))
        state = self.send("GET", "/fake/state", signed=False)[1]
        self.assertEqual(state["agents"][VECTOR["fingerprint"]]["report"], report)
        self.assertEqual(state["requests"]["POST /agent/report"], 2)

    def test_a_proof_approves_the_key_once(self):
        proof = self.send("POST", "/fake/proof", {"mac": "dc:a6:32:00:00:01"}, signed=False)[1]["proof"]
        self.assertEqual(self.enroll(proof), (200, {"status": "approved"}))
        self.assertEqual(self.send("GET", "/agent/commands"), (200, {"commands": []}))

    def test_an_armed_rollout_is_a_command_and_takes_its_answer(self):
        self.send("POST", "/fake/device", {"mac": "dc:a6:32:00:00:01"}, signed=False)
        self.send("POST", "/fake/approve", {"fingerprint": VECTOR["fingerprint"]}, signed=False)
        self.enroll()
        command = self.send("POST", "/fake/rollout", {"mac": "dc:a6:32:00:00:01", "token": "t" * 43}, signed=False)[1]
        self.assertEqual(self.send("GET", "/agent/commands"),
                         (200, {"commands": [{"id": command["id"], "command": "reboot-for-install"}]}))
        self.assertEqual(self.send("POST", "/agent/commands", {"id": command["id"], "result": "refused",
                                                                "reason": "on Wi-Fi only"})[0], 204)
        self.assertEqual(self.send("GET", "/fake/state", signed=False)[1]["answers"], [
            {"mac": "dc:a6:32:00:00:01", "id": command["id"], "result": "refused", "reason": "on Wi-Fi only"}])
        self.send("POST", "/fake/disarm", {"mac": "dc:a6:32:00:00:01"}, signed=False)
        self.assertEqual(self.send("GET", "/agent/commands"), (200, {"commands": []}))


if __name__ == "__main__":
    unittest.main()
