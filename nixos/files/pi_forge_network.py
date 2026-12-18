#!/usr/bin/env python3
"""Turn Raspberry Pi Imager's Wi-Fi settings into NetworkManager connections.

Imager writes a netplan-style `network-config` to the boot partition. cloud-init
cannot apply its Wi-Fi part on NixOS ("Wifi configuration is only available to
distros with netplan rendering support"), so this reads the same file and writes
NetworkManager keyfiles. It runs before NetworkManager starts, once per distinct
file. Passphrases are never logged.
"""

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

PREFIX = "pi-forge-"
NAMESPACE = uuid.UUID("6f1b6c7e-5c0e-4f6e-9d8a-2b1f0c9d7a11")


def keyfile_escape(value):
    """Escape a value as a GLib key-file string, which NetworkManager unescapes."""
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ValueError("control characters are not allowed in a Wi-Fi passphrase")
    out = value.replace("\\", "\\\\")
    if out.startswith(" "):
        out = "\\s" + out[1:]
    if out.endswith(" "):
        out = out[:-1] + "\\s"
    return out


def credentials(access_point):
    """Return (key_management, passphrase), or (None, None) for an open network."""
    access_point = access_point or {}
    auth = access_point.get("auth") or {}
    password = access_point.get("password") or auth.get("password")
    key_management = auth.get("key-management")
    if key_management == "none" or (not password and not key_management):
        return None, None
    if key_management not in (None, "psk", "sae"):
        raise ValueError(f"unsupported key-management {key_management!r}")
    if not password:
        raise ValueError("a passphrase is required")
    password = str(password)
    if not (8 <= len(password) <= 63 or re.fullmatch(r"[0-9A-Fa-f]{64}", password)):
        raise ValueError("a WPA passphrase must be 8-63 characters or 64 hex digits")
    return ("sae" if key_management == "sae" else "wpa-psk"), password


def render_connection(ssid, access_point):
    """Return (file name, keyfile text) for one access point."""
    ssid_bytes = str(ssid).encode()
    if not 1 <= len(ssid_bytes) <= 32:
        raise ValueError("an SSID must be 1-32 bytes")
    digest = hashlib.sha256(ssid_bytes).hexdigest()[:8]
    key_management, password = credentials(access_point)
    lines = [
        "[connection]",
        f"id={PREFIX}{digest}",
        f"uuid={uuid.uuid5(NAMESPACE, str(ssid))}",
        "type=wifi",
        "autoconnect=true",
        "",
        "[wifi]",
        "mode=infrastructure",
        # A byte list avoids every quoting rule: SSIDs may hold any octets.
        "ssid=" + "".join(f"{b};" for b in ssid_bytes),
    ]
    if (access_point or {}).get("hidden"):
        lines.append("hidden=true")
    if key_management:
        lines += ["", "[wifi-security]", f"key-mgmt={key_management}", f"psk={keyfile_escape(password)}"]
    lines += ["", "[ipv4]", "method=auto", "", "[ipv6]", "method=auto", "addr-gen-mode=default", ""]
    return f"{PREFIX}{digest}.nmconnection", "\n".join(lines)


def wifi_connections(config):
    """Return ({file name: text}, regulatory domain or None, [skipped reasons])."""
    files, skipped, regdom = {}, [], None
    wifis = ((config or {}).get("network") or {}).get("wifis") or {}
    for interface, spec in wifis.items():
        spec = spec or {}
        country = str(spec.get("regulatory-domain") or "").upper()
        if re.fullmatch(r"[A-Z]{2}", country):
            regdom = regdom or country
        for ssid, access_point in (spec.get("access-points") or {}).items():
            try:
                name, text = render_connection(ssid, access_point)
            except ValueError as error:
                skipped.append(f"{interface}: {error}")
                continue
            files[name] = text
    return files, regdom, skipped


def write_private(path, text):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(text)
    os.chmod(path, 0o600)


def apply(config_path, nm_dir, state_path):
    """Write the connections. Returns (changed, regulatory domain, skipped)."""
    import yaml  # not needed by the tests of the pure functions

    data = Path(config_path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    state = Path(state_path)
    if state.is_file() and state.read_text().strip() == digest:
        return False, None, []
    files, regdom, skipped = wifi_connections(yaml.safe_load(data))
    directory = Path(nm_dir)
    directory.mkdir(parents=True, exist_ok=True)
    for old in directory.glob(f"{PREFIX}*.nmconnection"):
        if old.name not in files:
            old.unlink()
    for name, text in files.items():
        write_private(directory / name, text)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(digest + "\n")
    return True, regdom, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/boot/firmware/network-config")
    parser.add_argument("--nm-dir", default="/etc/NetworkManager/system-connections")
    parser.add_argument("--state", default="/var/lib/pi-forge/network-config.sha256")
    parser.add_argument("--iw", default="iw")
    args = parser.parse_args()
    if not Path(args.config).is_file():
        print("no network-config on the boot partition; Wi-Fi is not configured")
        return 0
    try:
        changed, regdom, skipped = apply(args.config, args.nm_dir, args.state)
    except Exception as error:  # a bad file must not block boot
        print(f"network-config could not be applied: {type(error).__name__}", file=sys.stderr)
        return 1
    for reason in skipped:
        print(f"skipped an access point: {reason}", file=sys.stderr)
    print("Wi-Fi connections written" if changed else "network-config unchanged")
    if changed and regdom:
        subprocess.run([args.iw, "reg", "set", regdom], check=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
