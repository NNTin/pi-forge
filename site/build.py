#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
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
PASSWORDLESS_SUDO = "passwordless_sudo"
SHA256 = r"[0-9a-f]{64}"
# A release asset name, as every SHA256SUMS line since pi-forge#26 gives it.
ASSET_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
# Releases up to v0.3.0 came before pi-forge#26: their SHA256SUMS names the
# NixOS images ./name and does not list AO_REVISION, and their manifests carry
# no image_download_sha256. Every later release has plain names, lists every
# asset and gives each image's download hash.
LAST_LEGACY_RELEASE = (0, 3, 0)


def is_legacy_release(tag):
    match = re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag)
    return bool(match) and tuple(map(int, match.groups())) <= LAST_LEGACY_RELEASE


def read_checksums(sums_path, legacy):
    """Return {name: sha256} from SHA256SUMS in the release's format."""
    if legacy:
        line_format = rf"({SHA256}) [ *](?:\./)?({ASSET_NAME})"
    else:
        line_format = rf"({SHA256})  ({ASSET_NAME})"

    checksums = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(line_format, line)
        if not match:
            raise ValueError(f"Invalid SHA256SUMS entry: {line}")

        digest, name = match.groups()
        if name in checksums:
            raise ValueError(f"Duplicate SHA256SUMS entry: {name}")

        checksums[name] = digest

    return checksums


def download_hash_matches(entry, asset, legacy):
    """image_download_sha256 is the hash of the .img.xz as downloaded, which
    is the asset's API digest. Releases up to v0.3.0 have none; when an entry
    gives one, it must match."""
    if "image_download_sha256" not in entry:
        return legacy

    return (
        entry["image_download_sha256"]
        == asset["digest"].removeprefix("sha256:")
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
    legacy = is_legacy_release(release["tag_name"])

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

    # A legacy SHA256SUMS lists only the images and manifests; a later one
    # lists every asset, so every asset needs its digest.
    checked = (*MANIFESTS, CHECKSUMS, *images) if legacy else assets
    for name in checked:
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

    checksums = read_checksums(sums_path, legacy)

    if not legacy:
        for name in checksums:
            if name == CHECKSUMS or name not in assets:
                raise ValueError(f"SHA256SUMS lists no release asset: {name}")

    # Validate the images and manifests (and, after v0.3.0, every other
    # asset) against GitHub and SHA256SUMS.
    covered = (*images, *MANIFESTS) if legacy else (
        name for name in assets if name != CHECKSUMS
    )
    for name in covered:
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
                    SHA256,
                    entry["extract_sha256"]
                )
                or not download_hash_matches(entry, asset, legacy)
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

def website_group(name):
    # The website lists images by purpose and names them itself.
    match = re.fullmatch(
        r"pi-forge(?:-nixos)?-(ao|emeet)(?:-rpi[34])?\.img\.xz", name
    )
    if not match:
        raise ValueError(f"No website group for image: {name}")

    return match[1]

def add_version(entry, version):
    if version in entry["name"].split():
        return entry

    return {**entry, "name": f"{entry['name']} {version}"}

def offer_passwordless_sudo(entry):
    # Imager 2.0.11 and later remove the default user's NOPASSWD rule unless
    # "Enable passwordless sudo" is ticked, and offer that checkbox only for
    # entries with this capability. Releases before it was added lack it.
    capabilities = list(entry.get("capabilities", []))
    if PASSWORDLESS_SUDO not in capabilities:
        capabilities.append(PASSWORDLESS_SUDO)

    return {**entry, "capabilities": capabilities}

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
    # The official entry is added afterwards and stays as Raspberry Pi wrote it.
    entries = [
        offer_passwordless_sudo(add_version(entry, release["tag_name"]))
        for entry in combined_manifest["os_list"]
        if entry["url"] not in unmodified
    ]
    published = {entry["url"] for entry in entries}
    combined_manifest["os_list"] = [*entries, lite_entry]

    # What the Astro pages show: only images that this release really offers.
    website = {
        "version": release["tag_name"],
        "prerelease": release["prerelease"],
        "release_url": release["html_url"],
        "checksums_url": assets[CHECKSUMS]["browser_download_url"],
        "images": [
            *(
                {
                    "id": name,
                    "group": website_group(name),
                    "url": asset["browser_download_url"],
                }
                for name, asset in sorted(images.items())
                if asset["browser_download_url"] in published
            ),
            {"id": "raspios-lite", "group": "plain", "url": lite_entry["url"]},
        ],
    }

    # Publish the combined manifest at the stable URL and its alias.
    imager_dir = output / "public" / "imager"
    imager_dir.mkdir(parents=True, exist_ok=True)

    content = json.dumps(combined_manifest, indent=2) + "\n"

    for name in (MANIFEST, MANIFEST_ALIAS):
        (imager_dir / name).write_text(content, encoding="utf-8")

    (output / "release.json").write_text(
        json.dumps(website, indent=2) + "\n", encoding="utf-8"
    )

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
