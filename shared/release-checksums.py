#!/usr/bin/env python3
"""Write, merge and check the SHA256SUMS of a release directory.

Every line has the form `sha256sum` writes for a plain file name, so
`sha256sum -c` reads the file, and every line names its file the same way
(pi-forge#26):

    <64 lowercase hex digits><two spaces><file name>

  write [--append] DIR SUMS NAME...
      Hash DIR/NAME for each NAME and write (or append) their lines to
      DIR/SUMS.
  merge DIR SUMS PART...
      Append the lines of each checksum file DIR/PART to DIR/SUMS, which is
      created if it is missing, and remove the PART files. A name listed
      twice fails.
  check DIR SUMS [NAME...]
      Check every line of DIR/SUMS against its file, which must not be empty,
      and that DIR holds no file besides SUMS that SUMS does not list. With
      NAMEs, SUMS must list exactly these.
"""
import argparse
import hashlib
from pathlib import Path
import re
import sys

# Release asset names; no path, so the name is the same in every line.
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
LINE = re.compile(rf"([0-9a-f]{{64}})  ({NAME})")


class ChecksumError(Exception):
    pass


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def plain_name(name):
    if not re.fullmatch(NAME, name):
        raise ChecksumError(f"not a plain file name: {name!r}")
    return name


def parse(path):
    """Return the (digest, name) pairs of a checksum file, in order."""
    entries = []
    names = set()
    text = path.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        raise ChecksumError(f"{path.name}: the last line has no newline")
    for number, line in enumerate(text.splitlines(), 1):
        match = LINE.fullmatch(line)
        if not match:
            raise ChecksumError(f"{path.name}:{number}: not '<sha256>  <file name>': {line!r}")
        digest, name = match.groups()
        if name in names:
            raise ChecksumError(f"{path.name}: lists {name} twice")
        names.add(name)
        entries.append((digest, name))
    return entries


def render(entries):
    return "".join(f"{digest}  {name}\n" for digest, name in entries)


def write(directory, sums, names, append=False):
    path = directory / plain_name(sums)
    entries = parse(path) if append else []
    listed = {name for _, name in entries}
    for name in names:
        plain_name(name)
        if name == sums or name in listed:
            raise ChecksumError(f"{sums} would list {name} twice or itself")
        listed.add(name)
        entries.append((file_sha256(directory / name), name))
    path.write_text(render(entries), encoding="utf-8")


def merge(directory, sums, parts):
    path = directory / plain_name(sums)
    entries = parse(path) if path.exists() else []
    listed = {name for _, name in entries}
    for part in parts:
        if plain_name(part) == sums:
            raise ChecksumError(f"cannot merge {sums} into itself")
        for digest, name in parse(directory / part):
            if name in listed:
                raise ChecksumError(f"{name} is listed in {sums} and {part}")
            listed.add(name)
            entries.append((digest, name))
    path.write_text(render(entries), encoding="utf-8")
    for part in parts:
        (directory / part).unlink()


def check(directory, sums, expected=None):
    entries = parse(directory / plain_name(sums))
    listed = {name for _, name in entries}
    for digest, name in entries:
        path = directory / name
        if not path.is_file():
            raise ChecksumError(f"{sums} lists {name}, which is missing")
        if path.stat().st_size == 0:
            raise ChecksumError(f"{name} is empty")
        if file_sha256(path) != digest:
            raise ChecksumError(f"{name} does not match its line in {sums}")
    unlisted = sorted(
        path.name for path in directory.iterdir()
        if path.name != sums and path.name not in listed
    )
    if unlisted:
        raise ChecksumError(f"{sums} does not list: {', '.join(unlisted)}")
    if expected is not None and listed != set(expected):
        missing = sorted(set(expected) - listed)
        extra = sorted(listed - set(expected))
        raise ChecksumError(
            f"{sums} lists the wrong files; missing: {', '.join(missing) or 'none'}; "
            f"unexpected: {', '.join(extra) or 'none'}"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("write", "merge", "check"):
        sub = commands.add_parser(command)
        sub.add_argument("directory", type=Path)
        sub.add_argument("sums")
        sub.add_argument("names", nargs="*" if command == "check" else "+")
        if command == "write":
            sub.add_argument("--append", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "write":
            write(args.directory, args.sums, args.names, args.append)
        elif args.command == "merge":
            merge(args.directory, args.sums, args.names)
        else:
            check(args.directory, args.sums, args.names or None)
    except (ChecksumError, OSError, UnicodeDecodeError) as error:
        print(f"release-checksums: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
