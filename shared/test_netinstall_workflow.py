""".github/workflows/netinstall.yml: which runs publish the server and chart.

The selection and the skip of a published version only matter on tag pushes,
the schedule and dispatches, so these tests run those steps, read from the
workflow, as the jobs would: the skip against a fake helm that knows which
chart versions are published.
"""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from workflow_steps import ROOT, job_block, step_script, steps

WORKFLOW = ROOT / ".github/workflows/netinstall.yml"
SELECT_STEP = "Select what this run publishes"
SKIP_STEP = "Skip a version that is already published"
COMMIT = "a2b3e69c00d2" + "f" * 28
NIGHTLY = "0.0.0-nightly.ga2b3e69c00d2"
TEST = {"version": "0.0.0-test", "publish": "false"}
PUBLISHED_NIGHTLY = {"version": NIGHTLY, "publish": "true"}

# Stands in for helm: `helm show chart oci://REPOSITORY/CHART --version V`
# succeeds for the versions in $FAKE_HELM/published, one per line.
FAKE_HELM = """\
#!/usr/bin/env bash
set -euo pipefail
echo "$*" >>"$FAKE_HELM/calls"
[[ $1 == show && $2 == chart && $4 == --version ]] || { echo "unexpected: $*" >&2; exit 2; }
[[ $3 == oci://ghcr.io/nntin/charts/pi-forge-netinstall ]] || { echo "wrong chart: $3" >&2; exit 2; }
grep -qxF -- "$5" "$FAKE_HELM/published" || { echo "Error: $3:$5: not found" >&2; exit 1; }
echo "name: pi-forge-netinstall"
echo "version: $5"
"""


class StepTest(unittest.TestCase):
    """A workspace and a way to run a step of netinstall.yml."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "github-output"
        self.output.write_text("")
        self.env = {**os.environ, "GITHUB_OUTPUT": str(self.output)}

    def run_step(self, step, **env):
        script = step_script(WORKFLOW, step)
        self.assertNotIn("${{", script, "an expression the test does not substitute")
        result = subprocess.run(
            ["bash", "-c", script], cwd=self.root, env={**self.env, **env},
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        self.output.write_text("")
        return outputs, result


class SelectTest(StepTest):
    """The `source` job: the version a run builds and whether it publishes."""

    def select(self, event, ref, default_branch="main"):
        outputs, result = self.run_step(
            SELECT_STEP, EVENT=event, REF=ref, COMMIT=COMMIT, DEFAULT_BRANCH=default_branch,
        )
        self.assertEqual(set(outputs), {"version", "publish"})
        return outputs, result

    def test_a_dispatch_on_the_default_branch_publishes_what_the_nightly_would(self):
        nightly, _ = self.select("schedule", "refs/heads/main")
        dispatch, _ = self.select("workflow_dispatch", "refs/heads/main")
        self.assertEqual(nightly, PUBLISHED_NIGHTLY)
        self.assertEqual(dispatch, nightly)

    def test_the_default_branch_is_resolved_at_run_time(self):
        for event in ("schedule", "workflow_dispatch"):
            with self.subTest(event=event):
                self.assertEqual(self.select(event, "refs/heads/trunk", "trunk")[0], PUBLISHED_NIGHTLY)
                self.assertEqual(self.select(event, "refs/heads/main", "trunk")[0], TEST)

    def test_a_dispatch_on_another_branch_or_a_tag_publishes_nothing(self):
        for ref in ("refs/heads/feature", "refs/heads/main-backup", "refs/heads/x/main",
                    "refs/tags/v1.2.3", "refs/tags/main"):
            with self.subTest(ref=ref):
                self.assertEqual(self.select("workflow_dispatch", ref)[0], TEST)

    def test_a_schedule_on_another_branch_publishes_nothing(self):
        self.assertEqual(self.select("schedule", "refs/heads/feature")[0], TEST)

    def test_pull_requests_publish_nothing(self):
        for ref in ("refs/pull/80/merge", "refs/heads/main"):
            with self.subTest(ref=ref):
                self.assertEqual(self.select("pull_request", ref)[0], TEST)

    def test_without_a_default_branch_nothing_publishes(self):
        for event, ref in (("workflow_dispatch", "refs/heads/main"), ("schedule", "refs/heads/"),
                           ("workflow_dispatch", "refs/heads/")):
            with self.subTest(event=event, ref=ref):
                self.assertEqual(self.select(event, ref, "")[0], TEST)

    def test_a_tag_push_publishes_its_version(self):
        self.assertEqual(self.select("push", "refs/tags/v1.2.3")[0], {"version": "1.2.3", "publish": "true"})
        self.assertEqual(self.select("push", "refs/tags/v10.0.42")[0], {"version": "10.0.42", "publish": "true"})

    def test_an_invalid_tag_publishes_nothing(self):
        for tag in ("v1.2", "v1.2.3-rc1", "v1.2.3.4", "vnext", "v", "1.2.3"):
            with self.subTest(tag=tag):
                outputs, result = self.select("push", f"refs/tags/{tag}")
                self.assertEqual(outputs, TEST)
        _, result = self.select("push", "refs/tags/v1.2")
        self.assertIn("::notice::refs/tags/v1.2 is not a vX.Y.Z tag", result.stdout)


class SkipTest(StepTest):
    """The publish job publishes a version once: whichever run comes first."""

    def setUp(self):
        super().setUp()
        self.fake = self.root / "helm"
        (self.fake / "bin").mkdir(parents=True)
        (self.fake / "bin/helm").write_text(FAKE_HELM)
        (self.fake / "bin/helm").chmod(0o755)
        (self.fake / "published").write_text("0.9.0\n")
        (self.fake / "calls").write_text("")
        self.env.update(
            PATH=f"{self.fake / 'bin'}{os.pathsep}{os.environ['PATH']}",
            FAKE_HELM=str(self.fake),
            CHART_REPOSITORY="ghcr.io/nntin/charts",
            CHART="pi-forge-netinstall",
        )

    def skip(self, version):
        outputs, result = self.run_step(SKIP_STEP, VERSION=version)
        return outputs["skip"], result

    def test_a_new_commit_publishes(self):
        skip, result = self.skip(NIGHTLY)
        self.assertEqual(skip, "false")
        self.assertNotIn("already published", result.stdout)
        self.assertEqual(
            (self.fake / "calls").read_text(),
            f"show chart oci://ghcr.io/nntin/charts/pi-forge-netinstall --version {NIGHTLY}\n",
        )

    def test_a_commit_already_published_is_skipped(self):
        # The nightly, or an earlier dispatch, published this commit.
        with open(self.fake / "published", "a") as published:
            published.write(NIGHTLY + "\n")
        skip, result = self.skip(NIGHTLY)
        self.assertEqual(skip, "true")
        self.assertIn(f"::notice::pi-forge-netinstall {NIGHTLY} is already published", result.stdout)

    def test_another_published_version_does_not_count(self):
        self.assertEqual(self.skip("0.9.1")[0], "false")
        self.assertEqual(self.skip("0.9.0")[0], "true")


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def block(self, key, indent=""):
        """The lines of the top-level KEY, or of KEY at INDENT, up to the next key."""
        lines = self.text.splitlines()
        start = lines.index(f"{indent}{key}:")
        end = next(
            (i for i in range(start + 1, len(lines))
             if lines[i].strip() and not lines[i].startswith("#")
             and len(lines[i]) - len(lines[i].lstrip(" ")) <= len(indent)),
            len(lines),
        )
        return "\n".join(lines[start:end]).rstrip()

    def test_the_dispatch_takes_no_inputs(self):
        # Nothing a maintainer types can change what a dispatch publishes.
        self.assertEqual(self.block("workflow_dispatch", "  "), "  workflow_dispatch:")
        self.assertIsNone(re.search(r"^ *inputs:", self.text, re.MULTILINE), "the workflow declares inputs")
        self.assertIsNone(re.search(r"\binputs\.", self.text), "the workflow reads inputs")

    def test_the_triggers(self):
        self.assertEqual(
            self.block("on"),
            "on:\n  pull_request:\n  push:\n    tags:\n      - 'v*'\n"
            "  schedule:\n    - cron: '23 3 * * *'\n  workflow_dispatch:",
        )

    def test_runs_of_one_ref_share_a_group_whatever_started_them(self):
        # The schedule and dispatches of the default branch wait for each
        # other; only pull requests cancel a running run.
        self.assertEqual(
            self.block("concurrency"),
            "concurrency:\n  group: netinstall-${{ github.ref }}\n"
            "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
        )

    def test_publishing_is_serialised_and_never_cancelled(self):
        publish = job_block(WORKFLOW, "publish")
        self.assertIn("    if: needs.source.outputs.publish == 'true'\n", publish)
        self.assertIn("    needs: [source, installer, chart, image]\n", publish)
        self.assertIn(
            "    concurrency:\n      group: netinstall-publish\n      cancel-in-progress: false\n", publish,
        )
        self.assertEqual(publish.count("packages: write"), 1)
        for job in ("source", "installer", "chart", "image"):
            with self.subTest(job=job):
                self.assertNotIn("packages: write", job_block(WORKFLOW, job))

    def test_every_push_waits_for_the_skip(self):
        publish = job_block(WORKFLOW, "publish")
        names = [step.name for step in steps(WORKFLOW) if f"- name: {step.name}\n" in publish]
        after = names[names.index(SKIP_STEP) + 1:]
        self.assertEqual(after, [
            "Push the image", "Push the chart with the image's digest", "Move the tag deploy to this chart",
        ])
        for name in after:
            with self.subTest(step=name):
                step = publish.split(f"- name: {name}\n", 1)[1]
                self.assertRegex(step, r"^\s+(id: \w+\n\s+)?if: steps\.published\.outputs\.skip == 'false'\n")

    def test_every_published_version_comes_from_the_selection(self):
        # The publish job takes its version from the source job only.
        publish = job_block(WORKFLOW, "publish")
        versions = re.findall(r"^ +VERSION: (.*)$", publish, re.MULTILINE)
        self.assertTrue(versions)
        self.assertEqual(set(versions), {"${{ needs.source.outputs.version }}"})


if __name__ == "__main__":
    unittest.main()
