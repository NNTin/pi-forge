import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import build


class WebsiteBuildTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.assets = {}
        self.entries = []
        for name in build.IMAGES:
            data = name.encode()
            url = f"https://github.com/NNTin/pi-forge/releases/download/v1/{name}"
            self.assets[name] = self.asset(name, data, url)
            self.entries.append({
                "url": url,
                "init_format": "cloudinit-rpi",
                "image_download_size": len(data),
                "extract_size": 1024,
                "extract_sha256": "a" * 64,
            })
        manifest = json.dumps({"os_list": self.entries}).encode()
        self.manifest_path = self.root / build.MANIFEST
        self.manifest_path.write_bytes(manifest)
        self.assets[build.MANIFEST] = self.asset(build.MANIFEST, manifest)
        sums = "".join(
            f"{self.assets[name]['digest'].removeprefix('sha256:')}  {name}\n"
            for name in (*build.IMAGES, build.MANIFEST)
        ).encode()
        self.sums_path = self.root / "SHA256SUMS"
        self.sums_path.write_bytes(sums)
        self.assets["SHA256SUMS"] = self.asset("SHA256SUMS", sums)
        self.release = {
            "id": 1, "tag_name": "v1", "draft": False, "prerelease": True,
            "published_at": "2026-01-01T00:00:00Z",
            "html_url": "https://github.com/NNTin/pi-forge/releases/tag/v1",
            "assets": list(self.assets.values()),
        }

    def asset(self, name, data, url=None):
        return {
            "name": name, "state": "uploaded", "size": len(data),
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "browser_download_url": url or f"https://example.com/{name}",
        }

    def test_selects_newest_published_including_prereleases(self):
        older = dict(self.release, id=2, published_at="2025-01-01T00:00:00Z", prerelease=False)
        draft = dict(self.release, id=3, published_at="2027-01-01T00:00:00Z", draft=True)
        nixos = dict(self.release, id=4, tag_name="nixos-test-123", published_at="2027-01-01T00:00:00Z")
        self.assertEqual(build.select_release([[older], [draft, nixos, self.release]]), self.release)
        with self.assertRaisesRegex(ValueError, "No published release"):
            build.select_release([[draft]])

    def test_build_uses_verified_release_and_stable_manifest_path(self):
        output = self.root / "public"
        build.build_site(self.release, self.manifest_path, self.sums_path, output)
        page = (output / "index.html").read_text()
        self.assertIn("Prerelease", page)
        self.assertIn(self.release["html_url"], page)
        self.assertIn(self.entries[0]["url"], page)
        self.assertEqual((output / "imager" / build.MANIFEST).read_bytes(), self.manifest_path.read_bytes())
        self.assertTrue((output / "style.css").is_file())

    def test_rejects_tampered_manifest_before_writing_site(self):
        self.manifest_path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            build.build_site(self.release, self.manifest_path, self.sums_path, self.root / "public")
        self.assertFalse((self.root / "public").exists())

    def test_rejects_missing_image_or_mismatched_metadata(self):
        self.release["assets"].remove(self.assets[build.IMAGES[0]])
        with self.assertRaisesRegex(ValueError, "missing uploaded asset"):
            build.verify_release(self.release, self.manifest_path, self.sums_path)
        self.release["assets"].append(self.assets[build.IMAGES[0]])
        self.assets[build.IMAGES[0]]["size"] += 1
        with self.assertRaisesRegex(ValueError, "Invalid manifest metadata"):
            build.verify_release(self.release, self.manifest_path, self.sums_path)


if __name__ == "__main__":
    unittest.main()
