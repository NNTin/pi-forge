"""The Pages workflow: publishing rights and the triggers that deploy releases."""
from pathlib import Path
import re
import unittest

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/pages.yml"
IMAGES = WORKFLOW.parent / "images.yml"
# Token scopes that can publish the website.
PUBLISH = {"pages", "id-token"}


def parse_yaml(source):
    """Read the block-style YAML of our workflows; reject what it cannot read.

    The standard library has no YAML parser. Block scalars become one line and
    flow lists stay strings.
    """
    lines = [
        (len(line) - len(line.lstrip(" ")), line.strip())
        for line in source.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    def scalar(value):
        if value[0] in "{&*!#":
            raise ValueError(f"Unsupported YAML: {value}")
        if value[0] in "'\"":
            return value[1:-1]
        return re.sub(r"\s+#.*", "", value)

    def block(i):
        indent = lines[i][0]
        result = [] if lines[i][1].startswith("- ") else {}
        while i < len(lines) and lines[i][0] == indent:
            text = lines[i][1]
            if isinstance(result, list):
                if not text.startswith("- "):
                    raise ValueError(f"Unsupported YAML: {text}")
                if re.match(r"- [\w-]+:( |$)", text):
                    # A mapping starts on the line of its list marker.
                    lines[i] = (indent + 2, text[2:])
                    value, i = block(i)
                else:
                    value, i = scalar(text[2:]), i + 1
                result.append(value)
                continue

            match = re.fullmatch(r"([\w-]+):(?: +(.*))?", text)
            if not match or match[1] in result:
                raise ValueError(f"Unsupported YAML: {text}")
            key, value = match[1], match[2]
            i += 1
            if value in ("|", "|-", ">", ">-"):
                parts = []
                while i < len(lines) and lines[i][0] > indent:
                    parts.append(lines[i][1])
                    i += 1
                value = " ".join(parts)
            elif value:
                value = scalar(value)
            elif i < len(lines) and lines[i][0] > indent:
                value, i = block(i)
            result[key] = value
        return result, i

    result, end = block(0)
    if end != len(lines):
        raise ValueError(f"Unsupported YAML: {lines[end][1]}")
    return result


def writable(workflow, job):
    """Return the scopes that the job's token may write."""
    granted = job.get("permissions", workflow.get("permissions"))
    if granted == "read-all":
        return set()
    if not isinstance(granted, dict):
        # "write-all", or the repository's default, which may allow writing.
        return PUBLISH | {"contents"}
    return {
        scope for scope, access in granted.items()
        if access not in ("read", "none")
    }


class PagesWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = parse_yaml(WORKFLOW.read_text(encoding="utf-8"))
        cls.jobs = workflow["jobs"]
        cls.writable = {
            name: writable(workflow, job) for name, job in cls.jobs.items()
        }

    def test_jobs_with_publishing_rights_only_deploy(self):
        publishing = [n for n, s in self.writable.items() if s & PUBLISH]
        self.assertTrue(publishing, "No job can publish")
        for name in publishing:
            with self.subTest(job=name):
                job = self.jobs[name]
                # A called workflow, a container or a service runs other code.
                self.assertFalse({"uses", "container", "services"} & set(job))
                for step in job["steps"]:
                    self.assertNotIn("run", step)
                    self.assertRegex(
                        step.get("uses", ""), r"^actions/deploy-pages@"
                    )

    def test_the_build_job_can_write_nothing(self):
        self.assertIn("build", self.jobs)
        self.assertEqual(self.writable["build"], set())


class ReleaseDeployTest(unittest.TestCase):
    """Both ways of publishing a release deploy the website (pi-forge#25)."""

    @classmethod
    def setUpClass(cls):
        cls.on = parse_yaml(WORKFLOW.read_text(encoding="utf-8"))["on"]

    def test_a_release_published_by_hand_deploys(self):
        self.assertEqual(self.on["release"], {"types": "[published]"})

    def test_a_release_published_by_the_image_workflow_deploys(self):
        # Its GITHUB_TOKEN starts no release event: the image run's completion
        # starts the deploy.
        name = re.search(
            r"^name: (.+)$", IMAGES.read_text(encoding="utf-8"), re.M
        )[1]
        self.assertEqual(
            self.on["workflow_run"],
            {"workflows": f"[{name}]", "types": "[completed]"},
        )

    def test_only_a_tag_push_image_run_deploys(self):
        # The nightly image runs (schedule or workflow_dispatch, pi-forge#41)
        # publish with GITHUB_TOKEN, which starts no release event, and their
        # workflow_run is skipped: only push runs deploy, and the image
        # workflow runs on push for v* tags only.
        workflow = parse_yaml(WORKFLOW.read_text(encoding="utf-8"))
        condition = (
            "github.event_name != 'workflow_run' || "
            "(github.event.workflow_run.conclusion == 'success' && "
            "github.event.workflow_run.event == 'push')"
        )
        self.assertEqual(workflow["jobs"]["build"]["if"], condition)
        self.assertIn(condition, workflow["concurrency"]["group"])
        self.assertEqual(workflow["jobs"]["deploy"]["needs"], "build")
        images = parse_yaml(IMAGES.read_text(encoding="utf-8"))["on"]
        self.assertEqual(images["push"], {"tags": ["v*"]})
        self.assertIn("schedule", images)
        self.assertNotIn("release", images)

    def test_the_official_lite_entry_is_refreshed_weekly(self):
        self.assertEqual(len(self.on["schedule"]), 1)
        self.assertRegex(
            self.on["schedule"][0]["cron"], r"^\S+ \S+ \* \* \d$"
        )


if __name__ == "__main__":
    unittest.main()
