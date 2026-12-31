#!/usr/bin/env python3
"""The image identity: which pi-forge image a system runs (pi-forge#89).

Every image, of both families and for both boards, has /etc/pi-forge/image.json:

    {"built": "2026-12-31T02:41:07Z", "commit": "<40 hex digits>",
     "name": "pi-forge-nixos-ao-rpi4", "release": "nightly"}

  name     the image, as its release asset is named without .img.xz
  release  the release it was built for: a v* tag, such as v0.4.0 (v0.0.0-test
           for a test run), or nightly
  commit   the pi-forge commit it was built from
  built    when its build started, in UTC

It is the same for every device that runs the image: it holds nothing of a
device, and nothing else. The device's agent reports it to the network install
server, whose control page shows name, release and commit (netinstall/README.md).

    image_identity.py write FILE --name NAME --release RELEASE --commit COMMIT --built TIME
        Write the identity of an image to FILE; the image build calls it.
    image_identity.py check FILE [--root ROOT] [--name NAME] [--release RELEASE] [--commit COMMIT]
        Check that FILE is an identity, and that it has the values given.
        With --root, FILE is a path inside the file system mounted at ROOT,
        and its symbolic links are followed inside ROOT, as the image would
        follow them: a NixOS image's /etc links into its Nix store.
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys

PATH = "/etc/pi-forge/image.json"
FIELDS = ("built", "commit", "name", "release")

# The images of os/raspios/matrix.json and os/nixos/matrix.json, and the
# NixOS base images, which the flake builds but no release has.
NAME = re.compile(r"pi-forge-(ao|emeet)|pi-forge-nixos-(base|ao|emeet)-rpi[34]")
# A release tag of images.yml: vX.Y.Z of a release, v0.0.0-test of a run that
# publishes nothing, or the rolling nightly prerelease.
RELEASE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?|nightly")
COMMIT = re.compile(r"[0-9a-f]{40}")
BUILT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
# The symbolic links followed inside a root before giving up.
MAX_LINKS = 40


class IdentityError(Exception):
    pass


def validate(value):
    """The identity as a dict, or IdentityError naming the field at fault."""
    if not isinstance(value, dict):
        raise IdentityError("the identity is not a JSON object")
    if set(value) != set(FIELDS):
        extra = sorted(set(value) - set(FIELDS))
        missing = sorted(set(FIELDS) - set(value))
        parts = ([f"unknown fields: {', '.join(extra)}"] if extra else []) + (
            [f"missing fields: {', '.join(missing)}"] if missing else [])
        raise IdentityError(f"the identity has exactly {', '.join(FIELDS)}; {'; '.join(parts)}")
    for name, pattern, wanted in (
        ("name", NAME, "a pi-forge image name"),
        ("release", RELEASE, "a v* release tag or nightly"),
        ("commit", COMMIT, "a commit of 40 lower-case hex digits"),
        ("built", BUILT, "a UTC time such as 2026-12-31T02:41:07Z"),
    ):
        if not isinstance(value[name], str) or not pattern.fullmatch(value[name]):
            raise IdentityError(f"{name} is not {wanted}: {value[name]!r}")
    try:
        datetime.strptime(value["built"], "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise IdentityError(f"built is not a valid time: {value['built']!r}") from None
    return dict(value)


def text(identity):
    """The file's content: one line of JSON with sorted keys."""
    return json.dumps(validate(identity), sort_keys=True) + "\n"


def parse(content):
    try:
        value = json.loads(content)
    except ValueError as error:
        raise IdentityError(f"the identity is not JSON: {error}") from None
    return validate(value)


def in_root(root, path):
    """The real path of path (absolute, inside the file system at root),
    following its links as the system at root would: an absolute target is
    inside root too, and .. never leaves it."""
    root = Path(root)
    pending = list(PurePosixPath(path).parts[1:])
    resolved = PurePosixPath("/")
    links = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            resolved = resolved.parent
            continue
        candidate = resolved / part
        host = root / candidate.relative_to("/")
        if host.is_symlink():
            links += 1
            if links > MAX_LINKS:
                raise IdentityError(f"{path}: too many symbolic links")
            target = PurePosixPath(os.readlink(host))
            if target.is_absolute():
                resolved = PurePosixPath("/")
            pending = list(target.parts[1:] if target.is_absolute() else target.parts) + pending
            continue
        resolved = candidate
    return root / resolved.relative_to("/")


def check_file(path, root=None, **expected):
    """The identity in the file, which must be a regular file that only its
    owner may write; IdentityError when it isn't, or when a field differs
    from expected."""
    host = in_root(root, path) if root is not None else Path(path)
    try:
        status = host.stat()
    except FileNotFoundError:
        raise IdentityError(f"{path} is missing") from None
    if not stat.S_ISREG(status.st_mode):
        raise IdentityError(f"{path} is not a regular file")
    if status.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or not status.st_mode & stat.S_IROTH:
        raise IdentityError(f"{path} has mode {stat.S_IMODE(status.st_mode):04o}: it must be readable by everyone "
                            "and writable by its owner only")
    identity = parse(host.read_text(encoding="utf-8"))
    for name, value in expected.items():
        if value is not None and identity[name] != value:
            raise IdentityError(f"{path}: {name} is {identity[name]!r}, expected {value!r}")
    return identity


def main(argv):
    parser = argparse.ArgumentParser(description="Write or check a pi-forge image identity.")
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("write", help="write the identity of an image")
    write.add_argument("file", type=Path)
    check = commands.add_parser("check", help="check an identity file")
    check.add_argument("file")
    check.add_argument("--root", type=Path)
    for name, command in (("name", write), ("release", write), ("commit", write), ("built", write),
                          ("name", check), ("release", check), ("commit", check)):
        command.add_argument(f"--{name}", required=command is write)
    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "write":
            content = text({name: getattr(arguments, name) for name in FIELDS})
            arguments.file.write_text(content, encoding="utf-8")
            arguments.file.chmod(0o644)
            print(f"wrote {arguments.file}: {content.strip()}")
        else:
            identity = check_file(arguments.file, arguments.root, name=arguments.name,
                                  release=arguments.release, commit=arguments.commit)
            print(f"ok: {arguments.file} is the identity of {identity['name']} {identity['release']}, "
                  f"commit {identity['commit']}, built {identity['built']}")
    except (IdentityError, OSError) as error:
        print(f"image_identity: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
