from __future__ import annotations

import re
import sqlite3

PAGE_RE = re.compile(r"\[PAGE (\d+)\]")

FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    doc_id UNINDEXED,
    title,
    url,
    body,
    tokenize = 'unicode61 remove_diacritics 2'
);
"""


def _terms(query: str) -> list[str]:
    return [term for term in re.split(r"[^\w\u0900-\u097f]+", query.lower()) if term]


def build_index(conn: sqlite3.Connection) -> int:
    """Rebuild the full-text index from stored documents."""
    try:
        conn.executescript(FTS_SCHEMA)
        conn.execute("DELETE FROM documents_fts")
        count = 0
        for row in conn.execute(
            "SELECT id, title, url, extracted_text FROM documents "
            "WHERE COALESCE(extracted_text, '') != ''"
        ):
            conn.execute(
                "INSERT INTO documents_fts (doc_id, title, url, body) VALUES (?, ?, ?, ?)",
                (row["id"], row["title"] or "", row["url"] or "", row["extracted_text"]),
            )
            count += 1
        conn.commit()
        return count
    except sqlite3.OperationalError as exc:
        raise RuntimeError(f"SQLite FTS5 is not available: {exc}") from exc


def _match_query(query: str) -> str:
    terms = _terms(query)
    return " AND ".join(f'"{term}"' for term in terms)


def page_of(text: str, position: int) -> int | None:
    page = None
    for match in PAGE_RE.finditer(text, 0, position):
        page = int(match.group(1))
    return page


def first_hit(text: str, terms: list[str]) -> tuple[int, str]:
    lowered = text.lower()
    best = (-1, "")
    for term in terms:
        found = lowered.find(term)
        if found >= 0 and (best[0] < 0 or found < best[0]):
            best = (found, term)
    return best


def snippet_around(text: str, position: int, term: str, width: int = 220) -> str:
    if position < 0:
        return ""
    start = max(0, position - width // 2)
    end = min(len(text), position + len(term) + width // 2)
    piece = " ".join(text[start:end].split())
    return f"…{piece}…" if start > 0 or end < len(text) else piece


def search_documents(conn: sqlite3.Connection, query: str, limit: int = 20) -> list[dict]:
    """Search the index. Each hit carries a text snippet and a page number."""
    match = _match_query(query)
    if not match:
        return []
    try:
        rows = conn.execute(
            "SELECT f.doc_id AS id, d.title, d.source_name, d.published_date, d.document_type, "
            "d.url, d.status, d.extracted_chars, d.language, d.extracted_text "
            "FROM documents_fts f JOIN documents d ON d.id = f.doc_id "
            "WHERE documents_fts MATCH ? ORDER BY bm25(documents_fts) LIMIT ?",
            (match, int(limit)),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    terms = _terms(query)
    hits = []
    for row in rows:
        text = row["extracted_text"] or ""
        position, term = first_hit(text, terms)
        hit = {key: row[key] for key in row.keys() if key != "extracted_text"}
        hit["snippet"] = snippet_around(text, position, term)
        hit["page_number"] = page_of(text, position) if position >= 0 else None
        hits.append(hit)
    return hits
