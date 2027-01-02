#!/usr/bin/env python3
"""Check that the cloud-init of a Raspberry Pi OS image applies Imager's rpi: section.

    cloud-init-check.py [CLOUD_CFG]

verify-image.sh runs it in the image, with chroot, so it is the image's
python3 and cloud-init that answer. CLOUD_CFG is /etc/cloud/cloud.cfg by
default. It reads the system configuration as cloud-init does, the file
with its cloud.cfg.d, and checks what cloud-init needs to run the module
that applies the rpi: section (cc_raspberry_pi, pi-forge#114):

  - a module stage of the configuration names it;
  - the module is in the image's cloud-init;
  - the configured distro is one the module is meant for: cloud-init skips
    a module on any other, unless the configuration lists it among its
    unverified_modules.

It prints the stage and the distro, or every problem, one per line, and
exits with 1. It says nothing of raspi-config or rpi-usb-gadget, which the
module runs: verify-image.sh checks that they are there.
"""
import importlib
import sys

from cloudinit import util
from cloudinit.config.modules import form_module_name

CLOUD_CFG = "/etc/cloud/cloud.cfg"
MODULE = "cc_raspberry_pi"
# The module stages of cloud.cfg, in the order cloud-init runs them.
STAGES = ("cloud_init_modules", "cloud_config_modules", "cloud_final_modules")


def entry_name(entry):
    """The module an entry of a stage names, as cloud-init reads it: a name,
    a list that starts with it, or a mapping with it as name."""
    if isinstance(entry, str):
        name = entry
    elif isinstance(entry, list) and entry and isinstance(entry[0], str):
        name = entry[0]
    elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
        name = entry["name"]
    else:
        return None
    return form_module_name(name.strip())


def stages_with(config, module=MODULE):
    """The stages of the configuration that name the module."""
    return [stage for stage in STAGES if any(entry_name(entry) == module for entry in config.get(stage) or ())]


def problems(config, module):
    """What keeps cloud-init from running the module; empty when nothing does.

    module is the imported module, or None if it is not in the image.
    """
    found = []
    if not stages_with(config):
        found.append(f"no module stage names {MODULE} ({', '.join(STAGES)})")
    if module is None:
        found.append(f"cloud-init in the image has no {MODULE}")
        return found
    distro = (config.get("system_info") or {}).get("distro")
    distros = module.meta.get("distros") or []
    unverified = {form_module_name(name) for name in config.get("unverified_modules") or () if isinstance(name, str)}
    if distros and distro not in distros and MODULE not in unverified:
        found.append(f"{MODULE} runs only on {', '.join(distros)}, and the image's cloud-init distro is {distro!r}")
    return found


def main(argv):
    path = argv[0] if argv else CLOUD_CFG
    config = util.read_conf_with_confd(path)
    try:
        module = importlib.import_module(f"cloudinit.config.{MODULE}")
    except ImportError:
        module = None
    found = problems(config, module)
    if found:
        for problem in found:
            print(f"FAIL: {problem}", file=sys.stderr)
        return 1
    distro = config["system_info"]["distro"]
    print(f"ok: cloud-init runs {MODULE} in {', '.join(stages_with(config))} on distro {distro}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
