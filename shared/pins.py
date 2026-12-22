#!/usr/bin/env python3
"""The upstream revisions every pi-forge image is built from: shared/pins.json.

    pins.py get NAME.FIELD   print one pin, for example `get ao.revision`
    pins.py check            fail unless the NixOS flake agrees with the pins

The pins:

    ao.revision                      the NNTin/ao commit the AO bundle is
                                     built from
    pi-gen.revision                  the RPi-Distro/pi-gen commit (arm64
                                     branch) that builds Raspberry Pi OS
    emeet-pixyd.version              the LarsArtmann/emeet-pixyd release tag
    emeet-pixyd.linux_arm64_sha256   the SHA-256 of that release's
                                     emeet-pixyd_linux_arm64.tar.gz, from its
                                     checksums.txt

Nix cannot read a flake input from a file, so the emeet-pixyd version is also
in os/nixos/flake.nix and flake.lock. `check` fails when they differ.
"""
import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
PINS = ROOT / "shared/pins.json"
FLAKE = ROOT / "os/nixos/flake.nix"
EMEET_PIXYD = "LarsArtmann/emeet-pixyd"

COMMIT = r"[0-9a-f]{40}"
# Every pin and what its value looks like.
FIELDS = {
    "ao": {"revision": COMMIT},
    "pi-gen": {"revision": COMMIT},
    "emeet-pixyd": {
        "version": r"v\d+\.\d+\.\d+",
        "linux_arm64_sha256": r"[0-9a-f]{64}",
    },
}


class PinError(Exception):
    pass


def load(path=PINS):
    """The pins of a pins.json that has exactly the fields of FIELDS."""
    try:
        pins = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PinError(f"cannot read {path}: {error}") from error
    if not isinstance(pins, dict) or set(pins) != set(FIELDS):
        raise PinError(f"{path} must hold exactly: {', '.join(FIELDS)}")
    for name, fields in FIELDS.items():
        if not isinstance(pins[name], dict) or set(pins[name]) != set(fields):
            raise PinError(f"{path}: {name} must hold exactly: {', '.join(fields)}")
        for field, pattern in fields.items():
            value = pins[name][field]
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise PinError(f"{path}: {name}.{field} is {value!r}, expected {pattern}")
    return pins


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
    version = pins["emeet-pixyd"]["version"]
    problems = []

    urls = re.findall(r'^\s*emeet-pixyd\.url\s*=\s*"([^"]*)";', read(flake), re.M)
    wanted = f"github:{EMEET_PIXYD}/{version}"
    if urls != [wanted]:
        found = ", ".join(urls) or "no emeet-pixyd.url"
        problems.append(f"{flake.name} has {found}, the pins need {wanted}")

    nodes, inputs = locked_inputs(lock_path)
    node = nodes.get(inputs.get("emeet-pixyd"))
    if not isinstance(node, dict):
        node = {}
    owner, repo = EMEET_PIXYD.split("/")
    original = {"type": "github", "owner": owner, "repo": repo, "ref": version}
    if node.get("original") != original:
        problems.append(
            f"{lock_path.name} locks emeet-pixyd from {node.get('original')}, the pins need"
            f" {original}: run `nix flake update emeet-pixyd` in {flake.parent.name}/"
        )
    locked = node.get("locked")
    if not isinstance(locked, dict):
        locked = {}
    if (locked.get("owner"), locked.get("repo")) != (owner, repo) or not re.fullmatch(
        COMMIT, str(locked.get("rev"))
    ):
        problems.append(f"{lock_path.name} does not lock emeet-pixyd to a commit of {EMEET_PIXYD}")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("get", help="print one pin").add_argument("key", metavar="NAME.FIELD")
    commands.add_parser("check", help="compare the NixOS flake with the pins")
    args = parser.parse_args(argv)
    try:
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
