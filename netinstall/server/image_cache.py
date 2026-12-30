"""The image cache: release images, downloaded once and checked.

The cache is an emptyDir. The first request for an image starts its
download from the GitHub release; later requests for it, while it runs or
after, share that one download. A download is checked against the size and
SHA-256 of SHA256SUMS while it arrives, and becomes the cached file only
when both match.

Readers don't wait for the end: the installer's HTTP client gives up after a
minute without data, and an image takes longer than that to download. They
get the bytes as they arrive, except the last one, which comes only once the
whole file matched. A download that fails or doesn't match ends every
reader's transfer short, so the installer never gets a complete image that
was not checked (it also checks extract_sha256 of what it wrote).

keep(wanted) drops the images that are no longer wanted, once nobody reads
them. The cache never takes more than its limit, the emptyDir's sizeLimit:
past that the kubelet would evict the pod.
"""
from dataclasses import dataclass, field
import hashlib
from http import HTTPStatus
import os
import re
import shutil
import threading

CHUNK = 1 << 20
DOWNLOADING, READY, FAILED = "downloading", "ready", "failed"
_QUANTITY = re.compile(r"([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|Pi|Ei|k|M|G|T|P|E)?")
_UNITS = {
    None: 1, "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "E": 10**18,
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60,
}


def parse_quantity(text):
    """The bytes of a Kubernetes quantity such as 10Gi."""
    match = _QUANTITY.fullmatch(text.strip())
    if not match:
        raise ValueError(f"not a Kubernetes quantity: {text!r}")
    return int(float(match.group(1)) * _UNITS[match.group(2)])


class CacheError(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status, self.text = status, text


@dataclass
class _Entry:
    image: object
    path: object
    state: str = DOWNLOADING
    written: int = 0
    readers: int = 0
    error: str = ""
    condition: threading.Condition = field(default_factory=threading.Condition)


class ImageCache:
    def __init__(self, directory, limit, opener, log):
        """opener(url) returns a readable response for a release asset."""
        self.directory, self.limit, self.opener, self.log = directory, limit, opener, log
        self.entries = {}
        self.lock = threading.Lock()

    def wipe(self):
        """Start empty: what a container restart left behind was not kept track of.

        It empties the directory and keeps it: the server, as dnsmasq's user,
        may not be allowed to create it again in its parent.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        for path in self.directory.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()

    def used(self):
        with self.lock:
            return sum(entry.image.size for entry in self.entries.values() if entry.state != FAILED)

    def prepare(self, image):
        """Make sure the image is cached or on its way; CacheError when it doesn't fit."""
        with self.lock:
            entry = self.entries.get(image.sha256)
            if entry is not None and entry.state != FAILED:
                return
            used = sum(other.image.size for other in self.entries.values() if other.state != FAILED)
            if used + image.size > self.limit:
                raise CacheError(HTTPStatus.INSUFFICIENT_STORAGE,
                                 f"the image cache has {self.limit - used} of {self.limit} bytes free, "
                                 f"and {image.name} of release {image.tag} needs {image.size}")
            path = self.directory / f"{image.sha256}.img.xz"
            part = path.with_name(path.name + ".part")
            # Created here, so that a reader can open it right away.
            output = open(part, "wb")
            entry = _Entry(image=image, path=part)
            self.entries[image.sha256] = entry
        self.log("download-start", image=image.name, release=image.tag, size=image.size)
        threading.Thread(target=self._download, args=(entry, output, path), daemon=True).start()

    def _download(self, entry, output, path):
        image = entry.image
        digest = hashlib.sha256()
        try:
            with output, self.opener(image.url) as response:
                while chunk := response.read(CHUNK):
                    if entry.written + len(chunk) > image.size:
                        raise ValueError(f"the download is larger than the {image.size} bytes of {image.name}")
                    output.write(chunk)
                    output.flush()
                    digest.update(chunk)
                    with entry.condition:
                        entry.written += len(chunk)
                        entry.condition.notify_all()
            if entry.written != image.size:
                raise ValueError(f"the download ended after {entry.written} of {image.size} bytes")
            if digest.hexdigest() != image.sha256:
                raise ValueError(f"{image.name} does not match the SHA256SUMS of release {image.tag}")
            # Under the condition: a reader opens entry.path under it.
            with entry.condition:
                os.replace(entry.path, path)
                entry.path, entry.state = path, READY
                entry.condition.notify_all()
            self.log("download-done", image=image.name, release=image.tag, size=image.size)
        except Exception as error:  # noqa: BLE001 - every failure ends the readers' transfers
            message = str(error) if isinstance(error, (ValueError, OSError)) else error.__class__.__name__
            with entry.condition:
                entry.state, entry.error = FAILED, message
                entry.condition.notify_all()
            self.log("download-failed", image=image.name, release=image.tag, error=message)
            _unlink(entry.path)

    def reader(self, sha256, name):
        """A Stream of a prepared image; CacheError when there is none."""
        missing = CacheError(HTTPStatus.NOT_FOUND, f"the server has no image {sha256}/{name}; ask for the install again")
        with self.lock:
            entry = self.entries.get(sha256)
            if entry is None or entry.image.name != name:
                raise missing
            # The state under the condition: a failed download removes its
            # file only after it set FAILED under it.
            with entry.condition:
                if entry.state == FAILED:
                    raise missing
                fd = os.open(entry.path, os.O_RDONLY)
                entry.readers += 1
        return Stream(entry, fd)

    def keep(self, wanted):
        """Drop the images whose SHA-256 is not in wanted, once nobody reads them."""
        with self.lock:
            for sha256, entry in list(self.entries.items()):
                with entry.condition:
                    if sha256 in wanted or entry.readers or entry.state == DOWNLOADING:
                        continue
                    del self.entries[sha256]
                    if entry.state == READY:
                        _unlink(entry.path)
                        self.log("image-dropped", image=entry.image.name, release=entry.image.tag)


class Stream:
    """The bytes of one cached image, for one reader."""

    def __init__(self, entry, fd):
        self.entry, self.fd = entry, fd
        self.size = entry.image.size
        self.sent = 0

    def chunks(self):
        """The image's bytes; CacheError when its download failed."""
        entry = self.entry
        while self.sent < self.size:
            with entry.condition:
                while True:
                    if entry.state == FAILED:
                        raise CacheError(HTTPStatus.BAD_GATEWAY, f"the download failed: {entry.error}")
                    # The last byte waits for the check.
                    available = self.size if entry.state == READY else min(entry.written, self.size - 1)
                    if available > self.sent:
                        break
                    entry.condition.wait()
            data = os.pread(self.fd, min(CHUNK, available - self.sent), self.sent)
            if not data:
                raise CacheError(HTTPStatus.INTERNAL_SERVER_ERROR, "the cached file is shorter than it was")
            self.sent += len(data)
            yield data

    def close(self):
        os.close(self.fd)
        with self.entry.condition:
            self.entry.readers -= 1


def _unlink(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
