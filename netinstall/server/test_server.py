"""netinstall/server/pi_forge_netinstall.py: the spike's network install server."""
from contextlib import redirect_stderr, redirect_stdout
import io
import ipaddress
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import pi_forge_netinstall as server

NETWORK = ipaddress.IPv4Interface("192.168.1.23/24")


def settings(root, **changes):
    values = {
        "interface": "enp89s0",
        "http_port": 8067,
        "stub_macs": (),
        "stub_after": "poweroff",
        "stub_dir": root / "stub",
        "tftp_root": root / "tftp",
        "run_dir": root / "run",
        "devices": root / "devices",
    }
    values.update(changes)
    return server.Settings(**values)


class SettingsTest(unittest.TestCase):
    def test_reads_the_environment_of_the_chart(self):
        got = server.Settings.from_env(
            {
                "PI_FORGE_INTERFACE": "enp89s0",
                "PI_FORGE_HTTP_PORT": "8067",
                "PI_FORGE_STUB_MACS": "DC:A6:32:00:00:01, dc-a6-32-00-00-02 dc:a6:32:00:00:01",
                "PI_FORGE_TFTP_ROOT": "/srv/tftp",
            }
        )
        self.assertEqual(got.interface, "enp89s0")
        self.assertEqual(got.http_port, 8067)
        self.assertEqual(got.stub_macs, ("dc:a6:32:00:00:01", "dc:a6:32:00:00:02"))
        self.assertEqual(got.tftp_root, Path("/srv/tftp"))
        self.assertEqual(got.stub_after, "poweroff")
        self.assertEqual(server.Settings.from_env({"PI_FORGE_INTERFACE": "eth0", "PI_FORGE_STUB_AFTER": "reboot"}).stub_after, "reboot")

    def test_nobody_gets_the_stub_by_default(self):
        self.assertEqual(server.Settings.from_env({"PI_FORGE_INTERFACE": "eth0"}).stub_macs, ())

    def test_invalid_values_fail(self):
        for env in (
            {},
            {"PI_FORGE_INTERFACE": "eth0; reboot"},
            {"PI_FORGE_INTERFACE": "eth0", "PI_FORGE_HTTP_PORT": "http"},
            {"PI_FORGE_INTERFACE": "eth0", "PI_FORGE_HTTP_PORT": "70000"},
            {"PI_FORGE_INTERFACE": "eth0", "PI_FORGE_STUB_MACS": "dc:a6:32:00:00"},
            {"PI_FORGE_INTERFACE": "eth0", "PI_FORGE_STUB_MACS": "dc:a6:32:00:00:01\ndhcp-range=x"},
            {"PI_FORGE_INTERFACE": "eth0", "PI_FORGE_STUB_AFTER": "halt"},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                server.Settings.from_env(env)


class DnsmasqConfigTest(unittest.TestCase):
    def config(self, **changes):
        return server.dnsmasq_config(settings(Path("/x"), **changes), NETWORK).splitlines()

    def test_proxy_dhcp_and_tftp_on_the_interface_only(self):
        lines = self.config()
        for line in (
            "port=0",
            "listen-address=192.168.1.23",
            "bind-interfaces",
            "dhcp-range=192.168.1.0,proxy",
            'pxe-service=tag:pi-forge-stub,0,"Raspberry Pi Boot"',
            "enable-tftp",
            "tftp-root=/x/tftp",
            "pid-file=",
            "dhcp-leasefile=/x/run/dnsmasq.leases",
            "dhcp-hostsfile=/x/run/stub-hosts",
            "dhcp-ignore=tag:!pi-forge-stub",
        ):
            self.assertIn(line, lines)
        # It never hands out addresses of its own.
        self.assertEqual([line for line in lines if line.startswith("dhcp-range=")], ["dhcp-range=192.168.1.0,proxy"])

    def test_only_the_listed_devices_get_the_boot_server(self):
        # The devices are in the hosts file, never in the configuration.
        self.assertFalse([line for line in self.config() if line.startswith("dhcp-host=")])
        self.assertEqual(server.hosts_lines(()), "")
        self.assertEqual(
            server.hosts_lines(("dc:a6:32:00:00:01", "dc:a6:32:00:00:02")),
            "dc:a6:32:00:00:01,set:pi-forge-stub\ndc:a6:32:00:00:02,set:pi-forge-stub\n",
        )
        # Every pxe-service needs the tag, so untagged devices get nothing.
        lines = self.config()
        self.assertTrue(all("tag:pi-forge-stub" in line for line in lines if line.startswith("pxe-service=")))


class PendingTest(unittest.TestCase):
    def test_a_device_gets_the_stub_once(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "stub-hosts"
            reloads = []
            pending = server.Pending(path, ("dc:a6:32:00:00:01", "dc:a6:32:00:00:02"), lambda: reloads.append(1))
            pending.write()
            self.assertTrue(pending.done("dc:a6:32:00:00:01"))
            self.assertEqual(path.read_text(), "dc:a6:32:00:00:02,set:pi-forge-stub\n")
            self.assertEqual(reloads, [1])
            # A second report, or one from a device that was never listed,
            # changes nothing.
            self.assertFalse(pending.done("dc:a6:32:00:00:01"))
            self.assertFalse(pending.done("dc:a6:32:00:00:09"))
            self.assertEqual(reloads, [1])

    def test_a_failed_reload_is_logged(self):
        with tempfile.TemporaryDirectory() as temp:
            def reload():
                raise PermissionError("Operation not permitted")

            pending = server.Pending(Path(temp) / "stub-hosts", ("dc:a6:32:00:00:01",), reload)
            with redirect_stdout(io.StringIO()) as out:
                self.assertTrue(pending.done("dc:a6:32:00:00:01"))
            self.assertIn('"event": "reload-failed"', out.getvalue())


class TftpRootTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_copies_the_stub_and_names_this_server(self):
        stub = self.root / "stub"
        (stub / "overlays").mkdir(parents=True)
        (stub / "start4.elf").write_bytes(b"elf")
        (stub / "overlays" / "x.dtbo").write_bytes(b"dtbo")
        (stub / "cmdline.txt").write_text("console=tty1 pi_forge.server=old:1\n", encoding="utf-8")
        tftp = self.root / "tftp"
        tftp.mkdir()
        (tftp / "stale").write_text("left from an earlier start", encoding="utf-8")
        server.prepare_tftp_root(settings(self.root), "192.168.1.23")
        self.assertEqual(
            sorted(str(path.relative_to(tftp)) for path in tftp.rglob("*")),
            ["cmdline.txt", "overlays", "overlays/x.dtbo", "start4.elf"],
        )
        self.assertEqual(
            (tftp / "cmdline.txt").read_text(), "console=tty1 pi_forge.server=192.168.1.23:8067 pi_forge.after=poweroff\n"
        )
        self.assertEqual((tftp / "start4.elf").stat().st_mode & 0o777, 0o644)

    def test_without_a_stub_it_still_starts(self):
        with redirect_stdout(io.StringIO()) as out:
            server.prepare_tftp_root(settings(self.root), "10.0.0.2")
        self.assertIn('"event": "stub-missing"', out.getvalue())
        self.assertEqual(
            (self.root / "tftp" / "cmdline.txt").read_text(), "pi_forge.server=10.0.0.2:8067 pi_forge.after=poweroff\n"
        )

    def test_the_stub_may_reboot(self):
        server.prepare_tftp_root(settings(self.root, stub_after="reboot"), "10.0.0.2")
        self.assertIn(" pi_forge.after=reboot\n", (self.root / "tftp" / "cmdline.txt").read_text())


class DevicesTest(unittest.TestCase):
    def test_a_missing_optional_secret_is_not_the_secret(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            self.assertFalse(server.has_devices(directory / "absent"))
            # What the kubelet mounts for an optional Secret that does not exist.
            (directory / "..2026_12_29_14_07_15.609411023").mkdir()
            (directory / "..data").symlink_to("..2026_12_29_14_07_15.609411023")
            self.assertFalse(server.has_devices(directory))
            (directory / "devices.yaml").write_text("{}\n", encoding="utf-8")
            self.assertTrue(server.has_devices(directory))


class StubReportTest(unittest.TestCase):
    def test_reads_the_stub_uptime(self):
        self.assertEqual(
            server.stub_report("serial=abcdef01&mac=dc:a6:32:00:00:01&uptime=4.21", "10.0.0.5")["uptime"], 4.21
        )

    def test_reads_serial_and_mac(self):
        self.assertEqual(
            server.stub_report("serial=10000000ABCDEF01&mac=DC:A6:32:00:00:01", "192.168.1.50"),
            {"serial": "10000000abcdef01", "mac": "dc:a6:32:00:00:01", "client": "192.168.1.50"},
        )

    def test_invalid_reports_are_refused(self):
        for query in (
            "",
            "serial=abcdef01",
            "mac=dc:a6:32:00:00:01",
            "serial=xyz&mac=dc:a6:32:00:00:01",
            "serial=abcdef01&mac=dc:a6:32:00:00:01&uptime=soon",
        ):
            with self.subTest(query=query):
                self.assertIsNone(server.stub_report(query, "192.168.1.50"))


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.healthy = True
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.reloads = []
        self.pending = server.Pending(Path(temp.name) / "stub-hosts", ("dc:a6:32:00:00:01",), lambda: self.reloads.append(1))
        self.pending.write()
        handler = type(
            "TestHandler", (server.Handler,), {"healthy": staticmethod(lambda: self.healthy), "pending": self.pending}
        )
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(self.httpd.server_close)
        thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def get(self, path):
        out = io.StringIO()
        with redirect_stdout(out):
            try:
                with urllib.request.urlopen(self.base + path, timeout=5) as response:
                    status = response.status
            except urllib.error.HTTPError as error:
                status = error.code
        return status, [json.loads(line) for line in out.getvalue().splitlines()]

    def test_health_follows_dnsmasq(self):
        self.assertEqual(self.get("/healthz"), (200, []))
        self.healthy = False
        self.assertEqual(self.get("/healthz")[0], 503)

    def test_stub_up_is_logged(self):
        status, lines = self.get("/stub-up?serial=10000000abcdef01&mac=dc:a6:32:00:00:01")
        self.assertEqual(status, 204)
        report = [line for line in lines if line["event"] == "stub-up"]
        self.assertEqual(len(report), 1)
        self.assertEqual(report[0]["serial"], "10000000abcdef01")
        self.assertEqual(report[0]["mac"], "dc:a6:32:00:00:01")
        self.assertEqual(report[0]["client"], "127.0.0.1")

    def test_the_pod_stops_answering_a_device_after_its_stub_up(self):
        query = "/stub-up?serial=10000000abcdef01&mac=dc:a6:32:00:00:01&uptime=3.5"
        status, lines = self.get(query)
        self.assertEqual(status, 204)
        events = [line["event"] for line in lines]
        self.assertEqual(events[:2], ["stub-up", "stub-done"])
        self.assertEqual(lines[0]["uptime"], 3.5)
        self.assertEqual(lines[1]["answering"], [])
        self.assertEqual(self.pending.path.read_text(), "")
        self.assertEqual(self.reloads, [1])
        # A second report is logged but changes nothing.
        status, lines = self.get(query)
        self.assertEqual(status, 204)
        self.assertNotIn("stub-done", [line["event"] for line in lines])
        self.assertEqual(self.reloads, [1])

    def test_invalid_and_unknown_requests(self):
        status, lines = self.get("/stub-up?serial=nope")
        self.assertEqual(status, 400)
        self.assertEqual(lines[0]["event"], "stub-up-invalid")
        self.assertEqual(self.get("/devices")[0], 404)

    def test_a_malformed_request_line_is_logged_as_json(self):
        # Any LAN client can send one. The server fails such a request before
        # it has a path, and must log it as JSON, without a traceback.
        for request, status in ((b"GET / HTTP/9.9\r\n\r\n", b" 505 "), (b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\n\r\n", b" 414 ")):
            with self.subTest(status=status):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    with socket.create_connection(self.httpd.server_address, timeout=5) as sock:
                        sock.sendall(request)
                        reply = sock.recv(4096)
                self.assertIn(status, reply.split(b"\r\n", 1)[0])
                self.assertEqual(err.getvalue(), "")
                lines = [json.loads(line) for line in out.getvalue().splitlines()]
                self.assertEqual([line["event"] for line in lines], ["http-error", "http"])
                self.assertIn(status.strip().decode(), lines[0]["error"])
                self.assertIn(status.strip().decode(), lines[1]["request"])
        # The server still answers.
        self.assertEqual(self.get("/healthz"), (200, []))


class InterfaceTest(unittest.TestCase):
    def test_reads_the_address_and_prefix(self):
        self.assertEqual(server.interface_network("lo"), ipaddress.IPv4Interface("127.0.0.1/8"))

    def test_an_interface_without_ipv4_fails(self):
        with self.assertRaises(RuntimeError):
            server.interface_network("pi-forge-none")


if __name__ == "__main__":
    unittest.main()
