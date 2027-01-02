"""shared/imager_contract.py: the contract snapshot of the pinned Imager."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

import imager_contract as contract

SCRIPT = Path(contract.__file__)

SCHEMA = {
    "properties": {
        "imager": {"properties": {"devices": {"items": {"properties": {
            "capabilities": {"items": {"enum": ["spi", "i2c"]}},
        }}}}},
        "os_list": {"items": {"anyOf": [
            {"properties": {
                "init_format": {"enum": ["cloudinit", "", "none"]},
                "capabilities": {"items": {"enum": ["user_required", "i2c"]}},
            }},
            {"properties": {"subitems_url": {"type": "string"}}},
        ]}},
    },
}

GENERATOR = r'''
static bool helper(const QString& s) { return s.contains("notAKey"); }

QString CustomisationGenerator::resolve(const QVariantMap& settings) {
    // settings.value("commentedOut") is not read.
    /* nor settings.value("blockComment") */
    if (settings.isEmpty()) return QString();
    const QString a = settings.value(QStringLiteral("quoted")).toString();
    if (settings.contains(QStringLiteral("contained"))) {}
    return a + settings.value("withDefault", true).toString();
}

QByteArray CustomisationGenerator::generate(const QVariantMap& s,
                                            bool hasCcRpi)
{
    const QString h = s.value("hostname").toString();
    const QString u = s[QLatin1String("bracketed")].toString();
    return h.toUtf8();
}
'''

PAGE = r'''
WizardStepBase {
    // customizationSettings.commented = true
    readonly property var rule: /^[a-z]+\/\//
    onNextClicked: {
        wizardContainer.customizationSettings.hostname = fieldHostname.text
        wizardContainer.customizationSettings["bracketKey"] = 1
        if (wizardContainer.customizationSettings.compared === 1) {}
        delete wizardContainer.customizationSettings.removed
        var x = wizardContainer.customizationSettings.read
    }
}
'''

CHECKS_QML = r'''
Item {
    function caps() {
        a = ImageWriterSingleton.checkHWAndSWCapability("i2c")
        b = ImageWriterSingleton.checkHWCapability('serial_on_console_only')
        c = ImageWriterSingleton.checkSWCapability("secure_boot") || ImageWriterSingleton.checkSWCapability("secure_boot")
        // ImageWriterSingleton.checkSWCapability("commented")
        d = ImageWriterSingleton.checkHWAndSWCapability("usb_otg", "usb_gadget")
    }
}
'''

CHECKS_CPP = r'''
bool ImageWriter::checkHWAndSWCapability(const QString &cap, const QString &differentSWCap) {
    return this->checkHWCapability(cap) && this->checkSWCapability(differentSWCap.isEmpty() ? cap : differentSWCap);
}

bool ImageWriter::checkSWCapability(const QString &cap) {
    return _sw.contains(cap);
}

bool ImageWriter::imageRequiresUser()
{
    return imageSupportsCustomization() && checkSWCapability(QStringLiteral("user_required"));
}
'''

CHECKS_H = '''
class ImageWriter {
    Q_INVOKABLE bool checkHWAndSWCapability(const QString &cap, const QString &differentSWCap = "");
    Q_INVOKABLE bool checkSWCapability(const QString &cap);
};
'''

EXPECTED = {
    "schema": {
        "init_formats": ["", "cloudinit", "none"],
        "os_capabilities": ["i2c", "user_required"],
        "device_capabilities": ["i2c", "spi"],
    },
    "generator_keys": ["bracketed", "contained", "hostname", "quoted", "withDefault"],
    "wizard_pages": {"EmptyStep": [], "HostnameCustomizationStep": ["bracketKey", "hostname"], "OSSelectionStep": []},
    "capability_checks": [
        {"file": "src/imagewriter.cpp", "check": "checkSWCapability", "capability": "user_required",
         "os_capability": None},
        {"file": "src/wizard/OSSelectionStep.qml", "check": "checkHWAndSWCapability", "capability": "i2c",
         "os_capability": None},
        {"file": "src/wizard/OSSelectionStep.qml", "check": "checkHWAndSWCapability", "capability": "usb_otg",
         "os_capability": "usb_gadget"},
        {"file": "src/wizard/OSSelectionStep.qml", "check": "checkHWCapability",
         "capability": "serial_on_console_only", "os_capability": None},
        {"file": "src/wizard/OSSelectionStep.qml", "check": "checkSWCapability", "capability": "secure_boot",
         "os_capability": None},
    ],
}


class CheckoutTest(unittest.TestCase):
    """A small stand-in for an rpi-imager checkout, in a directory of its own."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name)
        self.root = self.top / "rpi-imager"
        self.write("doc/json-schema/os-list-schema.json", json.dumps(SCHEMA))
        self.write("src/customization_generator.cpp", GENERATOR)
        self.write("src/wizard/HostnameCustomizationStep.qml", PAGE)
        self.write("src/wizard/EmptyStep.qml", "Item {}\n")
        # Not a page: no Step at the end of its name, or not in src/wizard.
        self.write("src/wizard/WizardContainer.qml", "Item { customizationSettings.wifiConfigured = true }\n")
        self.write("src/wizard/components/OtherStep.qml", "Item { customizationSettings.other = true }\n")
        self.write("src/wizard/OSSelectionStep.qml", CHECKS_QML)
        self.write("src/imagewriter.cpp", CHECKS_CPP)
        self.write("src/imagewriter.h", CHECKS_H)
        # Imager's tests and its bundled dependencies are not Imager's calls.
        self.write("src/test/qml/tst_gating.qml", 'Item { x: ImageWriterSingleton.checkSWCapability("test") }\n')
        self.write("src/dependencies/lib/x.cpp", 'void f() { checkSWCapability("dependency"); }\n')

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
        return path

    def assert_refused(self, message):
        with self.assertRaisesRegex(contract.ContractError, message):
            contract.extract(self.root)


class ExtractTest(CheckoutTest):
    def test_extracts_every_part(self):
        self.assertEqual(contract.extract(self.root), EXPECTED)

    def test_the_output_is_sorted_and_holds_no_path(self):
        text = contract.dumps(contract.extract(self.root))
        self.assertEqual(text, contract.dumps(json.loads(text)))
        self.assertEqual(text, json.dumps(json.loads(text), indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        self.assertNotIn(str(self.top), text)
        self.assertNotIn("rpi-imager", text)

    def test_the_same_source_in_another_place_gives_the_same_bytes(self):
        first = contract.dumps(contract.extract(self.root))
        moved = self.top / "elsewhere"
        self.root.rename(moved)
        self.assertEqual(contract.dumps(contract.extract(moved)), first)

    def test_a_key_that_is_not_a_literal_is_refused(self):
        self.write("src/customization_generator.cpp",
                   "void g(const QVariantMap& s) { s.value(name); }\n")
        self.assert_refused(r"customization_generator.cpp:1: reads a setting whose key is not a string literal")

    def test_reading_the_settings_another_way_is_refused(self):
        self.write("src/customization_generator.cpp",
                   "void g(const QVariantMap& s) {\n  for (auto k : s.keys()) {}\n}\n")
        self.assert_refused(r"customization_generator.cpp:2: reads the settings through s.keys\(\)")

    def generator_keys(self, source):
        return contract.generator_keys(textwrap.dedent(source))

    def test_a_map_by_value_and_a_copy_of_the_settings_are_read_too(self):
        keys = self.generator_keys("""
            static QString read(QVariantMap byValue) { return byValue.value("byValue").toString(); }

            QByteArray generate(const QVariantMap &settings) {
                QVariantMap copy = settings;
                copy.insert(QStringLiteral("inserted"), 1);
                const QString name = "settings.value(\\"inAString\\")";
                return read(copy).toUtf8() + copy.value("copied").toByteArray();
            }
        """)
        self.assertEqual(keys, ["byValue", "copied", "inserted"])

    def test_passing_the_settings_to_a_function_of_the_generator_is_no_read(self):
        keys = self.generator_keys("""
            QString resolve(const QVariantMap& settings);
            QString resolve(const QVariantMap& settings) { return settings.value("resolved").toString(); }
            QByteArray generate(const QVariantMap& s) { return resolve(s).toUtf8(); }
        """)
        self.assertEqual(keys, ["resolved"])

    def test_any_other_use_of_a_settings_map_is_refused(self):
        cases = {
            "passed elsewhere": ("QByteArray g(const QVariantMap& s) {\n  return Helper::render(s);\n}\n",
                                 r":2: passes the settings to render\(\), which is not a function of the generator"),
            "copied by auto": ("QByteArray g(const QVariantMap& s) {\n  auto c = s;\n  return c.value(\"x\");\n}\n",
                               r":2: uses the settings s other than by reading a key"),
            "iterated": ("QByteArray g(const QVariantMap& s) {\n  for (const auto &k : s) {}\n}\n",
                         r":2: uses the settings s other than by reading a key"),
            "a returned map": ("QVariantMap defaults() {\n  return {};\n}\n",
                               r":1: a QVariantMap that is neither a parameter nor a local map"),
            "a list of maps": ("void g(const QList<QVariantMap>& all) {}\n",
                               r":1: a QVariantMap that is neither a parameter nor a local map"),
        }
        for name, (source, message) in cases.items():
            with self.subTest(case=name), self.assertRaisesRegex(contract.ContractError, message):
                self.generator_keys(source)

    def test_a_generator_that_reads_nothing_is_refused(self):
        self.write("src/customization_generator.cpp", "void g() {}\n")
        self.assert_refused("reads no settings")

    def test_a_page_write_with_a_computed_key_is_refused(self):
        self.write("src/wizard/HostnameCustomizationStep.qml", "Item { customizationSettings[name] = 1 }\n")
        self.assert_refused("HostnameCustomizationStep.qml:1: writes a setting whose key is not a string literal")

    def test_a_capability_check_of_something_else_is_refused(self):
        for call in ('checkSWCapability(name)', 'checkHWCapability()', 'checkSWCapability("a", "b")',
                     'checkHWAndSWCapability("a", "b", "c")'):
            with self.subTest(call=call):
                self.write("src/wizard/OSSelectionStep.qml", f"Item {{ x: ImageWriterSingleton.{call} }}\n")
                self.assert_refused(r"OSSelectionStep.qml:1: check\w+ of something other than a capability")

    def test_a_missing_enum_is_refused(self):
        for part, pointer in (
            ("init formats", ("os_list", "items", "anyOf", 0, "properties", "init_format")),
            ("os capabilities", ("os_list", "items", "anyOf", 0, "properties", "capabilities")),
            ("device capabilities", ("imager", "properties", "devices", "items", "properties", "capabilities")),
        ):
            with self.subTest(part=part):
                schema = json.loads(json.dumps(SCHEMA))
                node = schema["properties"]
                for key in pointer[:-1]:
                    node = node[key]
                del node[pointer[-1]]
                self.write("doc/json-schema/os-list-schema.json", json.dumps(schema))
                self.assert_refused(f"has no enum of {part}")

    def test_missing_files_are_refused(self):
        for name, message in (
            ("doc/json-schema/os-list-schema.json", "no regular file doc/json-schema/os-list-schema.json"),
            ("src/customization_generator.cpp", "no regular file src/customization_generator.cpp"),
        ):
            with self.subTest(name=name):
                path = self.root / name
                text = path.read_text()
                path.unlink()
                self.assert_refused(message)
                path.write_text(text)
        self.assert_refused_without_pages()

    def assert_refused_without_pages(self):
        for page in (self.root / "src/wizard").glob("*Step.qml"):
            page.unlink()
        self.assert_refused(r"src/wizard has no \*Step.qml")

    def test_a_schema_that_is_not_json_is_refused(self):
        self.write("doc/json-schema/os-list-schema.json", "{")
        self.assert_refused("os-list-schema.json is not JSON")

    def test_no_symbolic_link_is_followed(self):
        outside = self.top / "outside"
        outside.mkdir()
        (outside / "SecretStep.qml").write_text("Item { customizationSettings.secret = 1 }\n")
        (outside / "schema.json").write_text(json.dumps(SCHEMA))
        # A page that is a link is not read, nor a directory that is one.
        os.symlink(outside / "SecretStep.qml", self.root / "src/wizard/SecretStep.qml")
        os.symlink(outside, self.root / "src/wizard/linked")
        self.assertEqual(contract.extract(self.root)["wizard_pages"], EXPECTED["wizard_pages"])
        # A schema that is a link is refused.
        (self.root / "doc/json-schema/os-list-schema.json").unlink()
        os.symlink(outside / "schema.json", self.root / "doc/json-schema/os-list-schema.json")
        self.assert_refused("no regular file doc/json-schema/os-list-schema.json")

    def test_a_checkout_that_is_not_a_directory_is_refused(self):
        with self.assertRaisesRegex(contract.ContractError, "is not a directory"):
            contract.extract(self.top / "missing")


class StripCommentsTest(unittest.TestCase):
    def test_comments_go_and_strings_and_lines_stay(self):
        text = 'a("//x") // gone\nb(\'/*y*/\') /* gone\ngone */ c\n'
        stripped = contract.strip_comments(text)
        self.assertEqual(stripped.count("\n"), text.count("\n"))
        self.assertIn('a("//x")', stripped)
        self.assertIn("b('/*y*/')", stripped)
        self.assertIn(" c\n", stripped)
        self.assertNotIn("gone", stripped)

    def test_a_javascript_regular_expression_is_no_comment(self):
        text = 'var r = /https?:\\/\\//; f("kept")\nvar d = a / b // gone\n'
        stripped = contract.strip_comments(text, javascript=True)
        self.assertIn('f("kept")', stripped)
        self.assertIn("a / b", stripped)
        self.assertNotIn("gone", stripped)


class CommandTest(CheckoutTest):
    def run_script(self, *args):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True)

    def test_extract_prints_or_writes_the_snapshot(self):
        printed = self.run_script("extract", str(self.root))
        self.assertEqual(printed.returncode, 0, printed.stderr)
        self.assertEqual(json.loads(printed.stdout), EXPECTED)
        output = self.top / "out.json"
        written = self.run_script("extract", str(self.root), "--output", str(output))
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertEqual(output.read_text(), printed.stdout)

    def test_check_passes_for_the_same_contract(self):
        snapshot = self.top / "snapshot.json"
        snapshot.write_text(contract.dumps(EXPECTED))
        result = self.run_script("check", str(self.root), "--snapshot", str(snapshot))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_check_fails_with_a_diff_for_another_contract(self):
        changed = json.loads(json.dumps(EXPECTED))
        changed["schema"]["os_capabilities"].remove("i2c")
        snapshot = self.top / "snapshot.json"
        snapshot.write_text(contract.dumps(changed))
        result = self.run_script("check", str(self.root), "--snapshot", str(snapshot))
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stdout, r'\n\+\s+"i2c",\n')
        self.assertIn("differs from snapshot.json", result.stderr)

    def test_an_error_is_one_line_without_a_traceback(self):
        result = self.run_script("check", str(self.top / "missing"))
        self.assertEqual(result.returncode, 1)
        self.assertTrue(result.stderr.startswith("imager_contract: "), result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)


# An absolute path, a Windows drive, or an ISO date.
LOCAL_PATH_OR_DATE = re.compile(r'"/|/home/|/tmp/|\b[A-Za-z]:\\|\d{4}-\d{2}-\d{2}')


class SnapshotTest(unittest.TestCase):
    """The committed snapshot, shared/imager-contract.json. CI compares it
    with the extract of rpi-imager at the pin (imager-contract.yml)."""

    def setUp(self):
        self.text = contract.SNAPSHOT.read_text(encoding="utf-8")
        self.snapshot = contract.load()

    def test_it_is_written_as_extract_writes_it(self):
        self.assertEqual(self.text, contract.dumps(self.snapshot))
        self.assertEqual(set(self.snapshot), {"schema", "generator_keys", "wizard_pages", "capability_checks"})

    def test_every_list_is_sorted(self):
        for name, values in [*self.snapshot["schema"].items(), ("generator_keys", self.snapshot["generator_keys"]),
                             *self.snapshot["wizard_pages"].items()]:
            with self.subTest(name=name):
                self.assertEqual(values, sorted(set(values)))
        checks = self.snapshot["capability_checks"]
        key = [(c["file"], c["check"], c["capability"], c["os_capability"] or "") for c in checks]
        self.assertEqual(key, sorted(set(key)))

    def test_the_path_and_date_pattern_finds_them(self):
        for text in ('"/home/x"', '"2026-01-31"', '"C:\\src"', '"/tmp/rpi-imager"'):
            with self.subTest(text=text):
                self.assertRegex(text, LOCAL_PATH_OR_DATE)

    def test_it_holds_no_local_path_or_date(self):
        self.assertNotRegex(self.text, LOCAL_PATH_OR_DATE)
        for check in self.snapshot["capability_checks"]:
            self.assertRegex(check["file"], r"^src/[\w/.-]+$")


if __name__ == "__main__":
    unittest.main()
