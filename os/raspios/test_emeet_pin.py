from pathlib import Path
import re
import unittest


RASPIOS = Path(__file__).resolve().parent


class EmeetPinTest(unittest.TestCase):
    def test_raspberry_pi_os_and_nixos_images_use_the_same_emeet_pixyd(self):
        flake = (RASPIOS.parent / "nixos" / "flake.nix").read_text()
        nixos = re.findall(r'emeet-pixyd\.url = "github:LarsArtmann/emeet-pixyd/([^"]+)"', flake)
        pin = dict(
            line.split("=", 1)
            for line in (RASPIOS / "emeet-pixyd.pin").read_text().splitlines()
            if line and not line.startswith("#")
        )
        self.assertEqual(nixos, [pin["version"]])
        self.assertRegex(pin["sha256"], r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
