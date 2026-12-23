"""shared/pins.json: its reader, the flake check and the workflow's use of it."""
import copy
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import pins
from workflow_steps import action, step_files

SCRIPT = Path(pins.__file__)
PINS = {
    "ao": {"revision": "a" * 40},
    "pi-gen": {"revision": "b" * 40},
    "emeet-pixyd": {"version": "v1.2.3", "linux_arm64_sha256": "c" * 64},
}
FLAKE = '{\n  inputs = {\n    emeet-pixyd.url = "github:LarsArtmann/emeet-pixyd/%s";\n  };\n}\n'


def lock(ref="v1.2.3", rev="d" * 40, repo="emeet-pixyd"):
    return {
        "nodes": {
            "emeet-pixyd": {
                "locked": {"owner": "LarsArtmann", "repo": repo, "rev": rev, "type": "github"},
                "original": {"owner": "LarsArtmann", "ref": ref, "repo": repo, "type": "github"},
            },
            "root": {"inputs": {"emeet-pixyd": "emeet-pixyd"}},
        },
        "root": "root",
    }


def run_script(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)


class TempDirTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)


class LoadTest(TempDirTest):
    def load(self, content):
        path = self.dir / "pins.json"
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        return pins.load(path)

    def test_reads_every_pin(self):
        loaded = self.load(PINS)
        self.assertEqual(pins.get(loaded, "ao.revision"), "a" * 40)
        self.assertEqual(pins.get(loaded, "pi-gen.revision"), "b" * 40)
        self.assertEqual(pins.get(loaded, "emeet-pixyd.version"), "v1.2.3")
        self.assertEqual(pins.get(loaded, "emeet-pixyd.linux_arm64_sha256"), "c" * 64)

    def test_rejects_an_unknown_pin(self):
        loaded = self.load(PINS)
        for key in ("ao", "ao.version", "emeet-pixyd.revision", "nixpkgs.revision", ""):
            with self.subTest(key=key), self.assertRaisesRegex(pins.PinError, "no pin"):
                pins.get(loaded, key)

    def test_rejects_a_file_that_is_not_exactly_the_pins(self):
        def changed(change):
            content = copy.deepcopy(PINS)
            change(content)
            return content

        cases = {
            "not JSON": "{",
            "a list": [],
            "a missing pin": changed(lambda p: p.pop("pi-gen")),
            "an extra pin": changed(lambda p: p.update(nixpkgs={"revision": "e" * 40})),
            "a missing field": changed(lambda p: p["emeet-pixyd"].pop("linux_arm64_sha256")),
            "an extra field": changed(lambda p: p["ao"].update(branch="main")),
            "a branch name": changed(lambda p: p["ao"].update(revision="main")),
            "a short commit": changed(lambda p: p["pi-gen"].update(revision="ac7da68")),
            "an upper-case commit": changed(lambda p: p["ao"].update(revision="A" * 40)),
            "a version without v": changed(lambda p: p["emeet-pixyd"].update(version="1.2.3")),
            "a short hash": changed(lambda p: p["emeet-pixyd"].update(linux_arm64_sha256="c" * 40)),
            "a number": changed(lambda p: p["ao"].update(revision=1)),
            "a trailing newline": changed(lambda p: p["ao"].update(revision="a" * 40 + "\n")),
        }
        for name, content in cases.items():
            with self.subTest(case=name), self.assertRaises(pins.PinError):
                self.load(content)

    def test_reports_a_missing_file(self):
        with self.assertRaisesRegex(pins.PinError, "cannot read"):
            pins.load(self.dir / "missing.json")


class FlakeCheckTest(TempDirTest):
    def problems(self, flake_version="v1.2.3", flake=None, **lock_args):
        (self.dir / "flake.nix").write_text(flake if flake is not None else FLAKE % flake_version)
        (self.dir / "flake.lock").write_text(json.dumps(lock(**lock_args)))
        return pins.flake_problems(PINS, self.dir / "flake.nix")

    def test_a_flake_and_lock_of_the_pinned_version_agree(self):
        self.assertEqual(self.problems(), [])

    def test_another_version_in_flake_nix_is_a_problem(self):
        (problem,) = self.problems(flake_version="v1.2.4")
        self.assertIn("flake.nix has github:LarsArtmann/emeet-pixyd/v1.2.4", problem)
        self.assertIn("need github:LarsArtmann/emeet-pixyd/v1.2.3", problem)

    def test_flake_nix_without_the_input_is_a_problem(self):
        cases = {
            "no input": "{ inputs = { }; }\n",
            "a commented input": "{\n  # " + (FLAKE % "v1.2.3").splitlines()[2].strip() + "\n}\n",
            "two inputs": FLAKE % "v1.2.3" + FLAKE % "v1.2.3",
            "a branch": '{\n  emeet-pixyd.url = "github:LarsArtmann/emeet-pixyd";\n}\n',
        }
        for name, flake in cases.items():
            with self.subTest(case=name):
                (problem,) = self.problems(flake=flake)
                self.assertIn("flake.nix has", problem)

    def test_a_lock_of_another_version_is_a_problem(self):
        (problem,) = self.problems(ref="v1.2.2")
        self.assertIn("flake.lock locks emeet-pixyd from", problem)
        self.assertIn("nix flake update emeet-pixyd", problem)

    def test_a_lock_without_a_commit_is_a_problem(self):
        (problem,) = self.problems(rev="v1.2.3")
        self.assertIn("flake.lock does not lock emeet-pixyd to a commit", problem)

    def test_a_lock_of_another_repository_is_a_problem(self):
        self.assertEqual(len(self.problems(repo="emeet-pixyd-fork")), 2)

    def test_a_lock_without_the_input_is_a_problem(self):
        (self.dir / "flake.nix").write_text(FLAKE % "v1.2.3")
        (self.dir / "flake.lock").write_text(json.dumps({"nodes": {"root": {"inputs": {}}}, "root": "root"}))
        self.assertEqual(len(pins.flake_problems(PINS, self.dir / "flake.nix")), 2)


    def test_a_missing_flake_nix_is_an_error(self):
        (self.dir / "flake.lock").write_text(json.dumps(lock()))
        with self.assertRaisesRegex(pins.PinError, r"cannot read .*flake\.nix"):
            pins.flake_problems(PINS, self.dir / "flake.nix")

    def test_a_missing_flake_lock_is_an_error(self):
        (self.dir / "flake.nix").write_text(FLAKE % "v1.2.3")
        with self.assertRaisesRegex(pins.PinError, r"cannot read .*flake\.lock"):
            pins.flake_problems(PINS, self.dir / "flake.nix")

    def test_a_lock_without_the_expected_keys_is_an_error(self):
        (self.dir / "flake.nix").write_text(FLAKE % "v1.2.3")
        complete = lock()
        cases = {
            "not JSON": ("{", "is not JSON"),
            "a list": ("[]", "is not a flake.lock"),
            "no nodes": (json.dumps({"root": "root"}), "is not a flake.lock"),
            "no root": (json.dumps({"nodes": complete["nodes"]}), "is not a flake.lock"),
            "no root node": (json.dumps({"nodes": {}, "root": "root"}), "is not a flake.lock"),
            "no root inputs": (json.dumps({"nodes": {"root": {}}, "root": "root"}), "is not a flake.lock"),
            "inputs that are a list": (json.dumps({"nodes": {"root": {"inputs": []}}, "root": "root"}), "is not a flake.lock"),
        }
        for name, (content, message) in cases.items():
            with self.subTest(case=name):
                (self.dir / "flake.lock").write_text(content)
                with self.assertRaisesRegex(pins.PinError, message):
                    pins.flake_problems(PINS, self.dir / "flake.nix")

    def test_a_locked_input_without_the_expected_keys_is_a_problem(self):
        (self.dir / "flake.nix").write_text(FLAKE % "v1.2.3")
        for node in ({}, {"locked": "x", "original": None}, "emeet-pixyd"):
            with self.subTest(node=node):
                content = lock()
                content["nodes"]["emeet-pixyd"] = node
                (self.dir / "flake.lock").write_text(json.dumps(content))
                self.assertEqual(len(pins.flake_problems(PINS, self.dir / "flake.nix")), 2)

    def test_the_script_reports_an_unreadable_flake_without_a_traceback(self):
        # A copy of the script in a tree of its own, with the pins but no flake.
        (self.dir / "shared").mkdir()
        (self.dir / "os/nixos").mkdir(parents=True)
        script = shutil.copy(SCRIPT, self.dir / "shared")
        (self.dir / "shared/pins.json").write_text(json.dumps(PINS))
        for write in (
            lambda: None,
            lambda: (self.dir / "os/nixos/flake.nix").write_text(FLAKE % "v1.2.3"),
            lambda: (self.dir / "os/nixos/flake.lock").write_text("{}"),
        ):
            write()
            result = subprocess.run([sys.executable, script, "check"], capture_output=True, text=True)
            with self.subTest(stderr=result.stderr):
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr.startswith("pins: "), result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assertNotIn("Traceback", result.stderr)


class RepositoryTest(unittest.TestCase):
    """The pins of this checkout and the files that use them."""

    def test_the_flake_and_its_lock_agree_with_the_pins(self):
        result = run_script("check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("shared/pins.json is valid", result.stdout)

    def test_get_prints_one_pin(self):
        loaded = pins.load()
        for name, fields in pins.FIELDS.items():
            for field in fields:
                with self.subTest(pin=f"{name}.{field}"):
                    result = run_script("get", f"{name}.{field}")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, loaded[name][field] + "\n")

    def test_get_fails_for_an_unknown_pin(self):
        result = run_script("get", "ao.branch")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("no pin 'ao.branch'", result.stderr)

    def test_the_workflow_checks_out_the_pinned_revisions(self):
        text = "".join(path.read_text(encoding="utf-8") for path in step_files())
        # No revision is written in a workflow or action: every one is read
        # from the pins.
        self.assertNotRegex(text, r"\b[0-9a-f]{40}\b")
        checkouts = re.findall(r"repository: (\S+)\n\s+ref: (.+)\n", text)
        self.assertEqual(
            checkouts,
            [
                ("NNTin/ao", "${{ steps.pins.outputs.revision }}"),
                ("RPi-Distro/pi-gen", "${{ steps.pins.outputs.revision }}"),
            ],
        )
        for pin in ("ao.revision", "pi-gen.revision", "emeet-pixyd.version", "emeet-pixyd.linux_arm64_sha256"):
            with self.subTest(pin=pin):
                self.assertIn(f"$(python3 shared/pins.py get {pin})", text)

    def test_the_workflow_compares_the_flake_with_the_pins(self):
        self.assertIn("run: python3 shared/pins.py check\n", action("nixos", "check").read_text(encoding="utf-8"))

    def test_no_other_file_pins_emeet_pixyd(self):
        root = pins.ROOT
        self.assertEqual([str(p.relative_to(root)) for p in root.glob("os/**/*.pin")], [])


if __name__ == "__main__":
    unittest.main()
