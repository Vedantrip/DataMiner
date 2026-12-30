from __future__ import annotations

import sqlite3
from pathlib import Path

VERIFICATION_STATUSES = ("unreviewed", "verified", "rejected")

# A structured record from a collector is a candidate until a named human
# confirms it. Only confirmed records belong in the final analysis.
RECORD_CONFIRMATIONS = ("unreviewed", "confirmed", "rejected")

EVIDENCE_TYPES = (
    "reported_incident",
    "controlled_demonstration",
    "policy_statement",
    "capability_announcement",
    "procurement_record",
    "audit_finding",
    "budget_figure",
    "other",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_name TEXT,
    source_type TEXT,
    url TEXT UNIQUE,
    final_url TEXT,
    title TEXT,
    issuer TEXT,
    document_type TEXT,
    published_date TEXT,
    content_type TEXT,
    language TEXT,
    pages INTEGER,
    local_path TEXT,
    sha256 TEXT,
    extracted_chars INTEGER,
    text_quality REAL,
    categories TEXT,
    category_scores TEXT,
    keyword_hits TEXT,
    extracted_text TEXT,
    collected_at TEXT,
    status TEXT,
    duplicate_of INTEGER,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS discovered_urls (
    url TEXT PRIMARY KEY,
    host TEXT,
    source_name TEXT,
    found_via TEXT,
    title TEXT,
    score REAL,
    first_seen TEXT,
    last_seen TEXT,
    status TEXT DEFAULT 'new',
    approved INTEGER
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL,
    page_number INTEGER,
    quote TEXT NOT NULL,
    evidence_type TEXT,
    ministry TEXT,
    project TEXT,
    theme TEXT,
    coder TEXT,
    notes TEXT,
    created_at TEXT,
    updated_at TEXT,
    FOREIGN KEY (document_id) REFERENCES documents (id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS source_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collector TEXT NOT NULL,
    record_key TEXT NOT NULL,
    document_id INTEGER,
    url TEXT,
    fields TEXT NOT NULL DEFAULT '{}',
    created_at TEXT,
    UNIQUE (collector, record_key)
);
CREATE TABLE IF NOT EXISTS collection_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT,
    finished_at TEXT,
    sources_selected INTEGER,
    collected INTEGER,
    duplicates INTEGER,
    skipped INTEGER,
    failed INTEGER,
    workers INTEGER,
    notes TEXT
);
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_documents_source ON documents(source_name);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
CREATE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);
CREATE INDEX IF NOT EXISTS idx_documents_collected ON documents(collected_at);
CREATE INDEX IF NOT EXISTS idx_discovered_status ON discovered_urls(status);
CREATE INDEX IF NOT EXISTS idx_discovered_host ON discovered_urls(host);
CREATE INDEX IF NOT EXISTS idx_evidence_document ON evidence(document_id);
CREATE INDEX IF NOT EXISTS idx_evidence_type ON evidence(evidence_type);
CREATE INDEX IF NOT EXISTS idx_evidence_verification ON evidence(verification_status);
CREATE INDEX IF NOT EXISTS idx_source_records_collector ON source_records(collector);
"""

# Columns added after earlier versions. Existing databases get them on open.
COLUMNS = {
    "issuer": ("documents", "TEXT"),
    "document_type": ("documents", "TEXT"),
    "language": ("documents", "TEXT"),
    "pages": ("documents", "INTEGER"),
    "category_scores": ("documents", "TEXT"),
    "duplicate_of": ("documents", "INTEGER"),
    "text_quality": ("documents", "REAL"),
    "approved": ("discovered_urls", "INTEGER"),
    "publication_date": ("evidence", "TEXT"),
    "organisation": ("evidence", "TEXT"),
    "verification_status": ("evidence", "TEXT DEFAULT 'unreviewed'"),
    "research_relevance": ("evidence", "TEXT"),
    "verified_at": ("evidence", "TEXT"),
    "verified_by": ("evidence", "TEXT"),
    # Quote checks are separate from the reading. A quote can sit in the text
    # and on the page, yet a human has not checked its context or the source.
    "context_verified": ("evidence", "INTEGER DEFAULT 0"),
    "source_verified": ("evidence", "INTEGER DEFAULT 0"),
    "collector": ("documents", "TEXT"),
    "software_version": ("collection_runs", "TEXT"),
    "confirmation": ("source_records", "TEXT DEFAULT 'unreviewed'"),
    "confirmed_by": ("source_records", "TEXT"),
    "confirmed_at": ("source_records", "TEXT"),
}

RECORD_FIELDS = (
    "source_name", "source_type", "url", "final_url", "title", "issuer",
    "document_type", "published_date", "content_type", "language", "pages",
    "local_path", "sha256", "extracted_chars", "text_quality", "categories",
    "category_scores", "keyword_hits", "extracted_text", "collected_at",
    "status", "duplicate_of", "notes",
)

# Statuses that mean the file was stored. needs_ocr is stored, with text to review.
DONE_STATUSES = {"collected", "downloaded_no_text", "needs_ocr", "duplicate"}


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.executescript(INDEXES)
    conn.commit()
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    for column, (table, sql_type) in COLUMNS.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
    conn.commit()


def upsert_document(conn: sqlite3.Connection, record: dict) -> int:
    values = {key: record.get(key) for key in RECORD_FIELDS}
    placeholders = ", ".join(f":{key}" for key in RECORD_FIELDS)
    updates = ", ".join(f"{key}=excluded.{key}" for key in RECORD_FIELDS if key != "url")
    conn.execute(
        f"INSERT INTO documents ({', '.join(RECORD_FIELDS)}) VALUES ({placeholders}) "
        f"ON CONFLICT(url) DO UPDATE SET {updates}",
        values,
    )
    conn.commit()
    row = conn.execute("SELECT id FROM documents WHERE url = ?", (record["url"],)).fetchone()
    return int(row["id"]) if row else 0


def known_states(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        row["url"]: row["status"] or ""
        for row in conn.execute("SELECT url, status FROM documents")
    }


def backfill_document_metadata(conn: sqlite3.Connection) -> dict:
    """Fill missing title or publication date from the stored first page text.

    The fallback only touches empty fields. A date or title that came from
    metadata, the URL or a file name is never replaced.
    """
    from .extract import published_date_from_text, title_from_text

    rows = conn.execute(
        "SELECT id, title, published_date, extracted_text FROM documents "
        "WHERE COALESCE(extracted_text, '') != '' "
        "AND (LOWER(COALESCE(content_type, '')) LIKE '%pdf%' "
        "OR extracted_text LIKE '%[PAGE %') "
        "AND (COALESCE(title, '') = '' OR COALESCE(published_date, '') = '')"
    ).fetchall()
    filled = {"titles": 0, "dates": 0}
    for row in rows:
        title = (row["title"] or "").strip()
        date = (row["published_date"] or "").strip()
        new_title = title or title_from_text(row["extracted_text"])
        new_date = date or published_date_from_text(row["extracted_text"])
        changed_title = bool(new_title and new_title != title)
        changed_date = bool(new_date and new_date != date)
        if not (changed_title or changed_date):
            continue
        if changed_title:
            filled["titles"] += 1
        if changed_date:
            filled["dates"] += 1
        conn.execute(
            "UPDATE documents SET title = ?, published_date = ? WHERE id = ?",
            (new_title, new_date, row["id"]),
        )
    conn.commit()
    return filled


def digest_index(conn: sqlite3.Connection) -> dict[str, int]:
    """Map each known file hash to the first document that stored it."""
    return {
        row[0]: int(row[1])
        for row in conn.execute(
            "SELECT sha256, MIN(id) FROM documents "
            "WHERE sha256 IS NOT NULL AND sha256 != '' GROUP BY sha256"
        )
    }


def find_duplicate(conn: sqlite3.Connection, sha256: str, url: str) -> int | None:
    """Return the stored copy of this content. Duplicate rows are not owners."""
    row = conn.execute(
        "SELECT id FROM documents WHERE sha256 = ? AND url != ? "
        "AND COALESCE(status, '') != 'duplicate' ORDER BY id LIMIT 1",
        (sha256, url),
    ).fetchone()
    return int(row["id"]) if row else None


def link_duplicates(conn: sqlite3.Connection, sha256: str, doc_id: int) -> None:
    """Point duplicate rows at the document that holds the content."""
    conn.execute(
        "UPDATE documents SET duplicate_of = ? "
        "WHERE sha256 = ? AND id != ? AND duplicate_of IS NULL",
        (doc_id, sha256, doc_id),
    )
    conn.commit()


def upsert_discovered(conn: sqlite3.Connection, rows: list[dict], seen_at: str) -> int:
    added = 0
    for row in rows:
        conn.execute(
            "INSERT INTO discovered_urls (url, host, source_name, found_via, title, score, "
            "first_seen, last_seen, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new') "
            "ON CONFLICT(url) DO UPDATE SET last_seen=excluded.last_seen, "
            "title=CASE WHEN excluded.title != '' THEN excluded.title ELSE discovered_urls.title END, "
            "score=MAX(discovered_urls.score, excluded.score)",
            (
                row["url"], row.get("host", ""), row.get("source_name", ""),
                row.get("found_via", ""), row.get("title", ""), float(row.get("score", 0)),
                seen_at, seen_at,
            ),
        )
        added += 1
    conn.commit()
    return added


def pending_discovered(
    conn: sqlite3.Connection, limit: int | None = None, require_approval: bool = False
) -> list[dict]:
    sql = (
        "SELECT url, host, source_name, title, score FROM discovered_urls "
        "WHERE status = 'new'"
    )
    if require_approval:
        sql += " AND approved = 1"
    sql += " ORDER BY score DESC, url"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [dict(row) for row in conn.execute(sql)]


def queue_rows(
    conn: sqlite3.Connection, decision: str = "new", limit: int = 50
) -> list[dict]:
    clauses = ["status = 'new'"]
    if decision == "approved":
        clauses.append("approved = 1")
    elif decision == "rejected":
        clauses.append("approved = 0")
    elif decision == "pending":
        clauses.append("approved IS NULL")
    sql = (
        "SELECT url, host, source_name, title, score, approved FROM discovered_urls "
        f"WHERE {' AND '.join(clauses)} ORDER BY score DESC, url LIMIT {int(limit)}"
    )
    return [dict(row) for row in conn.execute(sql)]


def set_queue_decisions(
    conn: sqlite3.Connection,
    *,
    approve: bool = True,
    pattern: str | None = None,
    source: str | None = None,
    min_score: float | None = None,
    limit: int | None = None,
) -> int:
    """Approve or reject queued URLs that match. Returns the number changed."""
    conn.execute("BEGIN")
    try:
        clauses = ["status = 'new'"]
        params: list = []
        if pattern:
            clauses.append("url LIKE ?")
            params.append(f"%{pattern}%")
        if source:
            clauses.append("LOWER(COALESCE(source_name, '')) LIKE ?")
            params.append(f"%{source.lower()}%")
        if min_score is not None:
            clauses.append("COALESCE(score, 0) >= ?")
            params.append(float(min_score))
        where = " AND ".join(clauses)
        target = "SELECT url FROM discovered_urls WHERE " + where
        if limit:
            target += f" ORDER BY score DESC LIMIT {int(limit)}"
        changed = conn.execute(
            f"UPDATE discovered_urls SET approved = ? WHERE url IN ({target})",
            [1 if approve else 0, *params],
        ).rowcount
        conn.commit()
        return int(changed or 0)
    except Exception:
        conn.rollback()
        raise


def queue_summary(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS new, "
        "SUM(CASE WHEN approved = 1 THEN 1 ELSE 0 END) AS approved, "
        "SUM(CASE WHEN approved = 0 THEN 1 ELSE 0 END) AS rejected, "
        "SUM(CASE WHEN approved IS NULL THEN 1 ELSE 0 END) AS pending "
        "FROM discovered_urls WHERE status = 'new'"
    ).fetchone()
    return {key: int(row[key] or 0) for key in ("new", "approved", "rejected", "pending")}


def reconcile_discovered(conn: sqlite3.Connection) -> None:
    """Copy the outcome of each collection back onto the discovery queue."""
    conn.execute(
        "UPDATE discovered_urls SET status = 'collected' WHERE status = 'new' AND url IN "
        "(SELECT url FROM documents WHERE status IN ('collected', 'downloaded_no_text', 'duplicate'))"
    )
    conn.execute(
        "UPDATE discovered_urls SET status = 'skipped' WHERE status = 'new' AND url IN "
        "(SELECT url FROM documents WHERE status LIKE 'failed%')"
    )
    conn.commit()


def record_run(conn: sqlite3.Connection, started_at: str, finished_at: str, summary: dict) -> None:
    conn.execute(
        "INSERT INTO collection_runs (started_at, finished_at, sources_selected, collected, "
        "duplicates, skipped, failed, workers, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            started_at, finished_at, summary.get("selected", 0), summary.get("collected", 0),
            summary.get("duplicates", 0), summary.get("skipped", 0), summary.get("failed", 0),
            summary.get("workers", 1), summary.get("notes", ""),
        ),
    )
    conn.commit()


def summary_rows(conn: sqlite3.Connection) -> dict:
    def query(sql: str) -> list[dict]:
        return [dict(row) for row in conn.execute(sql)]

    totals = conn.execute(
        "SELECT COUNT(*) AS documents, COALESCE(SUM(extracted_chars), 0) AS characters, "
        "COUNT(DISTINCT sha256) AS unique_files FROM documents"
    ).fetchone()
    return {
        "documents": totals["documents"],
        "characters": totals["characters"],
        "unique_files": totals["unique_files"],
        "by_status": query("SELECT status, COUNT(*) AS count FROM documents GROUP BY status ORDER BY count DESC"),
        "by_source": query(
            "SELECT source_name, COUNT(*) AS count FROM documents "
            "GROUP BY source_name ORDER BY count DESC"
        ),
        "by_type": query(
            "SELECT COALESCE(NULLIF(document_type, ''), 'unknown') AS document_type, COUNT(*) AS count "
            "FROM documents GROUP BY 1 ORDER BY count DESC"
        ),
        "by_category": query(
            "SELECT categories, COUNT(*) AS count FROM documents "
            "WHERE categories IS NOT NULL AND categories != '[]' "
            "GROUP BY categories ORDER BY count DESC"
        ),
        "discovery": query(
            "SELECT status, COUNT(*) AS count FROM discovered_urls GROUP BY status ORDER BY count DESC"
        ),
        "evidence": query(
            "SELECT COALESCE(NULLIF(evidence_type, ''), 'uncoded') AS evidence_type, "
            "COUNT(*) AS count FROM evidence GROUP BY 1 ORDER BY count DESC"
        ),
        "runs": query(
            "SELECT started_at, sources_selected, collected, duplicates, skipped, failed "
            "FROM collection_runs ORDER BY id DESC LIMIT 10"
        ),
    }


def quality_rows(conn: sqlite3.Connection) -> list[dict]:
    """Documents that need a human look before they can be cited."""
    rows = []
    for row in conn.execute(
        "SELECT id, title, url, status, extracted_chars, duplicate_of FROM documents ORDER BY id"
    ):
        issues = []
        if row["status"] and row["status"] != "collected":
            issues.append(row["status"])
        if not row["extracted_chars"]:
            issues.append("no_text")
        if row["duplicate_of"]:
            issues.append(f"duplicate_of_{row['duplicate_of']}")
        if issues:
            rows.append({
                "id": row["id"],
                "title": row["title"],
                "url": row["url"],
                "issues": "; ".join(issues),
            })
    return rows


# Evidence coding ----------------------------------------------------------


def add_evidence(conn: sqlite3.Connection, fields: dict, now: str) -> int:
    quote = (fields.get("quote") or "").strip()
    if not quote:
        raise ValueError("A quote is required.")
    try:
        document_id = int(fields.get("document_id"))
    except (TypeError, ValueError):
        raise ValueError("A document is required.")
    row = conn.execute(
        "SELECT id, issuer, published_date FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Document {document_id} does not exist.")
    page = fields.get("page_number")
    try:
        page_number = int(page) if page not in (None, "", 0) else None
    except (TypeError, ValueError):
        page_number = None
    status = (fields.get("verification_status") or "unreviewed").strip().lower()
    if status not in VERIFICATION_STATUSES:
        raise ValueError(f"verification_status must be one of {VERIFICATION_STATUSES}.")
    cursor = conn.execute(
        "INSERT INTO evidence (document_id, page_number, quote, evidence_type, ministry, "
        "project, theme, coder, notes, publication_date, organisation, "
        "verification_status, research_relevance, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            document_id, page_number, quote,
            (fields.get("evidence_type") or "").strip(),
            (fields.get("ministry") or "").strip(),
            (fields.get("project") or "").strip(),
            (fields.get("theme") or "").strip(),
            (fields.get("coder") or "").strip(),
            (fields.get("notes") or "").strip(),
            # The citation details default to the source document. A human can
            # override them when the document holds a second, dated item.
            (fields.get("publication_date") or row["published_date"] or "").strip(),
            (fields.get("organisation") or row["issuer"] or "").strip(),
            status,
            (fields.get("research_relevance") or "").strip(),
            now, now,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid or 0)


def list_evidence(conn: sqlite3.Connection, document_id: int) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT id, document_id, page_number, quote, evidence_type, ministry, project, "
            "theme, coder, notes, publication_date, organisation, verification_status, "
            "verified_by, verified_at, research_relevance, created_at "
            "FROM evidence WHERE document_id = ? ORDER BY id",
            (document_id,),
        )
    ]


def delete_evidence(conn: sqlite3.Connection, evidence_id: int) -> bool:
    cursor = conn.execute("DELETE FROM evidence WHERE id = ?", (int(evidence_id),))
    conn.commit()
    return bool(cursor.rowcount)


def evidence_counts(conn: sqlite3.Connection) -> dict[int, int]:
    return {
        int(row["document_id"]): int(row["count"])
        for row in conn.execute(
            "SELECT document_id, COUNT(*) AS count FROM evidence GROUP BY document_id"
        )
    }


def coding_sheet(conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT e.id, e.document_id, d.title, d.issuer, "
            "COALESCE(NULLIF(e.organisation, ''), d.issuer) AS organisation, "
            "COALESCE(NULLIF(e.publication_date, ''), d.published_date) AS published_date, "
            "d.document_type, d.url, e.page_number, e.evidence_type, e.ministry, "
            "e.project, e.theme, e.quote, e.coder, e.notes, e.research_relevance, "
            "e.verification_status, e.verified_by, e.verified_at, e.created_at "
            "FROM evidence e JOIN documents d ON d.id = e.document_id ORDER BY e.id"
        )
    ]


def list_documents(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    only_uncoded: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    from .search import search_documents

    rows: list[dict]
    if query:
        rows = search_documents(conn, query, limit=limit + offset)
        rows = rows[offset: offset + limit]
        for row in rows:
            row["evidence_count"] = conn.execute(
                "SELECT COUNT(*) FROM evidence WHERE document_id = ?", (row["id"],)
            ).fetchone()[0]
        return rows

    sql = (
        "SELECT d.id, d.title, d.source_name, d.issuer, d.published_date, d.document_type, "
        "d.status, d.extracted_chars, d.pages, d.language, "
        "(SELECT COUNT(*) FROM evidence e WHERE e.document_id = d.id) AS evidence_count "
        "FROM documents d WHERE d.status IN ('collected', 'needs_ocr', 'downloaded_no_text') "
        "AND COALESCE(d.extracted_text, '') != ''"
    )
    if only_uncoded:
        sql += " AND NOT EXISTS (SELECT 1 FROM evidence e WHERE e.document_id = d.id)"
    sql += " ORDER BY d.published_date DESC, d.id LIMIT ? OFFSET ?"
    return [dict(row) for row in conn.execute(sql, (int(limit), int(offset)))]


def document_detail(conn: sqlite3.Connection, document_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, title, url, issuer, source_name, published_date, document_type, "
        "status, extracted_chars, pages, language, extracted_text FROM documents WHERE id = ?",
        (int(document_id),),
    ).fetchone()
    return dict(row) if row else None


def update_document_text(
    conn: sqlite3.Connection, document_id: int, text: str, quality: float, status: str
) -> None:
    conn.execute(
        "UPDATE documents SET extracted_text = ?, extracted_chars = ?, text_quality = ?, "
        "status = ? WHERE id = ?",
        (text, len(text), quality, status, int(document_id)),
    )
    conn.commit()


# Verification ----------------------------------------------------------


def set_evidence_verification(
    conn: sqlite3.Connection, evidence_id: int, status: str,
    reviewed_by: str = "", now: str = "", relevance: str | None = None,
) -> bool:
    """Mark one code as unreviewed, verified or rejected. A human does this."""
    status = (status or "").strip().lower()
    if status not in VERIFICATION_STATUSES:
        raise ValueError(f"verification_status must be one of {VERIFICATION_STATUSES}.")
    fields = ["verification_status = ?", "verified_by = ?", "verified_at = ?"]
    params: list = [status, reviewed_by.strip(), now if status != "unreviewed" else ""]
    if relevance is not None:
        fields.append("research_relevance = ?")
        params.append(relevance.strip())
    params.extend([now, int(evidence_id)])
    cursor = conn.execute(
        f"UPDATE evidence SET {', '.join(fields)}, updated_at = ? WHERE id = ?", params
    )
    conn.commit()
    return bool(cursor.rowcount)


def set_evidence_checks(
    conn: sqlite3.Connection, evidence_id: int, *,
    context: bool | None = None, source: bool | None = None,
    reviewed_by: str = "", now: str = "",
) -> bool:
    """Record the human checks that go beyond finding the text."""
    fields = ["updated_at = ?"]
    params: list = [now]
    if context is not None:
        fields.append("context_verified = ?")
        params.append(1 if context else 0)
    if source is not None:
        fields.append("source_verified = ?")
        params.append(1 if source else 0)
    if len(fields) == 1:
        return False
    params.append(int(evidence_id))
    cursor = conn.execute(
        f"UPDATE evidence SET {', '.join(fields)} WHERE id = ?", params
    )
    conn.commit()
    return bool(cursor.rowcount)


def evidence_status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {name: 0 for name in VERIFICATION_STATUSES}
    for row in conn.execute(
        "SELECT COALESCE(NULLIF(verification_status, ''), 'unreviewed') AS status, "
        "COUNT(*) AS count FROM evidence GROUP BY 1"
    ):
        counts[row["status"]] = int(row["count"])
    return counts


def final_evidence(conn: sqlite3.Connection) -> list[dict]:
    """Human-verified codes only. The final dataset is built from this list."""
    return [
        dict(row)
        for row in conn.execute(
            "SELECT e.id, e.document_id, d.title, "
            "COALESCE(NULLIF(e.organisation, ''), d.issuer) AS organisation, "
            "COALESCE(NULLIF(e.publication_date, ''), d.published_date) AS published_date, "
            "d.document_type, d.url, e.page_number, e.evidence_type, e.theme, "
            "e.quote, e.research_relevance, e.verified_by, e.verified_at "
            "FROM evidence e JOIN documents d ON d.id = e.document_id "
            "WHERE e.verification_status = 'verified' ORDER BY e.id"
        )
    ]


# Structured source records ---------------------------------------------


def upsert_source_record(conn: sqlite3.Connection, collector: str, record_key: str,
                         document_id: int | None, url: str, fields_json: str,
                         now: str, confirmation: str | None = None,
                         confirmed_by: str | None = None,
                         confirmed_at: str | None = None) -> None:
    conn.execute(
        "INSERT INTO source_records (collector, record_key, document_id, url, fields, "
        "created_at, confirmation, confirmed_by, confirmed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(collector, record_key) DO UPDATE SET document_id = excluded.document_id, "
        "url = excluded.url, fields = excluded.fields, "
        "confirmation = COALESCE(excluded.confirmation, source_records.confirmation), "
        "confirmed_by = COALESCE(excluded.confirmed_by, source_records.confirmed_by), "
        "confirmed_at = COALESCE(excluded.confirmed_at, source_records.confirmed_at)",
        (collector, record_key, document_id, url, fields_json, now,
         confirmation or "unreviewed", confirmed_by, confirmed_at),
    )


def set_record_confirmation(
    conn: sqlite3.Connection, record_id: int, status: str,
    reviewed_by: str = "", now: str = "",
) -> bool:
    """A named human confirms or rejects one structured record."""
    status = (status or "").strip().lower()
    if status not in RECORD_CONFIRMATIONS:
        raise ValueError(f"confirmation must be one of {RECORD_CONFIRMATIONS}.")
    cursor = conn.execute(
        "UPDATE source_records SET confirmation = ?, confirmed_by = ?, confirmed_at = ? "
        "WHERE id = ?",
        (status, reviewed_by.strip(), now if status != "unreviewed" else "", int(record_id)),
    )
    conn.commit()
    return bool(cursor.rowcount)


def source_records(conn: sqlite3.Connection, collector: str | None = None) -> list[dict]:
    sql = (
        "SELECT r.id, r.collector, r.record_key, r.document_id, r.url, r.fields, "
        "r.confirmation, r.confirmed_by, r.confirmed_at, "
        "d.title AS document_title, d.published_date, d.issuer "
        "FROM source_records r LEFT JOIN documents d ON d.id = r.document_id"
    )
    params: tuple = ()
    if collector:
        sql += " WHERE r.collector = ?"
        params = (collector,)
    sql += " ORDER BY r.id"
    return [dict(row) for row in conn.execute(sql, params)]


def record_run(
    conn: sqlite3.Connection, started_at: str, finished_at: str, summary: dict
) -> None:
    """Store one collection run. Software version makes the run reproducible."""
    from . import __version__

    conn.execute(
        "INSERT INTO collection_runs (started_at, finished_at, sources_selected, collected, "
        "duplicates, skipped, failed, workers, notes, software_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            started_at, finished_at, summary.get("selected", 0), summary.get("collected", 0),
            summary.get("duplicates", 0), summary.get("skipped", 0), summary.get("failed", 0),
            summary.get("workers", 1), summary.get("notes", ""), __version__,
        ),
    )
    conn.commit()
