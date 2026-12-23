"""The agent skills workflow: when it runs, what it may do, what it checks."""
from pathlib import Path
import re
import subprocess
import unittest

from test_workflow import parse_yaml, writable

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github/workflows"
WORKFLOW = WORKFLOWS / "skills.yml"
CHECK = ROOT / ".github/scripts/check-skills"
SETUP_SHELLCHECK = ROOT / ".github/actions/setup-shellcheck/action.yml"


class SkillsWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW.read_text(encoding="utf-8")
        cls.workflow = parse_yaml(cls.source)
        cls.jobs = cls.workflow["jobs"]
        cls.job = cls.jobs["test"]
        cls.runs = [s["run"] for s in cls.job["steps"] if "run" in s]

    def test_runs_on_every_pull_request_and_push_to_main(self):
        # No path filter: the tests read files outside skills/.
        self.assertEqual(
            self.workflow["on"],
            {"pull_request": None, "push": {"branches": ["main"]}},
        )

    def test_can_write_nothing_and_uses_no_secrets(self):
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        for name, job in self.jobs.items():
            with self.subTest(job=name):
                self.assertEqual(writable(self.workflow, job), set())
        self.assertNotIn("secrets.", self.source)

    def test_actions_are_pinned_like_the_other_workflows(self):
        others = {
            m[1]
            for path in WORKFLOWS.glob("*.yml") if path != WORKFLOW
            for m in re.finditer(
                r"uses: (\S+)", path.read_text(encoding="utf-8")
            )
        }
        uses = [s["uses"] for s in self.job["steps"] if "uses" in s]
        self.assertTrue(uses)
        for action in uses:
            # An action of this repository is the checked-out commit's.
            if action.startswith("./"):
                continue
            with self.subTest(action=action):
                self.assertIn(action, others)

    def test_installs_the_pinned_official_shellcheck(self):
        # With the action the image checks use too (shared/lint-shell.py).
        self.assertIn(
            {"uses": "./.github/actions/setup-shellcheck"}, self.job["steps"]
        )
        action = parse_yaml(SETUP_SHELLCHECK.read_text(encoding="utf-8"))
        (step,) = action["runs"]["steps"]
        env, install = step["env"], step["run"]
        self.assertEqual(env["SHELLCHECK_VERSION"], "0.12.0")
        self.assertRegex(env["SHELLCHECK_SHA256"], r"^[0-9a-f]{64}$")
        self.assertIn(
            "https://github.com/koalaman/shellcheck/releases/download/"
            "v$SHELLCHECK_VERSION/",
            install,
        )
        # The archive is verified before it is unpacked, and the binary must
        # report the pinned version.
        self.assertLess(install.index("sha256sum -c"), install.index("tar "))
        self.assertIn('grep -qx "version: $SHELLCHECK_VERSION"', install)
        self.assertIn('>>"$GITHUB_PATH"', install)
        self.assertNotRegex(self.source, r"apt(-get)? install")

    def test_runs_every_check(self):
        self.assertEqual(
            [r for r in self.runs if r.startswith(".github/scripts/")],
            [f".github/scripts/check-skills {c}"
             for c in ("tools", "shellcheck", "tests")],
        )


class SkillScriptsTest(unittest.TestCase):
    """check-skills finds every shell script of every skill."""

    def test_lists_every_shell_script_under_skills(self):
        listed = subprocess.run(
            [CHECK, "scripts"], check=True, capture_output=True, text=True
        ).stdout.splitlines()

        expected = []
        for path in sorted((ROOT / "skills").rglob("*")):
            if not path.is_file():
                continue
            with path.open("rb") as f:
                first = f.readline().decode("utf-8", "replace").split()
            interpreter = first[1:2] if first[:1] == ["#!/usr/bin/env"] else first[:1]
            if path.suffix == ".sh" or interpreter in (
                ["#!/bin/sh"], ["#!/bin/bash"], ["sh"], ["bash"],
            ):
                expected.append(str(path.relative_to(ROOT)))
        self.assertEqual(sorted(listed), sorted(expected))

        # Extensionless scripts, test runners and fakes are covered; a Perl
        # helper is not.
        for name in (
            "skills/emeet-pixy-camera/scripts/tunnel",
            "skills/emeet-pixy-camera/tests/fake-bin/ssh",
            "skills/pi-forge-release/scripts/verify-release",
            "skills/pi-forge-release/tests/fake-bin/gh",
        ):
            self.assertIn(name, listed)
        for run in (ROOT / "skills").glob("*/tests/run.sh"):
            self.assertIn(str(run.relative_to(ROOT)), listed)
        self.assertNotIn("skills/emeet-pixy-camera/tests/fake-tunnel.pl", listed)


if __name__ == "__main__":
    unittest.main()
