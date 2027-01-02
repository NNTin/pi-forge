"""imager_cloudinit: the files Raspberry Pi Imager writes, outside the golden
files of test_netinstall_devices.py and the reference test."""
import dataclasses
import re
import textwrap
import unittest

import imager_cloudinit as ic
import imager_settings as registry

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA test"
HEADER = "#cloud-config\nmanage_resolv_conf: false\n\n"
# Made-up values, each a marker that no error may hold.
HASH = "$y$jB5$madeupmadeupmadeupmade$0000000000000000000000000000000000000000000"
PASSPHRASE = "made-up-passphrase-marker"
HEX_KEY = "0123456789abcdef" * 4
USER = "made-up-user"
SSID = "Made-up SSID marker"


def ssh_user(**more):
    """A user with a password hash and SSH on with one key."""
    return ic.Settings(user=USER, password_hash=HASH, ssh_enabled=True, ssh_keys=(KEY,), **more)


def network(wifi_password=PASSPHRASE, **more):
    """A Wi-Fi network with a passphrase."""
    return ic.Settings(wifi_ssid=SSID, wifi_password=wifi_password, **more)


class YamlEscape(unittest.TestCase):
    def test_escapes_as_imager_does(self):
        cases = {
            "plain text": "plain text",
            'a "b" \\ c': 'a \\"b\\" \\\\ c',
            "\n\r\t\b\f\0": "\\n\\r\\t\\b\\f\\0",
            "\x01\x1f\x7f": "\\x01\\x1f\\x7f",
            # Beyond ASCII: written as it is, but for C1 controls, line
            # separators, the BOM and the non-characters.
            "Café 😀": "Café 😀",
            "\x85\x9f": "\\x85\\x9f",
            "\u2028\u2029\ufeff\ufffe\uffff": "\\u2028\\u2029\\ufeff\\ufffe\\uffff",
        }
        for value, escaped in cases.items():
            with self.subTest(value=value):
                self.assertEqual(ic.yaml_escape(value), escaped)

    def test_trims_as_qstring_trimmed_does(self):
        # Unicode separators and the ASCII white space go; the information
        # separators U+001C to U+001F, which str.strip takes, stay.
        self.assertEqual(ic.trimmed(" \t\n\v\f\r\x85\xa0\u2003\u2028\u2029\u3000pi\t "), "pi")
        self.assertEqual(ic.trimmed("\x1fpi\x1c"), "\x1fpi\x1c")
        self.assertEqual(ic.trimmed("\x1e \x1d"), "\x1e \x1d")
        self.assertEqual(ic.trimmed(" "), "")
        self.assertEqual(ic.trimmed("a b"), "a b")

    def test_shell_quote(self):
        self.assertEqual(ic.shell_quote("a b"), "'a b'")
        self.assertEqual(ic.shell_quote("o'brien"), "'o'\"'\"'brien'")


class UserData(unittest.TestCase):
    def test_nothing_set_writes_no_file(self):
        for init_format in ic.INIT_FORMATS:
            self.assertEqual(ic.files(ic.Settings(), init_format), {})

    def test_refuses_formats_that_are_not_cloud_init(self):
        for init_format in ("systemd", "rpi-preseed", "none", ""):
            with self.subTest(init_format=init_format), self.assertRaises(ValueError) as caught:
                ic.user_data(ic.Settings(hostname="pi"), init_format)
            self.assertNotIn(repr(init_format), str(caught.exception))

    def test_both_formats_write_the_same_files_without_the_rpi_section(self):
        settings = ssh_user(hostname="pi", passwordless_sudo=True, ssh_password_authentication=True,
                            wifi_ssid="n", wifi_password="passphrase", wifi_country="de", wifi_hidden=True,
                            wifi_wpa3_only=True, user_required=True)
        self.assertEqual(ic.files(settings, ic.RASPBERRY_PI_OS), ic.files(settings, ic.NIXOS))

    def test_hostname_only(self):
        self.assertEqual(ic.user_data(ic.Settings(hostname=" pi "), ic.NIXOS), HEADER + (
            'hostname: "pi"\n'
            "manage_etc_hosts: true\n"
            "packages:\n"
            "- avahi-daemon\n"
            "apt:\n"
            "  preserve_sources_list: true\n"
            "  conf: |\n"
            "    Acquire {\n"
            '      Check-Date "false";\n'
            "    };\n"
        ))

    def test_password_with_ssh_off(self):
        # SSH off with a user: the user: section, and nothing of SSH.
        text = ic.user_data(ic.Settings(user="pi-forge", password_hash="$y$j9T$x"), ic.NIXOS)
        self.assertEqual(text, HEADER + (
            "user:\n"
            '  name: "pi-forge"\n'
            "  shell: /bin/bash\n"
            "  lock_passwd: false\n"
            '  passwd: "$y$j9T$x"\n'
            "  sudo: null\n"
        ))

    def test_ssh_keys_lock_the_password_and_enable_ssh(self):
        text = ic.user_data(ic.Settings(user="u", ssh_enabled=True, ssh_keys=(KEY, f" {KEY}2 ")),
                            ic.RASPBERRY_PI_OS)
        self.assertIn(f'  lock_passwd: true\n  ssh_authorized_keys:\n    - "{KEY}"\n    - "{KEY}2"\n'
                      "  sudo: null\nssh_pwauth: false\nruncmd:\n  - [ systemctl, enable, --now, ssh ]\n", text)

    def test_ssh_password_login(self):
        text = ic.user_data(ic.Settings(user="u", password_hash="$5$x", ssh_enabled=True,
                                        ssh_password_authentication=True), ic.NIXOS)
        self.assertEqual(text, HEADER + (
            "user:\n"
            '  name: "u"\n'
            "  shell: /bin/bash\n"
            "  lock_passwd: false\n"
            '  passwd: "$5$x"\n'
            "  sudo: null\n"
            "ssh_pwauth: true\n"
            "runcmd:\n"
            "  - [ systemctl, enable, --now, ssh ]\n"
        ))

    def test_ssh_password_login_with_keys(self):
        text = ic.user_data(ssh_user(ssh_password_authentication=True), ic.NIXOS)
        self.assertIn(f'  lock_passwd: false\n  passwd: "{HASH}"\n  ssh_authorized_keys:\n    - "{KEY}"\n'
                      "  sudo: null\nssh_pwauth: true\nruncmd:\n", text)

    def test_passwordless_sudo_quotes_the_user_for_the_shell_and_the_document(self):
        text = ic.user_data(ic.Settings(user="o'b", ssh_enabled=True, ssh_keys=(KEY,), passwordless_sudo=True),
                            ic.NIXOS)
        self.assertIn("  sudo: ALL=(ALL) NOPASSWD:ALL\n", text)
        self.assertIn(
            '  - [ sh, -c, "echo \'o\'\\"\'\\"\'b ALL=(ALL) NOPASSWD:ALL\' >\'/etc/sudoers.d/010_o\'\\"\'\\"\'b-nopasswd\'" ]\n',
            text)

    def test_wifi_country_without_network_unblocks_wifi(self):
        text = ic.user_data(ic.Settings(wifi_country="DE"), ic.RASPBERRY_PI_OS)
        self.assertEqual(text, HEADER + (
            "runcmd:\n"
            "  - [ rfkill, unblock, wifi ]\n"
            '  - [ sh, -c, "for f in /var/lib/systemd/rfkill/*:wlan; do echo 0 > \\"$f\\"; done" ]\n'
        ))
        self.assertEqual(ic.network_config(ic.Settings(wifi_country="DE"), ic.RASPBERRY_PI_OS), "")

    def test_user_required_is_a_check_not_output(self):
        settings = ic.Settings(user="u", password_hash="$5$x")
        for init_format in ic.INIT_FORMATS:
            with self.subTest(init_format=init_format):
                self.assertEqual(ic.files(dataclasses.replace(settings, user_required=True), init_format),
                                 ic.files(settings, init_format))


class RpiSection(unittest.TestCase):
    """The rpi: section of cloudinit-rpi, which cc_raspberry_pi applies."""

    def rpi(self, **settings):
        text = ic.user_data(ic.Settings(**settings), ic.RASPBERRY_PI_OS)
        self.assertTrue(text.startswith(HEADER + "rpi:\n"), text)
        return text[len(HEADER):]

    def test_each_interface(self):
        for name in ("i2c", "spi", "onewire"):
            with self.subTest(interface=name):
                self.assertEqual(self.rpi(**{name: True}), f"rpi:\n  interfaces:\n    {name}: true\n")

    def test_the_usb_gadget(self):
        self.assertEqual(self.rpi(usb_gadget=True), "rpi:\n  enable_usb_gadget: true\n")

    def test_the_serial_modes(self):
        self.assertEqual(self.rpi(serial="default"), "rpi:\n  interfaces:\n    serial: true\n")
        for mode, console, hardware in (("console_and_hardware", "true", "true"), ("hardware", "false", "true"),
                                        ("console", "true", "false")):
            with self.subTest(mode=mode):
                self.assertEqual(self.rpi(serial=mode), "rpi:\n  interfaces:\n    serial:\n"
                                 f"      console: {console}\n      hardware: {hardware}\n")
        self.assertEqual(ic.user_data(ic.Settings(serial="disabled"), ic.RASPBERRY_PI_OS), "")

    def test_every_interface_at_once_in_imagers_order(self):
        self.assertEqual(self.rpi(usb_gadget=True, serial="hardware", onewire=True, spi=True, i2c=True), (
            "rpi:\n"
            "  enable_usb_gadget: true\n"
            "  interfaces:\n"
            "    i2c: true\n"
            "    spi: true\n"
            "    onewire: true\n"
            "    serial:\n"
            "      console: false\n"
            "      hardware: true\n"
        ))

    def test_it_comes_after_ssh_and_before_runcmd(self):
        text = ic.user_data(ssh_user(i2c=True), ic.RASPBERRY_PI_OS)
        self.assertIn("ssh_pwauth: false\nrpi:\n  interfaces:\n    i2c: true\nruncmd:\n", text)

    def test_the_modes_are_the_registrys(self):
        self.assertEqual(ic.SERIAL_MODES, tuple(choice.value for choice in registry.SERIAL_CHOICES))
        self.assertEqual(ic.RPI_SETTINGS, tuple(name for name, setting in registry.SETTINGS.items()
                                                if setting.gate.cc_rpi))


class NetworkConfig(unittest.TestCase):
    def test_passphrase_drops_line_terminators(self):
        text = ic.network_config(ic.Settings(wifi_ssid="n", wifi_password="pass\r\nphrase"), ic.NIXOS)
        self.assertIn('        "n":\n          password: "passphrase"\n      optional: true\n', text)
        self.assertNotIn("regulatory-domain", text)

    def test_open_network(self):
        text = ic.network_config(ic.Settings(wifi_ssid="n", wifi_open=True, wifi_country=" nl "), ic.NIXOS)
        self.assertIn('      regulatory-domain: "NL"\n', text)
        self.assertIn('        "n":\n          auth:\n            key-management: none\n      optional: true\n', text)

    def test_hidden(self):
        text = ic.network_config(network(wifi_hidden=True), ic.NIXOS)
        self.assertIn(f'        "{SSID}":\n          hidden: true\n          password: "{PASSPHRASE}"\n', text)

    def test_wpa3_only(self):
        text = ic.network_config(network(wifi_wpa3_only=True, wifi_password="pass\nphrase"), ic.NIXOS)
        self.assertIn(f'        "{SSID}":\n          auth:\n            key-management: sae\n'
                      '            password: "passphrase"\n      optional: true\n', text)

    def test_hidden_and_wpa3_only(self):
        text = ic.network_config(network(wifi_hidden=True, wifi_wpa3_only=True), ic.NIXOS)
        self.assertIn(f'        "{SSID}":\n          hidden: true\n          auth:\n            key-management: sae\n'
                      f'            password: "{PASSPHRASE}"\n', text)

    def test_a_hex_key_without_wpa3(self):
        text = ic.network_config(ic.Settings(wifi_ssid="n", wifi_password=HEX_KEY), ic.NIXOS)
        self.assertIn(f'          password: "{HEX_KEY}"\n', text)


class CmdlineAppend(unittest.TestCase):
    """What Imager appends to cmdline.txt: the Wi-Fi country as the kernel's
    regulatory domain."""

    def test_a_country_code_as_given(self):
        for settings in (ic.Settings(wifi_country=" de "), network(wifi_country="de")):
            for init_format in ic.INIT_FORMATS:
                with self.subTest(settings=settings, init_format=init_format):
                    # sanitisedCountryCode trims it and keeps its case.
                    self.assertEqual(ic.cmdline_append(settings, init_format), " cfg80211.ieee80211_regdom=de")

    def test_no_country_or_no_country_code(self):
        for country in ("", "   ", "DEU", "D", "D1", "ßﬁ", "d e", "de init=/bin/sh"):
            with self.subTest(country=country):
                self.assertEqual(ic.cmdline_append(network(wifi_country=country), ic.NIXOS), "")

    def test_it_refuses_what_the_files_refuse(self):
        with self.assertRaises(ValueError):
            ic.cmdline_append(ic.Settings(wifi_country="DE", i2c=True), ic.NIXOS)


class Refusals(unittest.TestCase):
    """Settings that Imager would write otherwise, or drop: refused, with an
    error that names the setting and holds no value."""

    MARKERS = (USER, HASH, PASSPHRASE, HEX_KEY, SSID, KEY)

    def assertRefused(self, settings, init_format, *names):
        with self.assertRaises(ValueError) as caught:
            ic.files(settings, init_format)
        message = str(caught.exception)
        for name in names:
            self.assertIn(name, message)
        for marker in self.MARKERS:
            self.assertNotIn(marker, message)
        self.assertEqual(ic.problems(settings, init_format), message.split("; "))
        return message

    def test_the_rpi_section_on_cloudinit(self):
        for name, value in (("i2c", True), ("spi", True), ("onewire", True), ("usb_gadget", True),
                            ("serial", "default"), ("serial", "console")):
            with self.subTest(setting=name, value=value):
                settings = ssh_user(**{name: value})
                message = self.assertRefused(settings, ic.NIXOS, name, "cloudinit-rpi")
                self.assertNotIn(str(value), message.replace(name, ""))
                self.assertTrue(ic.files(settings, ic.RASPBERRY_PI_OS))

    def test_every_rpi_setting_is_named(self):
        settings = ic.Settings(i2c=True, spi=True, onewire=True, serial="hardware", usb_gadget=True)
        self.assertEqual(len(ic.problems(settings, ic.NIXOS)), 5)

    def test_an_unknown_serial_mode(self):
        message = self.assertRefused(ic.Settings(serial="made-up-mode"), ic.RASPBERRY_PI_OS, "serial")
        self.assertNotIn("made-up-mode", message)

    def test_wpa3_with_a_64_hex_key(self):
        self.assertRefused(network(wifi_wpa3_only=True, wifi_password=HEX_KEY), ic.RASPBERRY_PI_OS,
                           "wifi_wpa3_only", "64-hex")
        # A 64-hex key is a passphrase once it isn't all hex digits.
        self.assertTrue(ic.files(network(wifi_wpa3_only=True, wifi_password=HEX_KEY[:-1] + "g"), ic.NIXOS))

    def test_wpa3_without_a_passphrase(self):
        self.assertRefused(ic.Settings(wifi_ssid=SSID, wifi_open=True, wifi_wpa3_only=True), ic.NIXOS,
                           "wifi_wpa3_only", "wifi_password")

    def test_user_required_without_a_password_hash_or_a_user(self):
        for settings in (ic.Settings(user=USER, user_required=True),
                         ic.Settings(password_hash=HASH, user_required=True),
                         ic.Settings(user="  ", password_hash=HASH, user_required=True),
                         ic.Settings(user_required=True),
                         ic.Settings(user=USER, ssh_enabled=True, ssh_keys=(KEY,), user_required=True)):
            for init_format in ic.INIT_FORMATS:
                with self.subTest(settings=settings, init_format=init_format):
                    self.assertRefused(settings, init_format, "user_required", "password_hash")
        self.assertTrue(ic.files(ic.Settings(user=USER, password_hash=HASH, user_required=True), ic.NIXOS))

    def test_ssh(self):
        cases = (
            # Keys with SSH off: Imager would drop them.
            (ic.Settings(user=USER, ssh_keys=(KEY,)), ("ssh_keys", "ssh_enabled")),
            # Password login with SSH off.
            (ic.Settings(user=USER, password_hash=HASH, ssh_password_authentication=True),
             ("ssh_password_authentication", "ssh_enabled")),
            # SSH on with no way to log in.
            (ic.Settings(user=USER, password_hash=HASH, ssh_enabled=True),
             ("ssh_enabled", "ssh_keys", "ssh_password_authentication")),
            # Imager would name whoever runs it.
            (ic.Settings(ssh_enabled=True, ssh_keys=(KEY,)), ("ssh_enabled", "user")),
            # Password login without a password.
            (ic.Settings(user=USER, ssh_enabled=True, ssh_password_authentication=True),
             ("ssh_password_authentication", "password_hash")),
            (ic.Settings(user=USER, ssh_enabled=True, ssh_keys=("",)), ("ssh_keys",)),
            (ic.Settings(user=USER, ssh_enabled=True, ssh_keys=(f"{KEY}\n{KEY}",)), ("ssh_keys",)),
        )
        for settings, names in cases:
            for init_format in ic.INIT_FORMATS:
                with self.subTest(settings=settings, init_format=init_format):
                    self.assertRefused(settings, init_format, *names)

    def test_wifi(self):
        cases = (
            # Open or with a passphrase: never both, never neither.
            (network(wifi_open=True), ("wifi_open", "wifi_password")),
            (ic.Settings(wifi_ssid=SSID), ("wifi_ssid", "wifi_password", "wifi_open")),
            (ic.Settings(wifi_ssid=SSID, wifi_password="\r\n"), ("wifi_ssid", "wifi_password")),
            # A Wi-Fi setting without a network.
            (ic.Settings(wifi_hidden=True), ("wifi_hidden", "wifi_ssid")),
            (ic.Settings(wifi_wpa3_only=True, wifi_password=PASSPHRASE), ("wifi_wpa3_only", "wifi_ssid")),
            (ic.Settings(wifi_open=True), ("wifi_open", "wifi_ssid")),
        )
        for settings, names in cases:
            for init_format in ic.INIT_FORMATS:
                with self.subTest(settings=settings, init_format=init_format):
                    self.assertRefused(settings, init_format, *names)

    def test_each_part_refuses_alone(self):
        settings = ic.Settings(wifi_ssid=SSID)
        with self.assertRaises(ValueError):
            ic.user_data(settings, ic.NIXOS)
        with self.assertRaises(ValueError):
            ic.network_config(settings, ic.NIXOS)

    def test_an_open_network_of_line_terminators(self):
        # Imager strips them: no passphrase is left, so the network is open.
        text = ic.network_config(ic.Settings(wifi_ssid=SSID, wifi_open=True, wifi_password="\r\n"), ic.NIXOS)
        self.assertIn("key-management: none", text)


class Header(unittest.TestCase):
    """The header lists what the registry says is ported, and the one
    exclusion of these files, with its reason."""

    @classmethod
    def setUpClass(cls):
        cls.doc = ic.__doc__

    def block(self, lead):
        start = self.doc.index(lead) + len(lead)
        return self.doc[start:self.doc.index("\n\n", start + 2)].strip("\n")

    def test_it_lists_every_supported_setting_by_its_port(self):
        listed = self.block("as the field\nof Settings that the registry names:\n")
        expected = "\n".join(f"  - {setting.label}: {setting.port}" for setting in registry.SETTINGS.values()
                             if setting.status == registry.SUPPORTED)
        self.assertEqual(listed, expected)

    def test_it_names_rpi_connect_with_its_reason(self):
        excluded = self.block("one setting is excluded, for the owner's\nreason (pi-forge#109):\n")
        setting = registry.SETTINGS["rpi_connect"]
        self.assertEqual(" ".join(excluded.split()), f"- {setting.label} (rpi_connect): {setting.reason}")
        # The rest of the exclusions write nothing of cloud-init.
        self.assertEqual({name for name, s in registry.SETTINGS.items() if s.status == registry.EXCLUDED},
                         {"rpi_connect", "secure_boot"})
        self.assertIn("Secure boot signing, the registry's other exclusion, is no part of these\nfiles", self.doc)

    def test_the_meta_data_note_stays(self):
        self.assertIn("a meta-data with a new instance-id, and `ds=nocloud;i=ID` on\n    cmdline.txt", self.doc)
        self.assertIn("cfg80211.ieee80211_regdom=CC", self.doc)

    def test_every_port_is_a_settings_field(self):
        fields = [field.name for field in dataclasses.fields(ic.Settings)]
        listed = re.findall(r"^  - [^:\n]+: (\w+)$", self.doc, re.MULTILINE)
        self.assertEqual(sorted(listed), sorted(fields))

    def test_it_is_wrapped(self):
        for line in textwrap.dedent(self.doc).splitlines():
            self.assertLessEqual(len(line), 79, line)


if __name__ == "__main__":
    unittest.main()
