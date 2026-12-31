#!/usr/bin/env python3
"""Fakes of GitHub's releases and of the Kubernetes API, for the server's
unit tests and for the container test of netinstall.yml.

    fake_services.py ADDRESS PORT CERT KEY [--release TAG] [--configmap NAME]

serves both over HTTPS with CERT and KEY, with the bearer token fake-token,
for the repository NNTin/pi-forge and the namespace pi-forge:

    GET /repos/NNTin/pi-forge/releases            the releases, newest first
    GET /repos/NNTin/pi-forge/releases/tags/TAG   one release
    GET /repos/NNTin/pi-forge/commits/TAG         the commit of a release's tag
    GET /download/TAG/NAME                        a release asset
    GET, PUT /api/v1/namespaces/pi-forge/configmaps/NAME
    GET, PUT /api/v1/namespaces/pi-forge/secrets/NAME   PUT creates or replaces
                                                        it; with a resourceVersion
                                                        that is not the current
                                                        one, 409

--release adds a release with small stand-ins for the four Pi 4 images, its
SHA256SUMS and its two Imager manifests; --configmap adds an empty one.
It is no image of the server: the Dockerfile copies the server's modules
by name.
"""
import argparse
import base64
from dataclasses import dataclass, field
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import ssl
import threading
from urllib.parse import parse_qs, unquote, urlsplit

REPOSITORY = "NNTin/pi-forge"
TOKEN = "fake-token"
NAMESPACE = "pi-forge"
PI4_IMAGES = ("pi-forge-ao", "pi-forge-emeet", "pi-forge-nixos-ao-rpi4", "pi-forge-nixos-emeet-rpi4")


@dataclass
class Release:
    tag: str
    published_at: str
    assets: dict
    id: int = 1
    draft: bool = False
    # images.yml targets nightly at its commit; the v* tags say main, and
    # their commit is that of the tag.
    commit: str = ""

    @property
    def target_commitish(self):
        return self.commit if self.tag == "nightly" else "main"


def extract_of(data):
    """What the stand-in manifest says the decompressed image is."""
    return hashlib.sha256(b"extract:" + data).hexdigest(), 1000 + len(data)


def pi_forge_release(tag, images, published_at="2026-12-29T13:34:59Z", id=1):
    """A release as images.yml publishes it: {asset name: bytes} of the
    images, their SHA256SUMS and the Imager manifest of each family."""
    assets = dict(images)
    for manifest, nixos in (("pi-forge.rpi-imager-manifest", False), ("pi-forge-nixos.rpi-imager-manifest", True)):
        entries = []
        for name, data in images.items():
            if ("-nixos-" in name) != nixos:
                continue
            extract_sha256, extract_size = extract_of(data)
            entries.append({
                "name": name, "url": f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name}",
                "extract_size": extract_size, "extract_sha256": extract_sha256,
                "image_download_size": len(data), "image_download_sha256": hashlib.sha256(data).hexdigest(),
                "init_format": "cloudinit" if nixos else "cloudinit-rpi",
            })
        if entries:
            assets[manifest] = (json.dumps({"imager": {"devices": []}, "os_list": entries}, indent=2) + "\n").encode()
    assets["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in assets.items()).encode()
    return Release(tag=tag, published_at=published_at, assets=assets, id=id, commit=commit_of(tag))


def commit_of(tag):
    """The stand-in commit of a release."""
    return hashlib.sha1(f"commit of {tag}".encode()).hexdigest()


@dataclass
class Fakes:
    """What the fake services hold; tests change it between requests."""

    releases: list = field(default_factory=list)
    configmaps: dict = field(default_factory=dict)
    secrets: dict = field(default_factory=dict)
    base_url: str = ""
    # The API paths asked for, and the assets downloaded, in order.
    api_requests: list = field(default_factory=list)
    downloads: list = field(default_factory=list)
    # Image downloads send half, then wait for this event, when it is set.
    gate: object = None
    # Assets whose download sends other bytes.
    corrupt: set = field(default_factory=set)
    # The next this many Kubernetes requests fail with 500, PUTs with 409.
    kube_failures: int = 0
    conflicts: int = 0
    # The next this many requests of /commits/TAG fail with 503.
    commit_failures: int = 0
    lock: object = field(default_factory=threading.Lock)

    def add_configmap(self, name):
        self.configmaps[name] = {
            "apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": name, "namespace": NAMESPACE, "resourceVersion": "1",
                         "annotations": {"helm.sh/resource-policy": "keep"}},
        }

    def set_secret(self, name, data):
        """Create or replace a Secret with {key: bytes}."""
        self.secrets[name] = {
            "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
            "metadata": {"name": name, "namespace": NAMESPACE, "resourceVersion": "1"},
            "data": {key: base64.b64encode(value).decode() for key, value in data.items()},
        }

    def release_json(self, release):
        return {
            "id": release.id, "tag_name": release.tag, "draft": release.draft, "prerelease": True,
            "target_commitish": release.target_commitish,
            "published_at": release.published_at,
            "assets": [
                {"name": name, "size": len(data), "browser_download_url": f"{self.base_url}/download/{release.tag}/{name}"}
                for name, data in release.assets.items()
            ],
        }


class Handler(BaseHTTPRequestHandler):
    fakes = Fakes()

    def log_message(self, format, *args):  # noqa: A002 - the name of the base class
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path.startswith("/api/"):
            self.kubernetes("GET", url.path)
        elif url.path.startswith(f"/repos/{REPOSITORY}/"):
            self.github(url)
        elif match := re.fullmatch(r"/download/([^/]+)/([^/]+)", url.path):
            self.asset(unquote(match.group(1)), unquote(match.group(2)))
        else:
            self.json(HTTPStatus.NOT_FOUND, {"message": "Not Found"})

    def do_PUT(self):
        self.kubernetes("PUT", urlsplit(self.path).path)

    def json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def github(self, url):
        fakes = self.fakes
        path = url.path[len(f"/repos/{REPOSITORY}"):]
        fakes.api_requests.append(path)
        visible = [release for release in fakes.releases if not release.draft]
        if path == "/releases":
            query = parse_qs(url.query)
            per_page, page = int(query.get("per_page", ["30"])[0]), int(query.get("page", ["1"])[0])
            ordered = sorted(visible, key=lambda release: release.published_at, reverse=True)
            self.json(HTTPStatus.OK, [fakes.release_json(release)
                                      for release in ordered[(page - 1) * per_page:page * per_page]])
        elif match := re.fullmatch(r"/releases/tags/([^/]+)", path):
            for release in visible:
                if release.tag == unquote(match.group(1)):
                    self.json(HTTPStatus.OK, fakes.release_json(release))
                    return
            self.json(HTTPStatus.NOT_FOUND, {"message": "Not Found"})
        elif match := re.fullmatch(r"/commits/([^/]+)", path):
            with fakes.lock:
                failing = fakes.commit_failures > 0
                fakes.commit_failures -= failing
            if failing:
                self.json(HTTPStatus.SERVICE_UNAVAILABLE, {"message": "Service Unavailable"})
                return
            release = next((release for release in fakes.releases if release.tag == unquote(match.group(1))), None)
            if release is None or not release.commit:
                self.json(HTTPStatus.UNPROCESSABLE_ENTITY, {"message": "No commit found for SHA"})
            else:
                self.json(HTTPStatus.OK, {"sha": release.commit})
        else:
            self.json(HTTPStatus.NOT_FOUND, {"message": "Not Found"})

    def asset(self, tag, name):
        fakes = self.fakes
        release = next((release for release in fakes.releases if release.tag == tag), None)
        if release is None or name not in release.assets:
            self.json(HTTPStatus.NOT_FOUND, {"message": "Not Found"})
            return
        fakes.downloads.append(name)
        data = release.assets[name]
        if name in fakes.corrupt:
            data = bytes([data[0] ^ 1]) + data[1:]
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if fakes.gate is not None and name.endswith(".img.xz"):
            self.wfile.write(data[:len(data) // 2])
            self.wfile.flush()
            fakes.gate.wait(30)
            data = data[len(data) // 2:]
        self.wfile.write(data)

    def kubernetes(self, method, path):
        fakes = self.fakes
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.json(HTTPStatus.UNAUTHORIZED, {"kind": "Status", "message": "Unauthorized"})
            return
        match = re.fullmatch(rf"/api/v1/namespaces/{NAMESPACE}/configmaps/([^/]+)", path)
        secret = re.fullmatch(rf"/api/v1/namespaces/{NAMESPACE}/secrets/([^/]+)", path)
        with fakes.lock:
            if fakes.kube_failures:
                fakes.kube_failures -= 1
                self.json(HTTPStatus.INTERNAL_SERVER_ERROR, {"kind": "Status", "message": "etcdserver: timeout"})
                return
            if secret and method == "GET":
                if secret.group(1) in fakes.secrets:
                    self.json(HTTPStatus.OK, fakes.secrets[secret.group(1)])
                else:
                    self.json(HTTPStatus.NOT_FOUND, {"kind": "Status", "message": f"secrets {secret.group(1)!r} not found"})
                return
            if secret:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                current = fakes.secrets.get(secret.group(1))
                version = (body.get("metadata") or {}).get("resourceVersion")
                if current is not None and version is not None and version != current["metadata"]["resourceVersion"]:
                    self.json(HTTPStatus.CONFLICT, {"kind": "Status", "message": "the object has been modified"})
                    return
                # Without a resourceVersion, PUT replaces it whatever it holds.
                previous = int(current["metadata"].get("resourceVersion", "0")) if current else 0
                body.setdefault("metadata", {})["resourceVersion"] = str(previous + 1)
                fakes.secrets[secret.group(1)] = body
                self.json(HTTPStatus.OK, body)
                return
            if not match or match.group(1) not in fakes.configmaps:
                self.json(HTTPStatus.NOT_FOUND, {"kind": "Status", "message": f"configmaps {path!r} not found"})
                return
            name = match.group(1)
            current = fakes.configmaps[name]
            if method == "GET":
                self.json(HTTPStatus.OK, current)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if fakes.conflicts or body["metadata"].get("resourceVersion") != current["metadata"]["resourceVersion"]:
                fakes.conflicts = max(0, fakes.conflicts - 1)
                # Someone else changed it meanwhile.
                current["metadata"]["resourceVersion"] = str(int(current["metadata"]["resourceVersion"]) + 1)
                self.json(HTTPStatus.CONFLICT, {"kind": "Status", "message": "the object has been modified"})
                return
            body["metadata"]["resourceVersion"] = str(int(current["metadata"]["resourceVersion"]) + 1)
            fakes.configmaps[name] = body
            self.json(HTTPStatus.OK, body)


def start(fakes, address="127.0.0.1", port=0, context=None):
    """Serve fakes in a thread; the server, with fakes.base_url set."""
    handler = type("FakeHandler", (Handler,), {"fakes": fakes})
    server = ThreadingHTTPServer((address, port), handler)
    server.daemon_threads = True
    scheme = "http"
    if context is not None:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    fakes.base_url = f"{scheme}://{address}:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def stop(server):
    server.shutdown()
    server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("address")
    parser.add_argument("port", type=int)
    parser.add_argument("cert")
    parser.add_argument("key")
    parser.add_argument("--release", action="append", default=[])
    parser.add_argument("--configmap", action="append", default=[])
    arguments = parser.parse_args()
    fakes = Fakes()
    for number, tag in enumerate(arguments.release, 1):
        images = {f"{name}.img.xz": hashlib.sha256(f"{tag}/{name}".encode()).digest() * 4096 for name in PI4_IMAGES}
        fakes.releases.append(pi_forge_release(tag, images, published_at=f"2026-12-{number:02}T00:00:00Z", id=number))
    for name in arguments.configmap:
        fakes.add_configmap(name)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(arguments.cert, arguments.key)
    server = start(fakes, arguments.address, arguments.port, context)
    print(f"serving {fakes.base_url}", flush=True)
    threading.Event().wait()
    server.shutdown()


if __name__ == "__main__":
    main()
