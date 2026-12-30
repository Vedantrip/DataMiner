"""Source-specific collectors.

Each collector reads one kind of official page and returns labelled fields.
These fields are a first pass for a human coder. They are not final evidence:
a person still checks the quotation and the page.

Collectors:
  cert_in  - CERT-In advisory number, date, title, affected technology,
             category and recommended action.
  cag      - audit report, department, audit period, finding, recommendation.
  mod_drdo - report title, year, organisation, AI project, application area,
             page.
  sansad   - a CSV import for parliamentary questions and answers.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from pathlib import Path

from . import cite, db
from .extract import normalise_date
from .search import page_of

CERT_IN = "cert_in"
CAG = "cag"
MOD_DRDO = "mod_drdo"
SANSAD = "sansad"

CERTIN_FIELDS = (
    "advisory_number", "advisory_date", "title", "affected_technology",
    "category", "recommended_action", "source_url",
)
CAG_FIELDS = (
    "report_title", "department", "audit_period", "finding", "recommendation",
    "page", "source_url",
)
MOD_DRDO_FIELDS = (
    "report_title", "year", "organisation", "ai_project", "application_area",
    "page", "quote", "source_url",
)
SANSAD_FIELDS = (
    "house", "session", "question_number", "date", "ministry", "member",
    "subject", "question_text", "answer_text", "source_url",
)

FIELDS_BY_COLLECTOR = {
    CERT_IN: CERTIN_FIELDS,
    CAG: CAG_FIELDS,
    MOD_DRDO: MOD_DRDO_FIELDS,
    SANSAD: SANSAD_FIELDS,
}

# Every record keeps the file it came from, the passage that produced it and
# its page, so a reader can open the original. A record stays a candidate until
# a named human confirms it.
PROVENANCE_FIELDS = (
    "record_id", "document_id", "source_url", "confirmation", "confirmed_by",
    "page", "passage",
)


def column_names(collector: str) -> list[str]:
    names = list(PROVENANCE_FIELDS)
    names.extend(name for name in FIELDS_BY_COLLECTOR[collector] if name not in names)
    return names

SANSAD_REQUIRED = ("house", "question_number", "date", "subject", "question_text", "answer_text")

_THREAT_WORDS = (
    ("ransomware", "ransomware"), ("phishing", "phishing"), ("denial of service", "denial of service"),
    ("sql injection", "SQL injection"), ("privilege escalation", "privilege escalation"),
    ("remote code execution", "remote code execution"), ("cross-site scripting", "cross-site scripting"),
    ("data breach", "data breach"), ("spoofing", "spoofing"), ("zero-day", "zero-day"),
    ("malware", "malware"), ("vulnerability", "vulnerability"), ("multiple vulnerabilities", "vulnerability"),
)

_AI_TERMS = (
    "artificial intelligence", "machine learning", "deep learning", "neural network",
    "autonomous system", "autonomous vehicle", "agentic ai", "ai-enabled", "ai based",
    "algorithmic", "computer vision", "natural language processing",
)

_APPLICATIONS = (
    ("surveillance", ("surveillance", "monitoring", "facial recognition")),
    ("logistics", ("logistics", "supply chain", "inventory")),
    ("cyber defence", ("cyber defence", "cyber defense", "intrusion detection", "threat detection")),
    ("command and control", ("command and control", "decision support", "battle management")),
    ("intelligence and reconnaissance", ("isr", "reconnaissance", "intelligence gathering", "imagery")),
    ("autonomous platforms", ("drone", "uav", "unmanned", "robot", "autonomous")),
    ("training and simulation", ("training", "simulation", "war gaming")),
    ("maintenance", ("predictive maintenance", "maintenance", "fault detection")),
)

_DEFECT_WORDS = (
    "deficien", "shortfall", "short collection", "non-", "irregular", "failure",
    "not complied", "absent", "inadequate", "excess", "misreport", "delay", "weak",
)


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.;])\s+", _clean(text))
    return [part for part in parts if part]


def _section(text: str, starts, stops, limit: int = 900) -> str:
    """Read a labelled block, such as 'Software Affected:' up to the next label."""
    for start in starts:
        match = re.search(rf"(?im)^[ \t]*{start}[ \t]*[:\-]?[ \t]*", text)
        if not match:
            continue
        block = text[match.end(): match.end() + 4000]
        cut = len(block)
        for stop in stops:
            found = re.search(rf"(?im)^[ \t]*{stop}[ \t]*[:\-]", block)
            if found:
                cut = min(cut, found.start())
        value = _clean(block[:cut])
        if value:
            return value[:limit]
    return ""


def _first_date(text: str) -> str:
    match = re.search(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{4}\b", text)
    if match:
        return normalise_date(match.group(0))
    match = re.search(r"\b\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}\b", text)
    if match:
        return normalise_date(match.group(0))
    match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", text)
    if match:
        return normalise_date(match.group(0))
    return ""


def _certin_numbers(text: str) -> list[str]:
    found = re.findall(r"\b(?:CIAD|CIVN)[- ]?\d{4}[-/]\d{2,5}\b", text or "", re.IGNORECASE)
    unique: list[str] = []
    for value in found:
        number = value.replace(" ", "-").upper()
        if number not in unique:
            unique.append(number)
    return unique


def _threat_category(text: str) -> str:
    lowered = text.lower()
    for word, label in _THREAT_WORDS:
        if word in lowered:
            return label
    return ""


def parse_certin(text: str, title: str = "", url: str = "") -> dict | None:
    """Read one CERT-In advisory detail page or PDF.

    An index page lists many advisories. It is not one advisory, so it returns
    None here. Use parse_certin_index for a listing page.
    """
    text = text or ""
    numbers = _certin_numbers(text)
    if len(numbers) != 1:
        return None
    number = numbers[0]
    date = _first_date(_section(text, ("original release date", "release date", "date"),
                                 ("last revised", "severity", "software affected"), limit=60))
    if not date:
        date = _first_date(text[:2000])

    affected = _section(
        text,
        ("software affected", "systems affected", "affected software", "affected products"),
        ("vulnerability type", "description", "solution", "impact", "severity"),
    )
    category = _section(
        text,
        ("vulnerability type", "threat type", "category"),
        ("description", "software affected", "solution", "impact", "severity"),
        limit=200,
    )
    if not category:
        category = _threat_category(text)
    action = _section(
        text,
        ("solution", "recommended action", "recommendations", "countermeasures", "mitigation"),
        ("references", "acknowledgement", "description", "about", "disclaimer"),
    )
    if not action:
        for sentence in _sentences(text):
            if re.search(r"\b(apply|update|patch|upgrade|disable|block|report)\b", sentence, re.I):
                action = sentence[:600]
                break
    return {
        "advisory_number": number,
        "advisory_date": date,
        "title": _clean(title) or _clean(text.splitlines()[0] if text else "")[:300],
        "affected_technology": affected,
        "category": category,
        "recommended_action": action,
        "source_url": url,
        "passage": _section(
            text, ("description",),
            ("solution", "references", "software affected", "vulnerability type"),
        ) or _clean(text)[:600],
    }


def parse_certin_index(text: str, url: str = "") -> list[dict]:
    """Read a CERT-In advisory listing page. One row per listed advisory.

    The listing gives number, date and title only. The other fields stay
    empty until a detail page for that advisory is collected.
    """
    pattern = re.compile(
        r"CERT-In\s+Advisory\s+((?:CIAD|CIVN)[- ]?\d{4}[-/]\d{2,5})\s*"
        r"\(\s*([^)]{3,40}?)\s*\)\s*(.*?)(?=CERT-In\s+Advisory\s+(?:CIAD|CIVN)|\Z)",
        re.IGNORECASE | re.DOTALL,
    )
    rows: list[dict] = []
    for match in pattern.finditer(text or ""):
        number = match.group(1).replace(" ", "-").upper()
        date = normalise_date(match.group(2)) or _first_date(match.group(2))
        title = _clean(match.group(3))[:300]
        rows.append({
            "advisory_number": number,
            "advisory_date": date,
            "title": title,
            "affected_technology": "",
            "category": _threat_category(title),
            "recommended_action": "",
            "source_url": url,
            "passage": _clean(match.group(0))[:600],
        })
    return rows


def _department(text: str) -> str:
    for pattern in (
        r"Government of ([A-Z][A-Za-z ]{2,40}?)(?:\s*[,.\n])",
        r"Govt\.? of ([A-Z][A-Za-z ]{2,40}?)(?:\s*[,.\n])",
        r"Department of ([A-Z][A-Za-z ]{2,40}?)(?:\s*[,.\n])",
    ):
        match = re.search(pattern, text)
        if match:
            return _clean(match.group(1))[:80]
    return ""


def _audit_period(text: str) -> str:
    match = re.search(r"for the (?:period|year) (?:ended\s+)?([A-Za-z]{3,9}\s+\d{4}|\d{4}-\d{2,4})", text, re.I)
    if match:
        return _clean(match.group(1))
    match = re.search(r"\b(20\d{2}-\d{2,4})\b", text)
    return match.group(1) if match else ""


def _finding_before(before: str) -> str:
    sentences = _sentences(before)
    for sentence in reversed(sentences[-12:]):
        lowered = sentence.lower()
        if any(word in lowered for word in _DEFECT_WORDS):
            return sentence[:600]
    return " ".join(sentences[-2:])[:600]


def parse_cag(text: str, title: str = "", url: str = "") -> list[dict]:
    """Return one row per numbered recommendation in a CAG report."""
    text = text or ""
    department = _department(text)
    period = _audit_period(text)
    report_title = _clean(title)
    rows: list[dict] = []
    pattern = re.compile(r"Recommendation\s+(\d{1,2})\s*[:\-–]?\s*", re.IGNORECASE)
    matches = list(pattern.finditer(text))
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else min(len(text), start + 2000)
        body = _clean(text[start:end])
        body = re.split(r"\[PAGE \d+\]", body)[0].strip()
        if len(body) < 25:
            continue
        before = text[max(0, match.start() - 2500): match.start()]
        rows.append({
            "report_title": report_title,
            "department": department,
            "audit_period": period,
            "finding": _finding_before(before),
            "recommendation": body[:900],
            "page": page_of(text, start),
            "source_url": url,
            "passage": body[:900],
        })
    # A report often repeats a recommendation in a summary list. Keep the
    # longest wording for each text so the page shows the full version.
    unique: dict[str, dict] = {}
    for row in rows:
        key = row["recommendation"][:120]
        if key not in unique or len(row["recommendation"]) > len(unique[key]["recommendation"]):
            unique[key] = row
    return list(unique.values())


def _application_area(paragraph: str) -> str:
    lowered = paragraph.lower()
    for label, words in _APPLICATIONS:
        if any(word in lowered for word in words):
            return label
    return ""


_GENERIC_PROJECT_WORDS = {
    "expected", "report", "details", "wise", "the", "of", "for", "under", "is",
    "has", "will", "and", "may", "shall", "not", "all", "its", "this", "that",
}


def _project_name(paragraph: str) -> str:
    match = re.search(
        r"\b(?:Project|Mission|Programme|Program)\s+([A-Z][A-Za-z0-9-]{2,30})", paragraph
    )
    if match and match.group(1).lower() not in _GENERIC_PROJECT_WORDS:
        return f"Project {match.group(1)}"
    return ""


def parse_mod_drdo(text: str, title: str = "", url: str = "",
                   issuer: str = "", published: str = "",
                   limit: int = 40) -> list[dict]:
    """Return one row per paragraph that speaks about AI work."""
    text = text or ""
    year = (re.search(r"\b(20\d{2})\b", (published or "") + " " + (title or "")).group(1)
            if re.search(r"\b(20\d{2})\b", (published or "") + " " + (title or "")) else "")
    rows: list[dict] = []
    for page, body in _pages(text):
        for paragraph in re.split(r"\n{2,}", body):
            flat = _clean(paragraph)
            lowered = flat.lower()
            # Only pages of a real document count. A menu page has no page mark.
            if page is None or len(flat) < 60:
                continue
            if not any(term in lowered for term in _AI_TERMS):
                continue
            sentence = next(
                (s for s in _sentences(flat) if any(term in s.lower() for term in _AI_TERMS)),
                flat[:400],
            )
            rows.append({
                "report_title": _clean(title),
                "year": year,
                "organisation": issuer,
                "ai_project": _project_name(flat),
                "application_area": _application_area(flat),
                "page": page,
                "quote": sentence[:600],
                "source_url": url,
                "passage": flat[:600],
            })
            if len(rows) >= limit:
                return rows
    return rows


def _pages(text: str) -> list[tuple[int | None, str]]:
    from .verify import pages_of

    return pages_of(text)


# Sansad CSV import ------------------------------------------------------


def read_sansad_csv(path: str | Path) -> list[dict]:
    """Read the parliamentary question sheet. Fail with a clear message."""
    path = Path(path)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = [name.strip() for name in (reader.fieldnames or [])]
        missing = [name for name in SANSAD_REQUIRED if name not in columns]
        if missing:
            raise ValueError(
                "Sansad CSV is missing column(s): " + ", ".join(missing)
                + ". Required: " + ", ".join(SANSAD_REQUIRED)
            )
        rows = []
        for raw in reader:
            row = {name: (raw.get(name) or "").strip() for name in columns}
            if not (row.get("question_text") or row.get("answer_text")):
                continue
            rows.append({name: row.get(name, "") for name in SANSAD_FIELDS})
    return rows


def _sansad_text(row: dict) -> str:
    parts = [
        "[PAGE 1]",
        f"House: {row.get('house', '')}",
        f"Session: {row.get('session', '')}",
        f"Question number: {row.get('question_number', '')}",
        f"Date: {row.get('date', '')}",
        f"Ministry: {row.get('ministry', '')}",
        f"Member: {row.get('member', '')}",
        f"Subject: {row.get('subject', '')}",
        "Question:",
        row.get("question_text", ""),
        "Answer:",
        row.get("answer_text", ""),
    ]
    return "\n".join(part for part in parts if part is not None)


def import_sansad(conn: sqlite3.Connection, rows: list[dict], now: str) -> int:
    """Store each question as a document plus one structured record."""
    stored = 0
    for row in rows:
        url = row.get("source_url") or (
            f"https://sansad.in/{row.get('house', 'ls').lower()}/questions/"
            f"{row.get('question_number', '').strip()}"
        )
        record = {
            "source_name": "Digital Sansad (imported CSV)",
            "source_type": "parliamentary_csv",
            "url": url,
            "final_url": url,
            "title": row.get("subject", "")[:400],
            "issuer": "Parliament of India",
            "document_type": "parliamentary_qa",
            "published_date": normalise_date(row.get("date", "")),
            "content_type": "text/csv",
            "language": "en",
            "pages": 1,
            "sha256": "",
            "extracted_chars": len(_sansad_text(row)),
            "text_quality": 1.0,
            "categories": "[]",
            "category_scores": "{}",
            "keyword_hits": "{}",
            "extracted_text": _sansad_text(row),
            "collected_at": now,
            "status": "collected",
            "duplicate_of": None,
            "notes": "Imported from a parliamentary question CSV.",
        }
        document_id = db.upsert_document(conn, record)
        key = f"{row.get('house', '')}-{row.get('question_number', '')}".strip("-")
        fields = dict(row)
        fields["document_id"] = document_id
        fields["passage"] = _sansad_text(row)[:900]
        db.upsert_source_record(
            conn, SANSAD, key or url, document_id, url,
            json.dumps(fields, ensure_ascii=False), now,
        )
        stored += 1
    conn.commit()
    return stored


def sansad_template(path: str | Path) -> Path:
    """Write an empty sheet with the right headings."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SANSAD_FIELDS)
        writer.writeheader()
    return path


# Build records from stored documents ------------------------------------


def _chooser(document: dict):
    issuer = (document.get("issuer") or "").lower()
    url = (document.get("url") or "").lower()
    if "cert-in" in issuer or "cert-in" in url:
        return CERT_IN
    if "comptroller" in issuer or "cag.gov.in" in url or "cloudfront.net" in url:
        return CAG
    if any(name in issuer for name in ("defence", "drdo", "army", "air force")):
        return MOD_DRDO
    return ""


def build_records(conn: sqlite3.Connection, now: str, collector: str | None = None) -> dict:
    """Read stored documents and write their structured records."""
    counts = {CERT_IN: 0, CAG: 0, MOD_DRDO: 0, SANSAD: 0}
    # A rebuild replaces the earlier pass, so a fixed parser does not leave
    # stale rows behind. Sansad rows come from CSV import and stay.
    targets = [collector] if collector else [CERT_IN, CAG, MOD_DRDO]
    # Keep a human decision when a rebuild replaces the rows.
    previous: dict[str, dict[str, dict]] = {}
    for target in targets:
        previous[target] = {
            row["record_key"]: dict(row) for row in conn.execute(
                "SELECT record_key, confirmation, confirmed_by, confirmed_at "
                "FROM source_records WHERE collector = ?", (target,)
            )
        }
    conn.execute(
        "DELETE FROM source_records WHERE collector IN ("
        + ", ".join("?" for _ in targets) + ")", targets,
    )
    rows = conn.execute(
        "SELECT id, title, url, issuer, published_date, extracted_text FROM documents "
        "WHERE COALESCE(extracted_text, '') != '' ORDER BY id"
    ).fetchall()
    for row in rows:
        document = dict(row)
        kind = _chooser(document)
        if not kind or (collector and kind != collector):
            continue
        text = document["extracted_text"]
        title = cite.clean_title(document["title"]) or document["title"] or ""
        if kind == CERT_IN:
            # A detail page holds one advisory. An index page lists many, so it
            # gives one row per listed advisory. Guidelines are neither and are
            # left to the evidence layer as policy documents.
            numbers = _certin_numbers(text)
            if len(numbers) == 1:
                record = parse_certin(text, title, document["url"] or "")
                records = [record] if record else []
            elif len(numbers) > 1:
                records = parse_certin_index(text, document["url"] or "")
            else:
                records = []
            keys = [row["advisory_number"] for row in records]
        elif kind == CAG:
            records = parse_cag(text, title, document["url"] or "")
            keys = [f"doc-{document['id']}-{index}" for index, _ in enumerate(records, start=1)]
        else:
            records = parse_mod_drdo(
                text, title, document["url"] or "",
                issuer=document["issuer"] or "", published=document["published_date"] or "",
            )
            keys = [f"doc-{document['id']}-{index}" for index, _ in enumerate(records, start=1)]
        for key, record in zip(keys, records):
            # Keep the original file, passage and page next to the record.
            record["document_id"] = int(document["id"])
            record["source_url"] = record.get("source_url") or document["url"] or ""
            record["passage"] = record.get("passage") or record.get("quote") or ""
            before = previous.get(kind, {}).get(key) or {}
            db.upsert_source_record(
                conn, kind, key, int(document["id"]), document["url"] or "",
                json.dumps(record, ensure_ascii=False), now,
                confirmation=before.get("confirmation"),
                confirmed_by=before.get("confirmed_by"),
                confirmed_at=before.get("confirmed_at"),
            )
        counts[kind] += len(records)
    conn.commit()
    return counts


def record_rows(conn: sqlite3.Connection, collector: str,
                confirmed_only: bool = False) -> list[dict]:
    """Flatten stored records for CSV export, with their provenance."""
    fields = FIELDS_BY_COLLECTOR[collector]
    out = []
    for row in db.source_records(conn, collector):
        try:
            values = json.loads(row["fields"] or "{}")
        except json.JSONDecodeError:
            values = {}
        confirmation = row.get("confirmation") or "unreviewed"
        if confirmed_only and confirmation != "confirmed":
            continue
        flat = {
            "record_id": row["id"],
            "document_id": row["document_id"] or values.get("document_id", ""),
            "source_url": row["url"] or values.get("source_url", ""),
            "confirmation": confirmation,
            "confirmed_by": row.get("confirmed_by") or "",
            "page": values.get("page", ""),
            "passage": values.get("passage", ""),
        }
        flat.update({name: ("" if values.get(name) is None else values.get(name, "")) for name in fields})
        flat["source_url"] = row["url"] or values.get("source_url", "")
        flat["page"] = values.get("page", "")
        flat["passage"] = values.get("passage", "")
        out.append(flat)
    return out
