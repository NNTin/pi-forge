""".github/workflows/emeet-pixyd.yml: the native emeet-pixyd builds."""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

import pins
from workflow_steps import BUILD_OS, IMAGES, ROOT, action, job_block, step_script, steps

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
            self.assertRegex(block, r"repository:\n.*\n.*\n +default: NNTin/emeet-pixyd")
            self.assertRegex(block, r"ref:\n.*\n.*\n +default: ''")

    def test_the_artifact_holds_the_licence_of_the_commit(self):
        self.assertIn('cp LICENSE "$RUNNER_TEMP/out/LICENSE"\n', step_script(WORKFLOW, "Build the binary"))
        self.assertIn("          path: ${{ runner.temp }}/out/*\n", job_block(WORKFLOW, "build"))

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


@unittest.skipUnless(shutil.which("git"), "needs git")
class Resolve(unittest.TestCase):
    """The commit and the version, on a stand-in repository with a tag."""

    def setUp(self):
        self.src = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "a"], ["tag", "v0.7.0"],
                     ["commit", "-q", "--allow-empty", "-m", "b"]):
            subprocess.run(["git", *args], cwd=self.src, env=self.env, check=True)
        self.sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.src, env=self.env,
                                  check=True, capture_output=True, text=True).stdout.strip()

    def resolve(self, version=""):
        output = self.src / ".output"
        env = {**self.env, "REPOSITORY": "NNTin/emeet-pixyd", "VERSION": version, "GITHUB_OUTPUT": str(output)}
        result = subprocess.run(["bash", "-c", step_script(WORKFLOW, "Read the commit and version")],
                                cwd=self.src, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def test_without_a_version_it_is_git_describe(self):
        self.assertEqual(self.resolve()["version"], f"v0.7.0-1-g{self.sha[:7]}")
        self.assertEqual(self.resolve()["sha"], self.sha)

    def test_a_given_version_wins_over_a_later_tag(self):
        # The pinned label of this commit, then the fork tags a later release
        # on it: the build still gets the pinned label, so the image build's
        # check against shared/pins.json still passes.
        label = f"v0.7.0-1-g{self.sha[:7]}"
        subprocess.run(["git", "tag", "v0.8.0"], cwd=self.src, env=self.env, check=True)
        self.assertEqual(self.resolve()["version"], "v0.8.0")
        resolved = self.resolve(label)
        self.assertEqual(resolved["version"], label)
        self.assertEqual(resolved["sha"], self.sha)

    def test_both_triggers_take_the_version(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        for trigger in ("workflow_call", "workflow_dispatch"):
            block = text.split(f"  {trigger}:\n", 1)[1]
            self.assertRegex(block, r"      version:\n.*\n.*\n.*\n +type: string\n +default: ''")
        self.assertIn("VERSION: ${{ inputs.version }}\n", job_block(WORKFLOW, "resolve"))
        # The binary and its smoke test use the resolved version.
        self.assertIn("VERSION: ${{ needs.resolve.outputs.version }}", job_block(WORKFLOW, "build"))


class ImagesCall(unittest.TestCase):
    """images.yml builds the pinned commit once, for Raspberry Pi OS."""

    def test_builds_the_pinned_commit_once(self):
        text = IMAGES.read_text(encoding="utf-8")
        self.assertEqual(text.count("uses: ./.github/workflows/emeet-pixyd.yml"), 1)
        call = job_block(IMAGES, "emeet-pixyd")
        self.assertIn("\n    needs: [release-notes, emeet-pixyd-pin]\n    uses: ./.github/workflows/emeet-pixyd.yml\n", call)
        self.assertIn("      repository: ${{ needs.emeet-pixyd-pin.outputs.repository }}\n", call)
        self.assertIn("      ref: ${{ needs.emeet-pixyd-pin.outputs.commit }}\n", call)
        # With the pinned label, fixed when the pin was made: not git describe.
        self.assertIn("      version: ${{ needs.emeet-pixyd-pin.outputs.version }}\n", call)
        script = step_script(IMAGES, "Read the emeet-pixyd pin")
        for field in ("repository", "commit", "version"):
            self.assertIn(f'echo "{field}=$(python3 shared/pins.py get emeet-pixyd.{field})"', script)

    def test_only_a_run_that_builds_raspberry_pi_os_builds_it(self):
        pin = job_block(IMAGES, "emeet-pixyd-pin")
        self.assertIn("      needs.source.outputs.images == 'true' &&\n", pin)
        self.assertIn(
            "      (inputs.nightly || github.event_name != 'workflow_dispatch' || inputs.image_family != 'nixos')\n", pin
        )

    def test_raspberry_pi_os_gets_the_arm64_artifact_and_nixos_none(self):
        raspios = job_block(IMAGES, "raspios")
        self.assertIn("\n    needs: [source, release-notes, ao, emeet-pixyd]\n", raspios)
        self.assertIn(
            "\n      (needs.emeet-pixyd.result == 'success' || needs.source.outputs.images == 'false') &&\n", raspios
        )
        self.assertIn("\n      emeet-pixyd-artifact: ${{ needs.emeet-pixyd.outputs.artifact-arm64 }}\n", raspios)
        self.assertNotIn("emeet-pixyd", job_block(IMAGES, "nixos"))
        build = job_block(BUILD_OS, "build")
        self.assertIn(
            "      - uses: actions/download-artifact@v8\n"
            "        if: matrix.variant == 'emeet' && inputs.emeet-pixyd-artifact != ''\n"
            "        with:\n"
            "          name: ${{ inputs.emeet-pixyd-artifact }}\n"
            "          path: emeet-pixyd-artifact\n",
            build,
        )

    def test_no_image_downloads_an_upstream_release(self):
        for os_name in ("raspios", "nixos"):
            text = action(os_name, "build").read_text(encoding="utf-8")
            self.assertNotIn("LarsArtmann", text)
            self.assertNotIn("releases/download", text)


class NixosPackage(unittest.TestCase):
    """NixOS builds the pinned commit from source and reports the same label."""

    def test_the_package_reports_the_label_of_the_pins(self):
        package = (ROOT / "os/nixos/packages/emeet-pixyd.nix").read_text(encoding="utf-8")
        self.assertIn("builtins.readFile ../../../shared/pins.json", package)
        self.assertIn("emeet-pixyd.packages.${system}.emeet-pixyd.override { inherit (pin) version; }", package)

    def test_the_images_and_the_vm_tests_install_that_package(self):
        module = (ROOT / "os/nixos/modules/emeet-pixyd.nix").read_text(encoding="utf-8")
        self.assertIn("      package = import ../packages/emeet-pixyd.nix {\n", module)
        self.assertNotIn("emeet-pixyd.packages.", module)

    def test_the_check_builds_it_and_compares_the_label(self):
        flake = (ROOT / "os/nixos/flake.nix").read_text(encoding="utf-8")
        self.assertIn("emeet-pixyd-version = import ./tests/emeet-pixyd-version.nix {", flake)
        test = (ROOT / "os/nixos/tests/emeet-pixyd-version.nix").read_text(encoding="utf-8")
        self.assertIn('"emeet-pixyd ${pin.version}"', test)
        self.assertIn("installed.version != pin.version", test)
        self.assertIn(
            "run: nix build --print-build-logs --no-link .#checks.x86_64-linux.emeet-pixyd-version\n",
            action("nixos", "check").read_text(encoding="utf-8"),
        )


class PinCheck(unittest.TestCase):
    """The Raspberry Pi OS build checks the binary it is given against the pin."""

    STEP = "Check the emeet-pixyd build against the pin"

    def run_check(self, reported, files=("emeet-pixyd", "LICENSE")):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in files:
            (work / name).write_text(FAKE if name == "emeet-pixyd" else "MIT\n")
        env = {**os.environ, "EMEET_PIXYD": str(work), "FAKE_VERSION": reported}
        return subprocess.run(
            ["bash", "-c", step_script(action("raspios", "build"), self.STEP)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )

    @unittest.skipUnless(shutil.which("file"), "needs file")
    def test_passes_for_the_pinned_label(self):
        label = pins.get(pins.load(), "emeet-pixyd.version")
        result = self.run_check(label)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"emeet-pixyd {label}", result.stdout)

    @unittest.skipUnless(shutil.which("file"), "needs file")
    def test_fails_for_another_label(self):
        result = self.run_check("v9.9.9")
        self.assertEqual(result.returncode, 1)
        self.assertIn("reports 'emeet-pixyd v9.9.9', the pin is", result.stderr)

    def test_fails_without_the_licence(self):
        result = self.run_check("v0.7.0", files=("emeet-pixyd",))
        self.assertEqual(result.returncode, 1)
        self.assertIn("LICENSE is not in the emeet-pixyd artifact", result.stderr)


if __name__ == "__main__":
    unittest.main()
