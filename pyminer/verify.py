from __future__ import annotations

import re
import sqlite3

PAGE_RE = re.compile(r"\[PAGE (\d+)\]")

# Characters that PDF text extraction writes in place of the plain form.
EQUIVALENTS = str.maketrans({
    "\u00a0": " ", "\u2011": "-", "\u2010": "-", "\u00ad": "-",
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2026": "...", "\ufb01": "fi", "\ufb02": "fl",
})

OK = "ok"
WRONG_PAGE = "wrong_page"
MISSING = "missing"
NO_TEXT = "no_text"

# Finding a quote in the text is not the same as confirming its meaning.
# These five checks stay separate, and a human makes the last three.
TEXT_VERIFIED = "text_verified"
PAGE_VERIFIED = "page_verified"
CONTEXT_VERIFIED = "context_verified"
SOURCE_VERIFIED = "source_verified"
RESEARCH_VERIFIED = "research_verified"

LADDER = (
    (TEXT_VERIFIED, "Text verified", "the quote exists in the stored text"),
    (PAGE_VERIFIED, "Page verified", "the quote is on the recorded page"),
    (CONTEXT_VERIFIED, "Context verified", "the passage around it supports the reading"),
    (SOURCE_VERIFIED, "Source verified", "the original file and issuing authority are confirmed"),
    (RESEARCH_VERIFIED, "Research verified", "a named reviewer confirmed the evidence type and relevance"),
)


def normalise(text: str | None) -> str:
    """Fold spacing, dashes and quote marks so a quote can be compared."""
    return " ".join((text or "").translate(EQUIVALENTS).split())


def pages_of(text: str | None) -> list[tuple[int | None, str]]:
    """Split stored text into (page number, page text) pairs."""
    text = text or ""
    matches = list(PAGE_RE.finditer(text))
    if not matches:
        return [(None, text)]
    pages: list[tuple[int | None, str]] = []
    if matches[0].start() > 0:
        pages.append((None, text[: matches[0].start()]))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        pages.append((int(match.group(1)), text[match.end(): end]))
    return pages


def check_quote(quote: str | None, page_number: int | None,
                text: str | None) -> tuple[str, int | None]:
    """Return (status, page where the quote really is)."""
    wanted = normalise(quote)
    if not wanted:
        return MISSING, None
    if not normalise(text):
        return NO_TEXT, None
    pages = pages_of(text)
    for number, body in pages:
        if wanted in normalise(body):
            if page_number is None or number is None or number == page_number:
                return OK, number
            return WRONG_PAGE, number
    return MISSING, None


def check_quotes(conn: sqlite3.Connection) -> dict:
    """Check every stored quote against the stored text of its document."""
    rows = list(conn.execute(
        "SELECT e.id, e.document_id, e.page_number, e.quote, d.title, d.url, "
        "d.extracted_text FROM evidence e JOIN documents d ON d.id = e.document_id "
        "ORDER BY e.document_id, e.id"
    ))
    document: dict[int, str] = {}
    problems: list[dict] = []
    counts = {OK: 0, WRONG_PAGE: 0, MISSING: 0, NO_TEXT: 0}
    for row in rows:
        document_id = int(row["document_id"])
        if document_id not in document:
            document[document_id] = row["extracted_text"] or ""
        status, found_page = check_quote(row["quote"], row["page_number"], document[document_id])
        counts[status] += 1
        if status != OK:
            problems.append({
                "evidence_id": int(row["id"]),
                "document_id": document_id,
                "title": row["title"] or "",
                "url": row["url"] or "",
                "page_number": row["page_number"],
                "found_page": found_page,
                "status": status,
                "quote": " ".join((row["quote"] or "").split())[:160],
            })
    result = {"total": len(rows), **counts, "problems": problems}
    return result


def ladder(conn: sqlite3.Connection, result: dict | None = None) -> list[dict]:
    """Check each code against the five separate checks.

    Text and page come from the stored text. Context and source come from the
    human review fields. Research comes from a verified code that also carries
    a research relevance note.
    """
    result = result or check_quotes(conn)
    quote_status = {problem["evidence_id"]: problem["status"] for problem in result["problems"]}
    rows = []
    for row in conn.execute(
        "SELECT id, context_verified, source_verified, verification_status, "
        "research_relevance FROM evidence ORDER BY id"
    ):
        evidence_id = int(row["id"])
        status = quote_status.get(evidence_id, OK)
        rows.append({
            "evidence_id": evidence_id,
            TEXT_VERIFIED: status in (OK, WRONG_PAGE),
            PAGE_VERIFIED: status == OK,
            CONTEXT_VERIFIED: bool(row["context_verified"]),
            SOURCE_VERIFIED: bool(row["source_verified"]),
            RESEARCH_VERIFIED: (
                (row["verification_status"] or "") == "verified"
                and bool((row["research_relevance"] or "").strip())
            ),
        })
    return rows


def ladder_lines(rows: list[dict]) -> list[str]:
    """Show how many codes pass each check, lowest first."""
    total = len(rows)
    lines = [
        "",
        "Separate checks (a quotation can pass the first two and still be read wrongly):",
    ]
    for key, label, meaning in LADDER:
        count = sum(1 for row in rows if row[key])
        lines.append(f"  {label:18} {count} of {total} - {meaning}")
    return lines


def report_lines(result: dict) -> list[str]:
    """Turn a check result into lines for the terminal."""
    lines = [
        f"Checked {result['total']} quote(s): {result[OK]} fine, "
        f"{result[WRONG_PAGE]} on the wrong page, {result[MISSING]} not found, "
        f"{result[NO_TEXT]} with no stored text."
    ]
    for problem in result["problems"]:
        recorded = problem["page_number"] if problem["page_number"] else "none"
        found = problem["found_page"] if problem["found_page"] else "none"
        lines.append(
            f"[{problem['status'].upper()}] document {problem['document_id']} "
            f"| recorded page {recorded}, found on page {found} "
            f"| {problem['title'][:60]}"
        )
        lines.append(f'    "{problem["quote"]}"')
    return lines
