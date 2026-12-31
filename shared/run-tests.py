#!/usr/bin/env python3
"""Run every Python unit test of the images: those in shared/, os/*/ and
netinstall/.

    python3 shared/run-tests.py

Each directory that holds test_*.py files runs in a Python of its own, with
that directory as the import path, as `python3 -m unittest discover -s
DIRECTORY` would run it: the tests of a directory import each other by name.
The tests of shared/, os/nixos
and netinstall/ need PyYAML, those of netinstall/server, netinstall/control, netinstall/agent and
os/raspios also cryptography;
those of the chart also need helm, and skip without it. The website's tests are in site/ and run
with the website (see README.md).
"""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
PATTERN = "test_*.py"


def test_directories(root=ROOT):
    """Every directory with tests in shared/, os/*/ and netinstall/, at any depth."""
    tops = [
        root / "shared",
        *sorted(path for path in (root / "os").glob("*") if path.is_dir()),
        root / "netinstall",
    ]
    return sorted({test.parent for top in tops for test in top.rglob(PATTERN)})


def run(directory):
    """Whether the tests of the directory passed."""
    command = [sys.executable, "-m", "unittest", "discover", "-s", str(directory), "-t", str(directory), "-p", PATTERN]
    return subprocess.run(command).returncode == 0


def main():
    directories = test_directories()
    failed = []
    for directory in directories:
        print(f"\n=== {directory.relative_to(ROOT)}", flush=True)
        if not run(directory):
            failed.append(str(directory.relative_to(ROOT)))
    print()
    if not directories:
        print(f"No {PATTERN} in shared/, os/*/ or netinstall/.")
        return 1
    if failed:
        print(f"Failed: {', '.join(failed)}")
        return 1
    print(f"All tests passed in {len(directories)} directories.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
