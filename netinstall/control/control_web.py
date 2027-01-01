"""The control page's HTTP service (pi-forge#88).

    GET  /                  every Pi, its rollout and the pending keys
    GET  /rollout?device=MAC&image=IMAGE&channel=CHANNEL
                            the confirmation of a rollout
    POST /rollouts/start    write the rollout: device, image, channel, wipe,
                            hostname (AO images)
    POST /rollouts/cancel   remove a rollout that is not installing: device
    POST /keys/approve, /keys/reject, /keys/forget   fingerprint
    GET  /style.css         the page's style
    GET  /healthz           200; the only request without an identity

Identity. Traefik's forward-auth to Authentik (NNTin/lair.nntin.xyz#37)
adds X-authentik-username and X-authentik-groups (groups separated by |);
lair's NetworkPolicy admits only Traefik to the pod. The page trusts these
headers and nothing else, and refuses a request without them, or whose
groups hold neither the configured group nor authentik Admins.

CSRF. Every POST needs an Origin of exactly https://<public host> and the
form field csrf: an HMAC of the username with a key the process makes at
start. A token is valid for its user only, and until the pod restarts.

Every answer has a Content-Security-Policy without scripts, and no answer
or log line holds a token, a password hash, a Wi-Fi setting or a key
(control_state).
"""
from dataclasses import dataclass
import hashlib
import hmac
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import secrets
from urllib.parse import parse_qs, urlsplit

from control_state import AO_DATA, IMAGES
from install_state import Refused
from kube_api import KubernetesError
import netinstall_devices

USERNAME = "X-authentik-username"
GROUPS = "X-authentik-groups"
ADMINS = "authentik Admins"
MAX_USERNAME = 150
MAX_GROUPS = 8192
# Printable, without control characters: what the log and the page show.
_USERNAME = re.compile(r"[^\x00-\x1f\x7f]{1,150}")
MAX_FORM = 4096
MAX_FIELDS = 16
REFRESH = 10
FORM_TYPE = "application/x-www-form-urlencoded"
HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; "
                                "base-uri 'none'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # same-origin, not no-referrer: under no-referrer a browser sends the
    # page's own form POSTs with "Origin: null", which check_origin refuses
    # (pi-forge#90). Other sites still get no referrer.
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}

STYLE = """\
body { font-family: system-ui, sans-serif; margin: 1.5rem; color: #1b1b1b; background: #fafafa; }
h1 { font-size: 1.4rem; margin: 0 0 .25rem; }
h2 { font-size: 1.1rem; margin-top: 2rem; }
table { border-collapse: collapse; width: 100%; background: #fff; }
th, td { border: 1px solid #d0d0d0; padding: .4rem .5rem; text-align: left; vertical-align: top; }
th { background: #eee; }
code { font-size: .9em; }
form { display: inline-block; margin: .15rem 0; }
.muted { color: #666; }
.warning { border: 2px solid #b00020; background: #fff0f0; padding: .75rem 1rem; }
.error { border: 1px solid #b00020; padding: .5rem 1rem; }
.state { font-weight: bold; }
"""


@dataclass(frozen=True)
class User:
    name: str
    groups: tuple


def identity(headers, group):
    """The User of Traefik's Authentik headers; Refused without them, with
    either header more than once, or without the group or authentik Admins."""
    usernames = headers.get_all(USERNAME) or []
    group_lines = headers.get_all(GROUPS) or []
    if len(usernames) != 1 or len(group_lines) != 1:
        raise Refused(HTTPStatus.FORBIDDEN, "this page is reached through Authentik only")
    name = usernames[0].strip()
    if not _USERNAME.fullmatch(name) or len(group_lines[0]) > MAX_GROUPS:
        raise Refused(HTTPStatus.FORBIDDEN, "this page is reached through Authentik only")
    groups = tuple(item.strip() for item in group_lines[0].split("|") if item.strip())
    if group not in groups and ADMINS not in groups:
        raise Refused(HTTPStatus.FORBIDDEN, f"{name} is not in the group {group}")
    return User(name, groups)


class Csrf:
    """The CSRF tokens: an HMAC of the username with a key of this process."""

    CONTEXT = b"pi-forge-control-csrf\n"

    def __init__(self, key=None):
        self.key = key or secrets.token_bytes(32)

    def token(self, user):
        return hmac.new(self.key, self.CONTEXT + user.name.encode(), hashlib.sha256).hexdigest()

    def check(self, user, token):
        return isinstance(token, str) and hmac.compare_digest(self.token(user).encode(), token.encode())


def check_origin(headers, public_host):
    """Refused unless the request's Origin is exactly the page's."""
    origins = headers.get_all("Origin") or []
    if origins != [f"https://{public_host}"]:
        raise Refused(HTTPStatus.FORBIDDEN, "the request does not come from this page")


def h(value):
    """value, escaped for HTML text and attributes."""
    return html.escape(str(value), quote=True)


def device_key(mac):
    return mac.replace(":", "-")


class App:
    """What the HTTP service serves: control is a control_state.Control."""

    def __init__(self, control, public_host, group, log, csrf=None):
        self.control, self.public_host, self.group, self.log = control, public_host, group, log
        self.csrf = csrf or Csrf()

    # ---------------------------------------------------------------- pages

    def page(self, title, body, user, refresh=False):
        meta = f'<meta http-equiv="refresh" content="{REFRESH}">' if refresh else ""
        return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width, initial-scale=1">{meta}'
                f'<title>{h(title)}</title><link rel="stylesheet" href="/style.css"></head><body>'
                f'<h1>{h(title)}</h1><p class="muted">Signed in as {h(user.name)}.</p>{body}</body></html>\n')

    def form(self, user, action, fields, label, extra=""):
        hidden = "".join(f'<input type="hidden" name="{h(name)}" value="{h(value)}">'
                         for name, value in {**fields, "csrf": self.csrf.token(user)}.items())
        return (f'<form method="post" action="{h(action)}">{hidden}{extra}'
                f'<button type="submit">{h(label)}</button></form>')

    def index(self, user):
        snapshot = self.control.snapshot()
        channels, listed = self.control.channels()
        parts = []
        if snapshot.settings_state != "valid":
            parts.append(f'<p class="error">The device settings are {h(snapshot.settings_state)}: the netinstall '
                         'server installs no device until they are valid.</p>')
        if not listed:
            parts.append('<p class="muted">GitHub\'s list of releases can\'t be read now: rollouts may choose '
                         'latest or nightly only.</p>')
        parts.append("<h2>Devices</h2>")
        if snapshot.devices:
            rows = "".join(self.device_row(user, device, channels) for device in snapshot.devices)
            parts.append("<table><thead><tr><th>Host name</th><th>MACs</th><th>Links</th><th>Running</th>"
                         "<th>Boot order</th><th>Last check-in</th><th>Network install</th><th>Rollout</th><th>Keys</th></tr></thead>"
                         f"<tbody>{rows}</tbody></table>")
        else:
            parts.append('<p class="muted">No devices: none in the device settings, and no approved agent.</p>')
        parts.append("<h2>Pending keys</h2>")
        if snapshot.pending:
            rows = "".join(
                f"<tr><td><code>{h(key.fingerprint)}</code></td><td>{h(key.hostname)}</td>"
                f"<td>{h(', '.join(key.macs))}</td><td>{h(key.enrolled)}</td><td>"
                + self.form(user, "/keys/approve", {"fingerprint": key.fingerprint}, "Approve")
                + " " + self.form(user, "/keys/reject", {"fingerprint": key.fingerprint}, "Reject")
                + "</td></tr>" for key in snapshot.pending)
            parts.append("<p>Compare each fingerprint with the one the device's agent printed before you approve "
                         "it.</p><table><thead><tr><th>Fingerprint</th><th>Host name</th><th>MACs</th>"
                         f"<th>Enrolled</th><th></th></tr></thead><tbody>{rows}</tbody></table>")
        else:
            parts.append('<p class="muted">No pending keys.</p>')
        return self.page("pi-forge control", "".join(parts), user, refresh=True)

    def device_row(self, user, device, channels):
        report = device.report
        links = report.links if report and not device.stale else "unknown"
        boot_order = "unknown"
        if report and not device.stale and report.network_first is not None:
            boot_order = report.boot_order + (", network first" if report.network_first else ", not network first")
        checked_in = report.time + (" (before its last install)" if device.stale else "") if report else "never"
        running = "unknown"
        if device.running:
            commit = f", <code>{h(device.running.commit[:12])}</code>" if device.running.commit else ""
            running = (f"{h(device.running.image)} {h(device.running.release or 'release unknown')}{commit} "
                       f'<span class="muted">(from the {h(device.running.source)})</span>')
        install = "yes" if device.installable else "no: " + h("; ".join(device.reasons))
        keys = "".join(
            f"<div><code>{h(key.fingerprint[:16])}</code> "
            + self.form(user, "/keys/forget", {"fingerprint": key.fingerprint}, "Forget") + "</div>"
            for key in device.keys) or '<span class="muted">none</span>'
        return (f'<tr id="{h(device.id)}"><td>{h(device.hostname or "unknown")}</td><td>{h(", ".join(device.macs))}</td>'
                f"<td>{h(links)}</td><td>{running}</td><td>{h(boot_order)}</td><td>{h(checked_in)}</td>"
                f"<td>{install}</td><td>{self.rollout_cell(user, device, channels)}</td><td>{keys}</td></tr>")

    def rollout_cell(self, user, device, channels):
        parts = []
        rollout = device.rollout
        if rollout is not None:
            parts.append(f'<div><span class="state">{h(rollout.state)}</span>: {h(rollout.image or "?")} from '
                         f'{h(rollout.channel or "?")}</div>')
            if rollout.wifi:
                parts.append("<div>Wi-Fi: set with this rollout</div>")
            if rollout.reason:
                parts.append(f"<div>The agent refused to reboot: {h(rollout.reason)}</div>")
            for error in rollout.errors:
                parts.append(f'<div class="error">{h(error)}</div>')
            if rollout.cancellable:
                parts.append(self.form(user, "/rollouts/cancel", {"device": device.mac}, "Cancel"))
        if device.can_roll_out:
            images = "".join(f'<option value="{h(image)}">{h(image)}</option>' for image in IMAGES)
            options = "".join(f'<option value="{h(channel)}">{h(channel)}</option>' for channel in channels)
            parts.append(f'<form method="get" action="/rollout"><input type="hidden" name="device" '
                         f'value="{h(device.mac)}"><select name="image" aria-label="Image">{images}</select> '
                         f'<select name="channel" aria-label="Channel">{options}</select> '
                         '<button type="submit">Roll out…</button></form>')
        elif not device.installable and rollout is None:
            parts.append('<span class="muted">no rollout</span>')
        return "".join(parts)

    def confirm(self, user, query):
        mac, image, channel = (query.get(name, [""])[0] for name in ("device", "image", "channel"))
        device = self.control.check_rollout(self.control.snapshot(), mac, image, channel)
        warning = (f"<p>This network installs {h(image)} from {h(channel)} on <strong>{h(device.hostname)}</strong> "
                   f"({h(device.mac)}). <strong>It wipes the device's disk</strong>: everything on it is lost, "
                   "and the device gets new SSH host keys.")
        if device.wipes_ao(image):
            warning += f" That includes AO's data in <code>{h(AO_DATA)}</code>."
        warning += "</p>"
        extra = ('<p><label><input type="checkbox" name="wipe" value="yes" required> '
                 "I understand that the disk is wiped.</label></p>")
        if device.wipes_ao(image):
            extra += (f'<p><label>Type the host name <code>{h(device.hostname)}</code> to confirm: '
                      '<input type="text" name="hostname" autocomplete="off" required></label></p>')
        # pi-forge#104: write-only, in the POST form only; never filled in.
        extra += ('<fieldset><legend>Wi-Fi for this install (optional)</legend>'
                  '<p class="muted">Leave it empty to keep the Wi-Fi of the device settings. The page never shows '
                  "these values again.</p>"
                  '<p><label>Network name <input type="text" name="wifi_ssid" maxlength="32" autocomplete="off">'
                  '</label> <label>Passphrase <input type="password" name="wifi_passphrase" maxlength="64" '
                  'autocomplete="off"></label> <label>Country <input type="text" name="wifi_country" '
                  'maxlength="2" size="2" placeholder="DE" autocomplete="off"></label></p>'
                  '<p class="muted">Leave the passphrase empty for an open network.</p></fieldset>')
        body = (f'<div class="warning">{warning}</div>'
                + self.form(user, "/rollouts/start", {"device": device.mac, "image": image, "channel": channel},
                            "Wipe and install", extra)
                + ' <p><a href="/">Back</a></p>')
        return self.page(f"Roll out to {device.hostname}", body, user)

    def error_page(self, user, status, text):
        body = f'<p class="error">{h(text)}</p><p><a href="/">Back to the devices</a></p>'
        if user is None:
            return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><title>{status.value} '
                    f'{h(status.phrase)}</title></head><body>{body}</body></html>\n')
        return self.page(f"{status.value} {status.phrase}", body, user)

    # -------------------------------------------------------------- actions

    def act(self, user, path, form):
        """Carry out a POST; the device or key it was for, as an anchor."""
        def field(name):
            values = form.get(name, [])
            if len(values) > 1:
                raise Refused(HTTPStatus.BAD_REQUEST, f"{name} is given more than once")
            return values[0] if values else ""

        mac = field("device")
        if mac and not netinstall_devices.MAC.fullmatch(mac):
            raise Refused(HTTPStatus.BAD_REQUEST, "device must be the MAC of a device")
        if path == "/rollouts/start":
            wifi = {"ssid": field("wifi_ssid"), "password": field("wifi_passphrase"), "country": field("wifi_country")}
            if not any(wifi.values()):
                wifi = None
            elif not wifi["ssid"] or not wifi["country"]:
                raise Refused(HTTPStatus.BAD_REQUEST, "Wi-Fi: give the network name and the country, or leave "
                                                      "all three fields empty")
            else:
                wifi["country"] = wifi["country"].strip()
            self.control.start_rollout(mac, field("image"), field("channel"), field("wipe") == "yes",
                                       field("hostname").strip(), user.name, wifi=wifi)
            return device_key(mac)
        if path == "/rollouts/cancel":
            self.control.cancel_rollout(mac, user.name)
            return device_key(mac)
        actions = {"/keys/approve": self.control.approve, "/keys/reject": self.control.reject,
                   "/keys/forget": self.control.forget}
        if path in actions:
            actions[path](field("fingerprint"), user.name)
            return ""
        raise Refused(HTTPStatus.NOT_FOUND, "not found")


def query(text):
    """The fields of a query or form; Refused for one with too many."""
    try:
        return parse_qs(text, keep_blank_values=True, max_num_fields=MAX_FIELDS)
    except ValueError:
        raise Refused(HTTPStatus.BAD_REQUEST, "the form is not valid") from None


GET_PAGES = ("/", "/rollout", "/style.css")
POST_PAGES = ("/rollouts/start", "/rollouts/cancel", "/keys/approve", "/keys/reject", "/keys/forget")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, app):
        super().__init__(address, Handler)
        self.app = app


class Handler(BaseHTTPRequestHandler):
    server_version = "pi-forge-control"
    sys_version = ""
    # A slow client gives up its thread after this many seconds.
    timeout = 30

    def log_message(self, format, *args):  # noqa: A002 - the name of the base class
        pass

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_HEAD(self):
        self.answer(HTTPStatus.METHOD_NOT_ALLOWED, "text/plain; charset=utf-8", b"")

    def route(self, method):
        app = self.server.app
        url = urlsplit(self.path)
        self.fields = {"method": method, "path": url.path[:200]}
        user = None
        try:
            if method == "GET" and url.path == "/healthz":
                self.answer(HTTPStatus.OK, "text/plain; charset=utf-8", b"ok\n", log=False)
                return
            user = identity(self.headers, app.group)
            self.fields["user"] = user.name
            pages = GET_PAGES if method == "GET" else POST_PAGES
            if url.path not in pages:
                other = POST_PAGES if method == "GET" else GET_PAGES
                raise Refused(HTTPStatus.METHOD_NOT_ALLOWED if url.path in other else HTTPStatus.NOT_FOUND,
                              "not found" if url.path not in other else f"{method} is not allowed here")
            if method == "POST":
                self.post(app, user, url.path)
            elif url.path == "/style.css":
                self.answer(HTTPStatus.OK, "text/css; charset=utf-8", STYLE.encode())
            elif url.path == "/rollout":
                self.html(HTTPStatus.OK, app.confirm(user, query(url.query)))
            else:
                self.html(HTTPStatus.OK, app.index(user))
        except Refused as refusal:
            self.fields["reason"] = refusal.text
            self.html(refusal.status, app.error_page(user, refusal.status, refusal.text))
        except KubernetesError as error:
            # The message names the object and the status, never its data.
            self.fields["error"] = str(error)
            status = HTTPStatus.SERVICE_UNAVAILABLE
            self.html(status, app.error_page(user, status, "the cluster can't be read now; try again shortly"))
        except Exception as error:  # noqa: BLE001 - every request gets an answer
            # The class only: a message might quote what failed.
            self.fields["error"] = error.__class__.__name__
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            self.html(status, app.error_page(user, status, "something went wrong; the pod's log has the request"))

    def post(self, app, user, path):
        check_origin(self.headers, app.public_host)
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != FORM_TYPE:
            raise Refused(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, f"the form must be {FORM_TYPE}")
        length = self.headers.get("Content-Length", "")
        if not length.isdigit():
            raise Refused(HTTPStatus.LENGTH_REQUIRED, "the form needs a Content-Length")
        if int(length) > MAX_FORM:
            raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "the form is too large")
        try:
            form = query(self.rfile.read(int(length)).decode("utf-8"))
        except UnicodeDecodeError:
            raise Refused(HTTPStatus.BAD_REQUEST, "the form is not valid") from None
        if not app.csrf.check(user, (form.get("csrf") or [""])[0]) or len(form.get("csrf", [])) != 1:
            raise Refused(HTTPStatus.FORBIDDEN, "the form is not from this page, or from before a restart; "
                                                "reload the page")
        anchor = app.act(user, path, form)
        self.redirect("/" + (f"#{anchor}" if anchor else ""))

    def redirect(self, location):
        self.status = HTTPStatus.SEE_OTHER
        self.send_response(self.status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.log_request_line()

    def html(self, status, text):
        self.answer(status, "text/html; charset=utf-8", text.encode())

    def answer(self, status, content_type, body, log=True):
        self.status = status
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        if log:
            self.log_request_line()

    def log_request_line(self):
        fields = getattr(self, "fields", {"method": self.command, "path": urlsplit(self.path).path[:200]})
        self.server.app.log("request", status=int(self.status), **fields)
