import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import urllib.error

import build


def official_entry(**changes):
    return {
        "name": "Raspberry Pi OS Lite (64-bit)",
        "description": "A port of Debian with no desktop environment",
        "icon": "https://downloads.raspberrypi.com/icon.png",
        "url": "https://downloads.raspberrypi.com/raspios/lite-arm64.img.xz",
        "extract_size": 3000,
        "extract_sha256": "b" * 64,
        "image_download_size": 500,
        "release_date": "2026-01-01",
        "init_format": "cloudinit-rpi",
        "devices": ["pi5-64bit", "pi4-64bit", "pi3-64bit"],
        "capabilities": ["rpi_connect"],
        **changes,
    }


def official_list(*entries):
    # The official list nests the entry, next to similarly named ones.
    return {
        "imager": {"devices": []},
        "os_list": [
            {"name": "Raspberry Pi OS (64-bit)"},
            {
                "name": "Raspberry Pi OS (other)",
                "subitems": [
                    {"name": "Raspberry Pi OS Lite (32-bit)"},
                    *entries,
                ],
            },
        ],
    }


class WebsiteBuildTest(unittest.TestCase):
    IMAGE_FORMATS = {
        "pi-forge-lite.img.xz": "cloudinit-rpi",
        "pi-forge-ao.img.xz": "cloudinit-rpi",
        "pi-forge-nixos-base-rpi3.img.xz": "cloudinit",
        "pi-forge-nixos-emeet-rpi3.img.xz": "cloudinit",
        "pi-forge-nixos-base-rpi4.img.xz": "cloudinit",
        "pi-forge-nixos-emeet-rpi4.img.xz": "cloudinit",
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
            "pi-forge-nixos-emeet-rpi4.img.xz",
        ),
    }

    IMAGE_NAMES = tuple(
        name
        for names in MANIFEST_IMAGES.values()
        for name in names
    )

    # In releases up to v0.2.1; verified, but not published.
    UNMODIFIED_IMAGES = (
        "pi-forge-lite.img.xz",
        "pi-forge-nixos-base-rpi3.img.xz",
        "pi-forge-nixos-base-rpi4.img.xz",
    )

    PUBLISHED_IMAGES = (
        "pi-forge-ao.img.xz",
        "pi-forge-nixos-emeet-rpi3.img.xz",
        "pi-forge-nixos-emeet-rpi4.img.xz",
    )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

        self.assets = {}
        self.entries = {}
        self.manifest_paths = {}
        self.devices = []
        self.official_list = official_list(official_entry())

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
            "name": filename.removesuffix(".img.xz"),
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

        self.entries["pi-forge.rpi-imager-manifest"][1]["devices"] = [
            "pi3-64bit", "pi4-64bit", "pi5-64bit"
        ]

        self.add_image(
            "pi-forge-nixos.rpi-imager-manifest",
            "pi-forge-nixos-emeet-rpi5.img.xz",
            "cloudinit",
            name="pi-forge NixOS EMEET (Raspberry Pi 5)",
            devices=["pi5-64bit"],
        )

        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

    def build(self, output=None):
        output = output or self.root / "public"

        build.build_site(
            self.release,
            self.manifest_paths,
            self.sums_path,
            self.official_list,
            output,
        )

        return output

    def published(self, output):
        combined = json.loads(
            (output / "imager" / build.MANIFEST).read_text(encoding="utf-8")
        )

        return combined, (output / "index.html").read_text(encoding="utf-8")

    def url(self, name):
        return self.assets[name]["browser_download_url"]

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
        output = self.build()

        page = (output / "index.html").read_text()

        self.assertIn("Prerelease", page)
        self.assertIn(self.release["html_url"], page)

        # Every image we still offer must appear on the website.
        for name in self.PUBLISHED_IMAGES:
            self.assertIn(self.url(name), page)

        # The combined manifest must be published.
        destination = output / "imager" / build.MANIFEST

        self.assertTrue(destination.is_file())

        combined = json.loads(destination.read_text(encoding="utf-8"))

        # All offered source entries are present, then the official one.
        self.assertEqual(
            [entry["url"] for entry in combined["os_list"]],
            [
                *(self.url(name) for name in self.PUBLISHED_IMAGES),
                official_entry()["url"],
            ],
        )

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
        output = self.build()

        combined = output / "imager" / "pi-forge-combined.rpi-imager-manifest"
        alias = output / "imager" / "pi-forge.rpi-imager-manifest"

        self.assertTrue(combined.is_file())
        self.assertTrue(alias.is_file())
        self.assertEqual(alias.read_bytes(), combined.read_bytes())

    def test_documented_imager_urls_are_published(self):
        output = self.build()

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
        output = self.build()

        for path in output.rglob("*"):
            if path.is_file():
                with self.subTest(file=path.name):
                    self.assertNotRegex(
                        path.read_text(encoding="utf-8"),
                        r"(?i)pi[ -]?5",
                    )

        combined, page = self.published(output)

        self.assertEqual(
            [device["tags"] for device in combined["imager"]["devices"]],
            [["pi3-64bit"], ["pi4-64bit"]],
        )
        self.assertEqual(
            combined["os_list"][0]["devices"],
            ["pi3-64bit", "pi4-64bit"],
        )

        # Every other image keeps its entry and its download card.
        urls = [self.url(name) for name in self.PUBLISHED_IMAGES]

        self.assertEqual(
            [entry["url"] for entry in combined["os_list"][:-1]], urls
        )

        for url in urls:
            self.assertIn(url, page)

    def test_rejects_tampered_checksum_of_unpublished_image(self):
        self.use_release_with_pi5_images()

        for name in (
            "pi-forge-nixos-emeet-rpi5.img.xz",
            *self.UNMODIFIED_IMAGES,
        ):
            with self.subTest(name=name):
                digest = self.assets[name]["digest"]
                self.assets[name]["digest"] = "sha256:" + "0" * 64

                with self.assertRaisesRegex(
                    ValueError, f"Checksum mismatch: {name}"
                ):
                    self.build()

                self.assertFalse((self.root / "public").exists())
                self.assets[name]["digest"] = digest

    def test_publishes_no_unmodified_images_from_an_old_release(self):
        names = {
            "pi-forge-lite.img.xz": "pi-forge Lite",
            "pi-forge-nixos-base-rpi3.img.xz": "pi-forge NixOS Base (Raspberry Pi 3 Model B)",
            "pi-forge-nixos-base-rpi4.img.xz": "pi-forge NixOS Base (Raspberry Pi 4)",
        }
        for entries in self.entries.values():
            for entry in entries:
                filename = entry["url"].rsplit("/", 1)[1]
                entry["name"] = names.get(filename, entry["name"])
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        output = self.build()
        combined, page = self.published(output)

        urls = [entry["url"] for entry in combined["os_list"]]
        for name in self.UNMODIFIED_IMAGES:
            with self.subTest(name=name):
                self.assertNotIn(self.url(name), urls)
                self.assertNotIn(name, page)

        for path in output.rglob("*"):
            if path.is_file():
                with self.subTest(file=path.name):
                    self.assertNotRegex(
                        path.read_text(encoding="utf-8"),
                        r"(?i)pi-forge[ -](lite|nixos[ -]base)",
                    )

    def test_builds_a_release_without_unmodified_images(self):
        for name in self.UNMODIFIED_IMAGES:
            del self.assets[name]
        for entries in self.entries.values():
            entries[:] = [
                entry for entry in entries
                if entry["url"].rsplit("/", 1)[1] not in self.UNMODIFIED_IMAGES
            ]
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        combined, page = self.published(self.build())

        self.assertEqual(
            [entry["url"] for entry in combined["os_list"]],
            [
                *(self.url(name) for name in self.PUBLISHED_IMAGES),
                official_entry()["url"],
            ],
        )
        for name in self.PUBLISHED_IMAGES:
            self.assertIn(self.url(name), page)

    def test_adds_the_version_to_names_exactly_once(self):
        # AO is from a new release, EMEET for Pi 3 from an old one.
        self.entries["pi-forge.rpi-imager-manifest"][1]["name"] = "pi-forge AO v1"
        self.entries["pi-forge-nixos.rpi-imager-manifest"][1]["name"] = (
            "pi-forge NixOS EMEET (Raspberry Pi 3 Model B)"
        )
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        combined, _ = self.published(self.build())

        self.assertEqual(
            [entry["name"] for entry in combined["os_list"]],
            [
                "pi-forge AO v1",
                "pi-forge NixOS EMEET (Raspberry Pi 3 Model B) v1",
                "pi-forge-nixos-emeet-rpi4 v1",
                # The official image has no pi-forge version.
                "Raspberry Pi OS Lite (64-bit)",
            ],
        )

    def test_publishes_the_nested_official_entry_for_pi3_and_pi4_last(self):
        combined, _ = self.published(self.build())

        self.assertEqual(
            combined["os_list"][-1],
            official_entry(devices=["pi4-64bit", "pi3-64bit"]),
        )

    def test_rejects_unusable_official_entry_before_writing_site(self):
        url = official_entry()["url"]
        cases = {
            "missing entry": (None, "no entry"),
            "wrong host": (
                {"url": "https://example.com/lite.img.xz"}, "url"
            ),
            "lookalike host": (
                {"url": url.replace(".com/", ".com.example.com/")}, "url"
            ),
            "http URL": ({"url": url.replace("https:", "http:")}, "url"),
            "wrong init_format": ({"init_format": "cloudinit"}, "init_format"),
            "bad hash": ({"extract_sha256": "b" * 63}, "extract_sha256"),
            "zero size": ({"extract_size": 0}, "extract_size"),
            "negative size": (
                {"image_download_size": -1}, "image_download_size"
            ),
            "text size": ({"extract_size": "3000"}, "extract_size"),
            "no supported board": ({"devices": ["pi5-64bit"]}, "Pi 3 nor Pi 4"),
        }

        for case, (changes, message) in cases.items():
            with self.subTest(case=case):
                self.official_list = official_list(
                    *([] if changes is None else [official_entry(**changes)])
                )

                with self.assertRaisesRegex(ValueError, message):
                    self.build()

                self.assertFalse((self.root / "public").exists())

    def test_downloads_the_official_list_with_a_timeout(self):
        response = io.BytesIO(json.dumps(self.official_list).encode())

        with mock.patch.object(
            build.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            self.assertEqual(
                build.download_official_list(), self.official_list
            )

        urlopen.assert_called_once_with(build.OFFICIAL_LIST_URL, timeout=30)

        with mock.patch.object(
            build.urllib.request, "urlopen",
            side_effect=urllib.error.URLError("offline"),
        ):
            with self.assertRaises(urllib.error.URLError):
                build.download_official_list()

    def test_offers_the_emeet_image_and_how_to_reach_its_camera_page(self):
        self.add_image(
            "pi-forge.rpi-imager-manifest",
            "pi-forge-emeet.img.xz",
            "cloudinit-rpi",
        )
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        combined, page = self.published(self.build())

        url = self.url("pi-forge-emeet.img.xz")
        self.assertIn(url, [entry["url"] for entry in combined["os_list"]])
        self.assertIn(url, page)
        self.assertIn("ssh -L 8090:127.0.0.1:8090", page)

    def test_says_nothing_about_the_camera_page_without_the_emeet_image(self):
        # Releases from before the image existed.
        combined, page = self.published(self.build())

        self.assertNotIn("pi-forge-emeet.img.xz", json.dumps(combined))
        self.assertNotIn("pi-forge-emeet.img.xz", page)
        self.assertNotIn("8090", page)

    def test_offers_the_nixos_ao_images_and_names_their_reserved_user(self):
        names = [f"pi-forge-nixos-ao-{board}.img.xz" for board in ("rpi3", "rpi4")]
        for name in names:
            self.add_image("pi-forge-nixos.rpi-imager-manifest", name, "cloudinit")
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        combined, page = self.published(self.build())

        urls = [entry["url"] for entry in combined["os_list"]]
        for name in names:
            self.assertIn(self.url(name), urls)
            self.assertIn(self.url(name), page)
        self.assertIn("<code>ao</code> service account", page)

    def test_says_nothing_about_nixos_ao_without_its_images(self):
        # Releases from before the images existed.
        combined, page = self.published(self.build())

        self.assertNotIn("nixos-ao", json.dumps(combined))
        self.assertNotIn("nixos-ao", page)
        self.assertNotIn("NixOS AO", page)

    def test_accepts_images_distributed_across_multiple_manifests(self):
        images, _ = build.verify_release(
            self.release,
            self.manifest_paths,
            self.sums_path,
        )

        self.assertEqual(set(images), set(self.IMAGE_NAMES))
        self.assertEqual(len(images), 6)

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
            self.build()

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
