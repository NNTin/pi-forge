#!/usr/bin/env python3
"""The contract of Raspberry Pi Imager that pi-forge follows, as a snapshot.

    imager_contract.py extract CHECKOUT [--output FILE]
        read an rpi-imager checkout and print its contract as JSON, or
        write it to FILE
    imager_contract.py check CHECKOUT [--snapshot FILE]
        fail, with a diff, unless the contract of the checkout is the
        committed snapshot (shared/imager-contract.json by default)

The snapshot holds what the settings registry (shared/imager_settings.py)
must account for:

    schema.init_formats         the init_format enum of
    schema.os_capabilities      doc/json-schema/os-list-schema.json, and
    schema.device_capabilities  the enums of an OS entry's and a device's
                                capabilities
    generator_keys              every customisation setting that
                                src/customization_generator.cpp reads
                                (settings.value("…"), s.contains(
                                QStringLiteral("…")), …)
    wizard_pages                every src/wizard/*Step.qml, with the
                                customizationSettings.* keys it writes
    capability_checks           every checkSWCapability, checkHWCapability
                                and checkHWAndSWCapability call in src/
                                (not its tests or bundled dependencies),
                                with the Imager file and the capability

Everything is sorted, and the snapshot holds no local path, date or commit,
so the same Imager source gives the same bytes, and the weekly drift check
can diff it with another release's.

The checkout is untrusted data: this reads its files as text and parses
them, and never builds, runs or imports anything from it. It reads only
regular files inside the checkout, never a symbolic link. A settings read,
a page write or a capability check whose key is not a string literal makes
the extraction fail rather than leave the key out.
"""
import argparse
import difflib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "shared/imager-contract.json"

SCHEMA = "doc/json-schema/os-list-schema.json"
GENERATOR = "src/customization_generator.cpp"
WIZARD = "src/wizard"
SOURCES = "src"
# Under src/: Imager's own tests and the code it bundles from elsewhere.
NOT_IMAGER_SOURCES = ("src/test", "src/dependencies")
SOURCE_SUFFIXES = (".cpp", ".h", ".mm", ".qml", ".js")
CAPABILITY_CHECKS = ("checkSWCapability", "checkHWCapability", "checkHWAndSWCapability")

# QVariantMap methods that take a key first, and those that take none.
KEY_METHODS = ("value", "contains", "find", "constFind", "take", "count", "remove", "insert")
KEYLESS_METHODS = ("isEmpty", "size")
# A string literal, bare or in one of Qt's wrappers, of a plain key.
STRING = r"""(?:"([^"\\\n]*)"|'([^'\\\n]*)')"""
LITERAL = re.compile(rf"{STRING}|(?:QStringLiteral|QLatin1String|QLatin1StringView|QString)\s*\(\s*{STRING}\s*\)")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ContractError(Exception):
    pass


# ----------------------------------------------------------- source text

def _js_regex_may_start(text, index):
    """Whether a / at index starts a JavaScript regular expression literal."""
    before = text[:index].rstrip()
    return not before or before[-1] in "(,=:[!&|?{};+-*%<>~^" or re.search(r"\breturn$", before)


def strip_comments(text, javascript=False):
    """The text with its comments blanked out and its strings kept.

    Newlines stay, so line numbers do too. In JavaScript (QML), a regular
    expression literal is kept as it is, so a // inside one is no comment.
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        char = text[i]
        pair = text[i:i + 2]
        if pair == "//":
            end = text.find("\n", i)
            end = n if end < 0 else end
            out.append(" " * (end - i))
            i = end
        elif pair == "/*":
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            out.append(re.sub(r"[^\n]", " ", text[i:end]))
            i = end
        elif char in "\"'`" or (javascript and char == "/" and _js_regex_may_start(text, i)):
            j = i + 1
            in_class = False
            while j < n and text[j] != "\n":
                if text[j] == "\\":
                    j += 2
                    continue
                if char == "/" and text[j] == "[":
                    in_class = True
                elif char == "/" and text[j] == "]":
                    in_class = False
                elif text[j] == char and not in_class:
                    break
                j += 1
            j = min(j + 1, n)
            out.append(text[i:j])
            i = j
        else:
            out.append(char)
            i += 1
    return "".join(out)


def _skip_string(text, i):
    """The index after the string literal that starts at i."""
    quote = text[i]
    j = i + 1
    while j < len(text) and text[j] != quote:
        j += 2 if text[j] == "\\" else 1
    return j + 1


def matching(text, start):
    """The index of the bracket that closes the one at start."""
    opening = text[start]
    closing = {"(": ")", "[": "]", "{": "}"}[opening]
    depth = 0
    i = start
    while i < len(text):
        char = text[i]
        if char in "\"'`":
            i = _skip_string(text, i)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                if char != closing:
                    break
                return i
        i += 1
    raise ContractError(f"an unbalanced {opening!r}")


def arguments(text, open_paren):
    """The top-level arguments of the call whose ( is at open_paren."""
    close = matching(text, open_paren)
    inner = text[open_paren + 1:close]
    parts, depth, start, i = [], 0, 0, 0
    while i < len(inner):
        char = inner[i]
        if char in "\"'`":
            i = _skip_string(inner, i)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(inner[start:i].strip())
            start = i + 1
        i += 1
    last = inner[start:].strip()
    if last or parts:
        parts.append(last)
    return parts, close


def literal(argument):
    """The string of a literal argument, or None."""
    match = LITERAL.fullmatch(argument.strip())
    if not match:
        return None
    return next(group for group in match.groups() if group is not None)


def line_of(text, index):
    return text.count("\n", 0, index) + 1


# ------------------------------------------------------------ the checkout

class Checkout:
    """Read-only access to the files of an rpi-imager checkout."""

    def __init__(self, path):
        self.root = Path(path).resolve()
        if not self.root.is_dir():
            raise ContractError(f"{path} is not a directory")

    def file(self, relative):
        path = self.root / relative
        if path.is_symlink() or not path.is_file():
            raise ContractError(f"the checkout has no regular file {relative}")
        if not path.resolve().is_relative_to(self.root):
            raise ContractError(f"{relative} is outside the checkout")
        return path

    def text(self, relative):
        try:
            return self.file(relative).read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ContractError(f"{relative} is not UTF-8: {error.reason}") from None

    def files(self, relative, suffixes):
        """The regular files under a directory, as paths relative to the checkout."""
        top = self.root / relative
        if top.is_symlink() or not top.is_dir():
            raise ContractError(f"the checkout has no directory {relative}")
        found = []
        for path in sorted(top.rglob("*")):
            name = path.relative_to(self.root).as_posix()
            if path.suffix not in suffixes or path.is_symlink() or not path.is_file():
                continue
            if any(name == skip or name.startswith(skip + "/") for skip in NOT_IMAGER_SOURCES):
                continue
            if not path.resolve().is_relative_to(self.root):
                continue
            found.append(name)
        return found


# ------------------------------------------------------------ the parts

def schema_enums(schema):
    """init_formats, OS capabilities and device capabilities of the schema."""
    found = {"init_formats": set(), "os_capabilities": set(), "device_capabilities": set()}

    def walk(node, path):
        if isinstance(node, dict):
            enum = node.get("enum")
            if enum is not None:
                if not all(isinstance(value, str) for value in enum):
                    raise ContractError(f"{SCHEMA}: the enum at {'/'.join(path)} is not all strings")
                keys = [key for key in path if key not in ("properties", "items", "anyOf", "oneOf", "allOf")
                        and not key.isdigit()]
                if keys[:1] == ["os_list"] and keys[-1:] == ["init_format"]:
                    found["init_formats"].update(enum)
                elif keys[:1] == ["os_list"] and keys[-1:] == ["capabilities"]:
                    found["os_capabilities"].update(enum)
                elif keys[:2] == ["imager", "devices"] and keys[-1:] == ["capabilities"]:
                    found["device_capabilities"].update(enum)
            for key, value in node.items():
                walk(value, path + [key])
        elif isinstance(node, list):
            for number, value in enumerate(node):
                walk(value, path + [str(number)])

    walk(schema, [])
    for name, values in found.items():
        if not values:
            raise ContractError(f"{SCHEMA} has no enum of {name.replace('_', ' ')}")
    return {name: sorted(values) for name, values in found.items()}


def _bodies_with_map_parameters(code):
    """(parameter name, body start, body end) of every function definition
    that takes a QVariantMap."""
    for match in re.finditer(r"QVariantMap\s*&\s*(\w+)", code):
        depth, i = 0, match.end()
        # The rest of the parameter list.
        while i < len(code):
            if code[i] == "(":
                depth += 1
            elif code[i] == ")":
                if depth == 0:
                    break
                depth -= 1
            i += 1
        rest = re.match(r"\)\s*(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?([{;])", code[i:])
        if not rest:
            raise ContractError(f"{GENERATOR}:{line_of(code, match.start())}: cannot find the function "
                                f"that takes the settings {match[1]}")
        if rest[1] == ";":
            continue  # a declaration
        start = i + rest.end() - 1
        yield match[1], start, matching(code, start)


def generator_keys(text):
    """Every settings key the generator reads."""
    code = strip_comments(text)
    keys = set()
    for name, start, end in _bodies_with_map_parameters(code):
        body = code[start:end]
        for use in re.finditer(rf"(?<![\w.>]){re.escape(name)}\b\s*(?:(\.|->)\s*(\w+)\s*(\()|(\[))", body):
            where = f"{GENERATOR}:{line_of(code, start + use.start())}"
            method = use[2]
            if use[4]:
                key = literal(body[use.start(4) + 1:matching(body, use.start(4))])
            elif method in KEYLESS_METHODS:
                continue
            elif method in KEY_METHODS:
                args, _ = arguments(body, use.start(3))
                key = literal(args[0]) if args else None
            else:
                raise ContractError(f"{where}: reads the settings through {name}.{method}()")
            if key is None:
                raise ContractError(f"{where}: reads a setting whose key is not a string literal")
            keys.add(key)
    if not keys:
        raise ContractError(f"{GENERATOR} reads no settings")
    return sorted(keys)


WRITE = re.compile(r"\bcustomizationSettings\s*(?:\.\s*(\w+)|(\[))\s*")


def page_writes(name, text):
    """The customizationSettings keys a wizard page writes."""
    code = strip_comments(text, javascript=True)
    keys = set()
    for use in WRITE.finditer(code):
        if use[2]:
            close = matching(code, use.start(2))
            key, after = literal(code[use.start(2) + 1:close]), code[close + 1:]
        else:
            key, after = use[1], code[use.end():]
        if not re.match(r"\s*(?:=(?!=)|\+=|-=|\+\+|--)", after):
            continue
        if key is None:
            raise ContractError(f"{name}:{line_of(code, use.start())}: writes a setting whose key is not "
                                "a string literal")
        keys.add(key)
    return sorted(keys)


CHECK_CALL = re.compile(r"\b(" + "|".join(CAPABILITY_CHECKS) + r")\s*\(")


def capability_checks(name, text):
    """The capability checks of one source file."""
    code = strip_comments(text, javascript=name.endswith((".qml", ".js")))
    checks = set()
    position = 0
    while match := CHECK_CALL.search(code, position):
        function = match[1]
        args, close = arguments(code, match.end() - 1)
        position = close + 1
        before = code[:match.start()].rstrip()
        if re.search(r"(?:\bbool|::)$", before):
            # The declaration or the definition of the check itself, whose
            # body forwards its parameters.
            body = re.match(r"\s*(?:const\s*)?\{", code[position:])
            if body:
                position = matching(code, position + body.end() - 1) + 1
            continue
        values = [literal(arg) for arg in args]
        if not args or None in values or len(args) > (2 if function == "checkHWAndSWCapability" else 1):
            raise ContractError(f"{name}:{line_of(code, match.start())}: {function} of something other than "
                                "a capability's name")
        checks.add((function, values[0], values[1] if len(values) > 1 and values[1] else None))
    return [{"file": name, "check": check, "capability": capability, "os_capability": os_capability}
            for check, capability, os_capability in sorted(checks, key=lambda c: (c[0], c[1], c[2] or ""))]


def extract(path):
    """The contract of the rpi-imager checkout at path."""
    checkout = Checkout(path)
    try:
        schema = json.loads(checkout.text(SCHEMA))
    except ValueError as error:
        raise ContractError(f"{SCHEMA} is not JSON: {error}") from None
    pages = {}
    for name in checkout.files(WIZARD, (".qml",)):
        page = Path(name)
        if page.parent.as_posix() == WIZARD and page.stem.endswith("Step"):
            pages[page.stem] = page_writes(name, checkout.text(name))
    if not pages:
        raise ContractError(f"{WIZARD} has no *Step.qml")
    checks = []
    for name in checkout.files(SOURCES, SOURCE_SUFFIXES):
        checks.extend(capability_checks(name, checkout.text(name)))
    if not checks:
        raise ContractError(f"{SOURCES} has no capability check")
    checks.sort(key=lambda c: (c["file"], c["check"], c["capability"], c["os_capability"] or ""))
    return {
        "schema": schema_enums(schema),
        "generator_keys": generator_keys(checkout.text(GENERATOR)),
        "wizard_pages": dict(sorted(pages.items())),
        "capability_checks": checks,
    }


def dumps(contract):
    """The snapshot's bytes: sorted keys, two-space indents, one newline."""
    return json.dumps(contract, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def load(path=SNAPSHOT):
    """The committed snapshot."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ContractError(f"cannot read {path}: {error}") from None


def diff(expected_text, actual_text, expected_name, actual_name):
    return "".join(difflib.unified_diff(
        expected_text.splitlines(keepends=True), actual_text.splitlines(keepends=True),
        fromfile=expected_name, tofile=actual_name,
    ))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    extract_command = commands.add_parser("extract", help="print the contract of an rpi-imager checkout")
    extract_command.add_argument("checkout", type=Path)
    extract_command.add_argument("--output", type=Path, help="write it to this file instead")
    check_command = commands.add_parser("check", help="compare a checkout's contract with the snapshot")
    check_command.add_argument("checkout", type=Path)
    check_command.add_argument("--snapshot", type=Path, default=SNAPSHOT)
    args = parser.parse_args(argv)
    try:
        text = dumps(extract(args.checkout))
        if args.command == "extract":
            if args.output:
                args.output.write_text(text, encoding="utf-8")
            else:
                sys.stdout.write(text)
            return 0
        try:
            committed = args.snapshot.read_text(encoding="utf-8")
        except OSError as error:
            raise ContractError(f"cannot read {args.snapshot}: {error}") from None
    except ContractError as error:
        print(f"imager_contract: {error}", file=sys.stderr)
        return 1
    if committed == text:
        print(f"The contract of the checkout is {args.snapshot.name}.")
        return 0
    sys.stdout.write(diff(committed, text, args.snapshot.name, "the checkout"))
    print(f"imager_contract: the checkout's contract differs from {args.snapshot.name}; if Imager's pin"
          f" changed, write it again with `extract CHECKOUT --output {args.snapshot.name}` and classify"
          " every new item in shared/imager_settings.py", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
