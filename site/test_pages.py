"""Tests of the built website. They need Node and `npm ci` in this directory."""
from functools import partial
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.parse

import build
import test_build
import test_features

ORIGIN = "https://nntin.xyz"
BASE = "/pi-forge/"
PAGES = ("", "guide/")
DISCLAIMER = (
    "NNTin/ao is based on OrchestratorInc/agent-orchestrator, "
    "is for personal use and adds Authentik."
)
AO_WARNING = "Never expose AO without authentication."
USE_CUSTOM_WARNING = (
    "Do not use Use custom for a downloaded .img.xz: "
    "that skips the settings screens."
)
ALL_IMAGES = test_build.ALL_IMAGES
LITE = ("Plain OS", ["Raspberry Pi OS Lite (64-bit)"])
AO = ("AO host", [
    "Raspberry Pi OS + AO, Raspberry Pi 3 and 4",
    "NixOS + AO, Raspberry Pi 3",
    "NixOS + AO, Raspberry Pi 4",
])
EMEET = ("EMEET PIXY camera", [
    "Raspberry Pi OS + EMEET, Raspberry Pi 3 and 4",
    "NixOS + EMEET, Raspberry Pi 3",
    "NixOS + EMEET, Raspberry Pi 4",
])
GROUPS = {
    "all": [AO, EMEET, LITE],
    "v0.2.1": [
        ("AO host", AO[1][:1]),
        ("EMEET PIXY camera", EMEET[1][1:]),
        LITE,
    ],
    "no emeet": [AO, LITE],
    "no ao": [EMEET, LITE],
}
# Elements without an end tag.
VOID = {"br", "hr", "img", "input", "link", "meta", "source"}
# The elements of a table that hold text.
CELLS = {"caption", "th", "td"}
LEGEND = {
    "✓": "Included by default",
    "○": "Optional, chosen in Raspberry Pi Imager",
    "–": "Not available",
}


class Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.source = source
        self.stack = []
        self.elements = []
        self.text = []
        # Visible text without image names and the feature table, which do
        # not count as words.
        self.prose = []
        self.groups = []
        # The text of each second-level heading.
        self.headings = []
        # The caption, header and data cells of the feature table, in order,
        # each with its attributes, its text and the texts of its spans.
        self.cells = []
        self.css = []
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.elements.append((tag, attrs))
        if tag == "h2":
            self.headings.append("")
        if tag == "h3":
            self.groups.append(["", []])
        if "image-name" in (attrs.get("class") or ""):
            self.groups[-1][1].append("")
        if tag in CELLS:
            self.cells.append({"tag": tag, **attrs, "text": "", "spans": []})
        if tag == "span" and self.stack and self.stack[-1][0] in CELLS:
            self.cells[-1]["spans"].append({**attrs, "text": ""})
        if tag not in VOID:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        while self.stack and self.stack.pop()[0] != tag:
            pass

    def handle_data(self, data):
        tags = [tag for tag, _ in self.stack]
        if "style" in tags:
            self.css.append(data)
        if "body" not in tags or {"script", "style"} & set(tags):
            return

        self.text.append(data)
        if "table" in tags:
            if CELLS & set(tags):
                self.cells[-1]["text"] += data
                if tags[-1] == "span":
                    self.cells[-1]["spans"][-1]["text"] += data
        elif any("image-name" in (a.get("class") or "") for _, a in self.stack):
            self.groups[-1][1][-1] += data
        else:
            self.prose.append(data)
            if "h2" in tags:
                self.headings[-1] += data
            if "h3" in tags:
                self.groups[-1][0] += data

    def attributes(self, name):
        return [a[name] for _, a in self.elements if name in a]

    def words(self):
        return [
            word for word in " ".join(self.prose).split()
            if re.search(r"\w", word) and "://" not in word
        ]

    def plain_text(self):
        return " ".join("".join(self.text).split())


def build_pages(root, images=None, features=None):
    """Build the website of a fixture release; by default one like v0.2.1.
    `features` is the feature table at its tag, if it has one."""
    fixture = test_build.release_fixture(images)
    try:
        if not images:
            fixture.use_release_with_pi5_images()
        fixture.features = features
        data = fixture.build(root / "data")
    finally:
        fixture.doCleanups()

    result = subprocess.run(
        ["npm", "run", "build"],
        cwd=build.SITE_DIR,
        env={
            **os.environ,
            "SITE_DATA": str(data),
            "SITE_OUT": str(root / "dist"),
        },
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)

    return root / "dist"


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class BuiltPagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)

        without = lambda word: {
            manifest: tuple(name for name in names if word not in name)
            for manifest, names in ALL_IMAGES.items()
        }
        releases = {
            "all": ALL_IMAGES,
            "v0.2.1": None,
            "no emeet": without("emeet"),
            "no ao": without("-ao"),
        }
        # Only the newest of them has a feature table at its tag.
        cls.features = test_features.load_features()
        cls.sites = {}
        cls.pages = {}
        for name, images in releases.items():
            root = cls.root / str(len(cls.sites))
            cls.sites[name] = build_pages(
                root, images, cls.features if name == "all" else None
            )
            cls.pages[name] = {
                page: Page(
                    (cls.sites[name] / page / "index.html")
                    .read_text(encoding="utf-8")
                )
                for page in PAGES
            }

    def every_page(self):
        for release, pages in self.pages.items():
            for path, page in pages.items():
                with self.subTest(release=release, page=path or "index"):
                    yield release, path, page

    def css(self, release, page):
        sheets = [
            attrs["href"] for tag, attrs in page.elements
            if tag == "link" and attrs.get("rel") == "stylesheet"
        ]
        return "".join(page.css) + "".join(
            (self.sites[release] / href.removeprefix(BASE)).read_text()
            for href in sheets
        )

    def test_internal_links_and_assets_resolve_under_the_base(self):
        for release, path, page in self.every_page():
            for tag, attrs in page.elements:
                for key in ("href", "src"):
                    if key not in attrs:
                        continue
                    url = urllib.parse.urlsplit(urllib.parse.urljoin(
                        ORIGIN + BASE + path, attrs[key]
                    ))
                    if f"{url.scheme}://{url.netloc}" != ORIGIN:
                        # Only links may leave the site: no remote assets.
                        self.assertEqual(tag, "a", attrs[key])
                        continue

                    self.assertTrue(url.path.startswith(BASE), attrs[key])
                    target = url.path.removeprefix(BASE)
                    if not target or target.endswith("/"):
                        target += "index.html"
                    self.assertTrue(
                        (self.sites[release] / target).is_file(), attrs[key]
                    )
                    if url.fragment:
                        linked = self.pages[release][
                            target.removesuffix("index.html")
                        ]
                        self.assertIn(url.fragment, linked.attributes("id"))

            self.assertNotRegex(
                self.css(release, page), r"@import|url\(\s*['\"]?(https?:)?//"
            )

    def test_publishes_both_imager_manifests(self):
        for release, site in self.sites.items():
            for name in (build.MANIFEST, build.MANIFEST_ALIAS):
                with self.subTest(release=release, name=name):
                    manifest = site / "imager" / name
                    self.assertTrue(json.loads(manifest.read_text())["os_list"])

    def test_offers_the_imager_url_to_copy_and_to_select(self):
        url = f"{ORIGIN}{BASE}imager/{build.MANIFEST}"
        for release, _, page in self.every_page():
            self.assertIn(f"<code>{url}</code>", page.source)
            # The button does nothing without JavaScript, so it starts hidden.
            buttons = [a for tag, a in page.elements if tag == "button"]
            self.assertEqual(len(buttons), 1)
            self.assertIn("hidden", buttons[0])

    def test_shows_the_disclaimer_and_the_ao_warning(self):
        for release, pages in self.pages.items():
            with self.subTest(release=release):
                text = pages[""].plain_text()
                self.assertIn(DISCLAIMER, text)
                self.assertIn(AO_WARNING, text)

    def test_warns_that_use_custom_skips_the_settings(self):
        for release, pages in self.pages.items():
            with self.subTest(release=release):
                self.assertIn(USE_CUSTOM_WARNING, pages[""].plain_text())

    def test_the_front_page_has_at_most_200_words(self):
        for release, pages in self.pages.items():
            with self.subTest(release=release):
                self.assertLessEqual(len(pages[""].words()), 200)

    def test_leaves_no_placeholder_or_undefined_value(self):
        for _, _, page in self.every_page():
            self.assertNotIn("{{", page.source)
            self.assertNotIn("undefined", page.source)

    def test_lists_only_the_releases_images_grouped_by_purpose(self):
        for release, groups in GROUPS.items():
            with self.subTest(release=release):
                page = self.pages[release][""]
                # Exact, so there is also no group without an image.
                self.assertEqual(
                    [tuple(group) for group in page.groups], groups
                )
                data = json.loads(
                    (self.sites[release].parent / "data" / "release.json")
                    .read_text()
                )
                links = page.attributes("href")
                for image in data["images"]:
                    self.assertIn(image["url"], links)
                self.assertEqual(
                    sum(link.endswith(".img.xz") for link in links),
                    len(data["images"]),
                )
                self.assertIn(data["checksums_url"], links)
                self.assertIn(data["release_url"], links)
                self.assertIn("is a prerelease", page.plain_text())

    def test_shows_the_feature_table_of_the_release(self):
        page = self.pages["all"][""]
        columns = self.features["columns"]
        expected = [
            {"tag": "caption", "text": "What the v1 images include"},
            {"tag": "th", "scope": "col", "text": "Feature"},
            *(
                {"tag": "th", "scope": "col", "text": column["label"]}
                for column in columns
            ),
        ]
        for group in self.features["groups"]:
            expected.append({
                "tag": "th",
                "scope": "rowgroup",
                "colspan": str(len(columns) + 1),
                "text": group["title"],
            })
            for row in group["features"]:
                expected.append(
                    {"tag": "th", "scope": "row", "text": row["name"]}
                )
                for column in columns:
                    symbol = row["cells"][column["id"]]
                    # Screen readers read the meaning, not the symbol.
                    expected.append({"tag": "td", "spans": [
                        {"aria-hidden": "true", "text": symbol},
                        {"class": "visually-hidden", "text": LEGEND[symbol]},
                    ]})

        cells = [
            {
                key: value for key, value in cell.items()
                if key != "id" and (key != "spans" or cell["tag"] == "td")
                and (key != "text" or cell["tag"] != "td")
            }
            for cell in page.cells
        ]
        self.assertEqual(cells, expected)

        text = page.plain_text()
        self.assertIn("Features", page.headings)
        for symbol, meaning in LEGEND.items():
            self.assertIn(f"{symbol} {meaning}", text)

    def test_the_feature_table_scrolls_inside_its_own_region(self):
        page = self.pages["all"][""]
        regions = [a for _, a in page.elements if a.get("role") == "region"]
        self.assertEqual(len(regions), 1)
        # Named by the caption, and reachable to scroll with the keyboard.
        self.assertEqual(regions[0]["tabindex"], "0")
        self.assertEqual(
            [cell["id"] for cell in page.cells if cell["tag"] == "caption"],
            [regions[0]["aria-labelledby"]],
        )
        css = self.css("all", page)
        self.assertRegex(css, r"\.features\{[^}]*overflow-x:\s*auto")
        hidden = re.search(r"\.visually-hidden\{([^}]*)\}", css)[1]
        self.assertNotRegex(hidden, r"display:\s*none|visibility:\s*hidden")

    def test_shows_no_feature_table_without_one_at_the_tag(self):
        for release, pages in self.pages.items():
            if release == "all":
                continue
            with self.subTest(release=release):
                page = pages[""]
                tags = {tag for tag, _ in page.elements}
                self.assertFalse(tags & {"table", *CELLS})
                self.assertNotIn("Features", page.headings)
                for meaning in LEGEND.values():
                    self.assertNotIn(meaning, page.plain_text())

    def test_publishes_nothing_for_pi5_or_unmodified_images(self):
        for path in self.sites["v0.2.1"].rglob("*"):
            if path.is_file():
                with self.subTest(file=path.name):
                    self.assertNotRegex(
                        path.read_text(encoding="utf-8"),
                        r"(?i)pi[ -]?5|pi-forge[ -](lite|nixos[ -]base)",
                    )

    def test_explains_only_what_the_release_contains(self):
        tunnel = "ssh -L 8090:127.0.0.1:8090 user@pi"
        only_tunnel = "reachable only through this SSH tunnel"
        lan = "on the local network over HTTPS without a login"
        ao = "AO runs as the ao service account"
        expected = {
            "all": {tunnel, only_tunnel, lan, ao},
            "v0.2.1": {tunnel, lan, ao},
            "no emeet": {ao},
            "no ao": {tunnel, only_tunnel, lan},
        }
        for release, facts in expected.items():
            guide = self.pages[release]["guide/"].plain_text()
            for fact in (tunnel, only_tunnel, lan, ao):
                with self.subTest(release=release, fact=fact):
                    self.assertEqual(fact in guide, fact in facts)
            with self.subTest(release=release):
                self.assertIn("do not use the username ao", guide.lower())
                self.assertIn("pixy on an EMEET image", guide)

    def test_every_page_has_one_h1_and_a_language(self):
        for _, _, page in self.every_page():
            tags = [tag for tag, _ in page.elements]
            self.assertEqual(tags.count("h1"), 1)
            self.assertIn(("html", {"lang": "en"}), page.elements)

    def test_keyboard_focus_is_visible(self):
        for release, _, page in self.every_page():
            css = self.css(release, page)
            self.assertRegex(css, r":focus-visible\{[^}]*outline:\s*[1-9]")
            self.assertNotRegex(css, r"outline:\s*(none|0)\b")

    def test_is_readable_at_320px_without_sideways_scrolling(self):
        browser = os.environ.get("CHROME") or next(filter(None, map(
            shutil.which,
            ("google-chrome", "chromium", "chromium-headless-shell"),
        )), None)
        if not browser:
            # CI runners have Chrome: never skip the check there.
            self.assertFalse(os.environ.get("CI"), "No browser found in CI")
            self.skipTest("Set CHROME to a Chrome or Chromium binary")

        for release in ("all", "v0.2.1"):
            for page in PAGES:
                with self.subTest(release=release, page=page or "index"):
                    result = self.measure(browser, self.sites[release], page)
                    self.assertEqual(result["width"], 320)
                    self.assertGreater(result["titleWidth"], 30, "No fonts")
                    self.assertLessEqual(result["scrollWidth"], 320)
                    self.assertGreaterEqual(result["smallestFont"], 12)

    def measure(self, browser, site, page):
        """Lay the page out in a 320 px wide frame and return its sizes."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "www").mkdir()
            (root / "www" / "pi-forge").symlink_to(site)
            (root / "www" / "frame.html").write_text(f"""<!doctype html>
<iframe src="{BASE}{page}" style="width:320px;height:5000px;border:0"></iframe>
<pre id="result"></pre>
<script>
onload = () => {{
  const frame = document.querySelector('iframe').contentWindow;
  const root = frame.document.documentElement;
  const sizes = [...frame.document.querySelectorAll('body *')]
    .map((element) => parseFloat(frame.getComputedStyle(element).fontSize));
  // A browser without fonts would measure every line as empty.
  const title = frame.document.createRange();
  title.selectNodeContents(frame.document.querySelector('h1'));
  document.getElementById('result').textContent = JSON.stringify({{
    titleWidth: title.getBoundingClientRect().width,
    width: root.clientWidth,
    scrollWidth: root.scrollWidth,
    smallestFont: Math.min(...sizes),
  }});
}};
</script>""")

            server = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                partial(QuietHandler, directory=str(root / "www")),
            )
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                dom = subprocess.run(
                    [
                        browser, "--headless", "--no-sandbox", "--disable-gpu",
                        f"--user-data-dir={root / 'profile'}", "--dump-dom",
                        f"http://127.0.0.1:{server.server_port}/frame.html",
                    ],
                    capture_output=True, text=True, check=True, timeout=120,
                ).stdout
            finally:
                server.shutdown()
                thread.join()
                server.server_close()

        return json.loads(
            re.search(r'<pre id="result">(\{.*?\})</pre>', dom)[1]
        )


if __name__ == "__main__":
    unittest.main()
