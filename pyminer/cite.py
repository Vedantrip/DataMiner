from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import db

UNKNOWN_DATE = "n.d."
STOPWORDS = {"the", "a", "an", "of", "and", "for", "on", "in", "to", "with", "report"}


def year_of(value: str | None) -> str:
    match = re.search(r"(?:19|20)\d{2}", value or "")
    return match.group(0) if match else ""


def clean_title(title: str | None) -> str:
    """Turn a stored file name into a readable title."""
    text = " ".join((title or "").split())
    text = re.sub(r"^Microsoft Word\s*[-–]?\s*", "", text, flags=re.I)
    text = re.sub(r"^[0-9a-f]{8,}_", "", text)          # drop the hash prefix
    text = re.sub(r"\.(pdf|html?|docx?)$", "", text, flags=re.I)
    if "_" in text or "-" in text or not text:
        text = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)  # split camel case
        text = re.sub(r"[_\-,]+", " ", text)
    return " ".join(text.split())


def _slug(text: str, limit: int) -> str:
    words = [
        word for word in re.split(r"[^0-9A-Za-z]+", (text or "").lower())
        if word and word not in STOPWORDS
    ]
    return "".join(words[:limit]) or "doc"


def _key_base(row: dict, words: int = 2) -> str:
    author = re.sub(r"[^a-z0-9]+", "", (row.get("issuer") or row.get("source_name") or "goi").lower())[:20]
    author = author or "goi"
    year = year_of(row.get("published_date")) or "nd"
    topic = _slug(clean_title(row.get("title")), words)
    return f"{author}-{year}-{topic}"


def cite_keys(rows: list[dict]) -> dict[int, str]:
    """Give every code a short key. Repeats inside one document share a key."""

    used: set[str] = set()
    keys: dict[int, str] = {}
    by_url: dict[str, str] = {}
    for row in rows:
        url = row.get("url") or ""
        if url in by_url:
            keys[int(row["id"])] = by_url[url]
            continue
        base = _key_base(row)
        if base in used:
            # Two documents share a short title slug. Add title words until
            # the key is unique, so the reader sees different topics.
            for depth in (3, 4, 5, 6):
                longer = _key_base(row, depth)
                if longer not in used:
                    base = longer
                    break
        key = base
        count = 1
        while key in used:
            count += 1
            key = f"{base}-{count}"
        used.add(key)
        by_url[url] = key
        keys[int(row["id"])] = key
    return keys


def _bib_escape(text: str) -> str:
    text = re.sub(r"(?<!\\)([&%$#_])", r"\\\1", text)
    return text.replace("{", "\\{").replace("}", "\\}")


def reference(row: dict, accessed: str) -> str:
    """One plain-text reference for a quote, with its page."""
    issuer = (row.get("issuer") or row.get("source_name") or "Government of India").strip()
    year = year_of(row.get("published_date")) or UNKNOWN_DATE
    title = clean_title(row.get("title")) or "(untitled)"
    kind = (row.get("document_type") or "").strip()
    parts = [f"{issuer} ({year}). *{title}*."]
    if kind:
        parts.append(f"{kind[0].upper()}{kind[1:]}.")
    page = row.get("page_number")
    if page:
        parts.append(f"p. {page}.")
    if row.get("url"):
        parts.append(f"{row['url']} (accessed {accessed}).")
    return " ".join(parts)


VERIFIED_NOTICE = (
    "Every entry below comes from a code that a named human reviewer marked "
    "verified. Check the title, the issuing organisation, the publication date, "
    "the URL and the page number against the original document before you "
    "publish. The page number is the PDF page number, which can differ from the "
    "number printed on the page."
)

DRAFT_NOTICE = (
    "This file comes from the coding sheet, so it includes codes that no human "
    "has verified. Do not treat it as a list of confirmed citations. For the "
    "verified list, read `citations_verified.md`."
)


def citations_markdown(rows: list[dict], accessed: str) -> str:
    if not rows:
        return "# Citations (draft)\n\nNo evidence codes yet. Code a quote first.\n"
    keys = cite_keys(rows)
    lines = [
        "# Citations (draft)",
        "",
        DRAFT_NOTICE,
        "",
        f"Built from the coding sheet. Accessed {accessed}.",
        "",
    ]
    for row in rows:
        key = keys[int(row["id"])]
        label = " · ".join(
            str(part) for part in (
                f"page {row['page_number']}" if row.get("page_number") else "",
                row.get("evidence_type") or "",
                row.get("theme") or "",
            ) if part
        )
        lines.append(f"## [{key}] {label}".rstrip())
        lines.append("")
        lines.append(f"> {' '.join((row.get('quote') or '').split())}")
        lines.append("")
        for name in ("ministry", "project", "coder", "notes"):
            if row.get(name):
                lines.append(f"- {name}: {row[name]}")
        lines.append("")
        lines.append(reference(row, accessed))
        lines.append("")
    return "\n".join(lines)


def verified_markdown(rows: list[dict], accessed: str) -> str:
    """References from human-verified codes only, with the reviewer shown."""
    if not rows:
        return (
            "# Citations (verified)\n\n"
            "No human-verified codes yet. Open the review screen (the link on the "
            "dashboard, or `python miner.py review`) and press Verify on a code. "
            "`citations_draft.md` shows every code.\n"
        )
    keys = cite_keys(rows)
    lines = [
        "# Citations (verified)",
        "",
        VERIFIED_NOTICE,
        "",
        f"Built on {accessed} from human-verified codes only.",
        "",
    ]
    for row in rows:
        key = keys[int(row["id"])]
        page = f"page {row['page_number']}" if row.get("page_number") else "page not recorded"
        label = " · ".join(
            part for part in (
                page, row.get("evidence_type") or "", row.get("theme") or "",
                f"verified by {row['verified_by']}" if row.get("verified_by") else "",
            ) if part
        )
        lines.append(f"## [{key}] {label}")
        lines.append("")
        lines.append(f"> {' '.join((row.get('quote') or '').split())}")
        lines.append("")
        if row.get("research_relevance"):
            lines.append(f"- relevance: {row['research_relevance']}")
        lines.append("")
        lines.append(reference(row, accessed))
        lines.append("")
    return "\n".join(lines)


def bibtex(rows: list[dict], accessed: str) -> str:
    """One entry per cited document. Page numbers stay in the citation file."""
    keys = cite_keys(rows)
    seen: set[str] = set()
    entries: list[str] = []
    for row in rows:
        url = row.get("url") or ""
        if not url or url in seen:
            continue
        seen.add(url)
        key = keys[int(row["id"])]
        fields = [
            ("author", row.get("issuer") or row.get("source_name") or "Government of India"),
            ("title", clean_title(row.get("title")) or "Untitled"),
            ("year", year_of(row.get("published_date"))),
            ("institution", row.get("issuer") or row.get("source_name") or ""),
            ("type", (row.get("document_type") or "").strip()),
            ("url", url),
            ("urldate", accessed),
        ]
        body = ",\n".join(
            f"  {name} = {{{_bib_escape(str(value))}}}"
            for name, value in fields if str(value).strip()
        )
        entries.append(f"@techreport{{{key},\n{body}\n}}\n")
    return "\n".join(entries)


def write(conn: sqlite3.Connection, export_dir: Path) -> dict[str, Path]:
    export_dir.mkdir(parents=True, exist_ok=True)
    accessed = datetime.now(timezone.utc).date().isoformat()
    rows = db.coding_sheet(conn)
    verified = db.final_evidence(conn)

    draft_path = export_dir / "citations_draft.md"
    draft_path.write_text(citations_markdown(rows, accessed), encoding="utf-8")

    verified_path = export_dir / "citations_verified.md"
    verified_path.write_text(verified_markdown(verified, accessed), encoding="utf-8")

    bib_path = export_dir / "references.bib"
    bib_path.write_text(bibtex(verified, accessed), encoding="utf-8")
    return {
        "citations_draft": draft_path,
        "citations_verified": verified_path,
        "references": bib_path,
    }
