"""imager_cloudinit: the files Raspberry Pi Imager writes, outside the golden
files of test_netinstall_devices.py."""
import unittest

import imager_cloudinit as ic

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA test"
HEADER = "#cloud-config\nmanage_resolv_conf: false\n\n"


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
            with self.subTest(init_format=init_format), self.assertRaises(ValueError):
                ic.user_data(ic.Settings(hostname="pi"), init_format)

    def test_both_formats_write_the_same_files(self):
        settings = ic.Settings(hostname="pi", user="pi-forge", ssh_keys=(KEY,), passwordless_sudo=True,
                               wifi_ssid="n", wifi_password="passphrase", wifi_country="de")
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

    def test_password_without_ssh(self):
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
        text = ic.user_data(ic.Settings(user="u", ssh_keys=(KEY, f" {KEY}2 ")), ic.RASPBERRY_PI_OS)
        self.assertIn(f'  lock_passwd: true\n  ssh_authorized_keys:\n    - "{KEY}"\n    - "{KEY}2"\n'
                      "  sudo: null\nssh_pwauth: false\nruncmd:\n  - [ systemctl, enable, --now, ssh ]\n", text)

    def test_passwordless_sudo_quotes_the_user_for_the_shell_and_the_document(self):
        text = ic.user_data(ic.Settings(user="o'b", ssh_keys=(KEY,), passwordless_sudo=True), ic.NIXOS)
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
        self.assertEqual(ic.network_config(ic.Settings(wifi_country="DE")), "")

    def test_keys_need_a_user_and_one_line_each(self):
        for settings in (ic.Settings(ssh_keys=(KEY,)), ic.Settings(user="u", ssh_keys=("",)),
                         ic.Settings(user="u", ssh_keys=(f"{KEY}\n{KEY}",))):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                ic.user_data(settings, ic.NIXOS)


class NetworkConfig(unittest.TestCase):
    def test_passphrase_drops_line_terminators(self):
        text = ic.network_config(ic.Settings(wifi_ssid="n", wifi_password="pass\r\nphrase"))
        self.assertIn('        "n":\n          password: "passphrase"\n      optional: true\n', text)
        self.assertNotIn("regulatory-domain", text)

    def test_open_network(self):
        text = ic.network_config(ic.Settings(wifi_ssid="n", wifi_country=" nl "))
        self.assertIn('      regulatory-domain: "NL"\n', text)
        self.assertIn("          auth:\n            key-management: none\n", text)


if __name__ == "__main__":
    unittest.main()
