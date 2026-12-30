from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pyminer import discover, fetch, safety
from pyminer.config import load_config
from pyminer.fetch import FetchResult


class AddressTests(unittest.TestCase):
    def setUp(self):
        safety.clear_cache()

    def test_local_and_private_literals_are_blocked(self):
        for url in (
            "http://127.0.0.1/x.pdf",
            "http://10.1.2.3/x.pdf",
            "http://192.168.1.10/x.pdf",
            "http://[::1]/x.pdf",
            "http://169.254.1.1/x.pdf",
        ):
            ok, reason = safety.check_public_url(url)
            self.assertFalse(ok, url)
            self.assertTrue(reason)

    def test_public_literal_is_allowed(self):
        self.assertTrue(safety.check_public_url("https://8.8.8.8/a.pdf")[0])

    def test_name_that_resolves_to_a_private_address_is_blocked(self):
        answer = [(2, 1, 6, "", ("10.0.0.7", 0))]
        with mock.patch.object(safety.socket, "getaddrinfo", return_value=answer):
            ok, reason = safety.check_public_url("https://cag.gov.in/report.pdf")
        self.assertFalse(ok)
        self.assertIn("private", reason)

    def test_dns_failure_fails_closed(self):
        with mock.patch.object(safety.socket, "getaddrinfo", side_effect=OSError("no name")):
            ok, reason = safety.check_public_url("https://missing.example.in/a.pdf")
        self.assertFalse(ok)
        self.assertIn("DNS", reason)

    def test_allow_private_is_explicit(self):
        self.assertTrue(safety.check_public_url("http://127.0.0.1/a.pdf", allow_private=True)[0])


class RedirectTests(unittest.TestCase):
    class Response:
        def __init__(self, status_code, headers=None, body=b"body"):
            from types import SimpleNamespace

            class Sock:
                def getpeername(self):
                    return ("93.184.216.34", 443, 0, 0)

            self.status_code = status_code
            self.headers = headers or {"Content-Type": "text/html"}
            self._body = body
            # A real response carries the socket that answered the request.
            self.raw = SimpleNamespace(
                _connection=SimpleNamespace(sock=Sock()))
            self.closed = False

        def iter_content(self, chunk_size=65536):
            yield self._body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise fetch.requests.HTTPError(f"HTTP {self.status_code}")

        def close(self):
            pass

    def test_redirect_to_a_private_address_is_not_followed(self):
        session = mock.Mock()
        session.get.side_effect = [
            self.Response(302, {"Location": "http://127.0.0.1/admin"}),
        ]
        result = fetch.fetch("https://cag.gov.in/a.pdf", session, fetch.HostThrottle(0))
        self.assertFalse(result.ok)
        self.assertEqual(session.get.call_count, 1)
        self.assertIn("private", result.error.lower())

    def test_redirect_off_the_allowlist_is_not_followed(self):
        def guard(url):
            if url.startswith("https://cag.gov.in/"):
                return True, ""
            return False, "Domain not on allowlist."

        session = mock.Mock()
        session.get.side_effect = [
            self.Response(301, {"Location": "https://evil.example.com/x"}),
        ]
        result = fetch.fetch(
            "https://cag.gov.in/a.pdf", session, fetch.HostThrottle(0), guard=guard,
        )
        self.assertFalse(result.ok)
        self.assertEqual(session.get.call_count, 1)
        self.assertIn("allowlist", result.error)

    def test_same_site_redirect_is_followed(self):
        session = mock.Mock()
        session.get.side_effect = [
            self.Response(302, {"Location": "/b.pdf"}),
            self.Response(200, {"Content-Type": "application/pdf"}, b"%PDF-1.4"),
        ]
        result = fetch.fetch(
            "https://cag.gov.in/a.pdf", session, fetch.HostThrottle(0),
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.final_url, "https://cag.gov.in/b.pdf")


SITEMAP_INDEX = b"""<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://mod.gov.in/sitemap-docs.xml</loc></sitemap>
  <sitemap><loc>https://evil.example.com/sitemap.xml</loc></sitemap>
</sitemapindex>
"""

SITEMAP_DOCS = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://mod.gov.in/files/report.pdf</loc></url>
  <url><loc>https://evil.example.com/leak.pdf</loc></url>
</urlset>
"""


class FakeRobots:
    def allows(self, url):
        return True, ""

    def sitemaps(self, url):
        return []


class SitemapAllowlistTests(unittest.TestCase):
    def test_offsite_sitemap_is_not_fetched(self):
        calls = []

        def fake(url, session, throttle, **kwargs):
            calls.append(url)
            body = SITEMAP_INDEX if url.endswith("sitemap.xml") else SITEMAP_DOCS
            return FetchResult(ok=True, url=url, final_url=url, body=body)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.json"
            path.write_text(json.dumps({
                "settings": {"delay_seconds": 0, "discovery": {"mode": "sitemap"}},
                "allowed_domains": ["mod.gov.in"],
                "sources": [{"source_name": "MoD", "url": "https://mod.gov.in/"}],
            }), encoding="utf-8")
            cfg = load_config(path)
            with mock.patch.object(discover, "fetch", side_effect=fake):
                rows = discover.discover_source(cfg.sources[0], cfg, FakeRobots(), object(), object())
        self.assertNotIn("https://evil.example.com/sitemap.xml", calls)
        urls = [row["url"] for row in rows]
        self.assertIn("https://mod.gov.in/files/report.pdf", urls)
        self.assertNotIn("https://evil.example.com/leak.pdf", urls)


if __name__ == "__main__":
    unittest.main()
