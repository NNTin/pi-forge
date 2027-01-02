"""pi_forge_netinstall: the server's settings, start and Secret watcher;
dnsmasq_config and kube_api."""
from contextlib import redirect_stdout
import hashlib
import io
import ipaddress
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "shared"))

from agents import AgentRecord, Approvals, DeviceApi  # noqa: E402
from devices_view import DevicesView  # noqa: E402
import dnsmasq_config  # noqa: E402
import fake_services  # noqa: E402
from image_cache import ImageCache  # noqa: E402
from install_state import InstallRecord, Installs  # noqa: E402
from kube_api import Conflict, Kubernetes, KubernetesError  # noqa: E402
import pi_forge_netinstall as server  # noqa: E402
from releases import GitHub, Releases  # noqa: E402
from rollouts import RolloutsSecret  # noqa: E402
from test_install_state import with_password  # noqa: E402

NETWORK = ipaddress.IPv4Interface("192.168.1.23/24")
EXAMPLE = (ROOT / "netinstall" / "devices.example.yaml").read_text(encoding="utf-8")
ENV = {"PI_FORGE_INTERFACE": "enp89s0", "PI_FORGE_INSTALL_RECORD": "netinstall-installed",
       "PI_FORGE_DEVICES_VIEW": "netinstall-devices-view", "PI_FORGE_ROLLOUTS": "netinstall-rollouts",
       "PI_FORGE_AGENTS": "netinstall-agents", "PI_FORGE_APPROVALS": "netinstall-approvals"}
ROLLOUTS = "netinstall-rollouts"
VIEW = "netinstall-devices-view"


def quiet(function, *args):
    """function(*args), and the JSON lines it logged."""
    out = io.StringIO()
    with redirect_stdout(out):
        result = function(*args)
    return result, [json.loads(line) for line in out.getvalue().splitlines()]


class SettingsTest(unittest.TestCase):
    def test_reads_the_environment_of_the_chart(self):
        got = server.Settings.from_env({
            **ENV,
            "PI_FORGE_SUBNET": "192.168.1.0/24",
            "PI_FORGE_HTTP_PORT": "8067",
            "PI_FORGE_CACHE_SIZE": "10Gi",
            "PI_FORGE_TFTP_ROOT": "/srv/tftp",
        })
        self.assertEqual(got.interface, "enp89s0")
        self.assertEqual(got.subnet, ipaddress.IPv4Network("192.168.1.0/24"))
        self.assertEqual(got.http_port, 8067)
        self.assertEqual(got.install_record, "netinstall-installed")
        self.assertEqual(got.devices_view, "netinstall-devices-view")
        self.assertEqual(got.rollouts, "netinstall-rollouts")
        self.assertEqual((got.agents, got.approvals), ("netinstall-agents", "netinstall-approvals"))
        self.assertEqual(got.cache_size, 10 << 30)
        self.assertEqual(got.tftp_root, Path("/srv/tftp"))
        self.assertEqual((got.github_api, got.repository), ("https://api.github.com", "NNTin/pi-forge"))
        self.assertIsNone(server.Settings.from_env(ENV).subnet)

    def test_invalid_values_fail(self):
        for env in (
            {},
            {**ENV, "PI_FORGE_INTERFACE": "eth0; reboot"},
            {**ENV, "PI_FORGE_INSTALL_RECORD": ""},
            {**ENV, "PI_FORGE_INSTALL_RECORD": "Not_A_Name"},
            {**ENV, "PI_FORGE_DEVICES_VIEW": ""},
            {**ENV, "PI_FORGE_DEVICES_VIEW": "Not_A_Name"},
            {**ENV, "PI_FORGE_ROLLOUTS": ""},
            {**ENV, "PI_FORGE_AGENTS": ""},
            {**ENV, "PI_FORGE_APPROVALS": "Not_A_Name"},
            {**ENV, "PI_FORGE_SUBNET": "192.168.1.5/24"},
            {**ENV, "PI_FORGE_SUBNET": "lan"},
            {**ENV, "PI_FORGE_HTTP_PORT": "http"},
            {**ENV, "PI_FORGE_HTTP_PORT": "70000"},
            {**ENV, "PI_FORGE_CACHE_SIZE": "lots"},
            {**ENV, "PI_FORGE_REPOSITORY": "pi-forge"},
            {**ENV, "PI_FORGE_GITHUB_API": "http://api.github.com"},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                server.Settings.from_env(env)

    def test_the_interface_must_be_on_the_subnet(self):
        self.assertEqual(server.lan(NETWORK, None), ipaddress.IPv4Network("192.168.1.0/24"))
        self.assertEqual(server.lan(NETWORK, ipaddress.IPv4Network("192.168.1.0/24")), NETWORK.network)
        with self.assertRaises(RuntimeError):
            server.lan(NETWORK, ipaddress.IPv4Network("192.168.0.0/24"))
        with self.assertRaises(RuntimeError):
            server.lan(NETWORK, ipaddress.IPv4Network("192.168.0.0/16"))


class DnsmasqConfigTest(unittest.TestCase):
    def config(self):
        return dnsmasq_config.config(NETWORK, Path("/x/tftp"), Path("/x/run"), Path("/x/run/install-hosts")).splitlines()

    def test_proxy_dhcp_and_tftp_on_the_interface_only(self):
        lines = self.config()
        for line in (
            "port=0",
            "listen-address=192.168.1.23",
            "bind-interfaces",
            "dhcp-range=192.168.1.0,proxy",
            'pxe-service=tag:pi-forge-install,0,"Raspberry Pi Boot"',
            "enable-tftp",
            "tftp-root=/x/tftp",
            "pid-file=",
            "dhcp-leasefile=/x/run/dnsmasq.leases",
            "dhcp-hostsfile=/x/run/install-hosts",
            "dhcp-ignore=tag:!pi-forge-install",
        ):
            self.assertIn(line, lines)
        # It never hands out addresses of its own.
        self.assertEqual([line for line in lines if line.startswith("dhcp-range=")], ["dhcp-range=192.168.1.0,proxy"])

    def test_only_the_listed_devices_get_the_boot_server(self):
        # The devices are in the hosts file, never in the configuration.
        lines = self.config()
        self.assertFalse([line for line in lines if line.startswith("dhcp-host=")])
        self.assertEqual(dnsmasq_config.hosts_lines(()), "")
        self.assertEqual(
            dnsmasq_config.hosts_lines(("dc:a6:32:00:00:01", "dc:a6:32:00:00:02")),
            "dc:a6:32:00:00:01,set:pi-forge-install\ndc:a6:32:00:00:02,set:pi-forge-install\n",
        )
        # Every pxe-service needs the tag, so untagged devices get nothing.
        self.assertTrue(all("tag:pi-forge-install" in line for line in lines if line.startswith("pxe-service=")))


class HostsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.logs = []
        self.hosts = dnsmasq_config.Hosts(Path(temp.name) / "install-hosts", lambda event, **f: self.logs.append(event))

    def test_dnsmasq_rereads_the_file_when_it_changes(self):
        reloads = []
        self.hosts.set(())
        self.hosts.started(lambda: reloads.append(1))
        self.assertFalse(self.hosts.set(()))
        self.assertEqual(reloads, [])
        self.assertTrue(self.hosts.set(("dc:a6:32:00:00:02", "dc:a6:32:00:00:01")))
        self.assertEqual(self.hosts.path.read_text(),
                         "dc:a6:32:00:00:01,set:pi-forge-install\ndc:a6:32:00:00:02,set:pi-forge-install\n")
        self.assertEqual(reloads, [1])
        self.assertFalse(self.hosts.set(("dc:a6:32:00:00:01", "dc:a6:32:00:00:02")))
        self.assertEqual(reloads, [1])

    def test_a_failed_reload_is_logged_and_tried_again(self):
        attempts = []

        def reload():
            attempts.append(1)
            if len(attempts) == 1:
                raise PermissionError("Operation not permitted")

        self.hosts.set(())
        self.hosts.started(reload)
        self.hosts.set(("dc:a6:32:00:00:01",))
        self.assertEqual(self.logs, ["reload-failed"])
        # The next call signals again, although nothing changed.
        self.assertFalse(self.hosts.set(("dc:a6:32:00:00:01",)))
        self.assertEqual(len(attempts), 2)
        self.hosts.set(("dc:a6:32:00:00:01",))
        self.assertEqual(len(attempts), 2)


class TftpRootTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = server.Settings.from_env({
            **ENV, "PI_FORGE_INSTALLER_DIR": str(self.root / "installer"), "PI_FORGE_TFTP_ROOT": str(self.root / "tftp"),
        })

    def test_copies_the_installer_and_names_this_server(self):
        installer = self.root / "installer"
        (installer / "overlays").mkdir(parents=True)
        (installer / "start4.elf").write_bytes(b"elf")
        (installer / "overlays" / "x.dtbo").write_bytes(b"dtbo")
        (installer / "cmdline.txt").write_text("console=tty1 pi_forge.server=old:1\n")
        tftp = self.root / "tftp"
        tftp.mkdir()
        (tftp / "stale").write_text("left from an earlier start", encoding="utf-8")
        server.prepare_tftp_root(self.settings, "192.168.1.23")
        self.assertEqual(
            sorted(str(path.relative_to(tftp)) for path in tftp.rglob("*")),
            ["cmdline.txt", "overlays", "overlays/x.dtbo", "start4.elf"],
        )
        self.assertEqual((tftp / "cmdline.txt").read_text(), "console=tty1 pi_forge.server=192.168.1.23:8067\n")
        self.assertEqual((tftp / "start4.elf").stat().st_mode & 0o777, 0o644)

    def test_without_an_installer_it_still_starts(self):
        _, lines = quiet(server.prepare_tftp_root, self.settings, "10.0.0.2")
        self.assertEqual(lines[0]["event"], "installer-missing")
        self.assertEqual((self.root / "tftp" / "cmdline.txt").read_text(), "pi_forge.server=10.0.0.2:8067\n")


class DeviceSettingsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.settings = server.DeviceSettings(self.directory)

    def mount(self, text, generation):
        """What the kubelet does for a Secret update: a new directory, then ..data swapped to it."""
        version = self.directory / f"..2026_12_30_0{generation}"
        version.mkdir()
        (version / "devices.yaml").write_text(text, encoding="utf-8")
        link = self.directory / "..data_tmp"
        link.symlink_to(version.name)
        link.replace(self.directory / "..data")
        if not (self.directory / "devices.yaml").is_symlink():
            (self.directory / "devices.yaml").symlink_to("..data/devices.yaml")

    def test_a_missing_secret_is_no_devices(self):
        snapshot, lines = quiet(self.settings.read)
        self.assertEqual((snapshot.state, snapshot.devices, snapshot.summaries), ("missing", {}, {}))
        self.assertEqual(lines, [{"time": lines[0]["time"], "event": "settings", "devices": [], "secret": False}])
        self.assertEqual(quiet(self.settings.read), (None, []))

    def test_changes_are_read_without_a_restart(self):
        self.mount(EXAMPLE, 1)
        snapshot, lines = quiet(self.settings.read)
        self.assertEqual(snapshot.state, "valid")
        self.assertEqual(sorted(snapshot.devices), ["dc:a6:32:00:00:01", "dc:a6:32:00:00:02"])
        self.assertEqual(lines[0]["devices"], ["dc:a6:32:00:00:01", "dc:a6:32:00:00:02"])
        self.assertEqual(quiet(self.settings.read), (None, []))
        self.mount(EXAMPLE.replace("placeholder-token-000000000001", "a-new-token-for-device-1"), 2)
        snapshot, _ = quiet(self.settings.read)
        self.assertEqual(snapshot.devices["dc:a6:32:00:00:01"].install_token, "a-new-token-for-device-1")

    def test_invalid_settings_are_no_devices_and_logged_without_values(self):
        self.mount(EXAMPLE.replace('password: "example-passphrase"', 'password: "short"'), 1)
        snapshot, lines = quiet(self.settings.read)
        self.assertEqual((snapshot.state, snapshot.devices), ("invalid", {}))
        # The defaults are broken: neither device is valid.
        self.assertEqual([summary.valid for summary in snapshot.summaries.values()], [False, False])
        self.assertEqual(lines[0]["event"], "settings-invalid")
        self.assertIn("wifi.password", lines[0]["errors"][0])
        self.assertNotIn("short", json.dumps(lines))
        self.mount("{", 2)
        snapshot, _ = quiet(self.settings.read)
        self.assertEqual((snapshot.state, snapshot.summaries), ("invalid", {}))


class WatchTest(unittest.TestCase):
    def test_reads_the_record_and_the_settings(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        (directory / "devices.yaml").write_text(EXAMPLE, encoding="utf-8")
        fakes = fake_services.Fakes()
        fakes.add_configmap("netinstall-installed")
        fakes.kube_failures = 1
        fakes_server = fake_services.start(fakes)
        self.addCleanup(fake_services.stop, fakes_server)
        (directory / "token").write_text(fake_services.TOKEN)
        kube = Kubernetes(fakes.base_url, directory / "token", None, fake_services.NAMESPACE)
        hosts = dnsmasq_config.Hosts(directory / "install-hosts", server.log)
        # As serve() starts: nobody, until the record is read.
        hosts.set(())
        installs = Installs(InstallRecord(kube, "netinstall-installed", server.log), hosts, server.log,
                            Releases(GitHub(fakes.base_url, "NNTin/pi-forge")))
        cache = ImageCache(directory / "images", 1 << 20, None, server.log)
        cache.wipe()
        stopping = threading.Event()
        stopping.set()
        fakes.add_configmap(VIEW)
        view = DevicesView(kube, VIEW, server.log)
        settings = server.DeviceSettings(directory)
        # The first round cannot read the record: nobody gets an answer.
        rollouts = RolloutsSecret(kube, ROLLOUTS, server.log)
        fakes.add_configmap("netinstall-agents")
        device_api = DeviceApi(AgentRecord(kube, "netinstall-agents", server.log),
                               Approvals(kube, "netinstall-approvals", server.log), installs, server.log)
        _, lines = quiet(server.watch, settings, rollouts, installs, view, device_api, cache, stopping)
        self.assertEqual([line["event"] for line in lines],
                         ["record-unavailable", "settings", "rollouts", "devices-view", "approvals"])
        self.assertEqual(hosts.path.read_text(), "")
        _, lines = quiet(server.watch, settings, rollouts, installs, view, device_api, cache, stopping)
        self.assertEqual([line["event"] for line in lines], ["answering", "record"])
        self.assertEqual(lines[0]["devices"], ["dc:a6:32:00:00:01", "dc:a6:32:00:00:02"])
        self.assertEqual(sorted(fakes.configmaps[VIEW]["data"]), ["dc-a6-32-00-00-01", "dc-a6-32-00-00-02", "settings"])


class Rounds:
    """A stopping event for watch(): runs between(round) after each round, and stops after the last."""

    def __init__(self, between):
        self.between, self.round = between, 0

    def wait(self, _interval):
        self.round += 1
        return self.between(self.round)


class WatchRecordTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        (directory / "devices.yaml").write_text(EXAMPLE, encoding="utf-8")
        self.fakes = fake_services.Fakes()
        self.fakes.add_configmap("netinstall-installed")
        # An entry someone broke by hand.
        self.fakes.configmaps["netinstall-installed"]["data"] = {"dc-a6-32-00-00-01": "{"}
        fakes_server = fake_services.start(self.fakes)
        self.addCleanup(fake_services.stop, fakes_server)
        (directory / "token").write_text(fake_services.TOKEN)
        kube = Kubernetes(self.fakes.base_url, directory / "token", None, fake_services.NAMESPACE)
        self.hosts = dnsmasq_config.Hosts(directory / "install-hosts", server.log)
        self.hosts.set(())
        self.installs = Installs(InstallRecord(kube, "netinstall-installed", server.log), self.hosts, server.log,
                                 Releases(GitHub(self.fakes.base_url, "NNTin/pi-forge")))
        self.cache = ImageCache(directory / "images", 1 << 20, None, server.log)
        self.cache.wipe()
        self.fakes.add_configmap(VIEW)
        self.view = DevicesView(kube, VIEW, server.log)
        self.rollouts = RolloutsSecret(kube, ROLLOUTS, server.log)
        self.fakes.add_configmap("netinstall-agents")
        self.device_api = DeviceApi(AgentRecord(kube, "netinstall-agents", server.log),
                                    Approvals(kube, "netinstall-approvals", server.log), self.installs, server.log)
        self.settings = server.DeviceSettings(directory)
        self.directory = directory
        self.now = 0

    def watch(self, between):
        return quiet(server.watch, self.settings, self.rollouts, self.installs, self.view, self.device_api,
                     self.cache, Rounds(between), 5, 30, lambda: self.now)[1]

    def view_data(self):
        return {key: json.loads(value) for key, value in self.fakes.configmaps[VIEW].get("data", {}).items()}

    def test_the_view_follows_the_settings_without_a_restart(self):
        views = []

        def between(round):
            views.append(self.view_data())
            if round == 1:
                (self.directory / "devices.yaml").write_text(
                    EXAMPLE.replace("hostname: pi-forge-example-2", "hostname: pi-forge-renamed")
                    .replace("    disk: usb\n", "    disk: usb\n    agent: {enabled: true}\n"), encoding="utf-8")
            elif round == 2:
                (self.directory / "devices.yaml").unlink()
            return round == 3

        lines = self.watch(between)
        self.assertEqual(views[0]["settings"], {"state": "valid", "devices": 2})
        self.assertEqual(views[0]["dc-a6-32-00-00-02"], {
            "hostname": "pi-forge-example-2", "image": "pi-forge-emeet", "channel": "nightly", "disk": "usb",
            "agent": False, "valid": True, "timezone": "Europe/Berlin", "keyboard": "de", "user": {"name": "pi-forge"},
            "passwordless_sudo": True, "ssh": {"enabled": True, "password_authentication": False}, "wifi": None,
            "interfaces": {"i2c": True, "spi": False, "onewire": False, "serial": "disabled", "usb_gadget": False},
            "password_set": False, "wifi_passphrase_set": False,
            "ssh_key_fingerprints": ["SHA256:kmYcvdi2GkPeWxB6XLjrZB8JHsy2Hm8luHMFp9GMvqk"]})
        self.assertEqual(views[1]["dc-a6-32-00-00-02"]["hostname"], "pi-forge-renamed")
        self.assertTrue(views[1]["dc-a6-32-00-00-02"]["agent"])
        self.assertEqual(views[2], {"settings": {"state": "missing", "devices": 0}})
        self.assertEqual(len([line for line in lines if line["event"] == "devices-view"]), 3)

    def test_a_rollout_arms_in_the_next_round(self):
        # Device 1 is installed with its settings.
        digest = hashlib.sha256(b"placeholder-token-000000000001").hexdigest()
        self.fakes.configmaps["netinstall-installed"]["data"] = {
            "dc-a6-32-00-00-01": json.dumps({"token_sha256": digest, "attempts": 1, "done": True})}
        rollout = json.dumps({"image": "pi-forge-emeet", "channel": "nightly",
                              "install_token": "rollout-token-SECRET-0000001"}).encode()
        # The release the rollout installs, which requires a login password.
        self.fakes.releases = [fake_services.pi_forge_release("nightly", {"pi-forge-emeet.img.xz": b"emeet"})]
        (self.directory / "devices.yaml").write_text(with_password(EXAMPLE), encoding="utf-8")
        answered = []

        def between(round):
            answered.append(self.hosts.path.read_text().splitlines())
            if round == 1:
                self.fakes.set_secret(ROLLOUTS, {"dc-a6-32-00-00-01": rollout})
            elif round == 2:
                # The API fails: the rollout read last stays in use.
                self.fakes.kube_failures = 1
            return round == 3

        lines = self.watch(between)
        self.assertEqual(answered[0], ["dc:a6:32:00:00:02,set:pi-forge-install"])
        self.assertEqual(answered[1], ["dc:a6:32:00:00:01,set:pi-forge-install", "dc:a6:32:00:00:02,set:pi-forge-install"])
        self.assertEqual(answered[2], answered[1])
        self.assertEqual(self.installs.rollout_state("dc:a6:32:00:00:01"), "armed")
        self.assertEqual(self.installs.devices["dc:a6:32:00:00:01"].image.name, "pi-forge-emeet")
        self.assertEqual([line["event"] for line in lines if line["event"].startswith("rollout")],
                         ["rollouts", "rollouts", "rollout", "rollouts-unavailable"])
        self.assertNotIn("rollout-token-SECRET", json.dumps(lines))

    def test_approvals_are_read_without_a_restart(self):
        approvals = []

        def between(round):
            approvals.append(self.device_api.approvals)
            if round == 1:
                self.fakes.add_configmap("netinstall-approvals")
                self.fakes.configmaps["netinstall-approvals"]["data"] = {"a" * 64: "approved", "b" * 64: "rejected"}
            return round == 2

        lines = self.watch(between)
        self.assertEqual(approvals, [{}, {"a" * 64: "approved", "b" * 64: "rejected"}])
        self.assertTrue(self.device_api.agents.loaded)
        self.assertEqual([line for line in lines if line["event"] == "approvals"][-1]["rejected"], 1)

    def test_a_release_check_that_fails_leaves_the_rest_of_the_round(self):
        # pi-forge#116: an unexpected exception of check_releases is logged
        # once, by its class, and the view, the agents and the approvals are
        # still read and written that round.
        def check_releases():
            raise RuntimeError("a text that may hold a value: SECRET")

        self.installs.check_releases = check_releases
        self.fakes.add_configmap("netinstall-approvals")
        self.fakes.configmaps["netinstall-approvals"]["data"] = {"a" * 64: "approved"}
        lines = self.watch(lambda round: round == 2)
        # Two rounds, one line.
        failed = [{name: value for name, value in line.items() if name != "time"}
                  for line in lines if line["event"].startswith("releases")]
        self.assertEqual(failed, [{"event": "releases-failed", "error": "RuntimeError"}])
        self.assertNotIn("watch-failed", [line["event"] for line in lines])
        self.assertNotIn("SECRET", json.dumps(lines))
        self.assertEqual(sorted(self.view_data()), ["dc-a6-32-00-00-01", "dc-a6-32-00-00-02", "settings"])
        self.assertTrue(self.device_api.agents.loaded)
        self.assertEqual(self.device_api.approvals, {"a" * 64: "approved"})

    def test_a_view_someone_else_cleared_is_written_again(self):
        views = []

        def between(round):
            views.append(self.view_data())
            if round == 1:
                # Cleared from outside; the next check is with the record's
                # next read, 30 s on.
                self.fakes.configmaps[VIEW]["data"] = {}
                self.now += 5
            elif round == 2:
                self.now += 25
            return round == 3

        lines = self.watch(between)
        self.assertEqual(views[0]["settings"], {"state": "valid", "devices": 2})
        self.assertEqual(views[1], {})
        self.assertEqual(views[2], views[0])
        self.assertEqual(len([line for line in lines if line["event"] == "devices-view"]), 2)

    def test_a_view_that_cannot_be_written_is_tried_again(self):
        self.fakes.configmaps[VIEW]["data"] = {}

        def between(round):
            if round == 1:
                self.assertEqual(self.view_data(), {})
                # Fails once more: logged once.
                self.fakes.kube_failures = 3
            return round == 3

        # The first round reads neither the record nor the rollouts, nor the view.
        self.fakes.kube_failures = 3
        lines = self.watch(between)
        events = [line["event"] for line in lines if line["event"].startswith("devices-view")]
        self.assertEqual(events, ["devices-view-unavailable", "devices-view"])
        self.assertEqual(self.view_data()["settings"], {"state": "valid", "devices": 2})

    def test_an_edit_of_the_record_takes_effect_without_a_restart(self):
        answered = []

        def between(round):
            answered.append(self.hosts.path.read_text())
            if round == 1:
                # Fixed by removing the entry; the next read is due 30 s on.
                del self.fakes.configmaps["netinstall-installed"]["data"]["dc-a6-32-00-00-01"]
                self.now += 5
            elif round == 2:
                self.now += 25
            return round == 3

        lines = self.watch(between)
        self.assertEqual(answered[0], "dc:a6:32:00:00:02,set:pi-forge-install\n")
        # Not read again before 30 s.
        self.assertEqual(answered[1], answered[0])
        self.assertEqual(answered[2], "dc:a6:32:00:00:01,set:pi-forge-install\ndc:a6:32:00:00:02,set:pi-forge-install\n")
        records = [line for line in lines if line["event"] == "record"]
        self.assertEqual([record["invalid"] for record in records], [["dc:a6:32:00:00:01"], []])

    def test_an_unchanged_record_is_logged_once_and_a_failed_read_keeps_it(self):
        self.fakes.configmaps["netinstall-installed"]["data"] = {}

        def between(round):
            self.now += 30
            if round == 2:
                self.fakes.kube_failures = 1
            return round == 4

        lines = self.watch(between)
        self.assertEqual([line["event"] for line in lines if line["event"].startswith("record")],
                         ["record", "record-unavailable"])
        self.assertEqual(len(self.hosts.path.read_text().splitlines()), 2)


class KubernetesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.account = Path(temp.name)
        (self.account / "token").write_text(fake_services.TOKEN + "\n")
        (self.account / "namespace").write_text("pi-forge")
        self.fakes = fake_services.Fakes()
        self.fakes.add_configmap("netinstall-installed")
        fakes_server = fake_services.start(self.fakes)
        self.addCleanup(fake_services.stop, fakes_server)
        self.kube = Kubernetes(self.fakes.base_url, self.account / "token", None, "pi-forge")

    def test_get_and_replace(self):
        configmap = self.kube.get_configmap("netinstall-installed")
        configmap["data"] = {"a": "b"}
        stored = self.kube.replace_configmap(configmap)
        self.assertEqual(stored["metadata"]["resourceVersion"], "2")
        self.assertEqual(self.fakes.configmaps["netinstall-installed"]["data"], {"a": "b"})
        # The old resourceVersion conflicts.
        with self.assertRaises(Conflict):
            self.kube.replace_configmap(configmap)

    def test_get_a_secret(self):
        self.fakes.set_secret("netinstall-rollouts", {"a": b"b"})
        self.assertEqual(self.kube.get_secret("netinstall-rollouts")["data"], {"a": "Yg=="})
        with self.assertRaises(KubernetesError) as error:
            self.kube.get_secret("other")
        self.assertEqual(error.exception.status, 404)

    def test_replace_a_secret(self):
        self.fakes.set_secret("netinstall-rollouts", {})
        secret = self.kube.get_secret("netinstall-rollouts")
        secret["data"] = {"a": "Yg=="}
        stored = self.kube.replace_secret(secret)
        self.assertEqual(stored["metadata"]["resourceVersion"], "2")
        self.assertEqual(self.fakes.secrets["netinstall-rollouts"]["data"], {"a": "Yg=="})
        # The old resourceVersion conflicts.
        with self.assertRaises(Conflict):
            self.kube.replace_secret(secret)

    def test_errors(self):
        with self.assertRaises(KubernetesError) as error:
            self.kube.get_configmap("other")
        self.assertEqual(error.exception.status, 404)
        self.assertIn("not found", str(error.exception))
        (self.account / "token").write_text("expired")
        with self.assertRaises(KubernetesError) as error:
            self.kube.get_configmap("netinstall-installed")
        self.assertEqual(error.exception.status, 401)
        with self.assertRaises(KubernetesError) as error:
            Kubernetes("http://127.0.0.1:9", self.account / "token", None, "pi-forge").get_configmap("x")
        self.assertIsNone(error.exception.status)

    def test_in_cluster(self):
        (self.account / "ca.crt").write_text("")
        with self.assertRaises(RuntimeError):
            Kubernetes.in_cluster({}, self.account)
        with self.assertRaises(RuntimeError):
            Kubernetes.in_cluster({"KUBERNETES_SERVICE_HOST": "10.43.0.1", "KUBERNETES_SERVICE_PORT": "443"},
                                  self.account / "absent")


class DockerfileTest(unittest.TestCase):
    def test_the_image_has_every_module_of_the_server(self):
        server_dir = Path(__file__).resolve().parent
        copied = {"server": set(), "shared": set()}
        lines = (server_dir / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
        for line in lines:
            if line.startswith("COPY "):
                words = line.split()
                source = "shared" if "--from=shared" in words else "server"
                copied[source] |= {word for word in words if word.endswith(".py")}
        # The fakes are for tests only, never part of the image.
        modules = {path.name for path in server_dir.glob("*.py")
                   if not path.name.startswith("test_") and path.name not in ("fake_services.py", "fake_device_api.py")}
        self.assertEqual(copied["server"], modules)
        # What the server imports from shared/, which must exist there.
        self.assertEqual(copied["shared"], {"netinstall_devices.py", "imager_cloudinit.py", "imager_settings.py"})
        for name in copied["shared"]:
            self.assertTrue((ROOT / "shared" / name).is_file(), name)


class InterfaceTest(unittest.TestCase):
    def test_reads_the_address_and_prefix(self):
        self.assertEqual(server.interface_network("lo"), ipaddress.IPv4Interface("127.0.0.1/8"))

    def test_an_interface_without_ipv4_fails(self):
        with self.assertRaises(RuntimeError):
            server.interface_network("pi-forge-none")


if __name__ == "__main__":
    unittest.main()
