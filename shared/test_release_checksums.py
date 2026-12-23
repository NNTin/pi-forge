"""SHA256SUMS of a release: the script and the workflow steps that use it.

The package and release jobs do not run for pull requests, so these tests run
the workflow's own checksum steps, read from build-os.yml, the package
actions and images.yml, on small images: the build job of every image, the
package job of each OS and the release job that merges their output.
"""
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from workflow_steps import BUILD_OS, IMAGES, OSES, ROOT, action, step_files, step_script

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "release-checksums.py"
RELEASE_ASSETS = {
    "AO_REVISION",
    "SHA256SUMS",
    "pi-forge-ao.img.xz",
    "pi-forge-emeet.img.xz",
    "pi-forge-nixos-ao-rpi3.img.xz",
    "pi-forge-nixos-ao-rpi4.img.xz",
    "pi-forge-nixos-emeet-rpi3.img.xz",
    "pi-forge-nixos-emeet-rpi4.img.xz",
    "pi-forge-nixos.rpi-imager-manifest",
    "pi-forge.rpi-imager-manifest",
}
AO_REVISION = "1746bc5f95e11ccb17cfc4fc1bb9b6c57bd5d832\n"


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run_script(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True, text=True,
    )


def matrix(os_name):
    """The entries of the build matrix of an OS."""
    return json.loads((ROOT / f"os/{os_name}/matrix.json").read_text(encoding="utf-8"))["include"]


def manifest_name(os_name):
    """The `manifest` output of the package action of an OS."""
    (name,) = re.findall(r"^    value: (\S+)$", action(os_name, "package").read_text(encoding="utf-8"), re.M)
    return name


class ScriptTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.files = {"a.img.xz": b"image a", "b.img.xz": b"image b", "AO_REVISION": b"rev\n"}
        for name, data in self.files.items():
            (self.dir / name).write_bytes(data)

    def sums(self, name="SHA256SUMS"):
        return (self.dir / name).read_text(encoding="utf-8")

    def line(self, name):
        return f"{hashlib.sha256(self.files[name]).hexdigest()}  {name}\n"

    def test_write_lists_plain_names_in_order(self):
        result = run_script("write", self.dir, "SHA256SUMS", "b.img.xz", "AO_REVISION")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sums(), self.line("b.img.xz") + self.line("AO_REVISION"))
        result = run_script("write", "--append", self.dir, "SHA256SUMS", "a.img.xz")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.sums(),
            self.line("b.img.xz") + self.line("AO_REVISION") + self.line("a.img.xz"),
        )

    @unittest.skipUnless(shutil.which("sha256sum"), "needs GNU sha256sum")
    def test_sha256sum_reads_and_writes_the_same_format(self):
        run_script("write", self.dir, "SHA256SUMS", *self.files)
        check = subprocess.run(
            ["sha256sum", "-c", "SHA256SUMS"], cwd=self.dir, capture_output=True, text=True
        )
        self.assertEqual(check.returncode, 0, check.stderr)
        made = subprocess.run(
            ["sha256sum", *self.files], cwd=self.dir, capture_output=True, text=True, check=True
        ).stdout
        self.assertEqual(self.sums(), made)

    def test_write_refuses_paths_duplicates_and_itself(self):
        for names in (["./a.img.xz"], ["sub/a.img.xz"], ["a.img.xz", "a.img.xz"], ["SHA256SUMS"]):
            with self.subTest(names=names):
                result = run_script("write", self.dir, "SHA256SUMS", *names)
                self.assertEqual(result.returncode, 1)
                self.assertFalse((self.dir / "SHA256SUMS").exists())

    def test_write_append_refuses_a_listed_name(self):
        run_script("write", self.dir, "SHA256SUMS", "a.img.xz")
        result = run_script("write", "--append", self.dir, "SHA256SUMS", "a.img.xz")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.sums(), self.line("a.img.xz"))

    def test_write_fails_for_a_missing_file(self):
        result = run_script("write", self.dir, "SHA256SUMS", "missing.img.xz")
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing.img.xz", result.stderr)

    def test_check_passes_for_a_complete_list(self):
        run_script("write", self.dir, "SHA256SUMS", *self.files)
        result = run_script("check", self.dir, "SHA256SUMS")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run_script("check", self.dir, "SHA256SUMS", *self.files)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_check_rejects_other_formats(self):
        digest = hashlib.sha256(self.files["a.img.xz"]).hexdigest()
        rest = self.line("b.img.xz") + self.line("AO_REVISION")
        for text in (
            f"{digest}  ./a.img.xz\n",            # the NixOS lines of v0.3.0
            f"{digest} *a.img.xz\n",              # binary mode
            f"{digest} a.img.xz\n",               # one space
            f"{digest.upper()}  a.img.xz\n",
            f"{digest[:-1]}  a.img.xz\n",
            f"{digest}  a.img.xz",                # no final newline
            f"{digest}  a.img.xz\n{digest}  a.img.xz\n",
            f"\\{digest}  a.img.xz\n",            # an escaped name
        ):
            with self.subTest(text=text):
                (self.dir / "SHA256SUMS").write_text(text + rest, encoding="utf-8")
                result = run_script("check", self.dir, "SHA256SUMS")
                self.assertEqual(result.returncode, 1, text)

    def test_check_rejects_a_changed_empty_missing_or_unlisted_file(self):
        run_script("write", self.dir, "SHA256SUMS", *self.files)
        cases = {
            "does not match": lambda: (self.dir / "a.img.xz").write_bytes(b"tampered"),
            "is empty": lambda: (self.dir / "a.img.xz").write_bytes(b""),
            "which is missing": lambda: (self.dir / "a.img.xz").unlink(),
            "does not list: stray": lambda: (self.dir / "stray").write_bytes(b"x"),
        }
        for message, change in cases.items():
            with self.subTest(message=message):
                (self.dir / "a.img.xz").write_bytes(self.files["a.img.xz"])
                (self.dir / "stray").unlink(missing_ok=True)
                change()
                result = run_script("check", self.dir, "SHA256SUMS")
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)

    def test_check_with_names_requires_exactly_these(self):
        run_script("write", self.dir, "SHA256SUMS", *self.files)
        result = run_script("check", self.dir, "SHA256SUMS", "a.img.xz", "b.img.xz", "c.img.xz")
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing: c.img.xz; unexpected: AO_REVISION", result.stderr)

    def test_merge_appends_parts_and_removes_them(self):
        run_script("write", self.dir, "SHA256SUMS", "AO_REVISION")
        run_script("write", self.dir, "a.sha256", "a.img.xz")
        run_script("write", self.dir, "b.sha256", "b.img.xz")
        result = run_script("merge", self.dir, "SHA256SUMS", "b.sha256", "a.sha256")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.sums(),
            self.line("AO_REVISION") + self.line("b.img.xz") + self.line("a.img.xz"),
        )
        self.assertFalse((self.dir / "a.sha256").exists())
        self.assertFalse((self.dir / "b.sha256").exists())

    def test_merge_creates_a_missing_checksum_file(self):
        run_script("write", self.dir, "a.sha256", "a.img.xz")
        run_script("write", self.dir, "b.sha256", "b.img.xz")
        result = run_script("merge", self.dir, "SHA256SUMS", "b.sha256", "a.sha256")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sums(), self.line("b.img.xz") + self.line("a.img.xz"))
        # A bad part leaves no file behind.
        run_script("write", self.dir, "a.sha256", "a.img.xz")
        result = run_script("merge", self.dir, "OTHER", "a.sha256", "missing.sha256")
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.dir / "OTHER").exists())
        self.assertTrue((self.dir / "a.sha256").exists())

    def test_merge_refuses_duplicates_and_bad_parts_and_changes_nothing(self):
        run_script("write", self.dir, "SHA256SUMS", "a.img.xz")
        before = self.sums()
        run_script("write", self.dir, "a.sha256", "a.img.xz")
        (self.dir / "b.sha256").write_text(
            f"{hashlib.sha256(b'image b').hexdigest()}  ./b.img.xz\n", encoding="utf-8"
        )
        for part in ("a.sha256", "b.sha256", "missing.sha256", "SHA256SUMS"):
            with self.subTest(part=part):
                result = run_script("merge", self.dir, "SHA256SUMS", part)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.sums(), before)
        self.assertTrue((self.dir / "a.sha256").exists())


class WorkflowChecksumTest(unittest.TestCase):
    """Runs the checksum steps of the build, package and release jobs."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = {**os.environ, "GITHUB_REPOSITORY": "NNTin/pi-forge"}
        self.built = {}

    def workspace(self, name):
        """A checkout: the scripts and the matrices."""
        path = self.root / name
        path.mkdir()
        for directory in ("shared", "os"):
            (path / directory).symlink_to(ROOT / directory)
        return path

    def run_step(self, cwd, path, step, **env):
        script = step_script(path, step)
        self.assertNotIn("${{", script, "an expression the step does not pass in env")
        return subprocess.run(
            ["bash", "-c", script], cwd=cwd, env={**self.env, **env},
            capture_output=True, text=True,
        )

    def build_job(self, image):
        """The artifact of a build job: a small image and its checksum line."""
        if image not in self.built:
            ws = self.workspace(f"build-{image}")
            (ws / "release").mkdir()
            (ws / f"release/{image}.img.xz").write_bytes(lzma.compress(f"{image} image".encode()))
            result = self.run_step(ws, BUILD_OS, "Write the checksum line", IMAGE=image)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.built[image] = ws / "release"
        return self.built[image]

    def download(self, os_name, directory):
        """Download the artifact of every build job of the OS."""
        directory.mkdir(exist_ok=True)
        for entry in matrix(os_name):
            for path in self.build_job(entry["image"]).iterdir():
                self.assertFalse((directory / path.name).exists(), path.name)
                shutil.copy(path, directory / path.name)

    def package_steps(self, os_name, ws):
        """Run the steps of the package job; the result of the first that fails, or of the last."""
        for path, step, env in (
            (BUILD_OS, "Merge the checksum lines of the images", {}),
            (action(os_name, "package"), "Write the Imager manifest", {"DIRECTORY": "release", "TAG": "v9.9.9"}),
            (BUILD_OS, "Add the manifest to the checksums", {"MANIFEST": manifest_name(os_name)}),
        ):
            result = self.run_step(ws, path, step, OS=os_name, **env)
            if result.returncode:
                break
        return result

    def package_job(self, os_name):
        """The artifact of a package job: the manifest and the SHA256SUMS part."""
        ws = self.workspace(f"package-{os_name}")
        self.download(os_name, ws / "release")
        result = self.package_steps(os_name, ws)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return [ws / "release" / name for name in (f"{os_name}.sha256", manifest_name(os_name))]

    def release_workspace(self):
        """The release job's downloads: every image, both packages and the AO bundle."""
        ws = self.workspace("release-job")
        (ws / "release").mkdir()
        for os_name in OSES:
            self.download(os_name, ws / "images")
            for path in self.package_job(os_name):
                shutil.copy(path, ws / "release" / path.name)
        (ws / "ao-artifact").mkdir()
        (ws / "ao-artifact/ao-revision").write_text(AO_REVISION)
        return ws

    def release_job(self, ws):
        return self.run_step(ws, IMAGES, "Verify and assemble release assets")

    def test_a_build_job_writes_the_line_of_its_image(self):
        for os_name in OSES:
            for entry in matrix(os_name):
                image = entry["image"]
                with self.subTest(image=image):
                    artifact = self.build_job(image)
                    self.assertEqual(
                        sorted(path.name for path in artifact.iterdir()), [f"{image}.img.xz", f"{image}.sha256"]
                    )
                    self.assertEqual(
                        (artifact / f"{image}.sha256").read_text(),
                        f"{sha256(artifact / f'{image}.img.xz')}  {image}.img.xz\n",
                    )

    def test_a_package_job_lists_the_images_in_matrix_order_then_the_manifest(self):
        for os_name in OSES:
            with self.subTest(os=os_name):
                part, manifest = self.package_job(os_name)
                images = [f"{entry['image']}.img.xz" for entry in matrix(os_name)]
                self.assertEqual(
                    [line.split("  ")[1] for line in part.read_text().splitlines()], [*images, manifest.name]
                )
                # The directory holds nothing else: the lines of the build
                # jobs were merged into the part.
                self.assertEqual(
                    {path.name for path in part.parent.iterdir()}, {*images, part.name, manifest.name}
                )
                entries = json.loads(manifest.read_text())["os_list"]
                self.assertEqual([entry["url"].rsplit("/", 1)[1] for entry in entries], sorted(images))
                for entry in entries:
                    self.assertIn("/releases/download/v9.9.9/", entry["url"])

    def test_a_package_job_fails_for_a_changed_or_missing_image(self):
        cases = {
            "pi-forge-nixos-ao-rpi4.img.xz does not match its line":
                lambda r: (r / "pi-forge-nixos-ao-rpi4.img.xz").write_bytes(lzma.compress(b"other")),
            "lists pi-forge-nixos-ao-rpi4.img.xz, which is missing":
                lambda r: (r / "pi-forge-nixos-ao-rpi4.img.xz").unlink(),
            "pi-forge-nixos-emeet-rpi3.sha256": lambda r: (r / "pi-forge-nixos-emeet-rpi3.sha256").unlink(),
            "does not list: notes.txt": lambda r: (r / "notes.txt").write_text("x"),
        }
        for number, (message, change) in enumerate(cases.items()):
            with self.subTest(message=message):
                ws = self.workspace(f"case-{number}")
                self.download("nixos", ws / "release")
                change(ws / "release")
                result = self.package_steps("nixos", ws)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(message, result.stderr)
                self.assertFalse((ws / "release" / manifest_name("nixos")).exists())

    def test_release_job_assembles_one_uniform_sha256sums(self):
        ws = self.release_workspace()
        result = self.release_job(ws)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        release = ws / "release"
        self.assertEqual({path.name for path in release.iterdir()}, RELEASE_ASSETS)
        self.assertEqual((release / "AO_REVISION").read_text(), AO_REVISION)
        lines = (release / "SHA256SUMS").read_text().splitlines()
        self.assertEqual(
            [line.split("  ")[1] for line in lines],
            [
                "pi-forge-ao.img.xz", "pi-forge-emeet.img.xz", "pi-forge.rpi-imager-manifest", "AO_REVISION",
                "pi-forge-nixos-ao-rpi3.img.xz", "pi-forge-nixos-emeet-rpi3.img.xz",
                "pi-forge-nixos-ao-rpi4.img.xz", "pi-forge-nixos-emeet-rpi4.img.xz",
                "pi-forge-nixos.rpi-imager-manifest",
            ],
        )
        for line in lines:
            digest, name = line.split("  ")
            self.assertEqual(digest, sha256(release / name), name)
        # The workflow's own `sha256sum -c` ran; the manifests carry the
        # hash of each image as downloaded.
        self.assertIn("pi-forge-nixos.rpi-imager-manifest: OK", result.stdout)
        for manifest in ("pi-forge.rpi-imager-manifest", "pi-forge-nixos.rpi-imager-manifest"):
            entries = json.loads((release / manifest).read_text())["os_list"]
            self.assertEqual(len(entries), 2 if manifest == "pi-forge.rpi-imager-manifest" else 4)
            for entry in entries:
                name = entry["url"].rsplit("/", 1)[1]
                self.assertEqual(entry["image_download_sha256"], sha256(release / name), name)

    def test_release_job_fails_for_a_changed_missing_or_extra_asset(self):
        cases = {
            "pi-forge-nixos-ao-rpi3.img.xz does not match its line":
                lambda ws: (ws / "images/pi-forge-nixos-ao-rpi3.img.xz").write_bytes(lzma.compress(b"other")),
            "pi-forge.rpi-imager-manifest does not match its line":
                lambda ws: (ws / "release/pi-forge.rpi-imager-manifest").write_text("{}\n"),
            "nixos.sha256": lambda ws: (ws / "release/nixos.sha256").unlink(),
            "lists pi-forge-emeet.img.xz, which is missing": lambda ws: (ws / "images/pi-forge-emeet.img.xz").unlink(),
            "does not list: notes.txt": lambda ws: (ws / "release/notes.txt").write_text("x"),
            "ao-revision": lambda ws: (ws / "ao-artifact/ao-revision").unlink(),
        }
        base = self.root
        for number, (message, change) in enumerate(cases.items()):
            with self.subTest(message=message):
                self.root = base / f"case-{number}"
                self.root.mkdir()
                self.built = {}
                ws = self.release_workspace()
                change(ws)
                result = self.release_job(ws)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(message, result.stderr)

    def test_the_workflows_write_no_checksum_file_with_sha256sum(self):
        # sha256sum only checks; release-checksums.py writes every line.
        for path in step_files():
            for line in path.read_text(encoding="utf-8").splitlines():
                if "sha256sum" in line:
                    with self.subTest(file=path.name, line=line.strip()):
                        self.assertRegex(line, r"sha256sum -c ")
                        self.assertNotRegex(line, r">")


if __name__ == "__main__":
    unittest.main()
