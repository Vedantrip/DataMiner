from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pandas as pd

from . import cite, collectors, db, manifest, matrix, readiness

REGISTER_COLUMNS = (
    "id, source_name, source_type, url, final_url, title, issuer, document_type, "
    "published_date, language, pages, content_type, local_path, sha256, "
    "extracted_chars, text_quality, categories, category_scores, collected_at, status, "
    "duplicate_of, notes"
)


def export_all(conn: sqlite3.Connection, export_dir: Path) -> dict[str, Path]:
    export_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    # Fill a missing title or publication date from the stored first page
    # text before the register and citations are built.
    db.backfill_document_metadata(conn)

    register = pd.read_sql_query(
        f"SELECT {REGISTER_COLUMNS} FROM documents ORDER BY id", conn
    )
    register_path = export_dir / "document_register.csv"
    register.to_csv(register_path, index=False, encoding="utf-8-sig")
    written["register"] = register_path

    text_df = pd.read_sql_query(
        "SELECT id, title, url, published_date, categories, extracted_text "
        "FROM documents ORDER BY id",
        conn,
    )
    text_path = export_dir / "extracted_text.jsonl"
    with text_path.open("w", encoding="utf-8") as f:
        for row in text_df.to_dict(orient="records"):
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    written["text"] = text_path

    long_rows = []
    for row in conn.execute(
        "SELECT id, title, source_name, published_date, categories, category_scores "
        "FROM documents WHERE categories IS NOT NULL AND categories != '[]'"
    ):
        categories = json.loads(row["categories"] or "[]")
        scores = json.loads(row["category_scores"] or "{}")
        for category in categories:
            long_rows.append({
                "document_id": row["id"],
                "category": category,
                "score": scores.get(category, 0),
                "title": row["title"],
                "source_name": row["source_name"],
                "published_date": row["published_date"],
            })
    category_path = export_dir / "documents_by_category.csv"
    pd.DataFrame(
        long_rows, columns=["document_id", "category", "score", "title", "source_name", "published_date"]
    ).sort_values(["category", "score"], ascending=[True, False]).to_csv(
        category_path, index=False, encoding="utf-8-sig"
    )
    written["categories"] = category_path

    quality_path = export_dir / "quality_report.csv"
    pd.DataFrame(db.quality_rows(conn), columns=["id", "title", "url", "issues"]).to_csv(
        quality_path, index=False, encoding="utf-8-sig"
    )
    written["quality"] = quality_path

    sheet_columns = [
        "id", "document_id", "title", "organisation", "published_date",
        "document_type", "url", "page_number", "evidence_type", "ministry",
        "project", "theme", "quote", "research_relevance", "verification_status",
        "coder", "verified_by", "verified_at", "notes", "created_at",
    ]
    sheet_path = export_dir / "coding_sheet.csv"
    pd.DataFrame(db.coding_sheet(conn), columns=sheet_columns).to_csv(
        sheet_path, index=False, encoding="utf-8-sig"
    )
    written["coding_sheet"] = sheet_path

    # The final dataset holds human-verified codes only. Unreviewed and
    # rejected codes stay in the coding sheet for audit.
    final_path = export_dir / "final_evidence.csv"
    final_columns = [
        "id", "document_id", "title", "organisation", "published_date",
        "document_type", "url", "page_number", "evidence_type", "theme",
        "quote", "research_relevance", "verified_by", "verified_at",
    ]
    pd.DataFrame(db.final_evidence(conn), columns=final_columns).to_csv(
        final_path, index=False, encoding="utf-8-sig"
    )
    written["final_evidence"] = final_path

    for collector, name in (
        (collectors.CERT_IN, "certin_advisories"),
        (collectors.CAG, "cag_audit_findings"),
        (collectors.MOD_DRDO, "mod_drdo_ai"),
        (collectors.SANSAD, "sansad_qa"),
    ):
        columns = collectors.column_names(collector)
        # Every candidate record keeps its document, passage, page and URL.
        # Only human-confirmed records go to the final-analysis file.
        path = export_dir / f"{name}.csv"
        pd.DataFrame(
            collectors.record_rows(conn, collector), columns=columns
        ).to_csv(path, index=False, encoding="utf-8-sig")
        written[name] = path

        confirmed_path = export_dir / f"{name}_confirmed.csv"
        pd.DataFrame(
            collectors.record_rows(conn, collector, confirmed_only=True),
            columns=columns,
        ).to_csv(confirmed_path, index=False, encoding="utf-8-sig")
        written[f"{name}_confirmed"] = confirmed_path

    written.update(cite.write(conn, export_dir))
    written.update(matrix.write(conn, export_dir))
    written.update(readiness.write(conn, export_dir))
    written.update(manifest.write(conn, export_dir))

    summary_path = export_dir / "summary.json"
    summary_path.write_text(
        json.dumps(db.summary_rows(conn), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    written["summary"] = summary_path
    return written
