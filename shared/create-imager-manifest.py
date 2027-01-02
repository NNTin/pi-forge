#!/usr/bin/env python3
import argparse
import datetime
import hashlib
import json
import lzma
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import imager_settings  # noqa: E402

# The OS capabilities of each family's entries, by init_format: Raspberry Pi
# OS (cloudinit-rpi) and NixOS (cloudinit). They come from the registry
# (shared/imager_settings.py): every capability that gates a setting pi-forge
# supports on that family. So both declare passwordless_sudo (Imager 2.0.11
# and later remove the default user's NOPASSWD rule unless "Enable
# passwordless sudo" is ticked, and offer it only with this capability) and
# user_required (Imager then writes no image without a user and a password);
# only Raspberry Pi OS declares the interfaces and the USB gadget, since only
# its cloud-init has cc_raspberry_pi for Imager's rpi: section.
# netinstall_devices.py's check reads these too: a setting a family's
# capabilities gate, such as user_required, applies to the devices of that
# family's images.
OS_CAPABILITIES = {
    init_format: list(imager_settings.family_capabilities(init_format))
    for init_format in imager_settings.PI_FORGE_FORMATS
}

# The boards, by the suffix of the NixOS image names: (name, description,
# tag) of their imager.devices entries.
BOARDS = {
    "rpi3": ("Raspberry Pi 3 Model B", "Model B v1.2", "pi3-64bit"),
    "rpi4": ("Raspberry Pi 4", "Model B", "pi4-64bit"),
}
# What each board lacks of the device capabilities pi-forge supports, and why.
_NO_CONSOLE_ONLY = (
    "only a Pi 5 has a UART of its own for the console: on any other board cc_raspberry_pi turns the UART on "
    "together with the console, so Imager's \"Console\" mode doesn't exist there"
)
BOARD_LACKS = {
    "rpi3": {
        "usb_otg": "its USB ports sit behind the USB hub and Ethernet chip, which is a host only: it has no "
                   "USB OTG port to be a USB gadget on",
        "serial_on_console_only": _NO_CONSOLE_ONLY,
    },
    "rpi4": {
        "serial_on_console_only": _NO_CONSOLE_ONLY,
    },
}
# The device capabilities of each board's imager.devices entry, the same in
# both manifests: site/build.py merges the devices of both by equality.
DEVICE_CAPABILITIES = {
    board: [name for name in imager_settings.supported_device_capabilities() if name not in BOARD_LACKS[board]]
    for board in BOARDS
}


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


def download_sha256(path):
    # The hash of the .img.xz as downloaded, which is also the asset digest
    # GitHub reports. Imager 2.1.0 does not read it (it checks extract_sha256);
    # its create_local_json.py --verify-checksums compares local downloads
    # with it, and the release checks compare it with the API digest.
    digest = hashlib.sha256()
    with open(path, "rb") as image:
        while chunk := image.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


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
        # A version tag, or the rolling nightly prerelease (pi-forge#41).
        version = r"v[0-9A-Za-z][0-9A-Za-z._-]*|nightly"
        if args.nixos:
            version += r"|nixos-test-[0-9]+"
        if not re.fullmatch(version, args.tag or ""):
            parser.error("tag must be a version tag or nightly")

    boards = BOARDS
    devices = [
        {"name": name, "description": description, "tags": [tag], "capabilities": list(DEVICE_CAPABILITIES[board])}
        for board, (name, description, tag) in boards.items()
    ]
    all_tags = [tag for _, _, tag in boards.values()]
    if args.nixos:
        variants = {
            "ao": ("AO", "64-bit NixOS with NNTin AO"),
            "emeet": ("EMEET", "64-bit NixOS with emeet-pixyd"),
        }
        images = [
            (image, f"pi-forge NixOS {label} ({device})", description, [tag])
            for variant, (label, description) in variants.items()
            for board, (device, _, tag) in boards.items()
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
        images = [(
            args.directory / "pi-forge-ao.img.xz",
            "pi-forge AO", "Raspberry Pi OS Lite with NNTin AO", all_tags,
        )]
        emeet = args.directory / "pi-forge-emeet.img.xz"
        if emeet.is_file():
            images.append((emeet, "pi-forge EMEET", "Raspberry Pi OS Lite with emeet-pixyd", all_tags))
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
            "name": f"{name} {args.tag}" if args.tag else name,
            "description": description,
            "icon": icon,
            "url": url,
            "extract_size": size,
            "extract_sha256": digest,
            "image_download_size": image.stat().st_size,
            "image_download_sha256": download_sha256(image),
            "release_date": datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
            "init_format": init_format,
            "devices": tags,
            "capabilities": list(OS_CAPABILITIES[init_format]),
        })
    manifest = {"imager": {"devices": devices}, "os_list": entries}
    (args.directory / manifest_name).write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
