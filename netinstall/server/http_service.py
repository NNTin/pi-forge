"""The HTTP service of the network install server.

    GET  /healthz                      200 while dnsmasq runs
    GET  /install?mac=...&serial=...   the device's install, as JSON
    GET  /images/SHA256/NAME?mac=...   a release image, from the cache
    POST /install/done                 the install is on the disk
    POST /install/failed               the install failed, and why
    GET, POST /agent/...               the device API of the agents (agents)

netinstall/README.md describes them as the installer and the agents use
them. It listens on the LAN interface's address only, and answers clients of
that LAN only. Each request is one JSON line in the log, with the device's
key (its MAC) or the agent's key fingerprint; no line holds a token, an
enrollment proof, a password hash, a Wi-Fi passphrase or a key.

Before it hands out an install, the service checks the device's settings
against the release image it resolved (pi-forge#116): settings the release
doesn't allow are no install (404), the device's rollout, if one applies,
becomes invalid, and the errors are logged (install-refused) and kept in
the record. The Pi then boots its own disk.

When a device's settings enable the agent, its install adds the agent's
configuration to user-data: this server's address and port, and a new
one-time enrollment proof, whose SHA-256 the record keeps with the attempt.
"""
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
from urllib.parse import parse_qs, urlsplit

import agents
from image_cache import CacheError
from install_state import Refused, Unavailable, token_sha256
import netinstall_devices
from netinstall_devices import AgentEnrollment
from releases import ReleaseError

MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
# The Pi 4's serial number: 16 hex digits in the device tree.
SERIAL = re.compile(r"[0-9a-f]{8,16}")
TOKEN = re.compile(r"[\x21-\x7e]{1,128}")
IMAGE_PATH = re.compile(r"/images/([0-9a-f]{64})/([A-Za-z0-9._-]+\.img\.xz)")
MAX_BODY = 16 << 10
MAX_REASON = 1000
REPORT_FIELDS = {"/install/done": {"mac", "serial", "token"}, "/install/failed": {"mac", "serial", "token", "reason"}}


class App:
    """What the HTTP service serves: the installs, the releases, the cache
    and the device API; server is this service's address:port, as the
    agents reach it."""

    def __init__(self, installs, releases, cache, device_api, server, network, healthy, log):
        self.installs, self.releases, self.cache = installs, releases, cache
        self.device_api, self.server = device_api, server
        self.network, self.healthy, self.log = network, healthy, log

    def on_lan(self, client):
        try:
            return ipaddress.ip_address(client) in self.network
        except ValueError:
            return False

    def wanted_images(self):
        return self.installs.wanted_images()

    def install(self, mac):
        """The install of a device as the installer reads it, and fields for the log."""
        device = self.installs.begin(mac)
        try:
            image = self.releases.image(device.channel, device.image.asset, device.image.init_format)
        except ReleaseError as error:
            if error.transient:
                raise Unavailable(str(error)) from None
            raise Refused(HTTPStatus.NOT_FOUND, f"{device.image.name} ({device.channel}): {error}") from None
        problems = netinstall_devices.release_problems(device, image)
        if problems:
            errors = self.installs.refuse(mac, device, image, problems)
            raise Refused(HTTPStatus.NOT_FOUND, f"{device.image.name} ({device.channel}): release {image.tag} doesn't "
                                                f"allow the settings: {'; '.join(errors)}")
        self.cache.keep(self.wanted_images())
        try:
            self.cache.prepare(image)
        except CacheError as error:
            raise Refused(error.status, error.text) from None
        proof = agents.new_proof() if device.agent_enabled else None
        attempt = self.installs.start(mac, device, image, proof_sha256=token_sha256(proof) if proof else "")
        enrollment = AgentEnrollment(server=self.server, proof=proof) if proof else None
        install = {
            "token": device.install_token,
            "image": {
                "url": f"/images/{image.sha256}/{image.name}?mac={mac}",
                "extract_sha256": image.extract_sha256,
                "extract_size": image.extract_size,
            },
            "disk": device.disk,
            "cloud_init": device.cloud_init(enrollment),
            # What Imager appends to cmdline.txt: the Wi-Fi country.
            "cmdline_append": device.cmdline_append(),
        }
        return install, {"image": image.name, "release": image.tag, "attempt": attempt, "agent": proof is not None}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, app):
        super().__init__(address, Handler)
        self.app = app


class Handler(BaseHTTPRequestHandler):
    server_version = "pi-forge-netinstall"
    sys_version = ""

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        app = self.server.app
        url = urlsplit(self.path)
        self.routed = True
        self.fields = {"method": method, "path": url.path, "client": self.client_address[0]}
        self.status = None
        if method == "GET" and url.path == "/healthz":
            if app.healthy():
                self.text(HTTPStatus.OK, "ok")
            else:
                self.text(HTTPStatus.SERVICE_UNAVAILABLE, "dnsmasq is not running")
            return
        try:
            if not app.on_lan(self.client_address[0]):
                raise Refused(HTTPStatus.FORBIDDEN, "the server answers its LAN only")
            image = IMAGE_PATH.fullmatch(url.path)
            if url.path.startswith(agents.PREFIX):
                self.agent_request(app, method, url)
            elif method == "GET" and url.path == "/install":
                self.get_install(app, url.query)
            elif method == "GET" and image:
                self.get_image(app, image.group(1), image.group(2), url.query)
            elif method == "POST" and url.path in REPORT_FIELDS:
                self.post_report(app, url.path)
            elif url.path in ("/install", *REPORT_FIELDS) or image:
                raise Refused(HTTPStatus.METHOD_NOT_ALLOWED, f"{method} is not allowed on {url.path}")
            else:
                raise Refused(HTTPStatus.NOT_FOUND, "not found")
        except Refused as error:
            self.fields["reason"] = error.text
            self.text(error.status, error.text)
        finally:
            app.log("request", status=self.status, **self.fields)

    # ----------------------------------------------------------- routes

    def device(self, values):
        """The device key and serial number of a request, into the log fields."""
        mac = str(values.get("mac") or "").strip().lower()
        if not MAC.fullmatch(mac):
            raise Refused(HTTPStatus.BAD_REQUEST, "mac must be the MAC of the device's Ethernet port")
        self.fields["device"] = mac
        serial = str(values.get("serial") or "").strip().lower()
        if serial:
            if not SERIAL.fullmatch(serial):
                raise Refused(HTTPStatus.BAD_REQUEST, "serial must be the device's serial number in hex")
            self.fields["serial"] = serial
        return mac

    def get_install(self, app, query):
        mac = self.device(_query(query))
        install, fields = app.install(mac)
        self.fields.update(fields)
        self.reply(HTTPStatus.OK, json.dumps(install).encode(), "application/json")

    def get_image(self, app, sha256, name, query):
        values = _query(query)
        if values.get("mac"):
            self.device(values)
        self.fields["image"] = name
        try:
            stream = app.cache.reader(sha256, name)
        except CacheError as error:
            raise Refused(error.status, error.text) from None
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-xz")
            self.send_header("Content-Length", str(stream.size))
            self.end_headers()
            self.status = HTTPStatus.OK
            for chunk in stream.chunks():
                self.wfile.write(chunk)
        except CacheError as error:
            # The headers are out: the transfer ends short.
            self.fields["reason"] = error.text
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError):
            self.fields["reason"] = "the client closed the connection"
            self.close_connection = True
        finally:
            stream.close()
            self.fields["sent"] = stream.sent
            self.fields["complete"] = stream.sent == stream.size

    def post_report(self, app, path):
        report = self.read_report(REPORT_FIELDS[path])
        mac = self.device(report)
        token = report.get("token", "")
        if not isinstance(token, str) or (token and not TOKEN.fullmatch(token)):
            raise Refused(HTTPStatus.BAD_REQUEST, "token must be the install's token")
        if path == "/install/done":
            if not token:
                raise Refused(HTTPStatus.BAD_REQUEST, "token must be the install's token")
            self.fields["recorded"] = app.installs.done(mac, token)
        else:
            reason = report.get("reason", "")
            if not isinstance(reason, str):
                raise Refused(HTTPStatus.BAD_REQUEST, "reason must be a text")
            self.fields["failure"] = _printable(reason)[:MAX_REASON]
            if token:
                self.fields["attempts"] = app.installs.failed(mac, token)
            else:
                # It failed before it had settings: nothing to check.
                self.fields["settings"] = False
        self.reply(HTTPStatus.NO_CONTENT, b"")

    def agent_request(self, app, method, url):
        if url.query:
            raise Refused(HTTPStatus.BAD_REQUEST, "the device API takes no query")
        body = self.read_body(agents.MAX_BODY.get(url.path[len(agents.PREFIX):], 0), method == "POST")
        request = agents.Request(method=method, path=url.path, headers=self.headers, body=body, fields=self.fields)
        status, value = app.device_api.handle(request)
        if value is None:
            self.reply(status, b"")
        else:
            self.reply(status, json.dumps(value).encode(), "application/json")

    def read_body(self, limit, json_body):
        """The request's body, of at most limit bytes; JSON for a POST."""
        length = self.headers.get("Content-Length", "")
        if not json_body:
            if length not in ("", "0"):
                raise Refused(HTTPStatus.BAD_REQUEST, "the request has no body")
            return b""
        if self.headers.get_content_type() != "application/json":
            raise Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "the body must be application/json")
        if not length.isdigit():
            raise Refused(HTTPStatus.LENGTH_REQUIRED, "the request needs a Content-Length")
        if int(length) > limit:
            raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"the body is larger than {limit} bytes")
        return self.rfile.read(int(length))

    def read_report(self, allowed):
        if self.headers.get_content_type() != "application/json":
            raise Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "the report must be application/json")
        length = self.headers.get("Content-Length", "")
        if not length.isdigit():
            raise Refused(HTTPStatus.LENGTH_REQUIRED, "the report needs a Content-Length")
        if int(length) > MAX_BODY:
            raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"the report is larger than {MAX_BODY} bytes")
        try:
            report = json.loads(self.rfile.read(int(length)))
        except ValueError:
            raise Refused(HTTPStatus.BAD_REQUEST, "the report is not JSON") from None
        if not isinstance(report, dict):
            raise Refused(HTTPStatus.BAD_REQUEST, "the report must be a JSON object")
        unknown = sorted(set(report) - allowed)
        if unknown:
            raise Refused(HTTPStatus.BAD_REQUEST, f"the report has unknown fields: {', '.join(unknown)}")
        return report

    # ---------------------------------------------------------- replies

    def text(self, status, text):
        self.reply(status, (text + "\n").encode())

    def reply(self, status, body, content_type="text/plain; charset=utf-8"):
        self.status = int(status)
        self.send_response(status)
        if body:
            self.send_header("Content-Type", content_type)
        # Settings and reports are never cached on the way.
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code="-", size="-"):
        # Routed requests are logged once, with their fields, by route();
        # a malformed request line never reaches it and is logged here.
        if not getattr(self, "routed", False):
            self.server.app.log("http", client=self.client_address[0], request=f"{self.requestline[:200]}",
                                status=int(code) if isinstance(code, int) else str(code))

    def log_error(self, format, *args):  # noqa: A002 - the name of the base class
        # Malformed requests: a bad request line, a URI too long.
        self.server.app.log("http-error", client=self.client_address[0], error=(format % args)[:200])

    def log_message(self, format, *args):  # noqa: A002 - the name of the base class
        pass


def _query(query):
    return {key: values[0] for key, values in parse_qs(query, keep_blank_values=True).items()}


def _printable(text):
    return "".join(character if character.isprintable() else " " for character in text)
