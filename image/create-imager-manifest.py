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
    parser.add_argument("repository", nargs="?")
    parser.add_argument("tag", nargs="?")
    parser.add_argument("--nixos", action="store_true", help="describe the NixOS images in the directory")
    args = parser.parse_args()
    if not (args.nixos and args.repository is None and args.tag is None):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repository or ""):
            parser.error("repository must be OWNER/REPO")
        version = r"v[0-9A-Za-z][0-9A-Za-z._-]*"
        if args.nixos:
            version += r"|nixos-test-[0-9]+"
        if not re.fullmatch(version, args.tag or ""):
            parser.error("tag must be a version tag")

    boards = {
        "rpi3": ("Raspberry Pi 3 Model B", "Model B v1.2", "pi3-64bit"),
        "rpi4": ("Raspberry Pi 4", "Model B", "pi4-64bit"),
        "rpi5": ("Raspberry Pi 5", "Model 5", "pi5-64bit"),
    }
    devices = [
        {"name": name, "description": description, "tags": [tag]}
        for name, description, tag in boards.values()
    ]
    all_tags = [tag for _, _, tag in boards.values()]
    if args.nixos:
        images = [
            (image, f"{name} ({device})", description, [tag])
            for board, (device, _, tag) in boards.items()
            for variant, name, description in [
                ("base", "pi-forge NixOS Base", "64-bit NixOS"),
                ("emeet", "pi-forge NixOS EMEET", "64-bit NixOS with emeet-pixyd"),
            ]
            if (image := args.directory / f"pi-forge-nixos-{variant}-{board}.img.xz").is_file()
        ]
        if not images:
            parser.error("no NixOS board images found in the directory")
        included_tags = {tag for _, _, _, tags in images for tag in tags}
        devices = [device for device in devices if device["tags"][0] in included_tags]
        icon = "https://nixos.org/favicon-48x48.png"
        init_format = "cloudinit"
        manifest_name = "pi-forge-nixos.rpi-imager-manifest"
    else:
        images = [
            (args.directory / f"pi-forge-{variant}.img.xz", name, description, all_tags)
            for variant, name, description in [
                ("lite", "pi-forge Lite", "Raspberry Pi OS Lite without AO"),
                ("ao", "pi-forge AO", "Raspberry Pi OS Lite with NNTin AO"),
            ]
        ]
        icon = "https://downloads.raspberrypi.com/raspios_armhf/Raspberry_Pi_OS_(32-bit).png"
        init_format = "cloudinit-rpi"
        manifest_name = "pi-forge.rpi-imager-manifest"

    entries = []
    for image, name, description, tags in images:
        size, digest = image_details(image)
        url = image.resolve().as_uri()
        if args.repository:
            url = f"https://github.com/{args.repository}/releases/download/{args.tag}/{image.name}"
        entries.append({
            "name": name,
            "description": description,
            "icon": icon,
            "url": url,
            "extract_size": size,
            "extract_sha256": digest,
            "image_download_size": image.stat().st_size,
            "release_date": datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
            "init_format": init_format,
            "devices": tags,
        })
    manifest = {"imager": {"devices": devices}, "os_list": entries}
    (args.directory / manifest_name).write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
