""".github/workflows/emeet-pixyd-pin.yml: the pull request that pins a fork commit."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import pins
from workflow_steps import ROOT, job_block, step_script, steps

WORKFLOW = ROOT / ".github/workflows/emeet-pixyd-pin.yml"
PIN_FILES = ["os/nixos/flake.lock", "os/nixos/flake.nix", "shared/pins.json"]


def git(directory, *args):
    return subprocess.run(
        ["git", "-C", str(directory), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


class Workflow(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_is_dispatched_with_a_ref_of_the_fork_default_master(self):
        on = self.text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertIn(
            "  workflow_dispatch:\n    inputs:\n      ref:\n"
            "        description: The branch or commit of NNTin/emeet-pixyd to pin.\n"
            "        type: string\n        default: master\n",
            on,
        )
        self.assertIn("  pull_request:\n    paths:\n      - .github/workflows/emeet-pixyd-pin.yml\n", on)

    def test_builds_and_smoke_tests_the_fork_with_emeet_pixyd_yml(self):
        build = job_block(WORKFLOW, "build")
        self.assertIn("    uses: ./.github/workflows/emeet-pixyd.yml\n", build)
        self.assertIn("      repository: NNTin/emeet-pixyd\n", build)
        self.assertIn("      ref: ${{ inputs.ref || 'master' }}\n", build)
        # The commit and label are those emeet-pixyd.yml resolved and built.
        pin = job_block(WORKFLOW, "pin")
        self.assertIn("    needs: build\n", pin)
        self.assertEqual(pin.count("COMMIT: ${{ needs.build.outputs.sha }}"), 3)
        self.assertEqual(pin.count("VERSION: ${{ needs.build.outputs.version }}"), 3)

    def test_only_the_pin_job_can_write_and_never_to_the_fork(self):
        self.assertRegex(self.text, r"\npermissions:\n  contents: read\n")
        self.assertEqual(self.text.count("contents: write"), 1)
        self.assertIn("contents: write\n      pull-requests: write\n", job_block(WORKFLOW, "pin"))
        self.assertIn(
            "          repository: NNTin/emeet-pixyd\n"
            "          ref: ${{ needs.build.outputs.sha }}\n"
            "          path: .emeet-pixyd\n"
            "          fetch-depth: 0\n"
            "          persist-credentials: false\n",
            job_block(WORKFLOW, "pin"),
        )
        script = step_script(WORKFLOW, "Open the pull request")
        self.assertEqual(script.count("git push"), 1)
        self.assertIn('git push origin "HEAD:refs/heads/$branch"\n', script)
        self.assertNotIn(".emeet-pixyd", script)
        self.assertNotRegex(self.text, r"secrets\.(?!GITHUB_TOKEN\b)")

    def test_opens_the_pull_request_only_for_a_dispatch(self):
        names = [step.name for step in steps(WORKFLOW)]
        self.assertEqual(names, ["Write the pin", "Write the pull request body", "Open the pull request"])
        pin = job_block(WORKFLOW, "pin")
        self.assertIn(
            "      - name: Open the pull request\n"
            "        if: github.event_name == 'workflow_dispatch' && steps.pin.outputs.changed == 'true'\n",
            pin,
        )
        script = step_script(WORKFLOW, "Open the pull request")
        self.assertIn('gh pr create --base "$BASE" --head "$branch"', script)
        self.assertIn("BASE: ${{ github.ref_name }}\n", pin)
        # Exactly the three pin files are committed.
        self.assertIn("git add shared/pins.json os/nixos/flake.nix os/nixos/flake.lock\n", script)

    def test_the_body_says_how_to_start_ci(self):
        script = step_script(WORKFLOW, "Write the pull request body")
        self.assertIn("Close and reopen it to run CI.", script)


@unittest.skipUnless(shutil.which("git"), "needs git")
class PinStep(unittest.TestCase):
    """The pin step on a copy of this checkout's pin files, with a stand-in nix."""

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tree = self.work / "tree"
        for path in ("shared/pins.py", *PIN_FILES):
            (self.tree / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / path, self.tree / path)
        (self.tree / "os/nixos/other.nix").write_text("{ }\n")
        env = {**os.environ, **GIT_ENV}
        subprocess.run(["git", "init", "-q", str(self.tree)], check=True, env=env)
        subprocess.run(["git", "-C", str(self.tree), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(self.tree), "commit", "-q", "-m", "pins"], check=True, env=env)
        self.bin = self.work / "bin"
        self.bin.mkdir()
        self.previous = pins.load()["emeet-pixyd"]

    def fake_nix(self, script):
        nix = self.bin / "nix"
        nix.write_text("#!/usr/bin/env bash\nset -eu\n" + script)
        nix.chmod(0o755)

    def lock_to(self):
        # What `nix flake update emeet-pixyd` writes: the input locked to the
        # commit flake.nix names.
        return (
            'commit=$(sed -n \'s|.*emeet-pixyd.url = "github:NNTin/emeet-pixyd/\\([0-9a-f]*\\)";|\\1|p\' flake.nix)\n'
            'python3 - "$commit" <<\'EOF\'\n'
            "import json, sys\n"
            "lock = json.load(open('flake.lock'))\n"
            "node = lock['nodes']['emeet-pixyd']\n"
            "node['locked']['rev'] = node['original']['rev'] = sys.argv[1]\n"
            "open('flake.lock', 'w').write(json.dumps(lock, indent=2) + '\\n')\n"
            "EOF\n"
        )

    def run_pin(self, commit, version):
        output = self.work / "output"
        output.write_text("")
        env = {
            **os.environ,
            **GIT_ENV,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "COMMIT": commit,
            "VERSION": version,
            "GITHUB_OUTPUT": str(output),
        }
        result = subprocess.run(
            ["bash", "-c", step_script(WORKFLOW, "Write the pin")],
            cwd=self.tree, env=env, capture_output=True, text=True, timeout=60,
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return result, outputs

    def test_changes_exactly_the_three_pin_files(self):
        self.fake_nix(self.lock_to())
        result, outputs = self.run_pin("e" * 40, "v0.8.0-3-geeeeeee")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["changed"], "true")
        self.assertEqual(outputs["previous"], self.previous["commit"])
        self.assertEqual(outputs["previous-version"], self.previous["version"])
        self.assertEqual(git(self.tree, "diff", "--name-only").splitlines(), PIN_FILES)
        written = json.loads((self.tree / "shared/pins.json").read_text())["emeet-pixyd"]
        self.assertEqual(written, {"repository": "NNTin/emeet-pixyd", "commit": "e" * 40, "version": "v0.8.0-3-geeeeeee"})

    def test_the_pinned_commit_changes_nothing(self):
        self.fake_nix(self.lock_to())
        result, outputs = self.run_pin(self.previous["commit"], self.previous["version"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(outputs["changed"], "false")
        self.assertIn("is already pinned", result.stdout)

    def test_fails_when_the_lock_does_not_follow(self):
        self.fake_nix(":\n")
        result, _ = self.run_pin("e" * 40, "v0.8.0-3-geeeeeee")
        self.assertEqual(result.returncode, 1)
        self.assertIn("nix flake update emeet-pixyd", result.stderr)

    def test_fails_when_anything_else_changes(self):
        self.fake_nix(self.lock_to() + "echo extra >>other.nix\n")
        result, _ = self.run_pin("e" * 40, "v0.8.0-3-geeeeeee")
        self.assertEqual(result.returncode, 1)
        self.assertIn("the pin changed more than the three pin files", result.stdout)

    def test_fails_for_a_label_of_another_commit(self):
        self.fake_nix(self.lock_to())
        result, _ = self.run_pin("e" * 40, "v0.8.0-3-gddddddd")
        self.assertEqual(result.returncode, 1)
        self.assertIn("names commit ddddddd", result.stderr)
        self.assertEqual(git(self.tree, "diff", "--name-only"), "")


@unittest.skipUnless(shutil.which("git"), "needs git")
class Body(unittest.TestCase):
    """The pull request body, on a stand-in fork."""

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fork = self.work / "fork"
        env = {**os.environ, **GIT_ENV}
        subprocess.run(["git", "init", "-q", str(self.fork)], check=True, env=env)
        self.commits = []
        for subject in ("v0.7.0", "fix: a @name and #7", "feat: more"):
            subprocess.run(
                ["git", "-C", str(self.fork), "commit", "-q", "--allow-empty", "-m", subject], check=True, env=env
            )
            self.commits.append(git(self.fork, "rev-parse", "HEAD"))

    def body(self, previous, commit, subject_count=None):
        if subject_count:
            env = {**os.environ, **GIT_ENV}
            for n in range(subject_count):
                subprocess.run(
                    ["git", "-C", str(self.fork), "commit", "-q", "--allow-empty", "-m", f"chore: {n} " + "x" * 100],
                    check=True, env=env,
                )
            commit = git(self.fork, "rev-parse", "HEAD")
        body = self.work / "body.md"
        summary = self.work / "summary.md"
        env = {
            **os.environ,
            "FORK": "NNTin/emeet-pixyd",
            "FORK_DIR": str(self.fork),
            "REF": "master",
            "COMMIT": commit,
            "VERSION": "v0.7.0-2-g" + commit[:7],
            "PREVIOUS": previous,
            "PREVIOUS_VERSION": "v0.7.0",
            "RUN_URL": "https://github.com/NNTin/pi-forge/actions/runs/1",
            "BODY": str(body),
            "RUNNER_TEMP": str(self.work),
            "GITHUB_STEP_SUMMARY": str(summary),
        }
        result = subprocess.run(
            ["bash", "-c", step_script(WORKFLOW, "Write the pull request body")],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(summary.read_text(), body.read_text())
        return body.read_text()

    def test_lists_the_fork_commits_since_the_previous_pin(self):
        text = self.body(self.commits[0], self.commits[2])
        self.assertIn(f"[`v0.7.0-2-g{self.commits[2][:7]}`](https://github.com/NNTin/emeet-pixyd/commit/{self.commits[2]})", text)
        self.assertIn(f"https://github.com/NNTin/emeet-pixyd/compare/{self.commits[0]}...{self.commits[2]}", text)
        self.assertIn("## Fork commits since the previous pin (2)", text)
        listed = text.split("````\n", 1)[1].split("````", 1)[0].splitlines()
        self.assertEqual(listed, [f"{self.commits[2][:7]} feat: more", f"{self.commits[1][:7]} fix: a @name and #7"])
        # Mentions and issue numbers only inside the code block.
        self.assertEqual(text.count("@name"), 1)
        self.assertIn("Close and reopen it to run CI.", text)
        self.assertIn("Nothing was tested with a camera.", text)

    def test_says_when_the_previous_pin_is_not_an_ancestor(self):
        text = self.body(self.commits[2], self.commits[1])
        self.assertIn("The previous pin has 1 commit(s) that this one lacks", text)
        self.assertIn("## Fork commits since the previous pin (0)", text)

    def test_a_previous_pin_outside_the_fork_lists_nothing(self):
        text = self.body("f" * 40, self.commits[2])
        self.assertIn("is not in the history of the fork's branches", text)
        self.assertNotIn("## Fork commits", text)

    def test_a_long_list_is_cut_to_fit_a_pull_request(self):
        text = self.body(self.commits[0], None, subject_count=700)
        self.assertLess(len(text), 65536)
        self.assertIn("## Fork commits since the previous pin (702)", text)
        self.assertRegex(text, r"The newest \d+ of 702 are listed; the compare link above has all of them.")


if __name__ == "__main__":
    unittest.main()
