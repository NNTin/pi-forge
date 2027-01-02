"""install_state: the install tokens, the record, a pod restart and the failure limit."""
import copy
import hashlib
from http import HTTPStatus
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "shared"))

import dnsmasq_config  # noqa: E402
from install_state import (  # noqa: E402
    MAX_ATTEMPTS, Entry, Install, InstallRecord, Installs, Refused, Unavailable, token_sha256,
)
from kube_api import Conflict, KubernetesError  # noqa: E402
import netinstall_devices  # noqa: E402
from releases import ReleaseError, ReleaseImage  # noqa: E402

# The example's devices with a login password, which the images require
# (user_required): the example itself has none.
PASSWORD_HASH = "$y$j9T$testtesttesttesttestt.$0000000000000000000000000000000000000000000"


def with_password(text):
    """Device settings text with PASSWORD_HASH as every device's login password."""
    replaced = text.replace("  user:\n    name: pi-forge\n", f"  user:\n    name: pi-forge\n    password_hash: \"{PASSWORD_HASH}\"\n")
    assert replaced != text
    return replaced


EXAMPLE = with_password((ROOT / "netinstall" / "devices.example.yaml").read_text(encoding="utf-8"))
# The capabilities the manifests declare (shared/create-imager-manifest.py).
DECLARED = netinstall_devices.declared_capabilities()
ONE, TWO = "dc:a6:32:00:00:01", "dc:a6:32:00:00:02"
TOKEN_ONE, TOKEN_TWO = "placeholder-token-000000000001", "placeholder-token-000000000002"
RECORD = "netinstall-installed"
COMMIT = "c0ffee" * 6 + "c0ff"
# 2026-12-30T10:38:00Z: the time the server's clock says.
NOW = 1798627080


def sha(mac):
    """The SHA-256 of the image a device's attempt installs."""
    return hashlib.sha256(mac.encode()).hexdigest()


def release_image(mac, device):
    """The ReleaseImage of the device's attempt, from v0.3.1."""
    return ReleaseImage(tag="v0.3.1", commit=COMMIT, name=device.image.asset, url="https://example.invalid/",
                        size=1, sha256=sha(mac), extract_sha256="e" * 64, extract_size=1,
                        init_format=device.image.init_format)


def declared_image(channel, name, init_format, **changes):
    """The ReleaseImage a channel resolves to, as the current manifests
    describe it: their capabilities, and a date of 2026."""
    values = dict(tag=channel, commit=COMMIT, name=name, url="https://example.invalid/", size=1, sha256="d" * 64,
                  extract_sha256="e" * 64, extract_size=1, init_format=init_format,
                  os_capabilities=DECLARED.os[init_format], device_capabilities=DECLARED.device,
                  release_date="2026-12-29")
    return ReleaseImage(**{**values, **changes})


class FakeReleases:
    """releases.Releases for the install state: every channel resolves to
    declared_image, but for what a test changes in images ({channel:
    {field: value}}) or errors ({channel: ReleaseError})."""

    def __init__(self):
        self.images, self.errors, self.asked = {}, {}, []

    def image(self, channel, name, init_format):
        self.asked.append(channel)
        if channel in self.errors:
            raise self.errors[channel]
        return declared_image(channel, name, init_format, **self.images.get(channel, {}))


def devices(**tokens):
    """The example's devices, with other install tokens where given."""
    text = EXAMPLE
    for old, new in tokens.items():
        text = text.replace({"one": TOKEN_ONE, "two": TOKEN_TWO}[old], new)
    return netinstall_devices.load(text)


class FakeKube:
    """The Kubernetes API of the install record, in memory."""

    def __init__(self):
        self.configmaps = {RECORD: {"metadata": {"name": RECORD, "resourceVersion": "1"}}}
        self.failures = 0
        self.conflicts = 0
        self.puts = 0

    def _fail(self):
        if self.failures:
            self.failures -= 1
            raise KubernetesError("HTTP 500: etcdserver: timeout", 500)

    def get_configmap(self, name):
        self._fail()
        if name not in self.configmaps:
            raise KubernetesError(f"HTTP 404: configmaps {name!r} not found", 404)
        return copy.deepcopy(self.configmaps[name])

    def replace_configmap(self, configmap):
        self._fail()
        current = self.configmaps[configmap["metadata"]["name"]]
        if self.conflicts or configmap["metadata"]["resourceVersion"] != current["metadata"]["resourceVersion"]:
            self.conflicts = max(0, self.conflicts - 1)
            current["metadata"]["resourceVersion"] = str(int(current["metadata"]["resourceVersion"]) + 1)
            raise Conflict("HTTP 409: the object has been modified", 409)
        self.puts += 1
        stored = copy.deepcopy(configmap)
        stored["metadata"]["resourceVersion"] = str(int(current["metadata"]["resourceVersion"]) + 1)
        self.configmaps[configmap["metadata"]["name"]] = stored
        return copy.deepcopy(stored)

    def data(self):
        return {key: json.loads(value) for key, value in (self.configmaps[RECORD].get("data") or {}).items()}


class InstallsFixture(unittest.TestCase):
    """A server's install state against the fake API; no tests of its own."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.hosts_path = Path(temp.name) / "install-hosts"
        self.kube = FakeKube()
        self.logs = []
        self.reloads = 0
        self.rollouts = {}
        self.releases = FakeReleases()
        self.now = NOW
        self.installs = self.pod()

    def log(self, event, **fields):
        self.logs.append({"event": event, **fields})

    def reload(self):
        self.reloads += 1

    def pod(self, settings=None):
        """A server as a new pod starts it: the same record, nothing else."""
        hosts = dnsmasq_config.Hosts(self.hosts_path, self.log)
        hosts.set(())
        hosts.started(self.reload)
        installs = Installs(InstallRecord(self.kube, RECORD, self.log), hosts, self.log, self.releases,
                            clock=lambda: self.now)
        installs.load_record()
        installs.set_rollouts(self.rollouts)
        installs.set_devices(settings if settings is not None else devices())
        # As the watcher does each round.
        installs.check_releases()
        return installs

    def answered(self):
        return [line.split(",")[0] for line in self.hosts_path.read_text().splitlines()]

    def attempt(self, mac=ONE, installs=None):
        installs = installs or self.installs
        device = installs.begin(mac)
        return installs.start(mac, device, release_image(mac, device))



class InstallsTest(InstallsFixture):
    def test_every_device_without_a_record_has_a_pending_install(self):
        self.assertEqual(self.answered(), [ONE, TWO])
        self.assertEqual(self.installs.state(ONE), ("pending", 0))

    def test_nobody_gets_an_answer_before_the_record_is_read(self):
        self.kube.failures = 1
        hosts = dnsmasq_config.Hosts(self.hosts_path, self.log)
        installs = Installs(InstallRecord(self.kube, RECORD, self.log), hosts, self.log, self.releases)
        installs.set_devices(devices())
        with self.assertRaises(KubernetesError):
            installs.load_record()
        self.assertEqual(self.answered(), [])
        with self.assertRaises(Unavailable):
            installs.begin(ONE)
        with self.assertRaises(Unavailable):
            installs.done(ONE, TOKEN_ONE)
        installs.load_record()
        # Nor before the rollouts are: a device installed by a rollout
        # would look pending with the older settings.
        self.assertEqual(self.answered(), [])
        with self.assertRaises(Unavailable):
            installs.begin(ONE)
        installs.set_rollouts({})
        self.assertEqual(self.answered(), [ONE, TWO])

    def test_done_stops_the_answers_until_the_token_changes(self):
        self.assertEqual(self.attempt(), 1)
        self.assertTrue(self.installs.done(ONE, TOKEN_ONE))
        self.assertEqual(self.answered(), [TWO])
        self.assertEqual(self.installs.state(ONE), ("installed", 1))
        with self.assertRaises(Refused) as refused:
            self.installs.begin(ONE)
        self.assertEqual(refused.exception.status, HTTPStatus.NOT_FOUND)
        self.assertIn("installed", refused.exception.text)
        # A second report changes nothing.
        self.assertFalse(self.installs.done(ONE, TOKEN_ONE))
        # A new token is a new install.
        self.installs.set_devices(devices(one="a-new-token-for-device-1"))
        self.assertEqual(self.answered(), [ONE, TWO])
        self.assertEqual(self.installs.state(ONE), ("pending", 0))

    def test_dnsmasq_rereads_its_file_on_each_change(self):
        reloads = self.reloads
        self.attempt()
        self.assertEqual(self.reloads, reloads)
        self.installs.done(ONE, TOKEN_ONE)
        self.assertEqual(self.reloads, reloads + 1)
        self.assertIn({"event": "answering", "devices": [TWO]}, self.logs)

    def test_the_record_holds_the_token_digest_only(self):
        self.attempt()
        self.installs.done(ONE, TOKEN_ONE)
        self.assertEqual(self.kube.data(), {
            "dc-a6-32-00-00-01": {"token_sha256": token_sha256(TOKEN_ONE), "attempts": 1, "done": True,
                                  "install": INSTALLED_ONE},
        })
        self.assertNotIn(TOKEN_ONE, json.dumps(self.kube.configmaps))

    def test_an_attempt_records_what_it_installs(self):
        # Device 2 asks for pi-forge-emeet from nightly on its USB drive.
        self.attempt(TWO)
        self.assertEqual(self.kube.data()["dc-a6-32-00-00-02"]["install"], {
            "image": "pi-forge-emeet", "channel": "nightly", "release": "v0.3.1", "commit": COMMIT,
            "image_sha256": sha(TWO), "disk": "usb", "finished": None,
        })

    def test_done_records_the_installed_release(self):
        self.attempt()
        self.installs.done(ONE, TOKEN_ONE)
        entry = self.installs.record.entries[ONE]
        self.assertEqual(entry.install, Install(image="pi-forge-nixos-ao-rpi4", channel="latest", release="v0.3.1",
                                                commit=COMMIT, image_sha256=sha(ONE), disk="sd",
                                                finished="2026-12-30T10:38:00Z"))
        # A restart reads it back.
        self.assertEqual(self.pod().record.entries[ONE], entry)

    def test_an_unknown_commit_is_null(self):
        device = self.installs.begin(ONE)
        image = release_image(ONE, device)
        self.installs.start(ONE, device, ReleaseImage(**{**image.__dict__, "commit": ""}))
        self.assertIsNone(self.kube.data()["dc-a6-32-00-00-01"]["install"]["commit"])

    def test_a_record_of_an_older_server_keeps_working(self):
        # Entries without install: done, failing and pending ones.
        self.kube.configmaps[RECORD]["data"] = {
            "dc-a6-32-00-00-01": json.dumps({"token_sha256": token_sha256(TOKEN_ONE), "attempts": 1, "done": True}),
            "dc-a6-32-00-00-02": json.dumps({"token_sha256": token_sha256(TOKEN_TWO), "attempts": 1, "done": False}),
        }
        installs = self.pod()
        self.assertEqual(installs.state(ONE), ("installed", 1))
        self.assertEqual(installs.state(TWO), ("pending", 1))
        self.assertIsNone(installs.record.entries[ONE].install)
        self.assertEqual(self.answered(), [TWO])
        # The next attempt adds install, and keeps the count.
        self.assertEqual(self.attempt(TWO, installs), 2)
        self.assertEqual(self.kube.data()["dc-a6-32-00-00-02"]["install"]["release"], "v0.3.1")

    def test_done_without_an_attempt_in_the_record_stores_the_time(self):
        # Such as an entry from an older server: its attempt stored no install.
        self.kube.configmaps[RECORD]["data"] = {
            "dc-a6-32-00-00-01": json.dumps({"token_sha256": token_sha256(TOKEN_ONE), "attempts": 1, "done": False}),
        }
        installs = self.pod()
        installs.done(ONE, TOKEN_ONE)
        self.assertEqual(self.kube.data()["dc-a6-32-00-00-01"]["install"], {
            **{name: None for name in Install.FIELDS}, "finished": "2026-12-30T10:38:00Z"})

    def test_a_pod_restart_never_installs_a_device_again(self):
        self.attempt()
        self.installs.done(ONE, TOKEN_ONE)
        self.attempt(TWO)
        restarted = self.pod()
        self.assertEqual(restarted.state(ONE), ("installed", 1))
        # The attempt of device 2 still counts.
        self.assertEqual(restarted.state(TWO), ("pending", 1))
        self.assertEqual(self.answered(), [TWO])

    def test_three_failed_attempts_stop_the_answers_until_the_token_changes(self):
        for number in range(1, MAX_ATTEMPTS + 1):
            self.assertEqual(self.answered(), [ONE, TWO])
            self.assertEqual(self.attempt(), number)
            self.assertEqual(self.installs.failed(ONE, TOKEN_ONE), number)
        self.assertEqual(self.answered(), [TWO])
        self.assertEqual(self.installs.state(ONE), ("failed", 3))
        with self.assertRaises(Refused) as refused:
            self.installs.begin(ONE)
        self.assertIn("failed 3 install attempts", refused.exception.text)
        # Also after a pod restart.
        restarted = self.pod()
        self.assertEqual(restarted.state(ONE), ("failed", 3))
        restarted.set_devices(devices(one="a-new-token-for-device-1"))
        self.assertEqual(self.answered(), [ONE, TWO])
        self.assertEqual(self.attempt(installs=restarted), 1)

    def test_an_attempt_that_never_reported_counts_as_failed(self):
        # The installer died without a report; the device asks again.
        self.attempt()
        self.attempt()
        self.assertEqual(self.installs.state(ONE), ("pending", 2))
        self.attempt()
        self.assertEqual(self.installs.state(ONE), ("failed", 3))

    def test_the_last_attempt_may_still_succeed(self):
        for _ in range(MAX_ATTEMPTS):
            self.attempt()
        self.assertTrue(self.installs.done(ONE, TOKEN_ONE))
        self.assertEqual(self.installs.state(ONE), ("installed", 3))

    def test_reports_need_the_device_token(self):
        self.attempt()
        for mac, token, status in (
            (ONE, TOKEN_TWO, HTTPStatus.FORBIDDEN),
            (ONE, "placeholder-token-00000000000", HTTPStatus.FORBIDDEN),
            ("dc:a6:32:00:00:09", TOKEN_ONE, HTTPStatus.NOT_FOUND),
        ):
            with self.subTest(mac=mac, token=token):
                with self.assertRaises(Refused) as refused:
                    self.installs.done(mac, token)
                self.assertEqual(refused.exception.status, status)
                with self.assertRaises(Refused):
                    self.installs.failed(mac, token)
                # The message never holds a token.
                self.assertNotIn(token, refused.exception.text)
        self.assertEqual(self.installs.state(ONE), ("pending", 1))
        self.assertEqual(self.answered(), [ONE, TWO])

    def test_a_device_removed_from_the_settings_gets_nothing(self):
        only_two = {TWO: devices()[TWO]}
        self.installs.set_devices(only_two)
        self.assertEqual(self.answered(), [TWO])
        with self.assertRaises(Refused) as refused:
            self.installs.begin(ONE)
        self.assertIn("not in the device settings", refused.exception.text)
        self.installs.set_devices({})
        self.assertEqual(self.answered(), [])

    def test_an_invalid_record_entry_blocks_its_device(self):
        self.kube.configmaps[RECORD]["data"] = {"dc-a6-32-00-00-01": "{\"done\": true}", "unrelated": "x"}
        installs = self.pod()
        self.assertEqual(installs.state(ONE), ("invalid", 0))
        self.assertEqual(self.answered(), [TWO])
        self.assertEqual([line["event"] for line in self.logs if line.get("device") == ONE], ["record-invalid"])
        with self.assertRaises(Refused) as refused:
            installs.begin(ONE)
        self.assertIn("not valid", refused.exception.text)

    def test_a_conflict_reads_the_record_again(self):
        self.kube.conflicts = 1
        self.assertEqual(self.attempt(), 1)
        self.assertEqual(self.kube.data()["dc-a6-32-00-00-01"]["attempts"], 1)

    def test_an_attempt_the_record_cannot_hold_is_not_handed_out(self):
        self.kube.failures = 1
        with self.assertRaises(Unavailable):
            self.attempt()
        self.assertEqual(self.installs.state(ONE), ("pending", 0))
        self.assertEqual(self.installs.handed, {})
        self.assertEqual(self.logs[-1]["event"], "record-failed")

    def test_settings_that_change_during_an_attempt(self):
        device = self.installs.begin(ONE)
        self.installs.set_devices(devices(one="a-new-token-for-device-1"))
        with self.assertRaises(Unavailable):
            self.installs.start(ONE, device, release_image(ONE, device))
        self.assertEqual(self.kube.puts, 0)

    def test_the_wanted_images_are_those_of_pending_installs(self):
        self.attempt(ONE)
        self.attempt(TWO)
        self.assertEqual(self.installs.wanted_images(), {sha(ONE), sha(TWO)})
        self.installs.done(ONE, TOKEN_ONE)
        self.assertEqual(self.installs.wanted_images(), {sha(TWO)})


    def test_the_image_of_the_last_attempt_stays_wanted_while_it_runs(self):
        for _ in range(MAX_ATTEMPTS):
            self.attempt()
        # The device is no longer answered, but its installer still needs the image.
        self.assertEqual(self.installs.state(ONE), ("failed", 3))
        self.assertEqual(self.installs.wanted_images(), {sha(ONE)})
        self.installs.failed(ONE, TOKEN_ONE)
        self.assertEqual(self.installs.wanted_images(), set())

    def test_a_failure_with_attempts_left_keeps_the_image_for_the_next(self):
        self.attempt()
        self.installs.failed(ONE, TOKEN_ONE)
        self.assertEqual(self.installs.wanted_images(), {sha(ONE)})

    def test_a_new_token_or_no_device_releases_the_image(self):
        for _ in range(MAX_ATTEMPTS):
            self.attempt()
        self.attempt(TWO)
        self.installs.set_devices(devices(one="a-new-token-for-device-1"))
        self.assertEqual(self.installs.wanted_images(), {sha(TWO)})
        self.installs.set_devices({})
        self.assertEqual(self.installs.wanted_images(), set())

    def test_a_refused_install_is_in_the_record_until_one_is_handed_out(self):
        device = self.installs.begin(ONE)
        image = declared_image("latest", device.image.asset, device.image.init_format, tag="v0.3.1")
        problem = "passwordless_sudo: pi-forge-nixos-ao-rpi4 of release v0.3.1 doesn't offer it"
        errors = self.installs.refuse(ONE, device, image, [problem])
        self.assertEqual(errors, (f"device {ONE}: {problem}",))
        self.assertEqual(self.kube.data()["dc-a6-32-00-00-01"], {
            "token_sha256": token_sha256(TOKEN_ONE), "attempts": 0, "done": False, "refused": list(errors)})
        self.assertIn({"event": "install-refused", "device": ONE, "image": "pi-forge-nixos-ao-rpi4",
                       "channel": "latest", "release": "v0.3.1", "errors": list(errors)}, self.logs)
        # It costs no attempt, and the device is still answered: its settings
        # or the release may change.
        self.assertEqual(self.installs.state(ONE), ("pending", 0))
        self.assertEqual(self.answered(), [ONE, TWO])
        # The same refusal again writes nothing.
        puts = self.kube.puts
        self.installs.refuse(ONE, device, image, [problem])
        self.assertEqual(self.kube.puts, puts)
        # A restart reads it back; the next install handed out clears it.
        self.assertEqual(self.pod().record.entries[ONE].refused, errors)
        self.assertEqual(self.attempt(), 1)
        self.assertNotIn("refused", self.kube.data()["dc-a6-32-00-00-01"])
        self.installs.refuse(ONE, device, image, [problem])
        self.installs.done(ONE, TOKEN_ONE)
        self.assertNotIn("refused", self.kube.data()["dc-a6-32-00-00-01"])
        self.assertNotIn(TOKEN_ONE, json.dumps(self.logs))

    def test_a_refusal_the_record_cannot_hold_still_refuses(self):
        device = self.installs.begin(ONE)
        self.kube.failures = 1
        image = declared_image("latest", device.image.asset, device.image.init_format)
        self.assertEqual(self.installs.refuse(ONE, device, image, ["user.password_hash: missing"]),
                         (f"device {ONE}: user.password_hash: missing",))
        self.assertEqual([line["event"] for line in self.logs[-2:]], ["record-failed", "install-refused"])

    def test_a_refusal_for_settings_that_changed_meanwhile_is_not_recorded(self):
        device = self.installs.begin(ONE)
        self.installs.set_devices(devices(one="a-new-token-for-device-1"))
        image = declared_image("latest", device.image.asset, device.image.init_format)
        self.installs.refuse(ONE, device, image, ["user.password_hash: missing"])
        self.assertNotIn("dc-a6-32-00-00-01", self.kube.data())


INSTALLED_ONE = {"image": "pi-forge-nixos-ao-rpi4", "channel": "latest", "release": "v0.3.1", "commit": COMMIT,
                 "image_sha256": sha(ONE), "disk": "sd", "finished": "2026-12-30T10:38:00Z"}


class EntryTest(unittest.TestCase):
    def test_round_trip(self):
        entry = Entry(token_sha256="a" * 64, attempts=2, done=False)
        self.assertEqual(Entry.from_text(entry.to_text()), entry)
        entry = Entry(token_sha256="a" * 64, attempts=1, done=True, install=Install.from_json(INSTALLED_ONE))
        self.assertEqual(Entry.from_text(entry.to_text()), entry)
        self.assertEqual(json.loads(entry.to_text())["install"], INSTALLED_ONE)

    def test_refused(self):
        entry = Entry(token_sha256="a" * 64, refused=("device x: user.password_hash: missing",))
        self.assertEqual(Entry.from_text(entry.to_text()), entry)
        # Without a refusal, the entry is as an older server wrote it.
        self.assertNotIn("refused", json.loads(Entry(token_sha256="a" * 64).to_text()))
        for refused in ("missing", [1], {}):
            with self.subTest(refused=refused), self.assertRaises(ValueError):
                Entry.from_text(json.dumps({"token_sha256": "a" * 64, "attempts": 0, "done": False,
                                            "refused": refused}))

    def test_invalid_installs(self):
        base = {"token_sha256": "a" * 64, "attempts": 1, "done": True}
        for install in ([], {}, {**INSTALLED_ONE, "more": 1}, {**INSTALLED_ONE, "image": 1},
                        {**INSTALLED_ONE, "release": ""}, {**INSTALLED_ONE, "commit": "main"},
                        {**INSTALLED_ONE, "image_sha256": "x"}, {**INSTALLED_ONE, "finished": "yesterday"}):
            with self.subTest(install=install), self.assertRaises(ValueError):
                Entry.from_text(json.dumps({**base, "install": install}))

    def test_invalid_entries(self):
        for text in ("", "[]", "{}", '{"token_sha256": "x", "attempts": 0, "done": false}',
                     json.dumps({"token_sha256": "a" * 64, "attempts": -1, "done": False}),
                     json.dumps({"token_sha256": "a" * 64, "attempts": True, "done": False}),
                     json.dumps({"token_sha256": "a" * 64, "attempts": 0, "done": "yes"}),
                     json.dumps({"token_sha256": "a" * 64, "attempts": 0, "done": False, "more": 1})):
            with self.subTest(text=text), self.assertRaises(ValueError):
                Entry.from_text(text)


if __name__ == "__main__":
    unittest.main()
