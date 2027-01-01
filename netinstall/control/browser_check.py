"""Post the control page's forms from a real browser (pi-forge#90).

Every other test of the page sets the Origin header by hand, so none of them
saw that a browser sends "Origin: null" under "Referrer-Policy: no-referrer"
and the page then refuses every form. This check lets headless Chromium load
the page at https://<public host>/ and click through it: a route hands each
request to the page as Traefik would, with the browser's own headers and the
identity headers of Authentik, and the browser gets the page's real answer,
its headers included. Nothing sets Origin but the browser.

    python3 browser_check.py http://127.0.0.1:8080 pi-forge.example.org dc:a6:32:00:00:01

It rolls out an image to the device, sees the rollout requested, cancels it,
and then shows that the check catches the bug: with the page's
Referrer-Policy turned into no-referrer, the browser sends Origin null and the
page refuses the form. It needs Playwright and, with --channel, a browser
installed on the machine (the runners have Google Chrome).
"""

import argparse
import sys
import urllib.parse

from playwright.sync_api import sync_playwright

IDENTITY = {"x-authentik-username": "owner", "x-authentik-groups": "family|pi-forge-admins"}
IMAGE, CHANNEL = "pi-forge-nixos-ao-rpi4", "v0.9.0"


class Proxy:
    """Stands in for Traefik and Authentik between the browser and the page."""

    def __init__(self, page_url, public_host, referrer_policy=None):
        self.page_url = page_url.rstrip("/")
        self.public_host = public_host
        self.referrer_policy = referrer_policy
        self.origins = []

    def __call__(self, route):
        request = route.request
        target = urllib.parse.urlsplit(request.url)
        headers = {name: value for name, value in request.all_headers().items()
                   if not name.startswith("x-authentik-") and name != "host"}
        if request.method == "POST":
            self.origins.append(headers.get("origin"))
        url = self.page_url + target.path + (f"?{target.query}" if target.query else "")
        response = route.fetch(url=url, headers={**headers, **IDENTITY}, max_redirects=0)
        answer = dict(response.headers)
        if self.referrer_policy is not None:
            answer["referrer-policy"] = self.referrer_policy
        route.fulfill(response=response, headers=answer)


def roll_out(page, public_host, device):
    page.goto(f"https://{public_host}/")
    row = page.locator(f'tr:has(input[name="device"][value="{device}"])')
    row.get_by_label("Image").select_option(IMAGE)
    row.get_by_label("Channel").select_option(CHANNEL)
    row.get_by_role("button", name="Roll out…").click()
    page.wait_for_load_state()
    page.get_by_label("I understand that the disk is wiped.").check()
    hostname = page.locator('input[name="hostname"]')
    if hostname.count():
        hostname.fill(page.locator('label:has(input[name="hostname"]) code').inner_text())
    with page.expect_response(lambda response: response.request.method == "POST") as posted:
        page.get_by_role("button", name="Wipe and install").click()
    page.wait_for_load_state()
    return posted.value.status


def check(page_url, public_host, device, channel=None):
    origin = f"https://{public_host}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel)
        print("browser", browser.version)
        try:
            page = browser.new_page()
            proxy = Proxy(page_url, public_host)
            page.route(f"{origin}/**", proxy)

            status = roll_out(page, public_host, device)
            row = page.locator(f'tr:has(input[name="device"][value="{device}"])')
            assert status == 303, f"the rollout form got {status}, not 303"
            assert page.url == f"{origin}/", page.url
            assert row.locator(".state").inner_text() == "requested", row.inner_text()
            assert f"{IMAGE} from {CHANNEL}" in row.inner_text(), row.inner_text()
            print("rollout: requested, with Origin", proxy.origins[-1])

            with page.expect_response(lambda response: response.request.method == "POST") as posted:
                row.get_by_role("button", name="Cancel").click()
            page.wait_for_load_state()
            assert posted.value.status == 303, f"the cancel form got {posted.value.status}, not 303"
            assert row.locator(".state").count() == 0, row.inner_text()
            print("cancel: done, with Origin", proxy.origins[-1])
            assert proxy.origins == [origin, origin], proxy.origins

            # The bug of pi-forge#107: the same forms under no-referrer.
            page.unroute(f"{origin}/**")
            broken = Proxy(page_url, public_host, referrer_policy="no-referrer")
            page.route(f"{origin}/**", broken)
            status = roll_out(page, public_host, device)
            assert status == 403, f"under no-referrer the rollout form got {status}, not 403"
            assert "the request does not come from this page" in page.content()
            assert broken.origins == ["null"], broken.origins
            print("under no-referrer: refused, with Origin", broken.origins[-1])
        finally:
            browser.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("page", help="the page's own address, for example http://127.0.0.1:8080")
    parser.add_argument("public_host", help="PI_FORGE_PUBLIC_HOST of the page")
    parser.add_argument("device", help="the MAC of an installable device")
    parser.add_argument("--channel", help="an installed browser to use, for example chrome")
    args = parser.parse_args(argv)
    check(args.page, args.public_host, args.device, args.channel)
    print("the page's forms work from a browser")


if __name__ == "__main__":
    sys.exit(main())
