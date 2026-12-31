"""The image identity /etc/pi-forge/image.json (pi-forge#89, requirement 1):
shared/image_identity.py, the check of both verify-image.sh scripts, and the
workflow steps that write it and give it to each image."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import image_identity
from image_identity import IdentityError
from workflow_steps import BUILD_OS, OSES, action, job_block, step_script

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "image_identity.py"
LIBRARY = HERE / "image-checks.sh"
COMMIT = "12ccb25" + "0" * 33
IDENTITY = {"built": "2026-12-31T02:41:07Z", "commit": COMMIT, "name": "pi-forge-nixos-ao-rpi4", "release": "nightly"}


def script(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True)


class Temp(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def file(self, relative, content, mode=0o644):
        path = self.dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(mode)
        return path


class ValidateTest(unittest.TestCase):
    def test_an_identity_has_exactly_name_release_commit_and_built(self):
        self.assertEqual(image_identity.validate(IDENTITY), IDENTITY)
        with self.assertRaisesRegex(IdentityError, "unknown fields: hostname"):
            image_identity.validate({**IDENTITY, "hostname": "pi-forge-example-1"})
        with self.assertRaisesRegex(IdentityError, "missing fields: built"):
            image_identity.validate({name: value for name, value in IDENTITY.items() if name != "built"})
        with self.assertRaisesRegex(IdentityError, "not a JSON object"):
            image_identity.validate([IDENTITY])

    def test_the_names_are_those_of_the_images(self):
        names = ["pi-forge-ao", "pi-forge-emeet"] + [
            f"pi-forge-nixos-{variant}-{board}" for variant in ("base", "ao", "emeet") for board in ("rpi3", "rpi4")]
        for name in names:
            self.assertEqual(image_identity.validate({**IDENTITY, "name": name})["name"], name)
        for name in ("pi-forge", "pi-forge-nixos-ao-rpi5", "pi-forge-ao.img.xz", "Pi-Forge-AO", "", 1):
            with self.subTest(name=name), self.assertRaisesRegex(IdentityError, "name is not a pi-forge image name"):
                image_identity.validate({**IDENTITY, "name": name})

    def test_every_image_of_the_matrices_has_a_name(self):
        for os_name in OSES:
            matrix = json.loads((HERE.parent / f"os/{os_name}/matrix.json").read_text())
            for entry in matrix["include"]:
                with self.subTest(image=entry["image"]):
                    image_identity.validate({**IDENTITY, "name": entry["image"]})

    def test_the_release_is_a_v_tag_or_nightly(self):
        for release in ("v0.3.1", "v1.0.0", "v0.0.0-test", "v0.4.0-rc.1", "nightly"):
            self.assertEqual(image_identity.validate({**IDENTITY, "release": release})["release"], release)
        for release in ("latest", "0.3.1", "v0.3", "Nightly", "v0.3.1 ", ""):
            with self.subTest(release=release), self.assertRaisesRegex(IdentityError, "release is not"):
                image_identity.validate({**IDENTITY, "release": release})

    def test_the_commit_is_a_full_lower_case_sha(self):
        for commit in ("12ccb25", COMMIT.upper(), COMMIT + "0", "g" * 40):
            with self.subTest(commit=commit), self.assertRaisesRegex(IdentityError, "commit is not"):
                image_identity.validate({**IDENTITY, "commit": commit})

    def test_built_is_a_valid_utc_time(self):
        for built in ("2026-12-31T02:41:07", "2026-12-31 02:41:07Z", "2026-12-31T02:41:07+00:00", "1798684867"):
            with self.subTest(built=built), self.assertRaisesRegex(IdentityError, "built is not a UTC time"):
                image_identity.validate({**IDENTITY, "built": built})
        with self.assertRaisesRegex(IdentityError, "built is not a valid time"):
            image_identity.validate({**IDENTITY, "built": "2026-02-30T02:41:07Z"})

    def test_the_text_is_one_line_of_sorted_json(self):
        text = image_identity.text(dict(reversed(IDENTITY.items())))
        self.assertEqual(text, json.dumps(IDENTITY, sort_keys=True) + "\n")
        self.assertEqual(text.count("\n"), 1)
        self.assertEqual(image_identity.parse(text), IDENTITY)
        with self.assertRaisesRegex(IdentityError, "not JSON"):
            image_identity.parse("name=pi-forge-ao")


class CommandTest(Temp):
    def test_write_writes_a_file_that_check_accepts(self):
        target = self.dir / "image.json"
        result = script("write", target, "--name", "pi-forge-emeet", "--release", "v0.4.0", "--commit", COMMIT,
                        "--built", "2026-12-31T02:41:07Z")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(target.read_text()), {
            "built": "2026-12-31T02:41:07Z", "commit": COMMIT, "name": "pi-forge-emeet", "release": "v0.4.0"})
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        result = script("check", target, "--name", "pi-forge-emeet", "--release", "v0.4.0", "--commit", COMMIT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"ok: {target} is the identity of pi-forge-emeet v0.4.0, commit {COMMIT}, "
                                        "built 2026-12-31T02:41:07Z\n")

    def test_write_refuses_an_invalid_identity_and_writes_nothing(self):
        target = self.dir / "image.json"
        result = script("write", target, "--name", "pi-forge-emeet", "--release", "latest", "--commit", COMMIT,
                        "--built", "2026-12-31T02:41:07Z")
        self.assertEqual(result.returncode, 1)
        self.assertIn("release is not a v* release tag or nightly: 'latest'", result.stderr)
        self.assertFalse(target.exists())
        self.assertNotEqual(script("write", target, "--name", "pi-forge-emeet").returncode, 0)

    def test_check_compares_each_value_it_is_given(self):
        path = self.file("image.json", image_identity.text(IDENTITY))
        self.assertEqual(script("check", path).returncode, 0)
        for option, value, message in (
            ("--name", "pi-forge-nixos-ao-rpi3", "name is 'pi-forge-nixos-ao-rpi4', expected 'pi-forge-nixos-ao-rpi3'"),
            ("--release", "v0.4.0", "release is 'nightly', expected 'v0.4.0'"),
            ("--commit", "1" * 40, f"commit is '{COMMIT}', expected '{'1' * 40}'"),
        ):
            with self.subTest(option=option):
                result = script("check", path, option, value)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, f"image_identity: {path}: {message}\n")

    def test_check_refuses_a_file_others_may_change_or_not_read(self):
        for mode in (0o664, 0o646, 0o600, 0o640):
            with self.subTest(mode=oct(mode)):
                path = self.file("image.json", image_identity.text(IDENTITY), mode)
                result = script("check", path)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"has mode {mode:04o}", result.stderr)
        self.assertEqual(script("check", self.file("store.json", image_identity.text(IDENTITY), 0o444)).returncode, 0)

    def test_check_refuses_a_missing_file_a_directory_and_a_device_specific_field(self):
        self.assertIn("is missing", script("check", self.dir / "none.json").stderr)
        (self.dir / "directory").mkdir()
        self.assertIn("is not a regular file", script("check", self.dir / "directory").stderr)
        path = self.file("image.json", json.dumps({**IDENTITY, "hostname": "pi-forge-example-1"}))
        self.assertIn("unknown fields: hostname", script("check", path).stderr)


class InRootTest(Temp):
    """A NixOS image's /etc/pi-forge/image.json is a link into its store."""

    def setUp(self):
        super().setUp()
        self.root = self.dir / "root"
        self.store = self.file("root/nix/store/aaa-pi-forge-image-identity", image_identity.text(IDENTITY), 0o444)
        system = self.root / "nix/store/bbb-nixos-system"
        (self.root / "nix/store/ccc-etc/etc/pi-forge").mkdir(parents=True)
        (self.root / "nix/store/ccc-etc/etc/pi-forge/image.json").symlink_to("/nix/store/aaa-pi-forge-image-identity")
        system.mkdir()
        (system / "etc").symlink_to("/nix/store/ccc-etc/etc")

    def test_absolute_links_are_followed_inside_the_root(self):
        path = "/nix/store/bbb-nixos-system/etc/pi-forge/image.json"
        self.assertEqual(image_identity.in_root(self.root, path), self.store)
        self.assertEqual(image_identity.check_file(path, self.root, name="pi-forge-nixos-ao-rpi4"), IDENTITY)
        result = script("check", path, "--root", self.root, "--name", "pi-forge-nixos-ao-rpi4")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_relative_links_and_dot_dot_stay_inside_the_root(self):
        (self.root / "etc").mkdir()
        (self.root / "etc/relative.json").symlink_to("../nix/store/aaa-pi-forge-image-identity")
        self.assertEqual(image_identity.in_root(self.root, "/etc/relative.json"), self.store)
        (self.root / "etc/escape.json").symlink_to("../../../../../../outside.json")
        self.assertEqual(image_identity.in_root(self.root, "/etc/escape.json"), self.root / "outside.json")
        self.assertIn("is missing", script("check", "/etc/escape.json", "--root", self.root).stderr)

    def test_a_link_loop_fails(self):
        (self.root / "loop").symlink_to("/loop")
        with self.assertRaisesRegex(IdentityError, "too many symbolic links"):
            image_identity.in_root(self.root, "/loop")


class ShellCheckTest(Temp):
    """check_image_identity of shared/image-checks.sh, as verify-image.sh calls it."""

    def run_check(self, *args):
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", '. "$0"\ncheck_image_identity "$@"', str(LIBRARY), *map(str, args)],
            capture_output=True, text=True)

    def test_passes_the_identity_of_the_image(self):
        self.file("root/etc/pi-forge/image.json", image_identity.text(IDENTITY))
        result = self.run_check(self.dir / "root", "/etc/pi-forge/image.json", "pi-forge-nixos-ao-rpi4", "nightly",
                                COMMIT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"ok: /etc/pi-forge/image.json is the identity of pi-forge-nixos-ao-rpi4 "
                                        f"nightly, commit {COMMIT}, built 2026-12-31T02:41:07Z\n")

    def test_fails_for_another_image_or_build(self):
        self.file("root/etc/pi-forge/image.json", image_identity.text(IDENTITY))
        for args, message in (
            (("pi-forge-ao", "nightly", COMMIT), "name is 'pi-forge-nixos-ao-rpi4', expected 'pi-forge-ao'"),
            (("pi-forge-nixos-ao-rpi4", "v0.4.0", COMMIT), "release is 'nightly', expected 'v0.4.0'"),
            (("pi-forge-nixos-ao-rpi4", "nightly", "f" * 40), "expected '" + "f" * 40 + "'"),
        ):
            with self.subTest(args=args):
                result = self.run_check(self.dir / "root", "/etc/pi-forge/image.json", *args)
                self.assertEqual(result.returncode, 1)
                self.assertTrue(result.stderr.startswith("FAIL: the image identity: "), result.stderr)
                self.assertIn(message, result.stderr)

    def test_fails_without_an_identity(self):
        (self.dir / "root").mkdir()
        result = self.run_check(self.dir / "root", "/etc/pi-forge/image.json", "pi-forge-ao", "nightly", COMMIT)
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAIL: the image identity: image_identity: /etc/pi-forge/image.json is missing", result.stderr)


class WorkflowTest(Temp):
    """build-os.yml writes the identity of each image and gives it to the
    build action of its OS, and the verify action checks it."""

    def test_the_build_job_writes_the_identity_of_its_image(self):
        build = job_block(BUILD_OS, "build")
        self.assertIn(
            "      - name: Write the image identity\n"
            "        env:\n"
            "          IMAGE: ${{ matrix.image }}\n"
            "          TAG: ${{ inputs.tag }}\n"
            "          COMMIT: ${{ github.sha }}\n", build)
        self.assertLess(build.index("Write the image identity"), build.index("uses: ./os/"))
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", step_script(BUILD_OS, "Write the image identity")],
            cwd=HERE.parent, capture_output=True, text=True,
            env={**os.environ, "RUNNER_TEMP": str(self.dir), "IMAGE": "pi-forge-nixos-emeet-rpi3", "TAG": "nightly",
                 "COMMIT": COMMIT})
        self.assertEqual(result.returncode, 0, result.stderr)
        identity = image_identity.check_file(self.dir / "image.json", name="pi-forge-nixos-emeet-rpi3",
                                             release="nightly", commit=COMMIT)
        self.assertRegex(identity["built"], r"^20[0-9]{2}-")

    def test_each_os_gets_the_identity_and_verifies_it(self):
        text = BUILD_OS.read_text(encoding="utf-8")
        self.assertEqual(text.count("          identity: ${{ runner.temp }}/image.json\n"), len(OSES))
        verify = ("          name: ${{ matrix.image }}\n"
                  "          release: ${{ inputs.tag }}\n"
                  "          commit: ${{ github.sha }}\n")
        self.assertEqual(job_block(BUILD_OS, "verify").count(verify), len(OSES))
        for os_name in OSES:
            with self.subTest(os=os_name):
                self.assertIn("        IDENTITY: ${{ inputs.identity }}\n",
                              action(os_name, "build").read_text(encoding="utf-8"))

    def test_raspios_installs_it_in_every_variant(self):
        prepare = step_script(action("raspios", "build"), "Prepare the image stage")
        self.assertIn('cp -a os/raspios/stage-common "$common"\n', prepare)
        self.assertIn('cp "$IDENTITY" "$common/files/image.json"\n', prepare)
        self.assertLess(prepare.index('common="pi-gen/$stage/01-pi-forge"'), prepare.index("case $VARIANT in"))
        run = (HERE.parent / "os/raspios/stage-common/01-run.sh").read_text(encoding="utf-8")
        self.assertIn('install -D -m 644 files/image.json "${ROOTFS_DIR}/etc/pi-forge/image.json"\n', run)

    def test_nixos_overrides_the_flake_input_with_it(self):
        script_text = step_script(action("nixos", "build"), "Build the SD image")
        self.assertIn('cp "$IDENTITY" "$RUNNER_TEMP/image-identity/image.json"\n', script_text)
        self.assertIn('override=(--override-input image-identity "path:$RUNNER_TEMP/image-identity")\n', script_text)
        self.assertRegex(script_text, re.compile(r'^\s+override\+=\(--override-input ao-host ', re.M))
        flake = (HERE.parent / "os/nixos/flake.nix").read_text(encoding="utf-8")
        self.assertIn('    image-identity = {\n      url = "path:./image-identity";\n      flake = false;\n', flake)
        self.assertFalse((HERE.parent / "os/nixos/image-identity/image.json").exists())


if __name__ == "__main__":
    unittest.main()
