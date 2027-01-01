#!/usr/bin/env python3
"""The upstream revisions every pi-forge image is built from: shared/pins.json.

    pins.py get NAME.FIELD                    print one pin, for example
                                              `get ao.revision`
    pins.py check                             fail unless the NixOS flake
                                              agrees with the pins
    pins.py set-emeet-pixyd COMMIT VERSION    pin another commit of
                                              NNTin/emeet-pixyd in pins.json
                                              and flake.nix (not flake.lock)

The pins:

    ao.revision              the NNTin/ao commit the AO bundle is built from
    pi-gen.revision          the RPi-Distro/pi-gen commit (arm64 branch) that
                             builds Raspberry Pi OS
    emeet-pixyd.repository   NNTin/emeet-pixyd, the fork both image families
                             build emeet-pixyd from
    emeet-pixyd.commit       the commit of that fork they build
    emeet-pixyd.version      the version label of that commit, which
                             `emeet-pixyd --version` reports on every EMEET
                             image: `git describe --tags --always` of the
                             commit, such as v0.7.0-721-g4a4352d

The fork has no releases and gets no tags from pi-forge: the label is kept
here, and the workflow emeet-pixyd-pin.yml changes the commit and the label
together. Nix cannot read a flake input from a file, so the commit is also in
os/nixos/flake.nix and flake.lock. `check` fails when they differ.
"""
import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
PINS = ROOT / "shared/pins.json"
FLAKE = ROOT / "os/nixos/flake.nix"
EMEET_PIXYD = "NNTin/emeet-pixyd"
RPI_IMAGER = "raspberrypi/rpi-imager"

COMMIT = r"[0-9a-f]{40}"
# git describe --tags --always: a tag, a tag with the commits since it and the
# abbreviated commit, or, without any tag, the abbreviated commit alone.
LABEL = r"v\d+\.\d+\.\d+(?:-\d+-g[0-9a-f]{7,40})?|[0-9a-f]{7,40}"
# A release tag, not a prerelease.
RELEASE_TAG = r"v\d+\.\d+\.\d+"
# Every pin and what its value looks like.
FIELDS = {
    "ao": {"revision": COMMIT},
    "pi-gen": {"revision": COMMIT},
    "emeet-pixyd": {
        "repository": re.escape(EMEET_PIXYD),
        "commit": COMMIT,
        "version": LABEL,
    },
    "rpi-imager": {
        "repository": re.escape(RPI_IMAGER),
        "tag": RELEASE_TAG,
        "commit": COMMIT,
    },
}
# The one emeet-pixyd.url line of flake.nix.
FLAKE_URL = re.compile(r'^(\s*emeet-pixyd\.url\s*=\s*")([^"]*)(";)', re.M)


class PinError(Exception):
    pass


def label_commit(version):
    """The abbreviated commit a version label names, or None for a bare tag."""
    match = re.fullmatch(r"(?:.*-g)?([0-9a-f]{7,40})", version)
    return match[1] if match else None


def validate(pins, path=PINS):
    """Raise PinError unless the pins hold exactly the fields of FIELDS."""
    if not isinstance(pins, dict) or set(pins) != set(FIELDS):
        raise PinError(f"{path} must hold exactly: {', '.join(FIELDS)}")
    for name, fields in FIELDS.items():
        if not isinstance(pins[name], dict) or set(pins[name]) != set(fields):
            raise PinError(f"{path}: {name} must hold exactly: {', '.join(fields)}")
        for field, pattern in fields.items():
            value = pins[name][field]
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise PinError(f"{path}: {name}.{field} is {value!r}, expected {pattern}")
    emeet = pins["emeet-pixyd"]
    named = label_commit(emeet["version"])
    if named is not None and not emeet["commit"].startswith(named):
        raise PinError(
            f"{path}: emeet-pixyd.version {emeet['version']} names commit {named},"
            f" not emeet-pixyd.commit {emeet['commit']}"
        )
    return pins


def load(path=PINS):
    """The pins of a pins.json that has exactly the fields of FIELDS."""
    try:
        pins = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PinError(f"cannot read {path}: {error}") from error
    return validate(pins, path)


def get(pins, key):
    name, _, field = key.rpartition(".")
    if field not in FIELDS.get(name, {}):
        known = ", ".join(f"{n}.{f}" for n, fields in FIELDS.items() for f in fields)
        raise PinError(f"no pin {key!r}; the pins are: {known}")
    return pins[name][field]


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise PinError(f"cannot read {path}: {error}") from error


def flake_url(commit):
    return f"github:{EMEET_PIXYD}/{commit}"


def locked_inputs(lock_path):
    """The nodes of a flake.lock and the names its root gives its inputs."""
    try:
        lock = json.loads(read(lock_path))
        nodes = lock["nodes"]
        inputs = nodes[lock["root"]]["inputs"]
    except ValueError as error:
        raise PinError(f"{lock_path} is not JSON: {error}") from error
    except (KeyError, TypeError) as error:
        raise PinError(f"{lock_path} is not a flake.lock: it has no nodes, root or root inputs") from error
    if not isinstance(nodes, dict) or not isinstance(inputs, dict):
        raise PinError(f"{lock_path} is not a flake.lock: its nodes or root inputs are not objects")
    return nodes, inputs


def flake_problems(pins, flake=FLAKE):
    """How flake.nix and the flake.lock beside it differ from the pins.

    Raises PinError when one of the two cannot be read at all.
    """
    flake = Path(flake)
    lock_path = flake.with_name("flake.lock")
    commit = pins["emeet-pixyd"]["commit"]
    problems = []

    urls = [match[2] for match in FLAKE_URL.finditer(read(flake))]
    wanted = flake_url(commit)
    if urls != [wanted]:
        found = ", ".join(urls) or "no emeet-pixyd.url"
        problems.append(f"{flake.name} has {found}, the pins need {wanted}")

    nodes, inputs = locked_inputs(lock_path)
    node = nodes.get(inputs.get("emeet-pixyd"))
    if not isinstance(node, dict):
        node = {}
    owner, repo = EMEET_PIXYD.split("/")
    original = {"type": "github", "owner": owner, "repo": repo, "rev": commit}
    if node.get("original") != original:
        problems.append(
            f"{lock_path.name} locks emeet-pixyd from {node.get('original')}, the pins need"
            f" {original}: run `nix flake update emeet-pixyd` in {flake.parent.name}/"
        )
    locked = node.get("locked")
    if not isinstance(locked, dict):
        locked = {}
    if (locked.get("type"), locked.get("owner"), locked.get("repo"), locked.get("rev")) != (
        "github",
        owner,
        repo,
        commit,
    ):
        problems.append(f"{lock_path.name} does not lock emeet-pixyd to {EMEET_PIXYD} {commit}")
    return problems


def set_emeet_pixyd(commit, version, path=PINS, flake=FLAKE):
    """Pin COMMIT with its label VERSION in pins.json and flake.nix.

    flake.lock is left to `nix flake update emeet-pixyd`; `check` compares it
    afterwards. Nothing is written unless both files can be changed.
    """
    pins = load(path)
    pins["emeet-pixyd"] = {"repository": EMEET_PIXYD, "commit": commit, "version": version}
    validate(pins, path)
    text = read(flake)
    if len(FLAKE_URL.findall(text)) != 1:
        raise PinError(f"{flake} must have exactly one emeet-pixyd.url line")
    text = FLAKE_URL.sub(lambda match: match[1] + flake_url(commit) + match[3], text)
    Path(path).write_text(json.dumps(pins, indent=2) + "\n", encoding="utf-8")
    Path(flake).write_text(text, encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("get", help="print one pin").add_argument("key", metavar="NAME.FIELD")
    commands.add_parser("check", help="compare the NixOS flake with the pins")
    bump = commands.add_parser("set-emeet-pixyd", help="pin another NNTin/emeet-pixyd commit")
    bump.add_argument("commit", metavar="COMMIT")
    bump.add_argument("version", metavar="VERSION")
    args = parser.parse_args(argv)
    try:
        if args.command == "set-emeet-pixyd":
            set_emeet_pixyd(args.commit, args.version)
            print(f"{PINS.relative_to(ROOT)} and {FLAKE.relative_to(ROOT)} pin {EMEET_PIXYD} {args.commit} ({args.version})")
            return 0
        pins = load()
        if args.command == "get":
            print(get(pins, args.key))
            return 0
        problems = flake_problems(pins)
    except PinError as error:
        print(f"pins: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"pins: {problem}", file=sys.stderr)
    if not problems:
        print(f"{PINS.relative_to(ROOT)} is valid and {FLAKE.relative_to(ROOT)} and its lock agree with it")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
