from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from pyminer import collectors, db, export

CERTIN_TEXT = """CERT-In Advisory CIAD-2024-0073
Original Release Date: 12 March 2024
Software Affected: Windows 10, Windows 11
Vulnerability Type: Remote Code Execution
Description: A remote attacker could run code on the target system.
Solution: Apply the update from the vendor and restart the system.
"""

CAG_TEXT = """Report of the Comptroller and Auditor General of India
for the period ended March 2024
Government of Kerala
The Department did not reconcile its receipt figures with the Accountant General.
[PAGE 1]
Recommendation 1
Government may ensure strict adherence to the quarterly reconciliation circular.
[PAGE 2]
Recommendation 2
Government may direct the Department to complete validation controls in the database.
"""


class CertInTests(unittest.TestCase):
    def test_fields(self):
        row = collectors.parse_certin(CERTIN_TEXT, "Advisory", "https://cert-in.org.in/a")
        self.assertEqual(row["advisory_number"], "CIAD-2024-0073")
        self.assertEqual(row["advisory_date"], "2024-03-12")
        self.assertIn("Windows 10", row["affected_technology"])
        self.assertIn("remote code execution", row["category"].lower())
        self.assertIn("Apply the update", row["recommended_action"])

    def test_missing_labels_still_returns_the_number(self):
        row = collectors.parse_certin("Advisory CIAD-2023-0001 about phishing", "", "")
        self.assertEqual(row["advisory_number"], "CIAD-2023-0001")
        self.assertEqual(row["category"], "phishing")

    def test_index_page_is_not_one_advisory(self):
        self.assertIsNone(collectors.parse_certin(
            "CERT-In Advisory CIAD-2003-0017\n(November 12, 2003)\nBuffer Overrun\n"
            "CERT-In Advisory CIAD-2003-0016\n(October 17, 2003)\nMultiple Vulnerabilities\n",
            "Advisories", "https://cert-in.org.in/list",
        ))

    def test_index_page_gives_one_row_per_advisory(self):
        text = (
            "CERT-In Advisory CIAD-2003-0017\n(November 12, 2003)\n"
            "Buffer Overrun in the Workstation Service\n"
            "CERT-In Advisory CIAD-2003-0016\n(October 17, 2003)\n"
            "Multiple Vulnerabilities in Microsoft Windows Systems\n"
        )
        rows = collectors.parse_certin_index(text, "https://cert-in.org.in/list")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["advisory_number"], "CIAD-2003-0017")
        self.assertEqual(rows[0]["advisory_date"], "2003-11-12")
        self.assertIn("Buffer Overrun", rows[0]["title"])
        self.assertEqual(rows[1]["advisory_number"], "CIAD-2003-0016")


class CagTests(unittest.TestCase):
    def test_one_row_per_recommendation(self):
        rows = collectors.parse_cag(CAG_TEXT, "Report on State Revenues", "https://cag.gov.in/r")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["page"], 1)
        self.assertEqual(rows[1]["page"], 2)
        self.assertIn("strict adherence", rows[0]["recommendation"])
        self.assertIn("validation controls", rows[1]["recommendation"])
        self.assertTrue(rows[0]["department"])
        self.assertIn("March 2024", rows[0]["audit_period"])

    def test_report_without_recommendations_gives_nothing(self):
        self.assertEqual(collectors.parse_cag("A plain report.", "T", "u"), [])


class ModDrdoTests(unittest.TestCase):
    def test_ai_paragraphs_become_rows(self):
        text = (
            "[PAGE 4]\nThe project applies machine learning to satellite imagery "
            "for intelligence gathering at the eastern command. It was reviewed in 2024.\n\n"
            "[PAGE 5]\nThe budget for stores was discussed.\n\n"
            "[PAGE 6]\nProject NETRA uses artificial intelligence for surveillance of debris.\n"
        )
        rows = collectors.parse_mod_drdo(
            text, "Annual Report 2024", "https://mod.gov.in/a.pdf",
            issuer="Ministry of Defence", published="2024-05-01",
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["page"], 4)
        self.assertEqual(rows[0]["year"], "2024")
        self.assertEqual(rows[0]["application_area"], "intelligence and reconnaissance")
        self.assertEqual(rows[1]["ai_project"], "Project NETRA")
        self.assertTrue(rows[1]["quote"])


class SansadTests(unittest.TestCase):
    def _sheet(self, root: Path) -> Path:
        path = root / "sansad.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(collectors.SANSAD_FIELDS))
            writer.writeheader()
            writer.writerow({
                "house": "ls", "session": "18", "question_number": "1234",
                "date": "2024-07-02", "ministry": "Ministry of Defence",
                "member": "A Member", "subject": "Use of artificial intelligence",
                "question_text": "Will the Minister state the use of AI in defence?",
                "answer_text": "DRDO is developing AI based surveillance systems.",
                "source_url": "https://sansad.in/ls/questions/1234",
            })
        return path

    def test_csv_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = collectors.read_sansad_csv(self._sheet(root))
            self.assertEqual(len(rows), 1)
            conn = db.connect(root / "data" / "test.sqlite3")
            stored = collectors.import_sansad(conn, rows, "2026-01-01T00:00:00+00:00")
            self.assertEqual(stored, 1)
            document = conn.execute(
                "SELECT title, document_type, extracted_text FROM documents"
            ).fetchone()
            self.assertEqual(document["document_type"], "parliamentary_qa")
            self.assertIn("Answer:", document["extracted_text"])
            records = collectors.record_rows(conn, collectors.SANSAD)
            self.assertEqual(records[0]["question_number"], "1234")
            conn.close()

    def test_missing_column_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.csv"
            path.write_text("house,question_number\nls,1\n", encoding="utf-8")
            with self.assertRaises(ValueError) as context:
                collectors.read_sansad_csv(path)
            self.assertIn("missing", str(context.exception).lower())

    def test_template_has_all_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = collectors.sansad_template(Path(tmp) / "template.csv")
            header = path.read_text(encoding="utf-8-sig").strip().split(",")
            self.assertEqual(header, list(collectors.SANSAD_FIELDS))


class BuildRecordsTests(unittest.TestCase):
    def test_certin_document_becomes_a_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "data" / "test.sqlite3")
            db.upsert_document(conn, {
                "url": "https://www.cert-in.org.in/s2cMainServlet?pageid=PUBADVLIST",
                "title": "CERT-In advisory",
                "issuer": "CERT-In",
                "status": "collected",
                "extracted_text": CERTIN_TEXT,
                "extracted_chars": len(CERTIN_TEXT),
            })
            counts = collectors.build_records(conn, "2026-01-01T00:00:00+00:00")
            self.assertEqual(counts[collectors.CERT_IN], 1)
            rows = collectors.record_rows(conn, collectors.CERT_IN)
            self.assertEqual(rows[0]["advisory_number"], "CIAD-2024-0073")
            self.assertEqual(
                len(conn.execute("SELECT * FROM source_records").fetchall()), 1
            )
            conn.close()


class EvidenceFieldTests(unittest.TestCase):
    def _conn(self):
        self._tmp = tempfile.TemporaryDirectory()
        conn = db.connect(Path(self._tmp.name) / "data" / "test.sqlite3")
        doc_id = db.upsert_document(conn, {
            "url": "https://cert-in.org.in/a",
            "title": "Advisory",
            "issuer": "CERT-In",
            "published_date": "2024-03-12",
            "status": "collected",
            "extracted_text": "[PAGE 1]\nApply the update.",
        })
        return conn, doc_id

    def tearDown(self):
        self._tmp.cleanup()

    def test_document_details_are_copied(self):
        conn, doc_id = self._conn()
        db.add_evidence(conn, {
            "document_id": doc_id, "quote": "Apply the update.", "page_number": 1,
            "evidence_type": "policy_statement",
        }, "2026-01-01T00:00:00+00:00")
        row = conn.execute("SELECT * FROM evidence").fetchone()
        self.assertEqual(row["organisation"], "CERT-In")
        self.assertEqual(row["publication_date"], "2024-03-12")
        self.assertEqual(row["verification_status"], "unreviewed")
        self.assertEqual(db.final_evidence(conn), [])
        conn.close()

    def test_verification_gate(self):
        conn, doc_id = self._conn()
        evidence_id = db.add_evidence(conn, {
            "document_id": doc_id, "quote": "Apply the update.", "page_number": 1,
        }, "2026-01-01T00:00:00+00:00")
        db.set_evidence_verification(
            conn, evidence_id, "verified", reviewed_by="vt",
            now="2026-01-02T00:00:00+00:00",
            relevance="Shows the response duty for a known vulnerability.",
        )
        final = db.final_evidence(conn)
        self.assertEqual(len(final), 1)
        self.assertEqual(final[0]["verified_by"], "vt")
        self.assertIn("response duty", final[0]["research_relevance"])
        with self.assertRaises(ValueError):
            db.set_evidence_verification(conn, evidence_id, "looks-fine")
        conn.close()

    def test_export_writes_final_dataset_and_manifest(self):
        conn, doc_id = self._conn()
        evidence_id = db.add_evidence(conn, {
            "document_id": doc_id, "quote": "Apply the update.", "page_number": 1,
        }, "2026-01-01T00:00:00+00:00")
        db.set_evidence_verification(conn, evidence_id, "verified", reviewed_by="vt",
                                     now="2026-01-02T00:00:00+00:00")
        written = export.export_all(conn, Path(self._tmp.name) / "exports")
        self.assertTrue(written["final_evidence"].exists())
        self.assertTrue(written["manifest"].exists())
        self.assertTrue(written["certin_advisories"].exists())
        self.assertTrue(written["run_manifest"].exists())
        manifest = json.loads(written["run_manifest"].read_text(encoding="utf-8"))
        self.assertEqual(manifest["verification"]["verified"], 1)
        conn.close()


if __name__ == "__main__":
    unittest.main()
