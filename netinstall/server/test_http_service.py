"""http_service: the installer's side of the pod, end to end against the fakes."""
import base64
from contextlib import redirect_stderr
import hashlib
import io
import ipaddress
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "shared"))

import dnsmasq_config  # noqa: E402
import fake_services  # noqa: E402
import agents  # noqa: E402
from agents import AgentRecord, Approvals, DeviceApi  # noqa: E402
from http_service import App, Server  # noqa: E402
from image_cache import ImageCache  # noqa: E402
from install_state import InstallRecord, Installs, token_sha256  # noqa: E402
from kube_api import Kubernetes  # noqa: E402
import netinstall_devices  # noqa: E402
from releases import GitHub, Releases  # noqa: E402
from rollouts import RolloutsSecret  # noqa: E402
from test_install_state import PASSWORD_HASH, with_password  # noqa: E402

# With a login password: the manifests declare user_required.
EXAMPLE = with_password((ROOT / "netinstall" / "devices.example.yaml").read_text(encoding="utf-8"))
ONE, TWO = "dc:a6:32:00:00:01", "dc:a6:32:00:00:02"
TOKEN_ONE = "placeholder-token-000000000001"
RECORD = "netinstall-installed"
AGENTS, APPROVALS = "netinstall-agents", "netinstall-approvals"
SERVER = "192.168.1.23:8067"
# Device 1 installs pi-forge-nixos-ao-rpi4 from latest, device 2
# pi-forge-emeet from nightly (netinstall/devices.example.yaml).
NIXOS, EMEET = "pi-forge-nixos-ao-rpi4.img.xz", "pi-forge-emeet.img.xz"
IMAGES = {NIXOS: b"nixos image " * 50000, EMEET: b"emeet image " * 1000}
# What no log line may hold: the example's secret values.
ROLLOUT_TOKEN = "rollout-token-SECRET-0000001"
SECRETS = (TOKEN_ONE, "placeholder-token-000000000002", "example-passphrase", "Example network",
           "AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", ROLLOUT_TOKEN, PASSWORD_HASH)


class HttpServiceFixture(unittest.TestCase):
    """The HTTP service against the fakes; no tests of its own."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.fakes = fake_services.Fakes()
        self.fakes.releases = [
            fake_services.pi_forge_release("v0.3.1", IMAGES, "2026-12-29T13:34:59Z", id=1),
            fake_services.pi_forge_release("nightly", IMAGES, "2026-12-30T03:00:00Z", id=2),
        ]
        self.fakes.add_configmap(RECORD)
        fakes_server = fake_services.start(self.fakes)
        self.addCleanup(fake_services.stop, fakes_server)
        token = self.temp / "token"
        token.write_text(fake_services.TOKEN + "\n")
        kube = Kubernetes(self.fakes.base_url, token, None, fake_services.NAMESPACE)
        self.rollouts = RolloutsSecret(kube, "netinstall-rollouts", self.log)

        self.lines = []
        self.lines_lock = threading.Lock()
        self.hosts = dnsmasq_config.Hosts(self.temp / "install-hosts", self.log)
        self.hosts.set(())
        self.hosts.started(lambda: None)
        github = GitHub(self.fakes.base_url, "NNTin/pi-forge")
        self.now = 0
        self.releases = Releases(github, clock=lambda: self.now, log=self.log)
        self.installs = Installs(InstallRecord(kube, RECORD, self.log), self.hosts, self.log, self.releases)
        self.installs.load_record()
        self.installs.set_rollouts({})
        self.installs.set_devices(netinstall_devices.load(EXAMPLE))
        self.cache = ImageCache(self.temp / "images", 10 << 20, github.open, self.log)
        self.cache.wipe()
        self.healthy = True
        self.fakes.add_configmap(AGENTS)
        self.device_api = DeviceApi(AgentRecord(kube, AGENTS, self.log), Approvals(kube, APPROVALS, self.log),
                                    self.installs, self.log)
        self.device_api.load()
        self.device_api.set_approvals(self.device_api.approvals_reader.read())
        self.app = App(self.installs, self.releases, self.cache, self.device_api, SERVER,
                       ipaddress.IPv4Network("127.0.0.0/8"), lambda: self.healthy, self.log)
        self.httpd = Server(("127.0.0.1", 0), self.app)
        self.addCleanup(self.httpd.server_close)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        # Secret values never appear in the log, nor in the record.
        text = "\n".join(self.lines)
        records = json.dumps(self.fakes.configmaps)
        for secret in SECRETS:
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, records)

    def log(self, event, **fields):
        with self.lines_lock:
            self.lines.append(json.dumps({"event": event, **fields}))

    def requests(self):
        return [line for line in map(json.loads, self.lines) if line["event"] == "request"]

    def call(self, path, body=None, content_type="application/json"):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        request = urllib.request.Request(self.base + path, data=data, method="GET" if data is None else "POST")
        if data is not None:
            request.add_header("Content-Type", content_type)
        logged = len(self.requests())
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                result = response.status, response.read(), response.headers
        except urllib.error.HTTPError as error:
            result = error.code, error.read(), error.headers
        # The server logs a request once it has answered it.
        for _ in range(500):
            if path == "/healthz" or len(self.requests()) > logged:
                break
            time.sleep(0.01)
        return result

    def install(self, mac=ONE):
        status, body, headers = self.call(f"/install?mac={mac}&serial=10000000ad0e968c")
        return status, json.loads(body) if status == 200 else body.decode()



class HttpServiceTest(HttpServiceFixture):
    def test_health_follows_dnsmasq(self):
        self.assertEqual(self.call("/healthz")[:2], (200, b"ok\n"))
        self.healthy = False
        self.assertEqual(self.call("/healthz")[0], 503)
        # Health checks are not logged.
        self.assertEqual(self.requests(), [])

    def test_an_install_from_start_to_done(self):
        status, install = self.install()
        self.assertEqual(status, 200)
        device = netinstall_devices.load(EXAMPLE)[ONE]
        extract_sha256, extract_size = fake_services.extract_of(IMAGES[NIXOS])
        self.assertEqual(install, {
            "token": TOKEN_ONE,
            "image": {"url": f"/images/{hashlib.sha256(IMAGES[NIXOS]).hexdigest()}/{NIXOS}?mac={ONE}",
                      "extract_sha256": extract_sha256, "extract_size": extract_size},
            "disk": "sd",
            "cloud_init": device.cloud_init(),
            "cmdline_append": device.cmdline_append(),
        })
        self.assertEqual(set(install["cloud_init"]), {"user-data", "network-config"})
        # The example's device 1 sets its Wi-Fi country, which Imager appends to cmdline.txt.
        self.assertRegex(install["cmdline_append"], r"^ cfg80211\.ieee80211_regdom=[A-Za-z]{2}$")
        line = self.requests()[-1]
        self.assertEqual((line["status"], line["device"], line["serial"], line["release"], line["attempt"]),
                         (200, ONE, "10000000ad0e968c", "v0.3.1", 1))

        status, image, headers = self.call(install["image"]["url"])
        self.assertEqual((status, image), (200, IMAGES[NIXOS]))
        self.assertEqual(headers["Content-Length"], str(len(IMAGES[NIXOS])))
        line = self.requests()[-1]
        self.assertEqual((line["device"], line["image"], line["complete"]), (ONE, NIXOS, True))

        self.assertEqual(self.call("/install/done", {"mac": ONE, "serial": "10000000ad0e968c", "token": TOKEN_ONE})[0], 204)
        self.assertTrue(self.requests()[-1]["recorded"])
        record = json.loads(self.fakes.configmaps[RECORD]["data"]["dc-a6-32-00-00-01"])
        self.assertEqual(record, {"token_sha256": token_sha256(TOKEN_ONE), "attempts": 1, "done": True, "install": {
            "image": "pi-forge-nixos-ao-rpi4", "channel": "latest", "release": "v0.3.1",
            "commit": fake_services.commit_of("v0.3.1"), "image_sha256": hashlib.sha256(IMAGES[NIXOS]).hexdigest(),
            "disk": "sd", "finished": record["install"]["finished"]}})
        self.assertRegex(record["install"]["finished"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(self.hosts.path.read_text(), f"{TWO},set:pi-forge-install\n")

        status, text = self.install()
        self.assertEqual(status, 404)
        self.assertIn("installed", text)

    def test_a_rollout_from_the_secret_to_done(self):
        # Device 1 is installed with its settings ...
        self.install()
        self.call("/install/done", {"mac": ONE, "token": TOKEN_ONE})
        self.assertEqual(self.install()[0], 404)
        # ... when the control page rolls out pi-forge-emeet from nightly.
        self.fakes.set_secret("netinstall-rollouts", {"dc-a6-32-00-00-01": json.dumps(
            {"image": "pi-forge-emeet", "channel": "nightly", "install_token": ROLLOUT_TOKEN}).encode()})
        self.installs.set_rollouts(self.rollouts.read())
        self.installs.check_releases()
        status, install = self.install()
        self.assertEqual(status, 200)
        self.assertEqual((install["token"], install["disk"]), (ROLLOUT_TOKEN, "sd"))
        self.assertTrue(install["image"]["url"].endswith(f"/{EMEET}?mac={ONE}"))
        # The cloud-init files are those of the settings, for Raspberry Pi OS.
        self.assertIn("pi-forge-example-1", install["cloud_init"]["user-data"])
        self.assertEqual(self.requests()[-1]["release"], "nightly")
        state = json.loads(self.fakes.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"])
        self.assertEqual(state["state"], "installing")
        # Only the rollout's token is the install's now.
        self.assertEqual(self.call("/install/done", {"mac": ONE, "token": TOKEN_ONE})[0], 403)
        self.assertEqual(self.call("/install/done", {"mac": ONE, "token": ROLLOUT_TOKEN})[0], 204)
        state = json.loads(self.fakes.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"])
        self.assertEqual(state["state"], "done")
        record = json.loads(self.fakes.configmaps[RECORD]["data"]["dc-a6-32-00-00-01"])
        self.assertEqual((record["install"]["image"], record["install"]["channel"]), ("pi-forge-emeet", "nightly"))
        self.assertNotIn(ROLLOUT_TOKEN, json.dumps(self.fakes.configmaps))

    def nightly(self, **manifest):
        """Publish a new nightly whose manifests are changed as given, and let the old one expire."""
        self.fakes.releases[1] = fake_services.pi_forge_release("nightly", IMAGES, "2026-12-31T03:00:00Z", id=3,
                                                                **manifest)
        self.now += 301

    def record(self, mac):
        return json.loads(self.fakes.configmaps[RECORD]["data"][mac.replace(":", "-")])

    def test_a_nightly_that_loses_a_capability_between_arm_and_install(self):
        # pi-forge#116: device 1 is installed; a rollout of nightly turns I2C on, which nightly allows.
        self.install()
        self.call("/install/done", {"mac": ONE, "token": TOKEN_ONE})
        self.fakes.set_secret("netinstall-rollouts", {"dc-a6-32-00-00-01": json.dumps(
            {"image": "pi-forge-emeet", "channel": "nightly", "install_token": ROLLOUT_TOKEN,
             "interfaces": {"i2c": True}}).encode()})
        self.installs.set_rollouts(self.rollouts.read())
        self.installs.check_releases()
        self.assertEqual(self.installs.rollout_state(ONE), "armed")
        # A new nightly drops i2c before the Pi asks for its install.
        self.nightly(os_capabilities={"cloudinit-rpi": [
            name for name in fake_services.MANIFEST.OS_CAPABILITIES["cloudinit-rpi"] if name != "i2c"]})
        status, text = self.install()
        error = (f"rollout {ONE}: interfaces.i2c: pi-forge-emeet of release nightly doesn't offer it: the image "
                 "doesn't declare the capability i2c")
        self.assertEqual(status, 404)
        self.assertEqual(text, f"pi-forge-emeet (nightly): release nightly doesn't allow the settings: {error}\n")
        # The rollout is invalid, and no install was handed out: the Pi keeps its system.
        state = json.loads(self.fakes.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"])
        self.assertEqual((state["state"], state["errors"]), ("invalid", [error]))
        self.assertEqual(self.record(ONE)["attempts"], 1)
        self.assertEqual(self.record(ONE)["install"]["image"], "pi-forge-nixos-ao-rpi4")
        self.assertNotIn(EMEET, self.fakes.downloads)
        self.assertIsNone(self.installs.rollout_command(ONE))
        refused = [line for line in map(json.loads, self.lines) if line["event"] == "install-refused"]
        self.assertEqual(refused, [{"event": "install-refused", "device": ONE, "image": "pi-forge-emeet",
                                    "channel": "nightly", "release": "nightly", "errors": [error]}])
        self.assertEqual(self.requests()[-1]["status"], 404)
        # The next round checks it again: still invalid, and nothing is answered.
        self.installs.check_releases()
        self.assertEqual(self.installs.rollout_state(ONE), "invalid")
        self.assertEqual(self.install()[0], 404)
        self.assertNotIn(ONE, self.hosts.path.read_text())

    def test_device_settings_the_release_does_not_allow(self):
        # Device 2 has I2C on, and installs nightly, which no longer offers it.
        self.nightly(device_capabilities=["spi", "onewire", "serial", "usb_otg"])
        status, text = self.install(TWO)
        error = (f"device {TWO}: interfaces.i2c: pi-forge-emeet of release nightly doesn't offer it: the device "
                 "doesn't declare the capability i2c")
        self.assertEqual((status, text), (404, f"pi-forge-emeet (nightly): release nightly doesn't allow the "
                                               f"settings: {error}\n"))
        # The errors are in the record for the page; no attempt is counted.
        self.assertEqual(self.record(TWO), {"token_sha256": token_sha256("placeholder-token-000000000002"),
                                            "attempts": 0, "done": False, "refused": [error]})
        self.assertEqual(self.installs.state(TWO), ("pending", 0))
        self.assertNotIn(EMEET, self.fakes.downloads)
        # A nightly that allows it again installs, and the refusal is gone.
        self.nightly()
        self.assertEqual(self.install(TWO)[0], 200)
        self.assertNotIn("refused", self.record(TWO))

    def test_user_required_without_a_password_hash_is_no_install(self):
        self.installs.set_devices(netinstall_devices.load(
            (ROOT / "netinstall" / "devices.example.yaml").read_text(encoding="utf-8")))
        status, text = self.install()
        self.assertEqual(status, 404)
        self.assertIn(f"device {ONE}: user.password_hash: missing; pi-forge-nixos-ao-rpi4 of release v0.3.1 requires "
                      "a user name and a login password (user_required)", text)

    def test_an_older_release_without_capabilities(self):
        # latest is a v0.3.1 from before pi-forge#114.
        self.fakes.releases[0] = fake_services.pi_forge_release("v0.3.1", IMAGES, "2026-12-29T13:34:59Z", id=1,
                                                                legacy=True)
        status, text = self.install()
        self.assertEqual(status, 404)
        self.assertIn("passwordless_sudo: pi-forge-nixos-ao-rpi4 of release v0.3.1 doesn't offer it: the image "
                      "doesn't declare the capability passwordless_sudo", text)
        self.assertIn("user.password_hash: a yescrypt hash, and pi-forge-nixos-ao-rpi4 of release v0.3.1 is dated "
                      "before 2023-01-01 or not dated", text)
        self.assertEqual(len(self.record(ONE)["refused"]), 2)

    def test_the_image_of_another_channel(self):
        status, install = self.install(TWO)
        self.assertEqual(status, 200)
        self.assertEqual((install["disk"], self.requests()[-1]["release"]), ("usb", "nightly"))
        # The example's device 2 has wifi: null.
        self.assertEqual(set(install["cloud_init"]), {"user-data"})
        # Without a Wi-Fi country, nothing is appended to cmdline.txt.
        self.assertEqual(install["cmdline_append"], "")
        self.assertEqual(self.call(install["image"]["url"])[1], IMAGES[EMEET])

    def test_reports_with_a_wrong_token_change_nothing(self):
        self.install()
        for path in ("/install/done", "/install/failed"):
            with self.subTest(path=path):
                status, body, _ = self.call(path, {"mac": ONE, "token": "placeholder-token-000000000002", "reason": "x"}
                                            if path.endswith("failed") else {"mac": ONE, "token": "wrong-token-but-printable"})
                self.assertEqual(status, 403)
                self.assertIn(b"not the install token", body)
        self.assertEqual(self.installs.state(ONE), ("pending", 1))

    def test_failure_reports_are_logged_and_three_attempts_stop_the_device(self):
        for number in (1, 2, 3):
            self.assertEqual(self.install()[0], 200)
            reason = f"refused: there are 2 USB drives (sda, sdb)\x1b[31m, try {number}"
            self.assertEqual(self.call("/install/failed", {"mac": ONE, "token": TOKEN_ONE, "reason": reason})[0], 204)
            line = self.requests()[-1]
            self.assertEqual((line["device"], line["attempts"]), (ONE, number))
            self.assertEqual(line["failure"], f"refused: there are 2 USB drives (sda, sdb) [31m, try {number}")
        status, text = self.install()
        self.assertEqual(status, 404)
        self.assertIn("failed 3 install attempts", text)
        self.assertNotIn(ONE, self.hosts.path.read_text())
        # A failure before the installer had settings.
        self.assertEqual(self.call("/install/failed", {"mac": TWO, "token": "", "reason": "no DHCP lease"})[0], 204)
        self.assertFalse(self.requests()[-1]["settings"])

    def test_the_last_attempt_still_gets_its_image(self):
        for _ in range(3):
            status, install = self.install()
            self.assertEqual(status, 200)
        # The watcher drops what nobody wants while the installer waits for its disk.
        self.cache.keep(self.app.wanted_images())
        status, image, _ = self.call(install["image"]["url"])
        self.assertEqual((status, image), (200, IMAGES[NIXOS]))

    def test_github_failures_are_retried_and_cost_no_attempt(self):
        self.app.releases = Releases(GitHub("http://127.0.0.1:9", "NNTin/pi-forge", timeout=2))
        status, text = self.install()
        self.assertEqual(status, 503)
        self.assertIn("cannot reach GitHub", text)
        self.assertEqual(self.installs.state(ONE), ("pending", 0))

    def test_a_missing_release_is_no_install(self):
        self.fakes.releases = self.fakes.releases[1:]
        status, text = self.install()
        self.assertEqual(status, 404)
        self.assertIn("pi-forge-nixos-ao-rpi4 (latest): there is no published v* release", text)
        self.assertEqual(self.installs.state(ONE), ("pending", 0))

    def test_an_image_that_does_not_fit_the_cache(self):
        self.cache.limit = 1000
        status, text = self.install()
        self.assertEqual(status, 507)
        self.assertIn("image cache", text)
        self.assertEqual(self.installs.state(ONE), ("pending", 0))

    def test_a_record_that_cannot_be_written(self):
        self.fakes.kube_failures = 1
        status, text = self.install()
        self.assertEqual(status, 503)
        self.assertIn("install record", text)
        self.assertEqual(self.install()[0], 200)

    def test_unknown_devices_and_bad_requests(self):
        for path, status in (
            ("/install?mac=dc:a6:32:00:00:09", 404),
            ("/install", 400),
            ("/install?mac=not-a-mac", 400),
            ("/install?mac=dc:a6:32:00:00:01&serial=xyz", 400),
            (f"/images/{'0' * 64}/{NIXOS}", 404),
            ("/images/nope", 404),
            ("/devices", 404),
            ("/install/done", 405),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.call(path)[0], status)
        for body, content_type, status in (
            (b"{", "application/json", 400),
            (b"[]", "application/json", 400),
            (json.dumps({"mac": ONE, "token": TOKEN_ONE}).encode(), "text/plain", 415),
            (json.dumps({"mac": ONE, "token": TOKEN_ONE, "extra": 1}).encode(), "application/json", 400),
            (json.dumps({"mac": ONE, "token": ""}).encode(), "application/json", 400),
            (json.dumps({"mac": ONE, "token": "has space"}).encode(), "application/json", 400),
            (b"x" * 20000, "application/json", 413),
        ):
            with self.subTest(body=body[:40]):
                self.assertEqual(self.call("/install/done", body, content_type)[0], status)
        self.assertEqual(self.installs.state(ONE), ("pending", 0))
        self.assertTrue(all("status" in line for line in self.requests()))

    def test_only_the_lan_gets_an_answer(self):
        self.app.network = ipaddress.IPv4Network("192.168.0.0/24")
        status, body, _ = self.call(f"/install?mac={ONE}")
        self.assertEqual((status, body), (403, b"the server answers its LAN only\n"))
        self.assertEqual(self.installs.state(ONE), ("pending", 0))
        self.assertEqual(self.requests()[-1]["client"], "127.0.0.1")

    def test_a_malformed_request_line_is_logged_as_json(self):
        # Any LAN client can send one. The server fails such a request before
        # it has a path, and must log it as JSON, without a traceback.
        for request, status in ((b"GET / HTTP/9.9\r\n\r\n", b" 505 "), (b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\n\r\n", b" 414 ")):
            with self.subTest(status=status):
                self.lines.clear()
                err = io.StringIO()
                with redirect_stderr(err):
                    with socket.create_connection(self.httpd.server_address, timeout=5) as sock:
                        sock.sendall(request)
                        reply = sock.recv(4096)
                self.assertIn(status, reply.split(b"\r\n", 1)[0])
                self.assertEqual(err.getvalue(), "")
                lines = [json.loads(line) for line in self.lines]
                self.assertEqual([line["event"] for line in lines], ["http-error", "http"])
                self.assertEqual(lines[1]["status"], int(status))
        self.assertEqual(self.call("/healthz")[0], 200)



class DeviceApiOverHttpTest(HttpServiceFixture):
    """The device API through the HTTP service, and the enrollment proof of an install."""

    def setUp(self):
        super().setUp()
        self.installs.set_devices(netinstall_devices.load(AGENT_ON))
        self.key = Ed25519PrivateKey.generate()
        self.public_key = base64.b64encode(self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
        self.proofs = []

    def tearDown(self):
        super().tearDown()
        text = "\n".join(self.lines)
        for proof in self.proofs:
            self.assertNotIn(proof, text)

    def signed(self, method, name, body=None, content_type="application/json", challenge=None):
        """(status, body) of a signed request of the device API."""
        data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        if challenge is None:
            challenge = json.loads(self.call("/agent/challenge")[1])["challenge"]
        path = "/agent/" + name
        signature = self.key.sign(agents.signed_message(method, path, data, challenge))
        request = urllib.request.Request(self.base + path, data=data if method == "POST" else None, method=method)
        request.add_header("X-Pi-Forge-Key", self.public_key)
        request.add_header("X-Pi-Forge-Challenge", challenge)
        request.add_header("X-Pi-Forge-Signature", base64.b64encode(signature).decode())
        if method == "POST":
            request.add_header("Content-Type", content_type)
        logged = len(self.requests())
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                result = response.status, response.read()
        except urllib.error.HTTPError as error:
            result = error.code, error.read()
        # The server logs a request once it has answered it, as call() waits for.
        for _ in range(500):
            if len(self.requests()) > logged:
                break
            time.sleep(0.01)
        return result

    def enrollment(self, proof=None, macs=(TWO,)):
        body = {"public_key": self.public_key, "macs": list(macs), "hostname": "pi-forge-example-2"}
        if proof:
            body["proof"] = proof
        return body

    def proof_of_install(self, mac=TWO):
        status, install = self.install(mac)
        self.assertEqual(status, 200)
        (entry,) = yaml.safe_load(install["cloud_init"]["user-data"])["write_files"]
        configuration = json.loads(entry["content"])
        self.assertEqual(configuration["server"], SERVER)
        self.proofs.append(configuration["enrollment_proof"])
        return configuration["enrollment_proof"]

    def test_the_install_hands_out_a_new_proof_and_records_its_hash(self):
        first = self.proof_of_install()
        record = json.loads(self.fakes.configmaps[RECORD]["data"]["dc-a6-32-00-00-02"])
        self.assertEqual(record["proof_sha256"], token_sha256(first))
        self.assertTrue(self.requests()[-1]["agent"])
        # Each attempt has its own.
        second = self.proof_of_install()
        self.assertNotEqual(first, second)
        self.assertNotIn(first, json.dumps(self.fakes.configmaps))
        self.assertNotIn(second, json.dumps(self.fakes.configmaps))

    def test_with_the_agent_off_there_is_no_proof(self):
        self.installs.set_devices(netinstall_devices.load(EXAMPLE))
        status, install = self.install(TWO)
        self.assertEqual(install["cloud_init"], netinstall_devices.load(EXAMPLE)[TWO].cloud_init())
        self.assertNotIn("proof_sha256", self.fakes.configmaps[RECORD]["data"]["dc-a6-32-00-00-02"])
        self.assertFalse(self.requests()[-1]["agent"])

    def test_enroll_with_the_proof_then_report(self):
        proof = self.proof_of_install()
        self.assertEqual(self.signed("POST", "enroll", self.enrollment(proof)), (200, b'{"status": "approved"}'))
        line = self.requests()[-1]
        self.assertEqual((line["path"], line["status"], line["key"], line["key_status"]),
                         ("/agent/enroll", 200, agents.fingerprint(base64.b64decode(self.public_key)), "approved"))
        self.assertTrue(line["proof_valid"])
        self.assertEqual(self.signed("POST", "report", {"uptime": 3, "agent_version": "0.1.0"})[0], 204)
        stored = json.loads(self.fakes.configmaps[AGENTS]["data"][line["key"]])
        self.assertEqual((stored["proof_device"], stored["report"]), (TWO, {"uptime": 3, "agent_version": "0.1.0"}))
        # The proof is used up.
        self.key = Ed25519PrivateKey.generate()
        self.public_key = base64.b64encode(self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
        self.assertEqual(self.signed("POST", "enroll", self.enrollment(proof)), (200, b'{"status": "pending"}'))
        self.assertFalse(self.requests()[-1]["proof_valid"])

    def test_a_replayed_challenge(self):
        challenge = json.loads(self.call("/agent/challenge")[1])["challenge"]
        self.assertEqual(self.signed("POST", "enroll", self.enrollment(), challenge=challenge)[0], 200)
        self.assertEqual(self.signed("POST", "enroll", self.enrollment(), challenge=challenge)[0], 401)

    def test_bodies_are_small(self):
        status, _ = self.signed("POST", "enroll", b"{" + b" " * agents.MAX_BODY["enroll"] + b"}")
        self.assertEqual(status, 413)
        status, _ = self.signed("POST", "enroll", self.enrollment(), content_type="text/plain")
        self.assertEqual(status, 415)

    def test_the_device_api_takes_no_query_and_answers_the_lan_only(self):
        self.assertEqual(self.call("/agent/challenge?x=1")[0], 400)
        self.app.network = ipaddress.IPv4Network("192.168.1.0/24")
        self.assertEqual(self.call("/agent/challenge")[0], 403)

    def test_commands_over_http(self):
        self.signed("POST", "enroll", self.enrollment(macs=(ONE,)))
        self.fakes.configmaps[APPROVALS] = {"metadata": {"name": APPROVALS},
                                            "data": {agents.fingerprint(base64.b64decode(self.public_key)): "approved"}}
        self.device_api.set_approvals(self.device_api.approvals_reader.read())
        self.assertEqual(json.loads(self.signed("GET", "commands")[1]), {"commands": []})
        # Device 1 installed, then a rollout arms it.
        self.install()
        self.call("/install/done", {"mac": ONE, "token": TOKEN_ONE})
        self.fakes.set_secret("netinstall-rollouts", {"dc-a6-32-00-00-01": json.dumps(
            {"image": "pi-forge-emeet", "channel": "nightly", "install_token": ROLLOUT_TOKEN}).encode()})
        self.installs.set_rollouts(self.rollouts.read())
        self.installs.check_releases()
        (command,) = json.loads(self.signed("GET", "commands")[1])["commands"]
        self.assertEqual(command["command"], "reboot-for-install")
        self.assertEqual(self.signed("POST", "commands", {"id": command["id"], "result": "accepted"})[0], 204)
        state = json.loads(self.fakes.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"])
        self.assertEqual(state["agent"]["result"], "accepted")


# The example's devices with the agent on.
AGENT_ON = EXAMPLE.replace("  agent:\n    enabled: false", "  agent:\n    enabled: true")


if __name__ == "__main__":
    unittest.main()
