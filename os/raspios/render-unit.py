#!/usr/bin/env python3
"""Render a Raspberry Pi OS systemd unit from shared/services.json.

    render-unit.py UNIT OUTPUT

UNIT is a service of shared/services.json, such as ao, emeet-pixyd or
pi-forge-agent, for its .service unit, or SERVICE.path for the path unit of a
service that has one (pi-forge-agent.path). The settings there are the ones
the NixOS modules read too (os/nixos/modules). The template UNIT.service.in or
SERVICE.path.in, beside this script, holds what only Raspberry Pi OS sets;
each @setting@ in it is replaced by that setting of the service:

    text and numbers   as they are
    true and false     on and off
    lists              joined with spaces; `path` with colons, as in $PATH

The image workflow renders the units when it prepares the pi-gen stages.
"""
import json
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
SERVICES = HERE.parent.parent / "shared/services.json"
PLACEHOLDER = re.compile(r"@([a-z_]+)@")
LIST_SEPARATORS = {"path": ":"}


class RenderError(Exception):
    pass


def unit_value(name, value):
    """A setting as systemd reads it in a unit file."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (str, int)):
        return str(value)
    if isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        return LIST_SEPARATORS.get(name, " ").join(value)
    raise RenderError(f"cannot write the setting {name} to a unit: {value!r}")


def render(template, settings):
    """The template with every @setting@ replaced; fails for an unknown one."""

    def setting(match):
        name = match[1]
        if name not in settings:
            raise RenderError(f"the template uses @{name}@, which is not a setting of the service")
        return unit_value(name, settings[name])

    return PLACEHOLDER.sub(setting, template)


def render_service(unit):
    """The unit SERVICE (its .service) or SERVICE.path, rendered."""
    services = json.loads(SERVICES.read_text(encoding="utf-8"))
    service, kind = (unit[: -len(".path")], "path") if unit.endswith(".path") else (unit, "service")
    template = HERE / f"{service}.{kind}.in"
    if service not in services:
        raise RenderError(f"no service {service!r}; the services are: {', '.join(services)}")
    if not template.is_file():
        raise RenderError(f"the service {service!r} has no {kind} unit")
    return render(template.read_text(encoding="utf-8"), services[service])


def main(argv):
    if len(argv) != 2:
        print(f"usage: {Path(__file__).name} UNIT OUTPUT", file=sys.stderr)
        return 2
    unit, output = argv
    try:
        text = render_service(unit)
    except RenderError as error:
        print(f"render-unit: {error}", file=sys.stderr)
        return 1
    Path(output).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
