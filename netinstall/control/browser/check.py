"""Post the control page's forms from a real browser (pi-forge#90).

Every other test of the page sets the Origin header by hand, so none of them
saw that a browser sends "Origin: null" under "Referrer-Policy: no-referrer"
and the page then refuses every form (pi-forge#107). This check lets headless
Chromium load the page at https://<public host>/ and click through it. A small
TLS proxy stands in for Traefik and Authentik: it passes the browser's
requests to the page with the identity headers added, and the page's answers
back, headers included. Chromium reaches it through --host-resolver-rules, so
the page's origin is https://<public host> and everything else is the
browser's own: nothing here sets Origin.

    python3 check.py http://127.0.0.1:8080 pi-forge.example.org dc:a6:32:00:00:01

It rolls out an image to the device with settings from the rollout form
(pi-forge#117): a time zone, SSH off, a Wi-Fi network with a passphrase and
a login password typed twice (pi-forge#118). It sees the rollout requested
with those settings, the passphrase and the password only as "set with this
rollout", and neither in any answer or URL: only in the body of the form's
POST. With --rollouts, it reads the rollout from the rollouts Secret and
checks that the rollout holds only the password's hash, which verifies for
the password with libxcrypt, and that no answer holds the hash. It cancels
the rollout, and then shows that the check catches the bug: with the proxy
turning the page's Referrer-Policy into no-referrer, the browser sends
Origin null and the page refuses the rollout. It needs Playwright, openssl
and, with --channel, a browser installed on the machine (the runners have
Google Chrome).

    python3 check.py --rollouts https://API/api/v1/namespaces/NS/secrets/ROLLOUTS \
        --ca ca.crt --token token http://127.0.0.1:8080 pi-forge.example.org dc:a6:32:00:00:01
"""

import argparse
import base64
import http.client
import http.server
import json
import ssl
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "shared"))
import libxcrypt  # noqa: E402

IDENTITY = {"X-authentik-username": "owner", "X-authentik-groups": "family|pi-forge-admins"}
IMAGE, CHANNEL = "pi-forge-nixos-ao-rpi4", "v0.9.0"
# What the form sets; the container test checks the log for the passphrase.
TIMEZONE, SSID, COUNTRY = "Europe/Paris", "Browser network", "NL"
PASSPHRASE = "browser-SECRET-passphrase"
LOGIN_PASSWORD = "browser-SECRET-login-pässword"
SETTINGS = ["ssh.enabled", "timezone", "wifi.country", "wifi.password", "wifi.ssid"]
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
              "proxy-authorization", "proxy-authenticate"}


class Proxy(http.server.ThreadingHTTPServer):
    """Traefik and Authentik in front of the page, on a local TLS port."""

    daemon_threads = True

    def __init__(self, page_url, directory):
        super().__init__(("127.0.0.1", 0), ProxyHandler)
        self.page = urllib.parse.urlsplit(page_url)
        self.referrer_policy = None
        self.origins = []
        # Every request's path and body, and every answer's body.
        self.paths, self.posted, self.answers = [], [], []
        key, cert = Path(directory, "key.pem"), Path(directory, "cert.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-days", "1", "-subj", "/CN=browser-check", "-keyout", str(key),
                        "-out", str(cert)], check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.socket = context.wrap_socket(self.socket, server_side=True)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def forward(self):
        proxy = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        proxy.paths.append(self.path)
        if self.command == "POST":
            proxy.origins.append(self.headers.get("Origin"))
            proxy.posted.append(body)
        # As Authentik's forward-auth: its identity headers replace any the client sent.
        headers = {name: value for name, value in self.headers.items()
                   if name.lower() not in HOP_BY_HOP and not name.lower().startswith("x-authentik-")}
        headers.update(IDENTITY)
        connection = http.client.HTTPConnection(proxy.page.hostname, proxy.page.port, timeout=30)
        try:
            connection.request(self.command, self.path, body=body, headers=headers)
            answer = connection.getresponse()
            data = answer.read()
        finally:
            connection.close()
        proxy.answers.append(data)
        self.send_response(answer.status, answer.reason)
        for name, value in answer.getheaders():
            if name.lower() in HOP_BY_HOP or name.lower() == "content-length":
                continue
            if name.lower() == "referrer-policy" and proxy.referrer_policy is not None:
                value = proxy.referrer_policy
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def submit(page, button):
    """Click a form's button; the POST's status, once the browser shows its answer."""
    with page.expect_navigation(), page.expect_response(lambda response: response.request.method == "POST") as posted:
        button.click()
    page.wait_for_load_state()
    return posted.value.status


def device_row(page, device):
    return page.locator(f'tr:has(input[name="device"][value="{device}"])')


def roll_out(page, origin, device, settings=False):
    page.goto(f"{origin}/")
    row = device_row(page, device)
    row.get_by_label("Image").select_option(IMAGE)
    row.get_by_label("Channel").select_option(CHANNEL)
    with page.expect_navigation():
        row.get_by_role("button", name="Roll out…").click()
    page.wait_for_load_state()
    page.get_by_label("I understand that the disk is wiped.").check()
    confirm = page.locator('input[name="confirm_hostname"]')
    if confirm.count():
        confirm.fill(page.locator('label:has(input[name="confirm_hostname"]) code').inner_text())
    passphrase = page.locator('input[name="wifi.password"]')
    assert passphrase.get_attribute("type") == "password" and passphrase.input_value() == "", \
        "the passphrase field is not an empty password field"
    passwords = [page.get_by_label("Login password", exact=True), page.get_by_label("Confirm login password")]
    for password in passwords:
        assert password.get_attribute("type") == "password" and password.input_value() == "", \
            "a login password field is not an empty password field"
    if settings:
        page.locator('input[name="timezone"]').fill(TIMEZONE)
        page.locator('input[name="ssh.enabled"][value="off"]').check()
        page.locator('input[name="wifi"][value="set"]').check()
        page.locator('input[name="wifi.ssid"]').fill(SSID)
        passphrase.fill(PASSPHRASE)
        page.locator('input[name="wifi.country"]').fill(COUNTRY)
        for password in passwords:
            password.fill(LOGIN_PASSWORD)
    return submit(page, page.get_by_role("button", name="Wipe and install"))


def read_rollout(rollouts, device):
    """The device's rollout in the rollouts Secret: rollouts is (the
    Secret's URL, the CA file, the token file) of the Kubernetes API."""
    url, ca, token = rollouts
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {Path(token).read_text().strip()}"})
    with urllib.request.urlopen(request, context=ssl.create_default_context(cafile=ca), timeout=30) as answer:
        secret = json.load(answer)
    return json.loads(base64.b64decode(secret["data"][device.replace(":", "-")]))


def check_password_hash(rollout, answers):
    """The rollout holds the login password's hash only, which verifies for
    it with libxcrypt, as Imager's yescrypt of a release dated 2023 or
    later; no answer holds the hash."""
    user = rollout.get("user") or {}
    assert set(user) == {"password_hash"}, f"the rollout's user holds {sorted(user)}, not the hash only"
    hashed = user["password_hash"]
    assert hashed.startswith("$y$jB5$"), "the hash is not Imager's yescrypt"
    assert libxcrypt.crypt(LOGIN_PASSWORD, hashed) == hashed, "the rollout's hash does not verify for the password"
    assert libxcrypt.crypt(LOGIN_PASSWORD + "x", hashed) != hashed, "the rollout's hash verifies for another password"
    assert LOGIN_PASSWORD not in json.dumps(rollout, ensure_ascii=False), "the rollout holds the password"
    digest = hashed.rpartition("$")[2].encode()
    assert not any(hashed.encode() in answer or digest in answer for answer in answers), "an answer holds the hash"


def check(page_url, public_host, device, channel=None, rollouts=None):
    origin = f"https://{public_host}"
    with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
        proxy = Proxy(page_url, directory)
        browser = playwright.chromium.launch(channel=channel, args=[
            f"--host-resolver-rules=MAP {public_host}:443 127.0.0.1:{proxy.port}"])
        print("browser", browser.version)
        try:
            page = browser.new_context(ignore_https_errors=True).new_page()

            status = roll_out(page, origin, device, settings=True)
            row = device_row(page, device)
            assert status == 303, f"the rollout form got {status}, not 303"
            assert page.url.split("#")[0] == f"{origin}/", page.url
            assert row.locator(".state").inner_text() == "requested", row.inner_text()
            assert f"{IMAGE} from {CHANNEL}" in row.inner_text(), row.inner_text()
            for shown in (f"Time zone: {TIMEZONE}", "SSH: off", f"Wi-Fi network: {SSID}",
                          "Wi-Fi passphrase: set with this rollout", f"Wi-Fi country: {COUNTRY}",
                          "Login password: set with this rollout"):
                assert shown in row.inner_text(), (shown, row.inner_text())
            print("rollout: requested with its settings, with Origin", proxy.origins[-1])
            # Write-only: in the form's POST body, and in no answer or URL.
            for name, value in (("the passphrase", PASSPHRASE), ("the login password", LOGIN_PASSWORD)):
                secret = urllib.parse.quote_plus(value).encode()
                assert [secret in body for body in proxy.posted] == [True], f"{name} is not in the POST only"
                assert not any(value.encode() in answer or secret in answer for answer in proxy.answers), \
                    f"an answer holds {name}"
                assert not any(value in urllib.parse.unquote_plus(path) for path in proxy.paths), f"a URL holds {name}"
                print(f"{name}: in the POST body only, in none of", len(proxy.answers), "answers")
            if rollouts is not None:
                check_password_hash(read_rollout(rollouts, device), proxy.answers)
                print("the login password: only its hash in the rollout, which verifies for it with libxcrypt")

            status = submit(page, row.get_by_role("button", name="Cancel"))
            assert status == 303, f"the cancel form got {status}, not 303"
            assert page.url.split("#")[0] == f"{origin}/", page.url
            assert row.locator(".state").count() == 0, row.inner_text()
            print("cancel: done, with Origin", proxy.origins[-1])
            assert proxy.origins == [origin, origin], proxy.origins

            # The bug of pi-forge#107: the same rollout under no-referrer.
            proxy.referrer_policy = "no-referrer"
            status = roll_out(page, origin, device)
            assert status == 403, f"under no-referrer the rollout form got {status}, not 403"
            assert "the request does not come from this page" in page.content()
            assert proxy.origins[2:] == ["null"], proxy.origins
            print("under no-referrer: refused, with Origin", proxy.origins[-1])
            for value in (PASSPHRASE, LOGIN_PASSWORD):
                assert not any(value.encode() in answer for answer in proxy.answers), "an answer holds a secret"
        finally:
            browser.close()
            proxy.shutdown()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("page", help="the page's own address, for example http://127.0.0.1:8080")
    parser.add_argument("public_host", help="PI_FORGE_PUBLIC_HOST of the page")
    parser.add_argument("device", help="the MAC of an installable device")
    parser.add_argument("--channel", help="an installed browser to use, for example chrome")
    parser.add_argument("--rollouts", help="the rollouts Secret's URL in the Kubernetes API, to check the "
                                           "rollout's password hash")
    parser.add_argument("--ca", help="the Kubernetes API's CA file, with --rollouts")
    parser.add_argument("--token", help="a file with the Kubernetes API's bearer token, with --rollouts")
    args = parser.parse_args(argv)
    if args.rollouts and not (args.ca and args.token):
        parser.error("--rollouts needs --ca and --token")
    rollouts = (args.rollouts, args.ca, args.token) if args.rollouts else None
    check(args.page, args.public_host, args.device, args.channel, rollouts)
    print("the page's forms work from a browser")


if __name__ == "__main__":
    sys.exit(main())
