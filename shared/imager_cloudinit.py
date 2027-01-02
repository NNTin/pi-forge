"""The cloud-init files Raspberry Pi Imager writes to a card's boot partition.

A port of Imager's CustomisationGenerator::generateCloudInitUserData and
generateCloudInitNetworkConfig (src/customization_generator.cpp) of the
Imager that shared/pins.json pins as rpi-imager: raspberrypi/rpi-imager
v2.1.0 at 59702384. shared/imager_settings.py holds every setting of that
Imager and what pi-forge does with it. The port adds the "#cloud-config" line
that DownloadThread::_customizeImage puts in front of the user-data. Both the
Raspberry Pi OS boot test and the network install server render with it, so
what a network install writes is what Imager would write for the same
settings. Imager's generator, compiled at the pin, is the reference: CI
compares this port with it byte for byte (shared/imager_reference.py).

It covers the settings pi-forge uses: hostname, time zone, keyboard layout,
a user with a password hash and SSH public keys, passwordless sudo, and a
Wi-Fi network with or without a passphrase and its country. SSH is enabled
with public-key authentication when there are keys. Imager's other choices
are not ported: SSH password authentication, Raspberry Pi Connect, a hidden or
WPA3-only network, and the interfaces and USB gadget of the `rpi:` section.

The two cloud-init formats of Imager's manifest differ only in that `rpi:`
section, which `cloudinit-rpi` (Raspberry Pi OS) allows and `cloudinit`
(NixOS) does not. Without it, both get the same files.

What Imager also does and the files here don't carry:

  - a meta-data with a new instance-id, and `ds=nocloud;i=ID` on
    cmdline.txt: the images ship their own meta-data, which a freshly written
    image has never seen;
  - `cfg80211.ieee80211_regdom=CC` on cmdline.txt when a Wi-Fi country is
    set: network-config names the country as the regulatory domain.
"""
from dataclasses import dataclass
import unicodedata

# Imager's init_format of each cloud-init image family.
RASPBERRY_PI_OS = "cloudinit-rpi"
NIXOS = "cloudinit"
INIT_FORMATS = (RASPBERRY_PI_OS, NIXOS)


@dataclass(frozen=True)
class Settings:
    """Imager's customisation choices; empty means not set."""

    hostname: str = ""
    timezone: str = ""
    keyboard: str = ""
    user: str = ""
    # A crypt(3) hash: Imager hashes a typed password before it writes it.
    password_hash: str = ""
    # One public key per item, each one line.
    ssh_keys: tuple = ()
    passwordless_sudo: bool = False
    wifi_ssid: str = ""
    # Empty: an open network.
    wifi_password: str = ""
    wifi_country: str = ""


def yaml_escape(value):
    """A value for a YAML double-quoted scalar, as Imager escapes it.

    yamlEscapeSsidOctets for valid UTF-8, which every str is: characters
    beyond ASCII are written as they are, but for the C1 controls, the line
    and paragraph separators, the BOM and U+FFFE/U+FFFF; ASCII controls are
    escaped.
    """
    named = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f", "\0": "\\0"}
    out = []
    for char in value:
        code = ord(char)
        if code >= 0x80:
            if code < 0xA0 or code in (0x2028, 0x2029, 0xFEFF, 0xFFFE, 0xFFFF):
                out.append(f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}")
            else:
                out.append(char)
        elif char in named:
            out.append(named[char])
        elif 0x20 <= code < 0x7F:
            out.append(char)
        else:
            out.append(f"\\x{code:02x}")
    return "".join(out)


# QChar::isSpace beyond the Unicode separators (Zs, Zl, Zp): the ASCII
# whitespace controls and NEL. Unlike str.strip, not U+001C to U+001F.
_QT_SPACE_CONTROLS = frozenset("\t\n\v\f\r\x85")


def _qt_space(char):
    return char in _QT_SPACE_CONTROLS or unicodedata.category(char) in ("Zs", "Zl", "Zp")


def trimmed(value):
    """The value without leading and trailing white space, as Imager's
    QString::trimmed takes it off."""
    start, end = 0, len(value)
    while start < end and _qt_space(value[start]):
        start += 1
    while end > start and _qt_space(value[end - 1]):
        end -= 1
    return value[start:end]


def shell_quote(value):
    """One shell word, as Imager's shellQuote writes it."""
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _check_format(init_format):
    if init_format not in INIT_FORMATS:
        raise ValueError(f"init_format {init_format!r} is not a cloud-init format: {', '.join(INIT_FORMATS)}")


def user_data(settings, init_format):
    """The user-data file, or "" when Imager writes none."""
    _check_format(init_format)
    lines = []
    hostname = trimmed(settings.hostname)
    if hostname:
        lines += [
            f'hostname: "{yaml_escape(hostname)}"',
            "manage_etc_hosts: true",
            "packages:",
            "- avahi-daemon",
            "apt:",
            "  preserve_sources_list: true",
            "  conf: |",
            "    Acquire {",
            '      Check-Date "false";',
            "    };",
        ]
    timezone = trimmed(settings.timezone)
    if timezone:
        lines.append(f'timezone: "{yaml_escape(timezone)}"')
    keyboard = trimmed(settings.keyboard)
    if keyboard:
        lines += ["keyboard:", "  model: pc105", f'  layout: "{yaml_escape(keyboard)}"']

    user = trimmed(settings.user)
    password_hash = settings.password_hash
    keys = [trimmed(key) for key in settings.ssh_keys]
    if any(not key or "\n" in key or "\r" in key for key in keys):
        # Imager reads one key per line of a .pub file; here each is one item.
        raise ValueError("each SSH key must be one line that is not empty")
    # Imager turns SSH on, with public-key authentication, for the keys.
    ssh = bool(keys)
    has_credentials = bool(user and password_hash)
    if (has_credentials or ssh) and not user:
        # Imager would fall back to the name of whoever runs it.
        raise ValueError("SSH keys need a user name")
    if has_credentials or ssh:
        lines += ["user:", f'  name: "{yaml_escape(user)}"', "  shell: /bin/bash"]
        if password_hash:
            lines += ["  lock_passwd: false", f'  passwd: "{yaml_escape(password_hash)}"']
        else:
            lines.append("  lock_passwd: true")
        if ssh:
            lines.append("  ssh_authorized_keys:")
            lines += [f'    - "{yaml_escape(key)}"' for key in keys]
        # null keeps the default user's groups but drops its NOPASSWD rule.
        lines.append("  sudo: ALL=(ALL) NOPASSWD:ALL" if settings.passwordless_sudo else "  sudo: null")
    if ssh:
        lines.append("ssh_pwauth: false")

    sudo_runcmd = settings.passwordless_sudo and (has_credentials or ssh)
    rfkill_runcmd = bool(trimmed(settings.wifi_country)) and not settings.wifi_ssid
    if ssh or sudo_runcmd or rfkill_runcmd:
        lines.append("runcmd:")

        def runcmd(command):
            lines.append(f'  - [ sh, -c, "{yaml_escape(command)}" ]')

        if ssh:
            lines.append("  - [ systemctl, enable, --now, ssh ]")
        if sudo_runcmd:
            sudoers = f"/etc/sudoers.d/010_{user}-nopasswd"
            runcmd(f"echo {shell_quote(f'{user} ALL=(ALL) NOPASSWD:ALL')} >{shell_quote(sudoers)}")
            runcmd(f"chmod 0440 {shell_quote(sudoers)}")
        if rfkill_runcmd:
            lines.append("  - [ rfkill, unblock, wifi ]")
            runcmd('for f in /var/lib/systemd/rfkill/*:wlan; do echo 0 > "$f"; done')

    if not lines:
        return ""
    return "#cloud-config\nmanage_resolv_conf: false\n\n" + "\n".join(lines) + "\n"


def network_config(settings):
    """The network-config file, or "" when Imager writes none (no Wi-Fi)."""
    if not settings.wifi_ssid:
        return ""
    lines = [
        "network:",
        "  version: 2",
        "  ethernets:",
        "    eth0:",
        "      dhcp4: true",
        "      dhcp6: true",
        "      optional: true",
        "  wifis:",
        "    wlan0:",
        "      dhcp4: true",
    ]
    country = trimmed(settings.wifi_country).upper()
    if country:
        lines.append(f'      regulatory-domain: "{yaml_escape(country)}"')
    lines += ["      access-points:", f'        "{yaml_escape(settings.wifi_ssid)}":']
    # Imager drops line terminators that a pasted passphrase carries.
    password = settings.wifi_password.replace("\r", "").replace("\n", "")
    if password:
        lines.append(f'          password: "{yaml_escape(password)}"')
    else:
        lines += ["          auth:", "            key-management: none"]
    lines.append("      optional: true")
    return "\n".join(lines) + "\n"


def files(settings, init_format):
    """{file name: contents} of the files Imager writes for the settings."""
    rendered = {"user-data": user_data(settings, init_format), "network-config": network_config(settings)}
    return {name: text for name, text in rendered.items() if text}
