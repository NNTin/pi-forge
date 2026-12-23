"""The rolling nightly prerelease (pi-forge#41): its notes and workflow steps.

The nightly steps of images.yml only run on schedule or by hand, so these
tests run them, read from images.yml, against a fake gh that keeps releases
and tags in a JSON file and answers --jq with jq, as gh does.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from workflow_steps import BUILD_OS, IMAGES as WORKFLOW, step_script
from test_release_notes import COMMON, REPO, job_block

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "release-notes.py"
COMMIT = "c" * 40
OTHER = "d" * 40
DATE = "2026-12-22"
SOURCE_STEP = "Select what this run builds and publishes"
NOTES_STEP = "Compose the nightly release notes"
REPLACE_STEP = "Replace the nightly prerelease"

FAKE_GH = r'''#!/usr/bin/env python3
"""Fake gh: releases and tags of one repository in $FAKE_GH/state.json."""
import json, os, subprocess, sys
from pathlib import Path

root = Path(os.environ["FAKE_GH"])
args = sys.argv[1:]
with open(root / "calls", "a") as calls:
    calls.write(" ".join(args) + "\n")
state = json.loads((root / "state.json").read_text())
repo = "repos/" + os.environ["GITHUB_REPOSITORY"]


def fail(message, status=1):
    print(message, file=sys.stderr)
    sys.exit(status)


def save():
    (root / "state.json").write_text(json.dumps(state))


def option(name):
    return args[args.index(name) + 1] if name in args else None


def find(tag):
    # gh finds drafts by tag too.
    found = [r for r in state["releases"] if r["tag_name"] == tag]
    return found[0] if found else fail(f"release not found: {tag}")


if " ".join(args) in state.get("fail", []):
    fail("HTTP 502: Bad Gateway")

if args[0] == "api":
    method = option("--method") or "GET"
    jq = option("--jq")
    path = next(a for a in args[1:] if a.startswith("repos/"))
    if method == "DELETE" and path.startswith(repo + "/releases/"):
        number = int(path.rsplit("/", 1)[1])
        before = len(state["releases"])
        state["releases"] = [r for r in state["releases"] if r["id"] != number]
        if len(state["releases"]) == before:
            fail("Not Found (HTTP 404)")
        save()
        sys.exit(0)
    if method == "DELETE" and path.startswith(repo + "/git/refs/tags/"):
        tag = path.rsplit("/", 1)[1]
        if state["tags"].pop(tag, None) is None:
            fail("Reference does not exist (HTTP 422)")
        save()
        sys.exit(0)
    if method != "GET":
        fail(f"fake gh: unexpected call: {args}", 99)
    if path == repo:
        body = {"default_branch": state["default_branch"]}
    elif path == repo + "/releases?per_page=100":
        body = state["releases"]
    elif path.startswith(repo + "/git/matching-refs/tags/"):
        prefix = path.rsplit("/", 1)[1]
        body = [
            {"ref": f"refs/tags/{tag}", "object": {"type": "commit", "sha": sha}}
            for tag, sha in sorted(state["tags"].items()) if tag.startswith(prefix)
        ]
    else:
        fail(f"fake gh: unexpected call: {args}", 99)
    text = json.dumps(body)
    if jq:
        text = subprocess.run(["jq", "-r", jq], input=text, capture_output=True, text=True, check=True).stdout
    sys.stdout.write(text if jq else text + "\n")
elif args[:2] == ["release", "create"]:
    tag = args[2]
    if any(r["tag_name"] == tag for r in state["releases"]):
        fail(f"a release with tag {tag} already exists")
    valued = {"--target", "--title", "--notes-file"}
    assets = [
        Path(a).name for i, a in enumerate(args[3:], 3)
        if not a.startswith("-") and args[i - 1] not in valued
    ]
    state["next_id"] = state.get("next_id", 100) + 1
    state["releases"].append({
        "id": state["next_id"], "tag_name": tag, "name": option("--title"),
        "draft": "--draft" in args, "prerelease": "--prerelease" in args,
        "target_commitish": option("--target"), "published_at": None,
        "body": Path(option("--notes-file")).read_text(), "assets": assets,
        "make_latest": None,
    })
    if not state["releases"][-1]["draft"]:
        fail("fake gh: the nightly is always created as a draft", 99)
    save()
elif args[:2] == ["release", "edit"]:
    release = find(args[2])
    tag = option("--tag") or release["tag_name"]
    if any(r["tag_name"] == tag and r is not release for r in state["releases"]):
        fail(f"tag_name {tag} is already used by another release (HTTP 422)")
    release["tag_name"] = tag
    release["target_commitish"] = option("--target") or release["target_commitish"]
    if "--prerelease" in args:
        release["prerelease"] = True
    if "--latest=false" in args:
        release["make_latest"] = False
    if "--draft=false" in args:
        release["draft"] = False
        release["published_at"] = "2026-12-22T03:00:00Z"
        # Publishing creates a missing tag at the target.
        state["tags"].setdefault(tag, release["target_commitish"])
    save()
else:
    fail(f"fake gh: unexpected call: {args}", 99)
'''


def release(id, tag, *, draft=False, prerelease=True, published_at="2026-01-01T00:00:00Z", **extra):
    return {
        "id": id, "tag_name": tag, "name": f"pi-forge {tag}", "draft": draft,
        "prerelease": prerelease, "published_at": None if draft else published_at,
        "target_commitish": "main", "assets": [], "make_latest": None, **extra,
    }


def run_notes(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "nightly", *map(str, args)],
        capture_output=True, text=True,
    )


class NightlyNotesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        (self.dir / "common.md").write_text(COMMON)
        self.out = self.dir / "out.md"
        self.log = self.dir / "log.txt"

    def compose(self, *extra, commit=COMMIT, date=DATE):
        return run_notes(
            self.dir, self.out, "--repo", REPO, "--branch", "main",
            "--commit", commit, "--date", date, *extra,
        )

    def test_names_the_commit_and_date_says_untested_and_lists_the_commits(self):
        self.log.write_text(f"{OTHER} fix: a fix (#40)\n{'e' * 40} feat: a feature\n")
        result = self.compose("--since", "v0.3.0", "--log", self.log)
        self.assertEqual(result.returncode, 0, result.stderr)
        body = self.out.read_text()
        self.assertEqual(body, f"""\
## Nightly build

An automatic build of [`ccccccc`](https://github.com/{REPO}/commit/{COMMIT}), the head of `main`, \
built on {DATE}. It is untested and unversioned: the workflow checked the images as it does for a \
release, but no one has tested them, and it is not a pi-forge release. The next nightly build \
replaces it, assets and tag included. For a versioned release, use the newest vX.Y.Z release.

## Changes since v0.3.0

Commits after [v0.3.0](https://github.com/{REPO}/releases/tag/v0.3.0), newest first \
([compare](https://github.com/{REPO}/compare/v0.3.0...{COMMIT})):

- [`ddddddd`](https://github.com/{REPO}/commit/{OTHER}) fix: a fix (#40)
- [`eeeeeee`](https://github.com/{REPO}/commit/{'e' * 40}) feat: a feature

""" + COMMON)

    def test_a_build_of_the_release_commit_lists_no_commits(self):
        self.log.write_text("")
        result = self.compose("--since", "v0.3.0", "--log", self.log)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\n- None: this build is the commit of v0.3.0.\n", self.out.read_text())

    def test_without_a_release_there_is_nothing_to_list(self):
        result = self.compose()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("## Changes\n\nThere is no vX.Y.Z release yet.\n\n## Images\n", self.out.read_text())

    def test_needs_no_notes_file(self):
        # Only common.md is read; releases/nightly.md is never looked for.
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["common.md"])
        self.assertEqual(self.compose().returncode, 0)

    def test_invalid_arguments_fail_and_write_nothing(self):
        self.log.write_text(f"{OTHER} fix\n")
        cases = {
            "is not a full commit SHA": dict(commit="abc1234"),
            "is not a date YYYY-MM-DD": dict(date="22.12.2026"),
        }
        for message, change in cases.items():
            with self.subTest(message=message):
                result = self.compose("--since", "v0.3.0", "--log", self.log, **change)
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
        result = self.compose("--since", "nightly", "--log", self.log)
        self.assertIn("'nightly' is not a release tag vX.Y.Z", result.stderr)
        for extra in (("--since", "v0.3.0"), ("--log", self.log)):
            with self.subTest(extra=extra):
                result = self.compose(*extra)
                self.assertEqual(result.returncode, 2)
                self.assertIn("nightly takes --since and --log together", result.stderr)
        self.log.write_text("abc1234 short sha\n")
        result = self.compose("--since", "v0.3.0", "--log", self.log)
        self.assertEqual(result.returncode, 1)
        self.assertIn("log.txt:1: not '<full commit SHA> <subject>'", result.stderr)
        self.assertFalse(self.out.exists())

    def test_a_common_section_with_a_nightly_heading_fails(self):
        (self.dir / "common.md").write_text(COMMON + "\n## Nightly build\n\nText.\n")
        result = self.compose()
        self.assertEqual(result.returncode, 1)
        self.assertIn("'Nightly build' is also a section of common.md", result.stderr)

    def test_the_repository_common_notes_compose(self):
        result = run_notes(
            HERE.parent / "releases", self.out, "--repo", REPO, "--branch", "main",
            "--commit", COMMIT, "--date", DATE,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.out.read_text().endswith((HERE.parent / "releases/common.md").read_text()))


class FakeGhTest(unittest.TestCase):
    """A workspace, the fake gh and a way to run a step of images.yml."""

    def setUp(self):
        if not shutil.which("jq"):
            self.skipTest("jq is not installed (GitHub's runners have it)")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        (self.ws / "shared").symlink_to(HERE)
        self.fake = self.root / "gh"
        (self.fake / "bin").mkdir(parents=True)
        (self.fake / "bin/gh").write_text(FAKE_GH)
        (self.fake / "bin/gh").chmod(0o755)
        (self.fake / "calls").write_text("")
        self.output = self.root / "github-output"
        self.output.write_text("")
        self.env = {
            **os.environ,
            "PATH": f"{self.fake / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH": str(self.fake),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_OUTPUT": str(self.output),
            "GITHUB_RUN_ID": "4242",
            "GH_TOKEN": "x",
            "GH_REPO": REPO,
        }
        self.set_state(releases=[], tags={})

    def set_state(self, **state):
        (self.fake / "state.json").write_text(json.dumps({"default_branch": "main", **state}))

    def state(self):
        return json.loads((self.fake / "state.json").read_text())

    def calls(self):
        return (self.fake / "calls").read_text().splitlines()

    def run_step(self, step, **env):
        script = step_script(WORKFLOW, step)
        self.assertNotIn("${{", script, "an expression the test does not substitute")
        return subprocess.run(
            ["bash", "-c", script], cwd=self.ws, env={**self.env, **env},
            capture_output=True, text=True,
        )


class SourceStepTest(FakeGhTest):
    """The `source` job: what a run builds and whether it publishes."""

    def select(self, event, ref, nightly="", status=0):
        result = self.run_step(SOURCE_STEP, EVENT=event, NIGHTLY=nightly, REF=ref, COMMIT=COMMIT)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        self.output.write_text("")
        return outputs, result

    def published_nightly(self, commit, draft=False):
        self.set_state(
            releases=[release(1, "v0.3.0"), release(2, "nightly", draft=draft)],
            tags={"v0.3.0": OTHER, **({} if draft else {"nightly": commit})},
        )

    def test_pull_requests_and_plain_dispatches_test_the_build(self):
        # A pull request runs the checks only; a dispatch builds images.
        for event, ref, nightly, images in (
            ("pull_request", "refs/pull/41/merge", "", "false"),
            ("workflow_dispatch", "refs/heads/main", "false", "true"),
        ):
            with self.subTest(event=event):
                outputs, _ = self.select(event, ref, nightly)
                self.assertEqual(outputs["kind"], "test")
                self.assertEqual(outputs["tag"], "v0.0.0-test")
                self.assertEqual((outputs["publish"], outputs["build"]), ("false", "true"))
                self.assertEqual(outputs["images"], images)
        self.assertEqual(self.calls(), [], "a test run asks GitHub nothing")

    def test_a_tag_push_publishes_its_release(self):
        outputs, _ = self.select("push", "refs/tags/v1.2.3")
        self.assertEqual(
            {k: outputs[k] for k in ("kind", "tag", "commit", "publish", "build", "images")},
            {"kind": "tag", "tag": "v1.2.3", "commit": COMMIT, "publish": "true", "build": "true",
             "images": "true"},
        )
        self.assertEqual(self.calls(), [])

    def test_a_scheduled_run_on_the_default_branch_publishes_the_nightly(self):
        self.published_nightly(OTHER)
        for event, nightly in (("schedule", ""), ("workflow_dispatch", "true")):
            with self.subTest(event=event):
                outputs, _ = self.select(event, "refs/heads/main", nightly)
                self.assertEqual(
                    {k: outputs[k] for k in ("kind", "tag", "commit", "branch", "publish", "build", "images")},
                    {"kind": "nightly", "tag": "nightly", "commit": COMMIT, "branch": "main",
                     "publish": "true", "build": "true", "images": "true"},
                )
                self.assertRegex(outputs["date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_the_default_branch_is_resolved_at_run_time(self):
        self.set_state(default_branch="trunk", releases=[], tags={})
        outputs, _ = self.select("schedule", "refs/heads/trunk")
        self.assertEqual((outputs["branch"], outputs["publish"]), ("trunk", "true"))
        outputs, result = self.select("schedule", "refs/heads/main")
        self.assertEqual((outputs["branch"], outputs["publish"]), ("trunk", "false"))
        self.assertIn("Only a run on trunk publishes the nightly", result.stdout)
        self.assertNotIn("main", WORKFLOW.read_text(encoding="utf-8").split("\njobs:\n", 1)[1])

    def test_a_nightly_of_the_same_commit_is_not_built_again(self):
        self.published_nightly(COMMIT)
        outputs, result = self.select("schedule", "refs/heads/main")
        self.assertEqual((outputs["publish"], outputs["build"]), ("true", "false"))
        self.assertIn(f"already of {COMMIT}; nothing to build", result.stdout)

    def test_only_a_published_nightly_counts(self):
        # A draft left by a failed run, or a tag without its release.
        self.published_nightly(COMMIT, draft=True)
        outputs, _ = self.select("schedule", "refs/heads/main")
        self.assertEqual(outputs["build"], "true")
        self.set_state(releases=[], tags={"nightly": COMMIT})
        outputs, _ = self.select("schedule", "refs/heads/main")
        self.assertEqual(outputs["build"], "true")
        # A tag with a similar name is another tag.
        self.set_state(releases=[release(2, "nightly")], tags={"nightly": OTHER, "nightly-old": COMMIT})
        outputs, _ = self.select("schedule", "refs/heads/main")
        self.assertEqual(outputs["build"], "true")

    def test_a_dispatch_from_another_branch_builds_but_never_publishes(self):
        self.published_nightly(COMMIT)
        outputs, result = self.select("workflow_dispatch", "refs/heads/feature", "true")
        self.assertEqual(
            {k: outputs[k] for k in ("kind", "tag", "publish", "build", "images")},
            {"kind": "nightly", "tag": "nightly", "publish": "false", "build": "true", "images": "true"},
        )
        self.assertIn("this run on refs/heads/feature builds without publishing", result.stdout)
        self.assertEqual(self.calls(), [f"api repos/{REPO} --jq .default_branch"])

    def test_a_failed_lookup_fails_the_run(self):
        self.set_state(releases=[], tags={}, fail=[f"api --paginate repos/{REPO}/releases?per_page=100 --jq "
                                                  '.[] | select(.tag_name == "nightly" and (.draft | not)) | .id'])
        outputs, result = self.select("schedule", "refs/heads/main", status=1)
        self.assertEqual(outputs, {})
        self.assertIn("HTTP 502", result.stderr)


class NightlyNotesStepTest(FakeGhTest):
    """The notes step: commits since the newest published v* release."""

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "-C", str(self.ws), *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def setUp(self):
        super().setUp()
        (self.ws / "releases").mkdir()
        (self.ws / "releases/common.md").write_text(COMMON)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "feat: the first release")
        self.git("tag", "v1.0.0")
        self.git("commit", "-q", "--allow-empty", "-m", "fix: after v1.0.0 (#2)")
        self.git("tag", "v1.1.0")
        self.git("commit", "-q", "--allow-empty", "-m", "feat: after v1.1.0 (#3)")
        self.git("commit", "-q", "--allow-empty", "-m", "docs: the head")
        self.head = self.git("rev-parse", "HEAD")

    def compose(self):
        result = self.run_step(NOTES_STEP, COMMIT=self.head, BRANCH="main", DATE=DATE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return (self.ws / "release-notes.md").read_text()

    def test_lists_the_commits_since_the_newest_published_v_release(self):
        self.set_state(tags={}, releases=[
            release(1, "v1.0.0", published_at="2026-01-01T00:00:00Z"),
            release(2, "v1.1.0", published_at="2026-02-01T00:00:00Z"),
            # Neither a draft nor the nightly itself is a release to compare with.
            release(3, "v2.0.0", draft=True),
            release(4, "nightly", published_at="2026-12-01T00:00:00Z"),
        ])
        body = self.compose()
        self.assertIn(f"An automatic build of [`{self.head[:7]}`](https://github.com/{REPO}/commit/{self.head}), "
                      f"the head of `main`, built on {DATE}.", body)
        self.assertIn("## Changes since v1.1.0\n", body)
        subjects = re.findall(r"^- \[`[0-9a-f]{7}`\]\(\S+\) (.*)$", body, re.M)
        self.assertEqual(subjects, ["docs: the head", "feat: after v1.1.0 (#3)"])
        self.assertTrue(body.endswith(COMMON))
        self.assertFalse((self.ws / "releases/nightly.md").exists())

    def test_without_a_v_release_lists_nothing(self):
        self.set_state(tags={}, releases=[release(4, "nightly")])
        self.assertIn("There is no vX.Y.Z release yet.", self.compose())


class ReplaceStepTest(FakeGhTest):
    """The publish step: a complete draft first, then the swap."""

    def setUp(self):
        super().setUp()
        (self.ws / "release").mkdir()
        for name in ("SHA256SUMS", "pi-forge-ao.img.xz"):
            (self.ws / "release" / name).write_text(name)
        (self.ws / "release-notes.md").write_text("## Nightly build\n\nNotes.\n")
        self.versioned = release(1, "v0.3.0", prerelease=True)
        self.set_state(
            releases=[
                self.versioned,
                release(2, "nightly", target_commitish=OTHER),
                # A draft that an earlier, failed attempt left.
                release(3, "nightly-draft-1000", draft=True),
            ],
            tags={"v0.3.0": "0" * 40, "nightly": OTHER},
        )

    def replace(self, status=0):
        result = self.run_step(REPLACE_STEP, COMMIT=COMMIT)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def test_replaces_the_release_and_its_tag(self):
        self.replace()
        state = self.state()
        self.assertEqual(state["tags"], {"v0.3.0": "0" * 40, "nightly": COMMIT})
        self.assertEqual(state["releases"][0], self.versioned, "a v* release is never changed")
        self.assertEqual(len(state["releases"]), 2)
        nightly = state["releases"][1]
        self.assertEqual(
            {k: nightly[k] for k in ("tag_name", "name", "draft", "prerelease", "make_latest", "target_commitish", "body")},
            {"tag_name": "nightly", "name": "pi-forge nightly", "draft": False, "prerelease": True,
             "make_latest": False, "target_commitish": COMMIT, "body": "## Nightly build\n\nNotes.\n"},
        )
        self.assertEqual(sorted(nightly["assets"]), ["SHA256SUMS", "pi-forge-ao.img.xz"])

    def test_the_previous_nightly_is_deleted_only_after_the_upload(self):
        self.replace()
        calls = self.calls()
        create = next(i for i, c in enumerate(calls) if c.startswith("release create nightly-draft-4242 "))
        deletes = [i for i, c in enumerate(calls) if "--method DELETE" in c]
        self.assertEqual(calls[deletes[0]], f"api --method DELETE repos/{REPO}/releases/3")
        self.assertLess(deletes[0], create)
        self.assertEqual(
            [calls[i] for i in deletes[1:]],
            [f"api --method DELETE repos/{REPO}/releases/2", f"api --method DELETE repos/{REPO}/git/refs/tags/nightly"],
        )
        self.assertTrue(all(i > create for i in deletes[1:]))
        self.assertEqual(
            calls[-1],
            f"release edit nightly-draft-4242 --tag nightly --target {COMMIT} --draft=false --prerelease --latest=false",
        )

    def test_a_failed_upload_leaves_the_previous_nightly(self):
        before = self.state()
        create = (f"release create nightly-draft-4242 release/SHA256SUMS release/pi-forge-ao.img.xz --draft "
                  f"--prerelease --target {COMMIT} --title pi-forge nightly --notes-file release-notes.md")
        self.set_state(**{**before, "fail": [create]})
        self.replace(status=1)
        state = self.state()
        self.assertEqual(state["tags"], before["tags"])
        self.assertEqual([r["tag_name"] for r in state["releases"]], ["v0.3.0", "nightly"])
        self.assertNotIn(f"api --method DELETE repos/{REPO}/releases/2", self.calls())

    def test_the_first_nightly_needs_no_previous_one(self):
        self.set_state(releases=[self.versioned], tags={"v0.3.0": "0" * 40})
        self.replace()
        state = self.state()
        self.assertEqual(state["tags"]["nightly"], COMMIT)
        self.assertEqual([r["tag_name"] for r in state["releases"]], ["v0.3.0", "nightly"])
        self.assertFalse(any("git/refs/tags" in c for c in self.calls()))


class NightlyWorkflowTest(unittest.TestCase):
    """How images.yml runs the nightly."""

    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_runs_daily_and_by_hand(self):
        self.assertRegex(self.text, r"\n  schedule:\n    - cron: '\d+ \d+ \* \* \*'\n")
        self.assertIn("\n      nightly:\n", self.text.split("\n  workflow_dispatch:\n", 1)[1].split("\npermissions:", 1)[0])

    def test_two_nightly_runs_never_overlap(self):
        top = self.text.split("\njobs:\n", 1)[0]
        self.assertIn(
            "concurrency:\n  group: >-\n"
            "    ${{ (github.event_name == 'schedule' || inputs.nightly)\n"
            "    && format('images-nightly-{0}', github.ref)\n"
            "    || format('images-{0}', github.run_id) }}\n"
            "  cancel-in-progress: false\n",
            top,
        )

    def test_publishes_only_after_every_build_with_the_only_write_token(self):
        release_job = job_block("release")
        self.assertIn("\n    if: needs.source.outputs.publish == 'true'\n", release_job)
        self.assertIn("\n    needs: [source, release-notes, ao, raspios, nixos]\n", release_job)
        self.assertNotRegex(release_job, r"always\(\)|failure\(\)|cancelled\(\)|continue-on-error")
        self.assertEqual(self.text.count("contents: write"), 1)
        # The jobs of each OS can write nothing and get no secrets.
        build_os = BUILD_OS.read_text(encoding="utf-8")
        self.assertRegex(build_os, r"\npermissions:\n  contents: read\n")
        self.assertNotRegex(build_os, r": write|secrets")
        self.assertNotRegex(self.text, r"secrets: inherit|\n    permissions:(?!\n      contents: write\n)")
        self.assertIn("permissions:\n      contents: write\n", release_job)
        self.assertRegex(self.text, r"\npermissions:\n  contents: read\n")
        self.assertNotRegex(self.text, r"secrets\.(?!GITHUB_TOKEN\b)")

    def test_a_nightly_run_builds_every_image(self):
        # A dispatch leaves out only the OS its image family does not name,
        # and not even that one for the nightly.
        for job, other in (("raspios", "nixos"), ("nixos", "raspberry-pi-os")):
            with self.subTest(job=job):
                block = job_block(job)
                self.assertIn(
                    "      (inputs.nightly || github.event_name != 'workflow_dispatch'"
                    f" || inputs.image_family != '{other}')\n",
                    block,
                )
                self.assertIn(f"\n      os: {job}\n", block)
                self.assertIn("\n      tag: ${{ needs.source.outputs.tag }}\n", block)
                self.assertIn("\n      build: ${{ needs.source.outputs.images == 'true' }}\n", block)

    def test_the_nightly_and_tag_steps_are_separate(self):
        release_job = job_block("release")
        for step, kind in (
            ("Compose the release notes", "tag"),
            ("Publish verified assets", "tag"),
            ("Compose the nightly release notes", "nightly"),
            ("Replace the nightly prerelease", "nightly"),
        ):
            with self.subTest(step=step):
                self.assertIn(f"- name: {step}\n        if: needs.source.outputs.kind == '{kind}'\n", release_job)
        # The notes need the history and tags. `&& 0 ||` would always give 1.
        self.assertIn("fetch-depth: ${{ needs.source.outputs.kind == 'nightly' && '0' || '1' }}", release_job)
        # Both verify the assets in the same step, which runs for both.
        self.assertIn("- name: Verify and assemble release assets\n        run: |\n", release_job)
        self.assertNotIn("--latest\n", release_job)
        self.assertNotRegex(release_job, r"--latest(?!=false)")


if __name__ == "__main__":
    unittest.main()
