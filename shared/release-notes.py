#!/usr/bin/env python3
"""Check and compose the body of a pi-forge release from releases/.

The notes of a release are written in DIR/<tag>.md and merged before the tag
is pushed (pi-forge#27). The release body is that file followed by
DIR/common.md, the text every release carries: the list of images, the EMEET
camera page tip, flashing and verification, and the hardware-validation line.

A notes file holds level-2 sections, starting with its first line:

    ## Image changes            required, at least one "- " item
    ## Removed                  optional
    ## Pinned revisions         required, at least one "- " item
    ## Misc (no image impact)   optional

Every section has some text, no heading appears twice, and none repeats a
heading of common.md. Other headings are allowed. The notes cannot name the
commit they are part of, so the body gets the line

    - Release commit [`<short>`](https://github.com/<repo>/commit/<sha>)

as the first item of "Pinned revisions". Notes that already have a "Release
commit" item (written after the tag, such as v0.3.0) must name exactly that
commit, and then nothing is added.

  check DIR
      Check common.md and every notes file in DIR. DIR holds only common.md
      and vX.Y.Z.md files.
  check DIR REPO TAG COMMIT
      Check common.md and the notes of TAG, released from COMMIT of REPO.
  compose DIR REPO TAG COMMIT OUT
      Check as above and write the release body to OUT.
  nightly DIR OUT --repo REPO --branch BRANCH --commit COMMIT --date DATE
          [--since TAG --log LOG]
      Write the body of the rolling nightly prerelease (pi-forge#41) to OUT.
      It has no notes file: it names COMMIT, the head of BRANCH, and the
      build DATE (YYYY-MM-DD), says that the build is untested and
      unversioned, and lists the commits since TAG, the newest vX.Y.Z
      release. LOG holds those commits, newest first, one per line as
      `git log --format='%H %s'` writes them. common.md follows.
"""
import argparse
from pathlib import Path
import re
import sys

COMMON = "common.md"
TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
COMMIT = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
HEADING = re.compile(r"(#{1,6})\s+(.*?)\s*#*\s*")
FENCE = re.compile(r"\s{0,3}(```|~~~)")
ITEM = re.compile(r"- \S")
REQUIRED = ("Image changes", "Pinned revisions")
PINS = "Pinned revisions"
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
LOG_LINE = re.compile(r"([0-9a-f]{40}) (.*)")
NIGHTLY = "nightly"
RELEASE_COMMIT = re.compile(
    r"- Release commit \[`([0-9a-f]{7,40})`\]"
    r"\(https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/commit/([0-9a-f]{40})\)"
)
SKILL = "skills/pi-forge-release/SKILL.md"


class NotesError(Exception):
    pass


def release_commit_item(repo, commit):
    return f"- Release commit [`{commit[:7]}`](https://github.com/{repo}/commit/{commit})"


def read(path):
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise NotesError(f"{path} does not exist") from None
    text = text.replace("\r\n", "\n")
    if not text.strip():
        raise NotesError(f"{path} is empty")
    return text


def sections(path, text):
    """Split TEXT into (heading, line index, body lines) at its level-2 headings.

    Lines inside fenced code blocks are never headings. The text must start
    with a level-2 heading, and no level-1 heading may appear: the release
    has a title of its own.
    """
    result = []
    fence = None
    for index, line in enumerate(text.rstrip("\n").split("\n")):
        number = index + 1
        match = FENCE.match(line)
        if match:
            fence = None if fence == match[1] else fence or match[1]
        heading = None if fence or match else HEADING.fullmatch(line)
        if heading and len(heading[1]) == 1:
            raise NotesError(f"{path}:{number}: no level-1 heading; the release has a title: {line!r}")
        if heading and len(heading[1]) == 2:
            result.append((heading[2], index, []))
        elif result:
            result[-1][2].append(line)
        elif line.strip():
            raise NotesError(f"{path}:{number}: text before the first '## ' heading: {line!r}")
    if fence:
        raise NotesError(f"{path}: a code block is not closed")
    names = [name for name, _, _ in result]
    for name in names:
        if names.count(name) > 1:
            raise NotesError(f"{path}: the section {name!r} appears twice")
    for name, _, body in result:
        if not any(line.strip() for line in body):
            raise NotesError(f"{path}: the section {name!r} is empty")
    return result


def load_common(directory):
    path = directory / COMMON
    text = read(path)
    return text, [name for name, _, _ in sections(path, text)]


def check_notes(path, reserved, repo=None, commit=None):
    """Return the notes text, with the release commit item if REPO is given."""
    text = read(path)
    parts = {name: (index, body) for name, index, body in sections(path, text)}
    names = list(parts)
    for name in names:
        if name in reserved:
            raise NotesError(f"{path}: the section {name!r} is part of {COMMON}, which every release carries")
    for name in REQUIRED:
        if name not in names:
            raise NotesError(f"{path}: the section '## {name}' is missing")
        if not any(ITEM.match(line) for line in parts[name][1]):
            raise NotesError(f"{path}: the section '## {name}' has no '- ' item")
    start, pins = parts[PINS]
    named = [line for line in pins if line.startswith("- Release commit")]
    if len(named) > 1:
        raise NotesError(f"{path}: '## {PINS}' names the release commit twice")
    for line in named:
        match = RELEASE_COMMIT.fullmatch(line)
        if not match or not match[3].startswith(match[1]):
            raise NotesError(f"{path}: not {release_commit_item('OWNER/REPO', '<sha>')!r}: {line!r}")
        if repo is not None and (match[2], match[3]) != (repo, commit):
            raise NotesError(
                f"{path}: names the release commit {match[2]}@{match[3]}, but {repo}@{commit} "
                f"is released; leave the line out, the workflow adds it"
            )
    if repo is None or named:
        return text
    # Insert the release commit before the first item of Pinned revisions.
    lines = text.rstrip("\n").split("\n")
    first = next(i for i in range(start + 1, len(lines)) if ITEM.match(lines[i]))
    lines.insert(first, release_commit_item(repo, commit))
    return "\n".join(lines) + "\n"


def notes_path(directory, tag):
    if not TAG.fullmatch(tag):
        raise NotesError(f"{tag!r} is not a release tag vX.Y.Z")
    return directory / f"{tag}.md"


def release_arguments(repo, tag, commit):
    if not REPO.fullmatch(repo):
        raise NotesError(f"{repo!r} is not OWNER/REPO")
    if not COMMIT.fullmatch(commit):
        raise NotesError(f"{commit!r} is not a full commit SHA")
    if not TAG.fullmatch(tag):
        raise NotesError(f"{tag!r} is not a release tag vX.Y.Z")


def compose(directory, repo, tag, commit):
    """Return the release body of TAG."""
    release_arguments(repo, tag, commit)
    common, reserved = load_common(directory)
    path = notes_path(directory, tag)
    if not path.is_file():
        raise NotesError(
            f"no release notes for {tag}: {path} does not exist at this commit. "
            f"Write them and merge them before pushing the tag ({SKILL}); "
            f"no release is published without them"
        )
    notes = check_notes(path, reserved, repo, commit)
    return notes.rstrip("\n") + "\n\n" + common.rstrip("\n") + "\n"


def commit_link(repo, commit):
    return f"[`{commit[:7]}`](https://github.com/{repo}/commit/{commit})"


def read_log(path):
    """Return the (commit, subject) pairs of a `git log --format='%H %s'` file."""
    entries = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        match = LOG_LINE.fullmatch(line)
        if not match:
            raise NotesError(f"{path}:{number}: not '<full commit SHA> <subject>': {line!r}")
        entries.append((match[1], match[2].strip()))
    return entries


def nightly(directory, repo, branch, commit, date, since=None, log=()):
    """Return the release body of the nightly prerelease of COMMIT.

    LOG holds the (commit, subject) pairs since SINCE, the newest vX.Y.Z
    release; without SINCE there is none yet and LOG must be empty.
    """
    if not REPO.fullmatch(repo):
        raise NotesError(f"{repo!r} is not OWNER/REPO")
    if not BRANCH.fullmatch(branch):
        raise NotesError(f"{branch!r} is not a branch name")
    if not COMMIT.fullmatch(commit):
        raise NotesError(f"{commit!r} is not a full commit SHA")
    if not DATE.fullmatch(date):
        raise NotesError(f"{date!r} is not a date YYYY-MM-DD")
    if since is not None and not TAG.fullmatch(since):
        raise NotesError(f"{since!r} is not a release tag vX.Y.Z")
    if since is None and log:
        raise NotesError("commits are listed only since a vX.Y.Z release")
    common, reserved = load_common(directory)
    build = "Nightly build"
    changes = f"Changes since {since}" if since else "Changes"
    for name in (build, changes):
        if name in reserved:
            raise NotesError(f"the nightly section {name!r} is also a section of {COMMON}")
    lines = [
        f"## {build}",
        "",
        f"An automatic build of {commit_link(repo, commit)}, the head of `{branch}`, "
        f"built on {date}. It is untested and unversioned: the workflow checked "
        f"the images as it does for a release, but no one has tested them, and "
        f"it is not a pi-forge release. The next nightly build replaces it, "
        f"assets and tag included. For a versioned release, use the newest "
        f"vX.Y.Z release.",
        "",
        f"## {changes}",
        "",
    ]
    if since is None:
        lines.append("There is no vX.Y.Z release yet.")
    else:
        lines.append(
            f"Commits after [{since}](https://github.com/{repo}/releases/tag/{since}), "
            f"newest first ([compare](https://github.com/{repo}/compare/{since}...{commit})):"
        )
        lines.append("")
        lines.extend(f"- {commit_link(repo, sha)} {subject}".rstrip() for sha, subject in log)
        if not log:
            lines.append(f"- None: this build is the commit of {since}.")
    return "\n".join(lines) + "\n\n" + common.rstrip("\n") + "\n"


def check_all(directory):
    """Check common.md and every notes file; return the tags checked."""
    _, reserved = load_common(directory)
    tags = []
    for path in sorted(directory.iterdir()):
        if path.name == COMMON:
            continue
        if not (path.is_file() and path.suffix == ".md" and TAG.fullmatch(path.stem)):
            raise NotesError(f"{path}: {directory} holds only {COMMON} and vX.Y.Z.md notes files")
        check_notes(path, reserved)
        tags.append(path.stem)
    return tags


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check")
    check.add_argument("directory", type=Path)
    check.add_argument("release", nargs="*", metavar="REPO TAG COMMIT")
    write = commands.add_parser("compose")
    write.add_argument("directory", type=Path)
    write.add_argument("repo")
    write.add_argument("tag")
    write.add_argument("commit")
    write.add_argument("out", type=Path)
    rolling = commands.add_parser(NIGHTLY)
    rolling.add_argument("directory", type=Path)
    rolling.add_argument("out", type=Path)
    for option in ("repo", "branch", "commit", "date"):
        rolling.add_argument(f"--{option}", required=True)
    rolling.add_argument("--since", help="the newest vX.Y.Z release, if there is one")
    rolling.add_argument("--log", type=Path, help="the commits since --since, as git log --format='%%H %%s'")
    args = parser.parse_args(argv)
    if args.command == NIGHTLY and (args.since is None) != (args.log is None):
        parser.error("nightly takes --since and --log together")
    if args.command == "check" and len(args.release) not in (0, 3):
        parser.error("check takes DIR, or DIR REPO TAG COMMIT")
    try:
        if args.command == NIGHTLY:
            log = read_log(args.log) if args.log else ()
            body = nightly(args.directory, args.repo, args.branch, args.commit, args.date, args.since, log)
            args.out.write_text(body, encoding="utf-8")
        elif args.command == "compose":
            args.out.write_text(compose(args.directory, args.repo, args.tag, args.commit), encoding="utf-8")
        elif args.release:
            repo, tag, commit = args.release
            compose(args.directory, repo, tag, commit)
            print(f"release-notes: {notes_path(args.directory, tag)} is valid")
        else:
            tags = check_all(args.directory)
            print(f"release-notes: {COMMON} and {len(tags)} notes file(s) are valid: {' '.join(tags) or '-'}")
    except (NotesError, OSError, UnicodeDecodeError) as error:
        print(f"release-notes: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
