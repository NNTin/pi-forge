import hashlib
import importlib.util
import json
import lzma
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import imager_settings


SCRIPT = Path(__file__).with_name("create-imager-manifest.py")


class ManifestTest(unittest.TestCase):
    def test_manifest_describes_only_the_ao_image_with_its_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # A Lite image left in the directory must not be offered.
            for variant in ("lite", "ao"):
                (root / f"pi-forge-{variant}.img.xz").write_bytes(
                    lzma.compress(f"{variant} image".encode())
                )
            subprocess.run(
                [sys.executable, str(SCRIPT), directory, "NNTin/pi-forge", "v0.1.1"],
                check=True,
            )
            text = (root / "pi-forge.rpi-imager-manifest").read_text()
            self.assertNotIn("pi5-64bit", text)
            manifest = json.loads(text)
            self.assertEqual([entry["name"] for entry in manifest["os_list"]], ["pi-forge AO v0.1.1"])
            entry = manifest["os_list"][0]
            data = b"ao image"
            filename = "pi-forge-ao.img.xz"
            self.assertEqual(entry["init_format"], "cloudinit-rpi")
            self.assertEqual(entry["capabilities"], ["passwordless_sudo"])
            self.assertEqual(entry["extract_size"], len(data))
            self.assertEqual(entry["extract_sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(entry["image_download_size"], (root / filename).stat().st_size)
            self.assertEqual(entry["image_download_sha256"], hashlib.sha256((root / filename).read_bytes()).hexdigest())
            self.assertEqual(entry["url"], f"https://github.com/NNTin/pi-forge/releases/download/v0.1.1/{filename}")
            self.assertEqual(set(entry["devices"]), {"pi3-64bit", "pi4-64bit"})
            self.assertEqual(
                {tag for device in manifest["imager"]["devices"] for tag in device["tags"]},
                set(manifest["os_list"][0]["devices"]),
            )

    def test_manifest_offers_the_emeet_image_next_to_ao(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            images = {
                "pi-forge-ao.img.xz": b"ao image",
                "pi-forge-emeet.img.xz": b"emeet image",
            }
            for filename, data in images.items():
                (root / filename).write_bytes(lzma.compress(data))
            subprocess.run(
                [sys.executable, str(SCRIPT), directory, "NNTin/pi-forge", "v0.3.0"],
                check=True,
            )
            manifest = json.loads((root / "pi-forge.rpi-imager-manifest").read_text())
            self.assertEqual(
                [entry["name"] for entry in manifest["os_list"]],
                ["pi-forge AO v0.3.0", "pi-forge EMEET v0.3.0"],
            )
            for entry, (filename, data) in zip(manifest["os_list"], images.items()):
                self.assertEqual(entry["url"], f"https://github.com/NNTin/pi-forge/releases/download/v0.3.0/{filename}")
                self.assertEqual(entry["init_format"], "cloudinit-rpi")
                self.assertEqual(entry["capabilities"], ["passwordless_sudo"])
                self.assertEqual(entry["extract_size"], len(data))
                self.assertEqual(entry["extract_sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(entry["image_download_size"], (root / filename).stat().st_size)
                self.assertEqual(entry["image_download_sha256"], hashlib.sha256((root / filename).read_bytes()).hexdigest())
                self.assertEqual(entry["devices"], ["pi3-64bit", "pi4-64bit"])

    def test_missing_image_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, str(SCRIPT), directory, "NNTin/pi-forge", "v0.1.1"],
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(directory) / "pi-forge.rpi-imager-manifest").exists())

    def test_nixos_manifest_supports_local_images_and_release_downloads(self):
        with tempfile.TemporaryDirectory(prefix="pi forge ") as directory:
            root = Path(directory)
            images = {
                "pi-forge-nixos-emeet-rpi4.img.xz": ("pi4-64bit", b"Pi 4 EMEET"),
            }
            for filename, (_, data) in images.items():
                (root / filename).write_bytes(lzma.compress(data))
            # Base images and unsupported boards must be left out of the manifest.
            for filename in ("pi-forge-nixos-base-rpi4.img.xz", "pi-forge-nixos-emeet-rpi5.img.xz"):
                (root / filename).write_bytes(lzma.compress(filename.encode()))
            for release in ([], ["NNTin/pi-forge", "nixos-test-123"]):
                subprocess.run(
                    [sys.executable, str(SCRIPT), "--nixos", directory, *release], check=True
                )
                text = (root / "pi-forge-nixos.rpi-imager-manifest").read_text()
                self.assertNotIn("pi5-64bit", text)
                manifest = json.loads(text)
                self.assertEqual(len(manifest["os_list"]), len(images))
                # Only a release has a version to show.
                suffix = " nixos-test-123" if release else ""
                self.assertEqual(
                    [entry["name"] for entry in manifest["os_list"]],
                    [f"pi-forge NixOS EMEET (Raspberry Pi 4){suffix}"],
                )
                self.assertEqual(
                    [device["tags"] for device in manifest["imager"]["devices"]],
                    [["pi4-64bit"]],
                )
                for entry, (filename, (tag, data)) in zip(manifest["os_list"], images.items()):
                    path = root / filename
                    url = (
                        f"https://github.com/NNTin/pi-forge/releases/download/nixos-test-123/{filename}"
                        if release else path.as_uri()
                    )
                    self.assertEqual(entry["url"], url)
                    self.assertEqual(entry["init_format"], "cloudinit")
                    self.assertEqual(entry["capabilities"], ["passwordless_sudo"])
                    self.assertEqual(entry["devices"], [tag])
                    self.assertEqual(entry["extract_size"], len(data))
                    self.assertEqual(entry["extract_sha256"], hashlib.sha256(data).hexdigest())
                    self.assertEqual(entry["image_download_size"], path.stat().st_size)
                    self.assertEqual(entry["image_download_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_nixos_manifest_offers_ao_next_to_emeet_for_both_boards(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for variant in ("ao", "emeet"):
                for board in ("rpi3", "rpi4"):
                    (root / f"pi-forge-nixos-{variant}-{board}.img.xz").write_bytes(
                        lzma.compress(f"{board} {variant}".encode())
                    )
            subprocess.run(
                [sys.executable, str(SCRIPT), "--nixos", directory, "NNTin/pi-forge", "v0.4.0"],
                check=True,
            )
            manifest = json.loads((root / "pi-forge-nixos.rpi-imager-manifest").read_text())
            base = "https://github.com/NNTin/pi-forge/releases/download/v0.4.0"
            self.assertEqual(
                [
                    (entry["name"], entry["description"], entry["url"], entry["devices"])
                    for entry in manifest["os_list"]
                ],
                [
                    (
                        f"pi-forge NixOS {label} ({model}) v0.4.0",
                        description,
                        f"{base}/pi-forge-nixos-{variant}-{board}.img.xz",
                        [tag],
                    )
                    for variant, label, description in (
                        ("ao", "AO", "64-bit NixOS with NNTin AO"),
                        ("emeet", "EMEET", "64-bit NixOS with emeet-pixyd"),
                    )
                    for board, model, tag in (
                        ("rpi3", "Raspberry Pi 3 Model B", "pi3-64bit"),
                        ("rpi4", "Raspberry Pi 4", "pi4-64bit"),
                    )
                ],
            )
            # Imager offers "Enable passwordless sudo" only for entries that declare it.
            self.assertEqual(
                [entry["capabilities"] for entry in manifest["os_list"]],
                [["passwordless_sudo"]] * 4,
            )
            self.assertEqual(
                [device["tags"] for device in manifest["imager"]["devices"]],
                [["pi3-64bit"], ["pi4-64bit"]],
            )

    def test_the_manifests_declare_only_capabilities_the_registry_supports_or_excludes(self):
        # Both manifests with every image, as the release writes them. Each
        # entry, for each of its boards, gets no capability that pi-forge
        # doesn't know (shared/imager_settings.py): a new one has to be
        # ported or excluded there first.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = ["pi-forge-ao.img.xz", "pi-forge-emeet.img.xz"] + [
                f"pi-forge-nixos-{variant}-{board}.img.xz" for variant in ("ao", "emeet") for board in ("rpi3", "rpi4")
            ]
            for name in names:
                (root / name).write_bytes(lzma.compress(name.encode()))
            for nixos in ([], ["--nixos"]):
                subprocess.run([sys.executable, str(SCRIPT), *nixos, directory, "NNTin/pi-forge", "v1.0.0"],
                               check=True)
            checked = 0
            for manifest_name in ("pi-forge.rpi-imager-manifest", "pi-forge-nixos.rpi-imager-manifest"):
                manifest = json.loads((root / manifest_name).read_text())
                for entry in manifest["os_list"]:
                    self.assertIn(entry["init_format"], imager_settings.PI_FORGE_FORMATS)
                    for device in manifest["imager"]["devices"]:
                        if device["tags"][0] not in entry["devices"]:
                            continue
                        with self.subTest(entry=entry["name"], device=device["name"]):
                            offer = imager_settings.offer_for_entry(entry, device)
                            self.assertEqual(offer.unknown_capabilities(), ())
                            for capability in offer.capabilities:
                                self.assertIn(capability.state, (imager_settings.SUPPORTED, imager_settings.EXCLUDED))
                            self.assertNotEqual(offer.offered(), ())
                            checked += 1
            self.assertEqual(checked, 2 * 2 + 4)

    def test_the_capabilities_each_family_and_board_declares(self):
        # What netinstall_devices.py's check reads (pi-forge#113), and what
        # the manifests write: one entry per family and per board.
        spec = importlib.util.spec_from_file_location("create_imager_manifest", SCRIPT)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        self.assertEqual(set(script.OS_CAPABILITIES), set(imager_settings.PI_FORGE_FORMATS))
        self.assertEqual(set(script.DEVICE_CAPABILITIES), set(script.BOARDS))
        for names in script.OS_CAPABILITIES.values():
            self.assertTrue(set(names) <= set(imager_settings.OS_CAPABILITIES))
        for names in script.DEVICE_CAPABILITIES.values():
            self.assertTrue(set(names) <= set(imager_settings.DEVICE_CAPABILITIES))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("pi-forge-ao.img.xz", "pi-forge-nixos-ao-rpi4.img.xz"):
                (root / name).write_bytes(lzma.compress(name.encode()))
            for nixos in ([], ["--nixos"]):
                subprocess.run([sys.executable, str(SCRIPT), *nixos, directory, "NNTin/pi-forge", "v1.0.0"],
                               check=True)
            for manifest_name, init_format in (("pi-forge.rpi-imager-manifest", "cloudinit-rpi"),
                                               ("pi-forge-nixos.rpi-imager-manifest", "cloudinit")):
                manifest = json.loads((root / manifest_name).read_text())
                for entry in manifest["os_list"]:
                    self.assertEqual(entry["capabilities"], script.OS_CAPABILITIES[init_format])

    def test_nightly_manifests_download_from_the_nightly_release(self):
        # The rolling prerelease (pi-forge#41) has the tag nightly.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = [
                "pi-forge-ao.img.xz", "pi-forge-emeet.img.xz",
                "pi-forge-nixos-ao-rpi3.img.xz", "pi-forge-nixos-emeet-rpi4.img.xz",
            ]
            for filename in names:
                (root / filename).write_bytes(lzma.compress(filename.encode()))
            for option, manifest_name, count in (
                ([], "pi-forge.rpi-imager-manifest", 2),
                (["--nixos"], "pi-forge-nixos.rpi-imager-manifest", 2),
            ):
                with self.subTest(manifest=manifest_name):
                    subprocess.run(
                        [sys.executable, str(SCRIPT), *option, directory, "NNTin/pi-forge", "nightly"],
                        check=True,
                    )
                    entries = json.loads((root / manifest_name).read_text())["os_list"]
                    self.assertEqual(len(entries), count)
                    for entry in entries:
                        filename = entry["url"].rsplit("/", 1)[1]
                        self.assertEqual(
                            entry["url"],
                            f"https://github.com/NNTin/pi-forge/releases/download/nightly/{filename}",
                        )
                        self.assertTrue(entry["name"].endswith(" nightly"), entry["name"])
                        self.assertEqual(
                            entry["image_download_sha256"],
                            hashlib.sha256((root / filename).read_bytes()).hexdigest(),
                        )

    def test_other_tags_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "pi-forge-ao.img.xz").write_bytes(lzma.compress(b"ao"))
            for tag in ("nightly-2026", "latest", "main"):
                with self.subTest(tag=tag):
                    result = subprocess.run(
                        [sys.executable, str(SCRIPT), directory, "NNTin/pi-forge", tag],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("tag must be a version tag or nightly", result.stderr)
                    self.assertFalse((Path(directory) / "pi-forge.rpi-imager-manifest").exists())


if __name__ == "__main__":
    unittest.main()
