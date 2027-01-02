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
    "emeet-pixyd": {"repository": "NNTin/emeet-pixyd", "commit": "c" * 40, "version": "v1.2.3-4-gccccccc"},
    "rpi-imager": {"repository": "raspberrypi/rpi-imager", "tag": "v2.1.0", "commit": "f" * 40},
}
FLAKE = '{\n  inputs = {\n    emeet-pixyd.url = "github:NNTin/emeet-pixyd/%s";\n  };\n}\n'


def lock(rev="c" * 40, locked_rev=None, repo="emeet-pixyd", owner="NNTin"):
    return {
        "nodes": {
            "emeet-pixyd": {
                "locked": {"owner": owner, "repo": repo, "rev": locked_rev or rev, "type": "github"},
                "original": {"owner": owner, "repo": repo, "rev": rev, "type": "github"},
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
        self.assertEqual(pins.get(loaded, "emeet-pixyd.repository"), "NNTin/emeet-pixyd")
        self.assertEqual(pins.get(loaded, "emeet-pixyd.commit"), "c" * 40)
        self.assertEqual(pins.get(loaded, "emeet-pixyd.version"), "v1.2.3-4-gccccccc")
        self.assertEqual(pins.get(loaded, "rpi-imager.repository"), "raspberrypi/rpi-imager")
        self.assertEqual(pins.get(loaded, "rpi-imager.tag"), "v2.1.0")
        self.assertEqual(pins.get(loaded, "rpi-imager.commit"), "f" * 40)

    def test_accepts_every_form_of_git_describe(self):
        for version in ("v0.7.0", "v0.7.0-721-gccccccc", "v0.7.0-1-g" + "c" * 12, "ccccccc", "c" * 40):
            with self.subTest(version=version):
                content = copy.deepcopy(PINS)
                content["emeet-pixyd"]["version"] = version
                self.assertEqual(self.load(content)["emeet-pixyd"]["version"], version)

    def test_rejects_a_label_of_another_commit(self):
        for version in ("v1.2.3-4-gddddddd", "ddddddd"):
            with self.subTest(version=version):
                content = copy.deepcopy(PINS)
                content["emeet-pixyd"]["version"] = version
                with self.assertRaisesRegex(pins.PinError, "names commit ddddddd"):
                    self.load(content)

    def test_rejects_an_unknown_pin(self):
        loaded = self.load(PINS)
        for key in ("ao", "ao.version", "emeet-pixyd.revision", "emeet-pixyd.linux_arm64_sha256", "nixpkgs.revision", ""):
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
            "a missing field": changed(lambda p: p["emeet-pixyd"].pop("commit")),
            "the old release pin": changed(lambda p: p.update({"emeet-pixyd": {"version": "v0.7.0", "linux_arm64_sha256": "c" * 64}})),
            "the upstream repository": changed(lambda p: p["emeet-pixyd"].update(repository="LarsArtmann/emeet-pixyd")),
            "another fork": changed(lambda p: p["emeet-pixyd"].update(repository="NNTin/emeet-pixydx")),
            "a branch as the commit": changed(lambda p: p["emeet-pixyd"].update(commit="master")),
            "an extra field": changed(lambda p: p["ao"].update(branch="main")),
            "a branch name": changed(lambda p: p["ao"].update(revision="main")),
            "a short commit": changed(lambda p: p["pi-gen"].update(revision="ac7da68")),
            "an upper-case commit": changed(lambda p: p["ao"].update(revision="A" * 40)),
            "a version without v": changed(lambda p: p["emeet-pixyd"].update(version="1.2.3")),
            "a dirty label": changed(lambda p: p["emeet-pixyd"].update(version="v1.2.3-4-gccccccc-dirty")),
            "an empty label": changed(lambda p: p["emeet-pixyd"].update(version="")),
            "a number": changed(lambda p: p["ao"].update(revision=1)),
            "a trailing newline": changed(lambda p: p["ao"].update(revision="a" * 40 + "\n")),
            "no Imager pin": changed(lambda p: p.pop("rpi-imager")),
            "an Imager fork": changed(lambda p: p["rpi-imager"].update(repository="NNTin/rpi-imager")),
            "an Imager branch as the commit": changed(lambda p: p["rpi-imager"].update(commit="qml")),
            "an Imager prerelease": changed(lambda p: p["rpi-imager"].update(tag="v2.1.0-rc3")),
            "an Imager tag without v": changed(lambda p: p["rpi-imager"].update(tag="2.1.0")),
            "an Imager pin without its tag": changed(lambda p: p["rpi-imager"].pop("tag")),
        }
        for name, content in cases.items():
            with self.subTest(case=name), self.assertRaises(pins.PinError):
                self.load(content)

    def test_reports_a_missing_file(self):
        with self.assertRaisesRegex(pins.PinError, "cannot read"):
            pins.load(self.dir / "missing.json")


class FlakeCheckTest(TempDirTest):
    def problems(self, flake_commit="c" * 40, flake=None, **lock_args):
        (self.dir / "flake.nix").write_text(flake if flake is not None else FLAKE % flake_commit)
        (self.dir / "flake.lock").write_text(json.dumps(lock(**lock_args)))
        return pins.flake_problems(PINS, self.dir / "flake.nix")

    def test_a_flake_and_lock_of_the_pinned_commit_agree(self):
        self.assertEqual(self.problems(), [])

    def test_another_commit_in_flake_nix_is_a_problem(self):
        (problem,) = self.problems(flake_commit="d" * 40)
        self.assertIn("flake.nix has github:NNTin/emeet-pixyd/" + "d" * 40, problem)
        self.assertIn("need github:NNTin/emeet-pixyd/" + "c" * 40, problem)

    def test_the_upstream_repository_in_flake_nix_is_a_problem(self):
        (problem,) = self.problems(flake=FLAKE.replace("NNTin", "LarsArtmann") % ("c" * 40))
        self.assertIn("flake.nix has github:LarsArtmann/emeet-pixyd/", problem)

    def test_flake_nix_without_the_input_is_a_problem(self):
        cases = {
            "no input": "{ inputs = { }; }\n",
            "a commented input": "{\n  # " + (FLAKE % ("c" * 40)).splitlines()[2].strip() + "\n}\n",
            "two inputs": FLAKE % ("c" * 40) + FLAKE % ("c" * 40),
            "the default branch": '{\n  emeet-pixyd.url = "github:NNTin/emeet-pixyd";\n}\n',
            "a release tag": FLAKE % "v1.2.3",
            "the label": FLAKE % "v1.2.3-4-gccccccc",
        }
        for name, flake in cases.items():
            with self.subTest(case=name):
                (problem,) = self.problems(flake=flake)
                self.assertIn("flake.nix has", problem)

    def test_a_lock_of_another_commit_is_a_problem(self):
        problems = self.problems(rev="d" * 40)
        self.assertEqual(len(problems), 2)
        self.assertIn("flake.lock locks emeet-pixyd from", problems[0])
        self.assertIn("nix flake update emeet-pixyd", problems[0])
        self.assertIn("flake.lock does not lock emeet-pixyd to NNTin/emeet-pixyd " + "c" * 40, problems[1])

    def test_a_lock_of_another_locked_commit_is_a_problem(self):
        (problem,) = self.problems(locked_rev="d" * 40)
        self.assertIn("flake.lock does not lock emeet-pixyd to NNTin/emeet-pixyd", problem)

    def test_a_lock_of_another_repository_is_a_problem(self):
        self.assertEqual(len(self.problems(repo="emeet-pixyd-fork")), 2)
        self.assertEqual(len(self.problems(owner="LarsArtmann")), 2)

    def test_a_lock_without_the_input_is_a_problem(self):
        (self.dir / "flake.nix").write_text(FLAKE % ("c" * 40))
        (self.dir / "flake.lock").write_text(json.dumps({"nodes": {"root": {"inputs": {}}}, "root": "root"}))
        self.assertEqual(len(pins.flake_problems(PINS, self.dir / "flake.nix")), 2)


    def test_a_missing_flake_nix_is_an_error(self):
        (self.dir / "flake.lock").write_text(json.dumps(lock()))
        with self.assertRaisesRegex(pins.PinError, r"cannot read .*flake\.nix"):
            pins.flake_problems(PINS, self.dir / "flake.nix")

    def test_a_missing_flake_lock_is_an_error(self):
        (self.dir / "flake.nix").write_text(FLAKE % ("c" * 40))
        with self.assertRaisesRegex(pins.PinError, r"cannot read .*flake\.lock"):
            pins.flake_problems(PINS, self.dir / "flake.nix")

    def test_a_lock_without_the_expected_keys_is_an_error(self):
        (self.dir / "flake.nix").write_text(FLAKE % ("c" * 40))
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
        (self.dir / "flake.nix").write_text(FLAKE % ("c" * 40))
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
            lambda: (self.dir / "os/nixos/flake.nix").write_text(FLAKE % ("c" * 40)),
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


class SetEmeetPixydTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.pins = self.dir / "pins.json"
        self.flake = self.dir / "flake.nix"
        self.pins.write_text(json.dumps(PINS, indent=2) + "\n")
        self.flake.write_text("{\n  # The daemon.\n" + FLAKE[2:] % ("c" * 40))

    def test_pins_the_commit_and_label_in_both_files(self):
        before = self.flake.read_text()
        pins.set_emeet_pixyd("d" * 40, "v1.3.0-2-gddddddd", self.pins, self.flake)
        written = pins.load(self.pins)
        self.assertEqual(
            written["emeet-pixyd"],
            {"repository": "NNTin/emeet-pixyd", "commit": "d" * 40, "version": "v1.3.0-2-gddddddd"},
        )
        self.assertEqual({k: v for k, v in written.items() if k != "emeet-pixyd"}, {k: v for k, v in PINS.items() if k != "emeet-pixyd"})
        self.assertEqual(self.flake.read_text(), before.replace("c" * 40, "d" * 40))
        self.assertTrue(self.pins.read_text().endswith("}\n"))
        # The lock still names the old commit: check says how to update it.
        (self.dir / "flake.lock").write_text(json.dumps(lock()))
        problems = pins.flake_problems(written, self.flake)
        self.assertEqual(len(problems), 2)
        self.assertIn("nix flake update emeet-pixyd", problems[0])

    def test_writes_nothing_for_a_bad_pin(self):
        before = (self.pins.read_text(), self.flake.read_text())
        for commit, version in (("master", "v1.3.0"), ("d" * 40, "v1.3.0-2-geeeeeee"), ("d" * 40, "")):
            with self.subTest(commit=commit, version=version), self.assertRaises(pins.PinError):
                pins.set_emeet_pixyd(commit, version, self.pins, self.flake)
            self.assertEqual((self.pins.read_text(), self.flake.read_text()), before)

    def test_writes_nothing_without_exactly_one_flake_input(self):
        for text in ("{ }\n", FLAKE % ("c" * 40) * 2):
            self.flake.write_text(text)
            before = self.pins.read_text()
            with self.subTest(text=text), self.assertRaisesRegex(pins.PinError, "exactly one emeet-pixyd.url"):
                pins.set_emeet_pixyd("d" * 40, "v1.3.0", self.pins, self.flake)
            self.assertEqual(self.pins.read_text(), before)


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

    def test_imager_is_pinned_to_v2_1_0(self):
        # The Imager whose contract the settings registry follows (#109):
        # v2.1.0, the tag's commit. Bumping it is a change of its own, with
        # a new contract snapshot (shared/imager_contract.py).
        self.assertEqual(
            pins.load()["rpi-imager"],
            {
                "repository": "raspberrypi/rpi-imager",
                "tag": "v2.1.0",
                "commit": "59702384339f6096b9b84c98935384564a705fd1",
            },
        )

    def test_the_cloud_init_port_names_the_imager_pin(self):
        # Its header says which Imager it ports: the pinned one, by
        # repository, tag and abbreviated commit, as pins.json has them.
        import imager_cloudinit

        pin = pins.load()["rpi-imager"]
        header = " ".join(imager_cloudinit.__doc__.split())
        self.assertIn("shared/pins.json pins as rpi-imager", header)
        self.assertIn(f"{pin['repository']} {pin['tag']} at {pin['commit'][:8]}.", header)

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
                # emeet-pixyd-pin.yml: the ref it is to pin, and the commit
                # that emeet-pixyd.yml resolved it to.
                ("NNTin/emeet-pixyd", "${{ inputs.ref || 'master' }}"),
                ("NNTin/emeet-pixyd", "${{ needs.build.outputs.sha }}"),
                ("NNTin/ao", "${{ steps.pins.outputs.revision }}"),
                ("RPi-Distro/pi-gen", "${{ steps.pins.outputs.revision }}"),
            ],
        )
        for pin in ("ao.revision", "pi-gen.revision", "emeet-pixyd.repository", "emeet-pixyd.commit", "emeet-pixyd.version",
                    "rpi-imager.repository", "rpi-imager.tag", "rpi-imager.commit"):
            with self.subTest(pin=pin):
                self.assertIn(f"$(python3 shared/pins.py get {pin})", text)
        # images.yml builds the pinned commit of the pinned repository.
        self.assertIn(
            "      repository: ${{ needs.emeet-pixyd-pin.outputs.repository }}\n"
            "      ref: ${{ needs.emeet-pixyd-pin.outputs.commit }}\n",
            text,
        )
        self.assertNotIn("linux_arm64_sha256", text)
        self.assertNotIn("LarsArtmann", text)

    def test_ci_checks_out_the_pinned_imager_alone(self):
        text = (pins.ROOT / ".github/actions/checkout-rpi-imager/action.yml").read_text(encoding="utf-8")
        # The pinned commit of the pinned repository, in a directory of its
        # own next to pi-forge's, without credentials.
        for pin in ("rpi-imager.repository", "rpi-imager.tag", "rpi-imager.commit"):
            self.assertIn(f"$(python3 shared/pins.py get {pin})", text)
        self.assertIn(
            "    - uses: actions/checkout@v7\n"
            "      with:\n"
            "        repository: ${{ steps.pins.outputs.repository }}\n"
            "        ref: ${{ steps.pins.outputs.commit }}\n"
            "        path: ${{ inputs.path }}\n"
            "        persist-credentials: false\n",
            text,
        )
        self.assertIn('"refs/tags/$TAG^{}"', text)
        self.assertEqual(text.count("actions/checkout@"), 1)

    def test_ci_compares_the_pinned_imager_with_the_contract_snapshot(self):
        text = (pins.ROOT / ".github/workflows/imager-contract.yml").read_text(encoding="utf-8")
        self.assertIn("on:\n  pull_request:\n", text)
        self.assertIn("      - uses: actions/checkout@v7\n        with:\n          path: pi-forge\n", text)
        self.assertIn(
            "      - uses: ./pi-forge/.github/actions/checkout-rpi-imager\n"
            "        with:\n"
            "          pi-forge: pi-forge\n"
            "          path: rpi-imager\n",
            text,
        )
        # Read by pi-forge's script, isolated from the checkout's files.
        self.assertIn("run: python3 -I pi-forge/shared/imager_contract.py check rpi-imager\n", text)
        self.assertEqual(text.count("actions/checkout@"), 1)

    def test_the_workflow_compares_the_flake_with_the_pins(self):
        self.assertIn("run: python3 shared/pins.py check\n", action("nixos", "check").read_text(encoding="utf-8"))

    def test_no_other_file_pins_emeet_pixyd(self):
        root = pins.ROOT
        self.assertEqual([str(p.relative_to(root)) for p in root.glob("os/**/*.pin")], [])


if __name__ == "__main__":
    unittest.main()
