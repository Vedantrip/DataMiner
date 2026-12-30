from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pyminer import cite, cli, collectors, db, fetch, ocr, readiness, safety, search, verify
from pyminer.config import load_config


def _config(root: Path, *, require_approval: bool = False) -> Path:
    path = root / "sources.json"
    path.write_text(json.dumps({
        "settings": {"delay_seconds": 0,
                     "discovery": {"require_approval": require_approval}},
        "allowed_domains": ["mod.gov.in", "cert-in.org.in"],
        "sources": [{"source_name": "MoD", "url": "https://mod.gov.in/list"}],
    }), encoding="utf-8")
    return path


def _queue_row(url: str, score: float = 5.0) -> dict:
    return {
        "url": url, "host": url.split("/")[2], "source_name": "MoD",
        "found_via": "listing", "title": "T", "score": score,
    }


class ReadinessTests(unittest.TestCase):
    def test_verified_matrix_counts_verified_codes_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "test.sqlite3")
            doc_id = db.upsert_document(conn, {
                "url": "https://mod.gov.in/files/a.pdf", "title": "A", "issuer": "MoD",
                "status": "collected", "extracted_text": "policy text",
            })
            first = db.add_evidence(conn, {
                "document_id": doc_id, "quote": "a policy", "theme": "ai_governance",
                "evidence_type": "policy_statement",
            }, "2026-01-01T00:00:00+00:00")
            db.add_evidence(conn, {
                "document_id": doc_id, "quote": "an audit", "theme": "ai_governance",
                "evidence_type": "audit_finding",
            }, "2026-01-01T00:00:00+00:00")

            draft = readiness.build(conn)
            self.assertEqual(draft["total_codes"], 2)
            verified = readiness.build(conn, verified_only=True)
            self.assertEqual(verified["total_codes"], 0)

            self.assertTrue(db.set_evidence_verification(
                conn, first, "verified", reviewed_by="vt", now="2026-01-02T00:00:00+00:00"))
            verified = readiness.build(conn, verified_only=True)
            self.assertEqual(verified["total_codes"], 1)
            self.assertEqual(verified["rows"][0]["policy_codes"], 1)
            self.assertEqual(verified["rows"][0]["assurance_codes"], 0)

            paths = readiness.write(conn, Path(tmp) / "exports")
            self.assertIn("human-verified", paths["readiness_md"].read_text(encoding="utf-8"))
            draft_text = paths["readiness_draft_md"].read_text(encoding="utf-8")
            self.assertIn("draft", draft_text.splitlines()[0].lower())
            conn.close()


class QueueGateTests(unittest.TestCase):
    def test_require_approval_hides_new_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "test.sqlite3")
            db.upsert_discovered(conn, [
                _queue_row("https://mod.gov.in/files/a.pdf", 9),
                _queue_row("https://mod.gov.in/files/b.pdf", 3),
            ], "2026-01-01T00:00:00+00:00")
            self.assertEqual(len(db.pending_discovered(conn)), 2)
            self.assertEqual(len(db.pending_discovered(conn, require_approval=True)), 0)

            changed = db.set_queue_decisions(
                conn, approve=True, pattern="a.pdf", min_score=1.0)
            self.assertEqual(changed, 1)
            approved = db.pending_discovered(conn, require_approval=True)
            self.assertEqual([row["url"] for row in approved],
                             ["https://mod.gov.in/files/a.pdf"])
            conn.close()

    def test_reject_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "test.sqlite3")
            db.upsert_discovered(conn, [
                _queue_row("https://mod.gov.in/files/a.pdf"),
                _queue_row("https://mod.gov.in/files/b.pdf"),
            ], "2026-01-01T00:00:00+00:00")
            db.set_queue_decisions(conn, approve=False, pattern="b.pdf")
            summary = db.queue_summary(conn)
            self.assertEqual(summary["new"], 2)
            self.assertEqual(summary["rejected"], 1)
            self.assertEqual(summary["pending"], 1)
            self.assertEqual([r["url"] for r in db.queue_rows(conn, "rejected")],
                             ["https://mod.gov.in/files/b.pdf"])
            self.assertEqual(len(db.queue_rows(conn, "approved")), 0)
            conn.close()

    def test_mine_gate_blocks_unapproved_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _config(root, require_approval=True)
            conn = db.connect(root / "data" / "research_miner.sqlite3")
            db.upsert_discovered(conn, [_queue_row("https://mod.gov.in/files/x.pdf")],
                                 "2026-01-01T00:00:00+00:00")
            conn.close()
            cfg = load_config(path)
            args = cli.build_parser().parse_args(["mine", "--dry-run", "--no-discovered"])
            args.no_discovered = False
            conn = db.connect(cfg.db_path)
            try:
                blocked = [s.url for s in cli.select_sources(cfg, args, conn)]
                self.assertNotIn("https://mod.gov.in/files/x.pdf", blocked)
                db.set_queue_decisions(conn, approve=True)
                urls = [s.url for s in cli.select_sources(cfg, args, conn)]
                self.assertIn("https://mod.gov.in/files/x.pdf", urls)
            finally:
                conn.close()


class SearchTests(unittest.TestCase):
    def test_page_number_and_snippet(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "test.sqlite3")
            text = (
                "[PAGE 1]\nThis report covers the annual review of the ministry.\n"
                "[PAGE 2]\nThe navy reported a major cyber attack on its network.\n"
            )
            db.upsert_document(conn, {
                "url": "https://mod.gov.in/files/r.pdf",
                "title": "Review",
                "status": "collected",
                "extracted_text": text,
                "extracted_chars": len(text),
            })
            self.assertEqual(search.build_index(conn), 1)
            hits = search.search_documents(conn, "cyber attack")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["page_number"], 2)
            self.assertIn("cyber attack", hits[0]["snippet"].lower())
            self.assertEqual(search.search_documents(conn, "missingword"), [])
            conn.close()

    def test_page_of(self):
        text = "[PAGE 1]\nalpha\n[PAGE 2]\nbeta\n"
        self.assertEqual(search.page_of(text, 0), None)
        self.assertEqual(search.page_of(text, text.index("alpha")), 1)
        self.assertEqual(search.page_of(text, text.index("beta")), 2)


class OcrTests(unittest.TestCase):
    def test_empty_scan_needs_ocr(self):
        result = ocr.text_quality("", 10)
        self.assertTrue(result["needs_ocr"])
        self.assertEqual(result["score"], 0.0)

    def test_page_with_numbers_is_not_a_scan(self):
        # A real policy page holds digits, dates and rules. That must not look
        # like a scanned page: the word ratio drops, but the text is clean.
        text = "[PAGE 1]\n" + (
            "Rule 4.2: CERT-In audits 2024-25 shall cover 12 systems. "
            "The entity must report within 6 hours (see 3.1). "
        ) * 10
        result = ocr.text_quality(text, 1)
        self.assertFalse(result["needs_ocr"])
        self.assertGreater(result["letter_ratio"], 0.5)

    def test_readable_text_is_fine(self):
        text = ("The committee reviewed the cyber security plan and the budget "
                "for the next year. ") * 40
        result = ocr.text_quality(text, 1)
        self.assertFalse(result["needs_ocr"])
        self.assertGreater(result["score"], 0.5)

    def test_ocr_available_reports_reason(self):
        ok, message = ocr.ocr_available()
        self.assertIsInstance(ok, bool)
        if not ok:
            self.assertTrue(message)


class QuoteCheckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self._tmp.name) / "data" / "test.sqlite3")
        self.doc_id = db.upsert_document(self.conn, {
            "url": "https://mod.gov.in/files/r.pdf",
            "title": "Review",
            "status": "collected",
            "extracted_text": (
                "[PAGE 1]\nThe audit covered the   budget.\n"
                "[PAGE 2]\nThe navy reported a major cyber attack.\n"
            ),
        })

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def _code(self, quote: str, page=None) -> None:
        db.add_evidence(self.conn, {
            "document_id": self.doc_id, "quote": quote, "page_number": page,
        }, "2026-01-01T00:00:00+00:00")

    def test_pages_split(self):
        pages = verify.pages_of("[PAGE 1]\nalpha\n[PAGE 2]\nbeta")
        self.assertEqual([number for number, _ in pages], [1, 2])
        self.assertIn("beta", pages[1][1])

    def test_good_wrong_and_missing_quotes(self):
        self._code("The audit covered the budget.", 1)   # spacing differs
        self._code("The navy reported a major cyber attack.", 1)  # wrong page
        self._code("This sentence is not in the file.", 2)  # missing
        self._code("The navy reported a major cyber attack.", None)  # page not recorded
        result = verify.check_quotes(self.conn)
        self.assertEqual(result["total"], 4)
        self.assertEqual(result[verify.OK], 2)
        self.assertEqual(result[verify.WRONG_PAGE], 1)
        self.assertEqual(result[verify.MISSING], 1)
        wrong = [p for p in result["problems"] if p["status"] == verify.WRONG_PAGE][0]
        self.assertEqual(wrong["found_page"], 2)

    def test_ladder_keeps_the_five_checks_apart(self):
        self._code("The audit covered the budget.", 1)
        row = verify.ladder(self.conn)[0]
        self.assertTrue(row[verify.TEXT_VERIFIED])
        self.assertTrue(row[verify.PAGE_VERIFIED])
        self.assertFalse(row[verify.CONTEXT_VERIFIED])
        self.assertFalse(row[verify.SOURCE_VERIFIED])
        self.assertFalse(row[verify.RESEARCH_VERIFIED])

        evidence_id = row["evidence_id"]
        db.set_evidence_checks(self.conn, evidence_id, context=True, source=True,
                               reviewed_by="vt", now="2026-01-02T00:00:00+00:00")
        db.set_evidence_verification(
            self.conn, evidence_id, "verified", reviewed_by="vt",
            now="2026-01-02T00:00:00+00:00", relevance="Shows the budget review")
        row = verify.ladder(self.conn)[0]
        self.assertTrue(row[verify.CONTEXT_VERIFIED])
        self.assertTrue(row[verify.SOURCE_VERIFIED])
        self.assertTrue(row[verify.RESEARCH_VERIFIED])
        lines = "\n".join(verify.ladder_lines(verify.ladder(self.conn)))
        self.assertIn("Research verified", lines)

    def test_document_without_text(self):
        empty_id = db.upsert_document(self.conn, {
            "url": "https://mod.gov.in/files/empty.pdf", "title": "Empty",
            "status": "downloaded_no_text", "extracted_text": "",
        })
        db.add_evidence(self.conn, {"document_id": empty_id, "quote": "some words"},
                        "2026-01-01T00:00:00+00:00")
        result = verify.check_quotes(self.conn)
        self.assertEqual(result[verify.NO_TEXT], 1)


class RobotsRuleTests(unittest.TestCase):
    def _allows(self, status: int, ok: bool = True) -> bool:
        result = fetch.FetchResult(
            ok=ok, url="https://files.example.in/robots.txt",
            body=b"", status_code=status,
        )
        with mock.patch.object(fetch, "fetch", return_value=result) as guarded:
            cache = fetch.RobotsCache("test-agent", check_addresses=False)
            allowed = cache.allows("https://files.example.in/a.pdf")[0]
        self.assertTrue(guarded.called, "robots.txt must use the guarded download")
        return allowed

    def test_missing_robots_txt_allows(self):
        # A file host answers 403 for a robots.txt that is not there.
        self.assertTrue(self._allows(403, ok=False))
        self.assertTrue(self._allows(404, ok=False))

    def test_rate_limit_and_server_error_block(self):
        self.assertFalse(self._allows(429, ok=False))
        self.assertFalse(self._allows(503, ok=False))

    def test_failed_robots_request_blocks(self):
        result = fetch.FetchResult(
            ok=False, url="https://files.example.in/robots.txt",
            error="Could not confirm the address that answered for files.example.in.",
        )
        with mock.patch.object(fetch, "fetch", return_value=result):
            cache = fetch.RobotsCache("test-agent", check_addresses=False)
            allowed, reason = cache.allows("https://files.example.in/a.pdf")
        self.assertFalse(allowed)
        self.assertIn("could not be checked", reason)

    def test_robots_redirect_keeps_the_guard(self):
        result = fetch.FetchResult(
            ok=True, url="https://files.example.in/robots.txt", body=b"User-agent: *\n",
            status_code=200,
        )
        with mock.patch.object(fetch, "fetch", return_value=result) as guarded:
            cache = fetch.RobotsCache(
                "test-agent", check_addresses=False, guard=lambda url: (False, "nope")
            )
            cache.allows("https://files.example.in/a.pdf")
        self.assertIs(guarded.call_args.kwargs["guard"], cache.guard)
        self.assertEqual(guarded.call_args.kwargs["max_redirects"], 3)


class CitationSplitTests(unittest.TestCase):
    def test_draft_and_verified_citations_stay_apart(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "test.sqlite3")
            first = db.upsert_document(conn, {
                "url": "https://mod.gov.in/files/a.pdf", "title": "Policy Note",
                "issuer": "Ministry of Defence", "published_date": "2025-01-01",
                "status": "collected", "extracted_text": "policy text",
            })
            second = db.upsert_document(conn, {
                "url": "https://mod.gov.in/files/b.pdf", "title": "Audit Report",
                "issuer": "Ministry of Defence", "published_date": "2024-01-01",
                "status": "collected", "extracted_text": "audit text",
            })
            good = db.add_evidence(conn, {
                "document_id": first, "quote": "alpha policy line", "theme": "ai_governance",
                "evidence_type": "policy_statement", "page_number": 3,
                "research_relevance": "Shows the rule",
            }, "2026-01-01T00:00:00+00:00")
            db.add_evidence(conn, {
                "document_id": second, "quote": "beta audit line", "theme": "assurance_and_audit",
                "evidence_type": "audit_finding",
            }, "2026-01-01T00:00:00+00:00")
            db.set_evidence_verification(
                conn, good, "verified", reviewed_by="vt", now="2026-01-02T00:00:00+00:00")

            paths = cite.write(conn, Path(tmp) / "exports")
            draft = paths["citations_draft"].read_text(encoding="utf-8")
            verified = paths["citations_verified"].read_text(encoding="utf-8")
            bib = paths["references"].read_text(encoding="utf-8")
            self.assertIn("alpha policy line", draft)
            self.assertIn("beta audit line", draft)
            self.assertIn("alpha policy line", verified)
            self.assertNotIn("beta audit line", verified)
            self.assertIn("verified by vt", verified)
            self.assertEqual(bib.count("@techreport"), 1)
            self.assertIn("a.pdf", bib)
            conn.close()


class CollectorProvenanceTests(unittest.TestCase):
    def test_record_keeps_source_and_needs_human_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "test.sqlite3")
            text = (
                "[PAGE 1]\n\nThe Ministry of Defence uses artificial intelligence "
                "for predictive maintenance of aircraft engines across the fleet.\n"
            )
            doc_id = db.upsert_document(conn, {
                "url": "https://mod.gov.in/files/ar.pdf", "title": "Annual Report",
                "issuer": "Ministry of Defence", "status": "collected",
                "extracted_text": text,
            })
            counts = collectors.build_records(
                conn, "2026-01-01T00:00:00+00:00", collector=collectors.MOD_DRDO)
            self.assertGreaterEqual(counts[collectors.MOD_DRDO], 1)
            row = collectors.record_rows(conn, collectors.MOD_DRDO)[0]
            self.assertEqual(row["document_id"], doc_id)
            self.assertEqual(row["page"], 1)
            self.assertEqual(row["source_url"], "https://mod.gov.in/files/ar.pdf")
            self.assertIn("artificial intelligence", row["passage"])
            self.assertEqual(row["confirmation"], "unreviewed")
            self.assertEqual(
                collectors.record_rows(conn, collectors.MOD_DRDO, confirmed_only=True), [])

            self.assertTrue(db.set_record_confirmation(
                conn, row["record_id"], "confirmed", reviewed_by="vt",
                now="2026-01-02T00:00:00+00:00"))
            confirmed = collectors.record_rows(conn, collectors.MOD_DRDO, confirmed_only=True)
            self.assertEqual(len(confirmed), 1)
            self.assertEqual(confirmed[0]["confirmed_by"], "vt")

            # A rebuild replaces the parsed fields but keeps the human decision.
            collectors.build_records(
                conn, "2026-01-03T00:00:00+00:00", collector=collectors.MOD_DRDO)
            self.assertEqual(
                len(collectors.record_rows(conn, collectors.MOD_DRDO, confirmed_only=True)), 1)
            conn.close()


class PeerCheckTests(unittest.TestCase):
    @staticmethod
    def _response(ip):
        from types import SimpleNamespace

        class Sock:
            def getpeername(self):
                return (ip, 443, 0, 0)

        return SimpleNamespace(raw=SimpleNamespace(_connection=SimpleNamespace(sock=Sock())))

    def test_private_peer_is_refused(self):
        ok, reason = safety.check_peer_address(
            self._response("127.0.0.1"), "https://mod.gov.in/a.pdf")
        self.assertFalse(ok)
        self.assertIn("private", reason)

    def test_public_peer_is_allowed(self):
        ok, _ = safety.check_peer_address(
            self._response("93.184.216.34"), "https://mod.gov.in/a.pdf")
        self.assertTrue(ok)

    def test_unknown_peer_fails_closed(self):
        from types import SimpleNamespace
        ok, _ = safety.check_peer_address(
            SimpleNamespace(raw=SimpleNamespace()), "https://mod.gov.in/a.pdf")
        self.assertFalse(ok)

    def test_stream_is_closed_when_size_limit_is_hit(self):
        from types import SimpleNamespace

        class Response:
            status_code = 200
            headers = {"Content-Type": "application/pdf"}

            def __init__(self):
                self.closed = False

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size):
                yield b"a" * 10
                yield b"b" * 10

            def close(self):
                self.closed = True

        response = Response()
        session = SimpleNamespace(get=lambda *args, **kwargs: response)
        result = fetch.fetch(
            "https://mod.gov.in/a.pdf", session, fetch.HostThrottle(0),
            max_bytes=5, allow_private=True,
        )
        self.assertFalse(result.ok)
        self.assertIn("byte limit", result.error)
        self.assertTrue(response.closed)


class DomainSourceTests(unittest.TestCase):
    def test_uncovered_domain_becomes_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(_config(Path(tmp)))
            urls = [source.url for source in cli.domain_sources(cfg)]
            self.assertIn("https://cert-in.org.in/", urls)
            self.assertNotIn("https://mod.gov.in/", urls)


if __name__ == "__main__":
    unittest.main()
