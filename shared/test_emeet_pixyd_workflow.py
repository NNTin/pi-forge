""".github/workflows/emeet-pixyd.yml: the native emeet-pixyd builds."""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from workflow_steps import ROOT, job_block, step_script, steps

WORKFLOW = ROOT / ".github/workflows/emeet-pixyd.yml"
SMOKE = "Smoke-test the binary"

# Stands in for emeet-pixyd: --version prints FAKE_VERSION; the daemon serves
# the directory FAKE_SERVE on EMEET_PIXYD_WEB_ADDR, or exits if it is unset.
FAKE = """\
#!/usr/bin/env bash
set -euo pipefail
if [ "${1:-}" = --version ]; then
  echo "emeet-pixyd $FAKE_VERSION"
  exit 0
fi
[ -n "${FAKE_SERVE:-}" ] || { echo "no camera, giving up" >&2; exit 1; }
exec python3 -m http.server --bind "${EMEET_PIXYD_WEB_ADDR%:*}" "${EMEET_PIXYD_WEB_ADDR##*:}" \\
  --directory "$FAKE_SERVE"
"""


class Workflow(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_builds_natively_on_both_runners(self):
        build = job_block(WORKFLOW, "build")
        self.assertIn("- arch: arm64\n            runner: ubuntu-24.04-arm", build)
        self.assertIn("- arch: amd64\n            runner: ubuntu-24.04\n", build)
        self.assertIn("runs-on: ${{ matrix.runner }}", build)

    def test_artifact_names_hold_arch_and_commit(self):
        name = "emeet-pixyd-linux-${{ matrix.arch }}-${{ needs.resolve.outputs.sha }}"
        self.assertIn(f"name: {name}", job_block(WORKFLOW, "build"))
        for arch in ("arm64", "amd64"):
            self.assertIn(
                f"value: emeet-pixyd-linux-{arch}-${{{{ jobs.resolve.outputs.sha }}}}", self.text
            )

    def test_callable_from_other_repositories(self):
        # A called workflow runs in the caller's repository: `./` would be its.
        self.assertIn("workflow_call:", self.text)
        self.assertIn("workflow_dispatch:", self.text)
        self.assertNotRegex(self.text, r"uses: \./")
        for trigger in ("workflow_call", "workflow_dispatch"):
            block = self.text.split(f"  {trigger}:\n", 1)[1]
            self.assertRegex(block, r"repository:\n.*\n.*\n +default: LarsArtmann/emeet-pixyd")
            self.assertRegex(block, r"ref:\n.*\n.*\n +default: ''")

    def test_third_party_actions_are_pinned(self):
        for action in re.findall(r"uses: (\S+)", self.text):
            self.assertRegex(action, r"^actions/[\w-]+@v\d+$")

    def test_every_step_script_is_found(self):
        names = [step.name for step in steps(WORKFLOW)]
        self.assertEqual(names, ["Read the commit and version", "Build the binary", SMOKE])


@unittest.skipUnless(shutil.which("curl") and shutil.which("jq"), "needs curl and jq")
class Smoke(unittest.TestCase):
    """The smoke test's script, run against a fake binary."""

    def run_smoke(self, version="v0.7.0", reported="v0.7.0", serve=True, spec=None):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        binary = work / "emeet-pixyd"
        binary.write_text(FAKE)
        binary.chmod(0o755)
        site = work / "site"
        site.mkdir()
        if spec is None:
            spec = {"openapi": "3.1.0", "info": {"version": reported}, "paths": {"/api/status": {}}}
        (site / "openapi.json").write_text(json.dumps(spec))
        env = {
            **os.environ,
            "BINARY": str(binary),
            "VERSION": version,
            "OPENAPI": str(work / "openapi.json"),
            "FAKE_VERSION": reported,
        }
        if serve:
            env["FAKE_SERVE"] = str(site)
        result = subprocess.run(
            ["bash", "-c", step_script(WORKFLOW, SMOKE)],
            env=env, capture_output=True, text=True, timeout=60,
        )
        return result, work / "openapi.json"

    def test_passes_when_the_daemon_serves_its_api(self):
        result, served = self.run_smoke()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("openapi.json: version v0.7.0, 1 paths", result.stdout)
        self.assertEqual(json.loads(served.read_text())["info"]["version"], "v0.7.0")

    def test_fails_on_another_version(self):
        result, _ = self.run_smoke(reported="v0.6.0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--version printed 'emeet-pixyd v0.6.0'", result.stdout)

    def test_fails_when_the_daemon_exits(self):
        result, _ = self.run_smoke(serve=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no camera, giving up", result.stdout)
        self.assertIn("did not serve /openapi.json", result.stdout)

    def test_fails_on_an_empty_api(self):
        result, _ = self.run_smoke(spec={"info": {"version": "v0.7.0"}, "paths": {}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("0 paths", result.stdout)


if __name__ == "__main__":
    unittest.main()
