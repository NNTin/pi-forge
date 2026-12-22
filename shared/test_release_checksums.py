"""SHA256SUMS of a release: the script and the workflow steps that use it.

The release job only runs for tag pushes, so these tests run the workflow's
own checksum steps, read from images.yml, on small images: the Raspberry Pi
OS job, the four NixOS jobs and the release job that merges their output.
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
import textwrap
import unittest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "release-checksums.py"
WORKFLOW = HERE.parent / ".github/workflows/images.yml"
NIXOS_IMAGES = ("rpi3-ao", "rpi3-emeet", "rpi4-ao", "rpi4-emeet")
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


def step_script(job, step):
    """The `run:` script of a step of a job in images.yml."""
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"  {job}:")
    end = next(
        (i for i in range(start + 1, len(lines)) if re.match(r"  \S", lines[i])),
        len(lines),
    )
    job_lines = lines[start:end]
    name = job_lines.index(next(l for l in job_lines if l.strip() == f"- name: {step}"))
    for i in range(name + 1, len(job_lines)):
        text = job_lines[i]
        if text.strip().startswith("- "):
            break
        if text.strip() == "run: |":
            indent = len(text) - len(text.lstrip()) + 1
            body = []
            for line in job_lines[i + 1:]:
                if line.strip() and len(line) - len(line.lstrip()) < indent:
                    break
                body.append(line)
            return textwrap.dedent("\n".join(body)) + "\n"
    raise AssertionError(f"{job}: step {step!r} has no run block")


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
    """Runs the checksum steps of images.yml as the three jobs would."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # verify-image.sh mounts the image as root; the tests skip it.
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "sudo").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "sudo").chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "NNTin/pi-forge",
        }

    def workspace(self, name):
        path = self.root / name
        path.mkdir()
        (path / "shared").symlink_to(HERE)
        return path

    def run_step(self, cwd, job, step, expressions=None, **env):
        script = step_script(job, step)
        for expression, value in (expressions or {}).items():
            script = script.replace("${{ " + expression + " }}", value)
        self.assertNotIn("${{", script, "an expression the test does not substitute")
        return subprocess.run(
            ["bash", "-c", script], cwd=cwd, env={**self.env, **env},
            capture_output=True, text=True,
        )

    def raspberry_pi_os_job(self):
        ws = self.workspace("images")
        (ws / "pi-gen/deploy").mkdir(parents=True)
        for variant in ("ao", "emeet"):
            (ws / f"pi-gen/deploy/pi-forge-{variant}.img.xz").write_bytes(
                lzma.compress(f"{variant} image".encode())
            )
        (ws / "ao-artifact").mkdir()
        (ws / "ao-artifact/ao-revision").write_text(AO_REVISION)
        result = self.run_step(ws, "images", "Verify images and generate checksums", MANIFEST_TAG="v9.9.9")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return ws / "release"

    def nixos_job(self, image):
        ws = self.workspace(f"nixos-{image}")
        (ws / "os/nixos/result/sd-image").mkdir(parents=True)
        (ws / "os/nixos/result/sd-image/nixos.img").write_bytes(f"nixos {image}".encode())
        result = self.run_step(ws, "nixos-image", "Compress, verify and checksum", {"matrix.image": image})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return ws / "release"

    def release_workspace(self):
        """The release job's directory: every build job's artifact, merged."""
        ws = self.workspace("release-job")
        (ws / "release").mkdir()
        for artifact in (self.raspberry_pi_os_job(), *map(self.nixos_job, NIXOS_IMAGES)):
            for path in artifact.iterdir():
                self.assertFalse((ws / "release" / path.name).exists(), path.name)
                shutil.copy(path, ws / "release" / path.name)
        return ws

    def release_job(self, ws):
        return self.run_step(ws, "release", "Verify and assemble release assets", TAG="v9.9.9")

    def test_build_jobs_write_plain_names_and_list_ao_revision(self):
        release = self.raspberry_pi_os_job()
        self.assertEqual(
            [line.split("  ")[1] for line in (release / "SHA256SUMS").read_text().splitlines()],
            ["pi-forge-ao.img.xz", "pi-forge-emeet.img.xz", "pi-forge.rpi-imager-manifest", "AO_REVISION"],
        )
        nixos = self.nixos_job("rpi4-emeet")
        self.assertEqual(
            (nixos / "rpi4-emeet.sha256").read_text(),
            f"{sha256(nixos / 'pi-forge-nixos-emeet-rpi4.img.xz')}  pi-forge-nixos-emeet-rpi4.img.xz\n",
        )

    def test_release_job_assembles_one_uniform_sha256sums(self):
        ws = self.release_workspace()
        result = self.release_job(ws)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        release = ws / "release"
        self.assertEqual({path.name for path in release.iterdir()}, RELEASE_ASSETS)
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
            "pi-forge-nixos-ao-rpi3.img.xz does not match its line": lambda r: (r / "pi-forge-nixos-ao-rpi3.img.xz").write_bytes(lzma.compress(b"other")),
            "AO_REVISION does not match its line": lambda r: (r / "AO_REVISION").write_text("0" * 40 + "\n"),
            "rpi4-ao.sha256": lambda r: (r / "rpi4-ao.sha256").unlink(),
            "lists pi-forge-emeet.img.xz, which is missing": lambda r: (r / "pi-forge-emeet.img.xz").unlink(),
            "does not list: notes.txt": lambda r: (r / "notes.txt").write_text("x"),
        }
        base = self.root
        for number, (message, change) in enumerate(cases.items()):
            with self.subTest(message=message):
                self.root = base / f"case-{number}"
                self.root.mkdir()
                ws = self.release_workspace()
                change(ws / "release")
                result = self.release_job(ws)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(message, result.stderr)

    def test_the_workflow_writes_no_checksum_file_with_sha256sum(self):
        # sha256sum only checks; release-checksums.py writes every line.
        for line in WORKFLOW.read_text(encoding="utf-8").splitlines():
            if "sha256sum" in line:
                with self.subTest(line=line.strip()):
                    self.assertRegex(line, r"sha256sum -c ")
                    self.assertNotRegex(line, r">")


if __name__ == "__main__":
    unittest.main()
