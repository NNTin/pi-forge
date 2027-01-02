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
    user.password_hash   a crypt(3) hash, optional unless the image's family
                         declares user_required; a plain password is refused
    ssh.enabled          true (the default) or false
    ssh.password_authentication
                         true or false (the default); needs the hash
    ssh_authorized_keys  up to 16 SSH public keys; required while SSH is on
                         without password login
    passwordless_sudo    true or false (the default)
    wifi                 ssid, password (left out for an open network, or
                         open: true), country, and hidden and wpa3_only,
                         false unless true; optional
    interfaces           i2c, spi, onewire and usb_gadget, false unless true,
                         and serial (disabled, default,
                         console_and_hardware, hardware or console):
                         Raspberry Pi OS images only; optional
    timezone, keyboard   optional
    agent.enabled        true or false (the default): whether the install
                         sets up the device's pi-forge agent (pi-forge#86)
    install_token        per device only: changing it installs the device
                         again

The settings are those of Imager's registry (shared/imager_settings.py)
that pi-forge supports, by their devices_field, with Imager's checks
(pi-forge#113). A setting that Imager offers by an image's capabilities,
such as user_required, or the serial console that needs a board with
serial_on_console_only, is checked against Capabilities: check and apply
take those that shared/create-imager-manifest.py declares; the server checks
against the release it installs (pi-forge#116).

The install token is also what the server takes as proof that an install
report comes from the device's installer, and not from a LAN peer that knows
only the device's MAC: it must be at least 22 characters, as from
`python3 -c 'import secrets; print(secrets.token_urlsafe(16))'`, and differ
from the token of every other device. Treat it as secret.

Errors name the device and the field. They never hold the value of a
password hash, a Wi-Fi network, a passphrase, an install token or a key, and
neither does the repr of a Device; those of a rollout hold no value at all.
Rendering is imager_cloudinit's, for the init_format of the device's image.
"""
import argparse
import base64
import dataclasses
from dataclasses import dataclass, field
import hashlib
import importlib.util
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
import imager_settings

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

# The settings of Imager's registry (shared/imager_settings.py) that pi-forge
# supports, by their devices.yaml field: a field of its own, such as
# hostname, or one of a mapping's, such as wifi.ssid. Every field name and
# rollout field below comes from here.
SUPPORTED = tuple(setting for setting in imager_settings.SETTINGS.values()
                  if setting.status == imager_settings.SUPPORTED)
SETTING_FIELDS = {setting.devices_field: setting for setting in SUPPORTED if setting.devices_field}


def _tops(paths):
    """{top-level field: the fields of its mapping, or () for a field of its own}, in order."""
    tops = {}
    for path in paths:
        top, _, leaf = path.partition(".")
        tops.setdefault(top, [])
        if leaf:
            tops[top].append(leaf)
    return {top: tuple(leaves) for top, leaves in tops.items()}


_SETTING_TOPS = _tops(SETTING_FIELDS)
# The mappings of settings, such as wifi: {ssid, password, ...}.
GROUPS = {top: leaves for top, leaves in _SETTING_TOPS.items() if leaves}
# pi-forge's own fields, which are no Imager setting, around the settings.
FIELDS = ("image", "channel", "disk", *_SETTING_TOPS, "agent", "install_token")
DEVICE_ONLY = ("hostname", "install_token")
REQUIRED = ("image", "channel", "disk", "hostname", "user", "install_token")
# The fields a mapping must have when it is given.
REQUIRED_LEAVES = ("user.name", "wifi.ssid", "wifi.country")
# Where devices.yaml's default is not Imager's: SSH is on unless turned off,
# as it was before ssh.enabled existed.
PI_FORGE_DEFAULTS = {"ssh.enabled": True}
# At most this many SSH keys, which a rollout's value (rollouts.MAX_VALUE)
# must fit.
MAX_SSH_KEYS = 16


@dataclass(frozen=True)
class Wifi:
    ssid: str = field(repr=False)
    country: str
    # Empty: an open network.
    password: str = field(default="", repr=False)
    hidden: bool = False
    wpa3_only: bool = False

    @property
    def open(self):
        return not self.password


@dataclass(frozen=True)
class Interfaces:
    """The rpi: section: the interfaces and the USB gadget, for
    Raspberry Pi OS (cloudinit-rpi) only."""

    i2c: bool = False
    spi: bool = False
    onewire: bool = False
    # One of imager_cloudinit.SERIAL_MODES.
    serial: str = "disabled"
    usb_gadget: bool = False


@dataclass(frozen=True)
class Device:
    """The validated settings of one device."""

    key: str
    image: Image
    channel: str
    disk: str
    hostname: str
    user: str
    # Written only while SSH is on.
    ssh_authorized_keys: tuple = field(repr=False)
    install_token: str = field(repr=False)
    password_hash: str = field(default="", repr=False)
    passwordless_sudo: bool = False
    wifi: Wifi = field(default=None, repr=False)
    timezone: str = ""
    keyboard: str = ""
    agent_enabled: bool = False
    ssh_enabled: bool = True
    # Only while SSH is on.
    ssh_password_authentication: bool = False
    interfaces: Interfaces = Interfaces()

    def imager_settings(self):
        wifi = self.wifi or Wifi(ssid="", country="")
        interfaces = self.interfaces
        return imager_cloudinit.Settings(
            hostname=self.hostname, timezone=self.timezone, keyboard=self.keyboard,
            user=self.user, password_hash=self.password_hash, passwordless_sudo=self.passwordless_sudo,
            ssh_enabled=self.ssh_enabled, ssh_keys=self.ssh_authorized_keys if self.ssh_enabled else (),
            ssh_password_authentication=self.ssh_enabled and self.ssh_password_authentication,
            wifi_ssid=wifi.ssid, wifi_password=wifi.password, wifi_open=bool(wifi.ssid) and wifi.open,
            wifi_country=wifi.country, wifi_hidden=wifi.hidden, wifi_wpa3_only=wifi.wpa3_only,
            i2c=interfaces.i2c, spi=interfaces.spi, onewire=interfaces.onewire, serial=interfaces.serial,
            usb_gadget=interfaces.usb_gadget,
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


# ------------------------------------------------------------ capabilities

# What the offline check knows of the releases: the capabilities that
# shared/create-imager-manifest.py declares for each family and board.
MANIFEST_SCRIPT = Path(__file__).resolve().with_name("create-imager-manifest.py")
# The board of the network install (#30), by its key in the script's BOARDS.
BOARD = "rpi4"
BOARD_NAME = "the Raspberry Pi 4"


@dataclass(frozen=True)
class Capabilities:
    """The manifests' capabilities: the OS capabilities by init_format, and
    the device capabilities of the board."""

    os: dict
    device: tuple = ()

    def offer(self, init_format):
        return imager_settings.offer(init_format, self.os.get(init_format, ()), self.device)


def declared_capabilities(script=None):
    """The Capabilities that create-imager-manifest.py (or script) declares."""
    spec = importlib.util.spec_from_file_location("create_imager_manifest", script or MANIFEST_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return Capabilities({init_format: tuple(names) for init_format, names in module.OS_CAPABILITIES.items()},
                        tuple(module.DEVICE_CAPABILITIES[BOARD]))


class SchemaError(Exception):
    """The file is not valid; errors holds one readable line per problem."""

    def __init__(self, errors):
        super().__init__("\n".join(errors))
        self.errors = list(errors)


class Invalid(Exception):
    """One field's value is not valid.

    problem never holds the value; shown, when given, is the value as the
    message of devices.yaml's check shows it in front of the problem. A
    rollout's errors are of problem only."""

    def __init__(self, problem, path="", shown=""):
        super().__init__(f"{shown} {problem}" if shown else problem)
        self.problem = problem
        self.path = path
        self.shown = shown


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
        raise Invalid("is a Raspberry Pi 3 image; the network install is for the Raspberry Pi 4 only", shown=name)
    if name not in IMAGES:
        raise Invalid(f"is not a Raspberry Pi 4 image; use one of {', '.join(IMAGES)}", shown=repr(name))
    return IMAGES[name]


def _channel(value):
    channel = _string(value)
    if not CHANNEL.fullmatch(channel):
        raise Invalid("is no channel; use a v* release tag, latest or nightly", shown=repr(channel))
    return channel


def _disk(value):
    disk = _string(value)
    if disk not in DISKS:
        raise Invalid("is no disk; use sd or usb", shown=repr(disk))
    return disk


def _hostname(value):
    hostname = _string(value)
    if not HOSTNAME.fullmatch(hostname):
        raise Invalid("is no host name: 1 to 63 lower-case letters, digits and hyphens, neither first nor last a "
                      "hyphen", shown=repr(hostname))
    return hostname


def _user_name(value):
    name = _string(value)
    if not USER.fullmatch(name) or name == "root":
        raise Invalid("is no user name: a lower-case letter or _ first, then up to 31 lower-case letters, digits, "
                      "_ and -; not root", shown=repr(name))
    return name


def _password_hash(value):
    if not isinstance(value, str) or not PASSWORD_HASH.fullmatch(value):
        raise Invalid("must be a crypt(3) hash ($y$..., $6$..., ...), such as `mkpasswd -m yescrypt` prints; "
                      "a plain password is refused")
    return value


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
    if len(value) > MAX_SSH_KEYS:
        raise Invalid(f"must be at most {MAX_SSH_KEYS} SSH public keys")
    for number, key in enumerate(value, 1):
        problem = _ssh_key(key)
        if problem:
            raise Invalid(f"key {number} {problem}")
    return tuple(key.strip() for key in value)


def ssh_key_fingerprint(key):
    """The SHA-256 fingerprint of a checked SSH public key line, as
    `ssh-keygen -l` prints it: SHA256: and the unpadded base64 of the
    digest of the key's blob."""
    blob = base64.b64decode(key.split()[1], validate=True)
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")


def _has_control(text):
    return any(ord(c) < 0x20 or 0x7F <= ord(c) < 0xA0 for c in text)


def _ssid(value):
    if not isinstance(value, str) or not 1 <= len(value.encode()) <= 32 or _has_control(value):
        raise Invalid("must be a string of 1 to 32 bytes without control characters")
    return value


WIFI_PASSWORD = "must be 8 to 63 printable ASCII characters or 64 hex digits; leave it out for an open network"
WPA3_PASSWORD = "must be 8 to 128 printable ASCII characters, and no 64-hex key, for WPA3-only"


def _passphrase(value):
    if not isinstance(value, str):
        raise Invalid(WIFI_PASSWORD)
    return value


def _country(value):
    if not isinstance(value, str) or not COUNTRY.fullmatch(value):
        hint = " (YAML reads NO as false: quote it)" if isinstance(value, bool) else ""
        raise Invalid(f"must be a two-letter country code such as DE{hint}")
    return value.upper()


def _timezone(value):
    timezone = _string(value)
    if len(timezone) > 64 or not TIMEZONE.fullmatch(timezone):
        raise Invalid("is no time zone name such as Europe/Berlin", shown=repr(timezone))
    return timezone


def _keyboard(value):
    keyboard = _string(value)
    if not KEYBOARD.fullmatch(keyboard):
        raise Invalid("is no keyboard layout such as de or us", shown=repr(keyboard))
    return keyboard


def _boolean(value):
    if not isinstance(value, bool):
        raise Invalid(f"must be true or false, YAML read {_kind(value)}")
    return value


def _choice(setting):
    values = tuple(choice.value for choice in setting.field.choices)

    def check(value):
        if not isinstance(value, str) or value not in values:
            raise Invalid(f"must be one of {', '.join(values)}")
        return value

    return check


# The checks of the settings that are text, secrets or keys; those of the
# booleans and choices follow from their registry field. A supported
# setting without a check fails the import.
_VALUE_CHECKS = {
    "hostname": _hostname,
    "timezone": _timezone,
    "keyboard": _keyboard,
    "user.name": _user_name,
    "user.password_hash": _password_hash,
    "ssh_authorized_keys": _ssh_authorized_keys,
    "wifi.ssid": _ssid,
    "wifi.password": _passphrase,
    "wifi.country": _country,
}


def _value_check(setting):
    if setting.field.kind == imager_settings.BOOLEAN:
        return _boolean
    if setting.field.kind == imager_settings.CHOICE:
        return _choice(setting)
    return _VALUE_CHECKS[setting.devices_field]


VALUE_CHECKS = {path: _value_check(setting) for path, setting in SETTING_FIELDS.items()}


def _off(setting):
    """A setting's value when it is off: false, the first choice (disabled)
    or nothing."""
    if setting.field.kind == imager_settings.BOOLEAN:
        return False
    if setting.field.kind == imager_settings.CHOICE:
        return setting.field.choices[0].value
    if setting.field.kind == imager_settings.KEYS:
        return ()
    return ""


def _default(path):
    """A setting's value when devices.yaml leaves it out."""
    return PI_FORGE_DEFAULTS.get(path, _off(SETTING_FIELDS[path]))


def _group(name, value, defaults=None):
    """{field: value} of a mapping of settings, each checked, and those left
    out (or null) their default."""
    leaves = GROUPS[name]
    _mapping(value, leaves, name)
    checked = {}
    for leaf in leaves:
        path = f"{name}.{leaf}"
        if value.get(leaf) is None:
            if path in REQUIRED_LEAVES:
                raise Invalid("missing", path)
            checked[leaf] = (defaults or {}).get(leaf, _default(path))
            continue
        try:
            checked[leaf] = VALUE_CHECKS[path](value[leaf])
        except Invalid as error:
            raise Invalid(error.problem, path, error.shown) from None
    return checked


def _user(value):
    if isinstance(value, dict) and "password" in value:
        raise Invalid("a plain password is refused; give password_hash, such as `mkpasswd -m yescrypt` prints",
                      "user.password")
    return _group("user", value)


def _ssh(value):
    return _group("ssh", value)


def _wifi(value):
    # open left out: open exactly when there is no passphrase.
    wifi = _group("wifi", value, {"open": None})
    password = wifi["password"]
    if wifi["open"] is None:
        wifi["open"] = not password
    elif wifi["open"] and password:
        raise Invalid("an open network has no passphrase; leave out password or open", "wifi.open")
    elif not wifi["open"] and not password:
        raise Invalid("missing; give the passphrase, or open: true for an open network", "wifi.password")
    printable = all(0x20 <= ord(c) < 0x7F for c in password)
    hex_key = bool(re.fullmatch(r"[0-9A-Fa-f]{64}", password))
    if wifi["wpa3_only"]:
        if not password:
            raise Invalid("needs a passphrase: a WPA3-only network is not open", "wifi.wpa3_only")
        # Imager's WPA3-only passphrase: SAE takes up to 128 characters.
        if hex_key or not (8 <= len(password) <= 128 and printable):
            raise Invalid(WPA3_PASSWORD, "wifi.password")
    elif password and not ((8 <= len(password) <= 63 and printable) or hex_key):
        raise Invalid(WIFI_PASSWORD, "wifi.password")
    return wifi


def _interfaces(value):
    return _group("interfaces", value)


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


# The check of each mapping of settings; a new one fails the import.
_GROUP_CHECKS = {"user": _user, "ssh": _ssh, "wifi": _wifi, "interfaces": _interfaces}
_OWN_CHECKS = {"image": _image, "channel": _channel, "disk": _disk, "agent": _agent, "install_token": _install_token}
CHECKS = {name: _OWN_CHECKS[name] if name in _OWN_CHECKS
          else _GROUP_CHECKS[name] if name in GROUPS else VALUE_CHECKS[name]
          for name in FIELDS}


def _absent(name):
    """A settings field's checked value when devices.yaml leaves it out or
    sets it to null: None for the mappings that must hold a field (user, and
    wifi, which is then no Wi-Fi), else its default."""
    if name in GROUPS:
        if any(f"{name}.{leaf}" in REQUIRED_LEAVES for leaf in GROUPS[name]):
            return None
        return CHECKS[name]({})
    return _default(name)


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


def _effective(checked):
    """Every settings field of the checked fields, those not given their
    value when left out."""
    return {name: checked[name] if checked.get(name) is not None else _absent(name) for name in _SETTING_TOPS}


def _is_set(setting, value):
    return value not in (None, _off(setting))


def _device_problems(image, settings, capabilities):
    """"FIELD: problem" for each rule of the device's settings as a whole
    that they break, for the image; none holds a value. settings are
    _effective's. Rules that need the manifests' capabilities, such as
    user_required, apply only when capabilities are given."""
    problems = []
    user, ssh = settings["user"], settings["ssh"]
    if ssh["enabled"] and not ssh["password_authentication"] and not settings["ssh_authorized_keys"]:
        problems.append("ssh_authorized_keys: missing; set it for the device or in defaults, or turn SSH off "
                        "(ssh.enabled: false) or password login on (ssh.password_authentication: true)")
    if ssh["enabled"] and ssh["password_authentication"] and not user["password_hash"]:
        problems.append("ssh.password_authentication: needs a login password, user.password_hash, such as "
                        "`mkpasswd -m yescrypt` prints")
    init_format = image.init_format
    for path, setting in SETTING_FIELDS.items():
        if init_format not in setting.init_formats and _is_set(setting, _at(settings, path)):
            families = " and ".join(imager_settings.FAMILIES[fmt] for fmt in setting.init_formats)
            problems.append(f"{path}: needs a {' or '.join(setting.init_formats)} image ({families}): only its "
                            "cloud-init applies Imager's rpi: section")
    if capabilities is not None:
        offer = capabilities.offer(init_format)
        required = offer.setting("user_required")
        if required.state == imager_settings.OFFERED and not user["password_hash"]:
            problems.append(f"user.password_hash: missing; the {imager_settings.FAMILIES.get(init_format, init_format)} "
                            "images require a user and a login password (user_required): add a crypt(3) hash, "
                            "such as `mkpasswd -m yescrypt` prints")
        for path, setting in SETTING_FIELDS.items():
            chosen = _at(settings, path)
            for choice in setting.field.choices:
                if choice.value == chosen and choice.gate is not None and not imager_settings.imager_offers(
                        choice.gate, init_format, capabilities.os.get(init_format, ()), capabilities.device)[0]:
                    problems.append(f"{path}: {choice.value} needs a board with {choice.gate.capability}, which "
                                    f"{BOARD_NAME} doesn't declare")
    return problems


def _at(values, path):
    """The value at a field such as wifi.ssid of _effective's values; None
    when its mapping is none or not valid."""
    top, _, leaf = path.partition(".")
    value = values.get(top)
    if not leaf:
        return value
    return value.get(leaf) if isinstance(value, dict) else None


def _build(key, checked, capabilities):
    """(the Device, []) of a device's checked fields, or (None, the
    problems of its settings as a whole)."""
    settings = _effective(checked)
    problems = _device_problems(checked["image"], settings, capabilities)
    if problems:
        return None, problems
    user, ssh, wifi, interfaces = settings["user"], settings["ssh"], settings["wifi"], settings["interfaces"]
    device = Device(
        key=key, image=checked["image"], channel=checked["channel"], disk=checked["disk"],
        hostname=settings["hostname"], user=user["name"], password_hash=user["password_hash"],
        ssh_authorized_keys=settings["ssh_authorized_keys"], install_token=checked["install_token"],
        passwordless_sudo=settings["passwordless_sudo"],
        wifi=Wifi(**{name: value for name, value in wifi.items() if name != "open"}) if wifi else None,
        timezone=settings["timezone"], keyboard=settings["keyboard"], agent_enabled=bool(checked.get("agent")),
        ssh_enabled=ssh["enabled"], ssh_password_authentication=ssh["password_authentication"],
        interfaces=Interfaces(**interfaces),
    )
    # Whatever Imager would not write as the settings say; the rules above
    # should leave nothing for it.
    problems = imager_cloudinit.problems(device.imager_settings(), device.image.init_format)
    return (None, problems) if problems else (device, [])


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
    view of the control page (pi-forge#87, pi-forge#113). A field that is
    missing or not valid is empty.

    settings holds every shown setting of the registry by its devices.yaml
    field, nested as in devices.yaml ({"wifi": {"ssid": ...}}), a mapping
    being None when the device has none or it is not valid; text that is
    not set is None. facts holds, for each setting that is a fact or
    write-only, the registry's fact: whether it is set, or the SSH keys'
    fingerprints; None when its field is not valid."""

    key: str
    valid: bool
    image: str = ""
    channel: str = ""
    disk: str = ""
    agent_enabled: bool = False
    settings: dict = field(default_factory=dict)
    facts: dict = field(default_factory=dict)

    @property
    def hostname(self):
        return self.settings.get("hostname") or ""


@dataclass(frozen=True)
class Evaluation:
    """Everything a devices.yaml says: the devices it sets up completely, the
    summary of each device key, valid or not, and every problem."""

    devices: dict
    summaries: dict
    errors: list


# A field that was given but is not valid, for the summary.
_NOT_VALID = object()


def evaluate(text, capabilities=None):
    """The Evaluation of the text of a devices.yaml; it raises nothing.

    capabilities, the Capabilities of the releases, adds the rules that
    depend on them, such as user_required; the offline check gives those
    that create-imager-manifest.py declares."""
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
        # What the summary shows: a field that is given but not valid is no
        # value, and a device's own is not the default's.
        not_valid = {name for name in defaults_given if name not in defaults and name not in own}
        not_valid |= {name for name in own_given if name not in own}
        merged_values[key] = {**merged, **{name: _NOT_VALID for name in not_valid}}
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
        device, problems = _build(key, merged, capabilities)
        if problems:
            errors += [f"{where}: {problem}" for problem in problems]
            invalid.add(key)
            continue
        devices[key] = device

    for name, value, show in (("hostname", lambda device: device.hostname, True),
                              ("install_token", lambda device: device.install_token, False)):
        duplicate_errors, holders = _duplicates(devices.values(), name, value, show)
        errors += duplicate_errors
        invalid |= holders
    summaries = {key: _summary(key, merged, key not in invalid) for key, merged in merged_values.items()}
    return Evaluation(devices, summaries, errors)


def _summary(key, merged, valid):
    def own(name):
        value = merged.get(name)
        return None if value is _NOT_VALID else value

    values = {name: None if merged.get(name) is _NOT_VALID else value
              for name, value in _effective({name: own(name) for name in _SETTING_TOPS}).items()}
    shown, facts = {}, {}
    for path, setting in SETTING_FIELDS.items():
        top, _, leaf = path.partition(".")
        value = _at(values, path)
        if setting.secrecy == imager_settings.SHOWN:
            if leaf:
                if values[top] is None:
                    shown[top] = None
                    continue
                shown.setdefault(top, {})[leaf] = value if value != "" else None
            else:
                shown[top] = value if value != "" else None
        elif merged.get(top) is _NOT_VALID:
            facts[setting.fact] = None
        elif setting.field.kind == imager_settings.KEYS:
            facts[setting.fact] = [ssh_key_fingerprint(key) for key in value or ()]
        else:
            facts[setting.fact] = bool(value)
    image = own("image")
    return Summary(
        key=key, valid=valid, image=image.name if image else "", channel=own("channel") or "",
        disk=own("disk") or "", agent_enabled=bool(own("agent")), settings=shown, facts=facts,
    )


def load(text, capabilities=None):
    """{device key: Device} from the text of a devices.yaml; SchemaError lists every problem."""
    evaluation = evaluate(text, capabilities)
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


# ------------------------------------------------------------ rollouts

# What a rollout of the control page (pi-forge#87) must set over a device's
# settings: pi-forge's own fields, no Imager setting.
ROLLOUT_REQUIRED_FIELDS = ("image", "channel", "install_token")
# What it may set, each by itself (pi-forge#104, pi-forge#113): every
# supported setting of the registry, by its rollout field, named and nested
# as in devices.yaml. Left out, the device settings' own value stays.
ROLLOUT_SETTINGS = {setting.rollout_field: setting for setting in SUPPORTED if setting.rollout_field}
ROLLOUT_OPTIONAL_FIELDS = tuple(ROLLOUT_SETTINGS)
ROLLOUT_FIELDS = ROLLOUT_REQUIRED_FIELDS + ROLLOUT_OPTIONAL_FIELDS
# {top-level field of a rollout: the fields of its mapping, or ()}.
ROLLOUT_TOPS = _tops(ROLLOUT_FIELDS)


def _unknown(count):
    return f"{count} unknown field{'s' if count > 1 else ''}"


def _raw(device):
    """The device's settings as devices.yaml writes them."""
    raw = {
        "image": device.image.name, "channel": device.channel, "disk": device.disk, "hostname": device.hostname,
        "install_token": device.install_token, "agent": {"enabled": device.agent_enabled},
        "user": {"name": device.user}, "passwordless_sudo": device.passwordless_sudo,
        "ssh": {"enabled": device.ssh_enabled, "password_authentication": device.ssh_password_authentication},
        "interfaces": dataclasses.asdict(device.interfaces),
    }
    if device.password_hash:
        raw["user"]["password_hash"] = device.password_hash
    if device.ssh_authorized_keys:
        raw["ssh_authorized_keys"] = list(device.ssh_authorized_keys)
    if device.wifi:
        raw["wifi"] = {"ssid": device.wifi.ssid, "country": device.wifi.country, "hidden": device.wifi.hidden,
                       "wpa3_only": device.wifi.wpa3_only}
        if device.wifi.password:
            raw["wifi"]["password"] = device.wifi.password
    for name in ("timezone", "keyboard"):
        if getattr(device, name):
            raw[name] = getattr(device, name)
    return raw


def _rollout_settings(values, where, errors):
    """{rollout field such as wifi.ssid: value} of the settings a rollout
    gives; a mapping that is null gives each of its fields as null. Errors
    count unknown fields and never name them, as a name may be a value."""
    given = {}
    for top, leaves in ROLLOUT_TOPS.items():
        if top not in values or top in ROLLOUT_REQUIRED_FIELDS:
            continue
        value = values[top]
        if not leaves:
            given[top] = value
        elif value is None:
            given.update({f"{top}.{leaf}": None for leaf in leaves})
        elif not isinstance(value, dict):
            errors.append(f"{where}: {top}: must be a mapping of {', '.join(leaves)}, or null; read {_kind(value)}")
        elif any(leaf not in leaves for leaf in value):
            count = sum(1 for leaf in value if leaf not in leaves)
            errors.append(f"{where}: {top}: {_unknown(count)}; the fields are {', '.join(leaves)}")
        else:
            given.update({f"{top}.{leaf}": leaf_value for leaf, leaf_value in value.items()})
    return given


def _set(raw, path, value):
    top, _, leaf = path.partition(".")
    if not leaf:
        if value is None:
            raw.pop(top, None)
        else:
            raw[top] = value
    elif value is None:
        if isinstance(raw.get(top), dict):
            raw[top].pop(leaf, None)
    else:
        raw.setdefault(top, {})[leaf] = value


# The fields of devices.yaml's wifi that are a network's own, which a rollout
# to another network does not take from the device's.
_NETWORK_FIELDS = ("password", "hidden", "wpa3_only")


def _overlay(raw, device, given, where, errors):
    """raw with the rollout's settings: a value sets a field; null turns it
    off: false for a boolean, the first choice (disabled) for a choice, and
    no value for the rest, which for wifi.ssid is no Wi-Fi."""
    for path, value in given.items():
        setting = ROLLOUT_SETTINGS[path]
        if value is None and setting.field.kind in (imager_settings.BOOLEAN, imager_settings.CHOICE):
            value = _off(setting)
        _set(raw, setting.devices_field, value)
    if "wifi.ssid" in given and given["wifi.ssid"] is None:
        if any(value is not None for path, value in given.items() if path.startswith("wifi.") and path != "wifi.ssid"):
            errors.append(f"{where}: wifi: no Wi-Fi (wifi.ssid null) takes no other Wi-Fi field")
        raw.pop("wifi", None)
    wifi = raw.get("wifi")
    if wifi is None:
        return
    # What belongs to the device's own network, its passphrase and whether it
    # is hidden or WPA3-only, is kept for that network only; an open network
    # has no passphrase.
    ssid = given.get("wifi.ssid")
    another_network = ssid is not None and (device.wifi is None or ssid != device.wifi.ssid)
    if another_network:
        for leaf in _NETWORK_FIELDS:
            if f"wifi.{leaf}" not in given:
                wifi.pop(leaf, None)
    if given.get("wifi.open") is True and "wifi.password" not in given:
        wifi.pop("password", None)


def merge_rollout(device, values, capabilities=None):
    """The Device with a rollout's image, channel and install_token, and the
    settings it gives; SchemaError when the rollout is not valid.

    A setting the rollout leaves out keeps the device's value; a value sets
    it; false, disabled or null turns it off. A rollout's wifi.ssid keeps
    the device's passphrase, hidden and wpa3_only only when it is the
    device's own network, and a wifi without a passphrase is open, as in
    devices.yaml. The merged
    settings are checked as devices.yaml's are. Errors never hold a value of
    the rollout, nor the name of a field it should not have."""
    where = f"rollout {device.key}"
    if not isinstance(values, dict):
        raise SchemaError([f"{where}: must be a mapping of {', '.join(ROLLOUT_TOPS)}, read {_kind(values)}"])
    errors = []
    unknown = sum(1 for name in values if name not in ROLLOUT_TOPS)
    if unknown:
        errors.append(f"{where}: {_unknown(unknown)}; the fields are {', '.join(ROLLOUT_TOPS)}")
    given = _rollout_settings(values, where, errors)
    raw = _raw(device)
    _overlay(raw, device, given, where, errors)
    raw.update({name: values[name] for name in ROLLOUT_REQUIRED_FIELDS if name in values})
    checked = {}
    for name in FIELDS:
        if name in ROLLOUT_REQUIRED_FIELDS and name not in values or raw.get(name) is None:
            if name in REQUIRED:
                errors.append(f"{where}: {name}: missing")
            continue
        try:
            checked[name] = CHECKS[name](raw[name])
        except Invalid as error:
            errors.append(f"{where}: {error.path or name}: {error.problem}")
    if errors:
        raise SchemaError(errors)
    merged, problems = _build(device.key, checked, capabilities)
    if problems:
        raise SchemaError([f"{where}: {problem}" for problem in problems])
    return merged


def rollout_conflicts(key, merged, devices, rollout_values):
    """Errors for a rollout's merged settings whose install_token or
    hostname another device has, in its settings or its rollout: devices
    are the device settings {key: Device}, rollout_values the rollouts'
    values by device key. No error holds the value."""
    tokens = {other.install_token for other_key, other in devices.items() if other_key != key}
    hostnames = {other.hostname for other_key, other in devices.items() if other_key != key}
    for other_key, values in rollout_values.items():
        if other_key != key and isinstance(values, dict):
            tokens.add(values.get("install_token"))
            hostnames.add(values.get("hostname"))
    errors = []
    if merged.install_token in tokens:
        errors.append(f"rollout {key}: install_token: the same value is set for another device")
    if merged.hostname in hostnames:
        errors.append(f"rollout {key}: hostname: the same value is set for another device")
    return errors


# The crypt(3) methods of the yescrypt family, which Imager writes only for
# a release dated YESCRYPT_SINCE or later (osUsesYescrypt).
YESCRYPT_PREFIXES = ("$y$", "$gy$")


def release_offer(release):
    """What Imager, and pi-forge, offer for the image of a release: the
    registry's gating function (imager_settings.offer) for its manifest
    entry's init_format and OS capabilities and the board's device
    capabilities. The server checks a device's merged settings against it
    (release_problems), and the control page offers exactly these settings
    in its rollout form (pi-forge#117).

    release is the server's releases.ReleaseImage, or anything with its
    init_format, os_capabilities and device_capabilities."""
    return imager_settings.offer(release.init_format, release.os_capabilities, release.device_capabilities)


def release_problems(device, release):
    """"FIELD: problem" for each of a device's merged settings that the
    release it installs doesn't allow, checked through the registry's
    gating function (imager_settings.offer) as Imager would offer them for
    that manifest entry (pi-forge#116); empty when it allows them all.

    release is the image of the release the device's channel resolved to
    (the server's releases.ReleaseImage): its tag, and from the manifest its
    init_format, OS capabilities, the board's device capabilities and its
    release_date. The rules:

      - every setting the device sets is offered, and so is its choice;
      - with user_required, the device has a user name and a password hash;
      - a yescrypt hash needs a release dated YESCRYPT_SINCE or later,
        as Imager's osUsesYescrypt picks the hash.

    A manifest without capabilities, as of older releases, offers the
    settings that need none and nothing else; an unknown capability offers
    nothing. The problems name the field and the release, never a value.
    """
    offer = release_offer(release)
    settings = device.imager_settings()
    image = f"{device.image.name} of release {release.tag}"
    problems = []
    for setting_offer in offer.settings:
        setting = setting_offer.setting
        if setting.field.kind == imager_settings.NONE or not setting.port or not setting.devices_field:
            continue
        value = getattr(settings, setting.port)
        if not _is_set(setting, value):
            continue
        if setting_offer.state != imager_settings.OFFERED:
            problems.append(f"{setting.devices_field}: {image} doesn't offer it: {setting_offer.reason}")
            continue
        for choice in setting.field.choices:
            if choice.value == value and choice not in setting_offer.choices:
                problems.append(f"{setting.devices_field}: {image} doesn't offer the mode that is set: it needs "
                                f"the capability {choice.gate.capability}")
    if offer.setting("user_required").state == imager_settings.OFFERED:
        for path, missing in (("user.name", not device.user), ("user.password_hash", not device.password_hash)):
            if missing:
                problems.append(f"{path}: missing; {image} requires a user name and a login password "
                                "(user_required)")
    if device.password_hash.startswith(YESCRYPT_PREFIXES) and (
            imager_settings.password_hashing(release.release_date) != imager_settings.YESCRYPT):
        problems.append(f"user.password_hash: a yescrypt hash, and {image} is dated before "
                        f"{imager_settings.YESCRYPT_SINCE} or not dated: Imager gives its images a sha256-crypt "
                        "($5$) hash (osUsesYescrypt)")
    return problems


def load_file(path, capabilities=None):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SchemaError([f"cannot read it: {error.__class__.__name__}"]) from None
    return load(text, capabilities)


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
        devices = load_file(path, declared_capabilities())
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
        devices = load(text, declared_capabilities())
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
