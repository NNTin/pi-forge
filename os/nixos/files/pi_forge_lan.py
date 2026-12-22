#!/usr/bin/env python3
"""Keep the LAN allowlist of the pi-forge firewall up to date.

The firewall (modules/base.nix) drops SSH and web traffic from addresses outside
two nftables sets. This fills them with the networks the Pi is directly attached
to (its own subnet, normally a /24), IPv6 link-local addresses, and any extra
networks listed in /boot/firmware/allowed-subnets, one CIDR per line. It runs at
boot and whenever NetworkManager brings a link up. With no networks the sets stay
empty and everything is dropped (fail closed).
"""

import ipaddress
import json
import subprocess
import sys

ALLOWED_FILE = "/boot/firmware/allowed-subnets"
TABLE = "inet pi_forge_lan"
LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")


def parse_allowed(text):
    """Return (networks, rejected lines) from an allowed-subnets file."""
    networks, rejected = [], []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            networks.append(ipaddress.ip_network(line, strict=False))
        except ValueError:
            rejected.append(line)
    return networks, rejected


def attached_networks(routes):
    """Networks the kernel routes directly, from `ip -j route` output."""
    networks = []
    for route in routes:
        destination = route.get("dst", "default")
        if route.get("protocol") != "kernel" or destination == "default":
            continue
        try:
            network = ipaddress.ip_network(destination, strict=False)
        except ValueError:
            continue
        if network.is_link_local and network.version == 4:
            continue
        if network.is_multicast or network.is_loopback or network.prefixlen == 0:
            continue
        networks.append(network)
    return networks


def nft_script(networks):
    """Replace both sets with the given networks, in one nft transaction."""
    v4 = sorted({n for n in networks if n.version == 4}, key=str)
    v6 = sorted({n for n in networks if n.version == 6} | {LINK_LOCAL_V6}, key=str)
    lines = [f"flush set {TABLE} lan4", f"flush set {TABLE} lan6"]
    if v4:
        lines.append(f"add element {TABLE} lan4 {{ {', '.join(map(str, v4))} }}")
    if v6:
        lines.append(f"add element {TABLE} lan6 {{ {', '.join(map(str, v6))} }}")
    return "\n".join(lines) + "\n"


def ip_routes(family):
    result = subprocess.run(["ip", "-j", f"-{family}", "route", "show"], capture_output=True, text=True, check=True)
    return json.loads(result.stdout or "[]")


def main():
    networks = attached_networks(ip_routes(4) + ip_routes(6))
    try:
        with open(ALLOWED_FILE) as stream:
            extra, rejected = parse_allowed(stream.read())
    except OSError:
        extra, rejected = [], []
    for line in rejected:
        print(f"ignored an invalid entry in {ALLOWED_FILE}: {line!r}", file=sys.stderr)
    script = nft_script(networks + extra)
    subprocess.run(["nft", "-f", "-"], input=script, text=True, check=True)
    print("allowed networks:", ", ".join(sorted({str(n) for n in networks + extra} | {str(LINK_LOCAL_V6)})))
    return 0


if __name__ == "__main__":
    sys.exit(main())
