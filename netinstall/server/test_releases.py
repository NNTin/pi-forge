"""releases: channel resolution against a fake GitHub."""
import hashlib
import json
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shared"))

import fake_services  # noqa: E402
import netinstall_devices  # noqa: E402
from releases import (  # noqa: E402
    COMMIT_RETRY, PER_PAGE, PI4_TAG, GitHub, ReleaseError, Releases, list_releases, parse_sums, select_latest,
)

NIXOS = "pi-forge-nixos-ao-rpi4.img.xz"
RASPIOS = "pi-forge-ao.img.xz"


NIXOS_MANIFEST = "pi-forge-nixos.rpi-imager-manifest"


def images(tag):
    return {name: f"{tag}:{name}".encode() * 100 for name in (NIXOS, RASPIOS)}


def edit_manifest(release, manifest, change):
    """Change the release's manifest with change(its JSON), and its SHA256SUMS to match."""
    value = json.loads(release.assets[manifest])
    change(value)
    release.assets[manifest] = json.dumps(value).encode()
    release.assets["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in release.assets.items()
        if name != "SHA256SUMS").encode()


class ReleasesTest(unittest.TestCase):
    def setUp(self):
        self.fakes = fake_services.Fakes()
        self.fakes.releases = [
            fake_services.pi_forge_release("v0.3.0", images("v0.3.0"), "2026-12-22T10:39:01Z", id=3),
            fake_services.pi_forge_release("v0.3.1", images("v0.3.1"), "2026-12-29T13:34:59Z", id=4),
            # The nightly is newer, but no v* release.
            fake_services.pi_forge_release("nightly", images("nightly"), "2026-12-30T03:00:00Z", id=5),
        ]
        server = fake_services.start(self.fakes)
        self.addCleanup(fake_services.stop, server)
        self.now = 0
        self.logs = []
        self.releases = Releases(GitHub(self.fakes.base_url, "NNTin/pi-forge"), ttl=300, clock=lambda: self.now,
                                 log=lambda event, **fields: self.logs.append({"event": event, **fields}))

    def image(self, channel, name=NIXOS, init_format="cloudinit"):
        return self.releases.image(channel, name, init_format)

    def test_a_tag(self):
        image = self.image("v0.3.0")
        data = images("v0.3.0")[NIXOS]
        self.assertEqual((image.tag, image.name, image.size), ("v0.3.0", NIXOS, len(data)))
        self.assertEqual(image.sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual((image.extract_sha256, image.extract_size), fake_services.extract_of(data))
        self.assertEqual(image.url, f"{self.fakes.base_url}/download/v0.3.0/{NIXOS}")

    def test_latest_is_the_newest_published_v_release(self):
        self.assertEqual(self.image("latest").tag, "v0.3.1")
        # A draft is not published.
        draft = fake_services.pi_forge_release("v0.4.0", images("v0.4.0"), "2026-12-31T00:00:00Z", id=6)
        draft.draft = True
        self.fakes.releases.append(draft)
        self.now += 301
        self.assertEqual(self.image("latest").tag, "v0.3.1")

    def test_nightly(self):
        self.assertEqual(self.image("nightly").tag, "nightly")

    def test_each_family_has_its_manifest(self):
        image = self.image("v0.3.1", RASPIOS, "cloudinit-rpi")
        self.assertEqual(image.extract_size, fake_services.extract_of(images("v0.3.1")[RASPIOS])[1])
        with self.assertRaises(ReleaseError) as error:
            self.image("v0.3.1", RASPIOS, "cloudinit")
        self.assertIn("init_format", str(error.exception))

    def test_a_channel_is_kept_for_the_ttl(self):
        self.image("latest")
        self.image("latest", RASPIOS, "cloudinit-rpi")
        self.assertEqual(self.fakes.api_requests, ["/releases", "/commits/v0.3.1"])
        self.now += 301
        self.image("latest")
        self.assertEqual(len(self.fakes.api_requests), 4)

    def test_the_commit_of_a_release(self):
        # A tag's commit is the one it points to; GitHub's target_commitish
        # of a tag is only the branch.
        self.assertEqual(self.image("v0.3.1").commit, fake_services.commit_of("v0.3.1"))
        self.assertIn("/commits/v0.3.1", self.fakes.api_requests)
        # images.yml targets nightly at its commit: no second request.
        self.fakes.api_requests.clear()
        self.assertEqual(self.image("nightly").commit, fake_services.commit_of("nightly"))
        self.assertEqual(self.fakes.api_requests, ["/releases/tags/nightly"])

    def test_an_unknown_commit_stops_no_install(self):
        self.fakes.releases[0].commit = ""
        image = self.image("v0.3.0")
        self.assertEqual((image.tag, image.commit), ("v0.3.0", ""))
        # GitHub told: no commit. That is kept for the TTL like the release.
        self.image("v0.3.0")
        self.assertEqual(self.fakes.api_requests.count("/commits/v0.3.0"), 1)

    def test_a_failed_commit_lookup_is_tried_again(self):
        self.fakes.commit_failures = 2
        release = self.releases.release("v0.3.1")
        self.assertEqual((release.tag, release.commit), ("v0.3.1", ""))
        # Not again within COMMIT_RETRY seconds.
        self.now += COMMIT_RETRY - 1
        self.assertEqual(self.image("v0.3.1").commit, "")
        self.assertEqual(self.fakes.api_requests.count("/commits/v0.3.1"), 1)
        # Then once per COMMIT_RETRY: fails again, then is found, within the
        # release's TTL; the release itself is not read again.
        self.now += 1
        self.assertEqual(self.image("v0.3.1").commit, "")
        self.assertEqual(self.image("v0.3.1").commit, "")
        self.now += COMMIT_RETRY
        commit = fake_services.commit_of("v0.3.1")
        self.assertEqual(self.image("v0.3.1").commit, commit)
        # Kept from then on.
        self.now += COMMIT_RETRY
        self.assertEqual(self.releases.release("v0.3.1").commit, commit)
        self.assertEqual(self.image("v0.3.1", RASPIOS, "cloudinit-rpi").commit, commit)
        self.assertEqual(self.fakes.api_requests, ["/releases/tags/v0.3.1"] + ["/commits/v0.3.1"] * 3)

    def test_a_hanging_commit_lookup_holds_up_no_other_request(self):
        self.fakes.commit_failures = 1
        self.releases.release("v0.3.1")
        self.now += COMMIT_RETRY
        github = self.releases.github
        asked, answer = threading.Event(), threading.Event()
        api_json = github.api_json

        def hanging(path, **options):
            if path.startswith("/commits/"):
                asked.set()
                answer.wait(10)
            return api_json(path, **options)

        github.api_json = hanging
        retry = threading.Thread(target=self.releases.release, args=("v0.3.1",))
        retry.start()
        self.addCleanup(retry.join)
        self.addCleanup(answer.set)
        self.assertTrue(asked.wait(10))
        # While GitHub hangs: the same channel without the commit, and
        # another channel, at once.
        done = threading.Event()

        def others():
            self.assertEqual(self.releases.release("v0.3.1").commit, "")
            self.assertEqual(self.releases.release("nightly").commit, fake_services.commit_of("nightly"))
            done.set()

        threading.Thread(target=others, daemon=True).start()
        self.assertTrue(done.wait(5), "a request waited for the commit lookup")
        answer.set()
        retry.join(10)
        self.assertEqual(self.releases.release("v0.3.1").commit, fake_services.commit_of("v0.3.1"))

    def test_a_new_nightly_is_seen_after_the_ttl(self):
        first = self.image("nightly")
        self.fakes.releases[2] = fake_services.pi_forge_release("nightly", images("nightly-2"), "2026-12-31T03:00:00Z", id=7)
        self.assertEqual(self.image("nightly"), first)
        self.now += 301
        self.assertNotEqual(self.image("nightly").sha256, first.sha256)

    def test_missing_releases_and_images(self):
        for channel, name, message in (
            ("v9.9.9", NIXOS, "there is no release v9.9.9"),
            ("v0.3.1", "pi-forge-nixos-emeet-rpi4.img.xz", "release v0.3.1 has no pi-forge-nixos-emeet-rpi4.img.xz"),
        ):
            with self.subTest(channel=channel), self.assertRaises(ReleaseError) as error:
                self.image(channel, name)
            self.assertEqual(str(error.exception), message)
            self.assertFalse(error.exception.transient)
        self.fakes.releases = []
        with self.assertRaises(ReleaseError) as error:
            self.image("latest")
        self.assertIn("no published v* release", str(error.exception))

    def test_a_release_whose_files_disagree(self):
        release = self.fakes.releases[1]
        sums = release.assets["SHA256SUMS"].decode()
        # A manifest that is not the one SHA256SUMS lists.
        release.assets["pi-forge-nixos.rpi-imager-manifest"] += b" "
        with self.assertRaises(ReleaseError) as error:
            self.image("v0.3.1")
        self.assertIn("does not match its SHA256SUMS", str(error.exception))
        # An image that SHA256SUMS doesn't list.
        release.assets = fake_services.pi_forge_release("v0.3.1", images("v0.3.1")).assets
        release.assets["SHA256SUMS"] = "".join(line + "\n" for line in release.assets["SHA256SUMS"].decode().splitlines()
                                               if not line.endswith(NIXOS)).encode()
        self.assertNotEqual(sums, release.assets["SHA256SUMS"].decode())
        self.now += 301
        with self.assertRaises(ReleaseError) as error:
            self.image("v0.3.1")
        self.assertIn("does not list", str(error.exception))

    def test_what_the_check_needs_of_the_manifest(self):
        # pi-forge#116: the entry's capabilities and release_date, and the
        # Pi 4's device capabilities, as create-imager-manifest.py declares them.
        declared = netinstall_devices.declared_capabilities()
        for name, init_format in ((NIXOS, "cloudinit"), (RASPIOS, "cloudinit-rpi")):
            with self.subTest(init_format=init_format):
                image = self.image("v0.3.1", name, init_format)
                self.assertEqual(image.os_capabilities, declared.os[init_format])
                self.assertEqual(image.device_capabilities, declared.device)
                self.assertEqual(image.release_date, "2026-12-29")
        self.assertIn("user_required", self.image("v0.3.1").os_capabilities)
        self.assertNotIn("i2c", self.image("v0.3.1").os_capabilities)
        self.assertEqual(self.logs, [])

    def test_the_pi4_tag_is_that_of_the_manifest_script(self):
        self.assertEqual(PI4_TAG, fake_services.MANIFEST.BOARDS["rpi4"][2])

    def test_an_older_manifest_has_no_capabilities(self):
        self.fakes.releases[0] = fake_services.pi_forge_release("v0.3.0", images("v0.3.0"), "2026-12-22T10:39:01Z",
                                                                id=3, legacy=True)
        image = self.image("v0.3.0")
        self.assertEqual((image.os_capabilities, image.device_capabilities, image.release_date), ((), (), ""))

    def test_a_manifest_the_server_cannot_read_is_no_image(self):
        def pi4(value):
            return next(device for device in value["imager"]["devices"] if PI4_TAG in device["tags"])

        for change, problem in (
            (lambda value: value["os_list"][0].update(capabilities="user_required"), "capabilities that are not"),
            (lambda value: value["os_list"][0].update(capabilities=[1]), "capabilities that are not"),
            (lambda value: value["os_list"][0].update(release_date=20261229), "release_date that is not"),
            (lambda value: pi4(value).update(capabilities={"i2c": True}), "capabilities that are not"),
            (lambda value: value["imager"].update(devices={}), "imager.devices that are not a list"),
            (lambda value: value["imager"]["devices"].append(dict(pi4(value))), "more than one"),
        ):
            with self.subTest(problem=problem):
                release = fake_services.pi_forge_release("v0.3.1", images("v0.3.1"), "2026-12-29T13:34:59Z", id=4)
                edit_manifest(release, NIXOS_MANIFEST, change)
                self.fakes.releases[1] = release
                self.now += 301
                with self.assertRaises(ReleaseError) as error:
                    self.image("v0.3.1")
                self.assertIn(problem, str(error.exception))
                self.assertFalse(error.exception.transient)
                # The other family's manifest is fine.
                self.assertEqual(self.image("v0.3.1", RASPIOS, "cloudinit-rpi").tag, "v0.3.1")

    def test_an_unknown_capability_is_kept_and_logged_once_per_release(self):
        release = fake_services.pi_forge_release(
            "nightly", images("nightly"), "2026-12-30T03:00:00Z", id=5,
            os_capabilities={"cloudinit": ["user_required", "Teleport "]}, device_capabilities=["i2c", "warp"])
        self.fakes.releases[2] = release
        image = self.image("nightly")
        self.assertEqual((image.os_capabilities, image.device_capabilities), (("user_required", "Teleport "),
                                                                             ("i2c", "warp")))
        self.assertEqual(self.logs, [
            {"event": "capability-unknown", "release": "nightly", "side": "os", "capability": "teleport"},
            {"event": "capability-unknown", "release": "nightly", "side": "device", "capability": "warp"},
        ])
        # Read again after the TTL: not logged again.
        self.now += 301
        self.image("nightly")
        self.assertEqual(len(self.logs), 2)

    def test_github_unreachable_is_transient(self):
        releases = Releases(GitHub("http://127.0.0.1:9", "NNTin/pi-forge", timeout=2))
        with self.assertRaises(ReleaseError) as error:
            releases.image("latest", NIXOS, "cloudinit")
        self.assertTrue(error.exception.transient)


class HelpersTest(unittest.TestCase):
    def test_select_latest(self):
        releases = [
            {"id": 1, "tag_name": "v0.1.0", "draft": False, "published_at": "2026-12-18T14:43:53Z"},
            {"id": 2, "tag_name": "nightly", "draft": False, "published_at": "2026-12-30T00:00:00Z"},
            {"id": 3, "tag_name": "v0.2.0", "draft": True, "published_at": None},
            {"id": 4, "tag_name": "v0.1.1", "draft": False, "published_at": "2026-12-18T15:32:32Z"},
        ]
        self.assertEqual(select_latest(releases)["tag_name"], "v0.1.1")
        self.assertIsNone(select_latest(releases[1:3]))

    def test_list_releases_pages_through_them(self):
        class Paged:
            def __init__(self, count):
                self.items, self.paths = [{"id": n, "tag_name": f"v0.0.{n}"} for n in range(count)], []

            def api_json(self, path):
                self.paths.append(path)
                page = int(path.rsplit("page=", 1)[1])
                return self.items[(page - 1) * PER_PAGE:page * PER_PAGE]

        github = Paged(PER_PAGE + 1)
        self.assertEqual(len(list_releases(github)), PER_PAGE + 1)
        self.assertEqual(len(github.paths), 2)

        class Broken:
            def api_json(self, path):
                return {"message": "not a list"}

        with self.assertRaises(ReleaseError) as error:
            list_releases(Broken())
        self.assertTrue(error.exception.transient)

    def test_parse_sums(self):
        digest = "a" * 64
        self.assertEqual(parse_sums(f"{digest}  x.img.xz\n{digest} *y\n\n"), {"x.img.xz": digest, "y": digest})
        with self.assertRaises(ReleaseError):
            parse_sums("not a line\n")


if __name__ == "__main__":
    unittest.main()
