"""pi-forge-imager (os/nixos/files/pi_forge_imager.py) with user-data that
shared/imager_cloudinit.py renders, as Imager writes it for NixOS."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from test_tools import FILES, load

SHARED = Path(__file__).resolve().parents[3] / "shared"
spec = importlib.util.spec_from_file_location("imager_cloudinit", SHARED / "imager_cloudinit.py")
imager_cloudinit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imager_cloudinit)
Settings = imager_cloudinit.Settings

imager = load("pi_forge_imager")

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMadeUpKeyForTestsOnlyNotARealKeyAtAll imager-test"
HASH = "$y$j9T$made.up.salt$made.up.hash.not.a.real.one"
USER = dict(user="imager-test", password_hash=HASH, user_required=True)
KEYS_ONLY = Settings(**USER, hostname="pi", ssh_enabled=True, ssh_keys=(KEY,))
PASSWORD = Settings(**USER, ssh_enabled=True, ssh_password_authentication=True)
BOTH = Settings(**USER, ssh_enabled=True, ssh_keys=(KEY,), ssh_password_authentication=True)
OFF = Settings(**USER, timezone="Europe/Berlin", keyboard="de")
# An excerpt of systemd's kbd-model-map.
MODEL_MAP = """\
# Originally generated from system-config-keyboard's model list.
# consolelayout\t\txlayout\txmodel\t\txvariant\txoptions
us\t\t\tus\tpc105\t\t-\t\tterminate:ctrl_alt_bksp
uk\t\t\tgb\tpc105\t\t-\t\tterminate:ctrl_alt_bksp
de\t\t\tde\tpc105\t\t-\t\tterminate:ctrl_alt_bksp
de-latin1-nodeadkeys\tde\tpc105\t\tnodeadkeys\tterminate:ctrl_alt_bksp
cz-qwertz\t\tcz\tpc105\t\t-\t\tterminate:ctrl_alt_bksp
"""


def cloud_config(settings):
    return yaml.safe_load(imager_cloudinit.user_data(settings, imager_cloudinit.NIXOS))


class SshTest(unittest.TestCase):
    def test_imager_ssh_with_keys_is_on_and_key_only(self):
        config = cloud_config(KEYS_ONLY)
        self.assertTrue(imager.ssh_enabled(config))
        self.assertFalse(imager.password_login(config))
        self.assertEqual(imager.sshd_drop_in(config), "PasswordAuthentication no\n")

    def test_imager_password_login_turns_passwords_on(self):
        for settings in (PASSWORD, BOTH):
            config = cloud_config(settings)
            self.assertTrue(imager.ssh_enabled(config))
            self.assertTrue(imager.password_login(config))
            self.assertEqual(imager.sshd_drop_in(config), "PasswordAuthentication yes\n")

    def test_imager_without_ssh_is_off(self):
        config = cloud_config(OFF)
        self.assertNotIn("runcmd", config)
        self.assertFalse(imager.ssh_enabled(config))
        self.assertFalse(imager.password_login(config))
        self.assertFalse(imager.ssh_enabled({}))

    def test_the_runcmd_alone_or_keys_alone_turn_ssh_on(self):
        for command in (["systemctl", "enable", "--now", "ssh"], "systemctl enable --now ssh",
                        "systemctl enable --now sshd.service"):
            self.assertTrue(imager.ssh_enabled({"runcmd": [["rfkill", "unblock", "wifi"], command]}), command)
        for config in ({"ssh_authorized_keys": [KEY]}, {"user": {"name": "u", "ssh_authorized_keys": [KEY]}},
                       {"users": ["default", {"name": "u", "ssh_authorized_keys": KEY}]}):
            self.assertTrue(imager.ssh_enabled(config), config)

    def test_other_commands_and_empty_keys_leave_ssh_off(self):
        for config in ({"runcmd": [["systemctl", "enable", "ssh"]]}, {"runcmd": ["systemctl enable --now ssh; true"]},
                       {"runcmd": ["systemctl enable --now avahi-daemon"]}, {"runcmd": "systemctl enable --now ssh"},
                       {"runcmd": ["unbalanced 'quote"]}, {"user": {"name": "u", "ssh_authorized_keys": []}},
                       {"user": "u", "ssh_authorized_keys": [""]}, {"ssh_pwauth": True}):
            self.assertFalse(imager.ssh_enabled(config), config)

    def test_password_login_needs_ssh_on_and_a_true_ssh_pwauth(self):
        on = {"runcmd": ["systemctl enable --now ssh"]}
        for value in (True, "true", "Yes", "on", "1"):
            self.assertTrue(imager.password_login({**on, "ssh_pwauth": value}), value)
        for value in (False, None, "no", "unchanged", 1):
            self.assertFalse(imager.password_login({**on, "ssh_pwauth": value}), value)
        self.assertFalse(imager.password_login({"ssh_pwauth": True}))

    def test_apply_writes_the_flag_only_with_ssh_on(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            self.assertEqual(imager.apply_ssh(cloud_config(PASSWORD), runtime), (True, True))
            self.assertTrue((runtime / imager.FLAG).is_file())
            self.assertEqual((runtime / imager.DROP_IN).read_text(), "PasswordAuthentication yes\n")
            self.assertEqual(imager.apply_ssh(cloud_config(OFF), runtime), (False, False))
            self.assertFalse((runtime / imager.FLAG).exists())
            self.assertEqual((runtime / imager.DROP_IN).read_text(), "PasswordAuthentication no\n")


class LocaleTest(unittest.TestCase):
    def test_imager_time_zone_and_keyboard(self):
        config = cloud_config(OFF)
        self.assertEqual(imager.timezone(config), "Europe/Berlin")
        self.assertEqual(imager.keyboard(config), ("de", "pc105", "", ""))
        self.assertIsNone(imager.timezone(cloud_config(KEYS_ONLY)))
        self.assertIsNone(imager.keyboard(cloud_config(KEYS_ONLY)))

    def test_refuses_values_that_are_no_names(self):
        for value in ("../../etc/passwd", "--help", "Europe/Berlin\n", 5):
            with self.assertRaises(ValueError):
                imager.timezone({"timezone": value})
        for value in ({"layout": ""}, {"model": "pc105"}, "de", {"layout": "de;reboot"}, {"layout": "de", "model": 1}):
            with self.assertRaises(ValueError):
                imager.keyboard({"keyboard": value})

    def test_console_keymap_as_localed_converts_a_layout(self):
        available = {"us", "uk", "de", "de-latin1-nodeadkeys", "fr", "cz-qwertz"}
        self.assertEqual(imager.console_keymap("de", "", MODEL_MAP, available), "de")
        self.assertEqual(imager.console_keymap("gb", "", MODEL_MAP, available), "uk")
        self.assertEqual(imager.console_keymap("de", "nodeadkeys", MODEL_MAP, available), "de-latin1-nodeadkeys")
        # Not in the table, but kbd has a keymap of that name.
        self.assertEqual(imager.console_keymap("fr", "", MODEL_MAP, available), "fr")
        # In the table, but the keymap is missing; nothing matches at all.
        self.assertIsNone(imager.console_keymap("cz", "", MODEL_MAP, available - {"cz-qwertz"}))
        self.assertIsNone(imager.console_keymap("xx", "", MODEL_MAP, available))

    def test_keymaps_follow_the_symlinks_of_kbds_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory, "real", "i386", "qwertz")
            real.mkdir(parents=True)
            (real / "de.map.gz").write_bytes(b"")
            (real / "uk.map").write_text("")
            (real / "README").write_text("")
            Path(directory, "keymaps").symlink_to(Path(directory, "real"))
            self.assertEqual(imager.keymaps(Path(directory, "keymaps")), {"de", "uk"})

    def test_vconsole_keeps_other_lines_and_replaces_the_keyboard(self):
        existing = "KEYMAP=us\nFONT=ter-v16n\nXKBVARIANT=dvorak\n"
        self.assertEqual(imager.vconsole_text(existing, "de", "de", "pc105", "", ""),
                         "FONT=ter-v16n\nKEYMAP=de\nXKBLAYOUT=de\nXKBMODEL=pc105\n")
        self.assertEqual(imager.vconsole_text(existing, None, "xx", "pc105", "v", "o"),
                         "FONT=ter-v16n\nKEYMAP=us\nXKBLAYOUT=xx\nXKBMODEL=pc105\nXKBVARIANT=v\nXKBOPTIONS=o\n")


class MainTest(unittest.TestCase):
    """The program as the unit runs it, with stand-ins for timedatectl and systemctl."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.directory)])
        self.log = self.directory / "commands"
        for tool in ("timedatectl", "systemctl"):
            script = self.directory / tool
            script.write_text(f'#!/bin/sh\necho "{tool} $*" >> {self.log}\n')
            script.chmod(0o755)
        keymaps = self.directory / "keymaps" / "i386" / "qwertz"
        keymaps.mkdir(parents=True)
        (keymaps / "de.map.gz").write_bytes(b"")
        (self.directory / "kbd-model-map").write_text(MODEL_MAP)
        (self.directory / "vconsole.conf").write_text("KEYMAP=us\n")
        (self.directory / "instance-id").write_text("pi-forge\n")

    def run_tool(self, settings):
        if settings is not None:
            (self.directory / "cloud-config.txt").write_text(
                imager_cloudinit.user_data(settings, imager_cloudinit.NIXOS))
        d = self.directory
        return subprocess.run(
            [sys.executable, str(FILES / "pi_forge_imager.py"), "--cloud-config", d / "cloud-config.txt",
             "--instance-id", d / "instance-id", "--state", d / "state" / "imager-instance",
             "--runtime", d / "run", "--vconsole", d / "vconsole.conf", "--kbd-model-map", d / "kbd-model-map",
             "--keymaps", d / "keymaps", "--timedatectl", d / "timedatectl", "--systemctl", d / "systemctl"],
            capture_output=True, text=True)

    def commands(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_first_boot_applies_the_locale_once_and_ssh_on_every_boot(self):
        result = self.run_tool(OFF)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SSH off", result.stdout)
        self.assertFalse((self.directory / "run" / imager.FLAG).exists())
        self.assertEqual(self.commands(), ["timedatectl set-timezone Europe/Berlin",
                                           "systemctl restart systemd-vconsole-setup.service"])
        self.assertEqual((self.directory / "vconsole.conf").read_text(), "KEYMAP=de\nXKBLAYOUT=de\nXKBMODEL=pc105\n")
        self.assertEqual((self.directory / "state" / "imager-instance").read_text(), "pi-forge\n")

        # A later boot: the locale is kept as the device has it now.
        (self.directory / "vconsole.conf").write_text("KEYMAP=fr\n")
        result = self.run_tool(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 2)
        self.assertEqual((self.directory / "vconsole.conf").read_text(), "KEYMAP=fr\n")
        # A new instance applies it again.
        (self.directory / "instance-id").write_text("another\n")
        self.assertEqual(self.run_tool(None).returncode, 0)
        self.assertEqual(len(self.commands()), 4)

    def test_ssh_with_password_login_and_nothing_else(self):
        result = self.run_tool(PASSWORD)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SSH on, password login on", result.stdout)
        self.assertTrue((self.directory / "run" / imager.FLAG).is_file())
        self.assertEqual((self.directory / "run" / imager.DROP_IN).read_text(), "PasswordAuthentication yes\n")
        self.assertEqual(self.commands(), [])
        self.assertEqual((self.directory / "vconsole.conf").read_text(), "KEYMAP=us\n")
        self.assertNotIn(HASH, result.stdout + result.stderr)

    def test_without_a_cloud_config_ssh_is_off_and_nothing_is_recorded(self):
        result = self.run_tool(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SSH off", result.stdout)
        self.assertEqual((self.directory / "run" / imager.DROP_IN).read_text(), "PasswordAuthentication no\n")
        self.assertFalse((self.directory / "state").exists())

    def test_an_unreadable_cloud_config_turns_ssh_off_without_a_traceback(self):
        run = self.directory / "run"
        for name, data, reason in (
            ("not UTF-8", b"#cloud-config\ntimezone: Europe/Berlin\nuser: {name: \"\xff\xfe\"}\n", "is not UTF-8"),
            ("not YAML", b"#cloud-config\nruncmd: [systemctl enable --now ssh\n", "is not valid YAML"),
        ):
            with self.subTest(name):
                # A flag left from an earlier boot with SSH on.
                (run / imager.FLAG).parent.mkdir(parents=True, exist_ok=True)
                (run / imager.FLAG).write_text("")
                (self.directory / "cloud-config.txt").write_bytes(data)
                result = self.run_tool(None)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn(f"cloud-init's cloud-config {reason} and could not be read; SSH stays off",
                              result.stderr)
                self.assertIn("SSH off", result.stdout)
                self.assertFalse((run / imager.FLAG).exists())
                self.assertEqual((run / imager.DROP_IN).read_text(), "PasswordAuthentication no\n")
                # No value of the file is logged, and nothing else is applied.
                self.assertNotIn("Europe/Berlin", result.stdout + result.stderr)
                self.assertNotIn("0xff", result.stdout + result.stderr)
                self.assertEqual(self.commands(), [])
                self.assertFalse((self.directory / "state").exists())

    def test_a_failing_step_is_reported_and_the_other_still_applied(self):
        (self.directory / "timedatectl").write_text("#!/bin/sh\nexit 1\n")
        result = self.run_tool(OFF)
        self.assertEqual(result.returncode, 1)
        self.assertIn("the time zone could not be applied", result.stderr)
        self.assertIn("KEYMAP=de", (self.directory / "vconsole.conf").read_text())
        self.assertTrue((self.directory / "state" / "imager-instance").is_file())


if __name__ == "__main__":
    unittest.main()
