"""shared/imager_reference.py: the case matrix and the checks of the
reference test. The comparison with Imager's compiled generator itself runs
in CI (images.yml, "Compare imager_cloudinit with Imager's generator"), with
the harness of shared/imager-oracle/."""
import dataclasses
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

import imager_cloudinit
import imager_reference as ir
import imager_settings
import libxcrypt
import workflow_steps

SETTINGS_FIELDS = {field.name for field in dataclasses.fields(imager_cloudinit.Settings)}
# What a setting needs beside its own field to be written, or accepted, at
# all: each of these sets is allowed with it.
PREREQUISITES = {
    "password_hash": {"user"},
    "ssh_enabled": {"user", "ssh_keys"},
    "ssh_keys": {"user", "ssh_enabled"},
    "ssh_password_authentication": {"user", "password_hash", "ssh_enabled"},
    "wifi_ssid": {"wifi_open"},
    "wifi_password": {"wifi_ssid"},
    "wifi_open": {"wifi_ssid"},
    "wifi_hidden": {"wifi_ssid", "wifi_password"},
    "wifi_wpa3_only": {"wifi_ssid", "wifi_password"},
    "user_required": {"user", "password_hash"},
}
# The combinations pi-forge#112 names, as the fields they give at least.
COMBINATIONS = {
    "SSH password login with keys": {"user", "password_hash", "ssh_enabled", "ssh_password_authentication",
                                     "ssh_keys"},
    "SSH off with a user": {"user", "password_hash"},
    "hidden with WPA3": {"wifi_ssid", "wifi_password", "wifi_hidden", "wifi_wpa3_only"},
    "every interface at once": {"i2c", "spi", "onewire", "serial", "usb_gadget"},
}


def given(settings):
    """The fields a case gives: those that are not the default."""
    defaults = imager_cloudinit.Settings()
    return {name for name in SETTINGS_FIELDS if getattr(settings, name) != getattr(defaults, name)}


def sets_rpi(settings):
    return bool(given(settings) & set(imager_cloudinit.RPI_SETTINGS))


class CasesFileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases, cls.hashes = ir.load_cases()
        cls.settings = [entry.settings for entry in cls.cases.values()]

    def test_every_supported_setting_alone(self):
        alone = [given(settings) for settings in self.settings]
        for setting in imager_settings.SETTINGS.values():
            if setting.status != imager_settings.SUPPORTED:
                continue
            with self.subTest(setting=setting.name):
                allowed = {setting.port} | PREREQUISITES.get(setting.port, set())
                self.assertTrue(any(setting.port in fields and fields <= allowed for fields in alone))

    def test_every_serial_mode_alone(self):
        modes = {settings.serial for settings in self.settings if given(settings) <= {"serial"}}
        self.assertEqual(modes, set(imager_cloudinit.SERIAL_MODES))

    def test_the_combinations_of_pi_forge_112(self):
        for what, fields in COMBINATIONS.items():
            with self.subTest(combination=what):
                matching = [settings for settings in self.settings if fields <= given(settings)]
                if what == "SSH off with a user":
                    matching = [settings for settings in matching if not settings.ssh_enabled]
                self.assertTrue(matching)

    def test_the_combinations_of_the_golden_files(self):
        combinations = {frozenset(given(settings)) for settings in self.settings}
        for case in ir.golden_cases():
            with self.subTest(device=case.name):
                self.assertIn(frozenset(given(case.settings)), combinations)

    def test_the_escaping_edge_cases(self):
        values = [value for settings in self.settings for name in SETTINGS_FIELDS
                  for value in ((getattr(settings, name),) if name != "ssh_keys" else settings.ssh_keys)
                  if isinstance(value, str)]
        ssids = [settings.wifi_ssid for settings in self.settings]
        checks = {
            "quotes and backslashes": any('"' in value and "\\" in value for value in values),
            "a non-ASCII SSID": any(any(ord(char) > 0x7F for char in ssid) for ssid in ssids),
            "ASCII controls in an SSID": any(any(ord(char) < 0x20 or char == "\x7f" for char in ssid)
                                             for ssid in ssids),
            "C1 controls and line separators in an SSID": any("\x85" in ssid and "\u2028" in ssid for ssid in ssids),
            "controls in the other fields": any(any(ord(char) < 0x20 for char in settings.hostname)
                                                for settings in self.settings),
            "a user name the shell must quote": any(
                "'" in settings.user and settings.passwordless_sudo for settings in self.settings),
            "shell metacharacters in the user name": any(
                all(char in settings.user for char in "$`;|&") for settings in self.settings),
            "leading and trailing white space": any(settings.hostname != settings.hostname.strip()
                                                    for settings in self.settings),
            "a WPA3 passphrase with line terminators": any(
                settings.wifi_wpa3_only and "\r\n" in settings.wifi_password for settings in self.settings),
        }
        for what, covered in checks.items():
            with self.subTest(what=what):
                self.assertTrue(covered)

    def test_the_rpi_cases_run_for_cloudinit_rpi_and_the_rest_for_both(self):
        cases = ir.matrix(self.cases)
        self.assertEqual(len(cases), sum(len(entry.init_formats) for entry in self.cases.values()))
        for name, entry in self.cases.items():
            with self.subTest(case=name):
                formats = {case.init_format for case in cases if case.name.split(".")[0] == name}
                if entry.golden:
                    self.assertEqual(len(formats), 1)
                elif sets_rpi(entry.settings):
                    self.assertEqual(formats, {imager_cloudinit.RASPBERRY_PI_OS})
                else:
                    self.assertEqual(formats, set(imager_cloudinit.INIT_FORMATS))
                if sets_rpi(entry.settings):
                    # Imager drops the rpi: section for cloudinit; the port
                    # refuses it.
                    with self.assertRaises(ValueError):
                        imager_cloudinit.files(entry.settings, imager_cloudinit.NIXOS)

    def test_the_port_writes_every_case(self):
        # A case the port refuses would test nothing.
        for case in ir.matrix(self.cases) + ir.golden_cases():
            with self.subTest(case=case.name):
                ir.port_files(case)

    def test_the_cases_append_the_country_to_cmdline_txt(self):
        appended = {ir.port_files(case).get(ir.CMDLINE_APPEND) for case in ir.matrix(self.cases)}
        self.assertIn(b" cfg80211.ieee80211_regdom=DE", appended)
        self.assertIn(b" cfg80211.ieee80211_regdom=gb", appended)
        # A country that is no country code, and no country.
        self.assertIn(None, appended)
        self.assertTrue(any(settings.wifi_country and not imager_cloudinit.sanitised_country_code(
            settings.wifi_country) for settings in self.settings))

    def test_the_hashes_cover_both_algorithms_and_the_cut_off(self):
        picked = {item.release_date: imager_settings.password_hashing(item.release_date) for item in self.hashes}
        self.assertEqual(picked["2023-01-01"], imager_settings.YESCRYPT)
        self.assertEqual(picked["2022-12-31"], imager_settings.SHA256_CRYPT)
        self.assertEqual(picked[""], imager_settings.SHA256_CRYPT)
        for scheme in (imager_settings.YESCRYPT, imager_settings.SHA256_CRYPT):
            passwords = [item.password for item in self.hashes
                         if imager_settings.password_hashing(item.release_date) == scheme]
            self.assertTrue(any("\r\n" in password for password in passwords), scheme.algorithm)
            self.assertTrue(any(any(ord(char) > 0x7F for char in password) for password in passwords),
                            scheme.algorithm)

    def test_the_golden_cases_are_every_device_of_the_fixture(self):
        cases = ir.golden_cases()
        self.assertEqual({case.golden.name for case in cases},
                         {path.name for path in (ir.FIXTURE / "expected").iterdir()})
        self.assertEqual({case.init_format for case in cases}, set(imager_cloudinit.INIT_FORMATS))


class GoldenCasesTest(unittest.TestCase):
    """The golden files of the cases file: a Raspberry Pi OS device with
    every interface, and a NixOS device with SSH password login."""

    @classmethod
    def setUpClass(cls):
        cases, _ = ir.load_cases()
        cls.golden = {case.name: case for case in ir.matrix(cases) if case.golden is not None}

    def test_each_golden_case_has_its_golden_files(self):
        self.assertEqual({case.golden.name for case in self.golden.values()},
                         {path.name for path in (ir.GOLDEN / "expected").iterdir()})

    def test_the_port_writes_the_golden_files(self):
        for name, case in self.golden.items():
            with self.subTest(case=name):
                self.assertEqual(ir.cloud_init_files(ir.port_files(case)),
                                 ir._read_files(case.golden, ir.CLOUD_INIT_FILES))

    def test_the_cases_the_issue_names(self):
        raspios = self.golden["raspios-every-interface.cloudinit-rpi"].settings
        self.assertTrue(raspios.i2c and raspios.spi and raspios.onewire and raspios.usb_gadget)
        self.assertNotEqual(raspios.serial, "disabled")
        nixos = self.golden["nixos-ssh-password-login.cloudinit"]
        self.assertEqual(nixos.init_format, imager_cloudinit.NIXOS)
        self.assertTrue(nixos.settings.ssh_enabled and nixos.settings.ssh_password_authentication)


class LoadCasesTest(unittest.TestCase):
    def load(self, document):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cases.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            return ir.load_cases(path)

    def test_a_valid_file(self):
        cases, hashes = self.load({"cases": [
            {"name": "a", "settings": {"ssh_keys": ["k"], "user": "u", "ssh_enabled": True, "serial": "default"}},
            {"name": "b", "init_formats": ["cloudinit", "cloudinit-rpi"], "settings": {}},
            {"name": "c", "init_formats": ["cloudinit-rpi"], "golden": True, "settings": {"i2c": True}},
        ], "hashes": [{"name": "h", "password": "p", "release_date": ""}]})
        self.assertEqual(cases, {
            "a": ir.Entry(imager_cloudinit.Settings(user="u", ssh_keys=("k",), ssh_enabled=True, serial="default")),
            "b": ir.Entry(imager_cloudinit.Settings(), imager_cloudinit.INIT_FORMATS),
            "c": ir.Entry(imager_cloudinit.Settings(i2c=True), (imager_cloudinit.RASPBERRY_PI_OS,), True),
        })
        self.assertEqual(hashes, [ir.Hash("h", "p", "")])
        (golden,) = ir.matrix({"c": cases["c"]}, Path("golden"))
        self.assertEqual((golden.name, golden.golden), ("c.cloudinit-rpi", Path("golden/expected/c")))

    def test_invalid_files(self):
        hashes = {"hashes": []}
        for document in (
            {"cases": [{"name": "a", "settings": {"password": "x"}}], **hashes},
            {"cases": [{"name": "a", "settings": {"passwordless_sudo": "yes"}}], **hashes},
            {"cases": [{"name": "a", "settings": {"ssh_keys": "k"}}], **hashes},
            {"cases": [{"name": "a", "settings": {"hostname": 1}}], **hashes},
            {"cases": [{"name": "A b", "settings": {}}], **hashes},
            {"cases": [{"name": "a", "settings": {}}, {"name": "a", "settings": {}}], **hashes},
            {"cases": [{"name": "a", "settings": {}, "init_format": "cloudinit"}], **hashes},
            {"cases": [{"name": "a", "settings": {"ssh_enabled": "true"}}], **hashes},
            {"cases": [{"name": "a", "settings": {"i2c": 1}}], **hashes},
            {"cases": [{"name": "a", "settings": {"serial": True}}], **hashes},
            {"cases": [{"name": "a", "settings": {"ssh_keys": [1]}}], **hashes},
            {"cases": [{"name": "a", "settings": {}, "init_formats": []}], **hashes},
            {"cases": [{"name": "a", "settings": {}, "init_formats": "cloudinit"}], **hashes},
            {"cases": [{"name": "a", "settings": {}, "init_formats": ["systemd"]}], **hashes},
            {"cases": [{"name": "a", "settings": {}, "init_formats": ["cloudinit", "cloudinit"]}], **hashes},
            {"cases": [{"name": "a", "settings": {}, "golden": "yes", "init_formats": ["cloudinit"]}], **hashes},
            {"cases": [{"name": "a", "settings": {}, "golden": True}], **hashes},
            {"cases": [], "hashes": [{"name": "h", "password": "p"}]},
            {"cases": [], "hashes": [{"name": "h", "password": 1, "release_date": ""}]},
            {"cases": {}, **hashes},
            {"cases": [], "hashes": [], "more": []},
        ):
            with self.subTest(document=document), self.assertRaises(ir.Invalid):
                self.load(document)


class OracleInputTest(unittest.TestCase):
    def test_the_cases_go_as_imagers_keys_and_the_hashes_as_given(self):
        settings = imager_cloudinit.Settings(hostname="pi", user="u", password_hash="$5$made-up")
        document = ir.oracle_input([ir.Case("a.cloudinit", imager_cloudinit.NIXOS, settings)],
                                   [ir.Hash("h", "made-up", "2024-01-01")])
        self.assertEqual(document, {
            "cases": [{"name": "a.cloudinit", "init_format": "cloudinit",
                       "settings": imager_settings.imager_customization(settings)}],
            "hashes": [{"name": "h", "password": "made-up", "release_date": "2024-01-01"}],
        })


FAKE_ORACLE = """\
#!{python}
import json, pathlib, sys
cases = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
out = pathlib.Path(sys.argv[2])
for case in cases["cases"]:
    (out / "cases" / case["name"]).mkdir(parents=True)
    (out / "cases" / case["name"] / "user-data").write_text({user_data!r})
{extra}
(out / "hashes.json").write_text(json.dumps({{h["name"]: {{"hash": "x", "yescrypt": False}} for h in cases["hashes"]}}))
sys.exit({status})
"""


class RunOracleTest(unittest.TestCase):
    CASE = ir.Case("a.cloudinit", imager_cloudinit.NIXOS, imager_cloudinit.Settings(hostname="pi"))

    def run_fake(self, user_data="#cloud-config\n", extra="", status=0):
        with tempfile.TemporaryDirectory() as directory:
            oracle = Path(directory) / "oracle"
            oracle.write_text(FAKE_ORACLE.format(python=sys.executable, user_data=user_data, extra=extra,
                                                 status=status))
            oracle.chmod(oracle.stat().st_mode | stat.S_IXUSR)
            work = Path(directory) / "work"
            work.mkdir()
            return ir.run_oracle(oracle, [self.CASE], [ir.Hash("h", "p", "")], work)

    def test_it_reads_what_the_harness_writes(self):
        written, hashes = self.run_fake()
        self.assertEqual(written, {"a.cloudinit": {"user-data": b"#cloud-config\n"}})
        written, _ = self.run_fake(extra='(out / "cases" / "a.cloudinit" / "cmdline-append").write_text(" x")')
        self.assertEqual(written["a.cloudinit"]["cmdline-append"], b" x")
        self.assertEqual(hashes, {"h": {"hash": "x", "yescrypt": False}})

    def test_a_failing_harness_fails(self):
        with self.assertRaisesRegex(RuntimeError, "the harness failed"):
            self.run_fake(status=1)

    def test_a_file_or_a_case_it_was_not_asked_for_fails(self):
        with self.assertRaisesRegex(RuntimeError, "no file Imager writes"):
            self.run_fake(extra='(out / "cases" / "a.cloudinit" / "meta-data").write_text("")')
        with self.assertRaisesRegex(RuntimeError, "not given"):
            self.run_fake(extra='(out / "cases" / "b").mkdir()')


class DifferencesTest(unittest.TestCase):
    def test_the_same_bytes_are_no_difference(self):
        files = {"user-data": b"#cloud-config\na: 1\n"}
        self.assertEqual(ir.differences("c", files, dict(files), "imager", "port"), [])

    def test_one_character_gives_a_diff(self):
        (problem,) = ir.differences("c", {"user-data": b"#cloud-config\na: 1\n"},
                                    {"user-data": b"#cloud-config\na: 2\n"}, "imager", "port")
        self.assertIn("c: user-data differs", problem)
        self.assertIn("--- imager/user-data\n+++ port/user-data", problem)
        self.assertIn("-a: 1\n+a: 2", problem)

    def test_a_missing_file(self):
        self.assertEqual(ir.differences("c", {"network-config": b"x\n"}, {}, "imager", "port"),
                         ["c: only imager writes network-config"])
        self.assertEqual(ir.differences("c", {}, {"network-config": b"x\n"}, "imager", "port"),
                         ["c: only port writes network-config"])

    def test_the_diff_shows_controls_escaped(self):
        (problem,) = ir.differences("c", {"user-data": "a\x1b[2J\u2028b\n".encode()},
                                    {"user-data": b"ab\n"}, "imager", "port")
        self.assertIn("-a\\x1b[2J\\u2028b", problem)
        self.assertNotIn("\x1b", problem)


class CheckTest(unittest.TestCase):
    """check(), with the harness's output replaced by what is expected of it."""

    def check_with(self, imager_files):
        def fake(oracle, cases, hashes, workdir):
            return ({case.name: imager_files(case) for case in cases},
                    {item.name: {"hash": libxcrypt.crypt(imager_settings.password_to_hash(item.password),
                                                         "$5$abcdefghij"), "yescrypt": False}
                     for item in hashes})

        with mock.patch.object(ir, "run_oracle", fake), \
                mock.patch.object(ir, "hash_problems", lambda item, result: []):
            return ir.check(Path("imager-oracle"))

    def test_the_port_as_the_reference_passes(self):
        problems, cases, hashes = self.check_with(ir.port_files)
        self.assertEqual(problems, [])
        cases_file, hash_items = ir.load_cases()
        self.assertEqual(cases, sum(len(entry.init_formats) for entry in cases_file.values()) + len(ir.golden_cases()))
        self.assertEqual(hashes, len(hash_items))

    def test_one_character_of_the_port_or_a_golden_file_fails(self):
        def changed(case):
            files = ir.port_files(case)
            if case.name == "golden.nixos-sudo-wifi":
                files["network-config"] = files["network-config"].replace(b"NL", b"NM")
            return files

        problems, _, _ = self.check_with(changed)
        self.assertEqual(len(problems), 2)
        self.assertTrue(problems[0].startswith("golden.nixos-sudo-wifi: network-config differs"))
        self.assertIn("--- imager/network-config\n+++ imager_cloudinit/network-config", problems[0])
        self.assertIn("--- imager/network-config\n+++ expected/nixos-sudo-wifi/network-config", problems[1])


    def test_a_different_cmdline_append_fails(self):
        def changed(case):
            files = ir.port_files(case)
            if case.name == "wifi-country.cloudinit":
                files[ir.CMDLINE_APPEND] = b" cfg80211.ieee80211_regdom=de"
            return files

        problems, _, _ = self.check_with(changed)
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("wifi-country.cloudinit: cmdline-append differs"))

    def test_a_golden_case_of_the_cases_file_is_compared_with_its_golden_files(self):
        def changed(case):
            files = ir.port_files(case)
            if case.name == "raspios-every-interface.cloudinit-rpi":
                files["user-data"] = files["user-data"].replace(b"i2c: true", b"i2c: false")
            return files

        problems, _, _ = self.check_with(changed)
        self.assertEqual(len(problems), 2)
        self.assertIn("+++ expected/raspios-every-interface/user-data", problems[1])


class HashTest(unittest.TestCase):
    """hash_problems, with hashes of libxcrypt written for Imager's schemes."""

    @staticmethod
    def yescrypt_setting(salt, prefix=imager_settings.YESCRYPT.prefix):
        """A yescrypt setting for salt's bytes, encoded as yescrypt's
        encode64; Imager's parameters unless prefix says others."""
        alphabet = imager_settings.SALT_ALPHABET
        encoded = ""
        for start in range(0, len(salt), 3):
            chunk = salt[start:start + 3]
            value = int.from_bytes(chunk, "little")
            for _ in range((len(chunk) * 8 + 5) // 6):
                encoded += alphabet[value & 0x3F]
                value >>= 6
        return prefix + encoded

    def test_the_salt_decodes_as_yescrypt_encodes_it(self):
        salt = b"abcdefghijklmnop"
        setting = self.yescrypt_setting(salt)
        self.assertEqual(len(setting), len("$y$jB5$") + 22)
        self.assertEqual(ir.yescrypt_salt(setting[len("$y$jB5$"):]), salt)
        self.assertIsNone(ir.yescrypt_salt("a"))
        self.assertIsNone(ir.yescrypt_salt("a!bc"))
        # 2 characters hold 12 bits, of which a last byte uses 8.
        self.assertIsNone(ir.yescrypt_salt("zz"))

    def test_hashes_as_imager_makes_them_pass(self):
        yescrypt = libxcrypt.crypt("made-up", self.yescrypt_setting(b"./0123456789ABCD"))
        sha256 = libxcrypt.crypt("made-up", "$5$./01234567")
        self.assertEqual(ir.hash_problems(ir.Hash("y", "made-up\r\n", "2024-01-01"),
                                          {"hash": yescrypt, "yescrypt": True}), [])
        self.assertEqual(ir.hash_problems(ir.Hash("s", "made-up", "2020-01-01"),
                                          {"hash": sha256, "yescrypt": False}), [])

    def test_what_pi_forge_must_not_produce_fails(self):
        cases = {
            "the other algorithm": ("2020-01-01", libxcrypt.crypt("made-up", self.yescrypt_setting(b"a" * 16)), False,
                                    "does not start with $5$"),
            "libxcrypt's yescrypt parameters": ("2024-01-01", libxcrypt.crypt(
                "made-up", self.yescrypt_setting(b"a" * 16, "$y$j9T$")), True,
                                                "does not start with $y$jB5$"),
            "a longer salt": ("2020-01-01", libxcrypt.crypt("made-up", "$5$0123456789abcdef"), False,
                              "is not 10 characters"),
            "a salt beyond the alphabet": ("2024-01-01", libxcrypt.crypt("made-up", self.yescrypt_setting(b"\x01" * 16)),
                                           True, "is not 16 characters"),
            "another password": ("2020-01-01", libxcrypt.crypt("made-up-too", "$5$0123456789"), False,
                                 "does not verify"),
            "osUsesYescrypt disagrees": ("2020-01-01", libxcrypt.crypt("made-up", "$5$0123456789"), True,
                                         "osUsesYescrypt"),
        }
        for what, (release_date, hashed, yescrypt, expected) in cases.items():
            with self.subTest(what=what):
                problems = ir.hash_problems(ir.Hash("h", "made-up", release_date),
                                            {"hash": hashed, "yescrypt": yescrypt})
                self.assertTrue(any(expected in problem for problem in problems), problems)

    def test_a_hash_of_the_line_terminators_fails(self):
        hashed = libxcrypt.crypt("made-up\n", "$5$0123456789")
        problems = ir.hash_problems(ir.Hash("h", "made-up\n", "2020-01-01"), {"hash": hashed, "yescrypt": False})
        self.assertTrue(any("does not verify" in problem for problem in problems))


class LibxcryptTest(unittest.TestCase):
    def test_a_hash_verifies_for_its_password_only(self):
        hashed = libxcrypt.crypt("made-up", "$5$0123456789")
        self.assertTrue(hashed.startswith("$5$0123456789$"))
        self.assertEqual(libxcrypt.crypt("made-up", hashed), hashed)
        self.assertNotEqual(libxcrypt.crypt("made-up!", hashed), hashed)

    def test_str_is_hashed_as_utf8(self):
        self.assertEqual(libxcrypt.crypt("pässwört", "$5$0123456789"),
                         libxcrypt.crypt("pässwört".encode(), "$5$0123456789"))

    def test_a_refused_setting_does_not_name_the_password(self):
        with self.assertRaises(ValueError) as caught:
            libxcrypt.crypt("made-up-marker", "$unknown$")
        self.assertNotIn("made-up-marker", str(caught.exception))
        with self.assertRaises(ValueError):
            libxcrypt.crypt("a\0b", "$5$0123456789")


class HarnessSourceTest(unittest.TestCase):
    """The harness builds what the issue names, and nothing else of Imager."""

    def test_the_sources_it_builds(self):
        cmake = (ir.HERE / "imager-oracle" / "CMakeLists.txt").read_text(encoding="utf-8")
        self.assertIn("find_package(Qt6 REQUIRED COMPONENTS Core)", cmake)
        sources = sorted(line.strip().strip('"') for line in cmake.splitlines()
                         if line.strip().startswith('"${') and line.strip().endswith(('.c"', '.cpp"')))
        self.assertEqual(sources, sorted([
            "${YESCRYPT_DIR}/yescrypt-opt.c", "${YESCRYPT_DIR}/yescrypt-common.c",
            "${YESCRYPT_DIR}/yescrypt-platform.c", "${YESCRYPT_DIR}/sha256.c",
            "${YESCRYPT_DIR}/insecure_memzero.c", "${YESCRYPT_DIR}/yescrypt_wrapper.c",
            "${IMAGER_SRC}/customization_generator.cpp", "${IMAGER_SRC}/dependencies/sha256crypt/sha256crypt.c",
        ]))
        self.assertNotIn("Qt6::Gui", cmake)
        self.assertNotIn("Qt6::Network", cmake)


class WorkflowTest(unittest.TestCase):
    """The job of images.yml that runs the reference test on every pull
    request, as the check jobs run the unit tests."""

    @classmethod
    def setUpClass(cls):
        cls.job = workflow_steps.job_block(workflow_steps.IMAGES, "imager-reference") + "\n"

    def test_it_runs_on_pull_requests(self):
        self.assertIn("on:\n  pull_request:\n", workflow_steps.IMAGES.read_text(encoding="utf-8"))
        # After the release notes check, as every build, and on every run.
        self.assertIn("\n    needs: release-notes\n", self.job)
        self.assertNotIn("    if:", self.job)

    def test_it_checks_out_the_pinned_imager_next_to_pi_forge(self):
        self.assertIn("      - uses: actions/checkout@v7\n        with:\n          path: pi-forge\n", self.job)
        self.assertIn(
            "      - uses: ./pi-forge/.github/actions/checkout-rpi-imager\n"
            "        with:\n"
            "          pi-forge: pi-forge\n"
            "          path: rpi-imager\n",
            self.job,
        )
        self.assertEqual(self.job.count("actions/checkout@"), 1)

    def test_it_builds_the_harness_with_qt_6_base_and_two_jobs(self):
        install = workflow_steps.step_script(workflow_steps.IMAGES, "Install Qt 6 base")
        self.assertIn("sudo apt-get install -y --no-install-recommends qt6-base-dev\n", install)
        build = workflow_steps.step_script(workflow_steps.IMAGES, "Build the harness")
        self.assertIn("cmake -S pi-forge/shared/imager-oracle", build)
        self.assertIn('-DRPI_IMAGER_SOURCE_DIR="$GITHUB_WORKSPACE/rpi-imager"', build)
        self.assertIn('cmake --build "$RUNNER_TEMP/imager-oracle" -j2\n', build)
        # Nothing of the checkout's own build runs.
        self.assertNotIn("-S rpi-imager", build)

    def test_it_compares_every_case(self):
        script = workflow_steps.step_script(workflow_steps.IMAGES, "Compare imager_cloudinit with Imager's generator")
        self.assertEqual(script, 'python3 shared/imager_reference.py "$RUNNER_TEMP/imager-oracle/imager-oracle"\n')
        self.assertIn("        working-directory: pi-forge\n", self.job)


if __name__ == "__main__":
    unittest.main()
