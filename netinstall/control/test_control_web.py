"""control_web: the identity headers and the group, CSRF, the pages and the
rollout flow over HTTP, and that no answer and no log line holds a secret."""
import http.client
import json
import re
import threading
import unittest
from dataclasses import replace
from urllib.parse import urlencode

from test_control_state import (  # sets the path
    IMAGER, NAMES, ONE, OLD_ROLLOUT_TOKEN, THREE, TWO, Fixture, fingerprint, recorded,
)

import control_web  # noqa: E402
from control_web import ADMINS, App, Csrf, Server, User  # noqa: E402
from install_state import Entry  # noqa: E402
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
        self.assertNotIn('name="hostname"', text)
        _, _, text = self.confirm(image="pi-forge-nixos-ao-rpi4")
        self.assertIn("<code>/var/lib/ao</code>", text)
        self.assertIn('name="hostname"', text)
        self.assertIn("<code>pi-one</code>", text)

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

    def test_a_rollout_with_wifi(self):
        # pi-forge#104: the fields are in the confirmation's POST form only, empty.
        _, _, text = self.request("GET", "/rollout?" + urlencode({"device": ONE, "image": "pi-forge-emeet",
                                                                  "channel": "nightly"}))
        form = re.search(r'<form method="post" action="/rollouts/start">(.*?)</form>', text, re.S).group(1)
        for name in ("wifi_ssid", "wifi_passphrase", "wifi_country"):
            self.assertIn(f'name="{name}"', form)
            self.assertNotRegex(form, rf'name="{name}"[^>]*value=')
        self.assertIn('type="password" name="wifi_passphrase"', form)
        # Half the fields: refused, nothing written.
        for fields in ({"wifi_ssid": "net"}, {"wifi_passphrase": "a-passphrase"}, {"wifi_country": "DE"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet",
                                                               "channel": "nightly", "wipe": "yes", **fields})[0], 400)
        self.assertEqual(self.kube.rollouts(), {})
        status, _, _ = self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet", "channel": "nightly",
                                                     "wipe": "yes", "wifi_ssid": "Home net",
                                                     "wifi_passphrase": "a-passphrase", "wifi_country": " de "})
        self.assertEqual(status, 303)
        self.assertEqual(self.kube.rollouts()[ONE]["wifi"],
                         {"ssid": "Home net", "password": "a-passphrase", "country": "DE"})
        _, _, text = self.request("GET", "/")
        row = re.search(r'<tr id="dc-a6-32-00-00-01">(.*?)</tr>', text).group(1)
        self.assertIn("Wi-Fi: set with this rollout", row)
        self.assertNotIn("Home net", text)
        self.assertNotIn("a-passphrase", text)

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
        self.assertEqual(self.post("/rollouts/start", {**fields, "hostname": " pi-two "})[0], 303)
        self.assertEqual(self.kube.rollouts()[TWO]["image"], "pi-forge-nixos-ao-rpi4")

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


WIFI_SSID = "wifi-SECRET-network"
WIFI_PASSPHRASE = "wifi-SECRET-passphrase"


class NoSecretTest(unittest.TestCase, WebFixture):
    """The page never shows, returns or logs a token, a token's hash, a
    proof, a password hash, a Wi-Fi setting or a key, and never reads the
    device Secret."""

    def setUp(self):
        self.start_server()

    def test_no_answer_and_no_log_line_holds_a_secret(self):
        self.set_rollout(TWO, OLD_ROLLOUT_TOKEN, rollouts.INVALID,
                         errors=["rollout dc:a6:32:00:00:02: install_token: the same value is set for another device"])
        self.request("GET", "/")
        self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet", "channel": "nightly", "wipe": "yes"})
        new_token = self.kube.rollouts()[ONE]["install_token"]
        self.kube.data("ConfigMap", NAMES.install_record)["dc-a6-32-00-00-01.rollout"] = recorded(
            new_token, rollouts.ARMED).to_text()
        self.request("GET", "/")
        self.confirm_pages()
        self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet", "channel": "nightly", "wipe": "yes"})
        # pi-forge#104: a rollout with Wi-Fi, one whose Wi-Fi is refused, and the page after them.
        self.kube.data("Secret", NAMES.rollouts).pop("dc-a6-32-00-00-01", None)
        self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet", "channel": "nightly", "wipe": "yes",
                                      "wifi_ssid": WIFI_SSID, "wifi_passphrase": WIFI_PASSPHRASE,
                                      "wifi_country": "de"})
        self.assertEqual(self.kube.rollouts()[ONE]["wifi"],
                         {"ssid": WIFI_SSID, "password": WIFI_PASSPHRASE, "country": "DE"})
        wifi_token = self.kube.rollouts()[ONE]["install_token"]
        self.request("GET", "/")
        self.post("/rollouts/start", {"device": ONE, "image": "pi-forge-emeet", "channel": "nightly", "wipe": "yes",
                                      "wifi_ssid": WIFI_SSID, "wifi_passphrase": WIFI_PASSPHRASE[:5],
                                      "wifi_country": "DE"})
        self.post("/rollouts/cancel", {"device": TWO})
        self.post("/keys/approve", {"fingerprint": fingerprint("pending")})
        self.post("/keys/approve", {"fingerprint": "f" * 64})
        self.request("GET", "/nothing")
        self.kube.failing = True
        self.request("GET", "/")
        self.kube.failing = False

        secrets = self.secret_values() | {new_token, wifi_token, WIFI_SSID, WIFI_PASSPHRASE, WIFI_PASSPHRASE[:5]}
        texts = self.answers + [json.dumps(line) for line in self.logs]
        for value in secrets:
            for text in texts:
                self.assertNotIn(value, text)
        # The page shows keys by fingerprint only, and nothing of the device Secret.
        for text in texts:
            self.assertNotIn("public_key", text)
            # The only password is the passphrase field's type, which masks it.
            self.assertNotIn("password", text.replace('type="password"', ""))
        self.assertNotIn("pi-forge-devices", self.kube.reads)
        self.assertLessEqual(set(self.kube.reads), {NAMES.devices_view, NAMES.install_record, NAMES.agents,
                                                    NAMES.approvals, NAMES.rollouts})
        self.assertLessEqual(set(self.kube.writes), {NAMES.approvals, NAMES.rollouts})

    def confirm_pages(self):
        for image in ("pi-forge-emeet", "pi-forge-nixos-ao-rpi4"):
            self.request("GET", "/rollout?" + urlencode({"device": TWO, "image": image, "channel": "nightly"}))


if __name__ == "__main__":
    unittest.main()
