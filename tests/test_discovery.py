from __future__ import annotations

import io
import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from pyminer import cli, db, discover
from pyminer.config import load_config
from pyminer.fetch import FetchResult

SITEMAP_INDEX = b"""<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://mod.gov.in/sitemap-docs.xml</loc></sitemap>
</sitemapindex>
"""

SITEMAP_DOCS = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://mod.gov.in/sites/default/files/annual-report-2022.pdf</loc></url>
  <url><loc>https://mod.gov.in/about/contact</loc></url>
  <url><loc>https://evil.example.com/leak.pdf</loc></url>
  <url><loc>https://mod.gov.in/static/logo.jpg</loc></url>
</urlset>
"""

LISTING_HTML = b"""<html><body>
  <a href="/files/policy-2023.pdf">Policy 2023</a>
  <a href="/files/logo.png">Logo</a>
  <a href="https://other.gov.in/report.pdf">Other</a>
  <a href="?q=cyber">Search</a>
  <a rel="next" href="/list?page=2">Next</a>
</body></html>
"""

LISTING_PAGE2 = b"""<html><body>
  <a href="/files/advisory-2024.pdf">Advisory 2024</a>
</body></html>
"""


class SitemapTests(unittest.TestCase):
    def test_parse_index(self):
        urls, children = discover.parse_sitemap(SITEMAP_INDEX)
        self.assertEqual(urls, [])
        self.assertEqual(children, ["https://mod.gov.in/sitemap-docs.xml"])

    def test_parse_urlset(self):
        urls, children = discover.parse_sitemap(SITEMAP_DOCS)
        self.assertEqual(len(urls), 4)
        self.assertEqual(children, [])

    def test_broken_xml_is_safe(self):
        self.assertEqual(discover.parse_sitemap(b"<not xml"), ([], []))


class LinkTests(unittest.TestCase):
    def test_extract_links_resolves_relative(self):
        links = discover.extract_links(LISTING_HTML, "https://mod.gov.in/list")
        urls = [link["url"] for link in links]
        self.assertIn("https://mod.gov.in/files/policy-2023.pdf", urls)
        self.assertIn("https://mod.gov.in/list?page=2", urls)

    def test_next_page_rel(self):
        nxt = discover.next_page_url(LISTING_HTML, "https://mod.gov.in/list")
        self.assertEqual(nxt, "https://mod.gov.in/list?page=2")

    def test_next_page_text(self):
        html = '<a href="/page/3">Next</a>'
        self.assertEqual(discover.next_page_url(html, "https://mod.gov.in/page/2"), "https://mod.gov.in/page/3")

    def test_no_next_page(self):
        self.assertEqual(discover.next_page_url("<a href='/x.pdf'>file</a>", "https://mod.gov.in/"), "")


DETAIL_LISTING = b"""<html><body>
  <a href="/en/audit-report/details/125">PA on Disaster Management</a>
  <a href="/en/audit-report/details/126">Report on State Revenues</a>
</body></html>
"""

DETAIL_PAGE = b"""<html><head><title>PA on Disaster Management</title></head><body>
  <a href="/uploads/media/notice.pdf">Notice</a>
  <a href="/download_audit_report/2026/car-1.pdf">PA on Disaster Management</a>
</body></html>
"""


class FollowDetailTests(unittest.TestCase):
    def test_detail_page_gives_the_report_file(self):
        def fake(url, session, throttle, **_kwargs):
            body = DETAIL_PAGE if "/details/" in url else DETAIL_LISTING
            return FetchResult(ok=True, url=url, final_url=url, body=body, content_type="text/html")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.json"
            path.write_text(json.dumps({
                "settings": {"delay_seconds": 0, "discovery": {"max_pages": 2}},
                "allowed_domains": ["cag.gov.in"],
                "sources": [{
                    "source_name": "CAG",
                    "url": "https://cag.gov.in/en/audit-report",
                    "discover": "listing",
                    "exclude_pattern": "/audit-report/details/",
                    "follow_pattern": "/audit-report/details/",
                    "follow_limit": 5,
                }],
            }), encoding="utf-8")
            cfg = load_config(path)
            with mock.patch.object(discover, "fetch", side_effect=fake):
                rows = discover.discover_source(cfg.sources[0], cfg, FakeRobots(), object(), object())
        urls = [row["url"] for row in rows]
        self.assertIn("https://cag.gov.in/download_audit_report/2026/car-1.pdf", urls)
        self.assertNotIn("https://cag.gov.in/uploads/media/notice.pdf", urls)
        self.assertFalse(any("/details/" in url for url in urls))

    def test_unclear_detail_page_gives_nothing(self):
        html = b'<a href="/uploads/media/notice.pdf">Notice</a>'
        self.assertEqual(discover.pick_report_link(html, "https://cag.gov.in/x", ["Annual Report"]), "")


class CandidateTests(unittest.TestCase):
    def test_keeps_pdf(self):
        self.assertTrue(discover.is_candidate(
            "https://mod.gov.in/files/report.pdf", ["mod.gov.in"], "https://mod.gov.in/list"))

    def test_drops_images_and_offsite(self):
        self.assertFalse(discover.is_candidate(
            "https://mod.gov.in/logo.png", ["mod.gov.in"], "https://mod.gov.in/list"))
        self.assertFalse(discover.is_candidate(
            "https://other.in/report.pdf", ["mod.gov.in"], "https://mod.gov.in/list"))

    def test_drops_search_and_seed(self):
        self.assertFalse(discover.is_candidate(
            "https://mod.gov.in/?q=cyber", ["mod.gov.in"], "https://mod.gov.in/list"))
        self.assertFalse(discover.is_candidate(
            "https://mod.gov.in/list", ["mod.gov.in"], "https://mod.gov.in/list"))

    def test_include_pattern(self):
        pattern = re.compile(r"/files/", re.IGNORECASE)
        self.assertTrue(discover.is_candidate(
            "https://mod.gov.in/files/a.pdf", ["mod.gov.in"], "https://mod.gov.in/list", pattern))
        self.assertFalse(discover.is_candidate(
            "https://mod.gov.in/about", ["mod.gov.in"], "https://mod.gov.in/list", pattern))

    def test_score_prefers_pdf(self):
        self.assertGreater(
            discover.score_url("https://mod.gov.in/files/cyber-policy-2023.pdf", ["cyber"]),
            discover.score_url("https://mod.gov.in/about/team", ["cyber"]),
        )


class FakeRobots:
    def __init__(self, sitemaps=None):
        self._sitemaps = sitemaps or []

    def allows(self, url):
        return True, ""

    def sitemaps(self, url):
        return self._sitemaps


def fake_fetch(url, session, throttle, **_kwargs):
    if url.endswith("sitemap.xml"):
        return FetchResult(ok=True, url=url, final_url=url, body=SITEMAP_INDEX, content_type="application/xml")
    if url.endswith("sitemap-docs.xml"):
        return FetchResult(ok=True, url=url, final_url=url, body=SITEMAP_DOCS, content_type="application/xml")
    if url.endswith("page=2"):
        return FetchResult(ok=True, url=url, final_url=url, body=LISTING_PAGE2, content_type="text/html")
    return FetchResult(ok=True, url=url, final_url=url, body=LISTING_HTML, content_type="text/html")


class DiscoverSourceTests(unittest.TestCase):
    def _config(self, root: Path):
        path = root / "sources.json"
        path.write_text(json.dumps({
            "settings": {"delay_seconds": 0, "discovery": {"max_pages": 3, "max_urls": 20}},
            "allowed_domains": ["mod.gov.in"],
            "sources": [{
                "source_name": "MoD listing",
                "source_type": "listing_page",
                "url": "https://mod.gov.in/list",
            }],
        }), encoding="utf-8")
        return load_config(path)

    def test_sitemap_mode_filters_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            robots = FakeRobots(["https://mod.gov.in/sitemap.xml"])
            with mock.patch.object(discover, "fetch", side_effect=fake_fetch):
                rows = discover.discover_source(cfg.sources[0], cfg, robots, object(), object())
        urls = [row["url"] for row in rows]
        self.assertIn("https://mod.gov.in/sites/default/files/annual-report-2022.pdf", urls)
        self.assertIn("https://mod.gov.in/about/contact", urls)
        self.assertNotIn("https://evil.example.com/leak.pdf", urls)
        self.assertNotIn("https://mod.gov.in/static/logo.jpg", urls)

    def test_listing_mode_follows_next_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            source = cfg.sources[0].__class__(url="https://mod.gov.in/list", name="MoD", discover="listing")
            with mock.patch.object(discover, "fetch", side_effect=fake_fetch):
                rows = discover.discover_source(source, cfg, FakeRobots(), object(), object())
        urls = [row["url"] for row in rows]
        self.assertIn("https://mod.gov.in/files/policy-2023.pdf", urls)
        self.assertIn("https://mod.gov.in/files/advisory-2024.pdf", urls)
        self.assertNotIn("https://mod.gov.in/files/logo.png", urls)
        self.assertNotIn("https://other.gov.in/report.pdf", urls)


class QueueTests(unittest.TestCase):
    def test_discovered_url_is_collected_without_editing_sources_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "sources.json"
            config_path.write_text(json.dumps({
                "settings": {"delay_seconds": 0},
                "allowed_domains": ["mod.gov.in"],
                "sources": [],
            }), encoding="utf-8")

            conn = db.connect(root / "data" / "research_miner.sqlite3")
            db.upsert_discovered(conn, [{
                "url": "https://mod.gov.in/files/found.pdf",
                "host": "mod.gov.in",
                "source_name": "MoD listing",
                "found_via": "listing_page:listing",
                "title": "Found file",
                "score": 5,
            }], "2026-01-01T00:00:00+00:00")
            self.assertEqual(len(db.pending_discovered(conn)), 1)
            conn.close()

            buffer = io.StringIO()
            with redirect_stdout(buffer):
                cli.main(["mine", "--config", str(config_path), "--dry-run"])
            self.assertIn("https://mod.gov.in/files/found.pdf", buffer.getvalue())

            # A collected document leaves the queue.
            conn = db.connect(root / "data" / "research_miner.sqlite3")
            db.upsert_document(conn, {
                "url": "https://mod.gov.in/files/found.pdf",
                "status": "collected",
                "sha256": "deadbeef",
            })
            db.reconcile_discovered(conn)
            self.assertEqual(db.pending_discovered(conn), [])
            conn.close()


if __name__ == "__main__":
    unittest.main()
