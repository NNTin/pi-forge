#!/usr/bin/env python3
import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


MANIFEST = "pi-forge.rpi-imager-manifest"
IMAGES = ("pi-forge-lite.img.xz", "pi-forge-ao.img.xz")
REQUIRED_ASSETS = (*IMAGES, MANIFEST, "SHA256SUMS")
SITE_DIR = Path(__file__).resolve().parent


def select_release(pages):
    releases = [
        release for page in pages for release in page
        if not release["draft"] and release["published_at"] and release["tag_name"].startswith("v")
    ]
    if not releases:
        raise ValueError("No published release is available")
    return max(releases, key=lambda release: (release["published_at"], release["id"]))


def verify_release(release, manifest_path, sums_path):
    assets = {asset["name"]: asset for asset in release["assets"]}
    for name in REQUIRED_ASSETS:
        if name not in assets or assets[name]["state"] != "uploaded":
            raise ValueError(f"Release is missing uploaded asset: {name}")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", assets[name].get("digest") or ""):
            raise ValueError(f"Release asset has no valid SHA-256 digest: {name}")
    for name, path in ((MANIFEST, manifest_path), ("SHA256SUMS", sums_path)):
        if "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() != assets[name]["digest"]:
            raise ValueError(f"Downloaded asset digest mismatch: {name}")

    checksums = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if not match or match[2] in checksums:
            raise ValueError("Invalid or duplicate SHA256SUMS entry")
        checksums[match[2]] = match[1]
    for name in (*IMAGES, MANIFEST):
        if checksums.get(name) != assets[name]["digest"].removeprefix("sha256:"):
            raise ValueError(f"Checksum mismatch: {name}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest["os_list"]
    if len(entries) != len(IMAGES):
        raise ValueError("Manifest must contain both image variants")
    seen = set()
    for entry in entries:
        matches = [name for name in IMAGES if entry["url"] == assets[name]["browser_download_url"]]
        if len(matches) != 1 or matches[0] in seen:
            raise ValueError("Manifest image URL is invalid or duplicated")
        name = matches[0]
        seen.add(name)
        if (entry["init_format"] != "cloudinit-rpi"
                or entry["image_download_size"] != assets[name]["size"]
                or not isinstance(entry["extract_size"], int) or entry["extract_size"] <= 0
                or not re.fullmatch(r"[0-9a-f]{64}", entry["extract_sha256"])):
            raise ValueError(f"Invalid manifest metadata: {name}")
    return assets


def build_site(release, manifest_path, sums_path, output):
    assets = verify_release(release, manifest_path, sums_path)
    values = {
        "version": release["tag_name"],
        "status": "Prerelease" if release["prerelease"] else "Release",
        "release_url": release["html_url"],
        "lite_url": assets[IMAGES[0]]["browser_download_url"],
        "ao_url": assets[IMAGES[1]]["browser_download_url"],
        "sums_url": assets["SHA256SUMS"]["browser_download_url"],
    }
    page = (SITE_DIR / "index.html").read_text(encoding="utf-8")
    for key, value in values.items():
        page = page.replace("{{" + key + "}}", html.escape(value, quote=True))
    if re.search(r"\{\{[a-z_]+\}\}", page):
        raise ValueError("Website template contains an unresolved placeholder")
    output.mkdir(parents=True, exist_ok=True)
    (output / "index.html").write_text(page, encoding="utf-8")
    shutil.copyfile(SITE_DIR / "style.css", output / "style.css")
    (output / "imager").mkdir(exist_ok=True)
    shutil.copyfile(manifest_path, output / "imager" / MANIFEST)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    repository = os.environ["GITHUB_REPOSITORY"]
    lines = subprocess.check_output([
        "gh", "api", f"repos/{repository}/releases?per_page=100", "--paginate", "--jq", ".[]"
    ], text=True).splitlines()
    release = select_release([[json.loads(line) for line in lines]])
    print(f"Building website for {release['tag_name']}", flush=True)
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run([
            "gh", "release", "download", release["tag_name"], "--repo", repository,
            "--pattern", MANIFEST, "--pattern", "SHA256SUMS", "--dir", directory,
        ], check=True)
        root = Path(directory)
        build_site(release, root / MANIFEST, root / "SHA256SUMS", args.output)


if __name__ == "__main__":
    main()
