#!/usr/bin/env python3
"""Imager's own generator as the reference for imager_cloudinit (pi-forge#111).

    imager_reference.py ORACLE [--cases FILE] [--fixture DIR] [--golden DIR]

ORACLE is the harness of shared/imager-oracle/, built from the rpi-imager
commit that shared/pins.json pins: Imager's CustomisationGenerator, compiled
as it is. This runs it on

  - every case of shared/imager-oracle/cases.json, for both cloud-init
    formats (cloudinit-rpi and cloudinit) or those the case names, and
  - every device of the golden files' fixture
    (shared/testdata/netinstall/devices.yaml), for its image's format,

and fails, printing a diff, unless for each the files Imager writes are
byte for byte those of imager_cloudinit.files, and what Imager appends to
cmdline.txt that of imager_cloudinit.cmdline_append. The cloud-init files
of a device must be its golden files in expected/HOSTNAME/ too, and those
of a golden case of the cases file its golden files in
shared/testdata/imager/expected/NAME/. The settings reach Imager through
imager_settings.imager_customization, so a wrong mapping fails too.

It also has Imager hash each password of the cases' "hashes" and checks
that each hash is what imager_settings.password_hashing says for the
release date, the algorithm, prefix, salt length and yescrypt parameters
that pi-forge's own hashing must produce, and that the hash verifies with
libxcrypt's crypt for the password.

The harness's output is read as data only; nothing of the Imager checkout
is imported or run but the harness.
"""
import argparse
from dataclasses import dataclass, fields
import difflib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import imager_cloudinit
import imager_settings
import libxcrypt
import netinstall_devices

HERE = Path(__file__).resolve().parent
CASES = HERE / "imager-oracle" / "cases.json"
FIXTURE = HERE / "testdata" / "netinstall"
# The golden files of the cases file's golden cases, in expected/NAME/.
GOLDEN = HERE / "testdata" / "imager"
# The files Imager writes to the boot partition, and what it appends to
# cmdline.txt; the harness writes each only when Imager writes it.
CLOUD_INIT_FILES = ("user-data", "network-config")
CMDLINE_APPEND = "cmdline-append"
FILE_NAMES = CLOUD_INIT_FILES + (CMDLINE_APPEND,)
SETTINGS_FIELDS = {field.name: field.type for field in fields(imager_cloudinit.Settings)}
# How a cases file writes each type of a field of Settings.
JSON_TYPES = {str: (str, "a string"), bool: (bool, "true or false"), tuple: (list, "a list of strings")}
# A case's name: a directory name of the harness's output.
NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
# The hash of both algorithms: 32 bytes, encoded as 43 characters.
DIGEST_CHARACTERS = 43


class Invalid(ValueError):
    """The cases file is not as described in its comment."""


@dataclass(frozen=True)
class Case:
    # NAME.INIT_FORMAT for a case of the cases file, golden.HOSTNAME for a
    # device of the fixture.
    name: str
    init_format: str
    settings: imager_cloudinit.Settings
    # A device's expected/HOSTNAME directory.
    golden: Path = None


@dataclass(frozen=True)
class Entry:
    """A case of the cases file."""

    settings: imager_cloudinit.Settings
    # The formats it runs for: both, unless the case names them.
    init_formats: tuple = imager_cloudinit.INIT_FORMATS
    # Whether its files are golden files, in GOLDEN/expected/NAME/.
    golden: bool = False


@dataclass(frozen=True)
class Hash:
    name: str
    password: str
    release_date: str


def _settings(value, where):
    if not isinstance(value, dict):
        raise Invalid(f"{where}: settings must be an object")
    unknown = sorted(set(value) - set(SETTINGS_FIELDS))
    if unknown:
        raise Invalid(f"{where}: {', '.join(unknown)} is no field of imager_cloudinit.Settings")
    settings = {}
    for name, item in value.items():
        json_type, described = JSON_TYPES[SETTINGS_FIELDS[name]]
        # bool is an int, but no str or list: isinstance is enough.
        if not isinstance(item, json_type) or (json_type is list and not all(isinstance(i, str) for i in item)):
            raise Invalid(f"{where}: {name} must be {described}")
        settings[name] = tuple(item) if json_type is list else item
    return imager_cloudinit.Settings(**settings)


def _init_formats(value, where):
    if (not isinstance(value, list) or not value or len(set(value)) != len(value)
            or not set(value) <= set(imager_cloudinit.INIT_FORMATS)):
        raise Invalid(f"{where}: init_formats must list some of {', '.join(imager_cloudinit.INIT_FORMATS)}")
    # In the order of INIT_FORMATS.
    return tuple(fmt for fmt in imager_cloudinit.INIT_FORMATS if fmt in value)


def _name(value, where, seen):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise Invalid(f"{where}: the name must be lower-case letters, digits and hyphens")
    if value in seen:
        raise Invalid(f"{where}: the name {value} is used twice")
    seen.add(value)
    return value


def _entries(document, key):
    entries = document.get(key)
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise Invalid(f"{key} must be a list of objects")
    return entries


def load_cases(path=CASES):
    """(the cases' entries by name, the hashes) of a cases file."""
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, dict) or set(document) - {"comment", "cases", "hashes"}:
        raise Invalid("the cases file holds comment, cases and hashes")
    cases, seen = {}, set()
    for index, entry in enumerate(_entries(document, "cases")):
        where = f"cases[{index}]"
        if not {"name", "settings"} <= set(entry) <= {"name", "settings", "init_formats", "golden"}:
            raise Invalid(f"{where}: a case holds a name and settings, and may hold init_formats and golden")
        init_formats = imager_cloudinit.INIT_FORMATS
        if "init_formats" in entry:
            init_formats = _init_formats(entry["init_formats"], where)
        golden = entry.get("golden", False)
        if not isinstance(golden, bool):
            raise Invalid(f"{where}: golden must be true or false")
        if golden and len(init_formats) != 1:
            raise Invalid(f"{where}: a golden case names the one init_format of its golden files")
        cases[_name(entry["name"], where, seen)] = Entry(_settings(entry["settings"], where), init_formats, golden)
    hashes, seen = [], set()
    for index, entry in enumerate(_entries(document, "hashes")):
        where = f"hashes[{index}]"
        if set(entry) != {"name", "password", "release_date"}:
            raise Invalid(f"{where}: a hash holds a name, a password and a release_date")
        if not isinstance(entry["password"], str) or not isinstance(entry["release_date"], str):
            raise Invalid(f"{where}: the password and the release_date must be strings")
        hashes.append(Hash(_name(entry["name"], where, seen), entry["password"], entry["release_date"]))
    return cases, hashes


def matrix(cases, golden=GOLDEN):
    """Each case for each of its cloud-init formats."""
    return [Case(f"{name}.{init_format}", init_format, entry.settings,
                 Path(golden) / "expected" / name if entry.golden else None)
            for name, entry in cases.items() for init_format in entry.init_formats]


def golden_cases(fixture=FIXTURE):
    """The devices of the golden files, each for its image's format."""
    devices = netinstall_devices.load_file(Path(fixture) / "devices.yaml")
    return [Case(f"golden.{device.hostname}", device.image.init_format, device.imager_settings(),
                 Path(fixture) / "expected" / device.hostname)
            for device in sorted(devices.values(), key=lambda device: device.hostname)]


def oracle_input(cases, hashes):
    """The harness's input: Imager's keys for each case."""
    return {
        "cases": [{"name": case.name, "init_format": case.init_format,
                   "settings": imager_settings.imager_customization(case.settings)} for case in cases],
        "hashes": [{"name": item.name, "password": item.password, "release_date": item.release_date}
                   for item in hashes],
    }


def _read_files(directory, names=FILE_NAMES):
    """{file name: bytes} of a directory of the files names lists."""
    found = {path.name: path.read_bytes() for path in Path(directory).iterdir()}
    unexpected = sorted(set(found) - set(names))
    if unexpected:
        raise RuntimeError(f"{directory} holds {', '.join(unexpected)}, which is no file Imager writes")
    return found


def cloud_init_files(files):
    """Of {file name: bytes}, the cloud-init files: what golden files hold."""
    return {name: data for name, data in files.items() if name in CLOUD_INIT_FILES}


def run_oracle(oracle, cases, hashes, workdir):
    """({case name: {file name: bytes}}, {hash name: {"hash", "yescrypt"}})
    of the harness for the cases and hashes."""
    workdir = Path(workdir)
    (workdir / "cases.json").write_text(json.dumps(oracle_input(cases, hashes), ensure_ascii=False, indent=1),
                                        encoding="utf-8")
    output = workdir / "output"
    result = subprocess.run([str(oracle), str(workdir / "cases.json"), str(output)],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"the harness failed ({result.returncode}): {result.stderr.strip()}")
    written = {case.name: _read_files(output / "cases" / case.name) for case in cases}
    extra = sorted({path.name for path in (output / "cases").iterdir()} - set(written))
    if extra:
        raise RuntimeError(f"the harness wrote cases it was not given: {', '.join(extra)}")
    return written, json.loads((output / "hashes.json").read_text(encoding="utf-8"))


def port_files(case):
    """{file name: bytes} that pi-forge's port writes for a case, with what
    it appends to cmdline.txt as CMDLINE_APPEND."""
    files = {name: text.encode("utf-8")
             for name, text in imager_cloudinit.files(case.settings, case.init_format).items()}
    append = imager_cloudinit.cmdline_append(case.settings, case.init_format)
    if append:
        files[CMDLINE_APPEND] = append.encode("utf-8")
    return files


def _visible(line):
    """A line of a diff with what a terminal would hide or act on escaped."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in line)


def _lines(data):
    # Split at "\n" alone: YAML and the generator know no other line end.
    return [_visible(line) for line in data.decode("utf-8", "backslashreplace").split("\n")]


def differences(name, expected, actual, expected_label, actual_label):
    """One problem, with a unified diff, per file in which two sets of files
    differ; empty when they are the same bytes."""
    problems = []
    for file_name in FILE_NAMES:
        want, got = expected.get(file_name), actual.get(file_name)
        if want == got:
            continue
        if got is None or want is None:
            writer = expected_label if got is None else actual_label
            problems.append(f"{name}: only {writer} writes {file_name}")
            continue
        diff = difflib.unified_diff(_lines(want), _lines(got), f"{expected_label}/{file_name}",
                                    f"{actual_label}/{file_name}", lineterm="")
        problems.append(f"{name}: {file_name} differs\n" + "\n".join(diff))
    return problems


def yescrypt_salt(encoded):
    """The raw salt of a yescrypt hash's salt field, or None: yescrypt's
    encode64 (yescrypt-common.c) writes 3 bytes as 4 characters of
    SALT_ALPHABET, little-endian, and a last 1 or 2 bytes as 2 or 3."""
    alphabet = imager_settings.SALT_ALPHABET
    salt = bytearray()
    for start in range(0, len(encoded), 4):
        chunk = encoded[start:start + 4]
        if len(chunk) < 2 or any(char not in alphabet for char in chunk):
            return None
        value = sum(alphabet.index(char) << (6 * index) for index, char in enumerate(chunk))
        size = len(chunk) * 6 // 8
        if value >> (8 * size):
            return None
        salt += value.to_bytes(size, "little")
    return bytes(salt)


def hash_problems(item, result):
    """What is wrong with Imager's hash of a password, as a list of problems."""
    expected = imager_settings.password_hashing(item.release_date)
    problems = []
    if result["yescrypt"] != (expected == imager_settings.YESCRYPT):
        problems.append(f"{item.name}: Imager's osUsesYescrypt({item.release_date!r}) is {result['yescrypt']}, "
                        f"imager_settings.password_hashing picks {expected.algorithm}")
    hashed = result["hash"]
    if not hashed.startswith(expected.prefix):
        problems.append(f"{item.name}: the hash {hashed} does not start with {expected.prefix} ({expected.algorithm})")
    else:
        salt, _, digest = hashed[len(expected.prefix):].partition("$")
        raw = yescrypt_salt(salt) if expected == imager_settings.YESCRYPT else salt.encode("ascii", "replace")
        if (raw is None or len(raw) != expected.salt_characters
                or any(chr(byte) not in imager_settings.SALT_ALPHABET for byte in raw)):
            problems.append(f"{item.name}: the salt of {hashed} is not {expected.salt_characters} characters of "
                            "imager_settings.SALT_ALPHABET")
        if len(digest) != DIGEST_CHARACTERS or any(char not in imager_settings.SALT_ALPHABET for char in digest):
            problems.append(f"{item.name}: the hash {hashed} does not end in {DIGEST_CHARACTERS} characters")
    password = imager_settings.password_to_hash(item.password)
    if libxcrypt.crypt(password, hashed) != hashed:
        problems.append(f"{item.name}: the hash {hashed} does not verify with libxcrypt for the password")
    if password != item.password and libxcrypt.crypt(item.password, hashed) == hashed:
        problems.append(f"{item.name}: the hash {hashed} verifies for the password with its line terminators")
    return problems


def check(oracle, cases_path=CASES, fixture=FIXTURE, golden=GOLDEN):
    """(the problems, how many cases and hashes were checked)."""
    cases, hashes = load_cases(cases_path)
    every_case = matrix(cases, golden) + golden_cases(fixture)
    with tempfile.TemporaryDirectory(prefix="imager-reference-") as workdir:
        imager, hashed = run_oracle(oracle, every_case, hashes, workdir)
    problems = []
    for case in every_case:
        problems += differences(case.name, imager[case.name], port_files(case), "imager", "imager_cloudinit")
        if case.golden is not None:
            problems += differences(case.name, cloud_init_files(imager[case.name]),
                                    _read_files(case.golden, CLOUD_INIT_FILES), "imager",
                                    f"expected/{case.golden.name}")
    for item in hashes:
        problems += hash_problems(item, hashed[item.name])
    return problems, len(every_case), len(hashes)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("oracle", type=Path, help="the harness built from shared/imager-oracle")
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--fixture", type=Path, default=FIXTURE)
    parser.add_argument("--golden", type=Path, default=GOLDEN)
    args = parser.parse_args(argv)
    problems, case_count, hash_count = check(args.oracle, args.cases, args.fixture, args.golden)
    for problem in problems:
        print(problem, end="\n\n")
    if problems:
        print(f"{len(problems)} {'difference' if len(problems) == 1 else 'differences'} from Imager's generator.")
        return 1
    print(f"imager_cloudinit and the golden files are Imager's output for {case_count} cases; "
          f"{hash_count} hashes are as pi-forge must hash.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
