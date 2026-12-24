from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pyminer import cli
from pyminer.fetch import FetchResult

BODY = b"<html><head><title>Same file</title></head><body><p>Cyber policy text.</p></body></html>"


def fake_fetch(url, session, throttle, **_kwargs):
    return FetchResult(
        ok=True,
        url=url,
        final_url=url,
        body=BODY,
        content_type="text/html",
        status_code=200,
    )


class DuplicateTests(unittest.TestCase):
    def test_second_copy_writes_no_file_and_no_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "sources.json"
            config_path.write_text(
                json.dumps({
                    "settings": {"workers": 2, "delay_seconds": 0},
                    "allowed_domains": ["mod.gov.in"],
                    "sources": [
                        {"source_name": "Copy A", "url": "https://mod.gov.in/a.html"},
                        {"source_name": "Copy B", "url": "https://mod.gov.in/b.html"},
                    ],
                }),
                encoding="utf-8",
            )
            with mock.patch.object(cli, "fetch", side_effect=fake_fetch), \
                    mock.patch.object(cli.RobotsCache, "allows", return_value=(True, "")):
                code = cli.main(["mine", "--config", str(config_path), "--workers", "2"])
            self.assertEqual(code, 0)

            raw_files = list((root / "data" / "raw").iterdir())
            self.assertEqual(len(raw_files), 1, "only one copy of the content should be stored")

            conn = sqlite3.connect(root / "data" / "research_miner.sqlite3")
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, url, status, extracted_text, extracted_chars, local_path, duplicate_of "
                "FROM documents ORDER BY id"
            ).fetchall()
            conn.close()

            self.assertEqual(len(rows), 2)
            stored = [row for row in rows if row["status"] == "collected"]
            duplicates = [row for row in rows if row["status"] == "duplicate"]
            self.assertEqual(len(stored), 1)
            self.assertEqual(len(duplicates), 1)

            # The stored copy keeps its text and its file.
            self.assertTrue(stored[0]["extracted_text"])
            self.assertTrue(stored[0]["local_path"])

            # The duplicate has no second copy and points at the stored one.
            duplicate = duplicates[0]
            self.assertEqual(duplicate["extracted_text"], "")
            self.assertEqual(duplicate["extracted_chars"], 0)
            self.assertEqual(duplicate["local_path"], "")
            self.assertEqual(duplicate["duplicate_of"], stored[0]["id"])


if __name__ == "__main__":
    unittest.main()
