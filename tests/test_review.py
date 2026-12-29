from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from pyminer import db, review


def _request(url: str, *, method: str = "GET", payload=None) -> tuple[int, bytes]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "data" / "test.sqlite3"
        self.conn = db.connect(self.db_path)
        self.doc_id = db.upsert_document(self.conn, {
            "url": "https://mod.gov.in/files/r.pdf",
            "title": "Annual Review",
            "issuer": "MoD",
            "status": "collected",
            "extracted_text": "[PAGE 3]\nThe navy reported a major cyber attack.\n",
            "extracted_chars": 51,
        })
        self.conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def test_add_list_delete(self):
        conn = db.connect(self.db_path)
        evidence_id = db.add_evidence(conn, {
            "document_id": self.doc_id,
            "page_number": "3",
            "quote": "major cyber attack",
            "evidence_type": "reported_incident",
            "ministry": "MoD",
            "coder": "vt",
        }, "2026-01-01T00:00:00+00:00")
        rows = db.list_evidence(conn, self.doc_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["page_number"], 3)
        self.assertEqual(rows[0]["evidence_type"], "reported_incident")
        self.assertTrue(db.delete_evidence(conn, evidence_id))
        self.assertEqual(db.list_evidence(conn, self.doc_id), [])
        self.assertFalse(db.delete_evidence(conn, evidence_id))
        conn.close()

    def test_quote_and_document_are_required(self):
        conn = db.connect(self.db_path)
        with self.assertRaises(ValueError):
            db.add_evidence(conn, {"document_id": self.doc_id, "quote": "  "},
                            "2026-01-01T00:00:00+00:00")
        with self.assertRaises(ValueError):
            db.add_evidence(conn, {"document_id": 999, "quote": "text"},
                            "2026-01-01T00:00:00+00:00")
        conn.close()

    def test_coding_sheet_join(self):
        conn = db.connect(self.db_path)
        db.add_evidence(conn, {
            "document_id": self.doc_id, "quote": "cyber attack",
            "evidence_type": "reported_incident", "theme": "navy",
        }, "2026-01-01T00:00:00+00:00")
        rows = db.coding_sheet(conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Annual Review")
        self.assertEqual(rows[0]["issuer"], "MoD")
        conn.close()

    def test_list_documents_uncoded_filter(self):
        conn = db.connect(self.db_path)
        self.assertEqual(len(db.list_documents(conn)), 1)
        db.add_evidence(conn, {"document_id": self.doc_id, "quote": "cyber attack"},
                        "2026-01-01T00:00:00+00:00")
        self.assertEqual(db.list_documents(conn, only_uncoded=True), [])
        conn.close()


class ReviewServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "data" / "test.sqlite3"
        conn = db.connect(self.db_path)
        self.doc_id = db.upsert_document(conn, {
            "url": "https://mod.gov.in/files/r.pdf",
            "title": "Annual Review",
            "issuer": "MoD",
            "status": "collected",
            "extracted_text": "[PAGE 2]\nA cyber attack hit the network.\n",
            "extracted_chars": 42,
        })
        conn.close()
        self.server = review.make_server(self.db_path, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base = f"http://{host}:{port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def test_home_page_is_html(self):
        status, body = _request(self.base + "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Evidence review", body)

    def test_documents_endpoint(self):
        status, body = _request(self.base + "/api/documents")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["documents"], 1)
        self.assertEqual(data["items"][0]["evidence_count"], 0)

    def test_document_and_evidence_round_trip(self):
        status, body = _request(self.base + f"/api/documents/{self.doc_id}")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["document"]["title"], "Annual Review")

        status, body = _request(self.base + "/api/evidence", method="POST", payload={
            "document_id": self.doc_id, "quote": "cyber attack",
            "page_number": 2, "evidence_type": "reported_incident",
        })
        self.assertEqual(status, 201)
        evidence_id = json.loads(body)["id"]

        status, body = _request(self.base + f"/api/documents/{self.doc_id}")
        self.assertEqual(len(json.loads(body)["evidence"]), 1)

        with urllib.request.urlopen(self.base + "/api/coding-sheet.csv", timeout=10) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("coding_sheet.csv", response.headers.get("Content-Disposition", ""))
            body = response.read()
        self.assertIn("cyber attack", body.decode("utf-8-sig"))

        status, _ = _request(self.base + f"/api/evidence/{evidence_id}", method="DELETE")
        self.assertEqual(status, 200)
        status, _ = _request(self.base + f"/api/evidence/{evidence_id}", method="DELETE")
        self.assertEqual(status, 404)

    def test_verify_and_reject_endpoint(self):
        status, body = _request(self.base + "/api/evidence", method="POST", payload={
            "document_id": self.doc_id, "quote": "cyber attack",
            "page_number": 2, "evidence_type": "reported_incident",
        })
        self.assertEqual(status, 201)
        evidence_id = json.loads(body)["id"]
        url = self.base + f"/api/evidence/{evidence_id}/verification"

        # A named human reviewer is required, so a blank name fails.
        status, _ = _request(url, method="POST", payload={"status": "verified", "by": ""})
        self.assertEqual(status, 400)

        status, body = _request(url, method="POST", payload={"status": "verified", "by": "vt"})
        self.assertEqual(status, 200)
        status, body = _request(self.base + f"/api/documents/{self.doc_id}")
        code = json.loads(body)["evidence"][0]
        self.assertEqual(code["verification_status"], "verified")
        self.assertEqual(code["verified_by"], "vt")

        status, body = _request(url, method="POST", payload={"status": "rejected", "by": "vt"})
        self.assertEqual(status, 200)
        status, body = _request(self.base + f"/api/documents/{self.doc_id}")
        self.assertEqual(json.loads(body)["evidence"][0]["verification_status"], "rejected")

        status, _ = _request(url, method="POST", payload={"status": "maybe", "by": "vt"})
        self.assertEqual(status, 400)

    def test_bad_evidence_returns_400(self):
        status, _ = _request(self.base + "/api/evidence", method="POST", payload={
            "document_id": self.doc_id, "quote": "",
        })
        self.assertEqual(status, 400)

    def test_unknown_document_returns_404(self):
        status, _ = _request(self.base + "/api/documents/999")
        self.assertEqual(status, 404)


class DashboardReviewTests(unittest.TestCase):
    """The review screen must load from the dashboard, on the same port."""

    def setUp(self):
        from pyminer import dashboard

        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "data" / "test.sqlite3"
        conn = db.connect(self.db_path)
        self.doc_id = db.upsert_document(conn, {
            "url": "https://mod.gov.in/files/r.pdf",
            "title": "Annual Review",
            "issuer": "MoD",
            "status": "collected",
            "extracted_text": "[PAGE 1]\nA cyber attack hit the network.\n",
            "extracted_chars": 39,
        })
        conn.close()
        self.server = dashboard.make_server(self.db_path, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base = f"http://{host}:{port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def test_review_page_and_verify_share_the_dashboard_port(self):
        status, body = _request(self.base + "/review")
        self.assertEqual(status, 200)
        self.assertIn(b"Evidence review", body)

        status, body = _request(self.base + "/api/documents")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["documents"], 1)

        status, body = _request(self.base + "/api/evidence", method="POST", payload={
            "document_id": self.doc_id, "quote": "cyber attack",
            "evidence_type": "reported_incident", "coder": "vt",
        })
        self.assertEqual(status, 201)
        evidence_id = json.loads(body)["id"]

        status, _ = _request(
            self.base + f"/api/evidence/{evidence_id}/verification",
            method="POST", payload={"status": "verified", "by": "vt"},
        )
        self.assertEqual(status, 200)

        # Unknown paths fall through to the review handler, not the dashboard.
        status, _ = _request(self.base + "/api/unknown")
        self.assertEqual(status, 404)

    def test_serve_builds_the_search_index_when_missing(self):
        from pyminer import dashboard

        self.assertEqual(dashboard.ensure_search_index(self.db_path), 1)
        status, body = _request(self.base + "/api/documents?q=cyber")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["items"][0]["title"], "Annual Review")


if __name__ == "__main__":
    unittest.main()
