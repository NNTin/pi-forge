"""build-os.yml: the same four jobs for every OS (pi-forge#47).

What differs between the OSes is in the composite actions of each OS and in
its build matrix. The jobs that build do not run for pull requests, so these
tests check the files; test_release_checksums.py runs the checksum steps.
"""
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from test_release_checksums import RELEASE_ASSETS, manifest_name, matrix
from workflow_steps import ACTIONS, BUILD_OS, IMAGES, OSES, ROOT, action, job_block, step_script

JOBS = ["check", "build", "verify", "package"]
# A step that differs between the OSes: the action of one OS and its guard.
OS_STEP = re.compile(
    r"      - uses: \./os/(\w+)/actions/(\w+)\n"
    r"(?:        id: \1\n)?"
    r"        if: inputs\.os == '\1'\n"
)


def declared(path, section):
    """The names a composite action declares under `inputs:` or `outputs:`."""
    block = re.search(rf"^{section}:\n((?:  .*\n|\n)+)", path.read_text(encoding="utf-8"), re.M)
    return re.findall(r"^  ([\w-]+):$", block[1], re.M) if block else []


class MatrixTest(unittest.TestCase):
    def test_raspios_builds_one_image_per_variant(self):
        # Each image serves Pi 3 and Pi 4, so there is no board.
        self.assertEqual(
            matrix("raspios"),
            [{"image": f"pi-forge-{variant}", "variant": variant} for variant in ("ao", "emeet")],
        )

    def test_nixos_builds_every_board_with_every_variant(self):
        self.assertEqual(
            matrix("nixos"),
            [
                {"image": f"pi-forge-nixos-{variant}-{board}", "board": board, "variant": variant}
                for board, variant in itertools.product(("rpi3", "rpi4"), ("ao", "emeet"))
            ],
        )
        # Each is an image of the flake that the check evaluates.
        evaluated = step_script(action("nixos", "check"), "Evaluate all six image configurations")
        for entry in matrix("nixos"):
            self.assertIn(f" {entry['board']}-{entry['variant']}", evaluated)

    def test_the_matrices_and_manifests_are_the_release_assets(self):
        assets = {"AO_REVISION", "SHA256SUMS"}
        for os_name in OSES:
            assets.add(manifest_name(os_name))
            assets.update(f"{entry['image']}.img.xz" for entry in matrix(os_name))
        self.assertEqual(assets, RELEASE_ASSETS)
        self.assertEqual(sorted(p.parent.name for p in ROOT.glob("os/*/matrix.json")), sorted(OSES))

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed (GitHub's runners have it)")
    def test_check_passes_the_matrix_on_as_one_line(self):
        for os_name in OSES:
            with self.subTest(os=os_name), tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / "output"
                result = subprocess.run(
                    ["bash", "-c", step_script(BUILD_OS, "Read the build matrix")], cwd=ROOT,
                    env={**os.environ, "OS": os_name, "GITHUB_OUTPUT": str(output)},
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                (line,) = output.read_text().splitlines()
                name, _, value = line.partition("=")
                self.assertEqual(name, "matrix")
                self.assertEqual(json.loads(value), {"include": matrix(os_name)})

    @unittest.skipUnless(shutil.which("jq"), "jq is not installed (GitHub's runners have it)")
    def test_an_unknown_os_has_no_matrix(self):
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run(
                ["bash", "-c", step_script(BUILD_OS, "Read the build matrix")], cwd=ROOT,
                env={**os.environ, "OS": "debian", "GITHUB_OUTPUT": str(Path(temp) / "output")},
                capture_output=True, text=True,
            )
        self.assertNotEqual(result.returncode, 0)


class ActionsTest(unittest.TestCase):
    def test_every_os_has_the_four_actions(self):
        for os_name in OSES:
            with self.subTest(os=os_name):
                self.assertEqual(
                    sorted(path.parent.name for path in ROOT.glob(f"os/{os_name}/actions/*/action.yml")),
                    sorted(ACTIONS),
                )

    def test_the_actions_of_every_os_have_the_same_inputs_and_outputs(self):
        expected = {
            "check": ([], []),
            "build": (["variant", "board", "ao-artifact", "emeet-pixyd", "identity", "output"], []),
            "verify": (["image", "variant", "board", "name", "release", "commit"], []),
            "package": (["directory", "tag"], ["manifest"]),
        }
        self.assertEqual(sorted(expected), sorted(ACTIONS))
        for name, interface in expected.items():
            for os_name in OSES:
                with self.subTest(action=name, os=os_name):
                    path = action(os_name, name)
                    self.assertEqual((declared(path, "inputs"), declared(path, "outputs")), interface)

    def test_both_ao_variants_use_the_bundle_they_are_given(self):
        # The one bundle of the image workflow, built from NNTin/ao: no
        # action downloads or builds another.
        bundle = '"$AO_ARTIFACT/ao/frontend/dist-host/ao-host-linux-arm64.tar.gz" "$AO_ARTIFACT/ao-revision"'
        for os_name in OSES:
            with self.subTest(os=os_name):
                text = action(os_name, "build").read_text(encoding="utf-8")
                self.assertEqual(text.count(bundle), 1)
                self.assertIn("        AO_ARTIFACT: ${{ inputs.ao-artifact }}\n", text)
                self.assertNotIn("NNTin/ao", text)


class BuildOsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = BUILD_OS.read_text(encoding="utf-8")

    def test_is_called_with_the_os_the_tag_and_whether_to_build(self):
        on = self.text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertTrue(on.startswith("  workflow_call:\n    inputs:\n"))
        self.assertEqual(re.findall(r"^      ([\w-]+):$", on, re.M), ["os", "tag", "build", "emeet-pixyd-artifact"])
        self.assertEqual(re.findall(r"^        type: (\w+)$", on, re.M), ["string", "string", "boolean", "string"])

    def test_has_the_four_jobs_in_order(self):
        jobs = re.findall(r"^  ([\w-]+):$", self.text.split("\njobs:\n", 1)[1], re.M)
        self.assertEqual(jobs, JOBS)
        self.assertIn("\n    needs: check\n    if: inputs.build\n", job_block(BUILD_OS, "build"))
        self.assertIn("\n    needs: [check, build]\n", job_block(BUILD_OS, "verify"))
        self.assertIn("\n    needs: verify\n", job_block(BUILD_OS, "package"))
        # Without images only check runs: the other jobs have no condition
        # that lets them run after a skipped or failed job.
        for job in ("verify", "package"):
            self.assertNotIn("\n    if:", job_block(BUILD_OS, job))
        self.assertNotRegex(self.text, r"always\(\)|failure\(\)|cancelled\(\)|continue-on-error")

    def test_build_and_verify_run_once_per_matrix_entry(self):
        self.assertIn("      matrix: ${{ steps.matrix.outputs.matrix }}\n", job_block(BUILD_OS, "check"))
        for job in ("build", "verify"):
            with self.subTest(job=job):
                block = job_block(BUILD_OS, job)
                self.assertIn("      fail-fast: false\n", block)
                self.assertIn("      matrix: ${{ fromJSON(needs.check.outputs.matrix) }}\n", block)
        for job in ("check", "package"):
            self.assertNotIn("matrix:", job_block(BUILD_OS, job).replace("matrix: ${{ steps.matrix", ""))
        # A skipped job shows its name as written, so no name has an expression.
        self.assertNotRegex(self.text, r"\n    name: .*\$\{\{")

    def test_each_job_runs_the_action_of_the_os(self):
        for job, name in zip(JOBS, ACTIONS):
            with self.subTest(job=job):
                self.assertEqual(OS_STEP.findall(job_block(BUILD_OS, job) + "\n"), [(os_name, name) for os_name in OSES])
        # The actions of a step get the same values, whichever the OS.
        chunks = re.split(r"(?=^      - )", self.text, flags=re.M)
        arguments = {}
        for chunk in chunks:
            step = OS_STEP.match(chunk)
            if step:
                lines = chunk[step.end():].splitlines()
                given = itertools.takewhile(lambda line: line.startswith(" " * 8), lines)
                arguments.setdefault(step[2], set()).add("\n".join(given))
        self.assertEqual(sorted(arguments), sorted(ACTIONS))
        for name, values in arguments.items():
            with self.subTest(action=name):
                self.assertEqual(len(values), 1, values)

    def test_every_other_line_is_the_same_for_every_os(self):
        rest = OS_STEP.sub("", self.text)
        self.assertEqual(len(OS_STEP.findall(self.text)), len(OSES) * len(ACTIONS))
        self.assertNotRegex(rest, r"(?i)raspios|raspberry|nixos|\bnix\b|pi-gen")
        self.assertNotIn("uses: ./os/", rest)

    def test_each_image_is_uploaded_once_with_its_checksum_line(self):
        build = job_block(BUILD_OS, "build")
        self.assertEqual(self.text.count("actions/upload-artifact@"), 2)
        self.assertIn("          name: image-${{ inputs.os }}-${{ matrix.image }}\n          path: release/*\n", build)
        self.assertIn('write release "$IMAGE.sha256" "$IMAGE.img.xz"\n', build)
        # Verify downloads that artifact and checks it before it opens the image.
        verify = job_block(BUILD_OS, "verify")
        self.assertIn("          name: image-${{ inputs.os }}-${{ matrix.image }}\n          path: release\n", verify)
        self.assertLess(verify.index('check release "$IMAGE.sha256" "$IMAGE.img.xz"'), verify.index("/actions/verify"))
        # The package holds the manifest and the checksums, not the images.
        package = job_block(BUILD_OS, "package")
        self.assertIn(
            "          name: package-${{ inputs.os }}\n"
            "          path: |\n"
            "            release/${{ inputs.os }}.sha256\n"
            "            release/${{ steps[inputs.os].outputs.manifest }}\n",
            package,
        )

    def test_only_the_ao_variant_gets_the_bundle(self):
        build = job_block(BUILD_OS, "build")
        self.assertIn(
            "      - uses: actions/download-artifact@v8\n"
            "        if: matrix.variant == 'ao'\n"
            "        with:\n"
            "          name: ao-host\n"
            "          path: ao-artifact\n",
            build,
        )
        self.assertEqual(self.text.count("ao-host"), 1)


class CallerTest(unittest.TestCase):
    """How images.yml calls build-os.yml."""

    def test_calls_the_workflow_once_per_os(self):
        text = IMAGES.read_text(encoding="utf-8")
        self.assertEqual(text.count("    uses: ./.github/workflows/build-os.yml\n"), len(OSES))
        for os_name in OSES:
            with self.subTest(os=os_name):
                block = job_block(IMAGES, os_name)
                self.assertIn("\n    uses: ./.github/workflows/build-os.yml\n", block)
                self.assertIn(f"\n      os: {os_name}\n", block)
                self.assertNotRegex(block, r"secrets|permissions")

    def test_a_pull_request_runs_only_the_checks(self):
        # `images` is false for a pull request (test_nightly.py): the AO
        # bundle is not built, and the jobs of each OS build nothing.
        self.assertIn("\n    if: needs.source.outputs.images == 'true'\n", job_block(IMAGES, "ao"))
        for os_name in OSES:
            with self.subTest(os=os_name):
                block = job_block(IMAGES, os_name)
                self.assertIn("\n      build: ${{ needs.source.outputs.images == 'true' }}\n", block)
                self.assertIn(
                    "\n      (needs.ao.result == 'success' || needs.source.outputs.images == 'false') &&\n", block
                )

    def test_the_release_job_downloads_what_the_jobs_of_each_os_upload(self):
        release = job_block(IMAGES, "release")
        for pattern, path in (("image-*", "images"), ("package-*", "release")):
            self.assertIn(
                f"          pattern: {pattern}\n          path: {path}\n          merge-multiple: true\n", release
            )
        script = step_script(IMAGES, "Verify and assemble release assets")
        parts = " ".join(f"{os_name}.sha256" for os_name in OSES)
        self.assertIn(f" merge release SHA256SUMS {parts.replace(' ', ' AO_REVISION.sha256 ')}\n", script)
        (check,) = re.findall(r"check release SHA256SUMS (.+)\n", script)
        self.assertEqual(set(check.split()) | {"SHA256SUMS"}, RELEASE_ASSETS)


if __name__ == "__main__":
    unittest.main()
