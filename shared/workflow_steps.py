"""The `run:` scripts of our workflows and composite actions.

    steps(PATH)              every step of the file that runs a script
    step_script(PATH, NAME)  the script of the step with that name
    job_block(PATH, JOB)     the lines of a job of a workflow

The tests run the scripts as the jobs would, and shared/lint-shell.py passes
them to shellcheck. The standard library has no YAML parser, so this reads
the block style our files are written in: a step is a list item, its `name:`
and `run:` are keys of that item, and a script is one line, a literal block
(`run: |`) or a folded block (`run: >-`).
"""
from pathlib import Path
import re
import textwrap
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / ".github/workflows/images.yml"
BUILD_OS = ROOT / ".github/workflows/build-os.yml"
OSES = ("raspios", "nixos")
ACTIONS = ("check", "build", "verify", "package")

ITEM = re.compile(r"( *)- ")
KEY = re.compile(r"( *(?:- )?)([\w-]+):(?: (.*))?")
BLOCK = re.compile(r"[|>][-+]?")


class Step(NamedTuple):
    path: Path
    line: int      # of `run:`, counted from 1
    name: str      # "" for a step without `name:`
    script: str


def action(os, name):
    """The composite action NAME of an OS."""
    return ROOT / f"os/{os}/actions/{name}/action.yml"


def step_files(root=ROOT):
    """Every workflow and composite action of the repository."""
    return sorted([
        *root.glob(".github/workflows/*.yml"),
        *root.glob(".github/actions/*/action.yml"),
        *root.glob("os/*/actions/*/action.yml"),
    ])


def indent(line):
    return len(line) - len(line.lstrip(" "))


def steps(path):
    """The steps of a workflow or composite action that have a `run:`."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    items = []    # every list item: its name and, if it has one, its script
    keys = None   # the indentation of the keys of the list item being read
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        start = ITEM.match(line)
        if start:
            keys = len(start[0])
            items.append({})
        match = KEY.fullmatch(line)
        if not match:
            continue
        key_indent, key, value = len(match[1]), match[2], match[3] or ""
        number = i
        body = None
        if BLOCK.fullmatch(value):
            # The block ends at the first line that is not indented deeper.
            while i < len(lines) and (not lines[i].strip() or indent(lines[i]) > key_indent):
                i += 1
            body = lines[number:i]
        if key_indent != keys:
            continue
        if key == "name":
            items[-1]["name"] = value
        elif key == "run":
            if body is None:
                script = value
            elif value.startswith(">"):
                script = " ".join(text.strip() for text in body if text.strip())
            else:
                script = textwrap.dedent("\n".join(body)).rstrip("\n")
            items[-1].update(line=number, script=script + "\n")
    return [
        Step(Path(path), item["line"], item.get("name", ""), item["script"])
        for item in items if "script" in item
    ]


def step_script(path, name):
    """The script of the one step of the file that has this name."""
    scripts = [step.script for step in steps(path) if step.name == name]
    if len(scripts) != 1:
        raise LookupError(f"{Path(path).name}: {len(scripts)} steps named {name!r} run a script")
    return scripts[0]


def job_block(path, job):
    """The lines of a job of a workflow, as one string."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    start = lines.index(f"  {job}:")
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"  \S", lines[i])), len(lines))
    return "\n".join(lines[start:end])
