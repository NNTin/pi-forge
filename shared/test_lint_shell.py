"""shared/lint-shell.py: shellcheck on the scripts and steps of the images."""
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
spec = importlib.util.spec_from_file_location("lint_shell", HERE / "lint-shell.py")
lint_shell = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lint_shell)

# Stands for shellcheck: it rejects a script that says BAD, read from the
# files it is given or, for `-`, from its input.
FAKE_SHELLCHECK = """\
#!/bin/sh
for argument in "$@"; do
    case $argument in
    -) ! grep -q BAD || exit 1 ;;
    -*) ;;
    *) ! grep -q BAD "$argument" || exit 1 ;;
    esac
done
"""
WORKFLOW = """\
jobs:
  test:
    steps:
      - name: Step
        run: |
          SCRIPT
"""


class LintTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "root"
        for directory in ("os/demo/actions/check", "shared", ".github/workflows"):
            (self.root / directory).mkdir(parents=True)
        self.shellcheck = Path(temp.name) / "shellcheck"
        self.shellcheck.write_text(FAKE_SHELLCHECK)
        self.shellcheck.chmod(0o755)
        self.write("shared/good.sh", "echo good\n")
        self.write(".github/workflows/good.yml", WORKFLOW.replace("SCRIPT", "echo good"))

    def write(self, path, text):
        (self.root / path).write_text(text)

    def test_finds_scripts_by_extension_or_shebang(self):
        self.write("os/demo/verify", "#!/bin/bash\n")
        self.write("os/demo/env", "#!/usr/bin/env bash\n")
        self.write("os/demo/plain-sh", "#!/bin/sh -e\n")
        self.write("os/demo/tool.py", "#!/usr/bin/env python3\n")
        self.write("os/demo/notes.txt", "bash\n")
        (self.root / "skills").mkdir()
        self.write("skills/other.sh", "echo other\n")
        self.assertEqual(
            [str(path) for path in lint_shell.shell_scripts(self.root)],
            ["os/demo/env", "os/demo/plain-sh", "os/demo/verify", "shared/good.sh"],
        )

    def lint(self, function):
        """Whether the lint passed, and what it printed."""
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            passed = function(str(self.shellcheck), self.root)
        return passed, printed.getvalue()

    def test_passes_when_shellcheck_accepts_everything(self):
        self.assertEqual(self.lint(lint_shell.lint_scripts), (True, "shellcheck -x on 1 scripts\n"))
        self.assertEqual(
            self.lint(lint_shell.lint_steps), (True, "shellcheck on 1 workflow and action steps\n")
        )

    def test_fails_for_a_script_or_a_step_shellcheck_rejects(self):
        self.write("os/demo/bad.sh", "echo BAD\n")
        self.assertFalse(self.lint(lint_shell.lint_scripts)[0])
        self.assertTrue(self.lint(lint_shell.lint_steps)[0])
        self.write("os/demo/actions/check/action.yml", WORKFLOW.replace("SCRIPT", "echo BAD"))
        passed, printed = self.lint(lint_shell.lint_steps)
        self.assertFalse(passed)
        # It names the file, the line of `run:` and the step.
        self.assertIn("os/demo/actions/check/action.yml:5: step 'Step':\n", printed)

    def test_fails_for_an_expression_in_a_script(self):
        self.write(".github/workflows/expression.yml", WORKFLOW.replace("SCRIPT", 'echo "${{ inputs.os }}"'))
        passed, printed = self.lint(lint_shell.lint_steps)
        self.assertFalse(passed)
        self.assertIn(
            ".github/workflows/expression.yml:5: step 'Step': pass the expression in env:, not in the script\n",
            printed,
        )

    def test_fails_when_there_is_nothing_to_check(self):
        (self.root / "shared/good.sh").unlink()
        (self.root / ".github/workflows/good.yml").unlink()
        self.assertEqual(
            self.lint(lint_shell.lint_scripts), (False, "lint-shell: no shell scripts in os/ or shared/\n")
        )
        self.assertEqual(
            self.lint(lint_shell.lint_steps), (False, "lint-shell: no workflow or action steps found\n")
        )


class RepositoryTest(unittest.TestCase):
    def test_the_scripts_of_both_oses_and_the_shared_checks_are_linted(self):
        scripts = [str(path) for path in lint_shell.shell_scripts()]
        for script in (
            "os/nixos/verify-image.sh",
            "os/raspios/verify-image.sh",
            "os/raspios/stage-ao/prerun.sh",
            "os/raspios/stage-emeet/00-emeet/02-run-chroot.sh",
            "shared/image-checks.sh",
        ):
            self.assertIn(script, scripts)
        self.assertEqual([script for script in scripts if script.endswith(".py")], [])

    def test_the_raspios_check_runs_the_lint_with_the_pinned_shellcheck(self):
        action = (ROOT / "os/raspios/actions/check/action.yml").read_text(encoding="utf-8")
        setup = action.index("- uses: ./.github/actions/setup-shellcheck\n")
        self.assertLess(setup, action.index("run: python3 shared/lint-shell.py\n"))


if __name__ == "__main__":
    unittest.main()
