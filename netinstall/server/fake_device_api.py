#!/usr/bin/env python3
"""The network install server's device API with fakes behind it, for the
tests of the pi-forge agent (pi-forge#89): its integration test, the NixOS VM
test and the Raspberry Pi OS boot test.

    fake_device_api.py ADDRESS PORT

It is the server's own HTTP service (http_service) and device API (agents):
the same challenges, signatures, enrollment rules, report checks and command
answers, byte for byte. Only what is behind them is fake: the Kubernetes
objects are in memory, and the install state is a stand-in that the test
drives under /fake/, which the real server doesn't have:

    GET  /fake/state     {"agents": {fingerprint: agent}, "answers": [...],
                          "requests": {"METHOD PATH": count}}
    POST /fake/approve   {"fingerprint": "...", "decision": "approved"}, as
                         the control page writes <release>-approvals
    POST /fake/device    {"mac": "..."}: a device of the device settings
    POST /fake/proof     {"mac": "..."}: the enrollment proof an install of
                         that device hands out; answers {"proof": "..."}
    POST /fake/rollout   {"mac": "...", "token": "..."}: an armed rollout; its
                         command's id is the SHA-256 of the token
    POST /fake/disarm    {"mac": "..."}: the rollout is no longer armed

It answers every client: it is for tests only, and never part of an image.
"""
import argparse
import copy
from dataclasses import dataclass
from http import HTTPStatus
from http.server import ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import sys
import threading
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "shared"))
sys.path.insert(0, str(HERE))

import agents  # noqa: E402
import http_service  # noqa: E402
from install_state import UsedProof, token_sha256  # noqa: E402
from kube_api import KubernetesError  # noqa: E402

AGENTS, APPROVALS = "netinstall-agents", "netinstall-approvals"


class FakeKube:
    """The ConfigMaps of the device API, in memory."""

    def __init__(self):
        self.configmaps = {AGENTS: {"metadata": {"name": AGENTS, "resourceVersion": "1"}}}
        self.lock = threading.Lock()

    def get_configmap(self, name):
        with self.lock:
            if name not in self.configmaps:
                raise KubernetesError(f"HTTP 404: configmaps {name!r} not found", 404)
            return copy.deepcopy(self.configmaps[name])

    def replace_configmap(self, configmap):
        with self.lock:
            name = configmap["metadata"]["name"]
            stored = copy.deepcopy(configmap)
            version = int(self.configmaps.get(name, {}).get("metadata", {}).get("resourceVersion", "0")) + 1
            stored["metadata"]["resourceVersion"] = str(version)
            self.configmaps[name] = stored
            return copy.deepcopy(stored)


@dataclass
class Answer:
    mac: str
    id: str
    result: str
    reason: str


class FakeInstalls:
    """What the device API asks of the install state (install_state.Installs):
    the device settings' MACs, enrollment proofs and armed rollouts."""

    def __init__(self):
        self.settings = {}
        self.proofs = {}
        self.armed = {}
        self.answers = []

    def use_proof(self, proof):
        mac = self.proofs.pop(token_sha256(proof), None)
        return UsedProof(mac, None) if mac else None

    def restore_proof(self, used, proof):
        self.proofs[token_sha256(proof)] = used.mac

    def rollout_command(self, mac):
        return self.armed.get(mac)

    def acknowledge(self, mac, command, result, reason, time_text):
        if self.armed.get(mac) != command:
            return False
        self.answers.append(Answer(mac, command, result, reason))
        return True


class FakeDeviceApi:
    """echo prints the server's log, one JSON line per event."""

    def __init__(self, echo=True):
        self.echo = echo
        self.kube = FakeKube()
        self.installs = FakeInstalls()
        self.requests = {}
        self.lock = threading.RLock()
        self.api = agents.DeviceApi(agents.AgentRecord(self.kube, AGENTS, self.log),
                                    agents.Approvals(self.kube, APPROVALS, self.log), self.installs, self.log)
        self.api.load()
        self.api.set_approvals(self.api.approvals_reader.read())
        self.app = http_service.App(installs=self.installs, releases=None, cache=None, device_api=self.api,
                                    server="", network=ipaddress.ip_network("0.0.0.0/0"), healthy=lambda: True,
                                    log=self.log)

    def log(self, event, **fields):
        if event == "request":
            with self.lock:
                key = f"{fields.get('method')} {fields.get('path')}"
                self.requests[key] = self.requests.get(key, 0) + 1
        if self.echo:
            print(json.dumps({"event": event, **fields}, default=str), flush=True)

    def state(self):
        with self.lock:
            data = self.kube.get_configmap(AGENTS).get("data") or {}
            return {
                "agents": {key: json.loads(value) for key, value in data.items()},
                "answers": [answer.__dict__ for answer in self.installs.answers],
                "requests": dict(self.requests),
            }

    def control(self, path, value):
        """The answer to a POST under /fake/."""
        with self.lock:
            if path == "/fake/approve":
                approvals = (self.kube.configmaps.get(APPROVALS) or {"metadata": {"name": APPROVALS}})
                approvals = copy.deepcopy(approvals)
                approvals.setdefault("data", {})[value["fingerprint"]] = value.get("decision", agents.APPROVED)
                self.kube.replace_configmap(approvals)
                self.api.set_approvals(self.api.approvals_reader.read())
                return {}
            if path == "/fake/device":
                self.installs.settings[value["mac"]] = {}
                return {}
            if path == "/fake/proof":
                proof = agents.new_proof()
                self.installs.proofs[token_sha256(proof)] = value["mac"]
                return {"proof": proof}
            if path == "/fake/rollout":
                self.installs.armed[value["mac"]] = token_sha256(value["token"])
                return {"id": token_sha256(value["token"])}
            if path == "/fake/disarm":
                self.installs.armed.pop(value["mac"], None)
                return {}
        return None


class Handler(http_service.Handler):
    def route(self, method):
        path = urlsplit(self.path).path
        if not path.startswith("/fake/"):
            return super().route(method)
        fake = self.server.fake
        self.routed = True
        if method == "GET" and path == "/fake/state":
            return self.reply(HTTPStatus.OK, json.dumps(fake.state()).encode(), "application/json")
        if method == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                answer = fake.control(path, json.loads(self.rfile.read(length) or b"{}"))
            except (KeyError, ValueError) as error:
                return self.text(HTTPStatus.BAD_REQUEST, f"bad request: {error}")
            if answer is not None:
                return self.reply(HTTPStatus.OK, json.dumps(answer).encode(), "application/json")
        return self.text(HTTPStatus.NOT_FOUND, "not found")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, fake):
        super().__init__(address, Handler)
        self.fake = fake
        self.app = fake.app


def start(address="127.0.0.1", port=0):
    """A running fake device API, in a thread of its own, that logs nothing."""
    server = Server((address, port), FakeDeviceApi(echo=False))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main(argv):
    parser = argparse.ArgumentParser(description="The device API of the network install server, with fakes behind it.")
    parser.add_argument("address")
    parser.add_argument("port", type=int)
    arguments = parser.parse_args(argv)
    server = Server((arguments.address, arguments.port), FakeDeviceApi())
    print(json.dumps({"event": "listening", "address": arguments.address, "port": server.server_address[1]}),
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
