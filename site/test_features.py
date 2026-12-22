"""The feature table (pi-forge#28): site/features.json and how the build
checks it against the release it describes."""
import copy
import json
import re
import subprocess
import unittest
from unittest import mock

import build
import test_build

FEATURES_FILE = build.SITE_DIR.parent / build.FEATURES_PATH
COLUMNS = [
    "Pi 3 · NixOS",
    "Pi 3 · Raspberry Pi OS",
    "Pi 4 · NixOS",
    "Pi 4 · Raspberry Pi OS",
]
GROUPS = [("base", "Base"), ("ao", "AO host"), ("emeet", "EMEET camera")]


def load_features():
    return json.loads(FEATURES_FILE.read_text(encoding="utf-8"))


def without(word):
    """The images of a release that lacks those named with `word`."""
    return {
        manifest: tuple(name for name in names if word not in name)
        for manifest, names in test_build.ALL_IMAGES.items()
    }


class FeatureTableTest(unittest.TestCase):
    def setUp(self):
        self.features = load_features()
        self.use_release(test_build.ALL_IMAGES)

    def use_release(self, images):
        self.release = test_build.release_fixture(images)
        self.addCleanup(self.release.doCleanups)
        self.release.features = self.features

    def group(self, variant):
        return next(
            group for group in self.features["groups"]
            if group["variant"] == variant
        )

    def assert_rejected(self, message):
        self.release.assert_rejected(re.escape(message))

    def test_the_table_is_published_as_the_file_has_it(self):
        _, website = self.release.published(self.release.build())
        self.assertEqual(website["features"], load_features())

    def test_a_release_without_the_file_has_no_table(self):
        self.release.features = None
        _, website = self.release.published(self.release.build())
        self.assertIsNone(website["features"])

    def test_columns_are_pi_3_and_pi_4_with_each_operating_system(self):
        self.assertEqual(
            [column["label"] for column in self.features["columns"]], COLUMNS
        )
        self.assertNotRegex(FEATURES_FILE.read_text(encoding="utf-8"), r"(?i)pi[ -]?5")

    def test_groups_are_the_base_and_one_per_variant(self):
        self.assertEqual(
            [(group["variant"], group["title"]) for group in self.features["groups"]],
            GROUPS,
        )

    def test_rejects_a_missing_or_invalid_cell(self):
        cells = self.group("emeet")["features"][1]["cells"]
        name = self.group("emeet")["features"][1]["name"]
        for value in (test_build.DELETE, None, "", "x", "✔", "✓ ", "-", True, 1):
            with self.subTest(value=value):
                changed = dict(cells)
                if value is test_build.DELETE:
                    del changed["pi4-nixos"]
                else:
                    changed["pi4-nixos"] = value
                self.group("emeet")["features"][1]["cells"] = changed
                self.assert_rejected(
                    f"cell is missing or invalid: {name}, pi4-nixos"
                )

    def test_rejects_a_cell_for_an_unknown_column(self):
        self.group("base")["features"][0]["cells"]["pi5-nixos"] = "✓"
        self.assert_rejected("unknown column: SSH with a public key")

    def test_rejects_a_column_for_an_unsupported_device(self):
        self.features["columns"][0]["device"] = "pi5-64bit"
        self.assert_rejected("no supported device or no label: pi3-nixos")

    def test_rejects_missing_or_repeated_columns(self):
        columns = self.features["columns"]
        for changed in ([], [*columns, columns[0]]):
            with self.subTest(columns=len(changed)):
                self.features["columns"] = changed
                self.assert_rejected("columns are missing or repeated")

    def test_rejects_a_published_variant_without_a_group(self):
        for variant in ("ao", "emeet"):
            with self.subTest(variant=variant):
                self.features = load_features()
                self.release.features = self.features
                self.features["groups"].remove(self.group(variant))
                self.assert_rejected(
                    f"no group for a published variant: {variant}"
                )

    def test_rejects_a_group_without_features_or_a_repeated_group(self):
        self.group("ao")["features"] = []
        self.assert_rejected("no title or no features: ao")
        self.features["groups"].append(copy.deepcopy(self.group("base")))
        self.assert_rejected("repeats a group")

    def test_rejects_an_image_the_release_does_not_publish(self):
        # A release from before the Raspberry Pi OS EMEET image existed.
        self.use_release(without("pi-forge-emeet"))
        self.assert_rejected(
            "names an image the release does not publish: pi-forge-emeet.img.xz"
        )

    def test_rejects_a_misspelt_image(self):
        self.group("ao")["images"]["pi4-nixos"] = "pi-forge-nixos-ao-rpi5.img.xz"
        self.assert_rejected(
            "names an image the release does not publish: "
            "pi-forge-nixos-ao-rpi5.img.xz"
        )

    def test_rejects_a_group_for_a_variant_the_release_does_not_publish(self):
        self.use_release(without("emeet"))
        self.assert_rejected("names an image the release does not publish")

    def test_rejects_an_image_of_another_board_or_variant(self):
        images = self.group("ao")["images"]
        for wrong in (
            "pi-forge-nixos-ao-rpi3.img.xz",
            "pi-forge-nixos-emeet-rpi4.img.xz",
        ):
            with self.subTest(image=wrong):
                images["pi4-nixos"] = wrong
                self.assert_rejected(f"wrong image for ao, pi4-nixos: {wrong}")

    def test_rejects_a_published_image_the_table_leaves_out(self):
        images = self.group("ao")["images"]
        images["pi3-nixos"] = images["pi3-raspios"]
        self.assert_rejected(
            "lacks a published image: pi-forge-nixos-ao-rpi3.img.xz"
        )

    def test_rejects_a_group_without_an_image_for_each_column(self):
        del self.group("emeet")["images"]["pi3-raspios"]
        self.assert_rejected("needs one image per column: emeet")

    def test_the_base_group_names_no_images(self):
        self.group("base")["images"] = dict(self.group("ao")["images"])
        self.assert_rejected("names images in the group of every image")


class DownloadFeaturesTest(unittest.TestCase):
    """The table comes from the tag of the release that the website shows."""

    NOT_FOUND = (
        '{"message":"Not Found","documentation_url":"https://docs.github.com/'
        'rest/repos/contents#get-repository-content","status":"404"}'
    )
    NO_TAG = (
        '{"message":"No commit found for the ref refs/tags/v1.2.3",'
        '"documentation_url":"https://docs.github.com/v3/repos/contents/",'
        '"status":"404"}'
    )

    def download(self, returncode, stdout, stderr=""):
        result = subprocess.CompletedProcess([], returncode, stdout, stderr)
        with mock.patch.object(
            build.subprocess, "run", return_value=result
        ) as run:
            try:
                return build.download_features("NNTin/pi-forge", "v1.2.3")
            finally:
                self.command = run.call_args.args[0]

    def test_reads_the_file_at_the_tag(self):
        text = FEATURES_FILE.read_text(encoding="utf-8")
        self.assertEqual(self.download(0, text), load_features())
        self.assertEqual(
            self.command[-1],
            "repos/NNTin/pi-forge/contents/site/features.json"
            "?ref=refs/tags/v1.2.3",
        )

    def test_a_tag_without_the_file_has_no_table(self):
        self.assertIsNone(
            self.download(1, self.NOT_FOUND, "gh: Not Found (HTTP 404)")
        )

    def test_every_other_failure_is_an_error(self):
        for stdout, stderr in (
            (self.NO_TAG, "gh: No commit found for the ref (HTTP 404)"),
            ('{"message":"Server Error","status":"500"}', "gh: HTTP 500"),
            ("", "error connecting to api.github.com"),
        ):
            with self.subTest(stderr=stderr):
                with self.assertRaisesRegex(
                    RuntimeError, "Cannot read site/features.json at v1.2.3"
                ):
                    self.download(1, stdout, stderr)

    def test_the_build_reads_the_table_of_the_release_it_shows(self):
        releases = [
            {
                "id": number,
                "tag_name": tag,
                "draft": False,
                "prerelease": True,
                "published_at": published,
            }
            for number, (tag, published) in enumerate((
                ("v1.2.2", "2026-01-01T00:00:00Z"),
                ("v1.2.3", "2026-02-01T00:00:00Z"),
                # Newer than every release, and never shown (pi-forge#41).
                ("nightly", "2026-03-01T00:00:00Z"),
            ))
        ]
        listing = "".join(json.dumps(release) + "\n" for release in releases)

        with (
            mock.patch.object(build.subprocess, "check_output", return_value=listing),
            mock.patch.object(build.subprocess, "run"),
            mock.patch.object(build, "download_official_list"),
            mock.patch.object(build, "download_features") as download_features,
            mock.patch.object(build, "build_site") as build_site,
            mock.patch("sys.argv", ["build.py", "generated"]),
            mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "NNTin/pi-forge"}),
            mock.patch("builtins.print"),
        ):
            build.main()

        download_features.assert_called_once_with("NNTin/pi-forge", "v1.2.3")
        self.assertIs(
            build_site.call_args.args[4], download_features.return_value
        )


if __name__ == "__main__":
    unittest.main()
