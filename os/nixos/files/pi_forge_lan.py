#!/usr/bin/env python3
"""Keep the LAN allowlist of the pi-forge firewall up to date.

The firewall (modules/base.nix) drops SSH and web traffic from addresses outside
two nftables sets. This fills them with the networks the Pi is directly attached
to (its own subnet, normally a /24), IPv6 link-local addresses, and any extra
networks listed in /boot/firmware/allowed-subnets, one CIDR per line. It runs at
boot, whenever NetworkManager brings a link up and on every nftables reload.
With no networks the sets stay empty and everything is dropped (fail closed).

With --frigate-file FILE (the EMEET images' Frigate follower file), it also
fills the sets frigate4 and frigate6 for the ports only Frigate needs: with the
addresses or CIDRs of PI_FORGE_FRIGATE_NODE in FILE, or, without that setting,
with the same networks as the LAN sets. A setting with no valid entry leaves
them empty (fail closed).
"""

import argparse
import ipaddress
import json
import subprocess
import sys

ALLOWED_FILE = "/boot/firmware/allowed-subnets"
TABLE = "inet pi_forge_lan"
LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
# The Frigate sets get the LAN networks (no PI_FORGE_FRIGATE_NODE).
LAN = "lan"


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


def parse_env(text):
    """KEY=VALUE lines of a systemd EnvironmentFile, as a dict (quotes removed)."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def frigate_nodes(value):
    """Return (networks, rejected entries) from PI_FORGE_FRIGATE_NODE."""
    return parse_allowed("\n".join(value.replace(",", " ").split()))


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


def set_lines(name, networks, link_local=True):
    """Replace the sets NAME4 and NAME6 with the given networks."""
    v4 = sorted({n for n in networks if n.version == 4}, key=str)
    v6 = {n for n in networks if n.version == 6}
    if link_local:
        v6.add(LINK_LOCAL_V6)
    v6 = sorted(v6, key=str)
    lines = [f"flush set {TABLE} {name}4", f"flush set {TABLE} {name}6"]
    if v4:
        lines.append(f"add element {TABLE} {name}4 {{ {', '.join(map(str, v4))} }}")
    if v6:
        lines.append(f"add element {TABLE} {name}6 {{ {', '.join(map(str, v6))} }}")
    return lines


def nft_script(networks, frigate=None):
    """Replace the sets with the given networks, in one nft transaction.

    frigate: None when the table has no Frigate sets; LAN to give them the
    LAN networks; otherwise a list of Frigate's node(s), without link-local
    addresses (an empty list leaves them empty).
    """
    lines = set_lines("lan", networks)
    if frigate == LAN:
        lines += set_lines("frigate", networks)
    elif frigate is not None:
        lines += set_lines("frigate", frigate, link_local=False)
    return "\n".join(lines) + "\n"


def ip_routes(family):
    result = subprocess.run(["ip", "-j", f"-{family}", "route", "show"], capture_output=True, text=True, check=True)
    return json.loads(result.stdout or "[]")


def read_frigate(path):
    """Frigate's node(s) from the follower file; LAN without the setting.

    A setting whose entries are all invalid gives no node, so the Frigate-only
    ports are closed rather than open to the whole LAN.
    """
    try:
        with open(path) as stream:
            value = parse_env(stream.read()).get("PI_FORGE_FRIGATE_NODE", "")
    except OSError:
        return LAN
    if not value.strip():
        return LAN
    nodes, rejected = frigate_nodes(value)
    for entry in rejected:
        print(f"ignored an invalid PI_FORGE_FRIGATE_NODE entry in {path}: {entry!r}", file=sys.stderr)
    if not nodes:
        print(f"PI_FORGE_FRIGATE_NODE in {path} has no valid entry: the Frigate-only ports are closed", file=sys.stderr)
    return nodes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--frigate-file", help="file that may set PI_FORGE_FRIGATE_NODE")
    args = parser.parse_args(argv)
    networks = attached_networks(ip_routes(4) + ip_routes(6))
    try:
        with open(ALLOWED_FILE) as stream:
            extra, rejected = parse_allowed(stream.read())
    except OSError:
        extra, rejected = [], []
    for line in rejected:
        print(f"ignored an invalid entry in {ALLOWED_FILE}: {line!r}", file=sys.stderr)
    frigate = read_frigate(args.frigate_file) if args.frigate_file else None
    script = nft_script(networks + extra, frigate)
    subprocess.run(["nft", "-f", "-"], input=script, text=True, check=True)
    print("allowed networks:", ", ".join(sorted({str(n) for n in networks + extra} | {str(LINK_LOCAL_V6)})))
    if frigate not in (None, LAN):
        print("Frigate-only ports allowed from:", ", ".join(sorted({str(n) for n in frigate})) or "nowhere")
    return 0


if __name__ == "__main__":
    sys.exit(main())
