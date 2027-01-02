""".github/workflows/netinstall.yml: which runs publish the server, the control
page and the chart.

The selection, the skip of a published version and the move of `deploy` only
matter on tag pushes, the schedule and dispatches, so these tests run those
steps, read from the workflow, as the jobs would: the skip against a fake helm
that knows which chart versions are published, the move against a fake curl
that answers as GitHub Container Registry.
"""
import hashlib
import json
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
MOVE_STEP = "Move the tag deploy to this chart"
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


# Stands in for curl against GitHub Container Registry: a token for the
# chart's repository, and its manifests in $FAKE_REGISTRY/manifests/<tag>,
# read with GET or HEAD and written with PUT. Like curl -f, it fails with 22
# on a missing manifest.
FAKE_CURL = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path

root = Path(os.environ["FAKE_REGISTRY"])
args = sys.argv[1:]
with open(root / "calls", "a") as calls:
    calls.write(" ".join(args) + "\n")
url = next(a for a in args if a.startswith("https://"))
method = args[args.index("-X") + 1] if "-X" in args else "HEAD" if "-I" in args else "GET"
headers = [args[i + 1] for i, a in enumerate(args) if a == "-H"]

def fail(message):
    print(f"curl: (22) {message}", file=sys.stderr)
    sys.exit(22)

prefix = "https://ghcr.io/"
if url == prefix + "token?service=ghcr.io&scope=repository:nntin/charts/pi-forge-netinstall:pull,push":
    assert "-u" in args
    print(json.dumps({"token": "fake-registry-token"}))
    sys.exit(0)
manifests = prefix + "v2/nntin/charts/pi-forge-netinstall/manifests/"
if not url.startswith(manifests) or "Authorization: Bearer fake-registry-token" not in headers:
    fail(f"The requested URL returned error: 401 {url}")
tag = url[len(manifests):]
path = root / "manifests" / tag
if method == "PUT":
    data = args[args.index("--data-binary") + 1]
    path.write_bytes(Path(data[1:]).read_bytes())
    sys.exit(0)
if not path.exists():
    fail("The requested URL returned error: 404")
body = path.read_bytes()
if method == "HEAD":
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    sys.stdout.write(f"HTTP/2 200\r\ncontent-type: application/vnd.oci.image.manifest.v1+json\r\n"
                     f"docker-content-digest: {digest}\r\n\r\n")
elif "-o" in args:
    Path(args[args.index("-o") + 1]).write_bytes(body)
else:
    sys.stdout.buffer.write(body)
'''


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


class MoveTest(StepTest):
    """The deploy job: `deploy` ends on the last version published."""

    def setUp(self):
        super().setUp()
        self.registry = self.root / "registry"
        (self.registry / "bin").mkdir(parents=True)
        (self.registry / "manifests").mkdir()
        (self.registry / "bin/curl").write_text(FAKE_CURL)
        (self.registry / "bin/curl").chmod(0o755)
        (self.registry / "calls").write_text("")
        self.runner_temp = self.root / "runner-temp"
        self.runner_temp.mkdir()
        self.env.update(
            PATH=f"{self.registry / 'bin'}{os.pathsep}{os.environ['PATH']}",
            FAKE_REGISTRY=str(self.registry),
            RUNNER_TEMP=str(self.runner_temp),
            CHART_REPOSITORY="ghcr.io/nntin/charts",
            CHART="pi-forge-netinstall",
            GH_TOKEN="x",
            ACTOR="nntin-bot",
        )

    def publish(self, version):
        """The publish job's push of the chart: a manifest of its own."""
        manifest = json.dumps({"schemaVersion": 2, "annotations": {"version": version}})
        (self.registry / "manifests" / version).write_text(manifest)

    def deploy(self):
        """The manifest `deploy` points to, by the version it was pushed as."""
        path = self.registry / "manifests/deploy"
        return json.loads(path.read_text())["annotations"]["version"] if path.exists() else None

    def move(self, version, status=0):
        script = step_script(WORKFLOW, MOVE_STEP)
        self.assertNotIn("${{", script, "an expression the test does not substitute")
        result = subprocess.run(
            ["bash", "-c", script], cwd=self.root, env={**self.env, "VERSION": version},
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def test_moves_deploy_to_its_version(self):
        self.publish("0.9.0")
        result = self.move("0.9.0")
        self.assertEqual(self.deploy(), "0.9.0")
        digest = "sha256:" + hashlib.sha256((self.registry / "manifests/0.9.0").read_bytes()).hexdigest()
        self.assertIn(f"pi-forge-netinstall 0.9.0: {digest}; deploy: {digest}", result.stdout)

    def test_the_last_version_published_wins(self):
        # Whatever the refs: a tag after the nightly, then a nightly after it.
        self.publish(NIGHTLY)
        self.move(NIGHTLY)
        self.publish("1.0.0")
        self.move("1.0.0")
        self.assertEqual(self.deploy(), "1.0.0")
        self.publish("0.0.0-nightly.gb00000000000")
        self.move("0.0.0-nightly.gb00000000000")
        self.assertEqual(self.deploy(), "0.0.0-nightly.gb00000000000")

    def test_a_replaced_waiting_move_ends_where_both_moves_would(self):
        # Two publishes finish while a move runs: GitHub replaces the first
        # one's waiting move with the second's. deploy ends as if both ran.
        both, replaced = self.root / "both", self.root / "replaced"
        for versions, keep in (([NIGHTLY, "1.0.0"], both), (["1.0.0"], replaced)):
            for version in (NIGHTLY, "1.0.0"):
                self.publish(version)
            for version in versions:
                self.move(version)
            (self.registry / "manifests/deploy").rename(keep)
        self.assertEqual(both.read_bytes(), replaced.read_bytes())
        self.assertEqual(json.loads(both.read_text())["annotations"]["version"], "1.0.0")

    def test_a_version_that_is_not_published_leaves_deploy_as_it_is(self):
        self.publish("0.9.0")
        self.move("0.9.0")
        self.move("0.9.1", status=22)
        self.assertEqual(self.deploy(), "0.9.0")


INSTALL_STEP = "Check the ports, TFTP and the install"


class EnrollmentBodyTest(unittest.TestCase):
    """The enroll body of the server's end-to-end step, with the random proof
    of an install, which can start with "-" (pi-forge#124)."""

    def body(self, *arguments):
        script = step_script(WORKFLOW, INSTALL_STEP)
        function = re.search(r"^enrollment\(\) \{\n.*?^\}\n", script, re.M | re.S)
        self.assertTrue(function, "no enrollment() in the step")
        result = subprocess.run(
            ["bash", "-c", 'set -euo pipefail\npublic() { echo "key-$1"; }\ntwo=dc:a6:32:00:00:02\n'
             + function[0] + 'enrollment "$@"', "enrollment", *arguments],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_a_proof_that_looks_like_an_option_is_the_proof(self):
        for proof in ("-hjIg1onlGJAaVqfXD2PqKHBECifr1lk0mDz4PSNSVs", "--help", "-", "--", "--args",
                      "-nAbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abc"):
            with self.subTest(proof=proof):
                self.assertEqual(self.body("a", proof), {
                    "public_key": "key-a", "macs": ["dc:a6:32:00:00:02"], "hostname": "pi-forge-example-2",
                    "proof": proof,
                })

    def test_no_proof_gives_none(self):
        self.assertEqual(self.body("b"), {"public_key": "key-b", "macs": ["dc:a6:32:00:00:02"],
                                          "hostname": "pi-forge-example-2"})
        self.assertNotIn("proof", self.body("b", ""))

    def test_the_step_checks_a_proof_that_starts_with_a_hyphen(self):
        script = step_script(WORKFLOW, INSTALL_STEP)
        self.assertIn('enrollment a "-h$proof" | jq -e --arg proof "-h$proof" \'.proof == $proof\'\n', script)

    def test_no_script_gives_jq_values_as_positional_arguments(self):
        # jq reads options among --args' values: a random value that starts
        # with "-" would be taken for one. Values go in as --arg.
        for path in sorted({*ROOT.glob(".github/workflows/*.yml"), *ROOT.glob(".github/actions/*/action.yml"),
                            *ROOT.glob("os/*/actions/*/action.yml")}):
            for step in steps(path):
                with self.subTest(file=path.name, step=step.name):
                    self.assertNotIn("$ARGS.positional", step.script)
                    self.assertNotRegex(step.script, r"jq .*--(json)?args\b")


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

    def test_pushes_of_different_refs_never_replace_each_other(self):
        # The run's group, per ref, serialises the publishes of one ref. A
        # group of the publish job shared across refs would let GitHub drop
        # a waiting tag publish for a later one of the default branch.
        publish = job_block(WORKFLOW, "publish")
        self.assertIn("    if: needs.source.outputs.publish == 'true'\n", publish)
        self.assertIn("    needs: [source, installer, chart, image, control]\n", publish)
        self.assertNotIn("concurrency:", publish)
        self.assertIn("    outputs:\n      pushed: ${{ steps.published.outputs.skip == 'false' }}\n", publish)

    def test_deploy_moves_one_at_a_time_after_a_push_and_are_never_cancelled(self):
        deploy = job_block(WORKFLOW, "deploy")
        self.assertIn("    needs: [source, publish]\n", deploy)
        self.assertIn("    if: needs.publish.outputs.pushed == 'true'\n", deploy)
        self.assertIn(
            "    concurrency:\n      group: netinstall-deploy\n      cancel-in-progress: false\n", deploy,
        )
        self.assertEqual(re.findall(r"- name: (.*)", deploy), [MOVE_STEP])
        self.assertNotIn("- uses:", deploy)

    def test_the_only_groups_are_the_runs_and_the_deploy_moves(self):
        self.assertEqual(
            re.findall(r"^ *group: (.*)$", self.text, re.MULTILINE),
            ["netinstall-${{ github.ref }}", "netinstall-deploy"],
        )

    def test_only_the_publish_and_deploy_jobs_write_packages(self):
        for job in ("publish", "deploy"):
            with self.subTest(job=job):
                self.assertEqual(job_block(WORKFLOW, job).count("packages: write"), 1)
        for job in ("source", "installer", "chart", "image", "control"):
            with self.subTest(job=job):
                self.assertNotIn("packages: write", job_block(WORKFLOW, job))

    def test_every_push_waits_for_the_skip(self):
        publish = job_block(WORKFLOW, "publish")
        names = [step.name for step in steps(WORKFLOW) if f"- name: {step.name}\n" in publish]
        after = names[names.index(SKIP_STEP) + 1:]
        self.assertEqual(after, ["Push the image", "Push the control page image", "Push the chart with the images' digests"])
        for name in after:
            with self.subTest(step=name):
                step = publish.split(f"- name: {name}\n", 1)[1]
                self.assertRegex(step, r"^\s+(id: \w+\n\s+)?if: steps\.published\.outputs\.skip == 'false'\n")

    def test_the_control_page_publishes_on_the_same_runs(self):
        # Its image is built and tested on every run, and pushed only by the
        # publish job, after the skip, with the server's image and the chart.
        control = job_block(WORKFLOW, "control")
        self.assertIn("    needs: source\n", control)
        self.assertNotIn("docker push", control)
        self.assertNotIn("if:", control.replace("if: always()", ""))
        publish = job_block(WORKFLOW, "publish")
        self.assertIn('docker push "$CONTROL_IMAGE:$VERSION"', publish)
        self.assertIn("CONTROL_DIGEST: ${{ steps.control.outputs.digest }}", publish)
        self.assertEqual(publish.count("docker push"), 2)

    def test_the_chart_pins_both_digests(self):
        values = (ROOT / "netinstall/chart/values.yaml").read_text(encoding="utf-8").splitlines()
        # The publish job's sed finds each placeholder exactly once.
        for line in ('  tag: ""', '  digest: ""', '    tag: ""', '    digest: ""'):
            self.assertEqual(values.count(line), 1, line)
        self.assertLess(values.index('  digest: ""'), values.index("control:"))
        self.assertGreater(values.index('    digest: ""'), values.index("control:"))

    def test_every_published_version_comes_from_the_selection(self):
        # The publish and deploy jobs take their version from the source job only.
        for job in ("publish", "deploy"):
            with self.subTest(job=job):
                versions = re.findall(r"^ +VERSION: (.*)$", job_block(WORKFLOW, job), re.MULTILINE)
                self.assertTrue(versions)
                self.assertEqual(set(versions), {"${{ needs.source.outputs.version }}"})


if __name__ == "__main__":
    unittest.main()
