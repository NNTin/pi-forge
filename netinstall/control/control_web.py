"""The control page's HTTP service (pi-forge#88).

    GET  /                  every Pi, its rollout and the pending keys
    GET  /rollout?device=MAC&image=IMAGE&channel=CHANNEL
                            the confirmation of a rollout, with the form of
                            every setting the image's manifest entry allows
                            (rollout_form, pi-forge#117)
    POST /rollouts/start    write the rollout: device, image, channel, wipe,
                            confirm_hostname (AO images), and the settings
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
or log line holds a token, a login password or its hash, a Wi-Fi passphrase
or an SSH key (control_state): the page shows keys by their fingerprints, a
password and a passphrase only as set or not, and their fields are always
empty. The values of a rollout's settings are in the POST body only; a login
password is hashed at once, as Imager does (pi-forge#118), and dropped. The
log names the settings set, and says "password": true for a login password.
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
import imager_settings
from install_state import Refused
from kube_api import KubernetesError
import netinstall_devices
import rollout_form

USERNAME = "X-authentik-username"
GROUPS = "X-authentik-groups"
ADMINS = "authentik Admins"
MAX_USERNAME = 150
MAX_GROUPS = 8192
# Printable, without control characters: what the log and the page show.
_USERNAME = re.compile(r"[^\x00-\x1f\x7f]{1,150}")
# A rollout's form: up to netinstall_devices.MAX_SSH_KEYS SSH keys, which
# rollouts.MAX_VALUE fits, URL-encoded, and every other setting.
MAX_FORM = 32 * 1024
# pi-forge's own fields, a field per rollout setting, each password's
# confirmation and each mode group's.
MAX_FIELDS = 16 + len(netinstall_devices.ROLLOUT_SETTINGS) + rollout_form.CONFIRMATIONS + len(rollout_form.MODE_GROUPS)
# The rollout form's fields that are pi-forge's own: every other is a setting.
ROLLOUT_OWN_FIELDS = ("device", "image", "channel", "wipe", "confirm_hostname", "csrf")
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
fieldset { margin: 1rem 0; background: #fff; }
.settings th { width: 12rem; }
.settings td { width: 50%; }
.settings label { margin-right: .75rem; white-space: nowrap; }
textarea { width: 100%; font-family: monospace; }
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
            for label, text in rollout.settings:
                parts.append(f"<div>{h(label)}: {h(text)}</div>")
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
        confirmation = self.control.confirmation(mac, image, channel)
        device, form = confirmation.device, confirmation.form
        warning = (f"<p>This network installs {h(image)} from {h(channel)} (release "
                   f"{h(confirmation.release.tag)}) on <strong>{h(device.hostname)}</strong> ({h(device.mac)}). "
                   "<strong>It wipes the device's disk</strong>: everything on it is lost, and the device gets new "
                   "SSH host keys.")
        if device.wipes_ao(image):
            warning += f" That includes AO's data in <code>{h(AO_DATA)}</code>."
        warning += "</p>"
        extra = ('<p><label><input type="checkbox" name="wipe" value="yes" required> '
                 "I understand that the disk is wiped.</label></p>")
        if device.wipes_ao(image):
            extra += (f'<p><label>Type the current host name <code>{h(device.hostname)}</code> to confirm: '
                      '<input type="text" name="confirm_hostname" autocomplete="off" required></label></p>')
        extra += self.settings_form(form)
        body = (f'<div class="warning">{warning}</div>'
                + self.image_choice(device, image, channel)
                + self.form(user, "/rollouts/start", {"device": device.mac, "image": image, "channel": channel},
                            "Wipe and install", extra)
                + self.not_on_the_form(form)
                + ' <p><a href="/">Back</a></p>')
        return self.page(f"Roll out to {device.hostname}", body, user)

    def image_choice(self, device, image, channel):
        """A form that reloads the confirmation for another image or channel:
        the settings differ by image (no scripts, so a button)."""
        channels, _ = self.control.channels()
        images = "".join(f'<option value="{h(name)}"{" selected" if name == image else ""}>{h(name)}</option>'
                         for name in IMAGES)
        options = "".join(f'<option value="{h(name)}"{" selected" if name == channel else ""}>{h(name)}</option>'
                          for name in dict.fromkeys((*channels, channel)))
        return (f'<form method="get" action="/rollout"><input type="hidden" name="device" value="{h(device.mac)}">'
                f'<select name="image" aria-label="Image">{images}</select> '
                f'<select name="channel" aria-label="Channel">{options}</select> '
                '<button type="submit">Show the settings of this image</button></form>'
                '<p class="muted">The settings below are those this image allows in this release; another image '
                "may allow others.</p>")

    def settings_form(self, form):
        """The rollout form's settings, generated from the registry for the
        manifest entry (rollout_form.Form): a row per field, in the
        registry's order, each with keep as its default."""
        rows, grouped = [], set()
        for field in form.fields:
            group = form.group(field.group) if field.group else None
            if group is not None and group.name not in grouped:
                grouped.add(group.name)
                rows.append(self.group_row(form, group))
            rows.append(self.field_row(form, field))
        for rule in form.rules:
            setting = rule.setting
            rows.append(f"<tr><th>{h(setting.label)}</th><td>a rule of this image</td>"
                        f"<td>{h(setting.explanation)} {h(form.effect(setting))}.</td></tr>")
        return (f'<fieldset><legend>Settings for this install ({h(form.family)})</legend>'
                "<p class=\"muted\">Every setting keeps the device's by default. Change only what this install "
                "should set: the rollout holds only the settings you change, and the device settings the rest. "
                "The page never shows a passphrase or a password.</p>"
                f'<table class="settings"><tbody>{"".join(rows)}</tbody></table></fieldset>')

    @staticmethod
    def explanation(form, setting):
        return (f"{h(setting.explanation)}<br><span class=\"muted\">Default: {h(setting.default)}. "
                f"On {h(form.family)}: {h(form.effect(setting))}.</span>")

    def group_row(self, form, group):
        now = "the device has one" if group.present else "the device has none"
        radios = " ".join(
            f'<label><input type="radio" name="{h(group.name)}" value="{value}"{" checked" if value == "keep" else ""}>'
            f"{h(text)}</label>"
            for value, text in ((rollout_form.KEEP, f"keep the device's ({now})"),
                                (rollout_form.SET, "set it as below"), (rollout_form.NO, group.none)))
        return (f'<tr><th>{h(group.label)}</th><td>{radios}</td><td>To change it, choose "set it as below": the '
                "fields below apply only then.</td></tr>")

    def field_row(self, form, field):
        setting, name = field.setting, h(field.name)
        kind = field.kind
        # A field of a mode group the device doesn't have, such as its Wi-Fi.
        absent = bool(field.group) and not form.group(field.group).present
        if kind == imager_settings.BOOLEAN:
            now = {True: "on", False: "off"}.get(field.current, "none" if absent else "unknown")
            control = " ".join(
                f'<label><input type="radio" name="{name}" value="{value}"{" checked" if value == "keep" else ""}>'
                f"{h(text)}</label>"
                for value, text in ((rollout_form.KEEP, f"keep ({now})"), (rollout_form.ON, "on"),
                                    (rollout_form.OFF, "off")))
        elif kind == imager_settings.CHOICE:
            labels = {choice.value: choice.imager for choice in setting.field.choices}
            now = labels.get(field.current, "unknown")
            options = "".join(f'<option value="{h(choice.value)}">{h(choice.imager)}</option>'
                              for choice in field.choices)
            control = (f'<select name="{name}" aria-label="{h(setting.label)}">'
                       f'<option value="keep" selected>keep ({h(now)})</option>{options}</select>')
        elif kind == imager_settings.TEXT:
            value = field.current if isinstance(field.current, str) else ""
            hint = "Leave it to keep the device's" + ("; empty: not set." if field.clearable else ".")
            control = (f'<input type="text" name="{name}" value="{h(value)}" aria-label="{h(setting.label)}" '
                       f'autocomplete="off"><br><span class="muted">{h(hint)}</span>')
        elif kind == imager_settings.SECRET:
            fact = {True: "set", False: "none"}.get(field.current, "unknown")
            control = (f'<input type="password" name="{name}" aria-label="{h(setting.label)}" '
                       f'autocomplete="new-password"><br><span class="muted">The device\'s: {h(fact)}. Empty keeps '
                       "it for the same network.</span>")
        elif kind == imager_settings.PASSWORD:
            control = self.password_inputs(form, field)
        elif kind == imager_settings.KEYS:
            fingerprints = field.current if isinstance(field.current, tuple) else None
            now = ("".join(f"<br><code>{h(fingerprint)}</code>" for fingerprint in fingerprints) or " none") \
                if fingerprints is not None else " unknown"
            control = (f'<textarea name="{name}" rows="3" aria-label="{h(setting.label)}" autocomplete="off" '
                       f'spellcheck="false"></textarea><br><span class="muted">One public key per line; empty keeps '
                       f"the device's:{now}</span>")
        else:
            raise ValueError(f"the page has no field for the kind {kind} of {setting.name}")
        return f"<tr><th>{h(setting.label)}</th><td>{control}</td><td>{self.explanation(form, setting)}</td></tr>"

    @staticmethod
    def password_inputs(form, field):
        """A password and its confirmation, as on Imager's user page:
        always empty, both empty keep the device's. For an entry that
        declares user_required, both are required unless the device has a
        password."""
        setting, (typed, confirmation) = field.setting, field.inputs
        fact = {True: "set", False: "none"}.get(field.current, "unknown")
        required = " required" if form.user_required and field.current is not True else ""
        note = (f"The device's: {fact}. Type the same password in both to set it; both empty keep the device's. "
                f"It is hashed at once, as Imager does for this release ({form.hashing.algorithm}), and only the "
                "hash is kept.")
        if form.hashing != imager_settings.YESCRYPT and field.current is True:
            note += (" This release predates yescrypt: if the device's hash is a yescrypt one, the rollout is "
                     "refused, so type the password again.")
        if required:
            note += f" {rollout_form.USER_REQUIRED}."
        return (f'<input type="password" name="{h(typed)}" aria-label="{h(setting.label)}" '
                f'autocomplete="new-password"{required}><br>'
                f'<input type="password" name="{h(confirmation)}" aria-label="Confirm {h(setting.label.lower())}" '
                f'autocomplete="new-password"{required}><br><span class="muted">{h(note)}</span>')

    @staticmethod
    def not_on_the_form(form):
        """What the entry doesn't offer, what pi-forge excludes and what it
        doesn't support yet, each with why."""
        parts = []

        def items(offers):
            return "".join(f"<li>{h(offer.setting.label)}: {h(offer.reason)}</li>" for offer in offers)

        if form.excluded:
            parts.append(f"<h2>Not supported by pi-forge</h2><ul>{items(form.excluded)}</ul>")
        unsupported = items(form.not_supported_yet) + "".join(
            f"<li>The {h(capability.side)} capability <code>{h(capability.name)}</code>: not supported yet</li>"
            for capability in form.unsupported_capabilities)
        if unsupported:
            parts.append(f"<h2>Not supported yet</h2><p>This image declares them, and pi-forge doesn't support them "
                         f"yet.</p><ul>{unsupported}</ul>")
        if form.not_offered:
            parts.append(f"<h2>Not offered for this image</h2><ul>{items(form.not_offered)}</ul>")
        return "".join(parts)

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
            settings = {name: field(name) for name in form if name not in ROLLOUT_OWN_FIELDS}
            self.control.start_rollout(mac, field("image"), field("channel"), field("wipe") == "yes",
                                       field("confirm_hostname").strip(), user.name, settings)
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
