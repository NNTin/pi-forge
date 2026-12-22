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
import urllib.parse
import urllib.request

MANIFEST = "pi-forge-combined.rpi-imager-manifest"
# The README used this name before; people may still have it saved in Imager.
MANIFEST_ALIAS = "pi-forge.rpi-imager-manifest"
MANIFESTS = (
    "pi-forge.rpi-imager-manifest",
    "pi-forge-nixos.rpi-imager-manifest",
)
CHECKSUMS = "SHA256SUMS"
REQUIRED_ASSETS = (*MANIFESTS, CHECKSUMS)
IMAGE_SUFFIX = ".img.xz"
SITE_DIR = Path(__file__).resolve().parent
# Releases up to v0.2.1 still contain images for this unsupported board.
UNSUPPORTED_DEVICE = "pi5-64bit"
SUPPORTED_DEVICES = ("pi3-64bit", "pi4-64bit")
# Raspberry Pi OS Lite is not built here: publish Raspberry Pi's own entry.
OFFICIAL_LIST_URL = (
    "https://downloads.raspberrypi.com/os_list_imagingutility_v4.json"
)
OFFICIAL_HOST = "downloads.raspberrypi.com"
OFFICIAL_ENTRY = "Raspberry Pi OS Lite (64-bit)"
# Releases up to v0.2.x have no such image, so the page only explains it when
# the release does.
EMEET_IMAGE = "pi-forge-emeet.img.xz"
EMEET_NOTE = (
    '<p class="fineprint">'
    "The pi-forge EMEET image (Raspberry Pi OS with emeet-pixyd) serves its "
    "camera page on the Pi only. Forward it with "
    "<code>ssh -L 8090:127.0.0.1:8090 user@pi</code> and open "
    "<code>http://localhost:8090</code>."
    "</p>"
)
# The same for the NixOS AO images, which releases up to v0.3.x do not have.
NIXOS_AO_PREFIX = "pi-forge-nixos-ao-"
NIXOS_AO_NOTE = (
    '<p class="fineprint">'
    "The pi-forge NixOS AO images run the same AO host on NixOS, as the "
    "<code>ao</code> service account. Choose another user name in Imager."
    "</p>"
)


def select_release(pages):
    releases = [
        release for page in pages for release in page
        if not release["draft"]
        and release["published_at"]
        and release["tag_name"].startswith("v")
    ]
    if not releases:
        raise ValueError("No published release is available")
    return max(
        releases,
        key=lambda release: (release["published_at"], release["id"])
    )

def verify_release(release, manifest_paths, sums_path):
    assets = {asset["name"]: asset for asset in release["assets"]}

    images = {
        name: asset
        for name, asset in assets.items()
        if name.endswith(IMAGE_SUFFIX)
    }

    if not images:
        raise ValueError("Release contains no .img.xz images")

    for name in (*MANIFESTS, CHECKSUMS):
        if name not in assets or assets[name]["state"] != "uploaded":
            raise ValueError(f"Release is missing uploaded asset: {name}")

    for name in (*MANIFESTS, CHECKSUMS, *images):
        asset = assets[name]
        if asset["state"] != "uploaded":
            raise ValueError(f"Release asset is not uploaded: {name}")
        if not re.fullmatch(
            r"sha256:[0-9a-f]{64}",
            asset.get("digest") or ""
        ):
            raise ValueError(
                f"Release asset has no valid SHA-256 digest: {name}"
            )

    # Verify downloaded manifests against GitHub asset digests.
    for name, path in manifest_paths.items():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if "sha256:" + digest != assets[name]["digest"]:
            raise ValueError(f"Downloaded asset digest mismatch: {name}")

    # Verify downloaded SHA256SUMS against GitHub.
    sums_digest = hashlib.sha256(sums_path.read_bytes()).hexdigest()
    if "sha256:" + sums_digest != assets[CHECKSUMS]["digest"]:
        raise ValueError("Downloaded asset digest mismatch: SHA256SUMS")

    checksums = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if not match:
            raise ValueError("Invalid SHA256SUMS entry")

        name = match[2]
        while name.startswith("./"):
            name = name[2:]

        if not name or name in checksums:
            raise ValueError("Invalid or duplicate SHA256SUMS entry")

        checksums[name] = match[1]

    # Validate every image against GitHub and SHA256SUMS.
    for name, asset in images.items():
        expected = asset["digest"].removeprefix("sha256:")
        if checksums.get(name) != expected:
            raise ValueError(f"Checksum mismatch: {name}")

    # Validate every manifest against GitHub and SHA256SUMS.
    for name in MANIFESTS:
        expected = assets[name]["digest"].removeprefix("sha256:")
        if checksums.get(name) != expected:
            raise ValueError(f"Checksum mismatch: {name}")

    # Validate each manifest independently.
    seen = set()

    for manifest_name, manifest_path in manifest_paths.items():
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8")
        )

        entries = manifest["os_list"]

        if not isinstance(entries, list) or not entries:
            raise ValueError(
                f"Manifest contains no images: {manifest_name}"
            )

        manifest_seen = set()

        for entry in entries:
            matches = [
                name for name, asset in images.items()
                if entry["url"] == asset["browser_download_url"]
            ]

            if len(matches) != 1 or matches[0] in seen:
                raise ValueError(
                    f"Manifest image URL is invalid or duplicated: "
                    f"{manifest_name}"
                )

            name = matches[0]
            asset = images[name]

            if (
                entry["init_format"] not in ("cloudinit-rpi", "cloudinit")
                or entry["image_download_size"] != asset["size"]
                or not isinstance(entry["extract_size"], int)
                or isinstance(entry["extract_size"], bool)
                or entry["extract_size"] <= 0
                or not re.fullmatch(
                    r"[0-9a-f]{64}",
                    entry["extract_sha256"]
                )
            ):
                raise ValueError(
                    f"Invalid manifest metadata: {name}"
                )

            manifest_seen.add(name)

        seen.update(manifest_seen)

    if seen != set(images):
        missing = sorted(set(images) - seen)
        raise ValueError(
            f"Images missing from manifests: {', '.join(missing)}"
        )

    return images, assets

def drop_unsupported_device(manifest):
    imager = manifest["imager"]
    devices = []

    for device in imager.get("devices", []):
        tags = [tag for tag in device["tags"] if tag != UNSUPPORTED_DEVICE]
        if tags:
            devices.append({**device, "tags": tags})

    imager["devices"] = devices
    entries = []

    for entry in manifest["os_list"]:
        if "devices" in entry:
            tags = [tag for tag in entry["devices"] if tag != UNSUPPORTED_DEVICE]
            if not tags:
                continue
            entry = {**entry, "devices": tags}

        entries.append(entry)

    manifest["os_list"] = entries

def is_unmodified_image(name):
    # Releases up to v0.2.1 also contain these; upstream offers them.
    return (
        name == "pi-forge-lite.img.xz"
        or name.startswith("pi-forge-nixos-base-")
    )

def add_version(entry, version):
    if version in entry["name"].split():
        return entry

    return {**entry, "name": f"{entry['name']} {version}"}

def download_official_list():
    with urllib.request.urlopen(OFFICIAL_LIST_URL, timeout=30) as response:
        return json.load(response)

def find_entry(entries, name):
    for entry in entries:
        if entry.get("name") == name:
            return entry

        found = find_entry(entry.get("subitems", []), name)
        if found:
            return found

    return None

def official_lite_entry(official_list):
    entry = find_entry(official_list["os_list"], OFFICIAL_ENTRY)

    if entry is None:
        raise ValueError(f"Official list has no entry: {OFFICIAL_ENTRY}")

    url = urllib.parse.urlsplit(entry.get("url", ""))
    if url.scheme != "https" or url.netloc != OFFICIAL_HOST:
        raise ValueError(f"Official entry url is not on https://{OFFICIAL_HOST}")

    if entry.get("init_format") != "cloudinit-rpi":
        raise ValueError("Official entry init_format is not cloudinit-rpi")

    if not re.fullmatch(r"[0-9a-f]{64}", entry.get("extract_sha256", "")):
        raise ValueError("Official entry extract_sha256 is invalid")

    for key in ("extract_size", "image_download_size"):
        size = entry.get(key)
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ValueError(f"Official entry {key} is not a positive integer")

    devices = [
        tag for tag in entry.get("devices", []) if tag in SUPPORTED_DEVICES
    ]
    if not devices:
        raise ValueError("Official entry supports neither Pi 3 nor Pi 4")

    return {**entry, "devices": devices}

def build_site(release, manifest_paths, sums_path, official_list, output):
    images, assets = verify_release(
        release, manifest_paths, sums_path
    )
    lite_entry = official_lite_entry(official_list)

    # Build one combined Raspberry Pi Imager manifest.
    combined_manifest = {
        "imager": {},
        "os_list": [],
    }

    for name, path in manifest_paths.items():
        manifest = json.loads(
            path.read_text(encoding="utf-8")
        )

        # Merge Imager metadata and device definitions.
        for key, value in manifest.get("imager", {}).items():
            if key == "devices":
                existing = combined_manifest["imager"].setdefault(
                    "devices", []
                )

                for device in value:
                    if device not in existing:
                        existing.append(device)
            else:
                if (
                    key in combined_manifest["imager"]
                    and combined_manifest["imager"][key] != value
                ):
                    raise ValueError(
                        f"Conflicting Imager metadata: {key}"
                    )

                combined_manifest["imager"][key] = value

        # Append all image entries.
        combined_manifest["os_list"].extend(
            manifest["os_list"]
        )

    # Every release asset is verified above; filter only what is published.
    drop_unsupported_device(combined_manifest)
    unmodified = {
        asset["browser_download_url"]
        for name, asset in images.items()
        if is_unmodified_image(name)
    }
    entries = [
        add_version(entry, release["tag_name"])
        for entry in combined_manifest["os_list"]
        if entry["url"] not in unmodified
    ]
    published = {entry["url"] for entry in entries}
    combined_manifest["os_list"] = [*entries, lite_entry]

    # Generate download links for every published image.
    image_links = "\n".join(
        (
            '<article class="card">'
            f'<p class="card-label">{i:02d} / PI-FORGE IMAGE</p>'
            f'<h3>{html.escape(name.removesuffix(".img.xz").replace("pi-forge-", "pi-forge ").title())}</h3>'
            f'<p>Raspberry Pi image: {html.escape(name)}</p>'
            f'<a href="{html.escape(asset["browser_download_url"], quote=True)}">'
            'Download image <span aria-hidden="true">↗</span></a>'
            '</article>'
        )
        for i, (name, asset) in enumerate(sorted(
            (name, asset) for name, asset in images.items()
            if asset["browser_download_url"] in published
        ), 1)
    )

    values = {
        "version": release["tag_name"],
        "status": "Prerelease" if release["prerelease"] else "Release",
        "release_url": release["html_url"],
        "images_html": image_links,
        "emeet_html": EMEET_NOTE if EMEET_IMAGE in images else "",
        "nixos_ao_html": NIXOS_AO_NOTE if any(
            name.startswith(NIXOS_AO_PREFIX) for name in images
        ) else "",
        "sums_url": assets[CHECKSUMS]["browser_download_url"],
    }

    page = (SITE_DIR / "index.html").read_text(encoding="utf-8")

    for key, value in values.items():
        page = page.replace(
            "{{" + key + "}}",
            value if key in ("images_html", "emeet_html", "nixos_ao_html")
            else html.escape(value, quote=True)
        )

    if re.search(r"\{\{[a-z_]+\}\}", page):
        raise ValueError(
            "Website template contains an unresolved placeholder"
        )

    output.mkdir(parents=True, exist_ok=True)

    (output / "index.html").write_text(page, encoding="utf-8")

    shutil.copyfile(
        SITE_DIR / "style.css",
        output / "style.css"
    )

    # Publish the combined manifest at the stable URL and its alias.
    imager_dir = output / "imager"
    imager_dir.mkdir(exist_ok=True)

    content = json.dumps(combined_manifest, indent=2) + "\n"

    for name in (MANIFEST, MANIFEST_ALIAS):
        (imager_dir / name).write_text(content, encoding="utf-8")

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    repository = os.environ.get(
        "GITHUB_REPOSITORY",
        "NNTin/pi-forge",
    )

    lines = subprocess.check_output(
        [
            "gh", "api",
            f"repos/{repository}/releases?per_page=100",
            "--paginate",
            "--jq", ".[]"
        ],
        text=True
    ).splitlines()

    release = select_release([
        [json.loads(line) for line in lines]
    ])

    print(
        f"Building website for {release['tag_name']}",
        flush=True
    )

    with tempfile.TemporaryDirectory() as directory:
        command = [
            "gh", "release", "download",
            release["tag_name"],
            "--repo", repository,
            "--pattern", CHECKSUMS,
            "--dir", directory,
        ]

        for name in MANIFESTS:
            command.extend(["--pattern", name])

        subprocess.run(command, check=True)

        root = Path(directory)

        manifest_paths = {
            name: root / name
            for name in MANIFESTS
        }

        build_site(
            release,
            manifest_paths,
            root / CHECKSUMS,
            download_official_list(),
            args.output,
        )


if __name__ == "__main__":
    main()
