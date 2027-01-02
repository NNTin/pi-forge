#!/usr/bin/env python3
"""The pi-forge control page (pi-forge#88).

    pi_forge_control.py serve     run the page's HTTP service
    pi_forge_control.py health    exit 0 when the running page answers

It runs in a pod of its own behind Traefik and Authentik
(NNTin/lair.nntin.xyz#37), with a ClusterIP Service only. It shows every Pi
from the netinstall chart's ConfigMaps and starts rollouts by writing the
rollouts Secret; it never reads the device Secret and never talks to a Pi
(control_state, control_web). Its rollout form offers the settings of the
image's Imager manifest entry, in the release the channel resolves to
(rollout_form).

Settings come from the environment (the Helm chart sets them):

    PI_FORGE_PUBLIC_HOST     the page's host name, such as pi-forge.example.org:
                             a POST needs the Origin https://<host> (required)
    PI_FORGE_GROUP           the Authentik group the page requires, besides
                             authentik Admins (required)
    PI_FORGE_PORT            the TCP port of the page (8080)
    PI_FORGE_DEVICES_VIEW, PI_FORGE_INSTALL_RECORD, PI_FORGE_AGENTS,
    PI_FORGE_APPROVALS       the names of the ConfigMaps (required)
    PI_FORGE_ROLLOUTS        the name of the rollouts Secret (required)
    PI_FORGE_GITHUB_API      https://api.github.com
    PI_FORGE_REPOSITORY      the repository of the releases: NNTin/pi-forge
"""
from dataclasses import dataclass
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.request

from control_state import Control, Names, ReleaseList
from control_web import App, Server
from kube_api import Kubernetes
from releases import GitHub, Releases

OBJECT_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
HOST = re.compile(r"(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*")
REPOSITORY = re.compile(r"[\w.-]+/[\w.-]+")
NAMES = {"devices_view": "PI_FORGE_DEVICES_VIEW", "install_record": "PI_FORGE_INSTALL_RECORD",
         "agents": "PI_FORGE_AGENTS", "approvals": "PI_FORGE_APPROVALS", "rollouts": "PI_FORGE_ROLLOUTS"}
DEFAULT_PORT = "8080"
# How long the page keeps GitHub's list of releases and each release read.
RELEASES_TTL = 300


def log(event, **fields):
    """One JSON line on stdout: what the pod's log shows."""
    print(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event, **fields}), flush=True)


@dataclass(frozen=True)
class Settings:
    public_host: str
    group: str
    port: int
    names: Names
    github_api: str
    repository: str

    @classmethod
    def from_env(cls, env):
        host = env.get("PI_FORGE_PUBLIC_HOST", "")
        if not HOST.fullmatch(host):
            raise ValueError(f"PI_FORGE_PUBLIC_HOST must be the page's host name, such as pi-forge.example.org, "
                             f"not {host!r}")
        group = env.get("PI_FORGE_GROUP", "").strip()
        if not group or "|" in group:
            raise ValueError("PI_FORGE_GROUP must name the Authentik group the page requires")
        port = env.get("PI_FORGE_PORT", DEFAULT_PORT)
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError(f"PI_FORGE_PORT must be a TCP port, not {port!r}")
        names = {}
        for field, variable in NAMES.items():
            name = env.get(variable, "")
            if not OBJECT_NAME.fullmatch(name):
                raise ValueError(f"{variable} must name an object of the netinstall chart, not {name!r}")
            names[field] = name
        repository = env.get("PI_FORGE_REPOSITORY", "NNTin/pi-forge")
        if not REPOSITORY.fullmatch(repository):
            raise ValueError(f"PI_FORGE_REPOSITORY must be OWNER/NAME, not {repository!r}")
        return cls(host, group, int(port), Names(**names), env.get("PI_FORGE_GITHUB_API", "https://api.github.com"),
                   repository)


def serve(env=os.environ):
    settings = Settings.from_env(env)
    kube = Kubernetes.in_cluster(env)
    log("start", public_host=settings.public_host, group=settings.group, port=settings.port,
        repository=settings.repository, **{field: getattr(settings.names, field) for field in NAMES})
    github = GitHub(settings.github_api, settings.repository)
    # The channels to choose from, and the manifest entry of each image in
    # a channel's release, both kept for 5 minutes (pi-forge#117).
    releases = ReleaseList(github, ttl=RELEASES_TTL, log=log)
    images = Releases(github, ttl=RELEASES_TTL, log=log)
    app = App(Control(kube, settings.names, releases, log, images), settings.public_host, settings.group, log)
    # In the pod's own network: the Service and Traefik reach it there.
    httpd = Server(("0.0.0.0", settings.port), app)
    stopping = threading.Event()

    def stop(signum, _frame):
        log("stop", signal=signal.Signals(signum).name)
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log("listening", port=settings.port)
    stopping.wait()
    httpd.shutdown()
    return 0


def health(env=os.environ):
    """Exit status 0 when /healthz of the running page answers 200."""
    port = env.get("PI_FORGE_PORT", DEFAULT_PORT)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/healthz", timeout=3) as response:
            return 0 if response.status == 200 else 1
    except (OSError, ValueError) as error:
        print(f"unhealthy: {error}", file=sys.stderr)
        return 1


def main(argv):
    commands = {"serve": serve, "health": health}
    if len(argv) != 2 or argv[1] not in commands:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    try:
        return commands[argv[1]]()
    except (ValueError, RuntimeError) as error:
        print(f"pi-forge-control: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
