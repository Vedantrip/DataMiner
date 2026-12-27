"""Reproducibility record for a dataset.

Every export writes the software version, the collection time, each source URL,
the file hash and the extraction status. A reader can then rebuild and check
the same set of documents.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import __version__, db

MANIFEST_COLUMNS = (
    "document_id", "url", "final_url", "sha256", "collection_date",
    "extraction_status", "pages", "extracted_chars", "software_version",
)


def write(conn: sqlite3.Connection, export_dir: Path) -> dict[str, Path]:
    export_dir.mkdir(parents=True, exist_ok=True)

    rows = [
        {
            "document_id": row["id"],
            "url": row["url"] or "",
            "final_url": row["final_url"] or "",
            "sha256": row["sha256"] or "",
            "collection_date": row["collected_at"] or "",
            "extraction_status": row["status"] or "",
            "pages": row["pages"] or 0,
            "extracted_chars": row["extracted_chars"] or 0,
            "software_version": __version__,
        }
        for row in conn.execute(
            "SELECT id, url, final_url, sha256, collected_at, status, pages, "
            "extracted_chars FROM documents ORDER BY id"
        )
    ]
    csv_path = export_dir / "manifest.csv"
    pd.DataFrame(rows, columns=list(MANIFEST_COLUMNS)).to_csv(
        csv_path, index=False, encoding="utf-8-sig"
    )

    summary = db.summary_rows(conn)
    record = {
        "software_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "documents": summary["documents"],
        "unique_files": summary["unique_files"],
        "characters": summary["characters"],
        "extraction_status": summary["by_status"],
        "evidence_codes": summary["evidence"],
        "verification": db.evidence_status_counts(conn),
        "collection_runs": summary["runs"],
        "checks": {
            "allowed_domains": "sources.json",
            "quote_check": "miner.py verify",
            "final_dataset": "only codes with verification_status = verified",
        },
    }
    json_path = export_dir / "run_manifest.json"
    json_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"manifest": csv_path, "run_manifest": json_path}
