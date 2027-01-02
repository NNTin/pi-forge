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
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import yaml

import imager_cloudinit
import imager_settings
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
ROLLOUT_TOPS = ("image, channel, install_token, hostname, timezone, keyboard, user, passwordless_sudo, ssh, "
                "ssh_authorized_keys, wifi, interfaces")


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
        self.assertError(document({"image": "raspios-lite"}), f"device {MAC}: image: 'raspios-lite' is not a "
                         "Raspberry Pi 4 image; use one of pi-forge-ao, pi-forge-emeet, pi-forge-nixos-ao-rpi4, pi-forge-nixos-emeet-rpi4")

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
        for name in ("image", "channel", "disk", "user"):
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

    def test_the_fixture_covers_every_setting(self):
        # pi-forge#113: each setting of devices.yaml is on for some device.
        on = set()
        for device in self.devices.values():
            settings = device.imager_settings()
            on |= {field.name for field in dataclasses.fields(settings)
                   if getattr(settings, field.name) != field.default}
        ports = {setting.port for setting in nd.SETTING_FIELDS.values()}
        self.assertEqual(ports - on, set())
        self.assertIn(False, {device.ssh_enabled for device in self.devices.values()})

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
                # The keys only while SSH is on; the user with keys or a password.
                keys = list(device.ssh_authorized_keys) if device.ssh_enabled else []
                user = config.get("user", {})
                self.assertEqual(user.get("ssh_authorized_keys", []), keys)
                self.assertEqual("user" in config, bool(keys or device.password_hash))
                if "user" in config:
                    self.assertEqual(user["sudo"], "ALL=(ALL) NOPASSWD:ALL" if device.passwordless_sudo else None)
                self.assertEqual(config.get("ssh_pwauth"), device.ssh_password_authentication
                                 if device.ssh_enabled else None)
                self.assertEqual("rpi" in config, device.interfaces != nd.Interfaces())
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
        summary = evaluation.summaries[MAC]
        self.assertEqual((summary.key, summary.valid, summary.hostname, summary.image, summary.channel, summary.disk,
                          summary.agent_enabled), (MAC, True, "pi-1", "pi-forge-nixos-ao-rpi4", "latest", "sd", True))

    def test_an_invalid_device_keeps_its_valid_fields(self):
        evaluation = nd.evaluate(document({"image": "pi-forge-nixos-ao-rpi3", "disk": "nvme"}))
        self.assertEqual(evaluation.devices, {})
        self.assertEqual(len(evaluation.errors), 2)
        # Its own broken image is no value, not the default's.
        summary = evaluation.summaries[MAC]
        self.assertEqual((summary.valid, summary.hostname, summary.image, summary.channel, summary.disk),
                         (False, "pi-1", "", "latest", ""))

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
    optionally wifi (pi-forge#104) and every other setting (pi-forge#113)."""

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
            nd.merge_rollout(device, {"image": "pi-forge-emeet", "install_token": TOKEN[:10], "disk": None})
        self.assertEqual(raised.exception.errors, [
            f"rollout {MAC}: 1 unknown field; the fields are {ROLLOUT_TOPS}",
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
             f"rollout {MAC}: image: is a Raspberry Pi 3 image; the network install is for the Raspberry Pi 4 only"),
            ({"image": "pi-forge-emeet", "channel": TOKEN, "install_token": "rollout-" + TOKEN},
             f"rollout {MAC}: channel: is no channel; use a v* release tag, latest or nightly"),
            ({"image": "pi-forge-emeet", "channel": 3, "install_token": "rollout-" + TOKEN},
             f"rollout {MAC}: channel: must be a string, YAML read a number; quote it"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN, TOKEN: 1,
              "disk": None}, f"rollout {MAC}: 2 unknown fields; the fields are {ROLLOUT_TOPS}"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
              "wifi": {"ssid": "n", "country": "DE", TOKEN: "x"}},
             f"rollout {MAC}: wifi: 1 unknown field; the fields are ssid, password, open, country, hidden, wpa3_only"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN, "wifi": TOKEN},
             f"rollout {MAC}: wifi: must be a mapping of ssid, password, open, country, hidden, wpa3_only, or null; "
             "read a string"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
              "wifi": {"ssid": "n", "country": "DE", "password": "short-" + TOKEN[:1]}},
             f"rollout {MAC}: wifi.password: must be 8 to 63 printable ASCII characters or 64 hex digits; "
             "leave it out for an open network"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
              "hostname": TOKEN.upper()},
             f"rollout {MAC}: hostname: is no host name: 1 to 63 lower-case letters, digits and hyphens, neither "
             "first nor last a hyphen"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
              "timezone": TOKEN + ";"}, f"rollout {MAC}: timezone: is no time zone name such as Europe/Berlin"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
              "user": {"name": TOKEN.upper()}},
             f"rollout {MAC}: user.name: is no user name: a lower-case letter or _ first, then up to 31 lower-case "
             "letters, digits, _ and -; not root"),
            ({"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN,
              "interfaces": {"serial": TOKEN}},
             f"rollout {MAC}: interfaces.serial: must be one of disabled, default, console_and_hardware, hardware, "
             "console"),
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
        # The old format's open network on the device's own network: the
        # device's passphrase stays (pi-forge#113).
        values["wifi"] = {"ssid": SSID, "country": "DE"}
        self.assertEqual(nd.merge_rollout(device, values).wifi, device.wifi)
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
                     {"ssid": "secret-net", "country": "DE", "password": "secret-passphrase", "open": True},
                     {"ssid": "secret-net", "country": "DE", "password": "secret-" + "x" * 122, "wpa3_only": True},
                     {"ssid": "secret-net", "country": "DE", "secret-passphrase": "x"}, "secret-net"):
            with self.subTest(wifi=wifi), self.assertRaises(nd.SchemaError) as raised:
                nd.merge_rollout(device, {**base, "wifi": wifi})
            self.assertNotIn("secret", str(raised.exception))
            self.assertEqual(len(raised.exception.errors), 1)


KEY2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEB second"
HASH2 = "$6$secondsalt$" + "2" * 86
# Every value of the settings that is a secret: never in an error or a view.
SECRETS = (HASH, HASH2, TOKEN, PASSPHRASE, KEY.split()[1], KEY2.split()[1])


class EverySetting(unittest.TestCase):
    """pi-forge#113: devices.yaml holds every supported setting of the
    registry, with Imager's checks, and no error holds a value."""

    def errors(self, text, capabilities=None):
        evaluation = nd.evaluate(text, capabilities)
        self.assertTrue(evaluation.errors)
        for secret in SECRETS + (SSID,):
            self.assertNotIn(secret, "\n".join(evaluation.errors))
        return evaluation.errors

    def device(self, device=None, defaults=None, capabilities=None):
        return nd.load(document(device, defaults), capabilities)[MAC]

    def test_the_fields_are_the_registrys(self):
        registry = [setting.devices_field for setting in imager_settings.SETTINGS.values()
                    if setting.status == imager_settings.SUPPORTED and setting.devices_field]
        self.assertEqual(list(nd.SETTING_FIELDS), registry)
        self.assertEqual(nd.FIELDS, ("image", "channel", "disk", *dict.fromkeys(f.split(".")[0] for f in registry),
                                     "agent", "install_token"))
        self.assertEqual(nd.GROUPS["interfaces"], tuple(field.name for field in dataclasses.fields(nd.Interfaces)))
        self.assertEqual(nd.GROUPS["wifi"], ("ssid", "password", "open", "country", "hidden", "wpa3_only"))
        self.assertEqual(nd.GROUPS["ssh"], ("enabled", "password_authentication"))

    def test_every_setting_reaches_imagers_settings(self):
        # A device with every setting on: each port of the registry is set.
        device = self.device({"image": "pi-forge-ao", "timezone": "Europe/Berlin", "keyboard": "de",
                              "passwordless_sudo": True, "ssh": {"enabled": True, "password_authentication": True},
                              "wifi": {"ssid": SSID, "password": PASSPHRASE, "country": "DE", "hidden": True},
                              "interfaces": {"i2c": True, "spi": True, "onewire": True, "serial": "hardware",
                                             "usb_gadget": True}})
        settings = device.imager_settings()
        unset = {field.name: field.default for field in dataclasses.fields(imager_cloudinit.Settings)}
        for path, setting in nd.SETTING_FIELDS.items():
            with self.subTest(field=path):
                if path == "wifi.open":
                    self.assertFalse(settings.wifi_open)
                elif path == "wifi.wpa3_only":
                    continue
                else:
                    self.assertNotEqual(getattr(settings, setting.port), unset[setting.port])
        wpa3 = self.device({"wifi": {"ssid": SSID, "password": PASSPHRASE, "country": "DE", "wpa3_only": True}})
        self.assertTrue(wpa3.imager_settings().wifi_wpa3_only)
        self.assertIn("key-management: sae", wpa3.cloud_init()["network-config"])
        open_network = self.device({"wifi": {"ssid": SSID, "country": "DE", "open": True}})
        self.assertTrue(open_network.imager_settings().wifi_open)

    def test_ssh(self):
        # Left out: on, with keys, as before ssh existed.
        device = self.device()
        self.assertEqual((device.ssh_enabled, device.ssh_password_authentication), (True, False))
        self.assertIn("ssh_pwauth: false", device.cloud_init()["user-data"])
        # Off: no keys needed; keys from the defaults are not written.
        off = self.device({"ssh": {"enabled": False}})
        self.assertFalse(off.ssh_enabled)
        self.assertNotIn("ssh", off.cloud_init()["user-data"])
        no_keys = nd.load(document({"ssh": {"enabled": False}, "ssh_authorized_keys": None}))[MAC]
        self.assertEqual(no_keys.ssh_authorized_keys, ())
        # Password login: no keys needed, but a password hash.
        password = nd.load(document({"ssh": {"password_authentication": True}, "ssh_authorized_keys": None}))[MAC]
        self.assertTrue(password.ssh_password_authentication)
        self.assertIn("ssh_pwauth: true", password.cloud_init()["user-data"])
        self.assertEqual(self.errors(document({"ssh": {"password_authentication": True}, "user": {"name": "pi"}})), [
            f"device {MAC}: ssh.password_authentication: needs a login password, user.password_hash, such as "
            "`mkpasswd -m yescrypt` prints"])
        self.assertEqual(self.errors(document({"ssh_authorized_keys": None})), [
            f"device {MAC}: ssh_authorized_keys: missing; set it for the device or in defaults, or turn SSH off "
            "(ssh.enabled: false) or password login on (ssh.password_authentication: true)"])
        self.assertIn(f"device {MAC}: ssh.enabled: must be true or false, YAML read a string",
                      self.errors(document({"ssh": {"enabled": "no"}})))
        self.assertIn(f"device {MAC}: ssh.port: unknown field; the fields are enabled, password_authentication",
                      self.errors(document({"ssh": {"port": 22}})))
        self.assertIn(f"device {MAC}: ssh: must be a mapping, YAML read true or false",
                      self.errors(document({"ssh": True})))

    def test_at_most_16_keys(self):
        keys = [f"{KEY} {number}" for number in range(nd.MAX_SSH_KEYS)]
        self.assertEqual(len(self.device({"ssh_authorized_keys": keys}).ssh_authorized_keys), 16)
        self.assertIn(f"device {MAC}: ssh_authorized_keys: must be at most 16 SSH public keys",
                      self.errors(document({"ssh_authorized_keys": keys + [KEY2]})))

    def test_wifi_hidden_open_and_wpa3_only(self):
        wifi = {"ssid": SSID, "password": PASSPHRASE, "country": "DE"}
        hidden = self.device({"wifi": {**wifi, "hidden": True}}).wifi
        self.assertEqual((hidden.hidden, hidden.wpa3_only, hidden.open), (True, False, False))
        self.assertEqual(self.device({"wifi": {**wifi, "open": False}}).wifi, self.device().wifi)
        # WPA3-only: 8 to 128 printable ASCII characters, no 64-hex key.
        for password in ("x" * 8, "x" * 128, "~ " * 64):
            with self.subTest(password=password):
                self.assertEqual(self.device({"wifi": {**wifi, "password": password, "wpa3_only": True}}).wifi.password,
                                 password)
        wpa3 = (f"device {MAC}: wifi.password: must be 8 to 128 printable ASCII characters, and no 64-hex key, "
                "for WPA3-only")
        for password in ("secret-" + "x" * 122, "0123456789abcdef" * 4, "secret", "secret-passphrase\t"):
            with self.subTest(password=password):
                self.assertEqual(self.errors(document({"wifi": {**wifi, "password": password, "wpa3_only": True}})),
                                 [wpa3])
        # Without WPA3-only, the 64-hex key is fine and 64 characters not.
        self.device({"wifi": {**wifi, "password": "0123456789abcdef" * 4}})
        self.assertEqual(self.errors(document({"wifi": {**wifi, "password": "secret-" + "x" * 57}})), [
            f"device {MAC}: wifi.password: {nd.WIFI_PASSWORD}"])
        cases = (
            ({"ssid": SSID, "country": "DE", "wpa3_only": True},
             "wifi.wpa3_only: needs a passphrase: a WPA3-only network is not open"),
            ({**wifi, "open": True}, "wifi.open: an open network has no passphrase; leave out password or open"),
            ({"ssid": SSID, "country": "DE", "open": False},
             "wifi.password: missing; give the passphrase, or open: true for an open network"),
            ({**wifi, "hidden": "yes"}, "wifi.hidden: must be true or false, YAML read a string"),
            ({**wifi, "wpa3_only": 1}, "wifi.wpa3_only: must be true or false, YAML read a number"),
            ({**wifi, "mode": "wpa3"}, "wifi.mode: unknown field; the fields are ssid, password, open, country, "
                                       "hidden, wpa3_only"),
        )
        for value, error in cases:
            with self.subTest(error=error):
                self.assertEqual(self.errors(document({"wifi": value})), [f"device {MAC}: {error}"])

    def test_interfaces(self):
        device = self.device({"image": "pi-forge-ao", "interfaces": {"i2c": True, "serial": "console_and_hardware"}})
        self.assertEqual(device.interfaces, nd.Interfaces(i2c=True, serial="console_and_hardware"))
        self.assertIn("rpi:\n  interfaces:\n    i2c: true\n    serial:\n", device.cloud_init()["user-data"])
        self.assertEqual(self.device({"image": "pi-forge-emeet"}).interfaces, nd.Interfaces())
        for mode in imager_cloudinit.SERIAL_MODES:
            with self.subTest(mode=mode):
                self.assertEqual(self.device({"image": "pi-forge-ao", "interfaces": {"serial": mode}}).interfaces.serial,
                                 mode)
        self.assertEqual(self.errors(document({"image": "pi-forge-ao", "interfaces": {"serial": "uart"}})), [
            f"device {MAC}: interfaces.serial: must be one of disabled, default, console_and_hardware, hardware, "
            "console"])
        self.assertEqual(self.errors(document({"image": "pi-forge-ao", "interfaces": {"spi": "on"}})), [
            f"device {MAC}: interfaces.spi: must be true or false, YAML read a string"])
        self.assertEqual(self.errors(document({"image": "pi-forge-ao", "interfaces": {"bluetooth": True}})), [
            f"device {MAC}: interfaces.bluetooth: unknown field; the fields are i2c, spi, onewire, serial, usb_gadget"])

    def test_the_interfaces_need_a_raspberry_pi_os_image(self):
        for image in ("pi-forge-nixos-ao-rpi4", "pi-forge-nixos-emeet-rpi4"):
            for name, value in (("i2c", True), ("spi", True), ("onewire", True), ("serial", "default"),
                                ("usb_gadget", True)):
                with self.subTest(image=image, interface=name):
                    self.assertEqual(self.errors(document({"image": image, "interfaces": {name: value}})), [
                        f"device {MAC}: interfaces.{name}: needs a cloudinit-rpi image (Raspberry Pi OS): only its "
                        "cloud-init applies Imager's rpi: section"])
            # Off is fine on NixOS.
            self.device({"image": image, "interfaces": {"i2c": False, "serial": "disabled"}})

    def test_console_needs_a_board_with_serial_on_console_only(self):
        declared = nd.declared_capabilities()
        self.assertEqual(self.errors(document({"image": "pi-forge-ao", "interfaces": {"serial": "console"}}),
                                     declared), [
            f"device {MAC}: interfaces.serial: console needs a board with serial_on_console_only, which the "
            "Raspberry Pi 4 doesn't declare"])
        self.device({"image": "pi-forge-ao", "interfaces": {"serial": "console_and_hardware"}}, capabilities=declared)
        # A board that declares it.
        board = nd.Capabilities(declared.os, ("serial", "serial_on_console_only"))
        self.device({"image": "pi-forge-ao", "interfaces": {"serial": "console"}}, capabilities=board)

    def test_user_required_needs_a_password_hash(self):
        required = nd.Capabilities({"cloudinit": ("passwordless_sudo", "user_required"),
                                    "cloudinit-rpi": ("passwordless_sudo",)})
        without = {"user": {"name": "pi-forge"}}
        self.assertEqual(self.errors(document(without), required), [
            f"device {MAC}: user.password_hash: missing; the NixOS images require a user and a login password "
            "(user_required): add a crypt(3) hash, such as `mkpasswd -m yescrypt` prints"])
        self.assertEqual(self.device(capabilities=required).password_hash, HASH)
        # Another family, which doesn't declare it, and no capabilities (the
        # server, which checks against the release: pi-forge#116).
        self.device({**without, "image": "pi-forge-ao"}, capabilities=required)
        self.device(without)

    def test_both_families_declare_user_required(self):
        # pi-forge#114: every device needs a password hash, whatever its
        # image (the owner's part is pi-forge#128).
        declared = nd.declared_capabilities()
        self.assertEqual(set(declared.os), set(imager_cloudinit.INIT_FORMATS))
        for init_format in imager_cloudinit.INIT_FORMATS:
            self.assertEqual(declared.offer(init_format).setting("user_required").state, imager_settings.OFFERED)
        for image, family in (("pi-forge-nixos-ao-rpi4", "NixOS"), ("pi-forge-ao", "Raspberry Pi OS")):
            with self.subTest(image=image):
                self.assertEqual(self.errors(document({"image": image, "user": {"name": "pi-forge"}}), declared), [
                    f"device {MAC}: user.password_hash: missing; the {family} images require a user and a login "
                    "password (user_required): add a crypt(3) hash, such as `mkpasswd -m yescrypt` prints"])
        self.assertEqual(self.device(capabilities=declared).password_hash, HASH)

    def test_the_declared_capabilities_are_the_manifests(self):
        # The board of the network install is a Pi 4: it has the USB gadget.
        declared = nd.declared_capabilities()
        self.assertEqual(declared.device, ("i2c", "spi", "onewire", "serial", "usb_otg"))
        self.device({"image": "pi-forge-ao", "interfaces": {"i2c": True, "usb_gadget": True}}, capabilities=declared)

    def test_check_uses_the_capabilities_of_the_manifest_script(self):
        script = Path(tempfile.mkdtemp()) / "create-imager-manifest.py"
        self.addCleanup(lambda: script.unlink())
        script.write_text('OS_CAPABILITIES = {"cloudinit": ["user_required"], "cloudinit-rpi": []}\n'
                          'DEVICE_CAPABILITIES = {"rpi3": [], "rpi4": ["serial_on_console_only"]}\n')
        self.assertEqual(nd.declared_capabilities(script),
                         nd.Capabilities({"cloudinit": ("user_required",), "cloudinit-rpi": ()},
                                         ("serial_on_console_only",)))
        with mock.patch.object(nd, "MANIFEST_SCRIPT", script):
            code, out, err = CommandLine.run_check(self, document({"user": {"name": "pi-forge"}}))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("user.password_hash: missing; the NixOS images require a user and a login password", err)
        self.assertIn("mkpasswd -m yescrypt", err)

    def test_the_fingerprints_are_ssh_keygens(self):
        self.assertEqual(nd.ssh_key_fingerprint(KEY), "SHA256:" + base64.b64encode(
            __import__("hashlib").sha256(base64.b64decode(KEY.split()[1])).digest()).decode().rstrip("="))
        keygen = shutil.which("ssh-keygen")
        if keygen is None:
            self.skipTest("no ssh-keygen")
        with tempfile.TemporaryDirectory() as directory:
            for kind in ("ed25519", "rsa", "ecdsa"):
                with self.subTest(kind=kind):
                    path = Path(directory) / kind
                    subprocess.run([keygen, "-q", "-t", kind, "-N", "", "-C", "comment", "-f", str(path)], check=True)
                    line = path.with_suffix(".pub").read_text().strip()
                    printed = subprocess.run([keygen, "-l", "-E", "sha256", "-f", str(path.with_suffix(".pub"))],
                                             check=True, capture_output=True, text=True).stdout.split()
                    self.assertEqual(nd.ssh_key_fingerprint(line), printed[1])
                    self.assertNotIn("comment", nd.ssh_key_fingerprint(line))

    def test_the_summary_shows_no_secret(self):
        evaluation = nd.evaluate(document({"image": "pi-forge-ao", "ssh_authorized_keys": [KEY, KEY2],
                                           "interfaces": {"spi": True}, "timezone": "Europe/Berlin"}))
        summary = evaluation.summaries[MAC]
        self.assertEqual(summary.settings, {
            "hostname": "pi-1", "timezone": "Europe/Berlin", "keyboard": None, "user": {"name": "pi-forge"},
            "passwordless_sudo": False, "ssh": {"enabled": True, "password_authentication": False},
            "wifi": {"ssid": SSID, "open": False, "country": "DE", "hidden": False, "wpa3_only": False},
            "interfaces": {"i2c": False, "spi": True, "onewire": False, "serial": "disabled", "usb_gadget": False},
        })
        self.assertEqual(summary.facts, {"password_set": True, "wifi_passphrase_set": True,
                                         "ssh_key_fingerprints": [nd.ssh_key_fingerprint(KEY),
                                                                  nd.ssh_key_fingerprint(KEY2)]})
        for secret in SECRETS:
            self.assertNotIn(secret, repr(summary))

    def test_the_summary_of_missing_and_broken_settings(self):
        evaluation = nd.evaluate(document({"wifi": None, "user": {"name": "pi-forge"}, "ssh": {"enabled": "yes"},
                                           "ssh_authorized_keys": ["ssh-ed25519 broken-" + PASSPHRASE]}))
        summary = evaluation.summaries[MAC]
        self.assertFalse(summary.valid)
        self.assertEqual((summary.settings["wifi"], summary.settings["ssh"]), (None, None))
        self.assertEqual(summary.facts, {"password_set": False, "wifi_passphrase_set": False,
                                         "ssh_key_fingerprints": None})
        self.assertNotIn(PASSPHRASE, repr(summary))


def off_device(**changes):
    """A Raspberry Pi OS device with every setting that can be off, off."""
    return nd.load(document({"image": "pi-forge-ao", **changes}, {"passwordless_sudo": False}))[MAC]


def on_device():
    """A Raspberry Pi OS device with every setting on."""
    return nd.load(document({
        "image": "pi-forge-ao", "timezone": "Europe/Berlin", "keyboard": "de", "passwordless_sudo": True,
        "ssh": {"enabled": True, "password_authentication": True},
        "wifi": {"ssid": SSID, "password": PASSPHRASE, "country": "DE", "hidden": True, "wpa3_only": True},
        "interfaces": {"i2c": True, "spi": True, "onewire": True, "serial": "console_and_hardware",
                       "usb_gadget": True},
    }))[MAC]


def setting_of(device, path):
    """A device's value of a rollout field, as devices.yaml names it."""
    if path == "wifi.open":
        return device.wifi.open if device.wifi else None
    raw = nd._raw(device)
    top, _, leaf = path.partition(".")
    value = raw.get(top)
    if leaf:
        return value.get(leaf) if isinstance(value, dict) else None
    return value


def nested(path, value):
    top, _, leaf = path.partition(".")
    return {top: {leaf: value}} if leaf else {top: value}


ROLLOUT = {"image": "pi-forge-emeet", "channel": "nightly", "install_token": "rollout-" + TOKEN}
# For each rollout field: a value it sets on off_device() and what the
# device then has; and what null turns it into on on_device(), or the error
# it makes there.
SET_AND_CLEAR = {
    "hostname": ("pi-new", "pi-new", "error: hostname: missing"),
    "timezone": ("Europe/Paris", "Europe/Paris", None),
    "keyboard": ("us", "us", None),
    "user.name": ("other", "other", "error: user.name: missing"),
    "user.password_hash": (HASH2, HASH2, "error: ssh.password_authentication: needs a login password"),
    "passwordless_sudo": (True, True, False),
    "ssh.enabled": (False, False, False),
    "ssh.password_authentication": (True, True, False),
    "ssh_authorized_keys": ([KEY2], [KEY2], None),
    "wifi.ssid": ("Another network", "Another network", None),
    "wifi.password": ("another-passphrase", "another-passphrase",
                      "error: wifi.wpa3_only: needs a passphrase: a WPA3-only network is not open"),
    "wifi.open": (True, True, False),
    "wifi.country": ("nl", "NL", "error: wifi.country: missing"),
    "wifi.hidden": (True, True, False),
    "wifi.wpa3_only": (True, True, False),
    "interfaces.i2c": (True, True, False),
    "interfaces.spi": (True, True, False),
    "interfaces.onewire": (True, True, False),
    "interfaces.serial": ("hardware", "hardware", "disabled"),
    "interfaces.usb_gadget": (True, True, False),
}


class MergeEverySetting(unittest.TestCase):
    """merge_rollout of every setting (pi-forge#113): left out it keeps the
    device's, a value sets it, and false, disabled or null turns it off."""

    def merge(self, device, **settings):
        return nd.merge_rollout(device, {**ROLLOUT, **settings})

    def refused(self, device, **settings):
        with self.assertRaises(nd.SchemaError) as raised:
            self.merge(device, **settings)
        for secret in SECRETS + (SSID, "Another network", "another-passphrase"):
            self.assertNotIn(secret, str(raised.exception))
        return raised.exception.errors

    def test_the_fields_are_the_registrys(self):
        self.assertEqual(nd.ROLLOUT_REQUIRED_FIELDS, ("image", "channel", "install_token"))
        self.assertEqual(nd.ROLLOUT_OPTIONAL_FIELDS, tuple(
            setting.rollout_field for setting in imager_settings.SETTINGS.values()
            if setting.status == imager_settings.SUPPORTED and setting.rollout_field))
        self.assertEqual(nd.ROLLOUT_FIELDS, nd.ROLLOUT_REQUIRED_FIELDS + nd.ROLLOUT_OPTIONAL_FIELDS)
        self.assertEqual(set(SET_AND_CLEAR), set(nd.ROLLOUT_OPTIONAL_FIELDS))
        self.assertNotIn("user_required", " ".join(nd.ROLLOUT_FIELDS))

    def test_left_out_keeps_every_setting(self):
        for device in (on_device(), off_device()):
            merged = self.merge(device)
            self.assertEqual(merged, dataclasses.replace(device, image=nd.IMAGES["pi-forge-emeet"], channel="nightly",
                                                         install_token="rollout-" + TOKEN))

    def test_a_value_sets_each_setting(self):
        device = off_device()
        for path, (value, expected, _) in SET_AND_CLEAR.items():
            with self.subTest(field=path):
                merged = self.merge(device, **nested(path, value))
                self.assertEqual(setting_of(merged, path), expected)
                # Every other setting stays, but what the Wi-Fi network decides.
                depends = {"wifi.ssid": ("wifi.password", "wifi.open"), "wifi.open": ("wifi.password",),
                           "wifi.password": ("wifi.open",)}.get(path, ())
                for other in SET_AND_CLEAR:
                    if other != path and other not in depends:
                        self.assertEqual(setting_of(merged, other), setting_of(device, other), other)

    def test_null_turns_each_setting_off(self):
        device = on_device()
        for path, (_, _, cleared) in SET_AND_CLEAR.items():
            with self.subTest(field=path):
                if isinstance(cleared, str) and cleared.startswith("error: "):
                    (error,) = self.refused(device, **nested(path, None))
                    self.assertTrue(error.startswith(f"rollout {MAC}: {cleared[len('error: '):]}"), error)
                else:
                    # None: no value, such as no Wi-Fi for wifi.ssid.
                    self.assertEqual(setting_of(self.merge(device, **nested(path, None)), path), cleared)

    def test_false_and_disabled_turn_settings_off(self):
        device = on_device()
        for path, (_, _, cleared) in SET_AND_CLEAR.items():
            if cleared in (False, "disabled"):
                with self.subTest(field=path):
                    self.assertEqual(setting_of(self.merge(device, **nested(path, cleared)), path), cleared)

    def test_a_mapping_that_is_null_turns_it_off(self):
        device = on_device()
        self.assertIsNone(self.merge(device, wifi=None).wifi)
        off = self.merge(device, ssh=None)
        self.assertEqual((off.ssh_enabled, off.ssh_password_authentication), (False, False))
        self.assertNotIn("ssh", off.cloud_init()["user-data"].replace("ssh_authorized_keys", ""))
        self.assertEqual(self.merge(device, interfaces=None).interfaces, nd.Interfaces())
        self.assertEqual(self.refused(device, user=None), [f"rollout {MAC}: user.name: missing"])

    def test_the_passphrase_is_kept_for_the_devices_own_network_only(self):
        device = off_device()
        self.assertEqual(self.merge(device, wifi={"hidden": True}).wifi.password, PASSPHRASE)
        self.assertEqual(self.merge(device, wifi={"ssid": SSID}).wifi.password, PASSPHRASE)
        # Another network without a passphrase is open, as in devices.yaml.
        other = self.merge(device, wifi={"ssid": "Another network"}).wifi
        self.assertEqual((other.password, other.open), ("", True))
        self.assertEqual(self.merge(device, wifi={"ssid": "Another network", "password": "another-passphrase"})
                         .wifi.password, "another-passphrase")
        # A device without Wi-Fi gets one only with its SSID and country.
        no_wifi = off_device(wifi=None)
        self.assertEqual(self.refused(no_wifi, wifi={"hidden": True}), [f"rollout {MAC}: wifi.ssid: missing"])
        self.assertEqual(self.merge(no_wifi, wifi={"ssid": "Another network", "country": "DE"}).wifi,
                         nd.Wifi(ssid="Another network", country="DE"))
        self.assertEqual(self.refused(device, wifi={"ssid": None, "hidden": True}),
                         [f"rollout {MAC}: wifi: no Wi-Fi (wifi.ssid null) takes no other Wi-Fi field"])
        self.assertEqual(self.refused(device, wifi={"open": True, "password": "another-passphrase"}),
                         [f"rollout {MAC}: wifi.open: an open network has no passphrase; leave out password or open"])

    def test_another_network_takes_nothing_of_the_devices_own(self):
        # A device on a hidden WPA3-only network, moved to another network
        # by a rollout as the control page writes it (ssid, password,
        # country): it gets neither flag, nor the old passphrase.
        device = on_device()
        self.assertEqual((device.wifi.hidden, device.wifi.wpa3_only), (True, True))
        for wifi, password in (({"ssid": "Another network", "password": "another-passphrase", "country": "DE"},
                                "another-passphrase"),
                               ({"ssid": "Another network", "password": "0123456789abcdef" * 4, "country": "DE"},
                                "0123456789abcdef" * 4),
                               ({"ssid": "Another network", "country": "DE"}, "")):
            with self.subTest(password=password):
                merged = self.merge(device, wifi=wifi).wifi
                self.assertEqual(merged, nd.Wifi(ssid="Another network", country="DE", password=password))
                self.assertNotIn("key-management: sae", self.merge(device, wifi=wifi).cloud_init()["network-config"])
        # A device with only one of the flags, each to another SSID in the
        # old format: with a passphrase, a 64-hex key, or open.
        for flag in ("hidden", "wpa3_only"):
            own = off_device(wifi={"ssid": SSID, "password": PASSPHRASE, "country": "DE", flag: True})
            self.assertTrue(getattr(own.wifi, flag))
            for wifi, password in (({"ssid": "Another network", "password": "another-passphrase", "country": "DE"},
                                    "another-passphrase"),
                                   ({"ssid": "Another network", "password": "0123456789abcdef" * 4,
                                     "country": "DE"}, "0123456789abcdef" * 4),
                                   ({"ssid": "Another network", "country": "DE"}, "")):
                with self.subTest(flag=flag, password=password):
                    self.assertEqual(self.merge(own, wifi=wifi).wifi,
                                     nd.Wifi(ssid="Another network", country="DE", password=password))
        # Given for the new network, they are set; on the device's own, they stay.
        merged = self.merge(device, wifi={"ssid": "Another network", "password": "another-passphrase",
                                          "hidden": True, "wpa3_only": True}).wifi
        self.assertEqual((merged.hidden, merged.wpa3_only), (True, True))
        self.assertEqual(self.merge(device, wifi={"ssid": SSID, "country": "NL"}).wifi,
                         dataclasses.replace(device.wifi, country="NL"))

    def test_the_merged_settings_are_checked_as_devices_yaml(self):
        nixos = nd.load(document())[MAC]
        self.assertEqual(self.refused(nixos, image="pi-forge-nixos-ao-rpi4", interfaces={"i2c": True}), [
            f"rollout {MAC}: interfaces.i2c: needs a cloudinit-rpi image (Raspberry Pi OS): only its cloud-init "
            "applies Imager's rpi: section"])
        # A rollout that changes the image to NixOS keeps the interfaces: it must turn them off.
        on = on_device()
        self.assertTrue(self.refused(on, image="pi-forge-nixos-ao-rpi4"))
        self.assertEqual(self.merge(on, image="pi-forge-nixos-ao-rpi4", interfaces=None).image.init_format, "cloudinit")
        self.assertEqual(self.refused(off_device(), ssh_authorized_keys=[KEY] * 17),
                         [f"rollout {MAC}: ssh_authorized_keys: must be at most 16 SSH public keys"])
        self.assertEqual(self.refused(off_device(), passwordless_sudo="yes"),
                         [f"rollout {MAC}: passwordless_sudo: must be true or false, YAML read a string"])
        required = nd.Capabilities({"cloudinit-rpi": ("user_required",)})
        with self.assertRaises(nd.SchemaError) as raised:
            nd.merge_rollout(off_device(), {**ROLLOUT, "user": {"password_hash": None}}, required)
        self.assertIn("user.password_hash: missing; the Raspberry Pi OS images require", str(raised.exception))

    def test_the_old_rollouts_stay_valid(self):
        # As the control page wrote them before pi-forge#113.
        device = off_device()
        for wifi in (None, {"ssid": "Another network", "password": "another-passphrase", "country": "nl"},
                     {"ssid": "Another network", "country": "DE"}):
            with self.subTest(wifi=wifi):
                values = {**ROLLOUT, **({"wifi": wifi} if wifi else {})}
                merged = nd.merge_rollout(device, values)
                self.assertEqual((merged.image.name, merged.channel, merged.install_token),
                                 ("pi-forge-emeet", "nightly", "rollout-" + TOKEN))
                if wifi:
                    self.assertEqual(merged.wifi, nd.Wifi(ssid=wifi["ssid"], country=wifi["country"].upper(),
                                                          password=wifi.get("password", "")))
                else:
                    self.assertEqual(merged.wifi, device.wifi)


class ReleaseProblems(unittest.TestCase):
    """The check of a device's settings against the release it installs (pi-forge#116)."""

    DECLARED = nd.declared_capabilities()
    SHA256_HASH = "$5$secretsalt$SECRETSECRETSECRETSECRETSECRETSECRETSECRET1"

    def release(self, init_format="cloudinit", tag="nightly", **changes):
        """An image of a release as the current manifests describe it (releases.ReleaseImage's fields)."""
        values = {"tag": tag, "init_format": init_format, "os_capabilities": self.DECLARED.os[init_format],
                  "device_capabilities": self.DECLARED.device, "release_date": "2026-12-29"}
        values.update(changes)
        return type("ReleaseImage", (), values)()

    def problems(self, device, release):
        problems = nd.release_problems(device, release)
        # No value: only fields, the image, the release and capabilities.
        for secret in (HASH, self.SHA256_HASH, TOKEN, SSID, PASSPHRASE, KEY.split()[1], "pi-1"):
            self.assertNotIn(secret, "\n".join(problems))
        return problems

    def device(self, device=None, defaults=None):
        return nd.load(document(device, defaults))[MAC]

    def test_the_current_manifests_allow_every_setting_of_each_family(self):
        raspios = self.device({"image": "pi-forge-ao", "passwordless_sudo": True, "timezone": "Europe/Berlin",
                               "keyboard": "de", "interfaces": {"i2c": True, "spi": True, "onewire": True,
                                                                "serial": "hardware", "usb_gadget": True},
                               "ssh": {"enabled": True, "password_authentication": True},
                               "wifi": {"ssid": SSID, "password": PASSPHRASE, "country": "DE", "hidden": True,
                                        "wpa3_only": True}})
        self.assertEqual(self.problems(raspios, self.release("cloudinit-rpi")), [])
        nixos = self.device({"passwordless_sudo": True, "wifi": {"ssid": SSID, "country": "DE", "open": True}})
        self.assertEqual(self.problems(nixos, self.release()), [])

    def test_interfaces_need_a_raspberry_pi_os_entry(self):
        # A Raspberry Pi OS device whose release describes its image as NixOS's.
        device = self.device({"image": "pi-forge-ao", "interfaces": {"i2c": True}})
        self.assertEqual(self.problems(device, self.release("cloudinit")), [
            "interfaces.i2c: pi-forge-ao of release nightly doesn't offer it: needs a cloudinit-rpi image "
            "(Raspberry Pi OS): only its cloud-init applies Imager's rpi: section"])

    def test_a_capability_the_release_lacks(self):
        device = self.device({"image": "pi-forge-ao", "interfaces": {"i2c": True, "spi": True}})
        release = self.release("cloudinit-rpi", os_capabilities=("user_required", "passwordless_sudo", "spi"),
                               device_capabilities=("spi",))
        self.assertEqual(self.problems(device, release), [
            "interfaces.i2c: pi-forge-ao of release nightly doesn't offer it: the device doesn't declare the "
            "capability i2c; the image doesn't declare the capability i2c"])

    def test_a_mode_the_board_lacks(self):
        device = self.device({"image": "pi-forge-ao", "interfaces": {"serial": "console"}})
        self.assertEqual(self.problems(device, self.release("cloudinit-rpi")), [
            "interfaces.serial: pi-forge-ao of release nightly doesn't offer the mode that is set: it needs the "
            "capability serial_on_console_only"])
        board = (*self.DECLARED.device, "serial_on_console_only")
        self.assertEqual(self.problems(device, self.release("cloudinit-rpi", device_capabilities=board)), [])

    def test_user_required_needs_a_password_hash(self):
        device = self.device({"user": {"name": "pi-forge"}})
        self.assertEqual(self.problems(device, self.release()), [
            "user.password_hash: missing; pi-forge-nixos-ao-rpi4 of release nightly requires a user name and a "
            "login password (user_required)"])
        # Without user_required, no password is fine.
        release = self.release(os_capabilities=("passwordless_sudo",))
        self.assertEqual(self.problems(device, release), [])

    def test_an_older_release_without_capabilities(self):
        # Before pi-forge#114: settings that need no capability only.
        release = self.release(os_capabilities=(), device_capabilities=(), release_date="")
        device = self.device({"passwordless_sudo": False, "user": {"name": "pi-forge"}})
        self.assertEqual(self.problems(device, release), [])
        device = self.device({"passwordless_sudo": True, "user": {"name": "pi-forge"}})
        self.assertEqual(self.problems(device, release), [
            "passwordless_sudo: pi-forge-nixos-ao-rpi4 of release nightly doesn't offer it: the image doesn't "
            "declare the capability passwordless_sudo"])

    def test_an_unknown_capability_offers_nothing(self):
        device = self.device({"image": "pi-forge-ao", "interfaces": {"i2c": True}})
        os_capabilities = tuple("i2c-bus" if name == "i2c" else name for name in self.DECLARED.os["cloudinit-rpi"])
        problems = self.problems(device, self.release("cloudinit-rpi", os_capabilities=os_capabilities))
        self.assertEqual(problems, [
            "interfaces.i2c: pi-forge-ao of release nightly doesn't offer it: the image doesn't declare the "
            "capability i2c"])

    def test_a_yescrypt_hash_needs_a_release_of_2023_or_later(self):
        yescrypt = self.device()
        expected = ["user.password_hash: a yescrypt hash, and pi-forge-nixos-ao-rpi4 of release nightly is dated "
                    "before 2023-01-01 or not dated: Imager gives its images a sha256-crypt ($5$) hash "
                    "(osUsesYescrypt)"]
        for date, problems in (("2023-01-01", []), ("2022-12-31", expected), ("", expected), ("soon", expected)):
            with self.subTest(date=date):
                self.assertEqual(self.problems(yescrypt, self.release(release_date=date)), problems)
        sha256 = self.device(defaults={"user": {"name": "pi-forge", "password_hash": self.SHA256_HASH}})
        self.assertEqual(self.problems(sha256, self.release(release_date="2022-12-31")), [])

    def test_an_entry_imager_does_not_customise_allows_nothing(self):
        release = self.release()
        release.init_format = "none"
        problems = self.problems(self.device(), release)
        self.assertIn("hostname: pi-forge-nixos-ao-rpi4 of release nightly doesn't offer it: Imager customises "
                      "nothing for an image with init_format none", problems)
        self.assertIn("user.password_hash: pi-forge-nixos-ao-rpi4 of release nightly doesn't offer it: Imager "
                      "customises nothing for an image with init_format none", problems)


class RolloutConflicts(unittest.TestCase):
    """A rollout's hostname and install_token must not be another device's,
    in the settings or in their rollouts."""

    OTHER = "dc:a6:32:00:00:02"

    def setUp(self):
        self.devices = nd.load(document() + f"  '{self.OTHER}':\n    hostname: pi-2\n"
                                            "    install_token: other-token-000000000002\n")

    def conflicts(self, rollout, others=None):
        merged = nd.merge_rollout(self.devices[MAC], {**ROLLOUT, **rollout})
        return nd.rollout_conflicts(MAC, merged, self.devices, others or {})

    def test_a_hostname_of_another_devices_settings(self):
        self.assertEqual(self.conflicts({"hostname": "pi-2"}),
                         [f"rollout {MAC}: hostname: the same value is set for another device"])
        self.assertEqual(self.conflicts({"hostname": "pi-3"}), [])
        # Its own hostname is no conflict.
        self.assertEqual(self.conflicts({"hostname": "pi-1"}), [])

    def test_a_hostname_of_another_devices_rollout(self):
        others = {self.OTHER: {**ROLLOUT, "install_token": "other-rollout-token-00002", "hostname": "pi-3"},
                  MAC: {"hostname": "pi-3"}}
        self.assertEqual(self.conflicts({"hostname": "pi-3"}, others),
                         [f"rollout {MAC}: hostname: the same value is set for another device"])
        # The device's own hostname, taken by another device's rollout.
        self.assertEqual(self.conflicts({}, {self.OTHER: {"hostname": "pi-1"}}),
                         [f"rollout {MAC}: hostname: the same value is set for another device"])

    def test_a_token_of_another_device(self):
        errors = self.conflicts({"install_token": "other-token-000000000002", "hostname": "pi-2"})
        self.assertEqual(errors, [f"rollout {MAC}: install_token: the same value is set for another device",
                                  f"rollout {MAC}: hostname: the same value is set for another device"])
        self.assertNotIn("other-token", " ".join(errors))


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
