"""devices_view: what the control page sees of the device settings, and
that it never holds a secret."""
import copy
import json
from pathlib import Path
import sys
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "shared"))

from devices_view import DevicesView, view_data  # noqa: E402
from install_state import token_sha256  # noqa: E402
from kube_api import KubernetesError  # noqa: E402
import netinstall_devices  # noqa: E402

VIEW = "netinstall-devices-view"
ONE, TWO = "dc:a6:32:00:00:01", "dc:a6:32:00:00:02"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA owner@laptop"
HASH = "$y$j9T$secretsecretsecretsecr$SECRETSECRETSECRETSECRETSECRETSECRETSECRET1"
TOKENS = ("secret-token-SECRET-000001", "secret-token-SECRET-000002")
USER = "secretuser"
SSID, PASSPHRASE = "secret-ssid", "secret-passphrase"
# Every secret of the settings, and what the view must not hold either.
SECRETS = (HASH, *TOKENS, *(token_sha256(token) for token in TOKENS), USER, SSID, PASSPHRASE, KEY.split()[1],
           "owner@laptop", "Europe/Berlin")


def settings(**device_two):
    return yaml.safe_dump({
        "defaults": {
            "image": "pi-forge-nixos-ao-rpi4", "channel": "latest", "disk": "sd",
            "user": {"name": USER, "password_hash": HASH}, "ssh_authorized_keys": [KEY],
            "passwordless_sudo": True, "wifi": {"ssid": SSID, "password": PASSPHRASE, "country": "DE"},
            "timezone": "Europe/Berlin", "keyboard": "de",
        },
        "devices": {
            ONE: {"hostname": "pi-1", "install_token": TOKENS[0], "agent": {"enabled": True}},
            TWO: {"hostname": "pi-2", "install_token": TOKENS[1], "image": "pi-forge-emeet", "channel": "nightly",
                  "disk": "usb", **device_two},
        },
    })


def view(text):
    evaluation = netinstall_devices.evaluate(text)
    state = "invalid" if evaluation.errors else "valid"
    return {key: json.loads(value) for key, value in view_data(state, evaluation.summaries).items()}


class ViewDataTest(unittest.TestCase):
    def assertNoSecret(self, data):
        text = json.dumps(data)
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_per_mac_and_nothing_else(self):
        data = view(settings())
        self.assertNoSecret(data)
        self.assertEqual(data, {
            "settings": {"state": "valid", "devices": 2},
            "dc-a6-32-00-00-01": {"hostname": "pi-1", "image": "pi-forge-nixos-ao-rpi4", "channel": "latest",
                                  "disk": "sd", "agent": True, "valid": True},
            "dc-a6-32-00-00-02": {"hostname": "pi-2", "image": "pi-forge-emeet", "channel": "nightly", "disk": "usb",
                                  "agent": False, "valid": True},
        })

    def test_an_invalid_device(self):
        # A broken field is null; the device and the settings are not valid.
        data = view(settings(image="pi-forge-nixos-ao-rpi3", hostname="Not A Host"))
        self.assertNoSecret(data)
        self.assertEqual(data["settings"], {"state": "invalid", "devices": 2})
        self.assertEqual(data["dc-a6-32-00-00-02"], {"hostname": None, "image": None, "channel": "nightly",
                                                     "disk": "usb", "agent": False, "valid": False})
        self.assertTrue(data["dc-a6-32-00-00-01"]["valid"])

    def test_invalid_secrets_stay_out_too(self):
        # Values that fail their check are not shown either, as they may be
        # meant as secrets: a plain password, a broken key, a short token.
        data = view(settings(user={"name": USER, "password": PASSPHRASE}, install_token="secret-token",
                             ssh_authorized_keys=[KEY.replace("AAAAC3", "BBBBC3")]))
        self.assertNoSecret(data)
        self.assertNotIn("secret-token", json.dumps(data))
        self.assertFalse(data["dc-a6-32-00-00-02"]["valid"])

    def test_duplicates_make_both_devices_invalid(self):
        data = view(settings(hostname="pi-1"))
        self.assertEqual([data[key]["valid"] for key in ("dc-a6-32-00-00-01", "dc-a6-32-00-00-02")], [False, False])

    def test_the_example(self):
        data = view((ROOT / "netinstall/devices.example.yaml").read_text(encoding="utf-8"))
        for secret in ("placeholder-token-", "example-passphrase", "Example network", "AAAAC3NzaC1lZDI1NTE5"):
            self.assertNotIn(secret, json.dumps(data))
        self.assertEqual(sorted(data), ["dc-a6-32-00-00-01", "dc-a6-32-00-00-02", "settings"])


class FakeKube:
    def __init__(self):
        self.configmap = {"metadata": {"name": VIEW, "resourceVersion": "1"}}
        self.gets = self.puts = self.failures = 0

    def get_configmap(self, name):
        self.gets += 1
        if self.failures:
            self.failures -= 1
            raise KubernetesError("HTTP 500: etcdserver: timeout", 500)
        return copy.deepcopy(self.configmap)

    def replace_configmap(self, configmap):
        self.puts += 1
        self.configmap = copy.deepcopy(configmap)
        return configmap


class DevicesViewTest(unittest.TestCase):
    def setUp(self):
        self.kube = FakeKube()
        self.logs = []
        self.view = DevicesView(self.kube, VIEW, lambda event, **fields: self.logs.append(event))

    def test_writes_each_change_once(self):
        self.view.flush()
        self.assertEqual(self.kube.gets, 0)
        self.view.set({"settings": "a"})
        self.view.flush()
        self.view.flush()
        self.assertEqual((self.kube.gets, self.kube.puts, self.kube.configmap["data"]), (1, 1, {"settings": "a"}))
        self.view.set({"settings": "b"})
        self.view.flush()
        self.assertEqual((self.kube.puts, self.kube.configmap["data"]), (2, {"settings": "b"}))
        self.assertEqual(self.logs, ["devices-view", "devices-view"])

    def test_a_view_already_written_is_left_alone(self):
        # Such as after a restart.
        self.kube.configmap["data"] = {"settings": "a"}
        self.view.set({"settings": "a"})
        self.view.flush()
        self.assertEqual(self.kube.puts, 0)

    def test_a_recheck_restores_a_view_someone_else_changed(self):
        self.view.set({"settings": "a"})
        self.view.flush()
        self.kube.configmap["data"] = {}
        self.view.flush()
        self.assertEqual(self.kube.configmap["data"], {})
        self.view.recheck()
        self.view.flush()
        self.assertEqual((self.kube.puts, self.kube.configmap["data"]), (2, {"settings": "a"}))
        # An unchanged view is only read.
        self.view.recheck()
        self.view.flush()
        self.assertEqual((self.kube.gets, self.kube.puts), (3, 2))

    def test_a_failed_write_is_tried_again(self):
        self.kube.failures = 1
        self.view.set({"settings": "a"})
        with self.assertRaises(KubernetesError):
            self.view.flush()
        self.view.flush()
        self.assertEqual(self.kube.configmap["data"], {"settings": "a"})


if __name__ == "__main__":
    unittest.main()
