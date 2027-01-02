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

# What each family's entries declare (pi-forge#114): the interfaces and the
# USB gadget only where cc_raspberry_pi applies Imager's rpi: section.
RASPBERRY_PI_OS_CAPABILITIES = ["passwordless_sudo", "user_required", "i2c", "spi", "onewire", "serial", "usb_otg"]
NIXOS_CAPABILITIES = ["passwordless_sudo", "user_required"]
# The boards, the same in both manifests. A Pi 3 Model B has no USB OTG, and
# only a Pi 5 could have serial_on_console_only.
DEVICES = [
    {"name": "Raspberry Pi 3 Model B", "description": "Model B v1.2", "tags": ["pi3-64bit"],
     "capabilities": ["i2c", "spi", "onewire", "serial"]},
    {"name": "Raspberry Pi 4", "description": "Model B", "tags": ["pi4-64bit"],
     "capabilities": ["i2c", "spi", "onewire", "serial", "usb_otg"]},
]


def load_script():
    spec = importlib.util.spec_from_file_location("create_imager_manifest", SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def write_release(directory):
    """Both manifests of a release with every image, as the release writes
    them: their content, by file name."""
    root = Path(directory)
    names = ["pi-forge-ao.img.xz", "pi-forge-emeet.img.xz"] + [
        f"pi-forge-nixos-{variant}-{board}.img.xz" for variant in ("ao", "emeet") for board in ("rpi3", "rpi4")
    ]
    for name in names:
        (root / name).write_bytes(lzma.compress(name.encode()))
    manifests = {}
    for nixos, manifest_name in (([], "pi-forge.rpi-imager-manifest"),
                                 (["--nixos"], "pi-forge-nixos.rpi-imager-manifest")):
        subprocess.run([sys.executable, str(SCRIPT), *nixos, directory, "NNTin/pi-forge", "v1.0.0"], check=True)
        manifests[manifest_name] = json.loads((root / manifest_name).read_text())
    return manifests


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
            self.assertEqual(entry["capabilities"], RASPBERRY_PI_OS_CAPABILITIES)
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
                self.assertEqual(entry["capabilities"], RASPBERRY_PI_OS_CAPABILITIES)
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
                    self.assertEqual(entry["capabilities"], NIXOS_CAPABILITIES)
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
            # Imager offers "Enable passwordless sudo" only for entries that
            # declare it, and no interfaces without their capabilities.
            self.assertEqual(
                [entry["capabilities"] for entry in manifest["os_list"]],
                [NIXOS_CAPABILITIES] * 4,
            )
            self.assertEqual(manifest["imager"]["devices"], DEVICES)

    def test_the_manifests_declare_only_capabilities_the_registry_supports(self):
        # Both manifests with every image, as the release writes them. Each
        # entry, for each of its boards, declares only capabilities that
        # pi-forge supports (shared/imager_settings.py): a new one has to be
        # ported there first, and an excluded one is never declared.
        with tempfile.TemporaryDirectory() as directory:
            manifests = write_release(directory)
        checked = 0
        for manifest in manifests.values():
            for entry in manifest["os_list"]:
                self.assertIn(entry["init_format"], imager_settings.PI_FORGE_FORMATS)
                for device in manifest["imager"]["devices"]:
                    if device["tags"][0] not in entry["devices"]:
                        continue
                    with self.subTest(entry=entry["name"], device=device["name"]):
                        offer = imager_settings.offer_for_entry(entry, device)
                        self.assertEqual(offer.unknown_capabilities(), ())
                        self.assertEqual({capability.state for capability in offer.capabilities},
                                         {imager_settings.SUPPORTED})
                        self.assertEqual(offer.excluded(), ())
                        self.assertEqual(offer.not_supported_yet(), ())
                        self.assertNotEqual(offer.offered(), ())
                        checked += 1
        self.assertEqual(checked, 2 * 2 + 4)

    def test_the_capabilities_each_family_and_board_declares(self):
        # What netinstall_devices.py's check reads (pi-forge#113), and what
        # the manifests write: one list per family and per board, from the
        # registry.
        script = load_script()
        self.assertEqual(script.OS_CAPABILITIES,
                         {"cloudinit-rpi": RASPBERRY_PI_OS_CAPABILITIES, "cloudinit": NIXOS_CAPABILITIES})
        self.assertEqual(script.DEVICE_CAPABILITIES,
                         {"rpi3": DEVICES[0]["capabilities"], "rpi4": DEVICES[1]["capabilities"]})
        for init_format, names in script.OS_CAPABILITIES.items():
            self.assertEqual(tuple(names), imager_settings.family_capabilities(init_format))
        with tempfile.TemporaryDirectory() as directory:
            manifests = write_release(directory)
        for manifest_name, init_format in (("pi-forge.rpi-imager-manifest", "cloudinit-rpi"),
                                           ("pi-forge-nixos.rpi-imager-manifest", "cloudinit")):
            for entry in manifests[manifest_name]["os_list"]:
                with self.subTest(entry=entry["name"]):
                    self.assertEqual(entry["capabilities"], script.OS_CAPABILITIES[init_format])

    def test_the_interfaces_are_offered_on_raspberry_pi_os_only_and_the_gadget_on_a_pi_4_only(self):
        with tempfile.TemporaryDirectory() as directory:
            manifests = write_release(directory)
        rpi, nixos = manifests["pi-forge.rpi-imager-manifest"], manifests["pi-forge-nixos.rpi-imager-manifest"]
        pi3, pi4 = rpi["imager"]["devices"]
        offered = {
            (family, device["name"]): {o.setting.name for o in imager_settings.offer_for_entry(entry, device).offered()}
            for family, manifest in (("Raspberry Pi OS", rpi), ("NixOS", nixos))
            for entry in manifest["os_list"] for device in (pi3, pi4) if device["tags"][0] in entry["devices"]
        }
        interfaces = {"i2c", "spi", "onewire", "serial"}
        self.assertEqual(offered[("Raspberry Pi OS", "Raspberry Pi 4")] & (interfaces | {"usb_gadget"}),
                         interfaces | {"usb_gadget"})
        self.assertEqual(offered[("Raspberry Pi OS", "Raspberry Pi 3 Model B")] & (interfaces | {"usb_gadget"}),
                         interfaces)
        for board in ("Raspberry Pi 3 Model B", "Raspberry Pi 4"):
            self.assertEqual(offered[("NixOS", board)] & (interfaces | {"usb_gadget"}), set())
            for family in ("Raspberry Pi OS", "NixOS"):
                self.assertLessEqual({"passwordless_sudo", "user_required"}, offered[(family, board)])
        # No board gets Imager's "Console" serial mode.
        entry = rpi["os_list"][0]
        for device in (pi3, pi4):
            serial = imager_settings.offer_for_entry(entry, device).setting("serial")
            self.assertNotIn("console", [choice.value for choice in serial.choices])

    def test_the_device_entries_are_the_same_in_both_manifests(self):
        # site/build.py merges the devices of both manifests by equality: a
        # board that differed would be listed twice.
        with tempfile.TemporaryDirectory() as directory:
            manifests = write_release(directory)
        for manifest in manifests.values():
            self.assertEqual(manifest["imager"]["devices"], DEVICES)
            for device in manifest["imager"]["devices"]:
                self.assertNotIn("serial_on_console_only", device["capabilities"])

    def test_what_a_board_lacks_is_a_supported_device_capability_with_a_reason(self):
        # A name the registry doesn't support would remove nothing.
        script = load_script()
        self.assertEqual(set(script.BOARD_LACKS), set(script.BOARDS))
        for board, lacks in script.BOARD_LACKS.items():
            for name, reason in lacks.items():
                with self.subTest(board=board, capability=name):
                    self.assertIn(name, imager_settings.supported_device_capabilities())
                    self.assertTrue(reason.strip())
        self.assertEqual(set(script.BOARD_LACKS["rpi3"]), {"usb_otg", "serial_on_console_only"})
        self.assertEqual(set(script.BOARD_LACKS["rpi4"]), {"serial_on_console_only"})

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
