"""netinstall_devices: the device Secret's schema, its errors and the
cloud-init files it renders (golden files)."""
import base64
import contextlib
import dataclasses
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import yaml

import imager_cloudinit
import netinstall_devices as nd

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / "testdata/netinstall"
EXAMPLE = ROOT / "netinstall/devices.example.yaml"

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA test"
MAC = "dc:a6:32:00:00:01"
# Values that must never appear in an error, a repr or the CLI's output.
HASH = "$y$j9T$secretsecretsecretsecr$SECRETSECRETSECRETSECRETSECRETSECRETSECRET1"
TOKEN = "secret-token-SECRET-000001"
SSID = "secret-ssid"
PASSPHRASE = "secret-passphrase"


def document(device=None, defaults=None, mac=MAC):
    """A valid devices.yaml as text, with fields replaced or added."""
    base = {
        "image": "pi-forge-nixos-ao-rpi4", "channel": "latest", "disk": "sd",
        "user": {"name": "pi-forge", "password_hash": HASH}, "ssh_authorized_keys": [KEY],
        "wifi": {"ssid": SSID, "password": PASSPHRASE, "country": "DE"},
    }
    base.update(defaults or {})
    own = {"hostname": "pi-1", "install_token": TOKEN}
    own.update(device or {})
    return yaml.safe_dump({"defaults": base, "devices": {mac: own}})


class Errors(unittest.TestCase):
    """One readable line per problem, naming the device and the field."""

    def errors(self, text):
        with self.assertRaises(nd.SchemaError) as raised:
            nd.load(text)
        for secret in (HASH, TOKEN, SSID, PASSPHRASE, "hunter2-plain"):
            self.assertNotIn(secret, str(raised.exception))
        return raised.exception.errors

    def assertError(self, text, expected):
        self.assertIn(expected, self.errors(text))

    def test_valid_document(self):
        device = nd.load(document())[MAC]
        self.assertEqual((device.image.name, device.image.asset, device.image.init_format),
                         ("pi-forge-nixos-ao-rpi4", "pi-forge-nixos-ao-rpi4.img.xz", "cloudinit"))
        self.assertEqual((device.channel, device.disk, device.hostname, device.user), ("latest", "sd", "pi-1", "pi-forge"))
        self.assertEqual((device.install_token, device.password_hash), (TOKEN, HASH))
        self.assertFalse(device.passwordless_sudo)

    def test_images(self):
        for image in nd.IMAGES:
            with self.subTest(image=image):
                self.assertEqual(nd.load(document({"image": image}))[MAC].image.name, image)
        for image in nd.PI3_IMAGES:
            with self.subTest(image=image):
                self.assertError(document({"image": image}), f"device {MAC}: image: {image} is a Raspberry Pi 3 "
                                 "image; the network install is for the Raspberry Pi 4 only")
        self.assertError(document({"image": "raspios-lite"}), f"device {MAC}: image: 'raspios-lite' is not a Pi 4 "
                         "image; use one of pi-forge-ao, pi-forge-emeet, pi-forge-nixos-ao-rpi4, pi-forge-nixos-emeet-rpi4")

    def test_images_match_the_build_matrices(self):
        import json
        built = {entry["image"] for os_name in ("raspios", "nixos")
                 for entry in json.loads((ROOT / f"os/{os_name}/matrix.json").read_text())["include"]}
        self.assertEqual(built, set(nd.IMAGES) | set(nd.PI3_IMAGES))

    def test_channels(self):
        for channel in ("latest", "nightly", "v0.3.1", "v1.0.0-rc.1"):
            with self.subTest(channel=channel):
                self.assertEqual(nd.load(document({"channel": channel}))[MAC].channel, channel)
        for channel in ("0.3.1", "stable", "v", "v1/2"):
            with self.subTest(channel=channel):
                self.assertError(document({"channel": channel}), f"device {MAC}: channel: {channel!r} is no channel; "
                                 "use a v* release tag, latest or nightly")

    def test_disk(self):
        self.assertEqual(nd.load(document({"disk": "usb"}))[MAC].disk, "usb")
        self.assertError(document({"disk": "nvme"}), f"device {MAC}: disk: 'nvme' is no disk; use sd or usb")

    def test_hostname(self):
        for hostname in ("Pi-1", "-pi", "pi_1", "a" * 64, "pi.local"):
            with self.subTest(hostname=hostname):
                self.assertTrue(any(error.startswith(f"device {MAC}: hostname: ")
                                    for error in self.errors(document({"hostname": hostname}))))

    def test_plain_password_is_refused(self):
        self.assertError(document({"user": {"name": "pi-forge", "password": "hunter2-plain"}}),
                         f"device {MAC}: user.password: a plain password is refused; give password_hash, "
                         "such as `mkpasswd -m yescrypt` prints")
        self.assertError(document({"user": {"name": "pi-forge", "password_hash": "hunter2-plain"}}),
                         f"device {MAC}: user.password_hash: must be a crypt(3) hash ($y$..., $6$..., ...), "
                         "such as `mkpasswd -m yescrypt` prints; a plain password is refused")

    def test_user(self):
        self.assertEqual(nd.load(document({"user": {"name": "pi"}}))[MAC].password_hash, "")
        self.assertError(document({"user": {"password_hash": HASH}}), f"device {MAC}: user.name: missing")
        for name in ("root", "Pi", "1pi", "a" * 33):
            with self.subTest(name=name):
                self.assertTrue(any(error.startswith(f"device {MAC}: user.name: ")
                                    for error in self.errors(document({"user": {"name": name}}))))
        self.assertError(document({"user": {"name": "pi", "shell": "/bin/sh"}}),
                         f"device {MAC}: user.shell: unknown field; the fields are name, password_hash")

    def test_ssh_keys(self):
        cases = {
            "-----BEGIN OPENSSH PRIVATE KEY-----": "key 1 is a private key; give the public key, the line of the .pub file",
            "ssh-dss AAAAB3NzaC1kc3M=": "key 1 must be a public key line: TYPE KEY [COMMENT], with TYPE one of "
                                        + ", ".join(nd.SSH_KEY_TYPES),
            "ssh-ed25519 not-base64!": "key 1 its key is not valid base64 of an SSH public key",
            "ssh-rsa " + KEY.split()[1]: "key 1 its key is of type ssh-ed25519, the line says ssh-rsa",
            f"{KEY}\n{KEY}": "key 1 must be one line",
        }
        for key, message in cases.items():
            with self.subTest(key=key):
                self.assertError(document({"ssh_authorized_keys": [key]}), f"device {MAC}: ssh_authorized_keys: {message}")
        self.assertError(document({"ssh_authorized_keys": []}),
                         f"device {MAC}: ssh_authorized_keys: must be a list of one or more SSH public keys, YAML read a list")

    def test_wifi(self):
        open_network = nd.load(document({"wifi": {"ssid": "n", "country": "nl"}}))[MAC].wifi
        self.assertEqual((open_network.ssid, open_network.password, open_network.country), ("n", "", "NL"))
        self.assertIsNone(nd.load(document({"wifi": None}))[MAC].wifi)
        cases = {
            "password": ({"ssid": "n", "password": "short", "country": "DE"},
                         "must be 8 to 63 printable ASCII characters or 64 hex digits; leave it out for an open network"),
            "ssid": ({"ssid": "x" * 33, "country": "DE"}, "must be a string of 1 to 32 bytes without control characters"),
            "country": ({"ssid": "n", "country": "DEU"}, "must be a two-letter country code such as DE"),
        }
        for name, (wifi, message) in cases.items():
            with self.subTest(field=name):
                self.assertError(document({"wifi": wifi}), f"device {MAC}: wifi.{name}: {message}")
        self.assertError(document({"wifi": {"ssid": "n"}}), f"device {MAC}: wifi.country: missing")

    def test_yaml_booleans_get_a_hint(self):
        text = document().replace("country: DE", "country: NO")
        self.assertError(text, "defaults: wifi.country: must be a two-letter country code such as DE "
                               "(YAML reads NO as false: quote it)")
        self.assertError(document({"keyboard": True}), f"device {MAC}: keyboard: must be a string, YAML read true or false; quote it")
        self.assertError(document({"passwordless_sudo": "yes please"}),
                         f"device {MAC}: passwordless_sudo: must be true or false, YAML read a string")

    def test_timezone_and_keyboard(self):
        device = nd.load(document({"timezone": "America/Argentina/Buenos_Aires", "keyboard": "us"}))[MAC]
        self.assertEqual((device.timezone, device.keyboard), ("America/Argentina/Buenos_Aires", "us"))
        self.assertError(document({"timezone": "Europe/Berlin; rm"}),
                         f"device {MAC}: timezone: 'Europe/Berlin; rm' is no time zone name such as Europe/Berlin")
        self.assertError(document({"keyboard": "de(nodeadkeys)"}),
                         f"device {MAC}: keyboard: 'de(nodeadkeys)' is no keyboard layout such as de or us")

    def test_install_token(self):
        message = ("must be 22 to 128 letters, digits and . _ ~ -, such as "
                   "`python3 -c 'import secrets; print(secrets.token_urlsafe(16))'` prints")
        for token in ("2026-12-29.1", "x" * 129, "a token with spaces 0000", 12345678901234567890123):
            with self.subTest(token=token):
                self.assertError(document({"install_token": token}), f"device {MAC}: install_token: {message}")
        self.assertError(document({"install_token": None}), f"device {MAC}: install_token: missing")

    def test_agent(self):
        self.assertFalse(nd.load(document())[MAC].agent_enabled)
        self.assertTrue(nd.load(document({"agent": {"enabled": True}}))[MAC].agent_enabled)
        self.assertTrue(nd.load(document(defaults={"agent": {"enabled": True}}))[MAC].agent_enabled)
        # The device's own value replaces the default; null removes it.
        self.assertFalse(nd.load(document({"agent": {"enabled": False}}, {"agent": {"enabled": True}}))[MAC].agent_enabled)
        self.assertFalse(nd.load(document({"agent": None}, {"agent": {"enabled": True}}))[MAC].agent_enabled)
        self.assertError(document({"agent": {"enabled": "yes"}}),
                         f"device {MAC}: agent.enabled: must be true or false, YAML read a string")
        self.assertError(document({"agent": {}}), f"device {MAC}: agent.enabled: missing")
        self.assertError(document({"agent": True}), f"device {MAC}: agent: must be a mapping, YAML read true or false")
        self.assertError(document({"agent": {"enabled": True, "server": "x"}}),
                         f"device {MAC}: agent.server: unknown field; the fields are enabled")

    def test_device_only_fields_are_refused_in_defaults(self):
        for name, value in (("hostname", "pi"), ("install_token", TOKEN)):
            with self.subTest(field=name):
                self.assertError(document(defaults={name: value}), f"defaults: {name}: set it per device, not in defaults")

    def test_required_fields(self):
        text = yaml.safe_dump({"devices": {MAC: {"hostname": "pi-1", "install_token": TOKEN}}})
        errors = self.errors(text)
        for name in ("image", "channel", "disk", "user", "ssh_authorized_keys"):
            self.assertIn(f"device {MAC}: {name}: missing; set it for the device or in defaults", errors)
        self.assertError(document({"image": None}), f"device {MAC}: image: missing; set it for the device or in defaults")

    def test_unknown_fields_and_sections(self):
        self.assertError(document({"hostnme": "pi"}), f"device {MAC}: hostnme: unknown field; the fields are "
                         + ", ".join(nd.FIELDS))
        self.assertError(document() + "extra: 1\n", "extra: unknown section; the sections are defaults and devices")

    def test_device_keys(self):
        self.assertError(document(mac="DC:A6:32:00:00:01"), "device DC:A6:32:00:00:01: write the MAC as dc:a6:32:00:00:01")
        self.assertError(document(mac="pi-1"), "device 'pi-1': the key must be the MAC of the device's Ethernet port, "
                         "such as dc:a6:32:00:00:01")
        # YAML 1.1 reads an unquoted MAC such as this one as a number in base 60.
        text = document(mac="12:34:56:12:34:56").replace("'12:34:56:12:34:56'", "12:34:56:12:34:56")
        self.assertIsInstance(next(iter(yaml.safe_load(text)["devices"])), int)
        self.assertError(text, "YAML read a device key as a number; quote MAC addresses")

    def test_duplicates(self):
        twice = document() + f"  '{MAC}':\n    hostname: pi-2\n    install_token: other-token-000000000001\n"
        errors = self.errors(twice)
        self.assertEqual(len(errors), 1)
        self.assertRegex(errors[0], rf"^not valid YAML: line \d+, column 3: the key '{MAC}' is given twice$")
        other = "dc:a6:32:00:00:02"
        same_token = document() + f"  '{other}':\n    hostname: pi-2\n    install_token: {TOKEN}\n"
        self.assertError(same_token, f"devices {MAC}, {other}: install_token: the same value is set for more than one device")
        same_name = document() + f"  '{other}':\n    hostname: pi-1\n    install_token: other-token-000000000001\n"
        self.assertError(same_name, f"devices {MAC}, {other}: hostname: pi-1 is set for more than one device")

    def test_yaml_errors_name_the_place_not_the_text(self):
        text = f"defaults:\n  wifi: {{password: {PASSPHRASE}\ndevices: {{}}\n"
        errors = self.errors(text)
        self.assertEqual(len(errors), 1)
        self.assertRegex(errors[0], r"^not valid YAML: line \d+, column \d+: ")
        self.assertError("[]", "the file must be a mapping with defaults and devices, YAML read a list")
        self.assertError("defaults: {}\n", "devices: must be a mapping of device keys to settings, YAML read null")

    def test_a_broken_default_is_reported_once(self):
        errors = self.errors(document(defaults={"disk": "nvme"}))
        self.assertEqual(errors, ["defaults: disk: 'nvme' is no disk; use sd or usb"])

    def test_every_problem_is_reported(self):
        errors = self.errors(document({"disk": "nvme", "channel": "stable", "image": "pi-forge-nixos-ao-rpi3"}))
        self.assertEqual(len(errors), 3)

    def test_an_empty_device_list_is_valid(self):
        self.assertEqual(nd.load("devices: {}\n"), {})

    def test_repr_holds_no_secret(self):
        text = repr(nd.load(document())[MAC])
        for secret in (HASH, TOKEN, SSID, PASSPHRASE, KEY):
            self.assertNotIn(secret, text)


class Rendering(unittest.TestCase):
    """The golden files: Imager's own generator wrote expected/ for devices.yaml."""

    @classmethod
    def setUpClass(cls):
        cls.devices = nd.load_file(FIXTURE / "devices.yaml")

    def test_golden_files(self):
        expected_dirs = {path.name for path in (FIXTURE / "expected").iterdir()}
        self.assertEqual(expected_dirs, {device.hostname for device in self.devices.values()})
        for device in self.devices.values():
            with self.subTest(device=device.hostname):
                directory = FIXTURE / "expected" / device.hostname
                expected = {path.name: path.read_text(encoding="utf-8") for path in directory.iterdir()}
                self.assertEqual(device.cloud_init(), expected)

    def test_the_fixture_covers_both_families_sudo_and_wifi(self):
        covered = {(device.image.init_format, device.passwordless_sudo, device.wifi is not None)
                   for device in self.devices.values()}
        self.assertEqual(covered, {(init_format, sudo, wifi) for init_format in imager_cloudinit.INIT_FORMATS
                                   for sudo in (True, False) for wifi in (True, False)})

    def test_user_data_is_cloud_config_yaml(self):
        for device in self.devices.values():
            with self.subTest(device=device.hostname):
                files = device.cloud_init()
                self.assertTrue(files["user-data"].startswith("#cloud-config\n"))
                config = yaml.safe_load(files["user-data"])
                self.assertEqual(config["hostname"], device.hostname)
                self.assertEqual(config["user"]["ssh_authorized_keys"], list(device.ssh_authorized_keys))
                self.assertEqual(config["user"]["sudo"], "ALL=(ALL) NOPASSWD:ALL" if device.passwordless_sudo else None)
                self.assertEqual("network-config" in files, device.wifi is not None)
                if device.wifi:
                    wlan = yaml.safe_load(files["network-config"])["network"]["wifis"]["wlan0"]
                    self.assertEqual(list(wlan["access-points"]), [device.wifi.ssid])

    def test_the_agents_configuration_on_both_families(self):
        # The golden files' devices, with the agent on: user-data gets one
        # write_files entry after Imager's own lines, which stay as they are.
        enrollment = nd.AgentEnrollment(server="192.168.1.23:8067", proof="proof-SECRET-" + "p" * 30)
        for device in self.devices.values():
            with self.subTest(device=device.hostname, init_format=device.image.init_format):
                imager = device.cloud_init()
                on = dataclasses.replace(device, agent_enabled=True).cloud_init(enrollment)
                self.assertEqual(on.keys(), imager.keys())
                self.assertEqual(on.get("network-config"), imager.get("network-config"))
                self.assertTrue(on["user-data"].startswith(imager["user-data"]))
                config = yaml.safe_load(on["user-data"])
                self.assertEqual({key: value for key, value in config.items() if key != "write_files"},
                                 yaml.safe_load(imager["user-data"]))
                (entry,) = config["write_files"]
                self.assertEqual(entry, {"path": "/var/lib/pi-forge-agent/enrollment.json", "owner": "root:root",
                                         "permissions": "0600", "content": entry["content"]})
                self.assertEqual(json.loads(entry["content"]),
                                 {"server": "192.168.1.23:8067", "enrollment_proof": "proof-SECRET-" + "p" * 30})
        self.assertNotIn("proof-SECRET", repr(enrollment))

    def test_with_the_agent_off_user_data_is_imagers(self):
        enrollment = nd.AgentEnrollment(server="192.168.1.23:8067", proof="proof-SECRET-" + "p" * 30)
        for device in self.devices.values():
            with self.subTest(device=device.hostname):
                self.assertFalse(device.agent_enabled)
                self.assertEqual(device.cloud_init(enrollment), device.cloud_init())

    def test_nixos_runs_cloud_inits_write_files(self):
        # What the agent's entry needs of the NixOS images.
        base = (ROOT / "os/nixos/modules/base.nix").read_text(encoding="utf-8")
        modules = base[base.index("cloud_init_modules"):base.index("cloud_config_modules")]
        self.assertIn('"write-files"', modules)

    def test_nixos_reads_the_wifi_of_network_config(self):
        spec = importlib.util.spec_from_file_location("pi_forge_network", ROOT / "os/nixos/files/pi_forge_network.py")
        network = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(network)
        for device in self.devices.values():
            if device.wifi is None or device.image.init_format != imager_cloudinit.NIXOS:
                continue
            with self.subTest(device=device.hostname):
                files, regdom, skipped = network.wifi_connections(yaml.safe_load(device.cloud_init()["network-config"]))
                self.assertEqual((len(files), regdom, skipped), (1, device.wifi.country, []))
                ssid = "".join(f"{byte};" for byte in device.wifi.ssid.encode())
                self.assertIn(f"ssid={ssid}\n", next(iter(files.values())))
                self.assertIn(f"psk={device.wifi.password}\n", next(iter(files.values())))


class Evaluate(unittest.TestCase):
    """evaluate: every device key's summary, valid or not, for the device view."""

    def test_a_valid_device(self):
        evaluation = nd.evaluate(document({"agent": {"enabled": True}}))
        self.assertEqual((evaluation.errors, list(evaluation.devices)), ([], [MAC]))
        self.assertEqual(evaluation.summaries, {MAC: nd.Summary(
            key=MAC, valid=True, hostname="pi-1", image="pi-forge-nixos-ao-rpi4", channel="latest", disk="sd",
            agent_enabled=True)})

    def test_an_invalid_device_keeps_its_valid_fields(self):
        evaluation = nd.evaluate(document({"image": "pi-forge-nixos-ao-rpi3", "disk": "nvme"}))
        self.assertEqual(evaluation.devices, {})
        self.assertEqual(len(evaluation.errors), 2)
        # Its own broken image is no value, not the default's.
        self.assertEqual(evaluation.summaries[MAC], nd.Summary(key=MAC, valid=False, hostname="pi-1", channel="latest"))

    def test_a_broken_default_makes_every_device_invalid(self):
        evaluation = nd.evaluate(document(defaults={"channel": "stable"}))
        self.assertFalse(evaluation.summaries[MAC].valid)
        self.assertEqual(evaluation.summaries[MAC].channel, "")

    def test_unreadable_documents(self):
        for text in ("{", "[]", "devices: 1"):
            with self.subTest(text=text):
                evaluation = nd.evaluate(text)
                self.assertTrue(evaluation.errors)
                self.assertEqual((evaluation.devices, evaluation.summaries), ({}, {}))

    def test_load_is_evaluate_without_errors(self):
        self.assertEqual(nd.load(document()), nd.evaluate(document()).devices)


class MergeRollout(unittest.TestCase):
    """merge_rollout: a rollout sets image, channel and install_token, and
    optionally wifi (pi-forge#104)."""

    def test_merges_the_three_fields(self):
        device = nd.load(document())[MAC]
        merged = nd.merge_rollout(device, {"image": "pi-forge-emeet", "channel": "nightly",
                                           "install_token": "rollout-" + TOKEN})
        self.assertEqual((merged.image.name, merged.channel, merged.install_token),
                         ("pi-forge-emeet", "nightly", "rollout-" + TOKEN))
        self.assertEqual(merged.cloud_init().keys(), device.cloud_init().keys())
        self.assertEqual((merged.hostname, merged.wifi, merged.password_hash), (device.hostname, device.wifi, HASH))

    def test_errors_hold_no_token(self):
        device = nd.load(document())[MAC]
        with self.assertRaises(nd.SchemaError) as raised:
            nd.merge_rollout(device, {"image": "pi-forge-emeet", "install_token": TOKEN[:10], "user": None})
        self.assertEqual(raised.exception.errors, [
            f"rollout {MAC}: 1 unknown field; the fields are image, channel, install_token, wifi",
            f"rollout {MAC}: channel: missing",
            f"rollout {MAC}: install_token: must be 22 to 128 letters, digits and . _ ~ -, such as "
            "`python3 -c 'import secrets; print(secrets.token_urlsafe(16))'` prints",
        ])
        self.assertNotIn(TOKEN[:10], str(raised.exception))
        with self.assertRaises(nd.SchemaError):
            nd.merge_rollout(device, ["pi-forge-emeet"])

    def test_errors_hold_no_value(self):
        # Such as a token put into the wrong field, or as a field's name.
        device = nd.load(document())[MAC]
        for values, error in (
            ({"image": TOKEN, "channel": "nightly", "install_token": "rollout-" + TOKEN},
             f"rollout {MAC}: image: is not a Raspberry Pi 4 image; use one of {', '.join(nd.IMAGES)}"),
            ({"image": "pi-forge-nixos-ao-rpi3", "channel": "nightly", "install_token": "rollout-" + TOKEN},
             f"rollout {MAC}: image: is not a Raspberry Pi 4 image; use one of {', '.join(nd.IMAGES)}"),
            ({"image": "pi-forge-emeet", "channel": TOKEN, "install_token": "rollout-" + TOKEN},
             f"rollout {MAC}: channel: is no channel; use a v* release tag, latest or nightly"),
            ({"image": "pi-forge-emeet", "channel": 3, "install_token": "rollout-" + TOKEN},
             f"rollout {MAC}: channel: must be a string, YAML read a number; quote it"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN, TOKEN: 1,
              "disk": None}, f"rollout {MAC}: 2 unknown fields; the fields are image, channel, install_token, wifi"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
              "wifi": {"ssid": "n", "country": "DE", TOKEN: "x"}},
             f"rollout {MAC}: wifi: must be a mapping of ssid, password, country"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN, "wifi": None},
             f"rollout {MAC}: wifi: must be a mapping of ssid, password, country"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
              "wifi": {"ssid": "n", "country": "DE", "password": "short-" + TOKEN[:1]}},
             f"rollout {MAC}: wifi.password: must be 8 to 63 printable ASCII characters or 64 hex digits; "
             "leave it out for an open network"),
        ):
            with self.subTest(error=error), self.assertRaises(nd.SchemaError) as raised:
                nd.merge_rollout(device, values)
            self.assertEqual(raised.exception.errors, [error])
            self.assertNotIn(TOKEN, str(raised.exception))
            self.assertNotIn("rpi3", str(raised.exception))


    def test_a_rollout_s_wifi_replaces_the_settings(self):
        device = nd.load(document())[MAC]
        values = {"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
                  "wifi": {"ssid": "Rollout network", "password": "rollout-passphrase", "country": "nl"}}
        merged = nd.merge_rollout(device, values)
        self.assertEqual(merged.wifi, nd.Wifi(ssid="Rollout network", country="NL", password="rollout-passphrase"))
        self.assertNotEqual(merged.wifi, device.wifi)
        self.assertIn("Rollout network", merged.cloud_init()["network-config"])
        self.assertNotIn("Rollout network", repr(merged))
        self.assertNotIn("rollout-passphrase", repr(merged))
        # An open network: no password.
        values["wifi"] = {"ssid": "Open", "country": "DE"}
        self.assertEqual(nd.merge_rollout(device, values).wifi, nd.Wifi(ssid="Open", country="DE"))
        # Without wifi, the settings' own stays, none included.
        del values["wifi"]
        self.assertEqual(nd.merge_rollout(device, values).wifi, device.wifi)
        no_wifi = dataclasses.replace(device, wifi=None)
        self.assertIsNone(nd.merge_rollout(no_wifi, values).wifi)

    def test_wifi_errors_hold_no_value(self):
        device = nd.load(document())[MAC]
        base = {"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN}
        for wifi in ({"ssid": "secret-net-" + "x" * 30, "country": "DE"}, {"ssid": "secret-net", "country": "secret"},
                     {"ssid": "secret-net", "country": "DE", "password": "secret\n-passphrase"},
                     {"country": "DE", "password": "secret-passphrase"}, "secret-net"):
            with self.subTest(wifi=wifi), self.assertRaises(nd.SchemaError) as raised:
                nd.merge_rollout(device, {**base, "wifi": wifi})
            self.assertNotIn("secret", str(raised.exception))
            self.assertEqual(len(raised.exception.errors), 1)


class Example(unittest.TestCase):
    def test_the_example_is_valid_and_holds_placeholders_only(self):
        devices = nd.load_file(EXAMPLE)
        self.assertEqual(len(devices), 2)
        for device in devices.values():
            self.assertTrue(device.install_token.startswith("placeholder-"))
            self.assertEqual(device.password_hash, "")
            for key in device.ssh_authorized_keys:
                # The all-zero ed25519 key: nobody holds a private key for it.
                self.assertEqual(key.split()[1], "AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43)


class CommandLine(unittest.TestCase):
    def run_check(self, text):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / nd.SECRET_KEY
            path.write_text(text, encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = nd.main(["check", str(path)])
        return code, out.getvalue().replace(str(path), "FILE"), err.getvalue().replace(str(path), "FILE")

    def test_check_lists_devices_without_secrets(self):
        code, out, err = self.run_check(document())
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"{MAC}: pi-1, pi-forge-nixos-ao-rpi4 (latest) on sd\nFILE: 1 device, valid\n")

    def test_check_fails_with_the_errors(self):
        code, out, err = self.run_check(document({"disk": "nvme", "install_token": "short"}))
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, textwrap.dedent(f"""\
            FILE: device {MAC}: disk: 'nvme' is no disk; use sd or usb
            FILE: device {MAC}: install_token: must be 22 to 128 letters, digits and . _ ~ -, such as `python3 -c 'import secrets; print(secrets.token_urlsafe(16))'` prints
            """))

    def test_check_shows_the_agent(self):
        code, out, _ = self.run_check(document({"agent": {"enabled": True}}))
        self.assertEqual(code, 0)
        self.assertIn(f"{MAC}: pi-1, pi-forge-nixos-ao-rpi4 (latest) on sd, agent on\n", out)

    def test_check_of_a_missing_file(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nd.main(["check", os.devnull + "-missing"])
        self.assertEqual(code, 1)
        self.assertIn("cannot read it: FileNotFoundError", err.getvalue())


# Stands in for kubectl: records its arguments and standard input in
# $FAKE_KUBECTL, and exits with $FAKE_KUBECTL_EXIT after printing what it
# read, as an error of kubectl may quote the object.
# A kubectl that records its calls and keeps the Secret in FAKE_KUBECTL/secret.json:
# apply sets the data and keeps the annotations, as server-side apply keeps
# the fields of other managers; patch applies a JSON merge patch.
FAKE_KUBECTL = """\
#!{python}
import json, os, sys
from pathlib import Path
record = Path(os.environ["FAKE_KUBECTL"])
data = sys.stdin.read()
arguments = [a for a in sys.argv[1:] if not a.startswith(("--kubeconfig=", "--context=", "--namespace="))]
record.joinpath("calls").open("a").write(json.dumps({{"argv": sys.argv[1:], "stdin": data}}) + "\\n")
code = int(os.environ.get("FAKE_KUBECTL_EXIT", "0"))
if arguments[0] == "patch":
    code = code or int(os.environ.get("FAKE_KUBECTL_PATCH_EXIT", "0"))
if code:
    print("error: " + data + " ".join(sys.argv), file=sys.stderr)
    sys.exit(code)
stored = record / "secret.json"
current = json.loads(stored.read_text()) if stored.exists() else None
if arguments[0] == "apply":
    manifest = json.loads(data)
    if current:
        manifest["metadata"] = {{**current["metadata"], **manifest["metadata"]}}
    current = manifest
elif arguments[0] == "patch":
    patch = json.loads(next(a for a in arguments if a.startswith("--patch="))[len("--patch="):])
    annotations = current["metadata"].get("annotations", {{}})
    for key, value in patch["metadata"]["annotations"].items():
        if value is None:
            annotations.pop(key, None)
        else:
            annotations[key] = value
    current["metadata"]["annotations"] = annotations
stored.write_text(json.dumps(current))
print("secret/pi-forge-devices")
"""


class Apply(unittest.TestCase):
    """apply: check, mode 0600, the Secret through kubectl, and no value printed."""

    SECRETS = (HASH, TOKEN, SSID, PASSPHRASE, KEY.split()[1])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        kubectl = bin_dir / "kubectl"
        kubectl.write_text(FAKE_KUBECTL.format(python=sys.executable), encoding="utf-8")
        kubectl.chmod(0o755)
        self.record = self.root / "record"
        self.record.mkdir()
        environment = {"FAKE_KUBECTL": str(self.record), "HOME": str(self.root / "home"),
                       "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        patcher = mock.patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.file = self.root / "devices.yaml"

    def write(self, text, mode=0o600, path=None):
        path = path or self.file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nd.main(list(argv))
        for secret in self.SECRETS:
            self.assertNotIn(secret, out.getvalue())
            self.assertNotIn(secret, err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def calls(self):
        path = self.record / "calls"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_applies_the_secret_with_the_file_unchanged(self):
        text = document({"agent": {"enabled": True}})
        self.write(text)
        code, out, err = self.run_main("apply", str(self.file))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"{MAC}: pi-1, pi-forge-nixos-ao-rpi4 (latest) on sd, agent on\n"
                              f"{self.file}: 1 device, valid\n"
                              f"{self.file}: applied as the Secret pi-forge/pi-forge-devices, key devices.yaml\n")
        call, patch = self.calls()
        self.assertEqual(call["argv"], ["apply", "--server-side", "--force-conflicts",
                                        "--field-manager=pi-forge-devices", "--output=name", "--filename=-"])
        self.assertEqual(patch, {"argv": [
            "--namespace=pi-forge", "patch", "secret", "pi-forge-devices", "--type=merge", "--output=name",
            "--field-manager=pi-forge-devices",
            '--patch={"metadata": {"annotations": {"kubectl.kubernetes.io/last-applied-configuration": null}}}'],
            "stdin": ""})
        secret = json.loads(call["stdin"])
        self.assertEqual(secret["metadata"], {"name": "pi-forge-devices", "namespace": "pi-forge"})
        self.assertEqual((secret["kind"], secret["type"], list(secret["data"])), ("Secret", "Opaque", ["devices.yaml"]))
        self.assertEqual(base64.b64decode(secret["data"]["devices.yaml"]).decode(), text)
        # Server-side apply: no annotation keeps a copy of the data.
        self.assertNotIn("annotations", secret["metadata"])
        self.assertEqual(self.stored()["metadata"]["annotations"], {})

    def stored(self):
        return json.loads((self.record / "secret.json").read_text())

    def test_removes_the_copy_a_client_side_apply_left(self):
        # As lair's client-side kubectl apply left the Secret: with a copy of
        # its data in the annotation, and another annotation, which stays.
        old = nd.secret(document().encode())
        (self.record / "secret.json").write_text(json.dumps({**old, "metadata": {**old["metadata"], "annotations": {
            nd.LAST_APPLIED: json.dumps(old), "example.com/note": "kept"}}}))
        self.write(document())
        code, out, err = self.run_main("apply", str(self.file))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.stored()["metadata"]["annotations"], {"example.com/note": "kept"})
        self.assertNotIn(base64.b64encode(document().encode()).decode()[:40], out)

    def test_a_failed_annotation_removal_fails_apply(self):
        self.write(document())
        with mock.patch.dict(os.environ, {"FAKE_KUBECTL_PATCH_EXIT": "1"}):
            code, out, err = self.run_main("apply", str(self.file))
        self.assertEqual(code, 1)
        self.assertNotIn("applied as", out)
        self.assertEqual(err, f"{self.file}: kubectl failed to remove the annotation "
                              "kubectl.kubernetes.io/last-applied-configuration of the Secret pi-forge/pi-forge-devices "
                              "(exit status 1); its output is not shown, as it may quote the file's values. Check that "
                              "kubectl reaches the cluster and may patch Secrets in the namespace pi-forge.\n")

    def test_no_secret_on_the_command_line(self):
        self.write(document())
        self.run_main("apply", str(self.file), "--context", "nuc", "--kubeconfig", "/k/config")
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call["argv"][:2], ["--kubeconfig=/k/config", "--context=nuc"])
            for secret in self.SECRETS:
                self.assertNotIn(secret, " ".join(call["argv"]))

    def test_the_default_file(self):
        path = self.write(document(), path=self.root / "home/.config/pi-forge/devices.yaml")
        code, out, _ = self.run_main("apply")
        self.assertEqual(code, 0)
        self.assertIn(f"{path}: applied as the Secret pi-forge/pi-forge-devices", out)
        self.assertEqual(len(self.calls()), 2)

    def test_refuses_a_mode_other_than_0600(self):
        for mode in (0o644, 0o640, 0o604, 0o400, 0o700, 0o666):
            with self.subTest(mode=f"{mode:04o}"):
                self.write(document(), mode=mode)
                code, out, err = self.run_main("apply", str(self.file))
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(err, f"{self.file}: its mode is {mode:04o}; it holds secrets, so it must be 0600: "
                                      "chmod 600 it\n")
        self.assertEqual(self.calls(), [])

    def test_refuses_an_invalid_file_without_kubectl(self):
        self.write(document({"disk": "nvme"}))
        code, out, err = self.run_main("apply", str(self.file))
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, f"{self.file}: device {MAC}: disk: 'nvme' is no disk; use sd or usb\n")
        self.assertEqual(self.calls(), [])

    def test_refuses_what_is_no_readable_file(self):
        code, _, err = self.run_main("apply", str(self.root / "missing.yaml"))
        self.assertEqual(code, 1)
        self.assertIn("cannot read it: FileNotFoundError", err)
        directory = self.root / "directory"
        directory.mkdir(mode=0o700)
        code, _, err = self.run_main("apply", str(directory))
        self.assertEqual((code, err), (1, f"{directory}: it is not a regular file\n"))
        # A FIFO is refused at once: opening it does not wait for a writer.
        fifo = self.root / "fifo.yaml"
        os.mkfifo(fifo, 0o600)
        code, _, err = self.run_main("apply", str(fifo))
        self.assertEqual((code, err), (1, f"{fifo}: it is not a regular file\n"))
        self.file.write_bytes(b"\xff\xfe")
        self.file.chmod(0o600)
        code, _, err = self.run_main("apply", str(self.file))
        self.assertEqual((code, err), (1, f"{self.file}: it is not UTF-8\n"))
        self.assertEqual(self.calls(), [])

    def test_a_kubectl_failure_shows_no_value(self):
        self.write(document())
        with mock.patch.dict(os.environ, {"FAKE_KUBECTL_EXIT": "1"}):
            code, out, err = self.run_main("apply", str(self.file))
        self.assertEqual(code, 1)
        self.assertNotIn("applied", out)
        self.assertIn("kubectl failed to apply the Secret pi-forge/pi-forge-devices (exit status 1)", err)
        self.assertEqual(len(self.calls()), 1)
        self.assertNotIn(base64.b64encode(document().encode()).decode()[:40], err)

    def test_without_kubectl(self):
        self.write(document())
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "nothing")}):
            code, _, err = self.run_main("apply", str(self.file))
        self.assertEqual(code, 1)
        self.assertIn("cannot run kubectl: FileNotFoundError", err)


if __name__ == "__main__":
    unittest.main()
