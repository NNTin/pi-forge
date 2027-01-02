"""The release images a channel stands for, from the GitHub releases.

A channel is a v* tag, nightly or latest: the newest published v* release,
chosen as site/build.py chooses the release of the website (the latest
published_at). The pi-forge releases are prereleases, so GitHub's own
"latest release" does not apply.

From a release the server needs, for each Pi 4 image, the URL and size of
its .img.xz asset, its SHA-256 from the release's SHA256SUMS, and the
extract_sha256 and extract_size of the Imager manifest that describes it.
The manifests are checked against SHA256SUMS too. A channel's release is
kept for TTL seconds, so that installs don't spend the API's rate limit.

Each image also carries what the server checks a device's settings
against before it arms a rollout or hands out an install (pi-forge#116):
its manifest entry's init_format, OS capabilities and release_date, and the
device capabilities of the Raspberry Pi 4's entry in the manifest's
imager.devices. A manifest without them, as of the releases before
pi-forge#114, gives no capabilities and no date. Capabilities that are not a
list of names, or a date that is not a text, make the image one that cannot
be installed: it can't be checked. A capability the registry
(imager_settings) doesn't know is kept, offers nothing, and is logged once
per release as capability-unknown.

The commit of a release, for the install record, is its target_commitish
when that is a commit, as images.yml sets it for nightly, and otherwise the
commit its tag points to. When GitHub can't tell, the commit is unknown
(empty): it never stops an install. A lookup that failed is not kept with
the release: a request of the channel tries it again, at most every
COMMIT_RETRY seconds, and without holding up the other requests.
"""
from dataclasses import dataclass, replace
import hashlib
import json
import re
import threading
import time
import urllib.error
from urllib.parse import quote, urlsplit
import urllib.request

import imager_settings

SUMS = "SHA256SUMS"
MANIFESTS = ("pi-forge.rpi-imager-manifest", "pi-forge-nixos.rpi-imager-manifest")
IMAGE_SUFFIX = ".img.xz"
# SHA256SUMS and the manifests are a few KiB.
MAX_SMALL_ASSET = 1 << 20
_SUMS_LINE = re.compile(r"([0-9a-f]{64}) [ *]([^/\s]+)")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
PER_PAGE = 100
MAX_PAGES = 10
# The tag of the Raspberry Pi 4 in a manifest's imager.devices, as
# shared/create-imager-manifest.py writes it (BOARDS).
PI4_TAG = "pi4-64bit"


class ReleaseError(Exception):
    """No image for the channel. transient: trying again later may help."""

    def __init__(self, message, transient=False):
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class ReleaseImage:
    """One image of a release, as the server downloads and hands it out."""

    tag: str
    # The commit of the release, or empty when unknown.
    commit: str
    name: str
    url: str
    size: int
    # Of the .img.xz, from SHA256SUMS.
    sha256: str
    # Of the decompressed image, from the Imager manifest.
    extract_sha256: str
    extract_size: int
    init_format: str
    # From the manifest entry: its OS capabilities and release_date, and the
    # device capabilities of the Pi 4's imager.devices entry; empty when the
    # manifest has none, as before pi-forge#114.
    os_capabilities: tuple = ()
    device_capabilities: tuple = ()
    release_date: str = ""


@dataclass(frozen=True)
class Release:
    tag: str
    commit: str
    images: dict
    # Why an image of the release cannot be installed, by asset name.
    problems: dict


class GitHub:
    """GitHub's REST API, without credentials: the release assets are public."""

    def __init__(self, api="https://api.github.com", repository="NNTin/pi-forge", timeout=30):
        self.api, self.repository, self.timeout = api.rstrip("/"), repository, timeout

    def _open(self, url, accept):
        request = urllib.request.Request(url, headers={
            "Accept": accept, "User-Agent": "pi-forge-netinstall", "X-GitHub-Api-Version": "2022-11-28",
        })
        return urllib.request.urlopen(request, timeout=self.timeout)

    def api_json(self, path, missing=(404,)):
        """The JSON of an API path; None for an HTTP status of missing."""
        url = f"{self.api}/repos/{self.repository}{path}"
        try:
            with self._open(url, "application/vnd.github+json") as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            if error.code in missing:
                return None
            raise ReleaseError(f"GitHub answered {path} with HTTP {error.code}", transient=True) from None
        except (urllib.error.URLError, OSError) as error:
            raise ReleaseError(f"cannot reach GitHub: {getattr(error, 'reason', error)}", transient=True) from None
        except ValueError:
            raise ReleaseError(f"GitHub's answer to {path} is not JSON", transient=True) from None

    def fetch(self, url, limit=MAX_SMALL_ASSET):
        """A small release asset, whole."""
        try:
            with self._open(url, "application/octet-stream") as response:
                data = response.read(limit + 1)
        except (urllib.error.URLError, OSError) as error:
            raise ReleaseError(f"cannot download {_name(url)}: {getattr(error, 'reason', error)}",
                               transient=True) from None
        if len(data) > limit:
            raise ReleaseError(f"{_name(url)} is larger than {limit} bytes")
        return data

    def open(self, url):
        """A release asset as a stream, for the image cache."""
        return self._open(url, "application/octet-stream")


def _name(url):
    return urlsplit(url).path.rsplit("/", 1)[-1]


def select_latest(releases):
    """The newest published v* release of a list from the API, or None."""
    candidates = [
        release for release in releases
        if not release.get("draft") and release.get("published_at") and str(release.get("tag_name", "")).startswith("v")
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda release: (release["published_at"], release["id"]))


def list_releases(github):
    """Every release of the repository as the API lists them, newest first,
    up to MAX_PAGES pages; ReleaseError when GitHub can't tell."""
    releases = []
    for page in range(1, MAX_PAGES + 1):
        items = github.api_json(f"/releases?per_page={PER_PAGE}&page={page}") or []
        if not isinstance(items, list):
            raise ReleaseError("GitHub's list of releases is not a list", transient=True)
        releases += [item for item in items if isinstance(item, dict)]
        if len(items) < PER_PAGE:
            break
    return releases


def parse_sums(text):
    """{asset name: SHA-256} of a SHA256SUMS."""
    sums = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = _SUMS_LINE.fullmatch(line.strip())
        if not match:
            raise ReleaseError(f"{SUMS} has a line that is not a SHA-256 and a file name")
        sums[match.group(2)] = match.group(1)
    return sums


COMMIT_RETRY = 60


@dataclass(frozen=True)
class _Cached:
    expires: float
    release: Release
    # When to look up the commit again, after a lookup failed; else None.
    retry_at: float = None


class Releases:
    """Resolves channels to releases, and keeps each for ttl seconds."""

    def __init__(self, github, ttl=300, clock=time.monotonic, log=None):
        self.github, self.ttl, self.clock = github, ttl, clock
        self.log = log or (lambda event, **fields: None)
        self.cached = {}
        # (tag, side, capability) of the unknown capabilities logged.
        self.unknown_logged = set()
        self.lock = threading.Lock()

    def image(self, channel, name, init_format):
        """The ReleaseImage of the asset name in the channel's release."""
        release = self.release(channel)
        image = release.images.get(name)
        if image is None:
            raise ReleaseError(release.problems.get(name) or f"release {release.tag} has no {name}")
        if image.init_format != init_format:
            raise ReleaseError(f"the manifest of release {release.tag} gives {name} the init_format "
                               f"{image.init_format}, not {init_format}")
        return image

    def release(self, channel):
        with self.lock:
            now = self.clock()
            cached = self.cached.get(channel)
            if not cached or cached.expires <= now:
                release, commit_failed = self._resolve(channel)
                self.cached[channel] = _Cached(now + self.ttl, release, now + COMMIT_RETRY if commit_failed else None)
                return release
            if cached.retry_at is None or now < cached.retry_at:
                return cached.release
            # This request tries the commit again; the others meanwhile get
            # the release without it, rather than wait for GitHub.
            self.cached[channel] = replace(cached, retry_at=now + COMMIT_RETRY)
            release = cached.release
        commit = self._tag_commit(release.tag)
        if commit is None:
            return release
        found = replace(release, commit=commit, images={
            name: replace(image, commit=commit) for name, image in release.images.items()})
        with self.lock:
            current = self.cached.get(channel)
            if current is not None and current.release is release:
                self.cached[channel] = replace(current, release=found, retry_at=None)
        return found

    def _resolve(self, channel):
        if channel == "latest":
            data = self._latest()
            if data is None:
                raise ReleaseError("there is no published v* release for the channel latest")
        else:
            data = self.github.api_json(f"/releases/tags/{quote(channel, safe='')}")
            if data is None or data.get("draft"):
                raise ReleaseError(f"there is no release {channel}")
        return self._read(data)

    def _latest(self):
        return select_latest(list_releases(self.github))

    def _read(self, data):
        """The Release, and whether looking up its commit failed."""
        tag = data.get("tag_name", "")
        assets = {asset["name"]: asset for asset in data.get("assets", []) if "name" in asset}
        if SUMS not in assets:
            raise ReleaseError(f"release {tag} has no {SUMS}")
        sums = parse_sums(self.github.fetch(assets[SUMS]["browser_download_url"]).decode("utf-8", "replace"))
        entries = {}
        for manifest in MANIFESTS:
            if manifest not in assets:
                continue
            manifest_data = self.github.fetch(assets[manifest]["browser_download_url"])
            if sums.get(manifest) != hashlib.sha256(manifest_data).hexdigest():
                raise ReleaseError(f"{manifest} of release {tag} does not match its {SUMS}")
            try:
                parsed = json.loads(manifest_data)
                os_list = parsed["os_list"]
                # None, as a manifest without imager.devices has: no devices.
                devices = (parsed.get("imager") or {}).get("devices")
                for entry in os_list:
                    entries[_name(entry["url"])] = (entry, devices)
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ReleaseError(f"{manifest} of release {tag} is not an Imager manifest") from None

        commit = self._commit(data)
        commit_failed = commit is None
        commit = commit or ""
        images, problems = {}, {}
        for name, asset in assets.items():
            if not name.endswith(IMAGE_SUFFIX):
                continue
            try:
                images[name] = self._image(tag, commit, name, asset, sums, *entries.get(name, (None, None)))
            except ReleaseError as error:
                problems[name] = str(error)
        self._log_unknown(tag, images.values())
        return Release(tag=tag, commit=commit, images=images, problems=problems), commit_failed

    def _commit(self, data):
        """The release's commit; empty when GitHub doesn't tell, None when asking it failed."""
        target = str(data.get("target_commitish") or "")
        if _COMMIT.fullmatch(target):
            return target
        return self._tag_commit(data.get("tag_name", ""))

    def _tag_commit(self, tag):
        """The commit of the tag; empty when GitHub doesn't tell, None when asking it failed."""
        try:
            # 422: GitHub knows no commit of the tag.
            commit = self.github.api_json(f"/commits/{quote(tag, safe='')}", missing=(404, 422)) or {}
        except ReleaseError:
            return None
        sha = commit.get("sha") if isinstance(commit, dict) else None
        return sha if isinstance(sha, str) and _COMMIT.fullmatch(sha) else ""

    def _log_unknown(self, tag, images):
        """Log each capability of the release's images that the registry
        doesn't know, once per release."""
        for image in images:
            offer = imager_settings.offer(image.init_format, image.os_capabilities, image.device_capabilities)
            for capability in offer.unknown_capabilities():
                key = (tag, capability.side, capability.name)
                if key not in self.unknown_logged:
                    self.unknown_logged.add(key)
                    self.log("capability-unknown", release=tag, side=capability.side, capability=capability.name)

    @staticmethod
    def _image(tag, commit, name, asset, sums, entry, devices):
        if name not in sums:
            raise ReleaseError(f"{SUMS} of release {tag} does not list {name}")
        if entry is None:
            raise ReleaseError(f"no Imager manifest of release {tag} describes {name}")
        extract_sha256, extract_size = entry.get("extract_sha256"), entry.get("extract_size")
        if not isinstance(extract_sha256, str) or not _SHA256.fullmatch(extract_sha256):
            raise ReleaseError(f"the manifest of release {tag} has no extract_sha256 for {name}")
        if isinstance(extract_size, bool) or not isinstance(extract_size, int) or extract_size <= 0:
            raise ReleaseError(f"the manifest of release {tag} has no extract_size for {name}")
        size = asset.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ReleaseError(f"GitHub gives no size for {name} of release {tag}")
        # The manifest describes the same file as SHA256SUMS and GitHub.
        if entry.get("image_download_sha256", sums[name]) != sums[name]:
            raise ReleaseError(f"the manifest and {SUMS} of release {tag} disagree on {name}")
        if entry.get("image_download_size", size) != size:
            raise ReleaseError(f"the manifest and GitHub disagree on the size of {name} of release {tag}")
        init_format = entry.get("init_format", "")
        if not isinstance(init_format, str):
            raise ReleaseError(f"the manifest of release {tag} gives {name} an init_format that is not a text")
        release_date = entry.get("release_date", "")
        if not isinstance(release_date, str):
            raise ReleaseError(f"the manifest of release {tag} gives {name} a release_date that is not a text")
        return ReleaseImage(
            tag=tag, commit=commit, name=name, url=asset["browser_download_url"], size=size, sha256=sums[name],
            extract_sha256=extract_sha256, extract_size=extract_size, init_format=init_format,
            os_capabilities=_capabilities(entry.get("capabilities"), f"the manifest of release {tag} gives {name}"),
            device_capabilities=_pi4_capabilities(tag, devices), release_date=release_date,
        )


def _capabilities(value, where):
    """The capabilities of a manifest's entry: () when it has none."""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ReleaseError(f"{where} capabilities that are not a list of names")
    return tuple(value)


def _pi4_capabilities(tag, devices):
    """The device capabilities of the Raspberry Pi 4's imager.devices entry:
    () when the manifest has no such entry, or it has none."""
    where = f"the manifest of release {tag} gives the Raspberry Pi 4"
    if devices is None:
        return ()
    if not isinstance(devices, list):
        raise ReleaseError(f"the manifest of release {tag} has imager.devices that are not a list")
    found = [device for device in devices
             if isinstance(device, dict) and isinstance(device.get("tags"), list) and PI4_TAG in device["tags"]]
    if len(found) > 1:
        raise ReleaseError(f"the manifest of release {tag} has more than one imager.devices entry for {PI4_TAG}")
    return _capabilities(found[0].get("capabilities"), where) if found else ()
