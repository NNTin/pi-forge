#!/usr/bin/env python3
"""Run shellcheck on the shell of the images: scripts and workflow steps.

    python3 shared/lint-shell.py

It checks:

  - every shell script in os/, shared/ and netinstall/: each file that ends in .sh or
    starts with a sh or bash shebang, with `shellcheck -x`;
  - the `run:` script of every step of the workflows and composite actions
    (.github/workflows/, .github/actions/, os/*/actions/), as bash.

A step's script must not contain a `${{ }}` expression: the step passes the
value in `env:`, so that the script is plain bash, which shellcheck can read
and the tests can run. The agent skills have their own check
(.github/scripts/check-skills).
"""
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workflow_steps  # noqa: E402

ROOT = workflow_steps.ROOT
SHEBANG = re.compile(rb"#!\s*(/usr/bin/env\s+)?(\S*/)?(ba)?sh(\s|$)")


def shell_scripts(root=ROOT):
    """The shell scripts in os/, shared/ and netinstall/, relative to the root."""
    scripts = []
    for top in ("os", "shared", "netinstall"):
        for path in sorted((root / top).rglob("*")):
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                first = stream.readline()
            if path.suffix == ".sh" or SHEBANG.match(first):
                scripts.append(path.relative_to(root))
    return scripts


def lint_scripts(shellcheck, root=ROOT):
    """Whether shellcheck accepts every script; it prints what it finds."""
    scripts = shell_scripts(root)
    if not scripts:
        print("lint-shell: no shell scripts in os/ or shared/", file=sys.stderr)
        return False
    print(f"shellcheck -x on {len(scripts)} scripts", flush=True)
    return subprocess.run([shellcheck, "-x", *map(str, scripts)], cwd=root).returncode == 0


def lint_steps(shellcheck, root=ROOT):
    """Whether shellcheck accepts the script of every step."""
    steps = [step for path in workflow_steps.step_files(root) for step in workflow_steps.steps(path)]
    if not steps:
        print("lint-shell: no workflow or action steps found", file=sys.stderr)
        return False
    print(f"shellcheck on {len(steps)} workflow and action steps", flush=True)
    clean = True
    for step in steps:
        where = f"{step.path.relative_to(root)}:{step.line}: step {step.name!r}"
        if "${{" in step.script:
            print(f"{where}: pass the expression in env:, not in the script")
            clean = False
            continue
        result = subprocess.run(
            [shellcheck, "--shell=bash", "-"], input=step.script, capture_output=True, text=True
        )
        if result.returncode:
            print(f"{where}:\n{result.stdout}{result.stderr}")
            clean = False
    return clean


def main():
    shellcheck = shutil.which("shellcheck")
    if not shellcheck:
        print("lint-shell: shellcheck not found", file=sys.stderr)
        return 1
    subprocess.run([shellcheck, "--version"], check=True)
    # Both run, so that one report lists everything.
    results = [lint_scripts(shellcheck), lint_steps(shellcheck)]
    if not all(results):
        return 1
    print("shellcheck: clean.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
