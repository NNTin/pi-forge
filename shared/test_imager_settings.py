"""shared/imager_settings.py: the registry of Imager's settings, and offer()."""
import copy
import dataclasses
import unittest
from unittest import mock

import imager_cloudinit
import imager_contract
import imager_settings as registry
from imager_settings import (
    DEVICE, EXCLUDED, NOT_OFFERED, NOT_SUPPORTED_YET, OFFERED, OS, SUPPORTED, UNKNOWN, UNPORTED, UNUSED,
)

ALL_OS = sorted(registry.OS_CAPABILITIES)
ALL_DEVICE = sorted(registry.DEVICE_CAPABILITIES)
INTERFACES = ("i2c", "spi", "onewire", "serial", "usb_gadget")
# The settings Imager offers for every image it customises (isStepOffered:
# hostname, locale, user, Wi-Fi and remote access need no capability).
EVERY_FORMAT = (
    "hostname", "timezone", "keyboard", "user_name", "password", "ssh_enabled", "ssh_authorized_keys",
    "ssh_password_authentication", "wifi_ssid", "wifi_password", "wifi_open", "wifi_country", "wifi_hidden",
    "wifi_wpa3_only",
)


# What imager_cloudinit renders: every setting but the two exclusions.
RENDERED = (
    "hostname", "timezone", "keyboard", "user_name", "password", "passwordless_sudo", "ssh_enabled",
    "ssh_authorized_keys", "ssh_password_authentication", "wifi_ssid", "wifi_password", "wifi_open",
    "wifi_country", "wifi_hidden", "wifi_wpa3_only", "i2c", "spi", "onewire", "serial", "usb_gadget",
    "user_required",
)
# Of those, the checks that render nothing of their own.
CHECKS = ("user_required",)


def states(offer):
    return {item.setting.name: item.state for item in offer.settings}


def capability_states(offer):
    return {(item.side, item.name): item.state for item in offer.capabilities}


class SnapshotCoverageTest(unittest.TestCase):
    """Everything in the pinned Imager's contract is in the registry."""

    def setUp(self):
        self.snapshot = imager_contract.load()

    def test_the_registry_accounts_for_the_whole_snapshot(self):
        self.assertEqual(registry.problems(self.snapshot), [])

    def changed(self, change):
        snapshot = copy.deepcopy(self.snapshot)
        change(snapshot)
        return registry.problems(snapshot)

    def test_anything_new_in_the_snapshot_is_a_problem(self):
        cases = {
            "an init_format": (lambda s: s["schema"]["init_formats"].append("cloudinit-next"),
                               "the init_format 'cloudinit-next' of Imager is not in the registry"),
            "an OS capability": (lambda s: s["schema"]["os_capabilities"].append("bluetooth"),
                                 "the OS capability 'bluetooth' of Imager is not in the registry"),
            "a device capability": (lambda s: s["schema"]["device_capabilities"].append("bluetooth"),
                                    "the device capability 'bluetooth' of Imager is not in the registry"),
            "a generator key": (lambda s: s["generator_keys"].append("enableBluetooth"),
                                "the settings key 'enableBluetooth' of Imager is neither a setting's nor unused"),
            "a page's key": (lambda s: s["wizard_pages"]["WifiCustomizationStep"].append("wifiBand"),
                             "the settings key 'wifiBand' of Imager is neither a setting's nor unused"),
            "a capability check": (
                lambda s: s["capability_checks"].append({"file": "src/x.qml", "check": "checkHWCapability",
                                                         "capability": "bluetooth", "os_capability": None}),
                "checks the device capability 'bluetooth', which the registry doesn't classify"),
        }
        for name, (change, problem) in cases.items():
            with self.subTest(case=name):
                problems = self.changed(change)
                self.assertTrue(any(problem in line for line in problems), problems)

    def test_anything_gone_from_the_snapshot_is_a_problem(self):
        cases = {
            "an init_format": (lambda s: s["schema"]["init_formats"].remove("systemd"),
                               "the registry has the init_format 'systemd', which Imager doesn't"),
            "a capability": (lambda s: s["schema"]["os_capabilities"].remove("secure_boot"),
                             "the registry has the OS capability 'secure_boot', which Imager doesn't"),
            "a key": (lambda s: s["generator_keys"].remove("osReleaseDate"),
                      "the registry has the settings key 'osReleaseDate', which Imager neither reads nor writes"),
            "a page": (lambda s: s["wizard_pages"].pop("HostnameCustomizationStep"),
                       "hostname: Imager has no wizard page HostnameCustomizationStep"),
            "a gate": (lambda s: s["capability_checks"].__setitem__(slice(None), [
                c for c in s["capability_checks"] if c["capability"] != "serial_on_console_only"]),
                "serial console: Imager makes no checkHWCapability('serial_on_console_only')"),
        }
        for name, (change, problem) in cases.items():
            with self.subTest(case=name):
                problems = self.changed(change)
                self.assertTrue(any(problem in line for line in problems), problems)

    def test_a_key_written_by_another_page_is_a_problem(self):
        def move(snapshot):
            snapshot["wizard_pages"]["HostnameCustomizationStep"].remove("hostname")
            snapshot["wizard_pages"]["UserCustomizationStep"].append("hostname")

        self.assertIn("hostname: hostname is written by UserCustomizationStep, not HostnameCustomizationStep",
                      self.changed(move))

    def test_every_init_format_is_classified(self):
        self.assertEqual(
            {name: fmt.status for name, fmt in registry.INIT_FORMATS.items()},
            {"cloudinit-rpi": SUPPORTED, "cloudinit": SUPPORTED,
             "systemd": UNUSED, "rpi-preseed": UNUSED, "none": UNUSED, "": UNUSED},
        )
        for fmt in registry.INIT_FORMATS.values():
            with self.subTest(init_format=fmt.name):
                self.assertTrue(fmt.description)
                if fmt.status == UNUSED:
                    self.assertTrue(fmt.description.startswith("not used by pi-forge images"))

    def test_every_capability_is_classified(self):
        def status(capabilities, *statuses):
            return {n for n, c in capabilities.items() if c.status in statuses}

        # The epic's: every capability but the two exclusions is supported,
        # once its settings are ported.
        self.assertEqual(status(registry.OS_CAPABILITIES, SUPPORTED, UNPORTED),
                         {"passwordless_sudo", "user_required", "i2c", "spi", "onewire", "serial", "usb_otg"})
        self.assertEqual(status(registry.OS_CAPABILITIES, EXCLUDED), {"secure_boot", "rpi_connect"})
        self.assertEqual(status(registry.DEVICE_CAPABILITIES, SUPPORTED, UNPORTED),
                         {"i2c", "spi", "onewire", "serial", "serial_on_console_only", "usb_otg"})
        # Every one of them is ported (pi-forge#112).
        self.assertEqual(status(registry.OS_CAPABILITIES, UNPORTED), set())
        self.assertEqual(status(registry.DEVICE_CAPABILITIES, UNPORTED), set())
        for side, capabilities in registry.CAPABILITIES.items():
            for capability in capabilities.values():
                with self.subTest(side=side, capability=capability.name):
                    self.assertEqual(capability.side, side)
                    self.assertTrue(capability.explanation)
                    self.assertIn(capability.status, (SUPPORTED, EXCLUDED, UNPORTED))

    def test_every_unused_key_says_why(self):
        for key, reason in registry.UNUSED_KEYS.items():
            with self.subTest(key=key):
                self.assertGreater(len(reason), 20)


class ExclusionTest(unittest.TestCase):
    """Secure boot signing and Raspberry Pi Connect: excluded by the owner's
    decision (pi-forge#109), never offered and never unknown."""

    def test_both_are_excluded_with_the_epics_reasons(self):
        for name, words in (("secure_boot", ("private RSA key", "unable to boot", "signed boot")),
                            ("rpi_connect", ("Raspberry Pi ID token", "cloud service", "on the LAN"))):
            with self.subTest(name=name):
                setting, capability = registry.SETTINGS[name], registry.OS_CAPABILITIES[name]
                self.assertEqual((setting.status, capability.status), (EXCLUDED, EXCLUDED))
                self.assertTrue(setting.reason)
                self.assertEqual(setting.reason, capability.reason)
                self.assertEqual(setting.reason, registry.EXCLUSIONS[name])
                for word in words:
                    self.assertIn(word, setting.reason)

    def test_nothing_else_is_excluded(self):
        self.assertEqual({n for n, s in registry.SETTINGS.items() if s.status == EXCLUDED},
                         set(registry.EXCLUSIONS))

    def test_a_declared_exclusion_is_reported_as_excluded(self):
        for init_format in registry.INIT_FORMATS:
            if init_format in registry.NOT_CUSTOMISED:
                continue
            for name in registry.EXCLUSIONS:
                with self.subTest(init_format=init_format, name=name):
                    offer = registry.offer(init_format, [name], ALL_DEVICE)
                    item = offer.setting(name)
                    self.assertEqual(item.state, EXCLUDED)
                    self.assertEqual(item.reason, registry.EXCLUSIONS[name])
                    self.assertEqual(capability_states(offer)[(OS, name)], EXCLUDED)
                    self.assertEqual([c.reason for c in offer.capabilities if c.side == OS],
                                     [registry.EXCLUSIONS[name]])

    def test_an_exclusion_is_never_offered_or_unknown(self):
        for init_format in [*registry.INIT_FORMATS, "cloudinit-next", None]:
            for os_capabilities in ([], ALL_OS, ["secure_boot"], ["rpi_connect"]):
                with self.subTest(init_format=init_format, os=os_capabilities):
                    offer = registry.offer(init_format, os_capabilities, ALL_DEVICE)
                    for name in registry.EXCLUSIONS:
                        self.assertIn(offer.setting(name).state, (EXCLUDED, NOT_OFFERED))
                        self.assertNotEqual(capability_states(offer).get((OS, name)), UNKNOWN)
                    self.assertEqual(offer.unknown_capabilities(), ())


class ImagerGatingTest(unittest.TestCase):
    """offer() against the cases of Imager's own tests at the pin:
    src/test/qml/tst_wizard_gating.qml and tst_interfaces_step.qml."""

    def assert_states(self, offer, expected):
        actual = states(offer)
        for name, state in expected.items():
            with self.subTest(setting=name):
                self.assertEqual(actual[name], state, offer.setting(name).reason)

    def test_the_gating_table(self):
        # (case, init_format, OS capabilities, device capabilities, {setting: state})
        every = {name: OFFERED for name in EVERY_FORMAT}
        table = [
            # tst_wizard_gating, "everything": Secure Boot, Connect and the
            # interfaces are offered; pi-forge excludes the first two.
            ("everything", "cloudinit-rpi", ALL_OS, ALL_DEVICE,
             {**every, **{n: OFFERED for n in INTERFACES}, "passwordless_sudo": OFFERED,
              "user_required": OFFERED, "secure_boot": EXCLUDED, "rpi_connect": EXCLUDED}),
            # "nothing optional": none of them.
            ("nothing optional", "cloudinit-rpi", [], [],
             {**every, **{n: NOT_OFFERED for n in INTERFACES}, "passwordless_sudo": NOT_OFFERED,
              "user_required": NOT_OFFERED, "secure_boot": NOT_OFFERED, "rpi_connect": NOT_OFFERED}),
            # "connect only".
            ("connect only", "cloudinit-rpi", ["rpi_connect"], [],
             {**every, **{n: NOT_OFFERED for n in INTERFACES}, "secure_boot": NOT_OFFERED,
              "rpi_connect": EXCLUDED}),
            # tst_interfaces_step, "a supported interface is written as chosen".
            ("i2c on both", "cloudinit-rpi", ["i2c"], ["i2c"],
             {"i2c": OFFERED, "spi": NOT_OFFERED, "onewire": NOT_OFFERED, "serial": NOT_OFFERED,
              "usb_gadget": NOT_OFFERED}),
            # "an unsupported interface is written off whatever the box says":
            # the capability on one side only is no capability.
            ("i2c on the image only", "cloudinit-rpi", ["i2c"], [], {"i2c": NOT_OFFERED}),
            ("i2c on the board only", "cloudinit-rpi", [], ["i2c"], {"i2c": NOT_OFFERED}),
            # "choosing a different board re-derives what is offered": a
            # board with nothing to offer leaves the page off.
            ("a board without interfaces", "cloudinit-rpi", ALL_OS, [],
             {n: NOT_OFFERED for n in INTERFACES}),
            ("the USB gadget alone", "cloudinit-rpi", ["usb_otg"], ["usb_otg"],
             {"usb_gadget": OFFERED, "i2c": NOT_OFFERED, "serial": NOT_OFFERED}),
            # The interfaces need cloudinit-rpi (isStepOffered's
            # ccRpiAvailable), whatever the capabilities say.
            ("NixOS with every capability", "cloudinit", ALL_OS, ALL_DEVICE,
             {**every, **{n: NOT_OFFERED for n in INTERFACES}, "passwordless_sudo": OFFERED,
              "user_required": OFFERED, "secure_boot": EXCLUDED, "rpi_connect": EXCLUDED}),
        ]
        for case, init_format, os_capabilities, device_capabilities, expected in table:
            with self.subTest(case=case):
                self.assert_states(registry.offer(init_format, os_capabilities, device_capabilities), expected)

    def test_the_interfaces_need_cloudinit_rpi_and_both_capabilities(self):
        for init_format in [*registry.INIT_FORMATS, "cloudinit-next"]:
            for name in INTERFACES:
                capability = registry.SETTINGS[name].gate.capability
                for os_caps, device_caps in (([capability], [capability]), ([capability], []),
                                             ([], [capability])):
                    with self.subTest(init_format=init_format, setting=name, os=os_caps, device=device_caps):
                        item = registry.offer(init_format, os_caps, device_caps).setting(name)
                        expected = init_format == "cloudinit-rpi" and os_caps and device_caps
                        self.assertEqual(item.state, OFFERED if expected else NOT_OFFERED,
                                         item.reason)
                        imager, _ = registry.imager_offers(registry.SETTINGS[name].gate, init_format,
                                                           set(os_caps), set(device_caps))
                        self.assertEqual(imager, bool(expected))

    def test_the_reasons_say_what_is_missing(self):
        nixos = registry.offer("cloudinit", ["i2c"], ["i2c"]).setting("i2c")
        self.assertIn("needs a cloudinit-rpi image (Raspberry Pi OS)", nixos.reason)
        image = registry.offer("cloudinit-rpi", [], ["i2c"]).setting("i2c")
        self.assertEqual(image.reason, "the image doesn't declare the capability i2c")
        board = registry.offer("cloudinit-rpi", ["usb_otg"], []).setting("usb_gadget")
        self.assertEqual(board.reason, "the device doesn't declare the capability usb_otg")
        sudo = registry.offer("cloudinit", [], []).setting("passwordless_sudo")
        self.assertEqual(sudo.reason, "the image doesn't declare the capability passwordless_sudo")

    def test_console_needs_serial_on_console_only(self):
        modes = ["disabled", "default", "console_and_hardware", "hardware"]
        cases = (
            ("without it", ["serial"], ["serial"], modes),
            ("with it", ["serial"], ["serial", "serial_on_console_only"], modes + ["console"]),
            # It is a device capability: declared by the image it is unknown
            # and adds nothing.
            ("on the image", ["serial", "serial_on_console_only"], ["serial"], modes),
        )
        for case, os_caps, device_caps, expected in cases:
            with self.subTest(case=case):
                item = registry.offer("cloudinit-rpi", os_caps, device_caps).setting("serial")
                self.assertEqual(item.state, OFFERED)
                self.assertEqual([choice.value for choice in item.choices], expected)
        # Without serial itself, no mode at all.
        item = registry.offer("cloudinit-rpi", [], ["serial_on_console_only"]).setting("serial")
        self.assertEqual((item.state, item.choices), (NOT_OFFERED, ()))
        imager = {choice.value: choice.imager for choice in registry.SETTINGS["serial"].field.choices}
        self.assertEqual(imager, {"disabled": "Disabled", "default": "Default",
                                  "console_and_hardware": "Console & Hardware", "hardware": "Hardware",
                                  "console": "Console"})

    def test_nothing_is_offered_for_none(self):
        for init_format in ("none", "", None):
            with self.subTest(init_format=init_format):
                offer = registry.offer(init_format, ALL_OS, ALL_DEVICE)
                self.assertEqual(offer.offered(), ())
                self.assertEqual(offer.excluded(), ())
                self.assertEqual(set(states(offer).values()), {NOT_OFFERED})
                self.assertIn("Imager customises nothing", offer.setting("hostname").reason)

    def test_imager_customises_every_other_format(self):
        for init_format in ("systemd", "rpi-preseed", "cloudinit", "cloudinit-rpi", "cloudinit-next"):
            with self.subTest(init_format=init_format):
                self.assertEqual(registry.imager_offers(registry.EVERY, init_format, set(), set()), (True, ""))

    def test_formats_pi_forge_images_dont_use_offer_nothing(self):
        for init_format in ("systemd", "rpi-preseed"):
            with self.subTest(init_format=init_format):
                offer = registry.offer(init_format, ALL_OS, ALL_DEVICE)
                self.assertEqual(offer.offered(), ())
                self.assertEqual(offer.setting("hostname").reason,
                                 f"pi-forge images don't use init_format {init_format}")

    def test_an_unknown_format_is_not_supported_yet(self):
        offer = registry.offer("cloudinit-next", [], [])
        self.assertEqual(offer.offered(), ())
        self.assertEqual(offer.setting("hostname").state, NOT_SUPPORTED_YET)
        self.assertEqual(offer.setting("hostname").reason, "init_format cloudinit-next is not supported yet")

    def test_the_rest_needs_no_capability_on_both_families(self):
        for init_format in registry.PI_FORGE_FORMATS:
            with self.subTest(init_format=init_format):
                self.assert_states(registry.offer(init_format), {name: OFFERED for name in EVERY_FORMAT})

    def test_capabilities_are_compared_as_imager_compares_them(self):
        # Trimmed and in lower case, on both sides, and duplicates are one.
        offer = registry.offer("cloudinit-rpi", [" I2C", "i2c "], ["I2c"])
        self.assertEqual(offer.setting("i2c").state, OFFERED)
        self.assertEqual(capability_states(offer), {(OS, "i2c"): registry.OS_CAPABILITIES["i2c"].status,
                                                    (DEVICE, "i2c"): registry.DEVICE_CAPABILITIES["i2c"].status})

    def test_an_unknown_capability_is_not_supported_yet_and_offers_nothing(self):
        plain = states(registry.offer("cloudinit-rpi", ["passwordless_sudo"], []))
        offer = registry.offer("cloudinit-rpi", ["passwordless_sudo", "bluetooth"], ["bluetooth"])
        self.assertEqual(states(offer), plain)
        self.assertEqual(
            [(c.side, c.name, c.state, c.reason) for c in offer.unknown_capabilities()],
            [(OS, "bluetooth", UNKNOWN, "not supported yet"), (DEVICE, "bluetooth", UNKNOWN, "not supported yet")],
        )

    def test_an_unported_setting_is_not_supported_yet(self):
        unported = dataclasses.replace(registry.SETTINGS["wifi_hidden"], status=UNPORTED)
        with mock.patch.dict(registry.SETTINGS, {"wifi_hidden": unported}):
            item = registry.offer("cloudinit-rpi").setting("wifi_hidden")
            self.assertEqual(item.state, NOT_SUPPORTED_YET)
            self.assertEqual(item.reason, "Hidden Wi-Fi network is not supported by pi-forge yet")
            self.assertIn(item, registry.offer("cloudinit").not_supported_yet())

    def test_every_setting_is_reported_once_in_the_registrys_order(self):
        offer = registry.offer("cloudinit-rpi", ALL_OS, ALL_DEVICE)
        self.assertEqual([item.setting.name for item in offer.settings], list(registry.SETTINGS))

    def test_it_refuses_what_is_not_a_manifest_value(self):
        for args in ((1,), ("cloudinit", "i2c"), ("cloudinit", [1]), ("cloudinit", [], [None])):
            with self.subTest(args=args), self.assertRaises(TypeError):
                registry.offer(*args)

    def test_it_reads_a_manifest_entry_and_a_device(self):
        entry = {"init_format": "cloudinit-rpi", "capabilities": ["i2c"]}
        self.assertEqual(registry.offer_for_entry(entry, {"capabilities": ["i2c"]}).setting("i2c").state,
                         OFFERED)
        self.assertEqual(registry.offer_for_entry(entry).setting("i2c").state, NOT_OFFERED)
        self.assertEqual(registry.offer_for_entry({}).offered(), ())


HASH = "$y$j9T$" + "a" * 43
KEYS = ("ssh-ed25519 AAAA test",)
SSH = {"user": "alice", "ssh_enabled": True, "ssh_keys": KEYS}
PASSWORD = {"user": "alice", "password_hash": HASH}
NETWORK = {"wifi_ssid": "net", "wifi_country": "DE", "wifi_password": "passphrase"}
OPEN_NETWORK = {"wifi_ssid": "net", "wifi_country": "DE", "wifi_open": True}

# For each rendered setting: imager_cloudinit.Settings without and with it.
# For a check, with it the settings are refused.
SAMPLES = {
    "hostname": ({}, {"hostname": "pi-forge-test"}),
    "timezone": ({}, {"timezone": "Europe/Berlin"}),
    "keyboard": ({}, {"keyboard": "de"}),
    "user_name": ({"password_hash": HASH}, PASSWORD),
    "password": ({"user": "alice"}, PASSWORD),
    "passwordless_sudo": (SSH, {**SSH, "passwordless_sudo": True}),
    "ssh_enabled": (PASSWORD, {**PASSWORD, "ssh_enabled": True, "ssh_password_authentication": True}),
    "ssh_authorized_keys": ({**PASSWORD, "ssh_enabled": True, "ssh_password_authentication": True},
                            {**PASSWORD, "ssh_enabled": True, "ssh_password_authentication": True,
                             "ssh_keys": KEYS}),
    "ssh_password_authentication": ({**SSH, **PASSWORD}, {**SSH, **PASSWORD, "ssh_password_authentication": True}),
    "wifi_ssid": ({}, {"wifi_ssid": "net", "wifi_open": True}),
    "wifi_password": (OPEN_NETWORK, NETWORK),
    # An open network: the same network, without its passphrase.
    "wifi_open": (NETWORK, OPEN_NETWORK),
    "wifi_country": (NETWORK, {**NETWORK, "wifi_country": "FR"}),
    "wifi_hidden": (NETWORK, {**NETWORK, "wifi_hidden": True}),
    "wifi_wpa3_only": (NETWORK, {**NETWORK, "wifi_wpa3_only": True}),
    "i2c": ({}, {"i2c": True}),
    "spi": ({}, {"spi": True}),
    "onewire": ({}, {"onewire": True}),
    "serial": ({}, {"serial": "console_and_hardware"}),
    "usb_gadget": ({}, {"usb_gadget": True}),
    "user_required": ({"user": "alice"}, {"user": "alice", "user_required": True}),
}


class RenderedTest(unittest.TestCase):
    """A setting is supported exactly when imager_cloudinit renders it, so
    none is offered that the files Imager writes would silently drop."""

    def test_every_setting_but_the_exclusions_is_rendered(self):
        self.assertEqual([n for n, s in registry.SETTINGS.items() if s.status == SUPPORTED], list(RENDERED))
        self.assertEqual({n for n, s in registry.SETTINGS.items() if s.status == UNPORTED}, set())
        self.assertEqual({n for n, s in registry.SETTINGS.items() if s.status == EXCLUDED},
                         set(registry.EXCLUSIONS))

    def test_a_setting_has_a_port_exactly_when_it_is_supported(self):
        fields = {field.name for field in dataclasses.fields(imager_cloudinit.Settings)}
        for setting in registry.SETTINGS.values():
            with self.subTest(setting=setting.name):
                self.assertEqual(bool(setting.port), setting.status == SUPPORTED)
                if setting.port:
                    self.assertIn(setting.port, fields)

    def test_everything_the_port_renders_is_a_supported_setting(self):
        ports = {s.port for s in registry.SETTINGS.values() if s.status == SUPPORTED}
        self.assertEqual({field.name for field in dataclasses.fields(imager_cloudinit.Settings)}, ports)

    def test_the_checks_are_the_settings_without_a_field(self):
        self.assertEqual(tuple(n for n in RENDERED if registry.SETTINGS[n].field.kind == registry.NONE), CHECKS)

    def test_each_supported_setting_changes_the_files_it_is_rendered_in(self):
        self.assertEqual(set(SAMPLES), set(RENDERED))
        for name, (without, with_it) in SAMPLES.items():
            setting = registry.SETTINGS[name]
            # The sample varies the setting's own field of the port.
            changed = {field for field in {*without, *with_it} if without.get(field) != with_it.get(field)}
            self.assertIn(setting.port, changed, name)
            for init_format in setting.init_formats:
                with self.subTest(setting=name, init_format=init_format):
                    before = imager_cloudinit.files(imager_cloudinit.Settings(**without), init_format)
                    if name in CHECKS:
                        with self.assertRaises(ValueError):
                            imager_cloudinit.files(imager_cloudinit.Settings(**with_it), init_format)
                        continue
                    after = imager_cloudinit.files(imager_cloudinit.Settings(**with_it), init_format)
                    self.assertNotEqual(before, after)


class RegistryTest(unittest.TestCase):
    """Each setting has everything the page, the server and the docs need."""

    def test_it_holds_the_settings_of_the_epic(self):
        self.assertEqual(list(registry.SETTINGS), [
            "hostname", "timezone", "keyboard", "user_name", "password", "passwordless_sudo", "ssh_enabled",
            "ssh_authorized_keys", "ssh_password_authentication", "wifi_ssid", "wifi_password", "wifi_open",
            "wifi_country", "wifi_hidden", "wifi_wpa3_only", "i2c", "spi", "onewire", "serial", "usb_gadget",
            "user_required", "secure_boot", "rpi_connect",
        ])

    def test_every_setting_is_complete(self):
        for name, setting in registry.SETTINGS.items():
            with self.subTest(setting=name):
                self.assertEqual(setting.name, name)
                self.assertIn(setting.status, registry.STATUSES)
                self.assertIn(setting.secrecy, registry.SECRECIES)
                self.assertIn(setting.gate.rule, registry.RULES)
                self.assertIn(setting.field.kind, registry.KINDS)
                self.assertTrue(setting.init_formats)
                self.assertLessEqual(set(setting.init_formats), set(registry.PI_FORGE_FORMATS))
                for text in (setting.label, setting.page, setting.explanation, setting.default,
                             setting.raspberry_pi_os, setting.nixos):
                    self.assertTrue(text.strip())
                self.assertEqual(setting.gate.rule == registry.EVERY_FORMAT, not setting.gate.capability)
                if setting.gate.capability:
                    side = registry.OS if setting.gate.rule == registry.OS_CAPABILITY else registry.DEVICE
                    self.assertIn(setting.gate.capability, registry.CAPABILITIES[side])
                if setting.gate.rule == registry.DEVICE_AND_OS_CAPABILITY:
                    self.assertIn(setting.gate.capability, registry.OS_CAPABILITIES)
                if setting.status == SUPPORTED:
                    self.assertTrue(setting.field.checks)
                    self.assertEqual(setting.reason, "")
                    capability = registry.CAPABILITIES[registry.OS].get(setting.gate.capability)
                    if capability:
                        self.assertEqual(capability.status, SUPPORTED)
                # A field to fill in, or none at all.
                has_field = setting.field.kind != registry.NONE
                self.assertEqual(bool(setting.devices_field), has_field)
                self.assertEqual(bool(setting.rollout_field), has_field)
                self.assertEqual(bool(setting.field.choices), setting.field.kind == registry.CHOICE)

    def test_the_rollout_fields_are_named_as_in_devices_yaml(self):
        for setting in registry.SETTINGS.values():
            with self.subTest(setting=setting.name):
                self.assertEqual(setting.rollout_field, setting.devices_field)

    def test_the_devices_yaml_fields(self):
        self.assertEqual(
            {name: s.devices_field for name, s in registry.SETTINGS.items() if s.devices_field},
            {
                "hostname": "hostname", "timezone": "timezone", "keyboard": "keyboard", "user_name": "user.name",
                "password": "user.password_hash", "passwordless_sudo": "passwordless_sudo",
                "ssh_enabled": "ssh.enabled", "ssh_authorized_keys": "ssh_authorized_keys",
                "ssh_password_authentication": "ssh.password_authentication", "wifi_ssid": "wifi.ssid",
                "wifi_password": "wifi.password", "wifi_open": "wifi.open", "wifi_country": "wifi.country",
                "wifi_hidden": "wifi.hidden", "wifi_wpa3_only": "wifi.wpa3_only", "i2c": "interfaces.i2c",
                "spi": "interfaces.spi", "onewire": "interfaces.onewire", "serial": "interfaces.serial",
                "usb_gadget": "interfaces.usb_gadget",
            },
        )

    def test_the_secrets_are_write_only_and_the_keys_a_fact(self):
        secrecy = {name: s.secrecy for name, s in registry.SETTINGS.items()}
        self.assertEqual({n for n, s in secrecy.items() if s == registry.WRITE_ONLY}, {"password", "wifi_password"})
        self.assertEqual({n for n, s in secrecy.items() if s == registry.FACT}, {"ssh_authorized_keys"})
        for setting in registry.SETTINGS.values():
            with self.subTest(setting=setting.name):
                self.assertEqual(setting.field.kind in (registry.SECRET, registry.PASSWORD),
                                 setting.secrecy == registry.WRITE_ONLY)
        # pi-forge#118: the login password is typed and stored only as its hash.
        self.assertEqual({n for n, s in registry.SETTINGS.items() if s.field.kind == registry.PASSWORD}, {"password"})
        self.assertEqual(registry.SETTINGS["password"].rollout_field, "user.password_hash")

    def test_every_secret_has_the_fact_the_device_view_shows_instead(self):
        # pi-forge#113: whether a password and a passphrase are set, and the
        # keys' fingerprints; a shown setting has no fact.
        facts = {name: s.fact for name, s in registry.SETTINGS.items() if s.fact}
        self.assertEqual(facts, {"password": "password_set", "ssh_authorized_keys": "ssh_key_fingerprints",
                                 "wifi_password": "wifi_passphrase_set"})
        for setting in registry.SETTINGS.values():
            with self.subTest(setting=setting.name):
                self.assertEqual(bool(setting.fact), setting.secrecy != registry.SHOWN and bool(setting.devices_field))

    def test_no_field_has_two_secrecies(self):
        # A consumer that shows each shown setting by its field must never
        # reach a write-only value through another setting of that field.
        secrecies = {}
        for setting in registry.SETTINGS.values():
            for field in filter(None, (setting.devices_field, setting.rollout_field)):
                secrecies.setdefault(field, set()).add(setting.secrecy)
        self.assertEqual({field: s for field, s in secrecies.items() if len(s) > 1}, {})
        self.assertEqual(secrecies["wifi.password"], {registry.WRITE_ONLY})
        self.assertEqual(secrecies["user.password_hash"], {registry.WRITE_ONLY})

    def test_the_interfaces_are_for_raspberry_pi_os_only(self):
        for name in INTERFACES:
            with self.subTest(setting=name):
                setting = registry.SETTINGS[name]
                self.assertEqual(setting.init_formats, ("cloudinit-rpi",))
                self.assertTrue(setting.gate.cc_rpi)
                self.assertEqual(setting.gate.rule, registry.DEVICE_AND_OS_CAPABILITY)
                self.assertIn("only Raspberry Pi OS", setting.nixos)
        self.assertEqual(registry.SETTINGS["usb_gadget"].gate.capability, "usb_otg")
        self.assertEqual([s.name for s in registry.SETTINGS.values() if s.gate.cc_rpi], list(INTERFACES))

    def test_the_gates_of_the_capability_settings(self):
        self.assertEqual(
            {name: (s.gate.rule, s.gate.capability) for name, s in registry.SETTINGS.items() if s.gate.capability},
            {
                "passwordless_sudo": (registry.OS_CAPABILITY, "passwordless_sudo"),
                "user_required": (registry.OS_CAPABILITY, "user_required"),
                "secure_boot": (registry.OS_CAPABILITY, "secure_boot"),
                "rpi_connect": (registry.OS_CAPABILITY, "rpi_connect"),
                "i2c": (registry.DEVICE_AND_OS_CAPABILITY, "i2c"),
                "spi": (registry.DEVICE_AND_OS_CAPABILITY, "spi"),
                "onewire": (registry.DEVICE_AND_OS_CAPABILITY, "onewire"),
                "serial": (registry.DEVICE_AND_OS_CAPABILITY, "serial"),
                "usb_gadget": (registry.DEVICE_AND_OS_CAPABILITY, "usb_otg"),
            },
        )

    def test_every_supported_capability_gates_a_supported_setting(self):
        gated = {(registry.OS if s.gate.rule == registry.OS_CAPABILITY else side, s.gate.capability)
                 for s in registry.SETTINGS.values() if s.gate.capability and s.status == SUPPORTED
                 for side in ((registry.OS,) if s.gate.rule == registry.OS_CAPABILITY else (registry.OS, registry.DEVICE))}
        gated |= {(registry.DEVICE, c.gate.capability) for s in registry.SETTINGS.values()
                  if s.status == SUPPORTED for c in s.field.choices if c.gate}
        supported = {(side, name) for side, capabilities in registry.CAPABILITIES.items()
                     for name, capability in capabilities.items() if capability.status == SUPPORTED}
        self.assertEqual(supported, gated)

    def test_what_each_family_declares(self):
        # What shared/create-imager-manifest.py writes (pi-forge#114): the
        # interfaces and the USB gadget on Raspberry Pi OS only.
        self.assertEqual(registry.family_capabilities("cloudinit-rpi"),
                         ("passwordless_sudo", "user_required", "i2c", "spi", "onewire", "serial", "usb_otg"))
        self.assertEqual(registry.family_capabilities("cloudinit"), ("passwordless_sudo", "user_required"))
        for init_format in ("", "none", "systemd", "rpi-preseed", "unknown"):
            with self.subTest(init_format=init_format):
                self.assertEqual(registry.family_capabilities(init_format), ())
        self.assertEqual(registry.supported_device_capabilities(),
                         ("i2c", "spi", "onewire", "serial", "serial_on_console_only", "usb_otg"))

    def test_a_family_declares_a_capability_for_every_setting_it_honours(self):
        # Each setting a family's declared capabilities offer is one that
        # pi-forge supports on that family, and the other way round.
        for init_format in registry.PI_FORGE_FORMATS:
            declared = registry.family_capabilities(init_format)
            offer = registry.offer(init_format, declared, registry.supported_device_capabilities())
            with self.subTest(init_format=init_format):
                self.assertEqual(
                    {o.setting.name for o in offer.offered()},
                    {s.name for s in registry.SETTINGS.values()
                     if s.status == SUPPORTED and init_format in s.init_formats},
                )
                self.assertEqual({c.state for c in offer.capabilities}, {SUPPORTED})

    def test_nothing_unsupported_is_declared(self):
        # An unported or excluded capability never comes into a family's
        # list by itself: it needs a supported setting first.
        unported = dataclasses.replace(registry.SETTINGS["usb_gadget"], status=UNPORTED, port="")
        with mock.patch.dict(registry.SETTINGS, {"usb_gadget": unported}), \
                mock.patch.dict(registry.OS_CAPABILITIES,
                                {"usb_otg": dataclasses.replace(registry.OS_CAPABILITIES["usb_otg"], status=UNPORTED)}):
            self.assertNotIn("usb_otg", registry.family_capabilities("cloudinit-rpi"))
        for init_format in registry.PI_FORGE_FORMATS:
            self.assertFalse({"secure_boot", "rpi_connect"} & set(registry.family_capabilities(init_format)))


class ImagerCustomizationTest(unittest.TestCase):
    """imager_customization: the port's settings as Imager's keys. The
    reference test (test_imager_reference.py, and imager_reference.py in CI)
    checks the values against Imager's generator; these check the keys."""

    KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA made-up"

    def test_nothing_set_gives_no_key(self):
        self.assertEqual(registry.imager_customization(imager_cloudinit.Settings()), {})

    def test_every_field_set(self):
        settings = imager_cloudinit.Settings(
            hostname="pi", timezone="Europe/Berlin", keyboard="de", user="alice", password_hash="$5$made-up",
            passwordless_sudo=True, ssh_enabled=True, ssh_keys=(self.KEY, self.KEY + "2"),
            ssh_password_authentication=True, wifi_ssid="net", wifi_password="passphrase", wifi_country="DE",
            wifi_hidden=True, wifi_wpa3_only=True, i2c=True, spi=True, onewire=True, serial="hardware",
            usb_gadget=True, user_required=True)
        self.assertEqual(registry.imager_customization(settings), {
            "hostname": "pi", "timezone": "Europe/Berlin", "keyboard": "de", "recommendedWifiCountry": "DE",
            "sshUserName": "alice", "sshUserPassword": "$5$made-up", "passwordlessSudo": True,
            "sshEnabled": True, "sshPasswordAuth": True, "sshAuthorizedKeys": f"{self.KEY}\n{self.KEY}2",
            "wifiConfigured": True, "wifiSSID": "net", "wifiMode": "wpa3", "wifiPassword": "passphrase",
            "wifiHidden": True, "enableI2C": True, "enableSPI": True, "enable1Wire": True,
            "enableSerial": "Hardware", "enableUsbGadget": True,
        })

    def test_ssh_with_keys_only(self):
        imager = registry.imager_customization(imager_cloudinit.Settings(user="u", ssh_enabled=True,
                                                                         ssh_keys=(self.KEY,)))
        self.assertEqual(imager, {"sshUserName": "u", "sshEnabled": True, "sshPasswordAuth": False,
                                  "sshAuthorizedKeys": self.KEY})

    def test_ssh_off_gives_no_ssh_key(self):
        imager = registry.imager_customization(imager_cloudinit.Settings(user="u", password_hash="$5$made-up"))
        self.assertFalse({"sshEnabled", "sshPasswordAuth", "sshAuthorizedKeys"} & set(imager))

    def test_an_open_network(self):
        imager = registry.imager_customization(imager_cloudinit.Settings(wifi_ssid="net", wifi_open=True))
        self.assertEqual(imager, {"wifiConfigured": True, "wifiSSID": "net", "wifiMode": "open"})

    def test_the_serial_modes(self):
        for mode, imager in (("default", "Default"), ("console_and_hardware", "Console & Hardware"),
                             ("hardware", "Hardware"), ("console", "Console")):
            with self.subTest(mode=mode):
                self.assertEqual(registry.imager_customization(imager_cloudinit.Settings(serial=mode)),
                                 {"enableSerial": imager})
        self.assertEqual(registry.imager_customization(imager_cloudinit.Settings(serial="disabled")), {})

    def test_a_passphrase_or_country_without_a_network_is_no_network(self):
        imager = registry.imager_customization(imager_cloudinit.Settings(wifi_password="passphrase", wifi_country="DE"))
        self.assertEqual(imager, {"recommendedWifiCountry": "DE"})

    def test_the_password_goes_only_as_its_hash(self):
        imager = registry.imager_customization(imager_cloudinit.Settings(user="alice", password_hash="$5$made-up"))
        self.assertNotIn("sshUserPasswordPlain", imager)
        self.assertEqual(imager["sshUserPassword"], "$5$made-up")

    def test_every_key_is_a_settings_key_of_the_registry(self):
        settings = imager_cloudinit.Settings(**{name: value for _, with_it in SAMPLES.values()
                                                for name, value in with_it.items()})
        keys = {key for setting in registry.SETTINGS.values() for key in setting.imager_keys}
        imager = registry.imager_customization(settings)
        self.assertLessEqual(set(imager), keys)
        self.assertFalse(set(imager) & set(registry.UNUSED_KEYS))

    def test_each_supported_setting_is_given_as_one_of_its_keys(self):
        for name, (without, with_it) in SAMPLES.items():
            if name in CHECKS:
                # A check of the wizard's, with no key of its own.
                self.assertEqual(registry.SETTINGS[name].imager_keys, ())
                continue
            with self.subTest(setting=name):
                before = registry.imager_customization(imager_cloudinit.Settings(**without))
                after = registry.imager_customization(imager_cloudinit.Settings(**with_it))
                changed = {key for key in {*before, *after} if before.get(key) != after.get(key)}
                self.assertTrue(changed & set(registry.SETTINGS[name].imager_keys), changed)


class PasswordHashingTest(unittest.TestCase):
    """password_hashing: Imager's cryptPassword, which the reference test
    checks against Imager's own hashes."""

    def test_yescrypt_from_2023_on(self):
        for release_date in ("2023-01-01", "2025-11-24", "9999-12-31"):
            with self.subTest(release_date=release_date):
                self.assertEqual(registry.password_hashing(release_date), registry.YESCRYPT)

    def test_sha256_crypt_before_and_without_a_valid_date(self):
        for release_date in ("2022-12-31", "2013-07-26", "", "nightly", "2023-02-30", "2023-1-1", "2023-01-01 ",
                             "20230101", "2023-W01-1"):
            with self.subTest(release_date=release_date):
                self.assertEqual(registry.password_hashing(release_date), registry.SHA256_CRYPT)

    def test_the_schemes(self):
        self.assertEqual(registry.YESCRYPT, registry.PasswordHashing("yescrypt", "$y$jB5$", 16))
        self.assertEqual(registry.SHA256_CRYPT, registry.PasswordHashing("sha256crypt", "$5$", 10))
        self.assertEqual(len(registry.SALT_ALPHABET), 64)
        self.assertEqual(len(set(registry.SALT_ALPHABET)), 64)

    def test_it_refuses_what_is_not_a_date_string(self):
        with self.assertRaises(TypeError):
            registry.password_hashing(None)

    def test_line_terminators_are_not_hashed(self):
        self.assertEqual(registry.password_to_hash("made\r\nup\n\r"), "madeup")
        self.assertEqual(registry.password_to_hash(" made up\t"), " made up\t")


if __name__ == "__main__":
    unittest.main()
