import hashlib
import json
import lzma
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name("create-imager-manifest.py")


class ManifestTest(unittest.TestCase):
    def test_manifest_describes_both_compressed_images(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for variant in ("lite", "ao"):
                (root / f"pi-forge-{variant}.img.xz").write_bytes(
                    lzma.compress(f"{variant} image".encode())
                )
            subprocess.run(
                [sys.executable, str(SCRIPT), directory, "NNTin/pi-forge", "v0.1.1"],
                check=True,
            )
            manifest = json.loads((root / "pi-forge.rpi-imager-manifest").read_text())
            self.assertEqual(len(manifest["os_list"]), 2)
            for entry, variant in zip(manifest["os_list"], ("lite", "ao")):
                data = f"{variant} image".encode()
                filename = f"pi-forge-{variant}.img.xz"
                self.assertEqual(entry["init_format"], "cloudinit-rpi")
                self.assertEqual(entry["extract_size"], len(data))
                self.assertEqual(entry["extract_sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(entry["image_download_size"], (root / filename).stat().st_size)
                self.assertEqual(entry["url"], f"https://github.com/NNTin/pi-forge/releases/download/v0.1.1/{filename}")
                self.assertEqual(set(entry["devices"]), {"pi3-64bit", "pi4-64bit", "pi5-64bit"})
            self.assertEqual(
                {tag for device in manifest["imager"]["devices"] for tag in device["tags"]},
                set(manifest["os_list"][0]["devices"]),
            )

    def test_missing_image_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, str(SCRIPT), directory, "NNTin/pi-forge", "v0.1.1"],
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(directory) / "pi-forge.rpi-imager-manifest").exists())


if __name__ == "__main__":
    unittest.main()
