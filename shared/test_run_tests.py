"""shared/run-tests.py: the one command that runs the images' unit tests."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import workflow_steps

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
spec = importlib.util.spec_from_file_location("run_tests", HERE / "run-tests.py")
run_tests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_tests)

PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_it(self):\n        pass\n"
FAILING = PASSING.replace("pass", "self.fail('broken')")
# Imports a module beside it, as shared/test_nightly.py does.
IMPORTING = "from test_passing import T\n"


class RunTestsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "shared").mkdir()
        (self.root / "os").mkdir()

    def write(self, path, content=PASSING):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    def main(self):
        """Run a copy of the runner that is in this root's shared/."""
        runner = shutil.copy(HERE / "run-tests.py", self.root / "shared")
        result = subprocess.run([sys.executable, runner], capture_output=True, text=True)
        return result.returncode, result.stdout

    def test_finds_tests_in_shared_and_in_every_operating_system_at_any_depth(self):
        for path in (
            "shared/test_a.py", "shared/test_b.py", "os/raspios/tests/test_units.py",
            "os/nixos/tests/test_tools.py", "os/nixos/tests/deep/er/test_x.py", "os/other/test_y.py",
            "netinstall/server/test_server.py",
            # Not tests of the images, or not tests at all.
            "site/test_build.py", "skills/x/tests/test_z.py", "test_root.py", "os/test_between.py",
            "shared/helper.py", "os/raspios/render-unit.py",
        ):
            self.write(path)
        self.assertEqual(
            [str(d.relative_to(self.root)) for d in run_tests.test_directories(self.root)],
            ["netinstall/server", "os/nixos/tests", "os/nixos/tests/deep/er", "os/other", "os/raspios/tests", "shared"],
        )

    def test_passes_when_every_directory_passes(self):
        self.write("shared/test_passing.py")
        self.write("shared/test_importing.py", IMPORTING)
        self.write("os/raspios/tests/test_passing.py")
        status, output = self.main()
        self.assertEqual(status, 0, output)
        self.assertIn("=== os/raspios/tests\n", output)
        self.assertIn("=== shared\n", output)
        self.assertIn("All tests passed in 2 directories.", output)

    def test_fails_and_names_the_directory_when_a_test_fails(self):
        self.write("shared/test_passing.py")
        self.write("os/nixos/tests/test_failing.py", FAILING)
        self.write("os/raspios/tests/test_passing.py")
        status, output = self.main()
        self.assertEqual(status, 1)
        self.assertIn("Failed: os/nixos/tests\n", output)
        # The directories after the failing one still ran.
        self.assertIn("=== os/raspios/tests\n", output)

    def test_fails_when_a_test_file_cannot_be_imported(self):
        self.write("shared/test_broken.py", "import a_module_that_does_not_exist\n")
        status, output = self.main()
        self.assertEqual(status, 1)
        self.assertIn("Failed: shared\n", output)

    def test_fails_when_there_are_no_tests(self):
        status, output = self.main()
        self.assertEqual(status, 1)
        self.assertIn("No test_*.py in shared/, os/*/ or netinstall/.", output)


class RepositoryTest(unittest.TestCase):
    def test_every_test_of_the_images_is_in_a_directory_that_runs(self):
        directories = run_tests.test_directories()
        self.assertEqual(
            [str(d.relative_to(ROOT)) for d in directories],
            [
                "netinstall/agent", "netinstall/chart", "netinstall/control", "netinstall/server", "os/nixos/tests",
                "os/raspios/tests", "shared",
            ],
        )
        tests = [*ROOT.glob("shared/**/test_*.py"), *ROOT.glob("os/**/test_*.py"), *ROOT.glob("netinstall/**/test_*.py")]
        self.assertTrue(tests)
        for test in tests:
            with self.subTest(test=str(test.relative_to(ROOT))):
                self.assertIn(test.parent, directories)

    def test_the_workflows_run_the_tests_through_the_runner(self):
        # In the check job, which runs once for each OS a run takes.
        (script,) = [
            step.script for step in workflow_steps.steps(workflow_steps.BUILD_OS)
            if step.name == "Run the unit tests"
        ]
        self.assertEqual(script.splitlines()[-1], "python3 shared/run-tests.py")
        for path in workflow_steps.step_files():
            text = path.read_text(encoding="utf-8")
            if path != workflow_steps.BUILD_OS:
                with self.subTest(file=path.name):
                    self.assertNotIn("run-tests.py", text)
            for line in text.splitlines():
                if "unittest" in line:
                    with self.subTest(file=path.name, line=line.strip()):
                        # Only the website's tests run on their own.
                        self.assertIn("discover -s site ", line)


if __name__ == "__main__":
    unittest.main()
