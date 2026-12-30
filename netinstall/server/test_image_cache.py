"""image_cache: downloads once, checks, streams, drops, against a fake GitHub."""
from pathlib import Path
import tempfile
import threading
import time
import unittest

import fake_services
from image_cache import CacheError, ImageCache, parse_quantity
from releases import GitHub, Releases

NAME = "pi-forge-nixos-ao-rpi4.img.xz"
OTHER = "pi-forge-ao.img.xz"
DATA = bytes(range(256)) * 12289  # a bit over 3 MiB: several chunks


class ImageCacheTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "images"
        self.fakes = fake_services.Fakes()
        self.fakes.releases = [
            fake_services.pi_forge_release("v0.3.1", {NAME: DATA, OTHER: DATA[:1000]}),
            fake_services.pi_forge_release("nightly", {NAME: DATA[::-1]}, "2026-12-30T00:00:00Z", id=2),
        ]
        server = fake_services.start(self.fakes)
        self.addCleanup(fake_services.stop, server)
        github = GitHub(self.fakes.base_url, "NNTin/pi-forge")
        self.releases = Releases(github)
        self.logs = []
        self.cache = ImageCache(self.directory, 10 << 20, github.open, lambda event, **fields: self.logs.append(event))
        self.cache.wipe()

    def image(self, channel="v0.3.1", name=NAME):
        return self.releases.image(channel, name, "cloudinit" if "nixos" in name else "cloudinit-rpi")

    def read(self, image):
        stream = self.cache.reader(image.sha256, image.name)
        try:
            return b"".join(stream.chunks())
        finally:
            stream.close()

    def wait_for(self, event):
        for _ in range(500):
            if event in self.logs:
                return
            time.sleep(0.01)
        self.fail(f"no {event}")

    def test_downloads_once_and_serves_every_reader(self):
        image = self.image()
        self.cache.prepare(image)
        self.cache.prepare(image)
        self.assertEqual(self.read(image), DATA)
        self.wait_for("download-done")
        self.assertEqual(self.read(image), DATA)
        self.cache.prepare(image)
        self.assertEqual(self.fakes.downloads.count(NAME), 1)
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), [f"{image.sha256}.img.xz"])

    def test_readers_get_the_bytes_while_they_arrive_but_not_the_last(self):
        self.fakes.gate = threading.Event()
        image = self.image()
        self.cache.prepare(image)
        stream = self.cache.reader(image.sha256, image.name)
        self.addCleanup(stream.close)
        received = bytearray()
        chunks = stream.chunks()
        # Half of the image arrives while the download waits at the gate.
        while len(received) < len(DATA) // 2 - (1 << 20):
            received += next(chunks)
        self.assertNotIn("download-done", self.logs)
        self.fakes.gate.set()
        for chunk in chunks:
            received += chunk
        self.assertEqual(bytes(received), DATA)

    def test_a_download_that_does_not_match_never_reaches_a_reader_whole(self):
        self.fakes.corrupt.add(NAME)
        image = self.image()
        self.cache.prepare(image)
        stream = self.cache.reader(image.sha256, image.name)
        received = bytearray()
        with self.assertRaises(CacheError) as error:
            for chunk in stream.chunks():
                received += chunk
        stream.close()
        self.assertIn("does not match the SHA256SUMS", error.exception.text)
        self.assertLess(len(received), len(DATA))
        self.assertEqual(list(self.directory.iterdir()), [])
        # The next request downloads it again.
        self.fakes.corrupt.clear()
        self.cache.prepare(image)
        self.assertEqual(self.read(image), DATA)

    def test_unknown_images(self):
        image = self.image()
        with self.assertRaises(CacheError) as error:
            self.cache.reader(image.sha256, image.name)
        self.assertEqual(error.exception.status, 404)
        self.cache.prepare(image)
        with self.assertRaises(CacheError):
            self.cache.reader(image.sha256, OTHER)

    def test_drops_the_images_no_longer_wanted_once_nobody_reads_them(self):
        old, new = self.image(), self.image("nightly")
        self.cache.prepare(old)
        self.cache.prepare(new)
        self.read(new)
        stream = self.cache.reader(old.sha256, old.name)
        self.wait_for("download-done")
        while self.logs.count("download-done") < 2:
            time.sleep(0.01)
        self.cache.keep({new.sha256})
        # Still read.
        self.assertTrue((self.directory / f"{old.sha256}.img.xz").exists())
        self.assertEqual(b"".join(stream.chunks()), DATA)
        stream.close()
        self.cache.keep({new.sha256})
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), [f"{new.sha256}.img.xz"])
        self.assertIn("image-dropped", self.logs)
        with self.assertRaises(CacheError):
            self.cache.reader(old.sha256, old.name)

    def test_never_more_than_the_limit(self):
        small = ImageCache(self.directory, len(DATA) + 1000, self.cache.opener, lambda event, **fields: None)
        first, second = self.image(), self.image("nightly")
        small.prepare(first)
        with self.assertRaises(CacheError) as error:
            small.prepare(second)
        self.assertEqual(error.exception.status, 507)
        self.assertIn("needs", error.exception.text)
        # A small one still fits.
        small.prepare(self.image(name=OTHER))

    def test_wipe_empties_the_directory_and_keeps_it(self):
        (self.directory / "left.img.xz.part").write_bytes(b"x")
        (self.directory / "old").mkdir()
        (self.directory / "old" / "x").write_bytes(b"x")
        # As in the pod: the server may not create the directory again.
        self.directory.parent.chmod(0o555)
        self.addCleanup(self.directory.parent.chmod, 0o755)
        self.cache.wipe()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_a_download_that_fails_while_a_reader_opens_it(self):
        image = self.image()
        self.fakes.gate = threading.Event()
        self.cache.prepare(image)
        entry = self.cache.entries[image.sha256]
        results = []

        def open_reader():
            try:
                results.append(self.cache.reader(image.sha256, image.name))
            except Exception as error:  # noqa: BLE001 - what the reader raised
                results.append(error)

        # The download fails between the reader's lookup and its open: as the
        # download thread does it, the state first, then the file.
        with entry.condition:
            thread = threading.Thread(target=open_reader)
            thread.start()
            time.sleep(0.2)
            entry.state, entry.error = "failed", "the download ended early"
            Path(entry.path).unlink()
        thread.join(5)
        self.fakes.gate.set()
        self.assertIsInstance(results[0], CacheError)
        self.assertEqual(results[0].status, 404)


class QuantityTest(unittest.TestCase):
    def test_parse_quantity(self):
        self.assertEqual(parse_quantity("10Gi"), 10 << 30)
        self.assertEqual(parse_quantity("512Mi"), 512 << 20)
        self.assertEqual(parse_quantity("5G"), 5 * 10**9)
        self.assertEqual(parse_quantity("1.5Gi"), 3 << 29)
        self.assertEqual(parse_quantity("1000"), 1000)
        for text in ("", "ten", "10GB", "-1Gi"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_quantity(text)


if __name__ == "__main__":
    unittest.main()
