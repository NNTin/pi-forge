#!/usr/bin/env python3
"""Apply the Raspberry Pi Imager settings that cloud-init cannot apply on NixOS.

cloud-init's NixOS distro ignores `timezone:` (its set_timezone does nothing)
and has no keyboard support, and cloud-init cannot edit NixOS's read-only
sshd_config for `ssh_pwauth:`. Imager's runcmd, which turns SSH on on
Raspberry Pi OS, names Raspberry Pi OS's ssh.service and is not run. This reads
the cloud-config that cloud-init recorded for the instance
(/var/lib/cloud/instance/cloud-config.txt) and applies those settings:

  - SSH, on every boot: on when the user-data turns it on (ssh_enabled()),
    otherwise off, when sshd does not start. It writes the flag file that
    sshd's ConditionPathExists= needs, and an sshd_config drop-in with
    PasswordAuthentication yes for `ssh_pwauth: true`, else no.
  - The time zone and the keyboard, once per cloud-init instance, as
    cloud-init's own timezone and keyboard modules would: the time zone with
    timedatectl, the keyboard in /etc/vconsole.conf, which systemd-vconsole-
    setup reads on every boot. Both files are mutable on these images, so a
    later change on the device is kept.

It runs after cloud-init's init stage, which records the cloud-config and
creates the user, and before sshd. It never logs a password or a key.
"""

import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

import yaml

# Imager's runcmd `[ systemctl, enable, --now, ssh ]`, as a list or a string.
# The unit may be named as NixOS or Raspberry Pi OS name it.
SSH_UNITS = ("ssh", "ssh.service", "sshd", "sshd.service")
# cloud-init's util.is_true, which its set_passwords module uses for ssh_pwauth.
TRUE_STRINGS = ("true", "1", "on", "yes")
# What Imager writes, and cloud-init's keyboard module assumes.
DEFAULT_MODEL = "pc105"
# A tz database name such as Europe/Berlin or Etc/GMT+1.
# It starts with a letter, so it is never taken for an option.
_TIMEZONE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*")
# The keys of /etc/vconsole.conf this sets; others (FONT=, ...) are kept.
KEYBOARD_KEYS = ("KEYMAP", "XKBLAYOUT", "XKBMODEL", "XKBVARIANT", "XKBOPTIONS")
FLAG = "ssh-enabled"
DROP_IN = "sshd_config.d/pi-forge-imager.conf"


def load_cloud_config(path):
    """The instance's cloud-config as a dict: empty without one. Raises
    UnicodeDecodeError for a file that is not UTF-8, which cloud-init writes,
    and yaml.YAMLError for one that is not YAML."""
    path = Path(path)
    if not path.is_file():
        return {}
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    return config if isinstance(config, dict) else {}


def is_true(value):
    return value is True or (isinstance(value, str) and value.strip().lower() in TRUE_STRINGS)


def _words(command):
    if isinstance(command, (list, tuple)):
        return [str(word) for word in command]
    if isinstance(command, str):
        try:
            return shlex.split(command)
        except ValueError:
            return []
    return []


def runcmd_enables_ssh(config):
    """Whether the runcmd holds Imager's `systemctl enable --now ssh`."""
    runcmd = config.get("runcmd")
    if not isinstance(runcmd, list):
        return False
    for command in runcmd:
        words = _words(command)
        if len(words) == 4 and words[:3] == ["systemctl", "enable", "--now"] and words[3] in SSH_UNITS:
            return True
    return False


def _has_keys(entry):
    keys = entry.get("ssh_authorized_keys") if isinstance(entry, dict) else None
    if isinstance(keys, str):
        return bool(keys.strip())
    return isinstance(keys, list) and any(isinstance(key, str) and key.strip() for key in keys)


def has_authorized_keys(config):
    """Whether the user-data gives any user an SSH public key: at the top level
    (the default user), under `user:` or under one of `users:`."""
    users = config.get("users")
    entries = [config, config.get("user")] + (users if isinstance(users, list) else [])
    return any(_has_keys(entry) for entry in entries)


def ssh_enabled(config):
    """SSH is on when the runcmd enables it, as Imager writes it for SSH on, or
    when the user-data gives a user SSH public keys; otherwise it is off."""
    return runcmd_enables_ssh(config) or has_authorized_keys(config)


def password_login(config):
    """sshd accepts passwords only with SSH on and `ssh_pwauth: true`."""
    return ssh_enabled(config) and is_true(config.get("ssh_pwauth"))


def sshd_drop_in(config):
    return f"PasswordAuthentication {'yes' if password_login(config) else 'no'}\n"


def timezone(config):
    """The `timezone:` value, or None. Refuses one that is no tz name."""
    value = config.get("timezone")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or not _TIMEZONE.fullmatch(value):
        raise ValueError("timezone is not a tz database name")
    return value


def keyboard(config):
    """(layout, model, variant, options) of `keyboard:`, or None."""
    value = config.get("keyboard")
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("layout"), str) or not value["layout"]:
        raise ValueError("keyboard needs a layout")
    fields = [value.get("layout"), value.get("model") or DEFAULT_MODEL, value.get("variant") or "",
              value.get("options") or ""]
    if not all(isinstance(field, str) and re.fullmatch(r"[A-Za-z0-9_,:()+-]*", field) for field in fields):
        raise ValueError("keyboard settings must be XKB names")
    return tuple(fields)


def keymaps(directory):
    """The names of the console keymaps in kbd's keymap directory."""
    names = set()
    for _, _, files in os.walk(directory, followlinks=True):
        for name in files:
            for suffix in (".map.gz", ".map"):
                if name.endswith(suffix):
                    names.add(name[: -len(suffix)])
    return names


def console_keymap(layout, variant, model_map, available):
    """The console keymap for an XKB layout and variant, as systemd-localed
    converts one: the first line of systemd's kbd-model-map (console keymap,
    X layout, model, variant, options) with this layout and variant whose
    keymap kbd has, else a keymap named as the layout. None without one."""
    for line in model_map.splitlines():
        columns = line.split()
        if len(columns) < 4 or columns[0].startswith("#"):
            continue
        keymap, x_layout, _, x_variant = columns[:4]
        if x_layout == layout and x_variant == (variant or "-") and keymap in available:
            return keymap
    if not variant and layout in available:
        return layout
    return None


def vconsole_text(existing, keymap, layout, model, variant, options):
    """/etc/vconsole.conf with the keyboard set, and its other lines kept.
    Without a console keymap, the one there is kept."""
    kept = []
    old_keymap = None
    for line in existing.splitlines():
        key = line.split("=", 1)[0].strip()
        if key == "KEYMAP":
            old_keymap = line
        if key not in KEYBOARD_KEYS:
            kept.append(line)
    lines = kept
    if keymap:
        lines.append(f"KEYMAP={keymap}")
    elif old_keymap:
        lines.append(old_keymap)
    lines += [f"XKBLAYOUT={layout}", f"XKBMODEL={model}"]
    if variant:
        lines.append(f"XKBVARIANT={variant}")
    if options:
        lines.append(f"XKBOPTIONS={options}")
    return "\n".join(lines) + "\n"


def write_file(path, text, mode):
    """Replace a file atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w") as file:
            file.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def apply_ssh(config, runtime):
    """Write the SSH flag and sshd drop-in; return (on, password login)."""
    runtime = Path(runtime)
    write_file(runtime / DROP_IN, sshd_drop_in(config), 0o644)
    flag = runtime / FLAG
    on = ssh_enabled(config)
    if on:
        write_file(flag, "", 0o644)
    elif flag.exists():
        flag.unlink()
    return on, password_login(config)


def apply_timezone(config, timedatectl):
    zone = timezone(config)
    if zone is None:
        return None
    subprocess.run([timedatectl, "set-timezone", zone], check=True)
    return zone


def apply_keyboard(config, vconsole, model_map_path, keymap_dir, systemctl):
    settings = keyboard(config)
    if settings is None:
        return None
    layout, model, variant, options = settings
    keymap = console_keymap(layout, variant, Path(model_map_path).read_text(), keymaps(keymap_dir))
    vconsole = Path(vconsole)
    existing = vconsole.read_text() if vconsole.is_file() else ""
    write_file(vconsole, vconsole_text(existing, keymap, layout, model, variant, options), 0o644)
    # As systemd-localed does: load the new keymap now.
    subprocess.run([systemctl, "restart", "systemd-vconsole-setup.service"], check=True)
    return layout, keymap


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud-config", default="/var/lib/cloud/instance/cloud-config.txt")
    parser.add_argument("--instance-id", default="/var/lib/cloud/data/instance-id")
    parser.add_argument("--state", default="/var/lib/pi-forge/imager-instance")
    parser.add_argument("--runtime", default="/run/pi-forge-imager")
    parser.add_argument("--vconsole", default="/etc/vconsole.conf")
    parser.add_argument("--kbd-model-map", required=True)
    parser.add_argument("--keymaps", default="/etc/kbd/keymaps")
    parser.add_argument("--timedatectl", default="timedatectl")
    parser.add_argument("--systemctl", default="systemctl")
    args = parser.parse_args()

    try:
        config = load_cloud_config(args.cloud_config)
    except (UnicodeDecodeError, yaml.YAMLError) as error:
        # The error's text could quote the file: name only what went wrong.
        reason = "is not UTF-8" if isinstance(error, UnicodeDecodeError) else "is not valid YAML"
        print(f"cloud-init's cloud-config {reason} and could not be read; SSH stays off", file=sys.stderr)
        config = {}
    on, password = apply_ssh(config, args.runtime)
    if on:
        print(f"SSH on, password login {'on' if password else 'off'}; root login stays off")
    else:
        print("SSH off: the user-data neither enables ssh in its runcmd nor gives SSH keys")

    instance_file = Path(args.instance_id)
    instance = instance_file.read_text().strip() if instance_file.is_file() else ""
    state = Path(args.state)
    if not config or not instance or (state.is_file() and state.read_text().strip() == instance):
        return 0
    failures = (ValueError, OSError, subprocess.CalledProcessError)
    failed = False
    try:
        zone = apply_timezone(config, args.timedatectl)
        print(f"time zone set: {zone}" if zone else "no time zone in the user-data; the image's is kept")
    except failures as error:
        print(f"the time zone could not be applied: {error}", file=sys.stderr)
        failed = True
    try:
        keys = apply_keyboard(config, args.vconsole, args.kbd_model_map, args.keymaps, args.systemctl)
        if keys is None:
            print("no keyboard in the user-data; the image's is kept")
        elif keys[1] is None:
            print(f"keyboard layout {keys[0]} set; no console keymap matches it, so the console keeps its own")
        else:
            print(f"keyboard layout {keys[0]} set, console keymap {keys[1]}")
    except failures as error:
        print(f"the keyboard could not be applied: {error}", file=sys.stderr)
        failed = True
    # Once per instance, as cloud-init runs its timezone and keyboard modules:
    # a failure is logged, and later changes on the device are kept.
    write_file(state, instance + "\n", 0o644)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
