from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

from . import db

UNTAGGED = "(untagged)"
UNCODED = "uncoded"


def counts(conn: sqlite3.Connection) -> dict:
    """Count codes per theme and evidence type."""
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT COALESCE(NULLIF(theme, ''), ?) AS theme, "
            "COALESCE(NULLIF(evidence_type, ''), ?) AS evidence_type, "
            "COUNT(*) AS count, COUNT(DISTINCT document_id) AS documents "
            "FROM evidence GROUP BY 1, 2 ORDER BY 1, 2",
            (UNTAGGED, UNCODED),
        )
    ]
    types = [name for name in db.EVIDENCE_TYPES]
    themes: list[str] = []
    cells: dict[tuple[str, str], int] = {}
    documents: dict[str, int] = {}
    for row in rows:
        theme = row["theme"]
        if theme not in themes:
            themes.append(theme)
        cells[(theme, row["evidence_type"])] = row["count"]
        documents[theme] = max(documents.get(theme, 0), row["documents"])
    used = [name for name in types if any(name == key[1] for key in cells)]
    extra = sorted({key[1] for key in cells} - set(types))
    document_total = conn.execute(
        "SELECT COUNT(DISTINCT document_id) FROM evidence"
    ).fetchone()[0]
    return {
        "themes": themes,
        "types": used + extra,
        "cells": cells,
        "documents": documents,
        "document_total": int(document_total or 0),
        "total": sum(cells.values()),
    }


def rows(table: dict) -> list[dict]:
    out = []
    for theme in table["themes"]:
        row = {"theme": theme}
        for name in table["types"]:
            row[name] = table["cells"].get((theme, name), 0)
        row["total"] = sum(row[name] for name in table["types"])
        row["documents"] = table["documents"].get(theme, 0)
        out.append(row)
    return out


def markdown(table: dict) -> str:
    if not table["total"]:
        return "# Evidence matrix\n\nNo evidence codes yet.\n"
    headings = ["theme"] + table["types"] + ["total", "documents"]
    lines = [
        "# Evidence matrix",
        "",
        "Codes per theme and evidence type. A theme with few codes is thin evidence.",
        "",
        "| " + " | ".join(headings) + " |",
        "| " + " | ".join(["---"] * len(headings)) + " |",
    ]
    for row in rows(table):
        lines.append("| " + " | ".join(str(row[name]) for name in headings) + " |")
    totals = {
        name: sum(row[name] for row in rows(table)) for name in table["types"]
    }
    lines.append(
        "| " + " | ".join(["total"] + [str(totals[name]) for name in table["types"]]
                          + [str(table["total"]),
                             str(table.get("document_total", len(table["documents"])))]) + " |"
    )
    return "\n".join(lines) + "\n"


def write(conn: sqlite3.Connection, export_dir: Path) -> dict[str, Path]:
    export_dir.mkdir(parents=True, exist_ok=True)
    table = counts(conn)
    headings = ["theme"] + table["types"] + ["total", "documents"]

    csv_path = export_dir / "evidence_matrix.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headings)
        writer.writeheader()
        writer.writerows(rows(table))

    md_path = export_dir / "evidence_matrix.md"
    md_path.write_text(markdown(table), encoding="utf-8")
    return {"matrix": csv_path, "matrix_md": md_path}
