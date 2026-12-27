from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pyminer import db, export
from pyminer.classify import classify
from pyminer.config import is_allowed_url, load_config, normalise_host
from pyminer.extract import (
    date_from_url,
    detect_language,
    extract_html,
    guess_document_type,
    issuer_for,
    normalise_date,
    published_date_from_meta,
    safe_filename,
)


class UrlTests(unittest.TestCase):
    def test_allowlist_accepts_subdomain(self):
        ok, _ = is_allowed_url("https://www.mod.gov.in/report.pdf", ["mod.gov.in"])
        self.assertTrue(ok)

    def test_allowlist_rejects_other_domain(self):
        ok, reason = is_allowed_url("https://example.com/a.pdf", ["mod.gov.in"])
        self.assertFalse(ok)
        self.assertIn("allowlist", reason)

    def test_allowlist_rejects_lookalike_domain(self):
        ok, _ = is_allowed_url("https://fakemod.gov.in/a.pdf", ["mod.gov.in"])
        self.assertFalse(ok)

    def test_rejects_non_http_scheme(self):
        ok, _ = is_allowed_url("ftp://mod.gov.in/a.pdf", ["mod.gov.in"])
        self.assertFalse(ok)

    def test_normalise_host(self):
        self.assertEqual(normalise_host("WWW.Mod.Gov.IN:443"), "www.mod.gov.in")


class ClassifyTests(unittest.TestCase):
    def test_counts_and_order(self):
        text = "This cyber attack used ransomware. The cyber attack was reported."
        categories, hits, scores = classify(text)
        self.assertEqual(categories[0], "cybersecurity")
        self.assertEqual(hits["cybersecurity"]["cyber attack"], 2)
        self.assertEqual(scores["cybersecurity"], 3.0)

    def test_score_does_not_grow_with_length(self):
        short = "cyber attack cyber attack"
        long = ("cyber attack " * 2) + ("filler word " * 2000)
        _, _, short_scores = classify(short)
        _, _, long_scores = classify(long)
        self.assertGreater(short_scores["cybersecurity"], long_scores["cybersecurity"])

    def test_word_boundary(self):
        _, hits, _ = classify("the agency discussed audits")
        self.assertNotIn("policy_governance", hits)

    def test_empty_text(self):
        self.assertEqual(classify(""), ([], {}, {}))


class ExtractTests(unittest.TestCase):
    def test_html_text_and_meta(self):
        body = (
            b"<html><head><title>Report</title>"
            b"<meta property='article:published_time' content='2024-05-02T10:00:00Z'>"
            b"</head><body><nav>menu</nav><p>Body text here.</p></body></html>"
        )
        title, text, meta = extract_html(body)
        self.assertEqual(title, "Report")
        self.assertNotIn("menu", text)
        self.assertIn("Body text", text)
        self.assertEqual(published_date_from_meta(meta), "2024-05-02")

    def test_date_formats(self):
        self.assertEqual(normalise_date("15 March 2023"), "2023-03-15")
        self.assertEqual(normalise_date("November  12, 2003"), "2003-11-12")
        self.assertEqual(normalise_date("03/15/2023"), "2023-03-15")
        self.assertEqual(normalise_date("15/03/2023"), "2023-03-15")
        self.assertEqual(normalise_date("2023-07"), "2023-07")
        self.assertEqual(normalise_date("not a date"), "")

    def test_date_from_url(self):
        self.assertEqual(date_from_url("https://pib.gov.in/2023/11/09/note.pdf"), "2023-11-09")
        self.assertEqual(date_from_url("https://pib.gov.in/2023/11/note.pdf"), "2023-11")

    def test_document_type(self):
        self.assertEqual(guess_document_type("https://mod.gov.in/x.pdf", "Annual Report 2023", "application/pdf"), "annual_report")
        self.assertEqual(guess_document_type("https://cert-in.org.in/adv", "Advisory", "text/html"), "advisory")

    def test_document_type_matches_whole_words(self):
        # "act" sits inside "impact", and "bill" inside "billion".
        self.assertEqual(
            guess_document_type("https://mod.gov.in/x.pdf", "Impact assessment plan", "application/pdf"),
            "pdf_document",
        )
        self.assertEqual(
            guess_document_type("https://mod.gov.in/y.pdf", "Billion rupee fund", "application/pdf"),
            "pdf_document",
        )
        self.assertEqual(
            guess_document_type("https://mod.gov.in/z.pdf", "The Act", "application/pdf"),
            "bill_or_act",
        )

    def test_issuer_and_language(self):
        self.assertEqual(issuer_for("www.cert-in.org.in"), "CERT-In")
        self.assertEqual(issuer_for("mha.gov.in"), "Ministry of Home Affairs")
        self.assertEqual(issuer_for("www.indianarmy.nic.in"), "Indian Army")
        self.assertEqual(issuer_for("indianairforce.nic.in"), "Indian Air Force")
        self.assertEqual(issuer_for("bsf.gov.in"), "Border Security Force")
        self.assertEqual(issuer_for("crpf.gov.in"), "Central Reserve Police Force")
        self.assertEqual(detect_language("This is English text."), "en")
        self.assertEqual(detect_language("यह हिंदी पाठ है और यह लंबा है।"), "hi")

    def test_safe_filename(self):
        name = safe_filename("https://mod.gov.in/files/Annual%20Report.pdf", "application/pdf")
        self.assertEqual(name, "Annual_Report.pdf")


class ConfigTests(unittest.TestCase):
    def test_repo_config_is_valid(self):
        cfg = load_config(Path(__file__).resolve().parent.parent / "sources.json")
        self.assertEqual(cfg.problems, [])
        self.assertTrue(cfg.keywords)
        self.assertGreater(len(cfg.enabled_sources()), 0)

    def test_bad_domain_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.json"
            path.write_text(json.dumps({
                "allowed_domains": ["mod.gov.in"],
                "sources": [{"url": "https://example.com/a.pdf"}],
            }), encoding="utf-8")
            cfg = load_config(path)
            self.assertTrue(any("allowlist" in p for p in cfg.problems))


class DatabaseTests(unittest.TestCase):
    def test_round_trip_and_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = db.connect(root / "data" / "test.sqlite3")
            db.upsert_document(conn, {
                "source_name": "Test",
                "url": "https://mod.gov.in/a.pdf",
                "sha256": "abc123",
                "extracted_chars": 1200,
                "categories": json.dumps(["defence_ai"]),
                "category_scores": json.dumps({"defence_ai": 3}),
                "extracted_text": "text",
                "status": "collected",
            })
            db.upsert_document(conn, {
                "source_name": "Test",
                "url": "https://mod.gov.in/a.pdf",
                "sha256": "abc123",
                "status": "collected",
            })
            self.assertEqual(db.summary_rows(conn)["documents"], 1)
            written = export.export_all(conn, root / "data" / "exports")
            self.assertTrue(written["register"].exists())
            self.assertTrue(written["summary"].exists())
            self.assertTrue(written["categories"].exists())
            summary = json.loads(written["summary"].read_text(encoding="utf-8"))
            self.assertEqual(summary["documents"], 1)
            conn.close()


if __name__ == "__main__":
    unittest.main()
