"""control_web: the identity headers and the group, CSRF, the pages and the
rollout flow over HTTP, and that no answer and no log line holds a secret."""
import http.client
import json
import re
import threading
import unittest
import unittest.mock
from dataclasses import replace
from urllib.parse import urlencode

from test_control_state import (  # sets the path
    DEVICE_SSH_FINGERPRINT, DEVICE_SSH_KEY, HOME_SSID, IMAGER, NAMES, ONE, OLD_ROLLOUT_TOKEN, THREE, TWO, Fixture,
    fingerprint, recorded, ssh_key, view_entry,
)

import control_web  # noqa: E402
from control_web import ADMINS, App, Csrf, Server, User  # noqa: E402
import fake_services  # noqa: E402
import imager_settings  # noqa: E402
from install_state import Entry  # noqa: E402
import libxcrypt  # noqa: E402
from releases import GitHub, ReleaseError, Releases  # noqa: E402
import rollout_form  # noqa: E402
import rollouts  # noqa: E402
from rollouts import AgentAnswer  # noqa: E402

HOST = "pi-forge.example.org"
ORIGIN = f"https://{HOST}"
GROUP = "pi-forge-admins"
POSTS = ("/rollouts/start", "/rollouts/cancel", "/keys/approve", "/keys/reject", "/keys/forget")


# How long a request's handler may take to finish after its answer.
FINISH_TIMEOUT = 10


class FinishingServer(Server):
    """The page's server, counting the connections it has finished handling.

    A handler writes its request log line after the answer, so a client that
    has read the answer may still be ahead of it (pi-forge#131). ThreadingMixIn
    calls shutdown_request in the handler's thread once the handler has
    returned, log line included.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.finished = 0
        self.finishing = threading.Condition()

    def shutdown_request(self, request):
        super().shutdown_request(request)
        with self.finishing:
            self.finished += 1
            self.finishing.notify_all()

    def wait_finished(self, count):
        """Wait until count connections are finished, or fail."""
        with self.finishing:
            if not self.finishing.wait_for(lambda: self.finished >= count, timeout=FINISH_TIMEOUT):
                raise AssertionError(f"the server finished {self.finished} of {count} requests "
                                     f"within {FINISH_TIMEOUT} seconds")


class WebFixture(Fixture):
    def start_server(self):
        self.setup()
        self.app = App(self.control, HOST, GROUP, self.log, csrf=Csrf(b"k" * 32))
        self.server = FinishingServer(("127.0.0.1", 0), self.app)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.answers = []
        self.connections = 0

    def request(self, method, path, headers=None, body=None, user="owner", groups=GROUP):
        """(status, headers, text) of a request with Authentik's headers for
        user and groups (None leaves a header out)."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        self.connections += 1
        all_headers = {}
        if user is not None:
            all_headers[control_web.USERNAME] = user
        if groups is not None:
            all_headers[control_web.GROUPS] = groups
        all_headers.update(headers or {})
        connection.request(method, path, body=body, headers=all_headers)
        response = connection.getresponse()
        text = response.read().decode()
        connection.close()
        # One request per connection (HTTP/1.0): once the server has finished
        # this one, its handler has written the request's log line.
        self.server.wait_finished(self.connections)
        self.answers.append(text)
        return response.status, dict(response.getheaders()), text

    def token(self, user="owner"):
        return self.app.csrf.token(User(user, (GROUP,)))

    def post(self, path, fields, origin=ORIGIN, csrf=None, user="owner", content_type=control_web.FORM_TYPE,
             groups=GROUP):
        form = dict(fields)
        if csrf is not False:
            form["csrf"] = csrf if csrf is not None else self.token(user)
        headers = {"Content-Type": content_type}
        if origin is not None:
            headers["Origin"] = origin
        return self.request("POST", path, headers, urlencode(form), user=user, groups=groups)


class IdentityTest(unittest.TestCase):
    """identity(): only Traefik's Authentik headers, and the group."""

    def headers(self, **values):
        message = http.client.HTTPMessage()
        for name, value in values.items():
            for item in value if isinstance(value, list) else [value]:
                message[name.replace("_", "-")] = item
        return message

    def identity(self, **values):
        return control_web.identity(self.headers(**values), GROUP)

    def refused(self, **values):
        with self.assertRaises(control_web.Refused) as refusal:
            self.identity(**values)
        self.assertEqual(refusal.exception.status, 403)

    def test_the_configured_group(self):
        user = self.identity(X_authentik_username="owner", X_authentik_groups=f"family|{GROUP}")
        self.assertEqual(user, User("owner", ("family", GROUP)))

    def test_authentik_admins(self):
        self.assertEqual(self.identity(X_authentik_username="admin", X_authentik_groups=ADMINS).name, "admin")

    def test_without_the_headers(self):
        self.refused()
        self.refused(X_authentik_username="owner")
        self.refused(X_authentik_groups=GROUP)
        self.refused(X_authentik_username="", X_authentik_groups=GROUP)
        self.refused(X_authentik_username="   ", X_authentik_groups=GROUP)

    def test_other_groups(self):
        self.refused(X_authentik_username="owner", X_authentik_groups="")
        self.refused(X_authentik_username="owner", X_authentik_groups="family")
        # Groups are whole names: no prefix, suffix or case changes.
        for groups in (f"{GROUP}-x", f"x{GROUP}", GROUP.upper(), "authentik admins", f"{GROUP},family"):
            with self.subTest(groups=groups):
                self.refused(X_authentik_username="owner", X_authentik_groups=groups)

    def test_a_header_twice_is_refused(self):
        self.refused(X_authentik_username=["owner", "admin"], X_authentik_groups=GROUP)
        self.refused(X_authentik_username="owner", X_authentik_groups=["family", GROUP])

    def test_control_characters_are_refused(self):
        self.refused(X_authentik_username="own\x1ber", X_authentik_groups=GROUP)
        self.refused(X_authentik_username="o" * 151, X_authentik_groups=GROUP)


class CsrfTest(unittest.TestCase):
    def test_a_token_is_its_user_s(self):
        csrf = Csrf(b"a" * 32)
        owner, other = User("owner", ()), User("other", ())
        self.assertTrue(csrf.check(owner, csrf.token(owner)))
        self.assertFalse(csrf.check(other, csrf.token(owner)))
        self.assertFalse(csrf.check(owner, ""))
        self.assertFalse(csrf.check(owner, None))
        # Another process's key: a restart.
        self.assertFalse(Csrf(b"b" * 32).check(owner, csrf.token(owner)))
        self.assertNotEqual(Csrf().key, Csrf().key)


class HttpTest(unittest.TestCase, WebFixture):
    def setUp(self):
        self.start_server()

    # ----------------------------------------------------------- identity

    def test_every_page_needs_the_identity(self):
        for path in ("/", "/style.css", f"/rollout?device={ONE}&image=pi-forge-emeet&channel=nightly", "/nothing"):
            for user, groups in ((None, None), ("owner", None), (None, GROUP), ("owner", "family")):
                with self.subTest(path=path, user=user, groups=groups):
                    status, _, text = self.request("GET", path, user=user, groups=groups)
                    self.assertEqual(status, 403)
                    self.assertNotIn("pi-one", text)
        for path in POSTS:
            with self.subTest(path=path):
                self.assertEqual(self.post(path, {"device": ONE}, groups="family")[0], 403)
        self.assertEqual(self.kube.writes, [])

    def test_healthz_needs_none(self):
        status, _, text = self.request("GET", "/healthz", user=None, groups=None)
        self.assertEqual((status, text), (200, "ok\n"))

    def test_admins_may(self):
        self.assertEqual(self.request("GET", "/", user="admin", groups=f"x|{ADMINS}")[0], 200)

    # --------------------------------------------------------------- CSRF

    def test_every_post_needs_the_origin(self):
        for path in POSTS:
            for origin in (None, "", f"http://{HOST}", f"https://{HOST}:443", f"https://evil.{HOST}",
                           "https://example.org", "null"):
                with self.subTest(path=path, origin=origin):
                    status, _, text = self.post(path, {"device": ONE, "fingerprint": fingerprint("pending")},
                                                origin=origin)
                    self.assertEqual(status, 403)
                    self.assertIn("does not come from this page", text)
        self.assertEqual(self.kube.writes, [])

    def test_every_post_needs_the_token(self):
        for path in POSTS:
            for csrf in (False, "", "0" * 64, self.token("other")):
                with self.subTest(path=path, csrf=csrf):
                    status, _, text = self.post(path, {"device": ONE, "fingerprint": fingerprint("pending")},
                                                csrf=csrf)
                    self.assertEqual(status, 403)
                    self.assertIn("reload the page", text)
        self.assertEqual(self.kube.writes, [])

    def test_a_token_given_twice_is_refused(self):
        body = urlencode([("fingerprint", fingerprint("pending")), ("csrf", self.token()), ("csrf", self.token())])
        status, _, _ = self.request("POST", "/keys/approve", {"Origin": ORIGIN, "Content-Type": control_web.FORM_TYPE},
                                    body)
        self.assertEqual(status, 403)

    def test_only_forms(self):
        self.assertEqual(self.post("/keys/approve", {"fingerprint": fingerprint("pending")},
                                   content_type="application/json")[0], 415)
        status, _, _ = self.request("POST", "/keys/approve", {"Origin": ORIGIN, "Content-Type": control_web.FORM_TYPE},
                                    "x" * (control_web.MAX_FORM + 1))
        self.assertEqual(status, 413)
        self.assertEqual(self.kube.writes, [])

    def test_too_many_fields(self):
        many = urlencode([("x", str(n)) for n in range(control_web.MAX_FIELDS + 1)])
        self.assertEqual(self.request("GET", f"/rollout?{many}")[0], 400)
        status, _, _ = self.request("POST", "/keys/approve", {"Origin": ORIGIN, "Content-Type": control_web.FORM_TYPE},
                                    many)
        self.assertEqual(status, 400)

    def test_an_unexpected_error_is_a_500(self):
        def broken():
            raise TypeError("SECRET detail")
        self.control.snapshot = broken
        status, _, text = self.request("GET", "/")
        self.assertEqual(status, 500)
        self.assertNotIn("SECRET", text)
        self.assertEqual(self.logs[-1]["error"], "TypeError")

    def test_methods(self):
        self.assertEqual(self.request("POST", "/", {"Origin": ORIGIN})[0], 405)
        self.assertEqual(self.request("GET", "/keys/approve")[0], 405)
        self.assertEqual(self.request("GET", "/other")[0], 404)

    def test_the_page_carries_the_user_s_token(self):
        _, _, text = self.request("GET", "/")
        self.assertIn(f'name="csrf" value="{self.token()}"', text)
        self.assertNotIn(self.token("other"), text)

    # -------------------------------------------------------------- pages

    def test_security_headers(self):
        for path in ("/", "/style.css", "/nothing"):
            _, headers, _ = self.request("GET", path)
            self.assertEqual(headers["Content-Security-Policy"], control_web.HEADERS["Content-Security-Policy"])
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
            self.assertNotIn("script-src", headers["Content-Security-Policy"])
            self.assertEqual(headers["X-Frame-Options"], "DENY")
            self.assertEqual(headers["Cache-Control"], "no-store")
            # Not no-referrer: with it, browsers send the page's own form
            # POSTs with "Origin: null", and check_origin refuses every
            # form (pi-forge#90, measured with Chromium).
            self.assertEqual(headers["Referrer-Policy"], "same-origin")

    def test_the_devices(self):
        status, _, text = self.request("GET", "/")
        self.assertEqual(status, 200)
        rows = dict(re.findall(r'<tr id="([^"]+)">(.*?)</tr>', text))
        self.assertEqual(sorted(rows), ["agent-dc-a6-32-00-00-09", "dc-a6-32-00-00-01", "dc-a6-32-00-00-02",
                                        "dc-a6-32-00-00-03"])
        one = rows["dc-a6-32-00-00-01"]
        for shown in ("pi-one", ONE, "<td>LAN</td>", "pi-forge-emeet v0.3.1", "c" * 12, "(from the agent)",
                      "<td>0xf412, network first</td>",
                      "2026-12-31T10:00:00Z", "<td>yes</td>", "Roll out…", fingerprint("one")[:16]):
            self.assertIn(shown, one)
        three = rows["dc-a6-32-00-00-03"]
        self.assertIn("no: Wi-Fi only", three)
        self.assertNotIn("Roll out", three)
        imager = rows["agent-dc-a6-32-00-00-09"]
        self.assertIn("no: not in the device settings; boot order unknown", imager)
        self.assertIn("<td>unknown</td>", imager)
        self.assertIn(IMAGER, imager)
        self.assertNotIn("Roll out", imager)
        # The pending key, to approve or reject.
        self.assertIn(fingerprint("pending"), text)
        self.assertIn('action="/keys/approve"', text)
        self.assertNotIn(fingerprint("rejected"), text)

    def test_a_stale_report_shows_the_install_record(self):
        data = self.kube.data("ConfigMap", NAMES.install_record)
        entry = Entry.from_text(data["dc-a6-32-00-00-01"])
        data["dc-a6-32-00-00-01"] = replace(entry, install=replace(
            entry.install, image="pi-forge-ao", release="nightly", finished="2026-12-31T10:30:00Z")).to_text()
        _, _, text = self.request("GET", "/")
        one = dict(re.findall(r'<tr id="([^"]+)">(.*?)</tr>', text))["dc-a6-32-00-00-01"]
        for shown in ("pi-forge-ao nightly", "(from the install record)", "<td>unknown</td><td>pi-forge-ao",
                      "</span></td><td>unknown</td>",
                      "2026-12-31T10:00:00Z (before its last install)", "no: no agent report since its last install"):
            self.assertIn(shown, one)
        for hidden in ("pi-forge-emeet v0.3.1", "<td>LAN</td>", "Roll out"):
            self.assertNotIn(hidden, one)

    def test_channels_from_github(self):
        _, _, text = self.request("GET", "/")
        self.assertIn('<option value="latest">latest</option><option value="nightly">nightly</option>'
                      '<option value="v0.3.1">v0.3.1</option><option value="v0.3.0">v0.3.0</option>', text)
        self.github.failing = True
        self.releases.expires = None
        self.releases.tags = None
        _, _, text = self.request("GET", "/")
        self.assertIn("latest or nightly only", text)
        self.assertNotIn('value="v0.3.1"', text)

    def test_the_cluster_unreadable(self):
        self.kube.failing = True
        status, _, text = self.request("GET", "/")
        self.assertEqual(status, 503)
        self.assertIn("the cluster can&#x27;t be read now", text)
        self.assertNotIn("etcdserver", text)

    # ----------------------------------------------------------- rollouts

    def confirm(self, mac=ONE, image="pi-forge-emeet", channel="nightly"):
        return self.request("GET", "/rollout?" + urlencode({"device": mac, "image": image, "channel": channel}))

    def test_the_confirmation_warns(self):
        status, _, text = self.confirm()
        self.assertEqual(status, 200)
        self.assertIn("It wipes the device's disk", text)
        self.assertIn('name="wipe"', text)
        self.assertNotIn("/var/lib/ao", text)
        self.assertNotIn('name="confirm_hostname"', text)
        _, _, text = self.confirm(image="pi-forge-nixos-ao-rpi4")
        self.assertIn("<code>/var/lib/ao</code>", text)
        # The current host name, as a field of its own: the hostname field sets a new one.
        self.assertIn('name="confirm_hostname"', text)
        self.assertIn("Type the current host name <code>pi-one</code>", text)
        self.assertIn('name="hostname" value="pi-one"', text)

    def test_no_confirmation_for_other_devices(self):
        self.assertEqual(self.confirm(mac=THREE)[0], 409)
        self.assertEqual(self.confirm(mac=IMAGER)[0], 404)
        self.assertEqual(self.confirm(image="pi-forge-nixos-ao-rpi3")[0], 400)
        self.assertEqual(self.confirm(channel="main")[0], 400)

    def test_a_rollout_from_start_to_done(self):
        self.assertEqual(self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet",
                                                       "channel": "nightly"})[0], 400)
        status, headers, _ = self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet",
                                                           "channel": "nightly", "wipe": "yes"})
        self.assertEqual((status, headers["Location"]), (303, "/#dc-a6-32-00-00-01"))
        token = self.kube.rollouts()[ONE]["install_token"]
        record = self.kube.data("ConfigMap", NAMES.install_record)
        accepted = AgentAnswer(rollouts.ACCEPTED, "", "2026-12-31T10:00:00Z")
        for state, answer, shown, cancel in ((None, None, "requested", True), (rollouts.ARMED, None, "armed", True),
                                             (rollouts.ARMED, accepted, "rebooting", True),
                                             (rollouts.INSTALLING, accepted, "installing", False),
                                             (rollouts.DONE, accepted, "done", False)):
            with self.subTest(state=shown):
                if state:
                    record["dc-a6-32-00-00-01.rollout"] = recorded(token, state, answer).to_text()
                _, _, text = self.request("GET", "/")
                row = re.search(r'<tr id="dc-a6-32-00-00-01">(.*?)</tr>', text).group(1)
                self.assertIn(f'<span class="state">{shown}</span>: pi-forge-emeet from nightly', row)
                self.assertEqual('action="/rollouts/cancel"' in row, cancel)
                # A new rollout only once this one is over.
                self.assertEqual("Roll out…" in row, state == rollouts.DONE)
        self.assertEqual(self.post("/rollouts/cancel", {"device": ONE})[0], 409)
        self.assertIn(ONE, self.kube.rollouts())

    def start(self, **fields):
        return self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet", "channel": "nightly",
                                             "wipe": "yes", **fields})

    def test_a_rollout_with_wifi(self):
        # The passphrase field is in the confirmation's POST form only, always empty.
        _, _, text = self.confirm()
        form = re.search(r'<form method="post" action="/rollouts/start">(.*?)</form>', text, re.S).group(1)
        self.assertIn('type="password" name="wifi.password"', form)
        self.assertNotRegex(form, r'name="wifi.password"[^>]*value=')
        self.assertIn(f'name="wifi.ssid" value="{HOME_SSID}"', form)
        self.assertIn('name="wifi.country" value="DE"', form)
        # Wi-Fi fields changed without choosing set: refused, nothing written.
        for fields in ({"wifi.ssid": "net"}, {"wifi.password": "a-passphrase"}, {"wifi.country": "NL"},
                       {"wifi": "set", "wifi.ssid": "net"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.start(**fields)[0], 400)
        self.assertEqual(self.kube.rollouts(), {})
        status, _, _ = self.start(**{"wifi": "set", "wifi.ssid": "Other net", "wifi.password": "a-passphrase",
                                     "wifi.country": " de "})
        self.assertEqual(status, 303)
        self.assertEqual(self.kube.rollouts()[ONE]["wifi"],
                         {"ssid": "Other net", "password": "a-passphrase", "country": "DE"})
        _, _, text = self.request("GET", "/")
        row = re.search(r'<tr id="dc-a6-32-00-00-01">(.*?)</tr>', text).group(1)
        # pi-forge#113 shows the network's name; the passphrase stays write-only.
        self.assertIn("<div>Wi-Fi network: Other net</div>", row)
        self.assertIn("<div>Wi-Fi passphrase: set with this rollout</div>", row)
        self.assertNotIn("a-passphrase", text)

    def test_a_rollout_without_wifi(self):
        # The row says that the rollout removes the Wi-Fi, not the network's default text.
        self.assertEqual(self.start(wifi="none")[0], 303)
        self.assertEqual(self.kube.rollouts()[ONE]["wifi"], {"ssid": None})
        _, _, text = self.request("GET", "/")
        row = re.search(r'<tr id="dc-a6-32-00-00-01">(.*?)</tr>', text).group(1)
        self.assertIn("<div>Wi-Fi: none (removed with this rollout)</div>", row)
        self.assertNotIn("Wi-Fi network", row)

    def test_a_rollout_with_settings(self):
        status, _, _ = self.start(**{"hostname": "pi-renamed", "timezone": "", "ssh.enabled": "off",
                                     "interfaces.serial": "console_and_hardware", "interfaces.i2c": "on",
                                     "ssh_authorized_keys": DEVICE_SSH_KEY, "passwordless_sudo": "keep"})
        self.assertEqual(status, 303)
        written = self.kube.rollouts()[ONE]
        self.assertEqual({name: written[name] for name in written if name != "install_token"}, {
            "image": "pi-forge-emeet", "channel": "nightly", "hostname": "pi-renamed", "timezone": None,
            "ssh": {"enabled": False}, "ssh_authorized_keys": [DEVICE_SSH_KEY],
            "interfaces": {"i2c": True, "serial": "console_and_hardware"}})
        requested = [line for line in self.logs if line["event"] == "rollout-requested"][-1]
        self.assertEqual(requested["settings"], ["hostname", "interfaces.i2c", "interfaces.serial",
                                                 "ssh.enabled", "ssh_authorized_keys", "timezone"])
        _, _, text = self.request("GET", "/")
        row = re.search(r'<tr id="dc-a6-32-00-00-01">(.*?)</tr>', text).group(1)
        for shown in ("Hostname: pi-renamed", "SSH: off", "Serial: Console &amp; Hardware", "I2C: on",
                      f"SSH public keys: {DEVICE_SSH_FINGERPRINT}"):
            self.assertIn(f"<div>{shown}</div>", row)
        self.assertNotIn(DEVICE_SSH_KEY.split()[1], text)

    def test_a_field_the_entry_doesn_t_allow_is_a_400(self):
        status, _, text = self.post("/rollouts/start", {"device": TWO, "image": "pi-forge-nixos-ao-rpi4",
                                                        "channel": "nightly", "wipe": "yes",
                                                        "confirm_hostname": "pi-two", "interfaces.i2c": "on"})
        self.assertEqual(status, 400)
        self.assertIn("I2C: this image of this release doesn&#x27;t allow it", text)
        self.assertEqual(self.start(**{"wifi_ssid": "old field"})[0], 400)
        self.assertEqual(self.kube.rollouts(), {})
        self.assertEqual(self.logs[-1]["status"], 400)

    def test_a_release_that_can_t_be_read(self):
        self.images.failing = ReleaseError("cannot reach GitHub: timed out", transient=True)
        status, _, text = self.confirm()
        self.assertEqual(status, 503)
        self.assertIn("can&#x27;t be read now", text)
        self.assertNotIn('action="/rollouts/start"', text)
        self.assertEqual(self.start()[0], 503)
        self.assertEqual(self.kube.rollouts(), {})

    def test_cancel(self):
        self.set_rollout(ONE, OLD_ROLLOUT_TOKEN, rollouts.ARMED)
        status, headers, _ = self.post("/rollouts/cancel", {"device": ONE})
        self.assertEqual((status, headers["Location"]), (303, "/#dc-a6-32-00-00-01"))
        self.assertEqual(self.kube.rollouts(), {})
        self.assertEqual(self.logs[-2]["event"], "rollout-cancelled")
        self.assertEqual(self.logs[-2]["user"], "owner")

    def test_ao_needs_the_host_name(self):
        fields = {"device": TWO, "image": "pi-forge-nixos-ao-rpi4", "channel": "latest", "wipe": "yes"}
        status, _, text = self.post("/rollouts/start", fields)
        self.assertEqual(status, 400)
        self.assertIn("/var/lib/ao", text)
        # The new host name is no confirmation of the current one.
        self.assertEqual(self.post("/rollouts/start", {**fields, "hostname": "pi-two"})[0], 400)
        self.assertEqual(self.post("/rollouts/start", {**fields, "confirm_hostname": " pi-two ",
                                                       "hostname": "pi-renamed"})[0], 303)
        written = self.kube.rollouts()[TWO]
        self.assertEqual((written["image"], written["hostname"]), ("pi-forge-nixos-ao-rpi4", "pi-renamed"))

    def test_a_bad_device_field(self):
        self.assertEqual(self.post("/rollouts/start", {"device": "DC:A6:32:00:00:01", "wipe": "yes"})[0], 400)
        body = urlencode([("device", ONE), ("device", TWO), ("csrf", self.token())])
        status, _, _ = self.request("POST", "/rollouts/cancel", {"Origin": ORIGIN,
                                                                 "Content-Type": control_web.FORM_TYPE}, body)
        self.assertEqual(status, 400)

    def test_keys(self):
        self.assertEqual(self.post("/keys/approve", {"fingerprint": fingerprint("pending")})[0], 303)
        self.assertEqual(self.post("/keys/forget", {"fingerprint": fingerprint("one")})[0], 303)
        decisions = self.kube.configmaps[NAMES.approvals]["data"]
        self.assertEqual((decisions[fingerprint("pending")], decisions[fingerprint("one")]), ("approved", "rejected"))
        self.assertEqual(self.post("/keys/reject", {"fingerprint": fingerprint("one")})[0], 409)

    def test_each_request_is_logged_with_its_user(self):
        self.request("GET", "/")
        self.request("GET", "/", user=None, groups=None)
        self.request("GET", "/healthz", user=None, groups=None)
        requests = [line for line in self.logs if line["event"] == "request"]
        self.assertEqual([(line["status"], line.get("user")) for line in requests], [(200, "owner"), (403, None)])
        self.assertEqual(requests[1]["reason"], "this page is reached through Authentik only")


def post_form(text):
    """The rollout confirmation's POST form."""
    return re.search(r'<form method="post" action="/rollouts/start">(.*?)</form>', text, re.S).group(1)


def not_on_the_form(text):
    """The part after the POST form: what the page lists as not offered."""
    return text.split('action="/rollouts/start"', 1)[1].split("</form>", 1)[1]


class FormTest(unittest.TestCase, WebFixture):
    """The rollout form of pi-forge#117, generated from the registry for the
    manifest entry of the image in the channel's release."""

    def setUp(self):
        self.start_server()

    def confirm(self, image="pi-forge-emeet", mac=ONE):
        status, _, text = self.request("GET", "/rollout?" + urlencode({"device": mac, "image": image,
                                                                      "channel": "nightly"}))
        self.assertEqual(status, 200, text)
        return text

    def test_a_raspberry_pi_os_entry_offers_the_interfaces(self):
        text = self.confirm()
        form = post_form(text)
        self.assertIn("Settings for this install (Raspberry Pi OS)", form)
        for name in ("interfaces.i2c", "interfaces.spi", "interfaces.onewire", "interfaces.serial",
                     "interfaces.usb_gadget", "passwordless_sudo"):
            self.assertIn(f'name="{name}"', form)
        # Serial: keep and Imager's modes, Console only with serial_on_console_only.
        serial = re.search(r'<select name="interfaces.serial".*?</select>', form).group(0)
        self.assertEqual(re.findall(r'<option value="([^"]+)"', serial),
                         ["keep", "disabled", "default", "console_and_hardware", "hardware"])
        self.assertIn('<option value="keep" selected>keep (Disabled)</option>', serial)
        self.assertIn("cc_raspberry_pi turns on I2C", form)

    def test_a_nixos_entry_doesn_t_offer_the_interfaces_and_says_why(self):
        text = self.confirm("pi-forge-nixos-emeet-rpi4")
        form = post_form(text)
        self.assertIn("Settings for this install (NixOS)", form)
        self.assertNotIn('name="interfaces.', form)
        listed = not_on_the_form(text)
        self.assertIn("<h2>Not offered for this image</h2>", listed)
        for label in ("I2C", "SPI", "1-Wire", "Serial", "USB gadget"):
            self.assertIn(f"<li>{label}: needs a cloudinit-rpi image (Raspberry Pi OS): only its cloud-init "
                          "applies Imager&#x27;s rpi: section</li>", listed)
        # What each setting does on NixOS, not on Raspberry Pi OS.
        self.assertIn("On NixOS: pi-forge-imager sets it with timedatectl", form)
        self.assertNotIn("On Raspberry Pi OS", form)

    def test_secure_boot_and_rpi_connect_are_listed_as_excluded(self):
        self.images.os_capabilities["cloudinit-rpi"] += ("secure_boot", "rpi_connect")
        text = self.confirm()
        self.assertNotIn('name="secure_boot"', text)
        self.assertNotIn('name="rpi_connect"', text)
        listed = not_on_the_form(text)
        self.assertIn("<h2>Not supported by pi-forge</h2>", listed)
        for name, label in (("secure_boot", "Secure boot signing"), ("rpi_connect", "Raspberry Pi Connect")):
            self.assertIn(f"<li>{label}: {control_web.h(imager_settings.EXCLUSIONS[name])}</li>", listed)
        # Without them declared, they are only not offered.
        self.images.os_capabilities["cloudinit-rpi"] = self.images.os_capabilities["cloudinit-rpi"][:-2]
        self.assertNotIn("Not supported by pi-forge", self.confirm())

    def test_an_unknown_capability_is_flagged(self):
        self.images.os_capabilities["cloudinit-rpi"] += ("teleport",)
        self.images.device_capabilities += ("laser",)
        listed = not_on_the_form(self.confirm())
        self.assertIn("<h2>Not supported yet</h2>", listed)
        self.assertIn("<li>The os capability <code>teleport</code>: not supported yet</li>", listed)
        self.assertIn("<li>The device capability <code>laser</code>: not supported yet</li>", listed)
        self.assertEqual(self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet", "channel": "nightly",
                                                       "wipe": "yes", "teleport": "on"})[0], 400)

    def test_pre_filled_from_the_device_view(self):
        form = post_form(self.confirm())
        for name, value in (("hostname", "pi-one"), ("timezone", "Europe/Berlin"), ("keyboard", "de"),
                            ("user.name", "pi"), ("wifi.ssid", HOME_SSID), ("wifi.country", "DE")):
            self.assertIn(f'name="{name}" value="{value}"', form)
        for name, now in (("passwordless_sudo", "off"), ("ssh.enabled", "on"), ("ssh.password_authentication", "off"),
                          ("wifi.hidden", "off"), ("wifi.wpa3_only", "off"), ("interfaces.i2c", "off")):
            self.assertIn(f'<input type="radio" name="{name}" value="keep" checked>keep ({now})', form)
        # Facts only: the password, the passphrase, the keys' fingerprints.
        self.assertIn("The device&#x27;s: set. Type the same password in both to set it; both empty keep the "
                      "device&#x27;s. It is hashed at once, as Imager does for this release (yescrypt)", form)
        self.assertIn("The device's: set. Empty keeps it for the same network.", form)
        self.assertIn(f"<code>{DEVICE_SSH_FINGERPRINT}</code>", form)
        self.assertIn('<input type="radio" name="wifi" value="keep" checked>keep the device&#x27;s (the device has one)',
                      form)

    def test_the_login_password_is_required_by_user_required_without_the_device_s(self):
        # pi-forge#118: plain HTML does it, and the POST is checked again.
        for password_set, required in ((True, False), (False, True), (None, True)):
            with self.subTest(password_set=password_set):
                self.kube.data("ConfigMap", NAMES.devices_view)["dc-a6-32-00-00-01"] = view_entry(
                    "pi-one", password_set=password_set)
                form = post_form(self.confirm())
                inputs = re.findall(r'<input type="password" name="user\.password_hash[^"]*"[^>]*>', form)
                self.assertEqual(len(inputs), 2)
                self.assertEqual([" required" in tag for tag in inputs], [required, required])
                self.assertEqual("so a user name and a login password are required (user_required)" in form,
                                 required)

    def test_a_release_before_2023_hashes_with_sha256_crypt(self):
        self.images.release_date = "2022-06-01"
        form = post_form(self.confirm())
        self.assertIn("as Imager does for this release (sha256crypt)", form)
        self.assertIn("This release predates yescrypt", form)

    def test_a_device_without_wifi(self):
        self.kube.data("ConfigMap", NAMES.devices_view)["dc-a6-32-00-00-01"] = view_entry(
            "pi-one", wifi=None, wifi_passphrase_set=False, timezone=None, ssh_key_fingerprints=[])
        form = post_form(self.confirm())
        self.assertIn("(the device has none)", form)
        self.assertIn('name="wifi.ssid" value=""', form)
        self.assertIn('name="timezone" value=""', form)
        self.assertIn("empty keeps the device's: none", form)
        self.assertIn('<input type="radio" name="wifi.hidden" value="keep" checked>keep (none)', form)

    def test_every_field_says_what_it_does_on_this_family(self):
        for image, family in (("pi-forge-emeet", "raspberry_pi_os"), ("pi-forge-nixos-emeet-rpi4", "nixos")):
            form = post_form(self.confirm(image))
            confirmation = self.control.confirmation(ONE, image, "nightly")
            self.assertTrue(confirmation.form.fields)
            for field in confirmation.form.fields:
                with self.subTest(image=image, field=field.name):
                    row = re.search(rf'<tr><th>{re.escape(field.setting.label)}</th>(?:(?!</tr>).)*name="'
                                    rf'{re.escape(field.name)}"(?:(?!</tr>).)*</tr>', form).group(0)
                    for text in (field.setting.explanation, f"Default: {field.setting.default}",
                                 getattr(field.setting, family)):
                        self.assertIn(control_web.h(text), row)

    def test_choosing_another_image_reloads_the_confirmation(self):
        text = self.confirm("pi-forge-nixos-emeet-rpi4")
        choice = re.search(r'<form method="get" action="/rollout">(.*?)</form>', text, re.S).group(1)
        self.assertIn(f'<input type="hidden" name="device" value="{ONE}">', choice)
        self.assertIn('<option value="pi-forge-nixos-emeet-rpi4" selected>', choice)
        self.assertIn('<option value="nightly" selected>', choice)
        self.assertIn('<option value="pi-forge-emeet">', choice)

    def test_no_script(self):
        for image in control_web.IMAGES:
            self.assertNotIn("<script", self.confirm(image).lower())

    def test_an_init_format_pi_forge_doesn_t_write_for_gets_no_field(self):
        for init_format, reason in (("systemd", "pi-forge images don't use init_format systemd"),
                                    ("none", "Imager customises nothing"),
                                    ("cloudinit-future", "init_format cloudinit-future is not supported yet")):
            with self.subTest(init_format=init_format):
                form = rollout_form.build(imager_settings.offer(init_format, ["passwordless_sudo"]), {}, {}, "")
                self.assertEqual((form.fields, form.groups), ((), ()))
                listed = form.not_offered + form.not_supported_yet
                self.assertEqual(len(listed), len(imager_settings.SETTINGS))
                self.assertIn(reason, form.offers["hostname"].reason)


# The Pi 4 image of each init_format that pi-forge supports.
IMAGE_OF = {"cloudinit-rpi": "pi-forge-emeet", "cloudinit": "pi-forge-nixos-emeet-rpi4"}


def expected(setting, init_format, os_capabilities, device_capabilities):
    """Whether the registry says a setting is offered for an entry: worked
    out from its declared gate, not by imager_settings.offer."""
    if setting.status != imager_settings.SUPPORTED or init_format not in setting.init_formats:
        return False
    return gate_passes(setting.gate, init_format, os_capabilities, device_capabilities)


def gate_passes(gate, init_format, os_capabilities, device_capabilities):
    if gate.cc_rpi and init_format != imager_settings.CC_RPI:
        return False
    needs_os = gate.rule in (imager_settings.OS_CAPABILITY, imager_settings.DEVICE_AND_OS_CAPABILITY)
    needs_device = gate.rule in (imager_settings.DEVICE_CAPABILITY, imager_settings.DEVICE_AND_OS_CAPABILITY)
    return (not needs_os or gate.capability in os_capabilities) and \
        (not needs_device or gate.capability in device_capabilities)


class ContractTest(unittest.TestCase, WebFixture):
    """The contract of pi-forge#117: for every capability and init_format
    that the registry supports, a manifest that declares it gets the field
    of every setting it offers, so a supported setting without a field
    fails here. Each case is a release with fixture manifests, as images.yml
    publishes them, read through the server's releases.py."""

    def setUp(self):
        self.start_server()
        self.fakes = fake_services.Fakes()
        server = fake_services.start(self.fakes)
        self.addCleanup(fake_services.stop, server)

    def cases(self):
        """(init_format, OS capabilities, device capabilities): each
        supported capability by itself, with every other side's, and all
        and none, for each supported init_format."""
        formats = [name for name, fmt in imager_settings.INIT_FORMATS.items() if fmt.status == imager_settings.SUPPORTED]
        self.assertEqual(sorted(formats), sorted(IMAGE_OF))
        os_all = [name for name, cap in imager_settings.OS_CAPABILITIES.items()
                  if cap.status == imager_settings.SUPPORTED]
        device_all = [name for name, cap in imager_settings.DEVICE_CAPABILITIES.items()
                      if cap.status == imager_settings.SUPPORTED]
        self.assertIn("serial_on_console_only", device_all)
        for init_format in formats:
            yield init_format, [], []
            yield init_format, os_all, device_all
            for name in os_all:
                yield init_format, [name], device_all
            for name in device_all:
                yield init_format, os_all, [name]

    def page(self, init_format, os_capabilities, device_capabilities):
        images = {f"{name}.img.xz": name.encode() for name in control_web.IMAGES}
        self.fakes.releases = [fake_services.pi_forge_release(
            "nightly", images, os_capabilities={init_format: os_capabilities},
            device_capabilities=device_capabilities)]
        # A release of its own, not the one read before.
        self.control.images = Releases(GitHub(self.fakes.base_url, "NNTin/pi-forge"), ttl=300)
        status, _, text = self.request("GET", "/rollout?" + urlencode({
            "device": ONE, "image": IMAGE_OF[init_format], "channel": "nightly"}))
        self.assertEqual(status, 200, text)
        return post_form(text)

    def missing(self, init_format, os_capabilities, device_capabilities):
        """What the form lacks, or has that it shouldn't, for one case."""
        form = self.page(init_format, os_capabilities, device_capabilities)
        problems = []
        for setting in imager_settings.SETTINGS.values():
            offered = expected(setting, init_format, os_capabilities, device_capabilities)
            has_field = bool(setting.rollout_field) and f'name="{setting.rollout_field}"' in form
            if not offered:
                if has_field:
                    problems.append(f"{setting.name}: a field, and the entry doesn't offer it")
                continue
            if setting.field.kind == imager_settings.NONE:
                # A rule such as user_required: shown, with nothing to enter.
                if f"<th>{control_web.h(setting.label)}</th><td>a rule of this image</td>" not in form:
                    problems.append(f"{setting.name}: its rule is not shown")
            elif not has_field:
                problems.append(f"{setting.name}: no field")
            for choice in setting.field.choices:
                shown = f'<option value="{choice.value}"' in form
                wanted = has_field and (choice.gate is None or gate_passes(
                    choice.gate, init_format, os_capabilities, device_capabilities))
                if shown != wanted:
                    problems.append(f"{setting.name}: the choice {choice.value} is {'' if shown else 'not '}offered")
        return problems

    def test_every_supported_setting_gets_its_field(self):
        for case in self.cases():
            with self.subTest(case=case):
                self.assertEqual(self.missing(*case), [])

    def test_the_login_password_is_a_password_and_its_confirmation(self):
        # pi-forge#118: as on Imager's user page, both always empty.
        for init_format in ("cloudinit-rpi", "cloudinit"):
            with self.subTest(init_format=init_format):
                form = self.page(init_format, ["user_required"], [])
                for name in ("user.password_hash", "user.password_hash.confirm"):
                    self.assertRegex(form, rf'<input type="password" name="{re.escape(name)}" aria-label="[^"]+" '
                                           r'autocomplete="new-password">')
                self.assertNotRegex(form, r'<input type="password"[^>]*value=')

    def test_a_supported_setting_without_a_field_fails(self):
        # The contract holds the page to the registry: a setting left
        # without a field is found.
        case = ("cloudinit-rpi", ["i2c"], ["i2c"])
        original = control_web.App.field_row

        def without_i2c(app, form, field):
            return "" if field.name == "interfaces.i2c" else original(app, form, field)

        with unittest.mock.patch.object(control_web.App, "field_row", without_i2c):
            self.assertEqual(self.missing(*case), ["i2c: no field"])
        self.assertEqual(self.missing(*case), [])


WIFI_PASSPHRASE = "wifi-SECRET-passphrase"
# A login password the rollout sets (pi-forge#118): neither it nor its hash
# is ever shown, returned or logged.
LOGIN_PASSWORD = "login-SECRET-password"
# A public key the rollout sets: the page shows its fingerprint only.
ROLLOUT_SSH_KEY = ssh_key("rollout-SECRET-key")


class NoSecretTest(unittest.TestCase, WebFixture):
    """The page never shows, returns or logs a token, a token's hash, a
    proof, a password hash, a Wi-Fi passphrase or an SSH key, and never
    reads the device Secret."""

    def setUp(self):
        self.start_server()

    def start(self, **fields):
        return self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet", "channel": "nightly",
                                             "wipe": "yes", **fields})

    def test_no_answer_and_no_log_line_holds_a_secret(self):
        self.set_rollout(TWO, OLD_ROLLOUT_TOKEN, rollouts.INVALID,
                         errors=["rollout dc:a6:32:00:00:02: install_token: the same value is set for another device"])
        self.request("GET", "/")
        self.start()
        new_token = self.kube.rollouts()[ONE]["install_token"]
        self.kube.data("ConfigMap", NAMES.install_record)["dc-a6-32-00-00-01.rollout"] = recorded(
            new_token, rollouts.ARMED).to_text()
        self.request("GET", "/")
        self.confirm_pages()
        self.start()
        # pi-forge#104 and #117: a rollout with a passphrase and SSH keys,
        # refused ones, and the pages after them.
        self.kube.data("Secret", NAMES.rollouts).pop("dc-a6-32-00-00-01", None)
        wifi = {"wifi": "set", "wifi.ssid": "Other net", "wifi.password": WIFI_PASSPHRASE, "wifi.country": "de"}
        password = {"user.password_hash": LOGIN_PASSWORD, "user.password_hash.confirm": LOGIN_PASSWORD}
        self.assertEqual(self.start(**wifi, **password, ssh_authorized_keys=ROLLOUT_SSH_KEY)[0], 303)
        written = self.kube.rollouts()[ONE]
        self.assertEqual(written["wifi"], {"ssid": "Other net", "password": WIFI_PASSPHRASE, "country": "DE"})
        self.assertEqual(written["ssh_authorized_keys"], [ROLLOUT_SSH_KEY])
        password_hash = written["user"]["password_hash"]
        self.assertEqual(libxcrypt.crypt(LOGIN_PASSWORD, password_hash), password_hash)
        settings_token = written["install_token"]
        self.request("GET", "/")
        self.confirm_pages()
        self.kube.data("Secret", NAMES.rollouts).pop("dc-a6-32-00-00-01", None)
        for refused in ({**wifi, "wifi.password": WIFI_PASSPHRASE[:5]},
                        {**wifi, "wifi.open": "on"},
                        {**wifi, "interfaces.serial": "console"},
                        {**wifi, "hostname": "pi-two"},
                        {**wifi, "ssh_authorized_keys": ROLLOUT_SSH_KEY.replace("ssh-ed25519", "ssh-rsa")},
                        {**wifi, "ssh_authorized_keys": "-----BEGIN OPENSSH PRIVATE KEY-----\n" + WIFI_PASSPHRASE},
                        # A failed POST with a password echoes neither of its fields.
                        {**password, "user.password_hash.confirm": LOGIN_PASSWORD + "-other"},
                        {**password, "hostname": "pi-two"},
                        {**password, "interfaces.serial": "console"}):
            with self.subTest(refused=sorted(refused)):
                self.assertEqual(self.start(**refused)[0], 400)
        self.assertEqual(self.post("/rollouts/start", {"device": TWO, "image": "pi-forge-nixos-ao-rpi4",
                                                       "channel": "nightly", "wipe": "yes",
                                                       "confirm_hostname": "pi-two", **wifi,
                                                       "interfaces.i2c": "on"})[0], 400)
        self.post("/rollouts/cancel", {"device": TWO})
        self.post("/keys/approve", {"fingerprint": fingerprint("pending")})
        self.post("/keys/approve", {"fingerprint": "f" * 64})
        self.request("GET", "/nothing")
        self.kube.failing = True
        self.request("GET", "/")
        self.kube.failing = False

        secrets = self.secret_values() | {new_token, settings_token, WIFI_PASSPHRASE, WIFI_PASSPHRASE[:5],
                                          ROLLOUT_SSH_KEY.split()[1], DEVICE_SSH_KEY.split()[1],
                                          LOGIN_PASSWORD, password_hash, password_hash.rpartition("$")[2]}
        texts = self.answers + [json.dumps(line) for line in self.logs]
        for value in secrets:
            for text in texts:
                self.assertNotIn(value, text)
        for text in self.answers:
            # The page shows keys by fingerprint only, and never fills in a passphrase.
            self.assertNotIn("public_key", text)
            self.assertNotRegex(text, r'<input type="password"[^>]*value=')
            self.assertNotRegex(text, r"<textarea[^>]*>[^<]")
        # The log names the settings, never their values.
        requested = [line for line in self.logs if line["event"] == "rollout-requested"]
        self.assertEqual(requested[-1]["settings"], ["ssh_authorized_keys", "wifi.country", "wifi.password",
                                                     "wifi.ssid"])
        # A login password: "password": true, at most.
        self.assertIs(requested[-1]["password"], True)
        self.assertEqual([line.get("password") for line in requested], [None, True])
        self.assertNotIn("pi-forge-devices", self.kube.reads)
        self.assertLessEqual(set(self.kube.reads), {NAMES.devices_view, NAMES.install_record, NAMES.agents,
                                                    NAMES.approvals, NAMES.rollouts})
        self.assertLessEqual(set(self.kube.writes), {NAMES.approvals, NAMES.rollouts})

    def confirm_pages(self):
        for mac, image in ((TWO, "pi-forge-emeet"), (TWO, "pi-forge-nixos-ao-rpi4"), (ONE, "pi-forge-emeet")):
            self.request("GET", "/rollout?" + urlencode({"device": mac, "image": image, "channel": "nightly"}))


if __name__ == "__main__":
    unittest.main()
