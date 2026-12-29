"""A fake network install pod for the installer's VM test (pi-forge#55).

It serves the installer's side of the pod's HTTP interface, as
netinstall/README.md describes it:

    GET  /install?mac=...&serial=...   the device's install, from
                                       STATE/installs.json, keyed by MAC;
                                       404 for a device without one
    GET  /images/NAME                  a file of IMAGES
    POST /install/done                 appended to STATE/reports.jsonl
    POST /install/failed               appended to STATE/reports.jsonl

The test writes installs.json and reads reports.jsonl and requests.jsonl.

    netinstall-fake-pod ADDRESS PORT IMAGES STATE
"""
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sys
import threading
from urllib.parse import parse_qs, urlsplit

LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    images = Path()
    state = Path()

    def append(self, name, record):
        with LOCK, (self.state / name).open("a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\n")

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/install":
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            self.append("requests.jsonl", {"path": url.path, "query": query})
            installs_file = self.state / "installs.json"
            installs = {}
            if installs_file.exists():
                installs = json.loads(installs_file.read_text(encoding="utf-8"))
            mac = query.get("mac", "")
            if mac not in installs:
                self.reply(HTTPStatus.NOT_FOUND, f"no pending install for {mac}\n".encode())
                return
            self.reply(HTTPStatus.OK, json.dumps(installs[mac]).encode(), "application/json")
        elif url.path.startswith("/images/"):
            path = self.images / url.path.removeprefix("/images/")
            if path.parent != self.images or not path.is_file():
                self.reply(HTTPStatus.NOT_FOUND, b"no such image\n")
                return
            self.append("requests.jsonl", {"path": url.path})
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(path.stat().st_size))
            self.end_headers()
            with path.open("rb") as image:
                shutil.copyfileobj(image, self.wfile)
        else:
            self.reply(HTTPStatus.NOT_FOUND, b"not found\n")

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path not in ("/install/done", "/install/failed"):
            self.reply(HTTPStatus.NOT_FOUND, b"not found\n")
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        self.append(
            "reports.jsonl",
            {"path": url.path, "content_type": self.headers.get("Content-Type"), "body": body},
        )
        self.reply(HTTPStatus.NO_CONTENT, b"")

    def reply(self, status, body, content_type="text/plain; charset=utf-8"):
        self.send_response(status)
        if body:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main(argv):
    if len(argv) != 5:
        print(__doc__, file=sys.stderr)
        return 2
    address, port, images, state = argv[1:]
    Handler.images = Path(images)
    Handler.state = Path(state)
    ThreadingHTTPServer((address, int(port)), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
