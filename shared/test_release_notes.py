"""Release notes: the script, the files in releases/ and the workflow steps.

The release job only runs for tag pushes and nightly runs, so these tests run
the workflow's own notes and publish steps, read from images.yml, with a fake
gh. The nightly steps are tested in test_nightly.py.
"""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from test_release_checksums import RELEASE_ASSETS
import workflow_steps
from workflow_steps import IMAGES as WORKFLOW, step_script

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "release-notes.py"
RELEASES = HERE.parent / "releases"
REPO = "NNTin/pi-forge"
COMMIT = "1" * 40
OTHER = "2" * 40
V030_COMMIT = "012bc69fd50828411f9eac7b2d2727d4b6c04b33"

COMMON = """\
## Images

- One image.

## Using the images

Verify SHA256SUMS.

```sh
# not a heading
```
"""
NOTES = """\
## Image changes

- A change ([#1](https://github.com/NNTin/pi-forge/pull/1)).

## Pinned revisions

- NNTin/ao [`abcdef0`](https://github.com/NNTin/ao/commit/abcdef0)

## Misc (no image impact)

- A skill.
"""


def run_script(*args, cwd=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True, text=True, cwd=cwd,
    )


def release_commit(commit, repo=REPO):
    return f"- Release commit [`{commit[:7]}`](https://github.com/{repo}/commit/{commit})"


class ScriptTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        (self.dir / "common.md").write_text(COMMON)
        self.notes(NOTES)

    def notes(self, text, tag="v1.2.3"):
        (self.dir / f"{tag}.md").write_text(text)

    def compose(self, tag="v1.2.3", commit=COMMIT):
        out = self.dir.parent / f"{self.dir.name}-body.md"
        self.addCleanup(lambda: out.unlink(missing_ok=True))
        result = run_script("compose", self.dir, REPO, tag, commit, out)
        return result, out.read_text() if out.exists() else None

    def assertFails(self, message, *args):
        result = run_script(*args) if args else self.compose()[0]
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(message, result.stderr)

    def test_body_is_the_notes_with_the_release_commit_then_common(self):
        result, body = self.compose()
        self.assertEqual(result.returncode, 0, result.stderr)
        notes = NOTES.replace("## Pinned revisions\n\n", f"## Pinned revisions\n\n{release_commit(COMMIT)}\n")
        self.assertEqual(body, notes + "\n" + COMMON)

    def test_check_with_a_release_agrees_with_compose(self):
        result = run_script("check", self.dir, REPO, "v1.2.3", COMMIT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("v1.2.3.md is valid", result.stdout)

    def test_notes_that_name_the_release_commit_keep_it(self):
        self.notes(NOTES.replace("## Pinned revisions\n\n", f"## Pinned revisions\n\n{release_commit(COMMIT)}\n"))
        _, body = self.compose()
        self.assertEqual(body.count("Release commit"), 1)
        self.assertEqual(body, (self.dir / "v1.2.3.md").read_text() + "\n" + COMMON)

    def test_notes_cannot_name_another_release_commit(self):
        for line in (release_commit(OTHER), release_commit(COMMIT, "someone/fork")):
            with self.subTest(line=line):
                self.notes(NOTES.replace("## Pinned revisions\n\n", f"## Pinned revisions\n\n{line}\n"))
                self.assertFails("leave the line out, the workflow adds it")

    def test_a_malformed_or_repeated_release_commit_fails(self):
        cases = {
            "- Release commit abc": "not '- Release commit",
            release_commit(COMMIT).replace("`1111111`", "`2222222`"): "not '- Release commit",
            f"{release_commit(COMMIT)}\n{release_commit(COMMIT)}": "names the release commit twice",
        }
        for lines, message in cases.items():
            with self.subTest(lines=lines):
                self.notes(NOTES.replace("## Pinned revisions\n\n", f"## Pinned revisions\n\n{lines}\n"))
                self.assertFails(message)
                self.assertFails(message, "check", self.dir)

    def test_missing_notes_fail_with_the_way_forward(self):
        (self.dir / "v1.2.3.md").unlink()
        result, body = self.compose()
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(body)
        self.assertIn("no release notes for v1.2.3", result.stderr)
        self.assertIn("v1.2.3.md does not exist", result.stderr)
        self.assertIn("before pushing the tag", result.stderr)

    def test_invalid_notes_fail(self):
        cases = {
            "": "is empty",
            "  \n\n": "is empty",
            "Intro.\n\n" + NOTES: "text before the first '## ' heading",
            "# pi-forge v1.2.3\n\n" + NOTES: "no level-1 heading",
            NOTES.replace("## Image changes", "## Changes"): "'## Image changes' is missing",
            NOTES.replace("## Pinned revisions\n\n- NNTin/ao", "## Pins\n\n- NNTin/ao"): "'## Pinned revisions' is missing",
            NOTES.replace("- A change", "A change"): "'## Image changes' has no '- ' item",
            NOTES + "\n## Removed\n\n": "'Removed' is empty",
            NOTES + "\n## Misc (no image impact)\n\n- Again.\n": "appears twice",
            NOTES + "\n## Using the images\n\nVerify.\n": "is part of common.md",
            NOTES + "\n```sh\nopen\n": "a code block is not closed",
        }
        for text, message in cases.items():
            with self.subTest(message=message):
                self.notes(text)
                self.assertFails(message)

    def test_headings_inside_code_blocks_are_text(self):
        self.notes(NOTES + "\n## Notes\n\n```sh\n# a comment\n## not a section\n```\n")
        result, body = self.compose()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("## not a section\n```", body)

    def test_other_sections_and_crlf_are_accepted(self):
        self.notes((NOTES + "\n## Known issues\n\n- One.\n").replace("\n", "\r\n"))
        result, body = self.compose()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("\r", body)
        self.assertIn("## Known issues\n\n- One.\n\n## Images", body)

    def test_invalid_arguments_and_common_fail(self):
        self.assertFails("is not a release tag", "compose", self.dir, REPO, "v1.2", COMMIT, self.dir / "o")
        self.assertFails("is not a full commit SHA", "compose", self.dir, REPO, "v1.2.3", "abc", self.dir / "o")
        self.assertFails("is not OWNER/REPO", "compose", self.dir, "pi-forge", "v1.2.3", COMMIT, self.dir / "o")
        result = run_script("check", self.dir, REPO, "v1.2.3")
        self.assertEqual(result.returncode, 2)
        (self.dir / "common.md").write_text("Text.\n")
        self.assertFails("common.md:1: text before the first '## ' heading")
        (self.dir / "common.md").unlink()
        self.assertFails("common.md does not exist")

    def test_check_all_checks_every_file_and_their_names(self):
        self.notes(NOTES, "v0.1.0")
        result = run_script("check", self.dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 notes file(s) are valid: v0.1.0 v1.2.3", result.stdout)
        self.notes("", "v0.1.0")
        self.assertFails("v0.1.0.md is empty", "check", self.dir)
        (self.dir / "v0.1.0.md").unlink()
        for name in ("0.4.0.md", "v0.4.md", "v0.4.0.MD", "README.md"):
            with self.subTest(name=name):
                (self.dir / name).write_text(NOTES)
                self.assertFails("holds only common.md and vX.Y.Z.md", "check", self.dir)
                (self.dir / name).unlink()


class RepositoryNotesTest(unittest.TestCase):
    """The files in releases/."""

    def test_every_notes_file_is_valid(self):
        result = run_script("check", RELEASES)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_common_lists_every_image_once_and_the_emeet_tip(self):
        common = (RELEASES / "common.md").read_text()
        images = {name for name in RELEASE_ASSETS if name.endswith(".img.xz")}
        named = re.findall(r"`([^`]+\.img\.xz)`", common)
        self.assertEqual(sorted(named), sorted(images))
        # pi-forge#19: the tunnel on both EMEET images, HTTPS on NixOS only.
        self.assertIn("ssh -L 8090:127.0.0.1:8090 user@pi", common)
        self.assertIn("`http://localhost:8090`", common)
        self.assertIn("The same tunnel works on pi-forge NixOS EMEET", common)
        self.assertIn("HTTPS on port 443", common)
        self.assertIn("self-signed", common)
        self.assertIn("These prerelease images still require hardware validation.", common)

    def test_v0_3_0_composes_to_its_published_notes(self):
        # releases/v0.3.0.md is the per-release part of the published v0.3.0
        # body; it names its release commit, so nothing is added.
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "body.md"
            result = run_script("compose", RELEASES, REPO, "v0.3.0", V030_COMMIT, out)
            self.assertEqual(result.returncode, 0, result.stderr)
            body = out.read_text()
        notes = (RELEASES / "v0.3.0.md").read_text()
        self.assertTrue(body.startswith(notes + "\n## Images\n"))
        self.assertEqual(body.count("Release commit"), 1)
        self.assertIn(release_commit(V030_COMMIT), notes)


FAKE_GH = r"""#!/usr/bin/env bash
# Fake gh: a release in $FAKE_GH/state (none, draft or published). Logs every
# call and keeps a copy of each --notes-file.
set -eu
printf '%s\n' "$*" >>"$FAKE_GH/calls"
state=$(cat "$FAKE_GH/state")
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
	if [[ ${args[i]} == --notes-file ]]; then
		cp "${args[i + 1]}" "$FAKE_GH/notes.$(wc -l <"$FAKE_GH/calls")"
	fi
done
case "$1 $2" in
"release view")
	[[ $state != none ]] || { echo "release not found" >&2; exit 1; }
	[[ $state == draft ]] && echo true || echo false ;;
"release create") [[ $state == none ]] && echo draft >"$FAKE_GH/state" ;;
"release upload") [[ $state == draft ]] ;;
"release edit")
	[[ $state != none ]]
	[[ " $* " == *" --draft=false "* ]] && echo published >"$FAKE_GH/state" ;;
*) echo "fake gh: unexpected call: $*" >&2; exit 99 ;;
esac
"""


def job_block(job):
    """The lines of a job in images.yml."""
    return workflow_steps.job_block(WORKFLOW, job)


class WorkflowNotesTest(unittest.TestCase):
    """Runs the notes and publish steps of images.yml as the jobs would."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # The checkout: the scripts and a releases/ directory, committed.
        self.ws = self.root / "ws"
        (self.ws / "releases").mkdir(parents=True)
        (self.ws / "shared").symlink_to(HERE)
        (self.ws / "releases/common.md").write_text(COMMON)
        (self.ws / "releases/v1.2.3.md").write_text(NOTES)
        self.commit = self.git_commit()
        self.fake = self.root / "gh"
        (self.fake / "bin").mkdir(parents=True)
        (self.fake / "bin/gh").write_text(FAKE_GH)
        (self.fake / "bin/gh").chmod(0o755)
        (self.fake / "calls").write_text("")
        self.env = {
            **os.environ,
            "PATH": f"{self.fake / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH": str(self.fake),
            "GITHUB_REPOSITORY": REPO,
        }

    def git_commit(self):
        git = ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-C", str(self.ws)]
        if not (self.ws / ".git").exists():
            subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "test"], check=True)
        return subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def run_step(self, step, **env):
        script = step_script(WORKFLOW, step)
        self.assertNotIn("${{", script, "an expression the test does not substitute")
        return subprocess.run(
            ["bash", "-c", script], cwd=self.ws, env={**self.env, **env},
            capture_output=True, text=True,
        )

    def calls(self):
        return (self.fake / "calls").read_text().splitlines()

    def expected_body(self):
        notes = NOTES.replace("## Pinned revisions\n\n", f"## Pinned revisions\n\n{release_commit(self.commit)}\n")
        return notes + "\n" + COMMON

    # ---------------------------------------------------------------- gate

    def test_every_build_waits_for_the_notes_check(self):
        gate = job_block("release-notes")
        # The check runs for every event; only a nightly run that has
        # nothing to build skips it, and with it every build (pi-forge#41).
        self.assertIn("\n    needs: source\n    if: needs.source.outputs.build == 'true'\n", gate)
        self.assertEqual(gate.count("\n    if:"), 1)
        self.assertIn("runs-on: ubuntu-24.04\n", gate)
        self.assertIn(
            "TAG: ${{ needs.source.outputs.kind == 'tag' && needs.source.outputs.tag || '' }}",
            gate,
        )
        self.assertIn("\n    needs: [source, release-notes]\n", job_block("ao"))
        # The jobs of each OS run when the AO bundle job was skipped, so
        # their condition names the result of the check.
        # Raspberry Pi OS also waits for its emeet-pixyd binary.
        for job, needs in (("raspios", "ao, emeet-pixyd"), ("nixos", "ao")):
            with self.subTest(job=job):
                block = job_block(job)
                self.assertIn(f"\n    needs: [source, release-notes, {needs}]\n", block)
                self.assertIn("\n      !cancelled() && needs.release-notes.result == 'success' &&\n", block)
        self.assertIn("\n    needs: [source, release-notes, ao, raspios, nixos]\n", job_block("release"))
        # No job, now or added later, starts before the check, except the
        # one that decides what the run builds, which builds nothing.
        jobs = re.findall(r"^  ([\w-]+):$", WORKFLOW.read_text(encoding="utf-8").split("\njobs:\n", 1)[1], re.M)
        self.assertIn("release-notes", jobs)
        self.assertNotRegex(job_block("source"), r"\n    needs: |uses: actions/checkout")
        for job in set(jobs) - {"source", "release-notes"}:
            with self.subTest(job=job):
                needs = re.search(r"\n    needs: (.+)", job_block(job))
                self.assertTrue(needs, "no needs")
                self.assertIn("release-notes", needs[1])

    def test_a_tag_with_valid_notes_passes(self):
        result = self.run_step("Check the release notes", TAG="v1.2.3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("v1.2.3.md is valid", result.stdout)

    def test_a_tag_without_notes_fails_before_the_builds(self):
        result = self.run_step("Check the release notes", TAG="v1.2.4")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no release notes for v1.2.4: releases/v1.2.4.md does not exist", result.stderr)
        result = self.run_step("Check the release notes", TAG="vnext")
        self.assertEqual(result.returncode, 1)
        self.assertIn("'vnext' is not a release tag vX.Y.Z", result.stderr)

    def test_the_notes_are_read_at_the_tagged_commit(self):
        # Notes naming another commit as the release commit are refused.
        (self.ws / "releases/v1.2.3.md").write_text(
            NOTES.replace("## Pinned revisions\n\n", f"## Pinned revisions\n\n{release_commit(OTHER)}\n"))
        self.git_commit()
        result = self.run_step("Check the release notes", TAG="v1.2.3")
        self.assertEqual(result.returncode, 1)
        self.assertIn("leave the line out", result.stderr)

    def test_other_runs_check_every_notes_file(self):
        result = self.run_step("Check the release notes", TAG="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 notes file(s) are valid: v1.2.3", result.stdout)
        (self.ws / "releases/v1.2.4.md").write_text("## Image changes\n\n- One.\n")
        result = self.run_step("Check the release notes", TAG="")
        self.assertEqual(result.returncode, 1)
        self.assertIn("'## Pinned revisions' is missing", result.stderr)

    # ---------------------------------------------------------------- publish

    def publish(self, state):
        (self.fake / "state").write_text(state)
        (self.ws / "release").mkdir()
        (self.ws / "release/SHA256SUMS").write_text("x\n")
        composed = self.run_step("Compose the release notes", TAG="v1.2.3")
        self.assertEqual(composed.returncode, 0, composed.stderr)
        self.assertEqual((self.ws / "release-notes.md").read_text(), self.expected_body())
        return self.run_step(
            "Publish verified assets", TAG="v1.2.3", GH_TOKEN="x", GH_REPO=REPO,
        )

    def published_notes(self):
        copies = sorted(self.fake.glob("notes.*"), key=lambda p: int(p.suffix[1:]))
        self.assertTrue(copies, "no --notes-file")
        for copy in copies:
            self.assertEqual(copy.read_text(), self.expected_body())
        return len(copies)

    def test_a_new_release_is_created_as_a_draft_then_published_with_the_notes(self):
        result = self.publish("none")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual(calls[0], "release view v1.2.3 --json isDraft --jq .isDraft")
        self.assertEqual(
            calls[1],
            "release create v1.2.3 release/SHA256SUMS --verify-tag --draft --prerelease "
            "--title pi-forge v1.2.3 --notes-file release-notes.md",
        )
        self.assertEqual(calls[2], "release edit v1.2.3 --draft=false --notes-file release-notes.md")
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.published_notes(), 2)
        self.assertEqual((self.fake / "state").read_text().strip(), "published")

    def test_a_draft_from_an_earlier_attempt_is_completed(self):
        result = self.publish("draft")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[1:], [
            "release upload v1.2.3 release/SHA256SUMS --clobber",
            "release edit v1.2.3 --draft=false --notes-file release-notes.md",
        ])
        self.assertEqual(self.published_notes(), 1)

    def test_a_published_release_is_never_changed(self):
        result = self.publish("published")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Release v1.2.3 is already published", result.stderr)
        self.assertEqual(self.calls(), ["release view v1.2.3 --json isDraft --jq .isDraft"])

    def test_the_body_comes_only_from_the_composed_file(self):
        release = job_block("release")
        self.assertNotIn("<<", release, "no heredoc in the release job")
        # Twice for a tag (create and publish), once for the nightly.
        self.assertEqual(release.count("--notes-file release-notes.md"), 3)
        self.assertNotRegex(release, r"--notes(?!-file)|--generate-notes")


if __name__ == "__main__":
    unittest.main()
