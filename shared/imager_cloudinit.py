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

It ports every setting the registry lists as supported, each as the field
of Settings that the registry names:

  - Hostname: hostname
  - Time zone: timezone
  - Keyboard layout: keyboard
  - User name: user
  - Login password: password_hash
  - Passwordless sudo: passwordless_sudo
  - SSH: ssh_enabled
  - SSH public keys: ssh_keys
  - SSH password login: ssh_password_authentication
  - Wi-Fi network: wifi_ssid
  - Wi-Fi passphrase: wifi_password
  - Open Wi-Fi network: wifi_open
  - Wi-Fi country: wifi_country
  - Hidden Wi-Fi network: wifi_hidden
  - WPA3 only: wifi_wpa3_only
  - I2C: i2c
  - SPI: spi
  - 1-Wire: onewire
  - Serial: serial
  - USB gadget: usb_gadget
  - A user is required: user_required

Of what these generators write, one setting is excluded, for the owner's
reason (pi-forge#109):

  - Raspberry Pi Connect (rpi_connect): Imager writes a per-person Raspberry
    Pi ID token and turns on remote access through Raspberry Pi's cloud
    service. That is a personal account secret and an internet-facing remote
    path, where pi-forge keeps device access on the LAN and off the public
    page.

Secure boot signing, the registry's other exclusion, is no part of these
files: Imager signs the boot files instead.

Where Imager would write something other than the settings say, or drop a
setting, the port refuses the settings with a ValueError that names the
setting and never holds a value: SSH keys or password login with SSH off,
a Wi-Fi setting without a network, WPA3-only with a 64-hex key, and
user_required without a user name and a password hash, which Imager
refuses to write. The two cloud-init formats of Imager's manifest differ
only in the `rpi:` section of the interfaces and the USB gadget, which
`cloudinit-rpi` (Raspberry Pi OS) carries and `cloudinit` (NixOS) does not:
for `cloudinit` the port refuses those settings, where Imager drops them.
Without them, both formats get the same files.

What Imager also writes:

  - `cfg80211.ieee80211_regdom=CC` on cmdline.txt when a Wi-Fi country is
    set (ImageWriter::_applyCloudInitCustomisationFromSettings):
    cmdline_append() is what it appends, which the network installer
    appends too;
  - a meta-data with a new instance-id, and `ds=nocloud;i=ID` on
    cmdline.txt: not carried here, as the images ship their own meta-data,
    which a freshly written image has never seen.
"""
from dataclasses import dataclass
import re
import unicodedata

# Imager's init_format of each cloud-init image family.
RASPBERRY_PI_OS = "cloudinit-rpi"
NIXOS = "cloudinit"
INIT_FORMATS = (RASPBERRY_PI_OS, NIXOS)

# The serial port's modes, as devices.yaml and the registry name Imager's
# choices (Disabled, Default, Console & Hardware, Hardware, Console).
SERIAL_MODES = ("disabled", "default", "console_and_hardware", "hardware", "console")
# cc_raspberry_pi's serial for each mode that turns it on, as Imager writes
# it: true for the system's default, else console and hardware.
_SERIAL_LINES = {
    "default": ["    serial: true"],
    "console_and_hardware": ["    serial:", "      console: true", "      hardware: true"],
    "hardware": ["    serial:", "      console: false", "      hardware: true"],
    "console": ["    serial:", "      console: true", "      hardware: false"],
}
# The settings of the rpi: section, which only cloudinit-rpi carries.
RPI_SETTINGS = ("i2c", "spi", "onewire", "serial", "usb_gadget")

# The kernel parameter Imager appends to cmdline.txt for the Wi-Fi country.
REGULATORY_DOMAIN_PARAMETER = "cfg80211.ieee80211_regdom="

# WPA's 64-hex-digit raw PSK (Imager's isHexPsk).
_HEX_PSK = re.compile(r"[0-9A-Fa-f]{64}")
_COUNTRY_CODE = re.compile(r"[A-Za-z]{2}")


@dataclass(frozen=True)
class Settings:
    """Imager's customisation choices; empty or off means not set."""

    hostname: str = ""
    timezone: str = ""
    keyboard: str = ""
    user: str = ""
    # A crypt(3) hash: Imager hashes a typed password before it writes it.
    password_hash: str = ""
    passwordless_sudo: bool = False
    # SSH on needs public keys or password login, and a user.
    ssh_enabled: bool = False
    # One public key per item, each one line.
    ssh_keys: tuple = ()
    ssh_password_authentication: bool = False
    wifi_ssid: str = ""
    # A network has a passphrase, or is open: never both, never neither.
    wifi_password: str = ""
    wifi_open: bool = False
    wifi_country: str = ""
    wifi_hidden: bool = False
    wifi_wpa3_only: bool = False
    # The rpi: section, cloudinit-rpi only.
    i2c: bool = False
    spi: bool = False
    onewire: bool = False
    # One of SERIAL_MODES.
    serial: str = "disabled"
    usb_gadget: bool = False
    # A check, not output: the image needs a user name and a password.
    user_required: bool = False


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


def wifi_passphrase(settings):
    """The passphrase as Imager writes it: without the line terminators that
    a pasted passphrase carries (resolveWifiPassphrase)."""
    return settings.wifi_password.replace("\r", "").replace("\n", "")


def sanitised_country_code(value):
    """The Wi-Fi country for the kernel command line, as Imager's
    sanitisedCountryCode holds it: two ASCII letters, trimmed and in the
    case given, or "" for anything else."""
    value = trimmed(value)
    return value if _COUNTRY_CODE.fullmatch(value) else ""


def _rpi_setting_is_set(settings, name):
    value = getattr(settings, name)
    return value != "disabled" if name == "serial" else value


def problems(settings, init_format):
    """Why Imager would not write these settings as they say, one line
    each; empty when it would. No line holds a value."""
    if init_format not in INIT_FORMATS:
        return [f"the init_format is not a cloud-init format: {', '.join(INIT_FORMATS)}"]
    found = []
    user = trimmed(settings.user)

    # SSH: Imager writes keys and password login only with SSH on.
    keys = [trimmed(key) for key in settings.ssh_keys]
    if any(not key or "\n" in key or "\r" in key for key in keys):
        # Imager reads one key per line of a .pub file; here each is one item.
        found.append("each SSH public key (ssh_keys) must be one line that is not empty")
    if keys and not settings.ssh_enabled:
        found.append("SSH public keys (ssh_keys) need SSH on (ssh_enabled)")
    if settings.ssh_password_authentication and not settings.ssh_enabled:
        found.append("SSH password login (ssh_password_authentication) needs SSH on (ssh_enabled)")
    if settings.ssh_enabled and not keys and not settings.ssh_password_authentication:
        found.append("SSH on (ssh_enabled) needs SSH public keys (ssh_keys) or SSH password login "
                     "(ssh_password_authentication)")
    if settings.ssh_enabled and not user:
        # Imager would fall back to the name of whoever runs it.
        found.append("SSH on (ssh_enabled) needs a user name (user)")
    if settings.ssh_password_authentication and not settings.password_hash:
        found.append("SSH password login (ssh_password_authentication) needs a login password (password_hash)")
    if settings.user_required and not (user and settings.password_hash):
        found.append("the image requires a user name (user) and a login password (password_hash): "
                     "user_required")

    # Wi-Fi: a network has a passphrase or is open.
    if settings.wifi_ssid:
        passphrase = wifi_passphrase(settings)
        if settings.wifi_open and passphrase:
            found.append("an open Wi-Fi network (wifi_open) has no passphrase (wifi_password)")
        if not settings.wifi_open and not passphrase:
            found.append("a Wi-Fi network (wifi_ssid) needs a passphrase (wifi_password), or wifi_open for an "
                         "open network")
        if settings.wifi_wpa3_only and not passphrase:
            found.append("WPA3-only (wifi_wpa3_only) needs a passphrase (wifi_password)")
        if settings.wifi_wpa3_only and _HEX_PSK.fullmatch(passphrase):
            found.append("WPA3-only (wifi_wpa3_only) takes a passphrase (wifi_password), not a 64-hex key")
    else:
        for name in ("wifi_open", "wifi_hidden", "wifi_wpa3_only"):
            if getattr(settings, name):
                found.append(f"{name} needs a Wi-Fi network (wifi_ssid)")

    # The rpi: section.
    if settings.serial not in SERIAL_MODES:
        found.append(f"serial must be one of {', '.join(SERIAL_MODES)}")
    elif init_format != RASPBERRY_PI_OS:
        for name in RPI_SETTINGS:
            if _rpi_setting_is_set(settings, name):
                found.append(f"{name} needs a {RASPBERRY_PI_OS} image: only Raspberry Pi OS applies Imager's "
                             "rpi: section")
    return found


def check(settings, init_format):
    """Refuse, with a ValueError, settings that Imager would not write as
    they say."""
    found = problems(settings, init_format)
    if found:
        raise ValueError("; ".join(found))


def user_data(settings, init_format):
    """The user-data file, or "" when Imager writes none."""
    check(settings, init_format)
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
    # Imager's rules: the user: section for a user with a password, or for
    # SSH with keys; its password is locked when it has none.
    has_credentials = bool(user and password_hash)
    has_keys = settings.ssh_enabled and bool(keys)
    if has_credentials or has_keys:
        lines += ["user:", f'  name: "{yaml_escape(user)}"', "  shell: /bin/bash"]
        if password_hash:
            lines += ["  lock_passwd: false", f'  passwd: "{yaml_escape(password_hash)}"']
        else:
            lines.append("  lock_passwd: true")
        if has_keys:
            lines.append("  ssh_authorized_keys:")
            lines += [f'    - "{yaml_escape(key)}"' for key in keys]
        # null keeps the default user's groups but drops its NOPASSWD rule.
        lines.append("  sudo: ALL=(ALL) NOPASSWD:ALL" if settings.passwordless_sudo else "  sudo: null")
    if settings.ssh_enabled:
        lines.append("ssh_pwauth: true" if settings.ssh_password_authentication else "ssh_pwauth: false")

    if init_format == RASPBERRY_PI_OS:
        lines += _rpi_section(settings)

    sudo_runcmd = settings.passwordless_sudo and (has_credentials or has_keys)
    rfkill_runcmd = bool(trimmed(settings.wifi_country)) and not settings.wifi_ssid
    if settings.ssh_enabled or sudo_runcmd or rfkill_runcmd:
        lines.append("runcmd:")

        def runcmd(command):
            lines.append(f'  - [ sh, -c, "{yaml_escape(command)}" ]')

        if settings.ssh_enabled:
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


def _rpi_section(settings):
    """cc_raspberry_pi's rpi: section, as Imager writes it for cloudinit-rpi."""
    interfaces = [f"    {name}: true" for name in ("i2c", "spi", "onewire") if getattr(settings, name)]
    interfaces += _SERIAL_LINES.get(settings.serial, [])
    if not (settings.usb_gadget or interfaces):
        return []
    lines = ["rpi:"]
    if settings.usb_gadget:
        lines.append("  enable_usb_gadget: true")
    if interfaces:
        lines += ["  interfaces:", *interfaces]
    return lines


def network_config(settings, init_format):
    """The network-config file, or "" when Imager writes none (no Wi-Fi)."""
    check(settings, init_format)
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
    if settings.wifi_hidden:
        lines.append("          hidden: true")
    passphrase = wifi_passphrase(settings)
    if settings.wifi_open:
        lines += ["          auth:", "            key-management: none"]
    elif settings.wifi_wpa3_only:
        # An explicit SAE auth block turns WPA2/WPA3 transition mode off.
        lines += ["          auth:", "            key-management: sae",
                  f'            password: "{yaml_escape(passphrase)}"']
    else:
        lines.append(f'          password: "{yaml_escape(passphrase)}"')
    lines.append("      optional: true")
    return "\n".join(lines) + "\n"


def files(settings, init_format):
    """{file name: contents} of the files Imager writes for the settings."""
    rendered = {"user-data": user_data(settings, init_format),
                "network-config": network_config(settings, init_format)}
    return {name: text for name, text in rendered.items() if text}


def cmdline_append(settings, init_format):
    """What Imager appends to the boot partition's cmdline.txt, after
    trimming it, for the settings: " cfg80211.ieee80211_regdom=CC" for a
    Wi-Fi country that is a country code, when it writes any file; else ""."""
    country = sanitised_country_code(settings.wifi_country)
    if not country or not files(settings, init_format):
        return ""
    return " " + REGULATORY_DOMAIN_PARAMETER + country
