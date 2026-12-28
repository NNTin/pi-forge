import importlib.util
import ipaddress
from pathlib import Path
import tempfile
import unittest

import yaml

FILES = Path(__file__).resolve().parent.parent / "files"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "network-config"


def load(name):
    spec = importlib.util.spec_from_file_location(name, FILES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


network = load("pi_forge_network")
lan = load("pi_forge_lan")


class WifiTest(unittest.TestCase):
    def test_imager_network_config_becomes_a_private_networkmanager_keyfile(self):
        config = yaml.safe_load(FIXTURE.read_text())
        files, regdom, skipped = network.wifi_connections(config)
        self.assertEqual(regdom, "DE")
        self.assertEqual(skipped, [])
        self.assertEqual(len(files), 1)
        text = next(iter(files.values()))
        self.assertIn("ssid=" + "".join(f"{b};" for b in b"Example SSID"), text)
        self.assertIn("key-mgmt=wpa-psk", text)
        self.assertIn("psk=example-passphrase-not-real", text)

    def test_open_hidden_and_sae_networks(self):
        _, open_net = network.render_connection("cafe", {"auth": {"key-management": "none"}})
        self.assertNotIn("[wifi-security]", open_net)
        _, hidden = network.render_connection("h", {"hidden": True, "password": "12345678"})
        self.assertIn("hidden=true", hidden)
        _, sae = network.render_connection("s", {"auth": {"key-management": "sae", "password": "12345678"}})
        self.assertIn("key-mgmt=sae", sae)

    def test_rejects_bad_input_without_leaking_the_passphrase(self):
        for ssid, access_point in [
            ("x" * 33, {"password": "12345678"}),
            ("ok", {"password": "short"}),
            ("ok", {"auth": {"key-management": "eap"}}),
            ("ok", {"password": "bad\nline!"}),
        ]:
            with self.assertRaises(ValueError) as caught:
                network.render_connection(ssid, access_point)
            self.assertNotIn(access_point.get("password", "\0"), str(caught.exception))

    def test_passphrase_escaping_round_trips_special_characters(self):
        self.assertEqual(network.keyfile_escape(" a\\b "), "\\sa\\\\b\\s")

    def test_apply_is_idempotent_private_and_removes_stale_connections(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "network-config"
            config.write_text(FIXTURE.read_text())
            nm, state = root / "nm", root / "state"
            nm.mkdir()
            stale = nm / "pi-forge-deadbeef.nmconnection"
            stale.write_text("old")
            other = nm / "keep.nmconnection"
            other.write_text("mine")
            changed, regdom, _ = network.apply(config, nm, state)
            self.assertTrue(changed)
            self.assertEqual(regdom, "DE")
            self.assertFalse(stale.exists())
            self.assertTrue(other.exists())
            written = [p for p in nm.glob("pi-forge-*.nmconnection")]
            self.assertEqual(len(written), 1)
            self.assertEqual(written[0].stat().st_mode & 0o777, 0o600)
            self.assertEqual(state.stat().st_mode & 0o777, 0o600)
            self.assertEqual(network.apply(config, nm, state), (False, "DE", []))


class LanTest(unittest.TestCase):
    ROUTES = [
        {"dst": "default", "gateway": "192.168.0.1", "dev": "wlan0", "protocol": "dhcp"},
        {"dst": "192.168.0.0/24", "dev": "wlan0", "protocol": "kernel", "scope": "link"},
        {"dst": "169.254.0.0/16", "dev": "wlan0", "protocol": "kernel", "scope": "link"},
        {"dst": "2001:db8:1::/64", "dev": "wlan0", "protocol": "kernel"},
        {"dst": "fe80::/64", "dev": "wlan0", "protocol": "kernel"},
        {"dst": "10.9.0.0/16", "gateway": "192.168.0.2", "dev": "wlan0", "protocol": "static"},
    ]

    def test_only_directly_attached_networks_are_allowed(self):
        found = {str(n) for n in lan.attached_networks(self.ROUTES)}
        self.assertEqual(found, {"192.168.0.0/24", "2001:db8:1::/64", "fe80::/64"})

    def test_allowed_subnets_file_ignores_comments_and_reports_bad_lines(self):
        networks, rejected = lan.parse_allowed("# home\n10.1.0.0/16  # servers\n\nnonsense\n192.168.5.7\n")
        self.assertEqual([str(n) for n in networks], ["10.1.0.0/16", "192.168.5.7/32"])
        self.assertEqual(rejected, ["nonsense"])

    def test_nft_script_replaces_both_sets_and_always_allows_link_local(self):
        script = lan.nft_script([ipaddress.ip_network("192.168.0.0/24")])
        self.assertIn("flush set inet pi_forge_lan lan4", script)
        self.assertIn("add element inet pi_forge_lan lan4 { 192.168.0.0/24 }", script)
        self.assertIn("lan6 { fe80::/10 }", script)

    def test_no_networks_leaves_the_ipv4_set_empty(self):
        self.assertNotIn("add element inet pi_forge_lan lan4", lan.nft_script([]))

    def test_without_frigate_sets_the_script_leaves_them_alone(self):
        self.assertNotIn("frigate", lan.nft_script([ipaddress.ip_network("192.168.0.0/24")]))

    def test_frigate_sets_get_the_lan_networks_without_a_node(self):
        script = lan.nft_script([ipaddress.ip_network("192.168.0.0/24")], lan.LAN)
        self.assertIn("flush set inet pi_forge_lan frigate4", script)
        self.assertIn("add element inet pi_forge_lan frigate4 { 192.168.0.0/24 }", script)
        self.assertIn("frigate6 { fe80::/10 }", script)

    def test_frigate_sets_get_only_the_node(self):
        nodes, rejected = lan.frigate_nodes(" 192.168.0.20, 2001:db8:1::20 nonsense ")
        self.assertEqual(rejected, ["nonsense"])
        script = lan.nft_script([ipaddress.ip_network("192.168.0.0/24")], nodes)
        self.assertIn("add element inet pi_forge_lan frigate4 { 192.168.0.20/32 }", script)
        self.assertIn("add element inet pi_forge_lan frigate6 { 2001:db8:1::20/128 }", script)
        self.assertIn("add element inet pi_forge_lan lan4 { 192.168.0.0/24 }", script)

    def test_follower_file_is_read_like_a_systemd_environment_file(self):
        values = lan.parse_env(
            "# Frigate follower\nEMEET_ONVIF_BRIDGE_FRIGATE_URL=https://frigate.example\n"
            "PI_FORGE_FRIGATE_NODE=\"192.168.0.20\"\n\n; comment\nbroken line\n"
        )
        self.assertEqual(values["PI_FORGE_FRIGATE_NODE"], "192.168.0.20")
        self.assertEqual(values["EMEET_ONVIF_BRIDGE_FRIGATE_URL"], "https://frigate.example")
        self.assertEqual(len(values), 2)

    def test_a_missing_file_or_setting_gives_the_lan(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(lan.read_frigate(str(Path(directory) / "missing.env")), lan.LAN)
            path = Path(directory) / "frigate-follower.env"
            path.write_text("EMEET_ONVIF_BRIDGE_FRIGATE_URL=https://frigate.example\nPI_FORGE_FRIGATE_NODE=\n")
            self.assertEqual(lan.read_frigate(str(path)), lan.LAN)
            path.write_text("PI_FORGE_FRIGATE_NODE=10.0.0.5\n")
            self.assertEqual([str(n) for n in lan.read_frigate(str(path))], ["10.0.0.5/32"])

    def test_a_setting_without_a_valid_entry_closes_the_frigate_ports(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frigate-follower.env"
            path.write_text("PI_FORGE_FRIGATE_NODE=192.0.2.300, frigate\n")
            self.assertEqual(lan.read_frigate(str(path)), [])
        script = lan.nft_script([ipaddress.ip_network("192.168.0.0/24")], [])
        self.assertIn("flush set inet pi_forge_lan frigate4", script)
        self.assertIn("flush set inet pi_forge_lan frigate6", script)
        self.assertNotIn("add element inet pi_forge_lan frigate", script)
        self.assertIn("add element inet pi_forge_lan lan4 { 192.168.0.0/24 }", script)


if __name__ == "__main__":
    unittest.main()
