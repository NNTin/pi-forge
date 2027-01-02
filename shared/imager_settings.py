"""Every setting of Raspberry Pi Imager, and what pi-forge does with each.

The Imager is the one shared/pins.json pins as rpi-imager. Its contract,
extracted into shared/imager-contract.json by shared/imager_contract.py, says
which settings, capabilities and init_formats exist. This registry says what
they mean for pi-forge. Its tests fail when the snapshot holds a capability,
an init_format or a settings key that the registry doesn't classify.

For each setting the registry holds:

  - Imager's keys (its customizationSettings keys) and its wizard page;
  - its gating rule, as Imager decides whether to offer it
    (WizardContainer.qml's isStepOffered, OSSelectionStep.qml and
    IfAndFeaturesCustomizationStep.qml's updateCaps): every customisable
    init_format, an OS capability, a device and an OS capability, or a
    device capability;
  - the init_formats pi-forge applies it to;
  - its field and checks;
  - its secrecy: shown, a fact (whether it is set, or a fingerprint) or
    write-only;
  - its devices.yaml and rollout field;
  - an explanation, its default, and its effect on Raspberry Pi OS and on
    NixOS;
  - its status: supported, excluded (with the reason) or unported (known,
    not supported yet);
  - its port: the field of imager_cloudinit.Settings that renders it. A
    setting is supported exactly when imager_cloudinit renders it; until
    then it is unported, and the page and the server say so.

A capability's status follows from the settings it gates: supported when it
gates a supported setting, excluded for the two exclusions, and unported
otherwise.

offer() answers "which settings, for this manifest entry": given its
init_format, its OS capabilities and the device's capabilities, it reports
each setting as offered, excluded, not offered or not supported yet, each
with a reason, and each capability as supported, excluded, unported or
unknown.

imager_customization() maps imager_cloudinit's Settings to Imager's
customizationSettings keys, and password_hashing() says how Imager hashes a
login password for a release_date. The reference test of pi-forge#111
(shared/imager_reference.py) checks both against Imager's own generator.
"""
from dataclasses import dataclass
import datetime
import re

# ----------------------------------------------------------- the statuses

SUPPORTED = "supported"
EXCLUDED = "excluded"
# Known to the registry, but not ported yet: shown as "not supported yet".
UNPORTED = "unported"
# An init_format that pi-forge images don't use.
UNUSED = "unused"
STATUSES = (SUPPORTED, EXCLUDED, UNPORTED)

# Secrecy: what the page and the device view may show of a setting's value.
SHOWN = "shown"
# Only whether it is set, or for SSH keys their fingerprints.
FACT = "fact"
# Never shown, pre-filled, returned or logged: it is only ever written.
WRITE_ONLY = "write_only"
SECRECIES = (SHOWN, FACT, WRITE_ONLY)

# ------------------------------------------------------------ init_formats

RASPBERRY_PI_OS = "cloudinit-rpi"
NIXOS = "cloudinit"


@dataclass(frozen=True)
class InitFormat:
    name: str
    status: str
    # The image family that uses it, or why pi-forge doesn't.
    description: str


INIT_FORMATS = {
    fmt.name: fmt
    for fmt in (
        InitFormat(RASPBERRY_PI_OS, SUPPORTED,
                   "Raspberry Pi OS: cloud-init with cc_raspberry_pi, which applies Imager's rpi: section"),
        InitFormat(NIXOS, SUPPORTED, "NixOS: cloud-init without the rpi: section"),
        InitFormat("systemd", UNUSED,
                   "not used by pi-forge images: Imager's firstrun.sh for images from before cloud-init"),
        InitFormat("rpi-preseed", UNUSED, "not used by pi-forge images: Imager's preseed TOML"),
        InitFormat("none", UNUSED, "not used by pi-forge images: Imager customises nothing"),
        InitFormat("", UNUSED, "not used by pi-forge images: an entry without an init_format, "
                   "which Imager doesn't customise"),
    )
}
# What pi-forge writes for: the formats imager_cloudinit renders.
PI_FORGE_FORMATS = (RASPBERRY_PI_OS, NIXOS)
FAMILIES = {RASPBERRY_PI_OS: "Raspberry Pi OS", NIXOS: "NixOS"}
# ImageWriter::setSrc turns "none" into "", and imageSupportsCustomization()
# is then false: Imager customises every other init_format.
NOT_CUSTOMISED = ("", "none")
# ImageWriter::imageSupportsCcRpi(): the only init_format that carries the
# rpi: section, for the interfaces page.
CC_RPI = RASPBERRY_PI_OS

# ----------------------------------------- capability sides and exclusions

OS = "os"
DEVICE = "device"

# The owner's reasons (pi-forge#109): shown on the page and in the docs.
EXCLUSIONS = {
    "secure_boot": (
        "Imager signs the boot files with the owner's private RSA key, set in its App Options, and the "
        "Pi then boots only what that key signs. The page and the server would have to hold that "
        "private key, a wrong key or a half-done setup leaves the Pi unable to boot, and pi-forge "
        "images aren't built for signed boot."
    ),
    "rpi_connect": (
        "Imager writes a per-person Raspberry Pi ID token and turns on remote access through "
        "Raspberry Pi's cloud service. That is a personal account secret and an internet-facing "
        "remote path, where pi-forge keeps device access on the LAN and off the public page."
    ),
}



# ------------------------------------------------------------- the gating

# Imager's gating rules.
EVERY_FORMAT = "every_format"
OS_CAPABILITY = "os_capability"
DEVICE_AND_OS_CAPABILITY = "device_and_os_capability"
DEVICE_CAPABILITY = "device_capability"
RULES = (EVERY_FORMAT, OS_CAPABILITY, DEVICE_AND_OS_CAPABILITY, DEVICE_CAPABILITY)


@dataclass(frozen=True)
class Gate:
    """When Imager offers a setting, for an image it customises."""

    rule: str
    capability: str = ""
    # The interfaces page also needs imageSupportsCcRpi(): cloudinit-rpi.
    cc_rpi: bool = False


EVERY = Gate(EVERY_FORMAT)

# ---------------------------------------------------------------- fields

TEXT = "text"
BOOLEAN = "boolean"
CHOICE = "choice"
# A secret stored as typed: the Wi-Fi passphrase.
SECRET = "secret"
# A login password: typed twice, as on Imager's user page, hashed at once
# as Imager's cryptPassword does (password_hashing), and stored only as its
# crypt(3) hash.
PASSWORD = "password"
# SSH public keys, one per line.
KEYS = "keys"
# Nothing to enter: a rule (user_required), or an excluded setting.
NONE = "none"
KINDS = (TEXT, BOOLEAN, CHOICE, SECRET, PASSWORD, KEYS, NONE)


@dataclass(frozen=True)
class Choice:
    # The value in devices.yaml and rollouts.
    value: str
    # Imager's value, which its generator reads.
    imager: str
    # A further rule for this choice alone, or None.
    gate: Gate = None


@dataclass(frozen=True)
class Field:
    kind: str
    checks: tuple = ()
    choices: tuple = ()


@dataclass(frozen=True)
class Setting:
    name: str
    label: str
    # Imager's wizard page: a src/wizard/*Step.qml without .qml.
    page: str
    imager_keys: tuple
    gate: Gate
    # The init_formats pi-forge applies it to.
    init_formats: tuple
    field: Field
    secrecy: str
    devices_field: str
    rollout_field: str
    explanation: str
    default: str
    raspberry_pi_os: str
    nixos: str
    status: str = UNPORTED
    reason: str = ""
    # The field of imager_cloudinit.Settings that renders it; empty until
    # it is ported.
    port: str = ""
    # For a setting that is a fact or write-only: the device view's name for
    # what it publishes instead of the value, whether it is set or, for SSH
    # keys, their fingerprints.
    fact: str = ""


BOTH = PI_FORGE_FORMATS
ONLY_RASPBERRY_PI_OS = (RASPBERRY_PI_OS,)
NOT_ON_NIXOS = "not offered: only Raspberry Pi OS applies Imager's rpi: section (cc_raspberry_pi)"
NOT_SUPPORTED = "not supported by pi-forge"


def _interface(name, label, key, capability, devices_name, effect, explanation):
    return Setting(
        name=name, status=SUPPORTED, port=name, label=label, page="IfAndFeaturesCustomizationStep",
        imager_keys=(key,),
        gate=Gate(DEVICE_AND_OS_CAPABILITY, capability, cc_rpi=True), init_formats=ONLY_RASPBERRY_PI_OS,
        field=Field(BOOLEAN, ("true or false",)), secrecy=SHOWN,
        devices_field=f"interfaces.{devices_name}", rollout_field=f"interfaces.{devices_name}",
        explanation=explanation, default="off",
        raspberry_pi_os=f"cc_raspberry_pi {effect} through raspi-config on first boot", nixos=NOT_ON_NIXOS,
    )


SERIAL_CHOICES = (
    Choice("disabled", "Disabled"),
    Choice("default", "Default"),
    Choice("console_and_hardware", "Console & Hardware"),
    Choice("hardware", "Hardware"),
    Choice("console", "Console", Gate(DEVICE_CAPABILITY, "serial_on_console_only")),
)

# Imager's value of each serial mode.
SERIAL_IMAGER = {choice.value: choice.imager for choice in SERIAL_CHOICES}

_SETTINGS = (
    Setting(
        name="hostname", status=SUPPORTED, port="hostname", label="Hostname", page="HostnameCustomizationStep", imager_keys=("hostname",),
        gate=EVERY, init_formats=BOTH,
        field=Field(TEXT, (
            "Imager: a letter or digit, then up to 62 letters, digits and hyphens",
            "devices.yaml: lower case, and not ending in a hyphen",
        )),
        secrecy=SHOWN, devices_field="hostname", rollout_field="hostname",
        explanation="The device's name on the network, also published over mDNS as NAME.local.",
        default="not set: the image keeps its own hostname",
        raspberry_pi_os="cloud-init sets /etc/hostname and /etc/hosts (manage_etc_hosts) and installs "
                        "avahi-daemon",
        nixos="cloud-init's update_hostname writes /etc/hostname, which hostnamed and avahi publish",
    ),
    Setting(
        name="timezone", status=SUPPORTED, port="timezone", label="Time zone", page="LocaleCustomizationStep", imager_keys=("timezone",),
        gate=EVERY, init_formats=BOTH,
        field=Field(TEXT, ("a tz database name such as Europe/Berlin",)),
        secrecy=SHOWN, devices_field="timezone", rollout_field="timezone",
        explanation="The time zone of the system clock.",
        default="not set: the image keeps its time zone",
        raspberry_pi_os="cloud-init's timezone module sets /etc/localtime and /etc/timezone",
        nixos="pi-forge-imager sets it with timedatectl on first boot, from the cloud-config cloud-init "
              "records; NixOS leaves /etc/localtime mutable and keeps it",
    ),
    Setting(
        name="keyboard", status=SUPPORTED, port="keyboard", label="Keyboard layout", page="LocaleCustomizationStep", imager_keys=("keyboard",),
        gate=EVERY, init_formats=BOTH,
        field=Field(TEXT, ("an XKB layout name such as de or us",)),
        secrecy=SHOWN, devices_field="keyboard", rollout_field="keyboard",
        explanation="The layout of a keyboard plugged into the device, on the console and in X.",
        default="not set: the image keeps its layout",
        raspberry_pi_os="cloud-init's keyboard module sets the layout, with model pc105",
        nixos="pi-forge-imager writes the console keymap, converted as systemd-localed does, and the X "
              "layout (XKBLAYOUT, XKBMODEL pc105) to /etc/vconsole.conf on first boot, kept across reboots; "
              "the images have no X server",
    ),
    Setting(
        name="user_name", status=SUPPORTED, port="user", label="User name", page="UserCustomizationStep", imager_keys=("sshUserName",),
        gate=EVERY, init_formats=BOTH,
        field=Field(TEXT, (
            "Imager: a lower-case letter or _ first, then lower-case letters, digits, _ and -",
            "devices.yaml: up to 32 characters, and not root",
        )),
        secrecy=SHOWN, devices_field="user.name", rollout_field="user.name",
        explanation="The login user, who may use sudo.",
        default="pi, the image's default user",
        raspberry_pi_os="cloud-init renames the default user to it and keeps its groups (sudo, adm, gpio, ...)",
        nixos="cloud-init creates the image's default user under this name, with its groups (wheel, "
              "networkmanager, ...)",
    ),
    Setting(
        name="password", status=SUPPORTED, port="password_hash", label="Login password", page="UserCustomizationStep", imager_keys=("sshUserPassword",),
        gate=EVERY, init_formats=BOTH,
        field=Field(PASSWORD, (
            "typed twice, and stored only as its crypt(3) hash",
            "hashed as Imager's cryptPassword does: yescrypt for an entry whose release_date is 2023-01-01 "
            "or later, otherwise sha256-crypt ($5$)",
        )),
        secrecy=WRITE_ONLY, devices_field="user.password_hash", rollout_field="user.password_hash",
        fact="password_set",
        explanation="The user's password, for login and for sudo.",
        default="none: the account is locked, and logs in with SSH keys only",
        raspberry_pi_os="cloud-init sets the user's password hash and unlocks the account (lock_passwd: false)",
        nixos="cloud-init sets the user's password hash and unlocks the account (lock_passwd: false)",
    ),
    Setting(
        name="passwordless_sudo", status=SUPPORTED, port="passwordless_sudo", label="Passwordless sudo", page="UserCustomizationStep",
        imager_keys=("passwordlessSudo",), gate=Gate(OS_CAPABILITY, "passwordless_sudo"), init_formats=BOTH,
        field=Field(BOOLEAN, ("true or false",)),
        secrecy=SHOWN, devices_field="passwordless_sudo", rollout_field="passwordless_sudo",
        explanation="Whether sudo runs without asking for the user's password.",
        default="off: sudo asks for the user's password",
        raspberry_pi_os="on: cloud-init gives the user NOPASSWD:ALL; off: Imager writes sudo: null, which "
                        "drops the default user's NOPASSWD rule",
        nixos="on: cloud-init writes the user's NOPASSWD:ALL rule to /etc/sudoers.d; off: sudo: null, and "
              "the user sudoes through wheel with the password",
    ),
    Setting(
        name="ssh_enabled", status=SUPPORTED, port="ssh_enabled", label="SSH", page="RemoteAccessStep", imager_keys=("sshEnabled",),
        gate=EVERY, init_formats=BOTH,
        field=Field(BOOLEAN, ("true or false", "on needs SSH keys or password login")),
        secrecy=SHOWN, devices_field="ssh.enabled", rollout_field="ssh.enabled",
        explanation="Whether the device runs an SSH server, on the LAN.",
        default="off",
        raspberry_pi_os="on: Imager's runcmd enables and starts ssh.service; off: sshd stays off",
        nixos="on: sshd runs, reachable from the LAN only; off: sshd doesn't start (pi-forge-imager reads "
              "Imager's runcmd and SSH keys)",
    ),
    Setting(
        name="ssh_authorized_keys", status=SUPPORTED, port="ssh_keys", label="SSH public keys", page="RemoteAccessStep",
        imager_keys=("sshAuthorizedKeys",), gate=EVERY, init_formats=BOTH,
        field=Field(KEYS, (
            "one OpenSSH public key per line: ssh-ed25519, ssh-rsa, ecdsa-sha2-nistp256/384/521, "
            "sk-ssh-ed25519@openssh.com or sk-ecdsa-sha2-nistp256@openssh.com",
            "never a private key",
        )),
        secrecy=FACT, devices_field="ssh_authorized_keys", rollout_field="ssh_authorized_keys",
        fact="ssh_key_fingerprints",
        explanation="The public keys that may log in as the user over SSH; shown by their SHA-256 fingerprints.",
        default="none",
        raspberry_pi_os="cloud-init writes them to the user's ~/.ssh/authorized_keys",
        nixos="cloud-init writes them to the user's ~/.ssh/authorized_keys",
    ),
    Setting(
        name="ssh_password_authentication", status=SUPPORTED, port="ssh_password_authentication", label="SSH password login", page="RemoteAccessStep",
        imager_keys=("sshPasswordAuth",), gate=EVERY, init_formats=BOTH,
        field=Field(BOOLEAN, ("true or false", "needs the login password")),
        secrecy=SHOWN, devices_field="ssh.password_authentication", rollout_field="ssh.password_authentication",
        explanation="Whether SSH accepts the user's password as well as keys.",
        default="off: SSH keys only",
        raspberry_pi_os="on: ssh_pwauth: true, and sshd accepts the user's password",
        nixos="on: sshd accepts the user's password; root login stays off",
    ),
    Setting(
        name="wifi_ssid", status=SUPPORTED, port="wifi_ssid", label="Wi-Fi network", page="WifiCustomizationStep",
        imager_keys=("wifiSSID", "wifiConfigured"), gate=EVERY, init_formats=BOTH,
        field=Field(TEXT, ("1 to 32 bytes, without control characters",)),
        secrecy=SHOWN, devices_field="wifi.ssid", rollout_field="wifi.ssid",
        explanation="The name (SSID) of the Wi-Fi network the device joins.",
        default="none: no Wi-Fi, the wired link only",
        raspberry_pi_os="network-config names the network, and NetworkManager joins it",
        nixos="pi-forge-network turns network-config into a NetworkManager connection",
    ),
    Setting(
        name="wifi_password", status=SUPPORTED, port="wifi_password", label="Wi-Fi passphrase", page="WifiCustomizationStep",
        imager_keys=("wifiPassword",), gate=EVERY, init_formats=BOTH,
        field=Field(SECRET, (
            "8 to 63 printable ASCII characters, or a key of 64 hex digits",
            "WPA3-only: 8 to 128 printable ASCII characters, and no 64-hex key",
        )),
        secrecy=WRITE_ONLY, devices_field="wifi.password", rollout_field="wifi.password",
        fact="wifi_passphrase_set",
        explanation="The passphrase of the Wi-Fi network.",
        default="none",
        raspberry_pi_os="NetworkManager joins the network with it (WPA-PSK, or SAE with WPA3-only)",
        nixos="NetworkManager joins the network with it (WPA-PSK, or SAE with WPA3-only)",
    ),
    Setting(
        name="wifi_open", status=SUPPORTED, port="wifi_open", label="Open Wi-Fi network", page="WifiCustomizationStep",
        imager_keys=("wifiMode",), gate=EVERY, init_formats=BOTH,
        field=Field(BOOLEAN, ("true or false", "true: the network has no passphrase, and wifi.password is left out")),
        # A field of its own: one field never has two secrecies, and
        # wifi.password is the passphrase's, which is write-only.
        secrecy=SHOWN, devices_field="wifi.open", rollout_field="wifi.open",
        explanation="The network has no passphrase (Imager's wifiMode open).",
        default="off: the network has a passphrase",
        raspberry_pi_os="NetworkManager joins the network without a passphrase",
        nixos="NetworkManager joins the network without a passphrase",
    ),
    Setting(
        name="wifi_country", status=SUPPORTED, port="wifi_country", label="Wi-Fi country", page="LocaleCustomizationStep",
        imager_keys=("recommendedWifiCountry",), gate=EVERY, init_formats=BOTH,
        field=Field(TEXT, ("a two-letter country code such as DE",)),
        secrecy=SHOWN, devices_field="wifi.country", rollout_field="wifi.country",
        explanation="The country whose Wi-Fi rules (channels, power) the device follows.",
        default="none",
        raspberry_pi_os="the regulatory domain in network-config, and cfg80211.ieee80211_regdom= on "
                        "cmdline.txt as Imager writes it",
        nixos="pi-forge-network sets it as the regulatory domain",
    ),
    Setting(
        name="wifi_hidden", status=SUPPORTED, port="wifi_hidden", label="Hidden Wi-Fi network", page="WifiCustomizationStep",
        imager_keys=("wifiHidden",), gate=EVERY, init_formats=BOTH,
        field=Field(BOOLEAN, ("true or false", "needs a Wi-Fi network")),
        secrecy=SHOWN, devices_field="wifi.hidden", rollout_field="wifi.hidden",
        explanation="The network doesn't broadcast its SSID, so the device probes for it.",
        default="off",
        raspberry_pi_os="network-config has hidden: true, and the NetworkManager connection probes for it",
        nixos="the NetworkManager connection pi-forge-network writes has hidden=true",
    ),
    Setting(
        name="wifi_wpa3_only", status=SUPPORTED, port="wifi_wpa3_only", label="WPA3 only", page="WifiCustomizationStep",
        imager_keys=("wifiMode",), gate=EVERY, init_formats=BOTH,
        field=Field(BOOLEAN, (
            "true or false",
            "needs a passphrase of 8 to 128 printable ASCII characters, not a 64-hex key",
        )),
        secrecy=SHOWN, devices_field="wifi.wpa3_only", rollout_field="wifi.wpa3_only",
        explanation="Join the network with WPA3-Personal (SAE) only (Imager's wifiMode wpa3).",
        default="off: WPA2-Personal (PSK)",
        raspberry_pi_os="network-config has key-management: sae, and NetworkManager uses SAE",
        nixos="the NetworkManager connection pi-forge-network writes uses key-mgmt sae",
    ),
    _interface("i2c", "I2C", "enableI2C", "i2c", "i2c", "turns on I2C (dtparam=i2c_arm=on)",
               "The I2C bus on the GPIO header."),
    _interface("spi", "SPI", "enableSPI", "spi", "spi", "turns on SPI (dtparam=spi=on)",
               "The SPI bus on the GPIO header."),
    _interface("onewire", "1-Wire", "enable1Wire", "onewire", "onewire", "turns on 1-Wire (the w1-gpio overlay)",
               "The 1-Wire bus on a GPIO pin."),
    Setting(
        name="serial", status=SUPPORTED, port="serial", label="Serial", page="IfAndFeaturesCustomizationStep", imager_keys=("enableSerial",),
        gate=Gate(DEVICE_AND_OS_CAPABILITY, "serial", cc_rpi=True), init_formats=ONLY_RASPBERRY_PI_OS,
        field=Field(CHOICE, (
            "one of disabled, default, console_and_hardware, hardware, console",
            "console needs a board with serial_on_console_only",
        ), SERIAL_CHOICES),
        secrecy=SHOWN, devices_field="interfaces.serial", rollout_field="interfaces.serial",
        explanation="The serial port on the GPIO header: off, the system's default, the serial console and "
                    "the UART, the UART only, or the console only.",
        default="disabled",
        raspberry_pi_os="cc_raspberry_pi turns on the UART (enable_uart=1) and puts the serial console on "
                        "cmdline.txt or not, as the mode says",
        nixos=NOT_ON_NIXOS,
    ),
    _interface("usb_gadget", "USB gadget", "enableUsbGadget", "usb_otg", "usb_gadget",
               "makes the USB-C port a USB gadget (dwc2, rpi-usb-gadget)",
               "The device appears to a computer on its USB-C port as a network and storage device."),
    Setting(
        name="user_required", status=SUPPORTED, port="user_required", label="A user is required", page="UserCustomizationStep", imager_keys=(),
        gate=Gate(OS_CAPABILITY, "user_required"), init_formats=BOTH,
        field=Field(NONE, ("the settings must have a user name and a password hash",)),
        secrecy=SHOWN, devices_field="", rollout_field="",
        explanation="The image is not written without a user name and a password.",
        default="not required",
        raspberry_pi_os="Imager and pi-forge refuse to write the image without a user name and a password",
        nixos="Imager and pi-forge refuse to write the image without a user name and a password",
    ),
    Setting(
        name="secure_boot", label="Secure boot signing", page="SecureBootCustomizationStep",
        imager_keys=("secureBootEnabled",), gate=Gate(OS_CAPABILITY, "secure_boot"), init_formats=BOTH,
        field=Field(NONE), secrecy=SHOWN, devices_field="", rollout_field="",
        explanation="Imager signs the boot files so that the Pi boots only what the owner's key signs.",
        default="off", raspberry_pi_os=NOT_SUPPORTED, nixos=NOT_SUPPORTED,
        status=EXCLUDED, reason=EXCLUSIONS["secure_boot"],
    ),
    Setting(
        name="rpi_connect", label="Raspberry Pi Connect", page="PiConnectCustomizationStep",
        imager_keys=("piConnectEnabled",), gate=Gate(OS_CAPABILITY, "rpi_connect"), init_formats=BOTH,
        field=Field(NONE), secrecy=SHOWN, devices_field="", rollout_field="",
        explanation="Remote access to the Pi through Raspberry Pi's cloud service, with the owner's "
                    "Raspberry Pi ID.",
        default="off", raspberry_pi_os=NOT_SUPPORTED, nixos=NOT_SUPPORTED,
        status=EXCLUDED, reason=EXCLUSIONS["rpi_connect"],
    ),
)
SETTINGS = {setting.name: setting for setting in _SETTINGS}

# ------------------------------------------------------------ capabilities

@dataclass(frozen=True)
class Capability:
    name: str
    # OS: an os_list entry's capabilities; DEVICE: an imager.devices entry's.
    side: str
    status: str
    explanation: str
    reason: str = ""


def _gated(side):
    """{capability: the statuses of the settings and choices it gates} of a side."""
    sides = {OS_CAPABILITY: (OS,), DEVICE_CAPABILITY: (DEVICE,), DEVICE_AND_OS_CAPABILITY: (OS, DEVICE)}
    gated = {}
    for setting in SETTINGS.values():
        gates = [setting.gate] + [choice.gate for choice in setting.field.choices if choice.gate]
        for gate in gates:
            if side in sides.get(gate.rule, ()):
                gated.setdefault(gate.capability, set()).add(setting.status)
    return gated


def _capabilities(side, entries):
    gated = _gated(side)

    def status(name):
        if name in EXCLUSIONS:
            return EXCLUDED
        return SUPPORTED if SUPPORTED in gated.get(name, ()) else UNPORTED

    return {name: Capability(name, side, status(name), explanation, EXCLUSIONS.get(name, ""))
            for name, explanation in entries}


OS_CAPABILITIES = _capabilities(OS, (
    ("passwordless_sudo", "the image honours Imager's passwordless sudo choice"),
    ("user_required", "the image needs a user name and a password to be written"),
    ("i2c", "the image can turn on I2C"),
    ("spi", "the image can turn on SPI"),
    ("onewire", "the image can turn on 1-Wire"),
    ("serial", "the image can turn on the serial port and console"),
    ("usb_otg", "the image can make the USB port a USB gadget"),
    ("secure_boot", "the image supports Imager's secure boot signing"),
    ("rpi_connect", "the image supports Raspberry Pi Connect"),
))
DEVICE_CAPABILITIES = _capabilities(DEVICE, (
    ("i2c", "the board has I2C"),
    ("spi", "the board has SPI"),
    ("onewire", "the board has 1-Wire"),
    ("serial", "the board has a serial port"),
    ("serial_on_console_only",
     "the board can put the serial console on the port without the UART (Imager's \"Console\" mode)"),
    ("usb_otg", "the board's USB port can be a USB gadget"),
))
CAPABILITIES = {OS: OS_CAPABILITIES, DEVICE: DEVICE_CAPABILITIES}


def family_capabilities(init_format):
    """The OS capabilities that pi-forge's images of an init_format declare,
    in the registry's order: each supported capability that gates a
    supported setting pi-forge applies to that init_format. So Imager, and
    the page, offer a setting exactly for the family that honours it."""
    gating = {
        setting.gate.capability for setting in SETTINGS.values()
        if setting.status == SUPPORTED and init_format in setting.init_formats
        and setting.gate.rule in (OS_CAPABILITY, DEVICE_AND_OS_CAPABILITY)
        and not (setting.gate.cc_rpi and init_format != CC_RPI)
    }
    return tuple(name for name, capability in OS_CAPABILITIES.items()
                 if capability.status == SUPPORTED and name in gating)


def supported_device_capabilities():
    """The device capabilities pi-forge supports, in the registry's order:
    what a board's imager.devices entry declares, less what the board
    lacks."""
    return tuple(name for name, capability in DEVICE_CAPABILITIES.items() if capability.status == SUPPORTED)


# Keys Imager reads or writes that are no setting of their own, and why
# pi-forge never gives them.
UNUSED_KEYS = {
    "osReleaseDate": "not a choice: Imager adds the OS entry's release_date, which picks the password hash "
                     "(yescrypt or sha256-crypt)",
    "sshUserPasswordPlain": "a password that Imager hashes while it writes; pi-forge hashes the password at "
                            "once and gives only the hash, as sshUserPassword",
    "sshPublicKey": "Imager's older one-key form, which its wizard removes; pi-forge gives every key in "
                    "sshAuthorizedKeys",
    "wifiSSIDHidden": "an older name of wifiHidden that only Imager's systemd script reads",
    "wifiSsidOctets": "the SSID as raw bytes, for one that is not UTF-8; pi-forge's SSIDs are text, as wifiSSID",
    "wifiSsidOctetsBase64": "the SSID as raw bytes, for one that is not UTF-8; pi-forge's SSIDs are text, as "
                            "wifiSSID",
    "capitalCity": "what Imager's locale page suggests the time zone and Wi-Fi country from; the generator "
                   "doesn't read it",
}

# ---------------------------------------- Imager's keys for pi-forge's port


def imager_customization(settings):
    """Imager's customizationSettings for an imager_cloudinit.Settings: the
    keys and values Imager's wizard pages write for the same choices, which
    its generator then reads.

    The reference test (shared/imager_reference.py) gives them to Imager's
    own generator and compares what it writes with imager_cloudinit's files,
    so a key or a value mapped wrongly fails there. Like the wizard, it
    leaves out what is not set.
    """
    imager = {}

    def text(key, value):
        if value:
            imager[key] = value

    # HostnameCustomizationStep and LocaleCustomizationStep.
    text("hostname", settings.hostname)
    text("timezone", settings.timezone)
    text("keyboard", settings.keyboard)
    text("recommendedWifiCountry", settings.wifi_country)
    # UserCustomizationStep: the password only ever as its hash.
    text("sshUserName", settings.user)
    text("sshUserPassword", settings.password_hash)
    if settings.passwordless_sudo:
        imager["passwordlessSudo"] = True
    # RemoteAccessStep: SSH on, with public keys and/or password login;
    # sshAuthorizedKeys holds one key per line.
    if settings.ssh_enabled:
        imager["sshEnabled"] = True
        imager["sshPasswordAuth"] = settings.ssh_password_authentication
        text("sshAuthorizedKeys", "\n".join(settings.ssh_keys))
    # WifiCustomizationStep: a network is configured exactly when it has an
    # SSID, and it is open, WPA3-only or WPA2/WPA3 ("secure").
    if settings.wifi_ssid:
        imager["wifiConfigured"] = True
        imager["wifiSSID"] = settings.wifi_ssid
        imager["wifiMode"] = "open" if settings.wifi_open else "wpa3" if settings.wifi_wpa3_only else "secure"
        text("wifiPassword", settings.wifi_password)
        if settings.wifi_hidden:
            imager["wifiHidden"] = True
    # IfAndFeaturesCustomizationStep: the interfaces and the USB gadget.
    for setting in SETTINGS.values():
        if setting.gate.cc_rpi and setting.field.kind == BOOLEAN and getattr(settings, setting.port):
            (key,) = setting.imager_keys
            imager[key] = True
    if settings.serial != "disabled":
        imager["enableSerial"] = SERIAL_IMAGER[settings.serial]
    # user_required is a check of the wizard's, with no key.
    return imager


# ------------------------------------------ Imager's password hashing

@dataclass(frozen=True)
class PasswordHashing:
    """How Imager's CustomisationGenerator::cryptPassword hashes a login
    password: what pi-forge's own hashing of a typed password must produce
    (pi-forge#118). The reference test checks it against Imager's hashes."""

    algorithm: str
    # The hash's prefix: the crypt(3) method and, for yescrypt, its
    # parameters.
    prefix: str
    # How many characters of SALT_ALPHABET cryptPassword draws from the
    # system CSPRNG for the salt.
    salt_characters: int


# cryptPassword's salt characters.
SALT_ALPHABET = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
# Imager's bundled yescrypt_crypt, given a bare salt, uses YESCRYPT_DEFAULTS
# with N = 2^14, r = 8 and p = 1, which encode as "jB5". These are not
# libxcrypt's default ("j9T", N = 2^12 and r = 32), so a setting for them
# is written out, not left to crypt_gensalt. The 16 salt characters are the
# salt's raw bytes, which the hash carries encoded as 22 characters.
YESCRYPT = PasswordHashing("yescrypt", "$y$jB5$", 16)
# sha256-crypt with the default 5000 rounds: no rounds= in the hash.
SHA256_CRYPT = PasswordHashing("sha256crypt", "$5$", 10)
# osUsesYescrypt: yescrypt for an OS released on or after this date.
YESCRYPT_SINCE = "2023-01-01"


def password_to_hash(password):
    """What cryptPassword hashes of a typed password: the password without
    CR and LF, which a pasted password can carry and a login never has."""
    return password.replace("\r", "").replace("\n", "")


def password_hashing(release_date):
    """The hashing of a password for an OS list entry's release_date, as
    Imager's osUsesYescrypt picks it: yescrypt for a valid yyyy-mm-dd date
    of 2023-01-01 or later, sha256-crypt for an earlier, empty or invalid
    one."""
    if not isinstance(release_date, str):
        raise TypeError("the release_date must be a string")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", release_date):
        return SHA256_CRYPT
    try:
        date = datetime.date.fromisoformat(release_date)
    except ValueError:
        return SHA256_CRYPT
    return YESCRYPT if date >= datetime.date.fromisoformat(YESCRYPT_SINCE) else SHA256_CRYPT

# --------------------------------------------------------- the one answer

# The states of a setting for an entry. Besides these, EXCLUDED: Imager
# would offer it, and pi-forge doesn't support it, for the reason given.
OFFERED = "offered"
NOT_OFFERED = "not_offered"
# Imager would offer it, and pi-forge doesn't know how yet: an unported
# setting, or an init_format the registry doesn't know.
NOT_SUPPORTED_YET = "not_supported_yet"
# A capability the registry doesn't know.
UNKNOWN = "unknown"


@dataclass(frozen=True)
class SettingOffer:
    setting: Setting
    state: str
    reason: str = ""
    # For a choice setting that is offered: the choices offered.
    choices: tuple = ()


@dataclass(frozen=True)
class CapabilityOffer:
    name: str
    side: str
    # SUPPORTED, EXCLUDED, UNPORTED (known, not supported yet) or UNKNOWN.
    state: str
    reason: str = ""


@dataclass(frozen=True)
class Offer:
    """What pi-forge offers for one manifest entry and device."""

    init_format: str
    settings: tuple
    capabilities: tuple

    def setting(self, name):
        for offer in self.settings:
            if offer.setting.name == name:
                return offer
        raise KeyError(name)

    def _in(self, state):
        return tuple(offer for offer in self.settings if offer.state == state)

    def offered(self):
        return self._in(OFFERED)

    def excluded(self):
        return self._in(EXCLUDED)

    def not_supported_yet(self):
        return self._in(NOT_SUPPORTED_YET)

    def unknown_capabilities(self):
        return tuple(capability for capability in self.capabilities if capability.state == UNKNOWN)

    def unported_capabilities(self):
        return tuple(capability for capability in self.capabilities if capability.state == UNPORTED)


def _normalise(capabilities, what):
    """The capabilities as Imager compares them: trimmed and in lower case
    (ImageWriter::checkSWCapability and checkHWCapability)."""
    if capabilities is None:
        return frozenset()
    if isinstance(capabilities, str) or not all(isinstance(name, str) for name in capabilities):
        raise TypeError(f"the {what} capabilities must be a list of strings")
    return frozenset(name.strip().lower() for name in capabilities)


def imager_offers(gate, init_format, os_capabilities, device_capabilities):
    """(whether Imager offers a setting with this gate, why not)."""
    if init_format in NOT_CUSTOMISED:
        return False, f"Imager customises nothing for an image with init_format {init_format or 'empty'}"
    if gate.cc_rpi and init_format != CC_RPI:
        return False, (f"needs a {CC_RPI} image (Raspberry Pi OS): only its cloud-init applies Imager's "
                       "rpi: section")
    missing = []
    if gate.rule in (DEVICE_CAPABILITY, DEVICE_AND_OS_CAPABILITY) and gate.capability not in device_capabilities:
        missing.append(f"the device doesn't declare the capability {gate.capability}")
    if gate.rule in (OS_CAPABILITY, DEVICE_AND_OS_CAPABILITY) and gate.capability not in os_capabilities:
        missing.append(f"the image doesn't declare the capability {gate.capability}")
    return not missing, "; ".join(missing)


def _setting_offer(setting, init_format, os_capabilities, device_capabilities):
    offered, why_not = imager_offers(setting.gate, init_format, os_capabilities, device_capabilities)
    if not offered:
        return SettingOffer(setting, NOT_OFFERED, why_not)
    if setting.status == EXCLUDED:
        return SettingOffer(setting, EXCLUDED, setting.reason)
    if setting.status == UNPORTED:
        return SettingOffer(setting, NOT_SUPPORTED_YET, f"{setting.label} is not supported by pi-forge yet")
    known = INIT_FORMATS.get(init_format)
    if known is None:
        return SettingOffer(setting, NOT_SUPPORTED_YET, f"init_format {init_format} is not supported yet")
    if known.status == UNUSED:
        return SettingOffer(setting, NOT_OFFERED, f"pi-forge images don't use init_format {init_format}")
    if init_format not in setting.init_formats:
        families = " and ".join(FAMILIES[fmt] for fmt in setting.init_formats)
        return SettingOffer(setting, NOT_OFFERED, f"{setting.label}: {families} images only")
    choices = tuple(
        choice for choice in setting.field.choices
        if choice.gate is None or imager_offers(choice.gate, init_format, os_capabilities, device_capabilities)[0]
    )
    return SettingOffer(setting, OFFERED, choices=choices)


def _capability_offer(side, name):
    known = CAPABILITIES[side].get(name)
    if known is None:
        return CapabilityOffer(name, side, UNKNOWN, "not supported yet")
    if known.status == UNPORTED:
        return CapabilityOffer(name, side, UNPORTED, "not supported by pi-forge yet")
    return CapabilityOffer(name, side, known.status, known.reason)


def offer(init_format, os_capabilities=(), device_capabilities=()):
    """Which settings pi-forge offers for an image and a device, as Imager
    would, and what it makes of each capability they declare.

    init_format is the manifest entry's (None for none given), the OS
    capabilities its capabilities, and the device capabilities those of
    the imager.devices entry of the device.
    """
    if init_format is None:
        init_format = ""
    if not isinstance(init_format, str):
        raise TypeError("the init_format must be a string")
    os_capabilities = _normalise(os_capabilities, "OS")
    device_capabilities = _normalise(device_capabilities, "device")
    return Offer(
        init_format=init_format,
        settings=tuple(_setting_offer(setting, init_format, os_capabilities, device_capabilities)
                       for setting in SETTINGS.values()),
        capabilities=tuple(
            [_capability_offer(OS, name) for name in sorted(os_capabilities)]
            + [_capability_offer(DEVICE, name) for name in sorted(device_capabilities)]
        ),
    )


def offer_for_entry(entry, device=None):
    """offer() for an os_list entry of a manifest and, when given, the
    imager.devices entry of the device."""
    return offer(entry.get("init_format"), entry.get("capabilities"), (device or {}).get("capabilities"))


# ------------------------------------------------- against the snapshot

CHECK_SIDES = {
    "checkSWCapability": (OS,),
    "checkHWCapability": (DEVICE,),
    "checkHWAndSWCapability": (DEVICE, OS),
}


def problems(snapshot):
    """What of an Imager contract snapshot (shared/imager-contract.json) the
    registry does not account for, one line each; empty when it accounts for
    all of it. An item the registry classifies and the snapshot lacks is a
    problem too: the registry is of that Imager."""
    found = []

    def compare(what, in_snapshot, in_registry):
        for name in sorted(set(in_snapshot) - set(in_registry)):
            found.append(f"the {what} {name!r} of Imager is not in the registry")
        for name in sorted(set(in_registry) - set(in_snapshot)):
            found.append(f"the registry has the {what} {name!r}, which Imager doesn't")

    schema = snapshot["schema"]
    compare("init_format", schema["init_formats"], INIT_FORMATS)
    compare("OS capability", schema["os_capabilities"], OS_CAPABILITIES)
    compare("device capability", schema["device_capabilities"], DEVICE_CAPABILITIES)

    setting_keys = {key for setting in SETTINGS.values() for key in setting.imager_keys}
    pages = snapshot["wizard_pages"]
    written = {key for keys in pages.values() for key in keys}
    for key in sorted((set(snapshot["generator_keys"]) | written) - setting_keys - set(UNUSED_KEYS)):
        found.append(f"the settings key {key!r} of Imager is neither a setting's nor unused")
    for key in sorted((setting_keys | set(UNUSED_KEYS)) - set(snapshot["generator_keys"]) - written):
        found.append(f"the registry has the settings key {key!r}, which Imager neither reads nor writes")
    for key in sorted(setting_keys & set(UNUSED_KEYS)):
        found.append(f"the settings key {key!r} is both a setting's and unused")

    for setting in SETTINGS.values():
        if setting.page not in pages:
            found.append(f"{setting.name}: Imager has no wizard page {setting.page}")
        for key in setting.imager_keys:
            writers = sorted(page for page, keys in pages.items() if key in keys)
            if writers and setting.page not in writers:
                found.append(f"{setting.name}: {key} is written by {', '.join(writers)}, not {setting.page}")

    checked = {(c["check"], c["capability"], c["os_capability"]) for c in snapshot["capability_checks"]}
    for check, capability, os_capability in sorted(checked, key=lambda c: (c[0], c[1], c[2] or "")):
        for side in CHECK_SIDES[check]:
            name = os_capability if side == OS and os_capability else capability
            if name not in CAPABILITIES[side]:
                found.append(f"Imager's {check}({capability!r}) checks the {side} capability {name!r}, "
                             "which the registry doesn't classify")

    # Each gate is one that Imager checks.
    expected = {OS_CAPABILITY: "checkSWCapability", DEVICE_AND_OS_CAPABILITY: "checkHWAndSWCapability",
                DEVICE_CAPABILITY: "checkHWCapability"}
    gates = [(setting.name, setting.gate) for setting in SETTINGS.values()]
    gates += [(f"{setting.name} {choice.value}", choice.gate) for setting in SETTINGS.values()
              for choice in setting.field.choices if choice.gate]
    for name, gate in gates:
        if gate.rule != EVERY_FORMAT and (expected[gate.rule], gate.capability, None) not in checked:
            found.append(f"{name}: Imager makes no {expected[gate.rule]}({gate.capability!r})")
    return found
