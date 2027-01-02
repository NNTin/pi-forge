import hashlib
import io
import json
import lzma
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

import build

# The registry of Imager's settings and capabilities (pi-forge#109).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import imager_settings  # noqa: E402

# What writes a release's two manifests.
MANIFEST_SCRIPT = build.SITE_DIR.parent / "shared" / "create-imager-manifest.py"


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


DELETE = object()

# Every image of a current release, per source manifest.
ALL_IMAGES = {
    "pi-forge.rpi-imager-manifest": (
        "pi-forge-ao.img.xz",
        "pi-forge-emeet.img.xz",
    ),
    "pi-forge-nixos.rpi-imager-manifest": (
        "pi-forge-nixos-ao-rpi3.img.xz",
        "pi-forge-nixos-ao-rpi4.img.xz",
        "pi-forge-nixos-emeet-rpi3.img.xz",
        "pi-forge-nixos-emeet-rpi4.img.xz",
    ),
}


def release_fixture(images=None):
    """Set up the fixture of a release with `images`, by default those of
    WebsiteBuildTest, outside its tests. The caller runs its doCleanups()."""
    fixture = WebsiteBuildTest()
    if images:
        fixture.MANIFEST_IMAGES = images
        fixture.IMAGE_FORMATS = {
            name: "cloudinit" if "nixos" in name else "cloudinit-rpi"
            for names in images.values()
            for name in names
        }
    fixture.setUp()
    return fixture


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
        # The feature table at the release's tag; None before it existed.
        self.features = None
        # A release after v0.3.0; use_legacy_release() makes it v0.3.0.
        self.legacy = False
        self.assets["AO_REVISION"] = self.asset("AO_REVISION", b"0" * 40 + b"\n")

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
        # A NixOS image is for one board, a Raspberry Pi OS image for both.
        board = re.search(r"-rpi([34])\.", filename)

        self.entries[manifest_name].append({
            "name": filename.removesuffix(".img.xz"),
            "url": url,
            "init_format": init_format,
            "image_download_size": len(data),
            "extract_size": 1024,
            "extract_sha256": "a" * 64,
            "image_download_sha256": hashlib.sha256(data).hexdigest(),
            "devices": (
                [f"pi{board[1]}-64bit"] if board else ["pi3-64bit", "pi4-64bit"]
            ),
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
            self.features,
            output,
        )

        return output

    def published(self, output):
        combined = json.loads(
            (output / "public" / "imager" / build.MANIFEST)
            .read_text(encoding="utf-8")
        )
        website = json.loads(
            (output / "release.json").read_text(encoding="utf-8")
        )

        return combined, website

    def image_urls(self, website, group=None):
        # The pi-forge images; Raspberry Pi OS Lite comes from upstream.
        return [
            image["url"] for image in website["images"]
            if image["id"] != "raspios-lite"
            and group in (None, image["group"])
        ]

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

        if self.legacy:
            # v0.3.0: images and manifests only, NixOS images as ./name.
            checksum_names = (
                *(
                    name for name in self.assets
                    if name.endswith(build.IMAGE_SUFFIX)
                ),
                *build.MANIFESTS,
            )
        else:
            checksum_names = [
                name for name in self.assets if name != build.CHECKSUMS
            ]

        def listed_name(name):
            if self.legacy and name.startswith("pi-forge-nixos-"):
                return "./" + name
            return name

        self.write_sums("".join(
            (
                f"{self.assets[name]['digest'].removeprefix('sha256:')}"
                f"  {listed_name(name)}\n"
            )
            for name in checksum_names
        ))

    def write_sums(self, text):
        sums = text.encode()
        self.sums_path = self.root / build.CHECKSUMS
        self.sums_path.write_bytes(sums)

        self.assets[build.CHECKSUMS] = self.asset(
            build.CHECKSUMS, sums
        )

        if hasattr(self, "release"):
            self.release["assets"] = list(self.assets.values())

    def sums_text(self):
        return self.sums_path.read_text(encoding="utf-8")

    def use_legacy_release(self):
        # v0.3.0, published before pi-forge#26.
        self.legacy = True
        self.release["tag_name"] = "v0.3.0"
        for entries in self.entries.values():
            for entry in entries:
                del entry["image_download_sha256"]
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

    def edit_entry(self, manifest_name, index, **changes):
        entry = self.entries[manifest_name][index]
        for key, value in changes.items():
            if value is DELETE:
                entry.pop(key, None)
            else:
                entry[key] = value
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

    def assert_rejected(self, message):
        with self.assertRaisesRegex(ValueError, message):
            self.build()
        self.assertFalse((self.root / "public").exists())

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

    def test_a_newer_nightly_prerelease_is_never_selected(self):
        # The rolling nightly (pi-forge#41) is a published prerelease, newer
        # than every v* release and replaced every day.
        nightly = dict(
            self.release,
            id=5,
            tag_name="nightly",
            name="pi-forge nightly",
            prerelease=True,
            published_at="2027-06-01T00:00:00Z",
        )
        self.assertEqual(build.select_release([[nightly, self.release]]), self.release)
        self.assertEqual(build.select_release([[self.release], [nightly]]), self.release)
        with self.assertRaisesRegex(ValueError, "No published release"):
            build.select_release([[nightly]])

    def test_build_uses_verified_release_and_stable_manifest_paths(self):
        output = self.build()

        combined, website = self.published(output)

        self.assertEqual(website["version"], "v1")
        self.assertIs(website["prerelease"], True)
        self.assertEqual(website["release_url"], self.release["html_url"])
        self.assertEqual(
            website["checksums_url"], self.url(build.CHECKSUMS)
        )

        # Every image we still offer must be listed for the website, and the
        # official one with the plain OS.
        self.assertEqual(
            website["images"],
            [
                *(
                    {"id": name, "group": group, "url": self.url(name)}
                    for name, group in zip(
                        self.PUBLISHED_IMAGES, ("ao", "emeet", "emeet")
                    )
                ),
                {
                    "id": "raspios-lite",
                    "group": "plain",
                    "url": official_entry()["url"],
                },
            ],
        )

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
            {path.name for path in (output / "public" / "imager").iterdir()},
            {
                "pi-forge-combined.rpi-imager-manifest",
                "pi-forge.rpi-imager-manifest",
            },
        )

    def test_offers_passwordless_sudo_for_pi_forge_entries_only(self):
        # Releases before the capability was added have none; a later one
        # may declare it already, next to other capabilities.
        nixos = self.entries["pi-forge-nixos.rpi-imager-manifest"]
        nixos[1]["capabilities"] = ["rpi_connect"]
        nixos[3]["capabilities"] = ["passwordless_sudo"]
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        combined, _ = self.published(self.build())

        self.assertEqual(
            [entry.get("capabilities") for entry in combined["os_list"]],
            [
                ["passwordless_sudo"],
                ["rpi_connect", "passwordless_sudo"],
                ["passwordless_sudo"],
                # Raspberry Pi's own entry is published as it is.
                official_entry()["capabilities"],
            ],
        )

    def use_the_manifest_script(self):
        """Make the fixture a current release whose manifests are those
        shared/create-imager-manifest.py writes for every image."""
        directory = self.root / "images"
        directory.mkdir()
        for name in [name for name in self.assets if name.endswith(build.IMAGE_SUFFIX)]:
            del self.assets[name]
        for names in ALL_IMAGES.values():
            for name in names:
                data = lzma.compress(name.encode())
                (directory / name).write_bytes(data)
                self.assets[name] = self.asset(
                    name, data, f"https://github.com/NNTin/pi-forge/releases/download/v1/{name}"
                )
        devices = []
        self.entries = {}
        for manifest_name, option in (
            ("pi-forge.rpi-imager-manifest", []),
            ("pi-forge-nixos.rpi-imager-manifest", ["--nixos"]),
        ):
            subprocess.run(
                [sys.executable, str(MANIFEST_SCRIPT), *option, str(directory), "NNTin/pi-forge", "v1"],
                check=True,
            )
            manifest = json.loads((directory / manifest_name).read_text(encoding="utf-8"))
            self.entries[manifest_name] = manifest["os_list"]
            devices.append(manifest["imager"]["devices"])
        # write_fixture gives both manifests the same devices: so does the script.
        self.assertEqual(devices[0], devices[1])
        self.devices = devices[0]
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

    def test_a_current_release_declares_the_capabilities_per_family_and_board(self):
        # pi-forge#114: the manifests as the release writes them, combined.
        self.use_the_manifest_script()
        combined, _ = self.published(self.build())

        self.assertEqual(combined["imager"]["devices"], [
            {"name": "Raspberry Pi 3 Model B", "description": "Model B v1.2", "tags": ["pi3-64bit"],
             "capabilities": ["i2c", "spi", "onewire", "serial"]},
            {"name": "Raspberry Pi 4", "description": "Model B", "tags": ["pi4-64bit"],
             "capabilities": ["i2c", "spi", "onewire", "serial", "usb_otg"]},
        ])
        raspberry_pi_os = ["passwordless_sudo", "user_required", "i2c", "spi", "onewire", "serial", "usb_otg"]
        nixos = ["passwordless_sudo", "user_required"]
        self.assertEqual(
            [(entry["name"], entry["capabilities"]) for entry in combined["os_list"]],
            [
                ("pi-forge AO v1", raspberry_pi_os),
                ("pi-forge EMEET v1", raspberry_pi_os),
                *[(f"pi-forge NixOS {variant} ({board}) v1", nixos)
                  for variant in ("AO", "EMEET") for board in ("Raspberry Pi 3 Model B", "Raspberry Pi 4")],
                # Raspberry Pi's own entry is published as Raspberry Pi wrote it.
                (build.OFFICIAL_ENTRY, official_entry()["capabilities"]),
            ],
        )
        self.assertEqual(combined["os_list"][-1], {**official_entry(), "devices": ["pi4-64bit", "pi3-64bit"]})

    def test_an_older_release_gets_passwordless_sudo_and_nothing_else(self):
        # A release before pi-forge#114: its images don't honour the new
        # settings, so the site declares nothing for them but
        # passwordless_sudo, and its boards stay without capabilities.
        self.devices = [
            {"name": "Raspberry Pi 3 Model B", "description": "Model B v1.2", "tags": ["pi3-64bit"]},
            {"name": "Raspberry Pi 4", "description": "Model B", "tags": ["pi4-64bit"]},
        ]
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())
        combined, _ = self.published(self.build())

        self.assertEqual(combined["imager"]["devices"], self.devices)
        pi_forge = combined["os_list"][:-1]
        self.assertEqual([entry["capabilities"] for entry in pi_forge], [["passwordless_sudo"]] * len(pi_forge))
        devices = combined["imager"]["devices"]
        for entry in pi_forge:
            for device in devices:
                if device["tags"][0] not in entry["devices"]:
                    continue
                with self.subTest(entry=entry["name"], device=device["name"]):
                    offered = {o.setting.name for o in imager_settings.offer_for_entry(entry, device).offered()}
                    self.assertFalse(offered & {"user_required", "i2c", "spi", "onewire", "serial", "usb_gadget"})
        self.assertEqual(combined["os_list"][-1]["capabilities"], official_entry()["capabilities"])

    def test_a_board_that_differs_between_the_manifests_is_refused(self):
        self.use_the_manifest_script()
        manifest_name = "pi-forge-nixos.rpi-imager-manifest"
        manifest = json.loads(self.manifest_paths[manifest_name].read_text(encoding="utf-8"))
        manifest["imager"]["devices"][1]["capabilities"] = ["i2c"]
        data = json.dumps(manifest).encode()
        self.manifest_paths[manifest_name].write_bytes(data)
        self.assets[manifest_name] = self.asset(manifest_name, data)
        self.write_sums("".join(
            f"{asset['digest'].removeprefix('sha256:')}  {name}\n"
            for name, asset in self.assets.items() if name != build.CHECKSUMS
        ))
        self.release["assets"] = list(self.assets.values())
        with self.assertRaisesRegex(ValueError, f"Conflicting Imager devices for pi4-64bit: {manifest_name}"):
            self.build()
        self.assertFalse((self.root / "public").exists())

    def test_the_combined_manifest_declares_only_supported_or_excluded_capabilities(self):
        # The manifests as shared/create-imager-manifest.py writes them.
        self.use_the_manifest_script()
        combined, _ = self.published(self.build())

        devices = combined["imager"]["devices"]
        seen = {}
        for entry in combined["os_list"]:
            boards = [device for device in devices if set(device["tags"]) & set(entry["devices"])]
            self.assertTrue(boards, entry["name"])
            for device in boards:
                with self.subTest(entry=entry["name"], device=device["name"]):
                    offer = imager_settings.offer_for_entry(entry, device)
                    self.assertEqual(offer.unknown_capabilities(), ())
                    for capability in offer.capabilities:
                        self.assertIn(capability.state, (imager_settings.SUPPORTED, imager_settings.EXCLUDED))
                        seen.setdefault((capability.name, capability.state), set()).add(entry["name"])
        # pi-forge's entries declare only what pi-forge supports; the one
        # exclusion is in Raspberry Pi's entry.
        self.assertEqual({key for key in seen if key[1] != imager_settings.SUPPORTED},
                         {("rpi_connect", imager_settings.EXCLUDED)})
        self.assertEqual(seen[("rpi_connect", imager_settings.EXCLUDED)], {build.OFFICIAL_ENTRY})
        self.assertEqual({name for name, _ in seen} - {"rpi_connect"},
                         {"passwordless_sudo", "user_required", "i2c", "spi", "onewire", "serial", "usb_otg"})

        # Raspberry Pi's own Lite entry declares rpi_connect, which pi-forge
        # excludes. It is published as Raspberry Pi wrote it and installed by
        # Imager from Raspberry Pi; the control page installs only pi-forge's
        # release images, never this entry.
        lite = combined["os_list"][-1]
        self.assertEqual(lite["name"], build.OFFICIAL_ENTRY)
        self.assertEqual(lite["capabilities"], ["rpi_connect"])
        self.assertTrue(lite["url"].startswith(f"https://{build.OFFICIAL_HOST}/"))
        offer = imager_settings.offer_for_entry(lite)
        self.assertEqual([(c.name, c.state) for c in offer.capabilities], [("rpi_connect", imager_settings.EXCLUDED)])
        self.assertEqual(offer.setting("rpi_connect").state, imager_settings.EXCLUDED)

    def test_publishes_the_same_combined_manifest_under_both_names(self):
        output = self.build()

        imager = output / "public" / "imager"
        combined = imager / "pi-forge-combined.rpi-imager-manifest"
        alias = imager / "pi-forge.rpi-imager-manifest"

        self.assertTrue(combined.is_file())
        self.assertTrue(alias.is_file())
        self.assertEqual(alias.read_bytes(), combined.read_bytes())

    def test_documented_imager_urls_are_published(self):
        output = self.build()

        base = "https://nntin.xyz/pi-forge/"

        for document in (
            build.SITE_DIR.parent / "README.md",
            build.SITE_DIR / "src" / "pages" / "index.mdx",
            build.SITE_DIR / "src" / "pages" / "guide.mdx",
        ):
            urls = re.findall(
                re.escape(base) + r"imager/[^\s\"'`<>()]*",
                document.read_text(encoding="utf-8"),
            )

            self.assertTrue(urls, f"No Imager URL in {document.name}")

            for url in urls:
                path = url.rstrip(".,;:").removeprefix(base)

                with self.subTest(document=document.name, url=url):
                    self.assertTrue((output / "public" / path).is_file())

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

        combined, website = self.published(output)

        self.assertEqual(
            [device["tags"] for device in combined["imager"]["devices"]],
            [["pi3-64bit"], ["pi4-64bit"]],
        )
        self.assertEqual(
            combined["os_list"][0]["devices"],
            ["pi3-64bit", "pi4-64bit"],
        )

        # Every other image keeps its entry and its download link.
        urls = [self.url(name) for name in self.PUBLISHED_IMAGES]

        self.assertEqual(
            [entry["url"] for entry in combined["os_list"][:-1]], urls
        )

        self.assertEqual(self.image_urls(website), urls)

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
        combined, website = self.published(output)

        urls = [entry["url"] for entry in combined["os_list"]]
        for name in self.UNMODIFIED_IMAGES:
            with self.subTest(name=name):
                self.assertNotIn(self.url(name), urls)
                self.assertNotIn(name, json.dumps(website))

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

        combined, website = self.published(self.build())

        self.assertEqual(
            [entry["url"] for entry in combined["os_list"]],
            [
                *(self.url(name) for name in self.PUBLISHED_IMAGES),
                official_entry()["url"],
            ],
        )
        self.assertEqual(
            self.image_urls(website),
            [self.url(name) for name in self.PUBLISHED_IMAGES],
        )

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

    def test_lists_the_emeet_image_with_the_camera(self):
        self.add_image(
            "pi-forge.rpi-imager-manifest",
            "pi-forge-emeet.img.xz",
            "cloudinit-rpi",
        )
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        combined, website = self.published(self.build())

        url = self.url("pi-forge-emeet.img.xz")
        self.assertIn(url, [entry["url"] for entry in combined["os_list"]])
        self.assertIn(url, self.image_urls(website, "emeet"))

    def test_lists_no_emeet_raspberry_pi_os_image_without_one(self):
        # Releases from before the image existed.
        combined, website = self.published(self.build())

        self.assertNotIn("pi-forge-emeet.img.xz", json.dumps(combined))
        self.assertNotIn("pi-forge-emeet.img.xz", json.dumps(website))

    def test_lists_the_nixos_ao_images_with_ao(self):
        names = [f"pi-forge-nixos-ao-{board}.img.xz" for board in ("rpi3", "rpi4")]
        for name in names:
            self.add_image("pi-forge-nixos.rpi-imager-manifest", name, "cloudinit")
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        combined, website = self.published(self.build())

        urls = [entry["url"] for entry in combined["os_list"]]
        for name in names:
            self.assertIn(self.url(name), urls)
            self.assertIn(self.url(name), self.image_urls(website, "ao"))

    def test_lists_no_nixos_ao_images_without_them(self):
        # Releases from before the images existed.
        combined, website = self.published(self.build())

        self.assertNotIn("nixos-ao", json.dumps(combined))
        self.assertNotIn("nixos-ao", json.dumps(website))

    def test_rejects_an_image_without_a_website_group_before_writing_site(self):
        self.add_image(
            "pi-forge.rpi-imager-manifest",
            "pi-forge-other.img.xz",
            "cloudinit-rpi",
        )
        self.write_fixture()
        self.release["assets"] = list(self.assets.values())

        with self.assertRaisesRegex(
            ValueError, "No website group for image: pi-forge-other"
        ):
            self.build()

        self.assertFalse((self.root / "public").exists())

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
        sums = self.sums_text()

        with self.assertRaisesRegex(
            ValueError, f"SHA256SUMS lists no release asset: {image_name}"
        ):
            build.verify_release(
                self.release,
                self.manifest_paths,
                self.sums_path,
            )

        # Without its SHA256SUMS line, the manifest entry is what is wrong.
        self.write_sums("".join(
            line + "\n" for line in sums.splitlines()
            if not line.endswith(f"  {image_name}")
        ))
        self.release["assets"].remove(self.assets[image_name])

        with self.assertRaisesRegex(
            ValueError, "invalid or duplicated"
        ):
            build.verify_release(
                self.release,
                self.manifest_paths,
                self.sums_path,
            )

        # Restore the image and its SHA256SUMS line.
        self.write_sums(sums)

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

    # SHA256SUMS and download hashes before and after pi-forge#26.

    NIXOS = "pi-forge-nixos.rpi-imager-manifest"

    def test_only_releases_up_to_v0_3_0_are_legacy(self):
        for tag in ("v0.3.0", "v0.2.1", "v0.1.0"):
            with self.subTest(tag=tag):
                self.assertTrue(build.is_legacy_release(tag))
        for tag in ("v0.3.1", "v0.4.0", "v0.10.0", "v1.0.0", "v1", "v0.3.0-rc1", "v00.3.0"):
            with self.subTest(tag=tag):
                self.assertFalse(build.is_legacy_release(tag))

    def test_a_current_release_lists_every_asset_with_plain_names(self):
        names = [line.split("  ")[1] for line in self.sums_text().splitlines()]
        self.assertIn("AO_REVISION", names)
        self.assertFalse([name for name in names if name.startswith("./")])
        self.build()

    def test_a_current_release_rejects_other_name_formats(self):
        original = self.sums_text()
        for old, new in (
            ("  pi-forge-nixos-emeet-rpi3", "  ./pi-forge-nixos-emeet-rpi3"),
            ("  pi-forge-ao", " *pi-forge-ao"),
            ("  pi-forge-ao", " pi-forge-ao"),
        ):
            with self.subTest(new=new):
                self.write_sums(original.replace(old, new, 1))
                self.assert_rejected("Invalid SHA256SUMS entry")

    def test_a_current_release_must_list_ao_revision(self):
        self.write_sums("".join(
            line + "\n" for line in self.sums_text().splitlines()
            if not line.endswith("  AO_REVISION")
        ))
        self.assert_rejected("Checksum mismatch: AO_REVISION")

    def test_a_current_release_checks_ao_revision_against_its_digest(self):
        self.assets["AO_REVISION"]["digest"] = "sha256:" + "1" * 64
        self.assert_rejected("Checksum mismatch: AO_REVISION")
        self.assets["AO_REVISION"]["digest"] = "md5:x"
        self.assert_rejected("no valid SHA-256 digest: AO_REVISION")

    def test_a_current_release_lists_only_release_assets(self):
        for name in ("pi-forge-missing.img.xz", build.CHECKSUMS):
            with self.subTest(name=name):
                self.write_sums(self.sums_text() + "c" * 64 + f"  {name}\n")
                self.assert_rejected(f"SHA256SUMS lists no release asset: {name}")
                self.write_fixture()

    def test_a_current_release_rejects_duplicate_lines(self):
        first = self.sums_text().splitlines()[0]
        self.write_sums(self.sums_text() + first + "\n")
        self.assert_rejected("Duplicate SHA256SUMS entry")

    def test_a_current_release_needs_each_download_hash(self):
        url = self.entries[self.NIXOS][1]["url"]
        name = url.rsplit("/", 1)[1]
        for value in (DELETE, None, "", "0" * 64, self.assets[name]["digest"]):
            with self.subTest(value=value):
                self.edit_entry(self.NIXOS, 1, image_download_sha256=value)
                self.assert_rejected(f"Invalid manifest metadata: {name}")

    def test_publishes_the_download_hashes_unchanged(self):
        combined, _ = self.published(self.build())
        for entry in combined["os_list"][:-1]:
            name = entry["url"].rsplit("/", 1)[1]
            self.assertEqual(
                "sha256:" + entry["image_download_sha256"],
                self.assets[name]["digest"],
            )

    def test_v0_3_0_builds_without_ao_revision_line_or_download_hashes(self):
        self.use_legacy_release()
        lines = self.sums_text().splitlines()
        self.assertIn("  ./pi-forge-nixos-emeet-rpi3.img.xz", "\n".join(lines))
        self.assertFalse([line for line in lines if line.endswith("AO_REVISION")])
        combined, website = self.published(self.build())
        self.assertEqual(website["version"], "v0.3.0")
        self.assertFalse(
            [entry for entry in combined["os_list"] if "image_download_sha256" in entry]
        )

    def test_v0_3_0_still_checks_images_and_manifests(self):
        self.use_legacy_release()
        name = "pi-forge-nixos-emeet-rpi4.img.xz"
        self.assets[name]["digest"] = "sha256:" + "0" * 64
        self.assert_rejected(f"Checksum mismatch: {name}")

    def test_v0_3_0_rejects_other_name_formats(self):
        self.use_legacy_release()
        original = self.sums_text()
        for old, new in (
            ("  ./pi-forge-nixos-emeet-rpi3", "  ././pi-forge-nixos-emeet-rpi3"),
            ("  ./pi-forge-nixos-emeet-rpi3", "  ../pi-forge-nixos-emeet-rpi3"),
            ("  pi-forge-ao", "  sub/pi-forge-ao"),
        ):
            with self.subTest(new=new):
                self.write_sums(original.replace(old, new, 1))
                self.assert_rejected("Invalid SHA256SUMS entry")

    def test_v0_3_0_checks_a_download_hash_when_given(self):
        self.use_legacy_release()
        url = self.entries[self.NIXOS][1]["url"]
        name = url.rsplit("/", 1)[1]
        self.edit_entry(self.NIXOS, 1, image_download_sha256="0" * 64)
        self.assert_rejected(f"Invalid manifest metadata: {name}")
        digest = self.assets[name]["digest"].removeprefix("sha256:")
        self.edit_entry(self.NIXOS, 1, image_download_sha256=digest)
        self.build()


class PublishedV030Test(unittest.TestCase):
    """The real v0.3.0 SHA256SUMS, manifests and API digests, as the release
    skill's tests keep them; the site builds from it until the next release."""

    FIXTURES = (
        Path(__file__).resolve().parent.parent
        / "skills/pi-forge-release/tests/fixtures/v0.3.0"
    )

    def setUp(self):
        self.release = json.loads(
            (self.FIXTURES / "api/release.json").read_text(encoding="utf-8")
        )
        # The fixture keeps name, size and digest of each asset.
        for asset in self.release["assets"]:
            asset["state"] = "uploaded"
            asset["browser_download_url"] = (
                "https://github.com/NNTin/pi-forge/releases/download/v0.3.0/"
                + asset["name"]
            )
        self.manifests = {
            name: self.FIXTURES / "assets" / name for name in build.MANIFESTS
        }
        self.sums = self.FIXTURES / "assets" / build.CHECKSUMS

    def test_v0_3_0_verifies(self):
        images, _ = build.verify_release(self.release, self.manifests, self.sums)
        self.assertEqual(len(images), 6)

    def test_its_format_is_rejected_for_a_later_release(self):
        self.release["tag_name"] = "v0.3.1"
        with self.assertRaisesRegex(ValueError, r"Invalid SHA256SUMS entry: \S+  \./"):
            build.verify_release(self.release, self.manifests, self.sums)


if __name__ == "__main__":
    unittest.main()
