#!/usr/bin/env python3
"""The device settings of the network install: the key devices.yaml of the
Kubernetes Secret that the server mounts (pi-forge#56).

    netinstall_devices.py check FILE    validate a devices.yaml and list its
                                        devices without any secret value
    netinstall_devices.py apply [FILE]  check it, refuse it unless its mode
                                        is 0600, and create or update the
                                        Secret pi-forge-devices (key
                                        devices.yaml) in the namespace
                                        pi-forge with kubectl; FILE defaults
                                        to ~/.config/pi-forge/devices.yaml

The file has the settings shared by every device under `defaults`, and those
of each device under `devices`, by its device key: the MAC of its Ethernet
port in lower case, which the bootloader's DHCP request carries (pi-forge#54).
A device's own value of a field replaces the default as a whole; null removes
it. netinstall/devices.example.yaml shows every field, with placeholders.

    image                one of the four Pi 4 images (IMAGES); the Pi 3
                         images are refused
    channel              a v* release tag, latest (the newest v* release) or
                         nightly
    disk                 sd or usb
    hostname             per device only
    user.name            the login user
    user.password_hash   a crypt(3) hash, optional; a plain password is
                         refused
    ssh_authorized_keys  one or more SSH public keys
    passwordless_sudo    true or false (the default)
    wifi                 ssid, password (left out for an open network) and
                         country, optional
    timezone, keyboard   optional
    agent.enabled        true or false (the default): whether the install
                         sets up the device's pi-forge agent (pi-forge#86)
    install_token        per device only: changing it installs the device
                         again

The install token is also what the server takes as proof that an install
report comes from the device's installer, and not from a LAN peer that knows
only the device's MAC: it must be at least 22 characters, as from
`python3 -c 'import secrets; print(secrets.token_urlsafe(16))'`, and differ
from the token of every other device. Treat it as secret.

Errors name the device and the field. They never hold the value of a
password hash, a Wi-Fi network, a passphrase, an install token or a key, and
neither does the repr of a Device. Rendering is imager_cloudinit's, for the
init_format of the device's image.
"""
import argparse
import base64
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys

import yaml

import imager_cloudinit

# The key of the Secret, and the name of the file that becomes it.
SECRET_KEY = "devices.yaml"
# Where apply puts it: the Secret that the chart's devicesSecret names on
# NNTin's cluster, in the namespace of the netinstall release.
NAMESPACE = "pi-forge"
SECRET_NAME = "pi-forge-devices"
FIELD_MANAGER = "pi-forge-devices"
# What a client-side kubectl apply leaves on the object: a copy of it.
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
# The real file, outside Git.
DEFAULT_FILE = Path("~/.config/pi-forge/devices.yaml")


@dataclass(frozen=True)
class Image:
    """A release image a device can get."""

    name: str
    init_format: str

    @property
    def asset(self):
        """The image's file name among the release assets."""
        return f"{self.name}.img.xz"


# The images that boot a Raspberry Pi 4, by name: the release asset without
# .img.xz, as in os/*/matrix.json.
IMAGES = {
    image.name: image
    for image in (
        Image("pi-forge-ao", imager_cloudinit.RASPBERRY_PI_OS),
        Image("pi-forge-emeet", imager_cloudinit.RASPBERRY_PI_OS),
        Image("pi-forge-nixos-ao-rpi4", imager_cloudinit.NIXOS),
        Image("pi-forge-nixos-emeet-rpi4", imager_cloudinit.NIXOS),
    )
}
# Raspberry Pi 3 images: the network install is for the Pi 4 only (#30).
PI3_IMAGES = ("pi-forge-nixos-ao-rpi3", "pi-forge-nixos-emeet-rpi3")

CHANNEL = re.compile(r"latest|nightly|v[0-9A-Za-z][0-9A-Za-z._-]*")
DISKS = ("sd", "usb")
MAC = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
# crypt(3) hashes that libxcrypt on Raspberry Pi OS and NixOS checks:
# yescrypt, gost-yescrypt, scrypt, SHA-512, SHA-256 and bcrypt.
PASSWORD_HASH = re.compile(r"\$(y|gy|7|6|5|2[aby])\$[./0-9A-Za-z$=,]{20,}")
SSH_KEY_TYPES = (
    "ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
)
COUNTRY = re.compile(r"[A-Za-z]{2}")
TIMEZONE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*")
KEYBOARD = re.compile(r"[a-z][a-z0-9_]{0,31}")
# 22 characters of token_urlsafe(16) are 128 random bits. The installer takes
# up to 128 printable characters without spaces; these need no escaping in a
# URL either.
INSTALL_TOKEN = re.compile(r"[A-Za-z0-9._~-]{22,128}")

FIELDS = (
    "image", "channel", "disk", "hostname", "user", "ssh_authorized_keys", "passwordless_sudo",
    "wifi", "timezone", "keyboard", "agent", "install_token",
)
DEVICE_ONLY = ("hostname", "install_token")
REQUIRED = ("image", "channel", "disk", "hostname", "user", "ssh_authorized_keys", "install_token")


@dataclass(frozen=True)
class Wifi:
    ssid: str = field(repr=False)
    country: str
    # Empty: an open network.
    password: str = field(default="", repr=False)


@dataclass(frozen=True)
class Device:
    """The validated settings of one device."""

    key: str
    image: Image
    channel: str
    disk: str
    hostname: str
    user: str
    ssh_authorized_keys: tuple = field(repr=False)
    install_token: str = field(repr=False)
    password_hash: str = field(default="", repr=False)
    passwordless_sudo: bool = False
    wifi: Wifi = field(default=None, repr=False)
    timezone: str = ""
    keyboard: str = ""
    agent_enabled: bool = False

    def imager_settings(self):
        wifi = self.wifi or Wifi(ssid="", country="")
        return imager_cloudinit.Settings(
            hostname=self.hostname, timezone=self.timezone, keyboard=self.keyboard,
            user=self.user, password_hash=self.password_hash, passwordless_sudo=self.passwordless_sudo,
            # SSH is on, with public-key login, exactly when there are keys.
            ssh_enabled=bool(self.ssh_authorized_keys), ssh_keys=self.ssh_authorized_keys,
            # A network without a passphrase is open.
            wifi_ssid=wifi.ssid, wifi_password=wifi.password, wifi_open=bool(wifi.ssid) and not wifi.password,
            wifi_country=wifi.country,
        )

    def cloud_init(self, agent=None):
        """{file name: contents}: what Imager writes to the boot partition.

        agent, an AgentEnrollment, adds the agent's configuration to
        user-data when the device enables the agent; otherwise user-data is
        exactly Imager's."""
        files = imager_cloudinit.files(self.imager_settings(), self.image.init_format)
        if agent is not None and self.agent_enabled:
            files["user-data"] = agent.add_to(files["user-data"])
        return files

    def cmdline_append(self):
        """What Imager appends to the boot partition's cmdline.txt for the
        device: the Wi-Fi country as the kernel's regulatory domain, or ""."""
        return imager_cloudinit.cmdline_append(self.imager_settings(), self.image.init_format)


# Where the install leaves the agent's configuration (pi-forge#87), for the
# agent of pi-forge#89: root's only, as it holds the enrollment proof.
AGENT_CONFIG = "/var/lib/pi-forge-agent/enrollment.json"


@dataclass(frozen=True)
class AgentEnrollment:
    """What an install tells the device's agent: the network install
    server's LAN address and port, and a one-time enrollment proof."""

    server: str
    proof: str = field(repr=False)

    def add_to(self, user_data):
        """user-data with a write_files entry of the agent's configuration.

        Imager's user-data has no write_files of its own, so the entry is a
        top-level key after the others: cloud-init's write-files module
        writes it on both families (os/nixos/modules/base.nix runs it)."""
        # One line, so that YAML keeps it on one line too.
        content = json.dumps({"enrollment_proof": self.proof, "server": self.server}, sort_keys=True)
        entry = {"write_files": [{"path": AGENT_CONFIG, "owner": "root:root", "permissions": "0600",
                                  "content": content}]}
        base = user_data.rstrip("\n") if user_data else "#cloud-config"
        return base + "\n" + yaml.safe_dump(entry, sort_keys=False, width=1 << 16)


class SchemaError(Exception):
    """The file is not valid; errors holds one readable line per problem."""

    def __init__(self, errors):
        super().__init__("\n".join(errors))
        self.errors = list(errors)


class Invalid(Exception):
    """One field's value is not valid. The message never holds the value."""

    def __init__(self, message, path=""):
        super().__init__(message)
        self.path = path


# ------------------------------------------------------------------ YAML

class _Loader(yaml.SafeLoader):
    """yaml.SafeLoader that refuses a key given twice in one mapping.

    PyYAML keeps the last one silently, which would drop a device.
    """

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    continue
                key = self.construct_object(key_node, deep=True)
                try:
                    duplicate = key in seen
                except TypeError:
                    raise yaml.constructor.ConstructorError(
                        None, None, "a key is not a plain value", key_node.start_mark) from None
                if duplicate:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"the key {key!r} is given twice", key_node.start_mark)
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


def parse(text):
    """The YAML document. Errors name the place only, never a line's text."""
    try:
        return yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark or error.context_mark
        where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark else ""
        raise SchemaError([f"not valid YAML: {where}{error.problem or error.context}"]) from None
    except yaml.YAMLError:
        raise SchemaError(["not valid YAML"]) from None


# ------------------------------------------------------------ the fields

def _kind(value):
    """What YAML read a value as, for an error."""
    if isinstance(value, bool):
        return "true or false"
    if value is None:
        return "null"
    return {int: "a number", float: "a number", str: "a string", list: "a list", dict: "a mapping"}.get(
        type(value), type(value).__name__)


def _string(value, what="a string"):
    if not isinstance(value, str):
        hint = "; quote it" if isinstance(value, (bool, int, float)) else ""
        raise Invalid(f"must be {what}, YAML read {_kind(value)}{hint}")
    return value


def _mapping(value, allowed, path=""):
    if not isinstance(value, dict):
        raise Invalid(f"must be a mapping, YAML read {_kind(value)}", path)
    for key in value:
        if key not in allowed:
            raise Invalid(f"unknown field; the fields are {', '.join(allowed)}", f"{path}.{key}" if path else str(key))
    return value


def _image(value):
    name = _string(value)
    if name in PI3_IMAGES:
        raise Invalid(f"{name} is a Raspberry Pi 3 image; the network install is for the Raspberry Pi 4 only")
    if name not in IMAGES:
        raise Invalid(f"{name!r} is not a Pi 4 image; use one of {', '.join(IMAGES)}")
    return IMAGES[name]


def _channel(value):
    channel = _string(value)
    if not CHANNEL.fullmatch(channel):
        raise Invalid(f"{channel!r} is no channel; use a v* release tag, latest or nightly")
    return channel


def _disk(value):
    disk = _string(value)
    if disk not in DISKS:
        raise Invalid(f"{disk!r} is no disk; use sd or usb")
    return disk


def _hostname(value):
    hostname = _string(value)
    if not HOSTNAME.fullmatch(hostname):
        raise Invalid(f"{hostname!r} is no host name: 1 to 63 lower-case letters, digits and hyphens, "
                      "neither first nor last a hyphen")
    return hostname


def _user(value):
    if isinstance(value, dict) and "password" in value:
        raise Invalid("a plain password is refused; give password_hash, such as `mkpasswd -m yescrypt` prints",
                      "user.password")
    user = _mapping(value, ("name", "password_hash"), "user")
    if "name" not in user:
        raise Invalid("missing", "user.name")
    try:
        name = _string(user["name"])
    except Invalid as error:
        raise Invalid(str(error), "user.name") from None
    if not USER.fullmatch(name) or name == "root":
        raise Invalid(f"{name!r} is no user name: a lower-case letter or _ first, then up to 31 lower-case "
                      "letters, digits, _ and -; not root", "user.name")
    password_hash = user.get("password_hash")
    if password_hash is not None:
        if not isinstance(password_hash, str) or not PASSWORD_HASH.fullmatch(password_hash):
            raise Invalid("must be a crypt(3) hash ($y$..., $6$..., ...), such as `mkpasswd -m yescrypt` prints; "
                          "a plain password is refused", "user.password_hash")
    return name, password_hash or ""


def _ssh_key(text):
    """Why the text is not one SSH public key, or None."""
    if not isinstance(text, str):
        return f"must be a string, YAML read {_kind(text)}"
    if "PRIVATE KEY" in text:
        return "is a private key; give the public key, the line of the .pub file"
    if "\n" in text.strip() or "\r" in text:
        return "must be one line"
    parts = text.split(None, 2)
    if len(parts) < 2 or parts[0] not in SSH_KEY_TYPES:
        return f"must be a public key line: TYPE KEY [COMMENT], with TYPE one of {', '.join(SSH_KEY_TYPES)}"
    try:
        blob = base64.b64decode(parts[1], validate=True)
        (length,) = struct.unpack_from(">I", blob)
        embedded = blob[4:4 + length].decode("ascii")
    except (ValueError, struct.error, UnicodeDecodeError):
        return "its key is not valid base64 of an SSH public key"
    if embedded != parts[0]:
        return f"its key is of type {embedded}, the line says {parts[0]}"
    return None


def _ssh_authorized_keys(value):
    if not isinstance(value, list) or not value:
        raise Invalid(f"must be a list of one or more SSH public keys, YAML read {_kind(value)}")
    for number, key in enumerate(value, 1):
        problem = _ssh_key(key)
        if problem:
            raise Invalid(f"key {number} {problem}")
    return tuple(key.strip() for key in value)


def _passwordless_sudo(value):
    if not isinstance(value, bool):
        raise Invalid(f"must be true or false, YAML read {_kind(value)}")
    return value


def _wifi(value):
    wifi = _mapping(value, ("ssid", "password", "country"), "wifi")
    for name in ("ssid", "country"):
        if name not in wifi:
            raise Invalid("missing", f"wifi.{name}")
    ssid = wifi["ssid"]
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or _has_control(ssid):
        raise Invalid("must be a string of 1 to 32 bytes without control characters", "wifi.ssid")
    country = wifi["country"]
    if not isinstance(country, str) or not COUNTRY.fullmatch(country):
        hint = " (YAML reads NO as false: quote it)" if isinstance(country, bool) else ""
        raise Invalid(f"must be a two-letter country code such as DE{hint}", "wifi.country")
    password = wifi.get("password")
    if password is not None:
        if not isinstance(password, str) or not (
                (8 <= len(password) <= 63 and all(0x20 <= ord(c) < 0x7F for c in password))
                or re.fullmatch(r"[0-9A-Fa-f]{64}", password)):
            raise Invalid("must be 8 to 63 printable ASCII characters or 64 hex digits; "
                          "leave it out for an open network", "wifi.password")
    return Wifi(ssid=ssid, country=country.upper(), password=password or "")


def _has_control(text):
    return any(ord(c) < 0x20 or 0x7F <= ord(c) < 0xA0 for c in text)


def _timezone(value):
    timezone = _string(value)
    if len(timezone) > 64 or not TIMEZONE.fullmatch(timezone):
        raise Invalid(f"{timezone!r} is no time zone name such as Europe/Berlin")
    return timezone


def _keyboard(value):
    keyboard = _string(value)
    if not KEYBOARD.fullmatch(keyboard):
        raise Invalid(f"{keyboard!r} is no keyboard layout such as de or us")
    return keyboard


def _agent(value):
    agent = _mapping(value, ("enabled",), "agent")
    if "enabled" not in agent:
        raise Invalid("missing", "agent.enabled")
    if not isinstance(agent["enabled"], bool):
        raise Invalid(f"must be true or false, YAML read {_kind(agent['enabled'])}", "agent.enabled")
    return agent["enabled"]


def _install_token(value):
    if not isinstance(value, str) or not INSTALL_TOKEN.fullmatch(value):
        raise Invalid("must be 22 to 128 letters, digits and . _ ~ -, such as "
                      "`python3 -c 'import secrets; print(secrets.token_urlsafe(16))'` prints")
    return value


CHECKS = {
    "image": _image,
    "channel": _channel,
    "disk": _disk,
    "hostname": _hostname,
    "user": _user,
    "ssh_authorized_keys": _ssh_authorized_keys,
    "passwordless_sudo": _passwordless_sudo,
    "wifi": _wifi,
    "timezone": _timezone,
    "keyboard": _keyboard,
    "agent": _agent,
    "install_token": _install_token,
}


def _section(values, where, errors, device_only_allowed):
    """The checked fields of defaults or of one device, and the names given.

    None values stay None. A field that is given but not valid is among the
    names, not among the checked fields: its error is reported, not as
    missing.
    """
    if not isinstance(values, dict):
        errors.append(f"{where}: must be a mapping of fields, YAML read {_kind(values)}")
        return {}, set()
    checked = {}
    for name, value in values.items():
        if name not in CHECKS:
            errors.append(f"{where}: {name}: unknown field; the fields are {', '.join(FIELDS)}")
            continue
        if name in DEVICE_ONLY and not device_only_allowed:
            errors.append(f"{where}: {name}: set it per device, not in defaults")
            continue
        if value is None:
            checked[name] = None
            continue
        try:
            checked[name] = CHECKS[name](value)
        except Invalid as error:
            errors.append(f"{where}: {error.path or name}: {error}")
    given = {name for name, value in values.items() if name in CHECKS and value is not None}
    return checked, given


def _device_key(key):
    """Why the key is not a device key, or None."""
    if isinstance(key, int) and not isinstance(key, bool):
        return "YAML read a device key as a number; quote MAC addresses"
    if not isinstance(key, str):
        return f"a device key must be a MAC address, YAML read {_kind(key)}"
    if MAC.fullmatch(key):
        return None
    if MAC.fullmatch(key.lower().replace("-", ":")):
        return f"device {key}: write the MAC as {key.lower().replace('-', ':')}"
    return f"device {key!r}: the key must be the MAC of the device's Ethernet port, such as dc:a6:32:00:00:01"


@dataclass(frozen=True)
class Summary:
    """What the settings of one device say, without a secret: for the device
    view of the control page (pi-forge#87). A field that is missing or not
    valid is empty."""

    key: str
    valid: bool
    hostname: str = ""
    image: str = ""
    channel: str = ""
    disk: str = ""
    agent_enabled: bool = False


@dataclass(frozen=True)
class Evaluation:
    """Everything a devices.yaml says: the devices it sets up completely, the
    summary of each device key, valid or not, and every problem."""

    devices: dict
    summaries: dict
    errors: list


def evaluate(text):
    """The Evaluation of the text of a devices.yaml; it raises nothing."""
    try:
        document = parse(text)
    except SchemaError as error:
        return Evaluation({}, {}, error.errors)
    errors = []
    if not isinstance(document, dict):
        return Evaluation({}, {}, [f"the file must be a mapping with defaults and devices, YAML read {_kind(document)}"])
    for name in document:
        if name not in ("defaults", "devices"):
            errors.append(f"{name}: unknown section; the sections are defaults and devices")
    defaults_errors = []
    defaults, defaults_given = _section(document.get("defaults") or {}, "defaults", defaults_errors,
                                        device_only_allowed=False)
    errors += defaults_errors
    sections = document.get("devices")
    if not isinstance(sections, dict):
        errors.append(f"devices: must be a mapping of device keys to settings, YAML read {_kind(sections)}")
        sections = {}

    devices, merged_values, invalid = {}, {}, set()
    for key, values in sections.items():
        problem = _device_key(key)
        if problem:
            errors.append(problem)
            continue
        where = f"device {key}"
        own_errors = []
        own, own_given = _section(values if values is not None else {}, where, own_errors, True)
        merged = {**defaults, **own}
        # What the summary shows: a field the device gives but gets wrong
        # is no value, not the default's.
        merged_values[key] = {**merged, **{name: None for name in own_given if name not in own}}
        errors += own_errors
        # null in the device removes the default.
        given = own_given | {name for name in defaults_given if name not in own}
        missing = [name for name in REQUIRED if name not in given]
        for name in missing:
            if name in DEVICE_ONLY:
                errors.append(f"{where}: {name}: missing")
            else:
                errors.append(f"{where}: {name}: missing; set it for the device or in defaults")
        # A device that inherits a broken default is reported by the default.
        if own_errors or missing or defaults_errors:
            invalid.add(key)
            continue
        name, password_hash = merged["user"]
        devices[key] = Device(
            key=key, image=merged["image"], channel=merged["channel"], disk=merged["disk"],
            hostname=merged["hostname"], user=name, password_hash=password_hash,
            ssh_authorized_keys=merged["ssh_authorized_keys"], install_token=merged["install_token"],
            passwordless_sudo=bool(merged.get("passwordless_sudo")), wifi=merged.get("wifi"),
            timezone=merged.get("timezone") or "", keyboard=merged.get("keyboard") or "",
            agent_enabled=bool(merged.get("agent")),
        )

    for name, value, show in (("hostname", lambda device: device.hostname, True),
                              ("install_token", lambda device: device.install_token, False)):
        duplicate_errors, holders = _duplicates(devices.values(), name, value, show)
        errors += duplicate_errors
        invalid |= holders
    summaries = {key: _summary(key, merged, key not in invalid) for key, merged in merged_values.items()}
    return Evaluation(devices, summaries, errors)


def _summary(key, merged, valid):
    image = merged.get("image")
    return Summary(
        key=key, valid=valid, hostname=merged.get("hostname") or "", image=image.name if image else "",
        channel=merged.get("channel") or "", disk=merged.get("disk") or "", agent_enabled=bool(merged.get("agent")),
    )


def load(text):
    """{device key: Device} from the text of a devices.yaml; SchemaError lists every problem."""
    evaluation = evaluate(text)
    if evaluation.errors:
        raise SchemaError(evaluation.errors)
    return evaluation.devices


def _duplicates(devices, name, value, show):
    """An error for each value that more than one device has, and the keys
    of the devices that share one."""
    holders = {}
    for device in devices:
        holders.setdefault(value(device), []).append(device.key)
    errors, shared_by = [], set()
    for shared, keys in holders.items():
        if len(keys) > 1:
            what = f"{shared} is" if show else "the same value is"
            errors.append(f"devices {', '.join(keys)}: {name}: {what} set for more than one device")
            shared_by.update(keys)
    return errors, shared_by


# What a rollout of the control page sets over a device's settings
# (pi-forge#87); every other field comes from the device settings only.
ROLLOUT_FIELDS = ("image", "channel", "install_token")
# What a rollout may also set (pi-forge#104): without it, the device
# settings' own value stays.
ROLLOUT_OPTIONAL_FIELDS = ("wifi",)
WIFI_FIELDS = ("ssid", "password", "country")
# What is wrong with a rollout's text field, without its value: the errors go
# into the install record and the log, and a token put into the wrong field
# must not.
ROLLOUT_PROBLEMS = {
    "image": f"is not a Raspberry Pi 4 image; use one of {', '.join(IMAGES)}",
    "channel": "is no channel; use a v* release tag, latest or nightly",
}


def merge_rollout(device, values):
    """The Device with a rollout's image, channel and install_token, and its
    wifi if it has one; SchemaError when the rollout is not valid. Errors never hold a value of the rollout,
    nor the name of a field it should not have."""
    if not isinstance(values, dict):
        raise SchemaError([f"rollout {device.key}: must be a mapping of {', '.join(ROLLOUT_FIELDS)}, "
                           f"read {_kind(values)}"])
    errors, checked = [], {}
    fields = ROLLOUT_FIELDS + ROLLOUT_OPTIONAL_FIELDS
    unknown = sum(1 for name in values if name not in fields)
    if unknown:
        errors.append(f"rollout {device.key}: {unknown} unknown field{'s' if unknown > 1 else ''}; "
                      f"the fields are {', '.join(fields)}")
    if "wifi" in values:
        try:
            checked["wifi"] = _wifi(values["wifi"])
        except Invalid as error:
            # Its errors name wifi's own fields only, never another key.
            if error.path in {f"wifi.{name}" for name in WIFI_FIELDS}:
                errors.append(f"rollout {device.key}: {error.path}: {error}")
            else:
                errors.append(f"rollout {device.key}: wifi: must be a mapping of {', '.join(WIFI_FIELDS)}")
    for name in ROLLOUT_FIELDS:
        if name not in values:
            errors.append(f"rollout {device.key}: {name}: missing")
            continue
        try:
            checked[name] = CHECKS[name](values[name])
        except Invalid as error:
            problem = ROLLOUT_PROBLEMS.get(name) if isinstance(values[name], str) else None
            errors.append(f"rollout {device.key}: {name}: {problem or error}")
    if errors:
        raise SchemaError(errors)
    return replace(device, image=checked["image"], channel=checked["channel"], install_token=checked["install_token"],
                   wifi=checked.get("wifi", device.wifi))


def load_file(path):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SchemaError([f"cannot read it: {error.__class__.__name__}"]) from None
    return load(text)


# ------------------------------------------------------------------ CLI

def _show_errors(path, errors):
    for line in errors:
        print(f"{path}: {line}", file=sys.stderr)


def _show_devices(path, devices):
    for device in devices.values():
        agent = ", agent on" if device.agent_enabled else ""
        print(f"{device.key}: {device.hostname}, {device.image.name} ({device.channel}) on {device.disk}{agent}")
    print(f"{path}: {len(devices)} device{'s' if len(devices) != 1 else ''}, valid")


def check(path):
    try:
        devices = load_file(path)
    except SchemaError as error:
        _show_errors(path, error.errors)
        return 1
    _show_devices(path, devices)
    return 0


def read_private(path):
    """The bytes of a regular file of mode 0600; SchemaError otherwise.

    The mode is that of the file opened, so it cannot change between the
    check and the read. O_NONBLOCK keeps a FIFO from blocking the open
    until it is refused; a regular file reads the same with it."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError as error:
        raise SchemaError([f"cannot read it: {error.__class__.__name__}"]) from None
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise SchemaError(["it is not a regular file"])
        mode = stat.S_IMODE(status.st_mode)
        if mode != 0o600:
            raise SchemaError([f"its mode is {mode:04o}; it holds secrets, so it must be 0600: chmod 600 it"])
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            return file.read()
    finally:
        os.close(descriptor)


def secret(data, namespace=NAMESPACE, name=SECRET_NAME):
    """The Secret with the file's bytes under SECRET_KEY, unchanged."""
    return {
        "apiVersion": "v1", "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace},
        "type": "Opaque",
        "data": {SECRET_KEY: base64.b64encode(data).decode("ascii")},
    }


def apply(path, kubectl="kubectl", kubeconfig=None, context=None):
    """Check the file and create or update the Secret from it with kubectl.

    The Secret goes to kubectl on its standard input, never as an argument,
    and with server-side apply, which keeps no copy of it in an annotation.
    A client-side kubectl apply of before left one, LAST_APPLIED, which
    server-side apply keeps: apply removes it. kubectl's own output is not
    shown: an error of it may quote the object.
    """
    try:
        data = read_private(path)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise SchemaError(["it is not UTF-8"]) from None
        devices = load(text)
    except SchemaError as error:
        _show_errors(path, error.errors)
        return 1
    _show_devices(path, devices)
    command = [kubectl]
    if kubeconfig:
        command.append(f"--kubeconfig={kubeconfig}")
    if context:
        command.append(f"--context={context}")
    target = f"Secret {NAMESPACE}/{SECRET_NAME}"
    steps = [
        # --force-conflicts takes the fields over from whoever applied the
        # Secret before, such as lair's provision-secrets.py.
        ("apply", ["apply", "--server-side", "--force-conflicts", f"--field-manager={FIELD_MANAGER}",
                   "--output=name", "--filename=-"], json.dumps(secret(data))),
        # null removes the annotation if it is there, and changes nothing if not.
        (f"remove the annotation {LAST_APPLIED} of", [
            f"--namespace={NAMESPACE}", "patch", "secret", SECRET_NAME, "--type=merge", "--output=name",
            f"--field-manager={FIELD_MANAGER}",
            "--patch=" + json.dumps({"metadata": {"annotations": {LAST_APPLIED: None}}})], ""),
    ]
    for what, arguments, stdin in steps:
        try:
            result = subprocess.run(command + arguments, input=stdin, text=True, capture_output=True)
        except OSError as error:
            print(f"{path}: cannot run {kubectl}: {error.__class__.__name__}", file=sys.stderr)
            return 1
        if result.returncode:
            print(f"{path}: kubectl failed to {what} the {target} (exit status {result.returncode}); its output is "
                  "not shown, as it may quote the file's values. Check that kubectl reaches the cluster and may "
                  f"patch Secrets in the namespace {NAMESPACE}.", file=sys.stderr)
            return 1
    print(f"{path}: applied as the {target}, key {SECRET_KEY}")
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description="Check the device settings of the network install, "
                                                 "and apply them to the cluster.")
    commands = parser.add_subparsers(dest="command", required=True)
    check_command = commands.add_parser("check", help="validate a devices.yaml")
    check_command.add_argument("file", type=Path)
    apply_command = commands.add_parser(
        "apply", help=f"validate a devices.yaml of mode 0600 and create or update the Secret "
                      f"{NAMESPACE}/{SECRET_NAME} from it with kubectl")
    apply_command.add_argument("file", type=Path, nargs="?", default=DEFAULT_FILE,
                               help=f"default: {DEFAULT_FILE}")
    apply_command.add_argument("--kubeconfig", help="kubectl's --kubeconfig")
    apply_command.add_argument("--context", help="kubectl's --context")
    arguments = parser.parse_args(argv)
    if arguments.command == "apply":
        return apply(arguments.file.expanduser(), kubeconfig=arguments.kubeconfig, context=arguments.context)
    return check(arguments.file)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
