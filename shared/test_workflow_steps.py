"""shared/workflow_steps.py: reading the scripts of workflows and actions."""
from pathlib import Path
import re
import tempfile
import unittest

import workflow_steps
from workflow_steps import Step, step_script, steps

SAMPLE = """\
name: Sample
on:
  schedule:
    - cron: '1 2 * * *'
jobs:
  first:
    name: Not a step
    if: >-
      a &&
      b
    steps:
      - uses: actions/checkout@v7
      - name: One line
        run: echo one
      - name: A block
        env:
          TEXT: |
            - name: Not a step
              run: not a script
        run: |
          set -euo pipefail
          if true; then
            echo block

          fi
      - id: unnamed
        run: echo unnamed
  second:
    steps:
      - name: Folded
        working-directory: somewhere
        run: >-
          nix build
          .#one
          .#two
      - run: echo first-key
        name: Named afterwards
"""


class StepsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "sample.yml"
        self.path.write_text(SAMPLE, encoding="utf-8")

    def test_reads_every_script_with_its_step_and_line(self):
        self.assertEqual(
            steps(self.path),
            [
                Step(self.path, 14, "One line", "echo one\n"),
                Step(self.path, 20, "A block", "set -euo pipefail\nif true; then\n  echo block\n\nfi\n"),
                Step(self.path, 27, "", "echo unnamed\n"),
                Step(self.path, 32, "Folded", "nix build .#one .#two\n"),
                Step(self.path, 36, "Named afterwards", "echo first-key\n"),
            ],
        )
        for step in steps(self.path):
            self.assertRegex(SAMPLE.splitlines()[step.line - 1], r"^\s*(- )?run:")

    def test_step_script_needs_exactly_one_step_of_that_name(self):
        self.assertEqual(step_script(self.path, "Folded"), "nix build .#one .#two\n")
        with self.assertRaisesRegex(LookupError, "0 steps named 'Not a step'"):
            step_script(self.path, "Not a step")
        self.path.write_text(SAMPLE + "      - name: Folded\n        run: echo again\n", encoding="utf-8")
        with self.assertRaisesRegex(LookupError, "2 steps named 'Folded'"):
            step_script(self.path, "Folded")

    def test_job_block_is_the_job_up_to_the_next(self):
        block = workflow_steps.job_block(self.path, "first")
        self.assertTrue(block.startswith("  first:\n    name: Not a step\n"))
        self.assertTrue(block.endswith("        run: echo unnamed"))


class RepositoryTest(unittest.TestCase):
    def test_finds_the_workflows_and_the_actions_of_every_os(self):
        files = workflow_steps.step_files()
        names = [str(path.relative_to(workflow_steps.ROOT)) for path in files]
        for name in (
            ".github/workflows/images.yml",
            ".github/workflows/build-os.yml",
            ".github/actions/setup-shellcheck/action.yml",
            *(f"os/{os}/actions/{action}/action.yml" for os in workflow_steps.OSES for action in workflow_steps.ACTIONS),
        ):
            self.assertIn(name, names)
        for path in workflow_steps.ROOT.rglob("action.yml"):
            if "node_modules" not in path.parts:
                self.assertIn(path, files)

    def test_no_script_is_missed(self):
        # Every `run:` key of a file is a step that steps() reads.
        for path in workflow_steps.step_files():
            with self.subTest(file=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertEqual(len(steps(path)), len(re.findall(r"^ +(?:- )?run:", text, re.M)))
                for step in steps(path):
                    self.assertTrue(step.script.strip(), f"line {step.line}")

    def test_scripts_get_their_values_from_env(self):
        # Plain bash: the tests can run it and shellcheck can read it.
        for path in workflow_steps.step_files():
            for step in steps(path):
                with self.subTest(file=path.name, step=step.name):
                    self.assertNotIn("${{", step.script)

    def test_every_script_of_an_action_names_its_shell(self):
        # A composite action has no default shell: without `shell:`, the
        # action fails when it is loaded.
        for path in workflow_steps.step_files():
            if path.name == "action.yml":
                with self.subTest(action=path.parent.name):
                    text = path.read_text(encoding="utf-8")
                    self.assertEqual(len(re.findall(r"^      shell: bash$", text, re.M)), len(steps(path)))


if __name__ == "__main__":
    unittest.main()
