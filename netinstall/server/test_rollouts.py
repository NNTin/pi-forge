"""rollouts and install_state: the control page's rollouts, merged over the
device settings, superseded by them, and their states in the record."""
import base64
import json
import struct
import unittest

from test_install_state import (  # sets the path
    DECLARED, InstallsFixture, ONE, PASSWORD_HASH, RECORD, TOKEN_ONE, TOKEN_TWO, TWO, devices,
)

from install_state import (  # noqa: E402
    LAST_ATTEMPT_TIMEOUT, MAX_ATTEMPTS, RELEASE_RECHECK, RELEASE_RETRY, Refused, token_sha256,
)
from kube_api import KubernetesError  # noqa: E402
from releases import ReleaseError  # noqa: E402
import netinstall_devices  # noqa: E402
import rollouts  # noqa: E402
from rollouts import RolloutState, RolloutsSecret, parse  # noqa: E402

ROLLOUT_TOKEN = "rollout-token-SECRET-0000001"
ROLLOUT_TOKEN_2 = "rollout-token-SECRET-0000002"
NEW_SECRET_TOKEN = "a-new-token-for-device-1"
HASH = "$y$j9T$testtesttesttesttestt.$0000000000000000000000000000000000000000000"
UNKNOWN = "dc:a6:32:00:00:09"


def secret(**rollouts_by_mac):
    """The rollouts Secret's object, as the API returns it."""
    return {"data": {mac.replace(":", "-"): base64.b64encode(json.dumps(values).encode()).decode()
                     for mac, values in rollouts_by_mac.items()}}


def rollout(token=ROLLOUT_TOKEN, image="pi-forge-emeet", channel="v0.3.1", **more):
    return {"image": image, "channel": channel, "install_token": token, **more}


class ParseTest(unittest.TestCase):
    def setUp(self):
        self.logs = []

    def log(self, event, **fields):
        self.logs.append({"event": event, **fields})

    def test_a_rollout_per_mac(self):
        parsed = parse(secret(**{ONE: rollout()}), self.log)
        self.assertEqual(list(parsed), [ONE])
        self.assertEqual(parsed[ONE].values, rollout())
        self.assertEqual(parsed[ONE].identity, token_sha256(ROLLOUT_TOKEN))
        self.assertNotIn(ROLLOUT_TOKEN, repr(parsed))

    def test_keys_that_are_no_mac_are_ignored_and_logged(self):
        parsed = parse({"data": {"dc:a6:32:00:00:01": "e30=", "pi-1": "e30="}}, self.log)
        self.assertEqual(parsed, {})
        self.assertEqual([line["event"] for line in self.logs], ["rollout-ignored", "rollout-ignored"])

    def test_broken_values_have_no_values(self):
        data = {"dc-a6-32-00-00-01": "not base64!", "dc-a6-32-00-00-02": base64.b64encode(b"{").decode(),
                "dc-a6-32-00-00-03": base64.b64encode(b"x" * (rollouts.MAX_VALUE + 1)).decode()}
        parsed = parse({"data": data}, self.log)
        self.assertEqual([rollout.values for rollout in parsed.values()], [None, None, None])
        # Each still has an identity, of its bytes.
        self.assertEqual(len({rollout.identity for rollout in parsed.values()}), 3)

    def test_a_missing_secret_is_no_rollouts(self):
        class Kube:
            status = 404

            def get_secret(self, name):
                raise KubernetesError("not found", self.status)

        kube = Kube()
        self.assertEqual(RolloutsSecret(kube, "netinstall-rollouts", self.log).read(), {})
        kube.status = 403
        with self.assertRaises(KubernetesError):
            RolloutsSecret(kube, "netinstall-rollouts", self.log).read()


class RolloutStateTest(unittest.TestCase):
    def test_round_trip(self):
        state = RolloutState("a" * 64, "b" * 64, rollouts.INVALID, ("rollout x: image: missing",))
        self.assertEqual(RolloutState.from_text(state.to_text()), state)

    def test_invalid_states(self):
        base = {"token_sha256": "a" * 64, "secret_token_sha256": "b" * 64, "state": "armed", "errors": []}
        for value in ([], {}, {**base, "state": "waiting"}, {**base, "token_sha256": "x"},
                      {**base, "errors": [1]}, {**base, "more": 1}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RolloutState.from_text(json.dumps(value))


class RolloutsFixture(InstallsFixture):
    """Device 1 installed with its settings, and rollouts written; no tests of its own."""

    def setUp(self):
        super().setUp()
        # Device 1 is installed with its settings' token.
        self.attempt()
        self.installs.done(ONE, TOKEN_ONE)

    def roll(self, installs=None, **rollouts_by_mac):
        """Write the rollouts Secret; a server reads it. A restarted pod reads the same."""
        self.rollouts = parse(secret(**rollouts_by_mac), self.log)
        (installs or self.installs).set_rollouts(self.rollouts)
        # As the watcher does next: the rollouts arm once their releases allow them.
        (installs or self.installs).check_releases()

    def recorded(self, mac=ONE):
        text = self.kube.configmaps[RECORD].get("data", {}).get(mac.replace(":", "-") + ".rollout")
        return json.loads(text) if text else None

    def assertNoTokenAnywhere(self):
        for token in (ROLLOUT_TOKEN, ROLLOUT_TOKEN_2, TOKEN_ONE, TOKEN_TWO, NEW_SECRET_TOKEN):
            self.assertNotIn(token, json.dumps(self.kube.configmaps))
            self.assertNotIn(token, json.dumps(self.logs))


class RolloutsTest(RolloutsFixture):
    """The rules of pi-forge#87's requirement 4, on the install state."""

    def test_the_merge(self):
        self.assertEqual(self.answered(), [TWO])
        self.roll(**{ONE: rollout()})
        # The rollout's token is new: the device is answered again.
        self.assertEqual(self.answered(), [ONE, TWO])
        merged = self.installs.begin(ONE)
        settings = devices()[ONE]
        self.assertEqual((merged.image.name, merged.channel, merged.install_token),
                         ("pi-forge-emeet", "v0.3.1", ROLLOUT_TOKEN))
        # Every other field still comes from the device settings.
        for name in ("hostname", "disk", "user", "password_hash", "ssh_authorized_keys", "passwordless_sudo",
                     "wifi", "timezone", "keyboard", "agent_enabled"):
            self.assertEqual(getattr(merged, name), getattr(settings, name), name)
        self.assertEqual(self.recorded(), {"token_sha256": token_sha256(ROLLOUT_TOKEN),
                                           "secret_token_sha256": token_sha256(TOKEN_ONE),
                                           "state": "armed", "errors": []})
        self.assertNoTokenAnywhere()

    def test_a_rollout_cannot_set_other_fields(self):
        self.roll(**{ONE: rollout(disk="usb", agent={"enabled": True})})
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertEqual(self.recorded()["errors"], [
            f"rollout {ONE}: 2 unknown fields; the fields are image, channel, install_token, hostname, timezone, "
            "keyboard, user, passwordless_sudo, ssh, ssh_authorized_keys, wifi, interfaces"])

    def test_a_rollout_s_wifi(self):
        # pi-forge#104: the page's Wi-Fi replaces the settings' for the install.
        wifi = {"ssid": "SECRET-network", "password": "SECRET-passphrase", "country": "DE"}
        self.roll(**{ONE: rollout(wifi=wifi)})
        merged = self.installs.begin(ONE)
        self.assertEqual((merged.wifi.ssid, merged.wifi.password, merged.wifi.country),
                         ("SECRET-network", "SECRET-passphrase", "DE"))
        self.assertIn("SECRET-network", merged.cloud_init()["network-config"])
        self.assertEqual(merged.hostname, devices()[ONE].hostname)
        self.assertEqual(self.recorded()["state"], "armed")
        # Not valid: invalid, with an error that holds no value.
        self.roll(**{ONE: rollout(token=ROLLOUT_TOKEN_2, wifi={**wifi, "password": "SECRET"})})
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertEqual(len(self.recorded()["errors"]), 1)
        self.assertIn("wifi.password", self.recorded()["errors"][0])
        for text in (json.dumps(self.kube.configmaps), json.dumps(self.logs)):
            self.assertNotIn("SECRET", text)

    def test_a_rollout_for_an_unknown_mac_is_ignored_and_logged(self):
        self.roll(**{UNKNOWN: rollout()})
        self.assertIsNone(self.recorded(UNKNOWN))
        self.assertEqual(self.answered(), [TWO])
        self.assertEqual([line for line in self.logs if line["event"] == "rollout-ignored"],
                         [{"event": "rollout-ignored", "device": UNKNOWN, "reason": "not in the device settings"}])
        # Logged once, not every round.
        self.installs.sync()
        self.assertEqual(len([line for line in self.logs if line["event"] == "rollout-ignored"]), 1)
        # A device removed from the settings is unknown too.
        self.roll(**{ONE: rollout()})
        self.installs.set_devices({TWO: devices()[TWO]})
        self.assertEqual(self.answered(), [TWO])

    def test_the_merged_result_is_validated(self):
        cases = {
            "a Pi 3 image": (rollout(image="pi-forge-nixos-ao-rpi3"), "image: is a Raspberry Pi 3 image"),
            "no channel": (rollout(channel="stable"), "channel: is no channel"),
            "a token as the image": (rollout(image=ROLLOUT_TOKEN_2), "image: is not a Raspberry Pi 4 image"),
            "the device's own token": (rollout(token=TOKEN_ONE), "install_token: the same value as the device "
                                                                 "settings' own; use a new one"),
            "a short token": (rollout(token="short"), "install_token: must be 22 to 128"),
            "a missing field": ({"image": "pi-forge-emeet", "install_token": ROLLOUT_TOKEN}, "channel: missing"),
            "another device's token": (rollout(token=TOKEN_TWO), "install_token: the same value is set for another device"),
            "no object": ("pi-forge-emeet", "must be a mapping"),
        }
        for what, (values, error) in cases.items():
            with self.subTest(what):
                self.roll(**{ONE: values})
                recorded = self.recorded()
                self.assertEqual(recorded["state"], "invalid")
                self.assertIn(error, recorded["errors"][0])
                # An invalid rollout blocks the device: it gets nothing, rather
                # than its older settings.
                self.assertEqual(self.answered(), [TWO])
                with self.assertRaises(Refused) as refused:
                    self.installs.begin(ONE)
                self.assertIn("the rollout of", refused.exception.text)
        # The errors in the record and the log say what is wrong, without the value.
        for value in ("short", TOKEN_TWO, "stable", "rpi3", ROLLOUT_TOKEN_2, TOKEN_ONE):
            self.assertNotIn(value, json.dumps(self.kube.configmaps))
            self.assertNotIn(value, json.dumps(self.logs))
        # Fixed: armed.
        self.roll(**{ONE: rollout(token=TOKEN_TWO + "x")})
        self.assertEqual(self.recorded()["state"], "armed")

    def test_a_rollout_sets_any_setting(self):
        # pi-forge#113: every setting of the registry, by its devices.yaml field.
        self.roll(**{ONE: rollout(hostname="pi-forge-renamed", timezone="Europe/Paris", passwordless_sudo=None,
                                  user={"password_hash": HASH}, ssh={"password_authentication": True},
                                  wifi={"ssid": "SECRET-network", "password": "SECRET-passphrase", "country": "DE",
                                        "hidden": True, "wpa3_only": True})})
        self.assertEqual(self.recorded()["state"], "armed")
        merged = self.installs.begin(ONE)
        settings = devices()[ONE]
        self.assertEqual((merged.hostname, merged.timezone, merged.passwordless_sudo, merged.password_hash,
                          merged.ssh_password_authentication, merged.wifi.hidden, merged.wifi.wpa3_only),
                         ("pi-forge-renamed", "Europe/Paris", False, HASH, True, True, True))
        # Left out: the settings' own.
        self.assertEqual((merged.keyboard, merged.user, merged.ssh_authorized_keys, merged.disk),
                         (settings.keyboard, settings.user, settings.ssh_authorized_keys, settings.disk))
        self.assertIn("ssh_pwauth: true", merged.cloud_init()["user-data"])
        for text in (json.dumps(self.kube.configmaps), json.dumps(self.logs)):
            for value in ("SECRET", HASH):
                self.assertNotIn(value, text)

    def test_a_rollouts_interfaces_on_nixos_are_invalid(self):
        self.roll(**{ONE: rollout(image="pi-forge-nixos-ao-rpi4", interfaces={"i2c": True})})
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertIn("interfaces.i2c: needs a cloudinit-rpi image", self.recorded()["errors"][0])

    def test_a_hostname_of_another_device_is_invalid(self):
        # Another device's hostname in the settings, without the value in the errors.
        self.roll(**{ONE: rollout(hostname="pi-forge-example-2")})
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertEqual(self.recorded()["errors"],
                         [f"rollout {ONE}: hostname: the same value is set for another device"])
        self.assertEqual(self.answered(), [TWO])
        # Or in its rollout: both are invalid.
        self.roll(**{ONE: rollout(hostname="pi-forge-new"),
                     TWO: rollout(token=ROLLOUT_TOKEN_2, hostname="pi-forge-new")})
        self.assertEqual([self.recorded(mac)["state"] for mac in (ONE, TWO)], ["invalid", "invalid"])
        self.assertNotIn("pi-forge-new", json.dumps(self.kube.configmaps))
        # A hostname nobody else has.
        self.roll(**{ONE: rollout(token=ROLLOUT_TOKEN + "x", hostname="pi-forge-new")})
        self.assertEqual(self.recorded()["state"], "armed")

    def test_the_largest_rollout_fits(self):
        # 16 RSA 4096 keys with comments, and every other setting at its longest.
        blob = struct.pack(">I", 7) + b"ssh-rsa" + struct.pack(">I", 3) + b"\x01\x00\x01" + struct.pack(">I", 513) \
            + b"\x00" + b"\xff" * 512
        keys = [f"ssh-rsa {base64.b64encode(blob).decode()} owner-{number:02}@a-long-laptop-name.example.org"
                for number in range(netinstall_devices.MAX_SSH_KEYS)]
        values = rollout(
            hostname="p" * 63, timezone="America/Argentina/" + "B" * 46, keyboard="k" * 32,
            user={"name": "u" * 32, "password_hash": "$y$jB5$" + "s" * 22 + "$" + "h" * 43},
            passwordless_sudo=True, ssh={"enabled": True, "password_authentication": True},
            ssh_authorized_keys=keys,
            wifi={"ssid": "n" * 32, "password": "~" * 128, "open": False, "country": "DE", "hidden": True,
                  "wpa3_only": True},
            interfaces={"i2c": False, "spi": False, "onewire": False, "serial": "disabled", "usb_gadget": False},
        )
        self.assertLessEqual(len(json.dumps(values).encode()), rollouts.MAX_VALUE)
        self.assertGreater(len(json.dumps(values).encode()), 12 * 1024)
        self.roll(**{ONE: values})
        self.assertEqual(self.recorded()["state"], "armed", self.recorded()["errors"])
        self.assertEqual(len(self.installs.begin(ONE).ssh_authorized_keys), 16)

    def test_a_rollout_over_max_value_is_invalid(self):
        values = rollout(ssh_authorized_keys=["x" * rollouts.MAX_VALUE])
        self.assertGreater(len(json.dumps(values).encode()), rollouts.MAX_VALUE)
        self.roll(**{ONE: values})
        self.assertTrue(self.rollouts[ONE].too_large)
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertEqual(self.recorded()["errors"], [
            f"rollout {ONE}: is larger than {rollouts.MAX_VALUE} bytes; it may hold at most 16 SSH keys"])
        self.assertEqual(self.answered(), [TWO])

    def test_the_rollouts_of_before_stay_valid(self):
        # As the control page wrote them for pi-forge#87 and #104.
        for values in (rollout(), rollout(token=ROLLOUT_TOKEN_2,
                                          wifi={"ssid": "SECRET-open", "country": "DE"})):
            with self.subTest(values=sorted(values)):
                self.roll(**{ONE: values})
                self.assertEqual(self.recorded()["state"], "armed")
        self.assertTrue(self.installs.begin(ONE).wifi.open)

    def test_two_rollouts_with_one_token(self):
        self.roll(**{ONE: rollout(), TWO: rollout()})
        self.assertEqual([self.recorded(mac)["state"] for mac in (ONE, TWO)], ["invalid", "invalid"])

    def test_the_states_of_a_rollout(self):
        self.roll(**{ONE: rollout()})
        self.assertEqual(self.installs.rollout_state(ONE), "armed")
        self.assertEqual(self.attempt(), 1)
        self.assertEqual(self.recorded()["state"], "installing")
        # The attempt and its rollout state are one write.
        entry = json.loads(self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01"])
        self.assertEqual((entry["token_sha256"], entry["install"]["image"]),
                         (token_sha256(ROLLOUT_TOKEN), "pi-forge-emeet"))
        self.assertTrue(self.installs.done(ONE, ROLLOUT_TOKEN))
        self.assertEqual(self.recorded()["state"], "done")
        self.assertEqual(self.answered(), [TWO])
        self.assertNoTokenAnywhere()

    def test_failed_attempts(self):
        self.roll(**{ONE: rollout()})
        self.attempt()
        # Attempts left: the device is answered again.
        self.installs.failed(ONE, ROLLOUT_TOKEN)
        self.assertEqual(self.recorded()["state"], "armed")
        for _ in range(MAX_ATTEMPTS - 1):
            self.attempt()
        self.assertEqual(self.recorded()["state"], "installing")
        self.installs.failed(ONE, ROLLOUT_TOKEN)
        self.assertEqual(self.recorded()["state"], "failed")
        self.assertEqual(self.answered(), [TWO])
        # The device settings' token does not count for the rollout's install.
        with self.assertRaises(Refused):
            self.installs.failed(ONE, TOKEN_ONE)

    def test_a_rollout_with_the_devices_own_token_installs_nothing(self):
        # Device 1's entry is done with its settings' token: taking it as the
        # rollout's install would mark the rollout done, uninstalled.
        self.roll(**{ONE: rollout(token=TOKEN_ONE)})
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertNotEqual(self.installs.rollout_state(ONE), "done")
        self.installs.sync()
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertEqual(self.answered(), [TWO])
        self.assertNoTokenAnywhere()

    def test_a_last_attempt_that_never_reports_fails_its_rollout(self):
        now = [self.installs.clock()]
        self.installs.clock = lambda: now[0]
        self.roll(**{ONE: rollout()})
        for _ in range(MAX_ATTEMPTS):
            self.attempt()
        # The device gets no more answers; its last attempt may still report.
        self.assertEqual(self.answered(), [TWO])
        self.installs.sync()
        self.assertEqual(self.recorded()["state"], "installing")
        now[0] += LAST_ATTEMPT_TIMEOUT - 1
        self.installs.sync()
        self.assertEqual(self.recorded()["state"], "installing")
        now[0] += 1
        self.installs.sync()
        self.assertEqual(self.recorded()["state"], "failed")
        # A late "done" still counts.
        self.assertTrue(self.installs.done(ONE, ROLLOUT_TOKEN))
        self.assertEqual(self.recorded()["state"], "done")

    def test_a_restart_forgets_the_running_last_attempt(self):
        self.roll(**{ONE: rollout()})
        for _ in range(MAX_ATTEMPTS):
            self.attempt()
        self.assertEqual(self.recorded()["state"], "installing")
        self.pod()
        self.assertEqual(self.recorded()["state"], "failed")

    def test_an_armed_rollout_whose_attempts_ran_out(self):
        # Such as attempts that never reported, then a restart.
        self.roll(**{ONE: rollout()})
        for _ in range(MAX_ATTEMPTS):
            self.attempt()
        restarted = self.pod()
        self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"] = json.dumps(
            {**self.recorded(), "state": "armed"})
        restarted.load_record()
        self.assertEqual(self.recorded()["state"], "failed")

    def test_after_done_the_rollout_stays_applied(self):
        self.roll(**{ONE: rollout()})
        self.attempt()
        self.installs.done(ONE, ROLLOUT_TOKEN)
        # The settings' older token is not pending again, nor after a restart.
        self.assertEqual(self.answered(), [TWO])
        self.pod()
        self.assertEqual(self.answered(), [TWO])
        self.assertEqual(self.recorded()["state"], "done")

    def test_removing_a_rollout_returns_the_device_to_its_settings(self):
        self.roll(**{ONE: rollout()})
        self.attempt()
        self.installs.done(ONE, ROLLOUT_TOKEN)
        self.roll()
        self.assertIsNone(self.recorded())
        self.assertEqual(self.installs.begin(ONE).install_token, TOKEN_ONE)
        # So the settings' older token is pending again: removing a rollout
        # that installed reinstalls the device with its settings.
        self.assertEqual(self.answered(), [ONE, TWO])

    def test_removing_an_armed_rollout_changes_nothing_installed(self):
        self.roll(**{ONE: rollout()})
        self.roll()
        self.assertEqual(self.answered(), [TWO])

    def test_a_new_token_in_the_settings_supersedes_the_rollout(self):
        self.roll(**{ONE: rollout()})
        self.installs.set_devices(devices(one=NEW_SECRET_TOKEN))
        self.assertEqual(self.recorded(), {"token_sha256": token_sha256(ROLLOUT_TOKEN),
                                           "secret_token_sha256": token_sha256(TOKEN_ONE),
                                           "state": "superseded", "errors": []})
        self.assertIsNone(self.installs.rollout_state(ONE))
        # The settings win: their new token is pending, with their image.
        device = self.installs.begin(ONE)
        self.assertEqual((device.install_token, device.image.name), (NEW_SECRET_TOKEN, "pi-forge-nixos-ao-rpi4"))
        # It stays superseded, even when the settings get their old token
        # back, which installed already.
        self.installs.set_devices(devices())
        self.assertEqual(self.recorded()["state"], "superseded")
        self.assertEqual(self.installs.state(ONE), ("installed", 1))
        self.assertNoTokenAnywhere()

    def test_supersedes_a_rollout_that_installed_too(self):
        self.roll(**{ONE: rollout()})
        self.attempt()
        self.installs.done(ONE, ROLLOUT_TOKEN)
        self.installs.set_devices(devices(one=NEW_SECRET_TOKEN))
        self.assertEqual(self.recorded()["state"], "superseded")
        self.assertEqual(self.answered(), [ONE, TWO])

    def test_a_new_rollout_records_the_settings_token_of_then(self):
        self.roll(**{ONE: rollout()})
        self.installs.set_devices(devices(one=NEW_SECRET_TOKEN))
        self.roll(**{ONE: rollout(token=ROLLOUT_TOKEN_2)})
        self.assertEqual(self.recorded(), {"token_sha256": token_sha256(ROLLOUT_TOKEN_2),
                                           "secret_token_sha256": token_sha256(NEW_SECRET_TOKEN),
                                           "state": "armed", "errors": []})
        self.assertEqual(self.installs.begin(ONE).install_token, ROLLOUT_TOKEN_2)

    def test_a_rollout_whose_token_installed_already_is_done(self):
        self.roll(**{ONE: rollout()})
        self.attempt()
        self.installs.done(ONE, ROLLOUT_TOKEN)
        self.roll()
        self.roll(**{ONE: rollout()})
        self.assertEqual(self.recorded()["state"], "done")
        self.assertEqual(self.answered(), [TWO])

    def test_a_rollout_applies_only_once_the_record_holds_it(self):
        self.kube.failures = 1
        self.roll(**{ONE: rollout()})
        self.assertIsNone(self.recorded())
        self.assertEqual(self.answered(), [TWO])
        self.assertEqual(self.installs.begin(TWO).install_token, TOKEN_TWO)
        self.assertIn("record-failed", [line["event"] for line in self.logs])
        # The next round checks its release again, and writes it.
        self.installs.check_releases()
        self.assertEqual(self.recorded()["state"], "armed")
        self.assertEqual(self.answered(), [ONE, TWO])

    def test_a_restart_keeps_the_rollouts(self):
        self.roll(**{ONE: rollout()})
        self.attempt()
        restarted = self.pod()
        self.assertEqual(restarted.rollout_state(ONE), "installing")
        self.assertEqual(restarted.begin(ONE).install_token, ROLLOUT_TOKEN)

    def test_an_invalid_rollout_state_blocks_its_device(self):
        self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"] = "{"
        installs = self.pod()
        self.assertEqual(installs.state(ONE)[0], "invalid")
        self.assertEqual(self.answered(), [TWO])

    def test_a_record_with_rollouts_reads_back(self):
        self.roll(**{ONE: rollout(), TWO: rollout(token=ROLLOUT_TOKEN_2)})
        installs = self.pod()
        self.assertEqual(installs.record.rollouts, self.installs.record.rollouts)
        self.assertEqual(sorted(installs.record.entries), [ONE])


SHA256_HASH = "$5$testsalt$0000000000000000000000000000000000000000000"
# The manifest of a release from before pi-forge#114.
OLDER = {"os_capabilities": (), "device_capabilities": (), "release_date": ""}


class RolloutReleaseTest(RolloutsFixture):
    """A rollout arms only once the release its channel resolves to allows
    its merged settings (pi-forge#116)."""

    def tearDown(self):
        # No value in the record or the log: no token, hash, network or passphrase.
        for text in (json.dumps(self.kube.configmaps), json.dumps(self.logs)):
            for value in (ROLLOUT_TOKEN, TOKEN_ONE, TOKEN_TWO, PASSWORD_HASH, SHA256_HASH, "SECRET"):
                self.assertNotIn(value, text)

    def assertInvalid(self, errors):
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertEqual(self.recorded()["errors"], errors)
        # The agent is never told to reboot, and the device gets nothing.
        self.assertIsNone(self.installs.rollout_command(ONE))
        self.assertEqual(self.answered(), [TWO])
        with self.assertRaises(Refused):
            self.installs.begin(ONE)

    def test_a_rollout_the_release_allows_arms(self):
        self.roll(**{ONE: rollout(interfaces={"i2c": True})})
        self.assertEqual(self.recorded()["state"], "armed")
        self.assertEqual(self.releases.asked, ["v0.3.1"])
        self.assertIsNotNone(self.installs.rollout_command(ONE))

    def test_i2c_on_a_nixos_image_is_invalid_at_arm(self):
        self.roll(**{ONE: rollout(image="pi-forge-nixos-ao-rpi4", interfaces={"i2c": True})})
        self.assertEqual(self.recorded()["state"], "invalid")
        self.assertIn("interfaces.i2c: needs a cloudinit-rpi image", self.recorded()["errors"][0])
        self.assertIsNone(self.installs.rollout_command(ONE))

    def test_a_capability_the_release_lacks_is_invalid_at_arm(self):
        lacking = tuple(name for name in DECLARED.os["cloudinit-rpi"] if name != "i2c")
        self.releases.images["v0.3.1"] = {"os_capabilities": lacking}
        self.roll(**{ONE: rollout(interfaces={"i2c": True})})
        self.assertInvalid([f"rollout {ONE}: interfaces.i2c: pi-forge-emeet of release v0.3.1 doesn't offer it: "
                            "the image doesn't declare the capability i2c"])
        # Checked again only after RELEASE_RECHECK seconds, not every round.
        del self.releases.images["v0.3.1"]
        self.installs.check_releases()
        self.assertEqual((self.recorded()["state"], self.releases.asked), ("invalid", ["v0.3.1"]))
        # The release allows it again: the next check arms it.
        self.now += RELEASE_RECHECK
        self.installs.check_releases()
        self.assertEqual((self.recorded()["state"], self.recorded()["errors"]), ("armed", []))

    def test_user_required_without_a_password_hash(self):
        self.roll(**{ONE: rollout(user={"password_hash": None})})
        self.assertInvalid([f"rollout {ONE}: user.password_hash: missing; pi-forge-emeet of release v0.3.1 "
                            "requires a user name and a login password (user_required)"])

    def test_an_older_release_without_capabilities(self):
        self.releases.images["v0.3.1"] = OLDER
        # The settings' passwordless sudo needs a capability, and their
        # yescrypt hash a release_date of 2023 or later.
        self.roll(**{ONE: rollout()})
        self.assertInvalid([
            f"rollout {ONE}: passwordless_sudo: pi-forge-emeet of release v0.3.1 doesn't offer it: the image "
            "doesn't declare the capability passwordless_sudo",
            f"rollout {ONE}: user.password_hash: a yescrypt hash, and pi-forge-emeet of release v0.3.1 is dated "
            "before 2023-01-01 or not dated: Imager gives its images a sha256-crypt ($5$) hash (osUsesYescrypt)"])
        # What it allows: no passwordless sudo, a sha256-crypt hash, and no
        # user_required, which it doesn't declare.
        self.roll(**{ONE: rollout(token=ROLLOUT_TOKEN_2, passwordless_sudo=False,
                                  user={"password_hash": SHA256_HASH})})
        self.assertEqual(self.recorded()["state"], "armed")

    def test_an_unknown_capability_offers_nothing(self):
        renamed = tuple("i2c-bus" if name == "i2c" else name for name in DECLARED.os["cloudinit-rpi"])
        self.releases.images["v0.3.1"] = {"os_capabilities": renamed}
        self.roll(**{ONE: rollout(interfaces={"i2c": True})})
        self.assertInvalid([f"rollout {ONE}: interfaces.i2c: pi-forge-emeet of release v0.3.1 doesn't offer it: "
                            "the image doesn't declare the capability i2c"])

    def test_a_release_that_does_not_exist_is_invalid(self):
        self.releases.errors["v0.3.1"] = ReleaseError("there is no release v0.3.1")
        self.roll(**{ONE: rollout()})
        self.assertInvalid([f"rollout {ONE}: image: pi-forge-emeet (v0.3.1): there is no release v0.3.1"])
        # GitHub is asked again only after RELEASE_RECHECK seconds, not every round.
        for _ in range(3):
            self.installs.check_releases()
        self.assertEqual(self.releases.asked, ["v0.3.1"])
        # A new rollout is checked at once.
        self.roll(**{ONE: rollout(token=ROLLOUT_TOKEN_2)})
        self.assertEqual(self.releases.asked, ["v0.3.1", "v0.3.1"])

    def test_a_release_the_server_cannot_reach_yet_leaves_the_rollout_waiting(self):
        self.releases.errors["v0.3.1"] = ReleaseError("cannot reach GitHub: timed out", transient=True)
        self.roll(**{ONE: rollout()})
        # Requested: the record has no state of it, and the device keeps its settings.
        self.assertIsNone(self.recorded())
        self.assertIsNone(self.installs.rollout_command(ONE))
        self.assertEqual(self.answered(), [TWO])
        self.assertEqual([line for line in self.logs if line["event"] == "rollout-waiting"],
                         [{"event": "rollout-waiting", "device": ONE, "reason": "cannot reach GitHub: timed out"}])
        # Not asked again before RELEASE_RETRY seconds, nor logged again.
        self.installs.check_releases()
        self.assertEqual(self.releases.asked, ["v0.3.1"])
        self.now += RELEASE_RETRY
        self.installs.check_releases()
        self.assertEqual(self.releases.asked, ["v0.3.1", "v0.3.1"])
        self.assertEqual(len([line for line in self.logs if line["event"] == "rollout-waiting"]), 1)
        # Reached: it arms.
        del self.releases.errors["v0.3.1"]
        self.now += RELEASE_RETRY
        self.installs.check_releases()
        self.assertEqual(self.recorded()["state"], "armed")
        self.assertEqual(self.answered(), [ONE, TWO])

    def test_an_invalid_rollout_stays_invalid_while_its_release_cannot_be_reached(self):
        self.releases.images["v0.3.1"] = OLDER
        self.roll(**{ONE: rollout()})
        errors = self.recorded()["errors"]
        self.releases.errors["v0.3.1"] = ReleaseError("cannot reach GitHub: timed out", transient=True)
        self.now += RELEASE_RECHECK
        self.installs.check_releases()
        self.assertEqual(self.releases.asked, ["v0.3.1", "v0.3.1"])
        self.assertInvalid(errors)

    def test_an_armed_rollout_is_not_checked_again_until_its_install(self):
        self.roll(**{ONE: rollout()})
        self.releases.images["v0.3.1"] = OLDER
        self.installs.check_releases()
        self.assertEqual(self.recorded()["state"], "armed")
        self.assertEqual(self.releases.asked, ["v0.3.1"])

    def test_a_rollout_an_older_server_armed_stays_armed(self):
        # Stored before pi-forge#116: the install's check still applies.
        identity = token_sha256(ROLLOUT_TOKEN)
        self.kube.configmaps[RECORD]["data"]["dc-a6-32-00-00-01.rollout"] = RolloutState(
            identity, token_sha256(TOKEN_ONE), rollouts.ARMED).to_text()
        self.rollouts = parse(secret(**{ONE: rollout()}), self.log)
        self.releases.errors["v0.3.1"] = ReleaseError("cannot reach GitHub: timed out", transient=True)
        installs = self.pod()
        self.assertEqual(installs.rollout_state(ONE), "armed")
        self.assertEqual(installs.rollout_command(ONE), identity)
        self.assertEqual(self.releases.asked, [])


if __name__ == "__main__":
    unittest.main()
