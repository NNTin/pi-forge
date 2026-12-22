from pathlib import Path
import json
import re
import unittest


IMAGE = Path(__file__).resolve().parent
NIXOS = IMAGE.parent / "nixos"
PATCH = "emeet-pixyd-stream-write-deadline.patch"


class EmeetPinTest(unittest.TestCase):
    def setUp(self):
        self.pin = dict(
            line.split("=", 1)
            for line in (IMAGE / "emeet-pixyd.pin").read_text().splitlines()
            if line and not line.startswith("#")
        )

    def test_raspberry_pi_os_and_nixos_images_use_the_same_emeet_pixyd(self):
        flake = (NIXOS / "flake.nix").read_text()
        tags = re.findall(r'emeet-pixyd\.url = "github:LarsArtmann/emeet-pixyd/([^"]+)"', flake)
        lock = json.loads((NIXOS / "flake.lock").read_text())
        self.assertEqual(tags, [self.pin["version"]])
        self.assertEqual(lock["nodes"]["emeet-pixyd"]["locked"]["rev"], self.pin["commit"])
        self.assertRegex(self.pin["commit"], r"^[0-9a-f]{40}$")
        self.assertRegex(self.pin["go"], r"^\d+\.\d+\.\d+$")

    def test_both_images_apply_the_same_patch_and_say_so_in_the_version(self):
        patched = self.pin["patched_version"]
        self.assertRegex(patched, re.escape(self.pin["version"]) + r"\+pi-forge\.[1-9]\d*$")

        package = (NIXOS / "packages" / "emeet-pixyd.nix").read_text()
        self.assertIn(f'version = "{patched}";', package)
        self.assertIn(f"../patches/{PATCH}", package)
        self.assertIn(f"../nixos/patches/{PATCH}", (IMAGE / "build-emeet-pixyd.sh").read_text())

        # A bumped pin needs the patch checked, or removed, for the new commit.
        header = (NIXOS / "patches" / PATCH).read_text().split("\ndiff --git", 1)[0]
        self.assertIn(f"Upstream commit: {self.pin['commit']}", header)
        self.assertIn("Remove when:", header)


if __name__ == "__main__":
    unittest.main()
