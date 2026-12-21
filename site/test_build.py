import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest

import build


class WebsiteBuildTest(unittest.TestCase):
    IMAGE_FORMATS = {
        "pi-forge-lite.img.xz": "cloudinit-rpi",
        "pi-forge-ao.img.xz": "cloudinit-rpi",
        "pi-forge-nixos-base-rpi3.img.xz": "cloudinit",
        "pi-forge-nixos-emeet-rpi3.img.xz": "cloudinit",
        "pi-forge-nixos-base-rpi4.img.xz": "cloudinit",
    }

    MANIFEST_IMAGES = {
        "pi-forge.rpi-imager-manifest": (
            "pi-forge-lite.img.xz",
            "pi-forge-ao.img.xz",
        ),
        "pi-forge-nixos.rpi-imager-manifest": (
            "pi-forge-nixos-base-rpi3.img.xz",
            "pi-forge-nixos-emeet-rpi3.img.xz",
            "pi-forge-nixos-base-rpi4.img.xz",
        ),
    }

    IMAGE_NAMES = tuple(
        name
        for names in MANIFEST_IMAGES.values()
        for name in names
    )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

        self.assets = {}
        self.entries = {}
        self.manifest_paths = {}
        self.devices = []

        for manifest_name, image_names in self.MANIFEST_IMAGES.items():
            self.entries[manifest_name] = []

            for name in image_names:
                self.add_image(
                    manifest_name, name, self.IMAGE_FORMATS[name]
                )

        self.write_fixture()

        self.release = {
            "id": 1,
            "tag_name": "v1",
            "draft": False,
            "prerelease": True,
            "published_at": "2026-01-01T00:00:00Z",
            "html_url": (
                "https://github.com/NNTin/pi-forge/releases/tag/v1"
            ),
            "assets": list(self.assets.values()),
        }

    def asset(self, name, data, url=None):
        return {
            "name": name,
            "state": "uploaded",
            "size": len(data),
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "browser_download_url": url or f"https://example.com/{name}",
        }

    def add_image(self, manifest_name, filename, init_format, **metadata):
        data = filename.encode()
        url = (
            f"https://github.com/NNTin/pi-forge/"
            f"releases/download/v1/{filename}"
        )

        self.assets[filename] = self.asset(filename, data, url)

        self.entries[manifest_name].append({
            "url": url,
            "init_format": init_format,
            "image_download_size": len(data),
            "extract_size": 1024,
            "extract_sha256": "a" * 64,
            **metadata,
        })

    def use_release_with_pi5_images(self):
        # Releases up to v0.2.1 look like this: images shared between
        # Pi 3, 4 and 5, and NixOS images built for Pi 5 alone.
        self.devices = [
            {"name": f"Raspberry Pi {model}", "tags": [f"pi{model}-64bit"]}
            for model in (3, 4, 5)
        ]

        self.entries["pi-forge.rpi-imager-manifest"][0]["devices"] = [
            "pi3-64bit", "pi4-64bit", "pi5-64bit"
        ]

        self.add_image(
            "pi-forge-nixos.rpi-imager-manifest",
            "pi-forge-nixos-base-rpi5.img.xz",
            "cloudinit",
            name="pi-forge NixOS Base (Raspberry Pi 5)",
            devices=["pi5-64bit"],
        )

        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

    def write_fixture(self):
        self.manifest_paths = {}

        for manifest_name, entries in self.entries.items():
            manifest = json.dumps({
                "imager": {"devices": self.devices},
                "os_list": entries
            }).encode()

            path = self.root / manifest_name
            path.write_bytes(manifest)

            self.manifest_paths[manifest_name] = path

            self.assets[manifest_name] = self.asset(
                manifest_name, manifest
            )

        checksum_names = (
            *(
                name for name in self.assets
                if name.endswith(build.IMAGE_SUFFIX)
            ),
            *build.MANIFESTS,
        )

        sums = "".join(
            (
                f"{self.assets[name]['digest'].removeprefix('sha256:')}"
                f"  {name}\n"
            )
            for name in checksum_names
        ).encode()

        self.sums_path = self.root / build.CHECKSUMS
        self.sums_path.write_bytes(sums)

        self.assets[build.CHECKSUMS] = self.asset(
            build.CHECKSUMS, sums
        )

    def test_selects_newest_published_including_prereleases(self):
        older = dict(
            self.release,
            id=2,
            published_at="2025-01-01T00:00:00Z",
            prerelease=False,
        )

        draft = dict(
            self.release,
            id=3,
            published_at="2027-01-01T00:00:00Z",
            draft=True,
        )

        nixos = dict(
            self.release,
            id=4,
            tag_name="nixos-test-123",
            published_at="2027-01-01T00:00:00Z",
        )

        self.assertEqual(
            build.select_release([
                [older],
                [draft, nixos, self.release],
            ]),
            self.release,
        )

        with self.assertRaisesRegex(
            ValueError, "No published release"
        ):
            build.select_release([[draft]])

    def test_build_uses_verified_release_and_stable_manifest_paths(self):
        output = self.root / "public"

        build.build_site(
            self.release,
            self.manifest_paths,
            self.sums_path,
            output,
        )

        page = (output / "index.html").read_text()

        self.assertIn("Prerelease", page)
        self.assertIn(self.release["html_url"], page)

        # Every discovered image must appear on the website.
        for name in self.IMAGE_NAMES:
            url = self.assets[name]["browser_download_url"]
            self.assertIn(url, page)

        # The combined manifest must be published.
        destination = output / "imager" / build.MANIFEST

        self.assertTrue(destination.is_file())

        combined = json.loads(destination.read_text(encoding="utf-8"))

        # All source manifest entries must be present.
        expected_entries = [
            entry
            for entries in self.entries.values()
            for entry in entries
        ]

        self.assertEqual(
            len(combined["os_list"]),
            len(expected_entries),
        )

        expected_urls = {
            entry["url"] for entry in expected_entries
        }

        actual_urls = {
            entry["url"] for entry in combined["os_list"]
        }

        self.assertEqual(actual_urls, expected_urls)

        # Only the combined manifest and its alias are published.
        self.assertEqual(
            {path.name for path in (output / "imager").iterdir()},
            {
                "pi-forge-combined.rpi-imager-manifest",
                "pi-forge.rpi-imager-manifest",
            },
        )

        self.assertTrue((output / "style.css").is_file())

    def test_publishes_the_same_combined_manifest_under_both_names(self):
        output = self.root / "public"

        build.build_site(
            self.release,
            self.manifest_paths,
            self.sums_path,
            output,
        )

        combined = output / "imager" / "pi-forge-combined.rpi-imager-manifest"
        alias = output / "imager" / "pi-forge.rpi-imager-manifest"

        self.assertTrue(combined.is_file())
        self.assertTrue(alias.is_file())
        self.assertEqual(alias.read_bytes(), combined.read_bytes())

    def test_documented_imager_urls_are_published(self):
        output = self.root / "public"

        build.build_site(
            self.release,
            self.manifest_paths,
            self.sums_path,
            output,
        )

        base = "https://nntin.xyz/pi-forge/"

        for document in (
            build.SITE_DIR.parent / "README.md",
            build.SITE_DIR / "index.html",
        ):
            urls = re.findall(
                re.escape(base) + r"imager/[^\s\"'`<>()]*",
                document.read_text(encoding="utf-8"),
            )

            self.assertTrue(urls, f"No Imager URL in {document.name}")

            for url in urls:
                path = url.rstrip(".,;:").removeprefix(base)

                with self.subTest(document=document.name, url=url):
                    self.assertTrue((output / path).is_file())

    def test_publishes_nothing_for_pi5(self):
        self.use_release_with_pi5_images()
        output = self.root / "public"

        build.build_site(
            self.release,
            self.manifest_paths,
            self.sums_path,
            output,
        )

        for path in output.rglob("*"):
            if path.is_file():
                with self.subTest(file=path.name):
                    self.assertNotRegex(
                        path.read_text(encoding="utf-8"),
                        r"(?i)pi[ -]?5",
                    )

        combined = json.loads(
            (output / "imager" / build.MANIFEST).read_text(encoding="utf-8")
        )

        self.assertEqual(
            [device["tags"] for device in combined["imager"]["devices"]],
            [["pi3-64bit"], ["pi4-64bit"]],
        )
        self.assertEqual(
            combined["os_list"][0]["devices"],
            ["pi3-64bit", "pi4-64bit"],
        )

        # Every other image keeps its entry and its download card.
        page = (output / "index.html").read_text(encoding="utf-8")
        urls = [
            self.assets[name]["browser_download_url"]
            for name in self.IMAGE_NAMES
        ]

        self.assertEqual(
            [entry["url"] for entry in combined["os_list"]], urls
        )

        for url in urls:
            self.assertIn(url, page)

    def test_rejects_tampered_checksum_of_unpublished_pi5_image(self):
        self.use_release_with_pi5_images()
        name = "pi-forge-nixos-base-rpi5.img.xz"
        self.assets[name]["digest"] = "sha256:" + "0" * 64

        with self.assertRaisesRegex(
            ValueError, f"Checksum mismatch: {name}"
        ):
            build.build_site(
                self.release,
                self.manifest_paths,
                self.sums_path,
                self.root / "public",
            )

        self.assertFalse((self.root / "public").exists())

    def test_accepts_images_distributed_across_multiple_manifests(self):
        images, _ = build.verify_release(
            self.release,
            self.manifest_paths,
            self.sums_path,
        )

        self.assertEqual(set(images), set(self.IMAGE_NAMES))
        self.assertEqual(len(images), 5)

    def test_rejects_image_not_covered_by_any_manifest(self):
        manifest_name = "pi-forge-nixos.rpi-imager-manifest"
        self.entries[manifest_name].pop()

        # Rebuild manifests and checksums.
        self.write_fixture()

        # Update release assets with the regenerated digests.
        self.release["assets"] = list(self.assets.values())

        with self.assertRaisesRegex(
            ValueError, "Images missing from manifests"
        ):
            build.verify_release(
                self.release,
                self.manifest_paths,
                self.sums_path,
            )

    def test_rejects_tampered_manifest_before_writing_site(self):
        manifest_name = "pi-forge.rpi-imager-manifest"
        self.manifest_paths[manifest_name].write_text("{}")

        with self.assertRaisesRegex(
            ValueError, "digest mismatch"
        ):
            build.build_site(
                self.release,
                self.manifest_paths,
                self.sums_path,
                self.root / "public",
            )

        self.assertFalse((self.root / "public").exists())

    def test_rejects_missing_image_or_mismatched_metadata(self):
        image_name = self.IMAGE_NAMES[0]

        # Remove an image that is still referenced by its manifest.
        self.release["assets"].remove(self.assets[image_name])

        with self.assertRaisesRegex(
            ValueError, "invalid or duplicated"
        ):
            build.verify_release(
                self.release,
                self.manifest_paths,
                self.sums_path,
            )

        # Restore the image.
        self.release["assets"].append(self.assets[image_name])

        # Change the advertised image size.
        self.assets[image_name]["size"] += 1

        with self.assertRaisesRegex(
            ValueError, "Invalid manifest metadata"
        ):
            build.verify_release(
                self.release,
                self.manifest_paths,
                self.sums_path,
            )


if __name__ == "__main__":
    unittest.main()
