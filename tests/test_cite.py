from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pyminer import cite, db, matrix


def _doc(**overrides) -> dict:
    row = {
        "id": 1, "title": "6310ef527d43_CyberSecurityFrameworkGuideline_for_space.pdf",
        "issuer": "CERT-In", "published_date": "2024-07-01", "document_type": "guideline",
        "url": "https://www.cert-in.org.in/x.pdf", "page_number": 12,
        "evidence_type": "policy_statement", "theme": "space",
        "quote": "The organisation shall review its space assets.",
        "ministry": "", "project": "", "coder": "vt", "notes": "",
    }
    row.update(overrides)
    return row


class CiteTests(unittest.TestCase):
    def test_clean_title_from_file_name(self):
        self.assertEqual(
            cite.clean_title("6310ef527d43_CyberSecurityFrameworkGuideline_for_space.pdf"),
            "Cyber Security Framework Guideline for space",
        )
        self.assertEqual(cite.clean_title("Audit Reports"), "Audit Reports")
        self.assertEqual(cite.clean_title("Microsoft Word - DDTEIL-2026.docx"), "DDTEIL 2026")

    def test_cite_keys_are_short_and_unique_per_document(self):
        rows = [_doc(), _doc(id=2), _doc(id=3, url="https://www.cert-in.org.in/y.pdf",
                                    title="AI_Security_Auditing_Guidelines.pdf")]
        keys = cite.cite_keys(rows)
        self.assertEqual(keys[1], keys[2])
        self.assertNotEqual(keys[1], keys[3])
        self.assertEqual(keys[1], "certin-2024-cybersecurity")
        self.assertEqual(keys[3], "certin-2024-aisecurity")

    def test_shared_title_start_gets_a_longer_key(self):
        rows = [
            _doc(title="Cyber Security Framework Guideline for Space"),
            _doc(id=2, url="https://www.cert-in.org.in/y.pdf",
                 title="Cyber Security Guidelines for Smart City Infrastructure"),
        ]
        keys = cite.cite_keys(rows)
        self.assertEqual(keys[1], "certin-2024-cybersecurity")
        self.assertEqual(keys[2], "certin-2024-cybersecurityguidelines")
        self.assertFalse(keys[2].endswith("-2"))

    def test_reference_has_page_url_and_accessed(self):
        text = cite.reference(_doc(), "2026-12-24")
        self.assertIn("CERT-In (2024)", text)
        self.assertIn("p. 12", text)
        self.assertIn("https://www.cert-in.org.in/x.pdf", text)
        self.assertIn("accessed 2026-12-24", text)

    def test_reference_marks_missing_date(self):
        text = cite.reference(_doc(published_date=""), "2026-12-24")
        self.assertIn("(n.d.)", text)

    def test_markdown_lists_each_code_once(self):
        text = cite.citations_markdown([_doc(), _doc(id=2)], "2026-12-24")
        self.assertIn("## [certin-2024-cybersecurity]", text)
        self.assertEqual(text.count("The organisation shall review"), 2)

    def test_bibtex_one_entry_per_document(self):
        text = cite.bibtex([_doc(), _doc(id=2)], "2026-12-24")
        self.assertEqual(text.count("@techreport{"), 1)
        self.assertIn("urldate = {2026-12-24}", text)
        self.assertIn("title = {Cyber Security Framework Guideline for space}", text)

    def test_empty_sheet_is_clear(self):
        self.assertIn("No evidence codes yet", cite.citations_markdown([], "2026-12-24"))
        self.assertEqual(cite.bibtex([], "2026-12-24"), "")

    def test_write_adds_both_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "t.sqlite3")
            doc_id = db.upsert_document(conn, {
                "url": "https://www.cert-in.org.in/x.pdf", "title": "Guideline",
                "issuer": "CERT-In", "published_date": "2024-07-01", "status": "collected",
            })
            db.add_evidence(conn, {"document_id": doc_id, "quote": "space assets",
                                   "page_number": 12}, "2026-01-01T00:00:00+00:00")
            written = cite.write(conn, Path(tmp) / "exports")
            self.assertTrue(written["citations_draft"].exists())
            self.assertIn(
                "space assets", written["citations_draft"].read_text(encoding="utf-8")[:4000])
            # The code is unreviewed, so the verified file names the missing step.
            verified = written["citations_verified"].read_text(encoding="utf-8")
            self.assertIn("No human-verified codes yet", verified)
            self.assertNotIn("space assets", verified)
            conn.close()


class MatrixTests(unittest.TestCase):
    def _fill(self, conn, doc_id):
        for theme, etype in (("space", "policy_statement"), ("space", "audit_finding"),
                             ("navy", "policy_statement")):
            db.add_evidence(conn, {"document_id": doc_id, "quote": "q", "theme": theme,
                                   "evidence_type": etype}, "2026-01-01T00:00:00+00:00")

    def test_counts_theme_by_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "t.sqlite3")
            doc_id = db.upsert_document(conn, {"url": "https://mod.gov.in/a.pdf",
                                               "title": "A", "status": "collected"})
            self._fill(conn, doc_id)
            table = matrix.counts(conn)
            self.assertEqual(table["total"], 3)
            self.assertEqual(table["themes"], ["navy", "space"])
            self.assertEqual(table["cells"][("space", "policy_statement")], 1)
            self.assertEqual(table["documents"]["space"], 1)
            self.assertEqual(table["document_total"], 1)
            text = matrix.markdown(table)
            self.assertIn("| 3 | 1 |", text)  # total codes, then distinct documents
            self.assertIn("| theme | policy_statement | audit_finding | total | documents |", text)
            conn.close()

    def test_untagged_codes_get_their_own_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "t.sqlite3")
            doc_id = db.upsert_document(conn, {"url": "https://mod.gov.in/a.pdf",
                                               "title": "A", "status": "collected"})
            db.add_evidence(conn, {"document_id": doc_id, "quote": "q"},
                            "2026-01-01T00:00:00+00:00")
            table = matrix.counts(conn)
            self.assertEqual(table["themes"], [matrix.UNTAGGED])
            self.assertEqual(table["types"], [matrix.UNCODED])
            conn.close()

    def test_empty_matrix_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "t.sqlite3")
            self.assertIn("No evidence codes yet", matrix.markdown(matrix.counts(conn)))
            conn.close()


if __name__ == "__main__":
    unittest.main()
