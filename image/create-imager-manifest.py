#!/usr/bin/env python3
import argparse
import datetime
import hashlib
import json
import lzma
import re
from pathlib import Path


def image_details(path):
    digest = hashlib.sha256()
    size = 0
    with lzma.open(path, "rb") as image:
        while chunk := image.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    if not size:
        raise ValueError(f"{path} contains an empty image")
    return size, digest.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("repository")
    parser.add_argument("tag")
    args = parser.parse_args()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repository):
        parser.error("repository must be OWNER/REPO")
    if not re.fullmatch(r"v[0-9A-Za-z][0-9A-Za-z._-]*", args.tag):
        parser.error("tag must be a version tag")

    tags = ["pi3-64bit", "pi4-64bit", "pi5-64bit"]
    devices = [
        {"name": name, "description": description, "tags": [tag]}
        for name, description, tag in [
            ("Raspberry Pi 3 Model B", "Model B v1.2", tags[0]),
            ("Raspberry Pi 4", "Model B", tags[1]),
            ("Raspberry Pi 5", "Model 5", tags[2]),
        ]
    ]
    entries = []
    for variant, name, description in [
        ("lite", "pi-forge Lite", "Raspberry Pi OS Lite without AO"),
        ("ao", "pi-forge AO", "Raspberry Pi OS Lite with NNTin AO"),
    ]:
        filename = f"pi-forge-{variant}.img.xz"
        image = args.directory / filename
        size, digest = image_details(image)
        entries.append({
            "name": name,
            "description": description,
            "icon": "https://downloads.raspberrypi.com/raspios_armhf/Raspberry_Pi_OS_(32-bit).png",
            "url": f"https://github.com/{args.repository}/releases/download/{args.tag}/{filename}",
            "extract_size": size,
            "extract_sha256": digest,
            "image_download_size": image.stat().st_size,
            "release_date": datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
            "init_format": "cloudinit-rpi",
            "devices": tags,
        })
    manifest = {"imager": {"devices": devices}, "os_list": entries}
    (args.directory / "pi-forge.rpi-imager-manifest").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
