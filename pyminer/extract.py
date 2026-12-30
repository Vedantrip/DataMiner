from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup

ISSUERS = {
    "cert-in.org.in": "CERT-In",
    "sansad.in": "Parliament of India",
    "elibrary.sansad.in": "Parliament Digital Library",
    "mod.gov.in": "Ministry of Defence",
    "ddpmod.gov.in": "Department of Defence Production",
    "desw.gov.in": "Department of Ex-Servicemen Welfare",
    "pib.gov.in": "Press Information Bureau",
    "drdo.gov.in": "DRDO",
    "cag.gov.in": "Comptroller and Auditor General",
    "d1jmc0u14z2tmp.cloudfront.net": "Comptroller and Auditor General",
    "srijandefence.gov.in": "SRIJAN Defence",
    # Force hosts sit under mha.gov.in, so they come first: the first match wins.
    "bsf.gov.in": "Border Security Force",
    "bsf.mha.gov.in": "Border Security Force",
    "crpf.gov.in": "Central Reserve Police Force",
    "crpf.mha.gov.in": "Central Reserve Police Force",
    "mha.gov.in": "Ministry of Home Affairs",
    "indianarmy.nic.in": "Indian Army",
    "indianairforce.nic.in": "Indian Air Force",
    "cybercrime.gov.in": "National Cyber Crime Reporting Portal",
    "sebi.gov.in": "Securities and Exchange Board of India",
    "meity.gov.in": "Ministry of Electronics and Information Technology",
}

DATE_META_KEYS = (
    "article:published_time", "og:published_time", "citation_publication_date",
    "citation_date", "dc.date", "dcterms.created", "dcterms.date", "date",
    "pubdate", "publish-date", "publish_date", "last-modified",
)

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def normalise_date(value: str | None) -> str:
    """Return YYYY-MM-DD, YYYY-MM, or '' from a loose date string."""
    if not value:
        return ""
    text = value.strip()

    match = re.search(r"\b(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return _safe_date(*match.groups())
    match = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", text)
    if match:
        first, second, year = (int(part) for part in match.groups())
        # Accept day/month/year and month/day/year. A number above 12 cannot be a
        # month, so that settles the order; otherwise assume day first.
        if second > 12 >= first:
            month, day = first, second
        else:
            day, month = first, second
        return _safe_date(year, month, day)
    match = re.search(r"\b(\d{1,2})[\s-]([A-Za-z]{3,9})[\s,-]+(\d{4})", text)
    if match:
        day, month_name, year = match.groups()
        month = _MONTHS.get(month_name[:3].lower())
        if month:
            return _safe_date(year, month, day)
    match = re.search(r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b", text)
    if match:
        month_name, day, year = match.groups()
        month = _MONTHS.get(month_name[:3].lower())
        if month:
            return _safe_date(year, month, day)
    match = re.search(r"\b(\d{4})[/-](\d{2})\b", text)
    if match:
        year, month = match.groups()
        if 1 <= int(month) <= 12:
            return f"{int(year):04d}-{int(month):02d}"
    return ""


def _safe_date(year, month, day) -> str:
    try:
        parsed = datetime(int(year), int(month), int(day))
    except (TypeError, ValueError):
        return ""
    if not 1990 <= parsed.year <= datetime.now().year + 1:
        return ""
    return parsed.strftime("%Y-%m-%d")


def date_from_url(url: str) -> str:
    path = urlparse(url).path
    match = re.search(r"/(\d{4})[/-](\d{2})[/-](\d{2})(?:[/_-]|$)", path)
    if match:
        return _safe_date(*match.groups())
    match = re.search(r"/(\d{4})[/-](\d{2})(?:[/_-]|$)", path)
    if match:
        year, month = match.groups()
        if 1 <= int(month) <= 12:
            return f"{year}-{month}"
    return ""


def issuer_for(host: str) -> str:
    host = (host or "").lower()
    for domain, issuer in ISSUERS.items():
        if host == domain or host.endswith("." + domain):
            return issuer
    return host


_TYPE_PATTERNS: dict[str, re.Pattern] = {}


def _type_pattern(needle: str) -> re.Pattern:
    """Match a needle as a whole word, so 'act' does not match 'impact'."""
    pattern = _TYPE_PATTERNS.get(needle)
    if pattern is None:
        escaped = re.escape(needle).replace(r"\ ", r"[\s\-]+")
        pattern = re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)
        _TYPE_PATTERNS[needle] = pattern
    return pattern


def guess_document_type(url: str, title: str, content_type: str) -> str:
    haystack = f"{url} {title}"
    rules = (
        ("annual_report", ("annual report", "annual-report")),
        ("advisory", ("advisory", "advisories", "vulnerability note")),
        ("parliamentary_qa", ("questions-and-answers", "starred question", "unstarred question", "lok sabha question")),
        ("audit_report", ("audit report", "cag report", "performance audit")),
        ("press_release", ("press release", "press-release", "pib")),
        ("procurement", ("procurement", "contract", "tender", "rfi", "rfp")),
        ("policy", ("policy", "guidelines", "framework", "strategy")),
        ("bill_or_act", ("bill", "act", "notification", "gazette")),
    )
    for name, needles in rules:
        if any(_type_pattern(n).search(haystack) for n in needles):
            return name
    if "pdf" in (content_type or "").lower():
        return "pdf_document"
    return "web_page"


def detect_language(text: str) -> str:
    if not text:
        return ""
    devanagari = sum(1 for ch in text if "\u0900" <= ch <= "\u097f")
    if devanagari / max(len(text), 1) > 0.05:
        return "hi"
    return "en"


def safe_filename(url: str, content_type: str) -> str:
    parsed = urlparse(url)
    name = Path(unquote(parsed.path)).name or "document"
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:90]
    if "." not in name:
        name += ".pdf" if "pdf" in (content_type or "").lower() else ".html"
    return name


def extract_pdf(path: Path) -> tuple[str, int, str, str]:
    """Return (text, page count, metadata title, error)."""
    try:
        import pymupdf as fitz
    except ImportError:
        try:
            import fitz  # older PyMuPDF releases
        except ImportError:
            return "", 0, "", "PyMuPDF is not installed. Run: pip install -r requirements.txt"
    chunks = []
    title = ""
    pages = 0
    try:
        with fitz.open(path) as doc:
            pages = doc.page_count
            title = (doc.metadata or {}).get("title") or ""
            for page_no, page in enumerate(doc, start=1):
                page_text = page.get_text("text")
                if page_text.strip():
                    chunks.append(f"\n[PAGE {page_no}]\n{page_text}")
    except Exception as exc:  # corrupt or encrypted PDF
        return "", pages, title, f"PDF could not be read: {exc}"
    return "\n".join(chunks), pages, title.strip(), ""


def extract_html(body: bytes | str) -> tuple[str, str, dict]:
    """Return (title, text, meta)."""
    soup = BeautifulSoup(body, "html.parser")
    meta: dict[str, str] = {}
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
        tag.decompose()
    for tag in soup.find_all("meta"):
        key = (tag.get("property") or tag.get("name") or "").strip().lower()
        value = (tag.get("content") or "").strip()
        if key and value and key not in meta:
            meta[key] = value
    title = ""
    if soup.title and soup.title.string:
        title = soup.title.get_text(" ", strip=True)
    if not title:
        title = meta.get("og:title", "")
    if not title:
        heading = soup.find("h1")
        if heading is not None:
            title = heading.get_text(" ", strip=True)
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return title, text, meta


def published_date_from_meta(meta: dict) -> str:
    for key in DATE_META_KEYS:
        value = meta.get(key)
        if not value:
            continue
        parsed = normalise_date(value)
        if parsed:
            return parsed
    return ""


# Fallback for PDFs and pages without a date or title in their metadata.
_PAGE_SPLIT_RE = re.compile(r"\n?\[PAGE \d+\]\n?")
_MONTH_RE = r"(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
_FULL_DATE_PATTERNS = (
    re.compile(rf"\b\d{{1,2}}\s+{_MONTH_RE}\.?,?\s+\d{{4}}\b", re.IGNORECASE),
    re.compile(rf"\b{_MONTH_RE}\.?\s+\d{{1,2}},?\s+\d{{4}}\b", re.IGNORECASE),
    re.compile(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{4}\b"),
    re.compile(r"\b\d{4}[/-]\d{2}[/-]\d{2}\b"),
)
_MONTH_YEAR_RE = re.compile(rf"\b({_MONTH_RE})\.?,?\s+(\d{{4}})\b", re.IGNORECASE)

_TITLE_SKIP_RE = re.compile(
    r"^(page\s+\d+(\s+of\s+\d+)?|table of contents|contents|index|email|password|"
    r"error\b.*|an? (internal )?(server )?error\b.*|error code:?.*|login.*|"
    r"sign in.*|https?://\S+|\d+|note:?)$",
    re.IGNORECASE,
)
_TITLE_CONNECTORS = {
    "for", "of", "and", "or", "under", "on", "the", "to", "in", "by", "with",
    "at", "from", "a", "an", "&", "-", "-", "–", "—",
}


def _first_page_text(text: str | None) -> str:
    """Return the first page that has text, or the whole text if no page marks."""
    text = text or ""
    parts = _PAGE_SPLIT_RE.split(text)
    if len(parts) == 1:
        return text
    for part in parts:
        if part.strip():
            return part
    return ""


def _is_upper(line: str) -> bool:
    letters = [char for char in line if char.isalpha()]
    if len(letters) < 4:
        return False
    return sum(1 for char in letters if char.isupper()) / len(letters) >= 0.8


def _is_heading_line(line: str) -> bool:
    if len(line) < 4 or len(line) > 200:
        return False
    if not line[0].isalpha():
        return False
    if sum(1 for char in line if char.isalpha()) < 4:
        return False
    if "|" in line or _TITLE_SKIP_RE.match(line):
        return False
    lowered = line.lower()
    if "error occurred" in lowered or "error occured" in lowered:
        return False
    # A heading usually has no sentence punctuation or trailing colon.
    return not line.endswith((":", ";"))


def title_from_text(text: str | None, limit: int = 160) -> str:
    """Take the first heading-like line from the first page text."""
    body = _first_page_text(text)
    lines = [" ".join(line.split()) for line in body.splitlines()]
    lines = [line for line in lines if line]
    heading = ""
    for line in lines:
        if not _is_heading_line(line):
            if heading:
                break
            continue
        if not heading:
            heading = line
            continue
        if len(heading) + 1 + len(line) > limit:
            break
        last_word = heading.split()[-1].lower().strip(".,:;")
        continues = (
            last_word in _TITLE_CONNECTORS
            or (_is_upper(heading) and _is_upper(line))
        )
        if not continues or heading.endswith((".", ",")):
            break
        heading = f"{heading} {line}"
    return heading[:limit]


def published_date_from_text(text: str | None, window: int = 3000) -> str:
    """Find a date on the first page when metadata has none."""
    page = _first_page_text(text)
    sample = page[:window] if page.strip() else (text or "")[:window]
    if not sample.strip():
        return ""
    # A date next to a label such as "Dated" or "Issued" is the best clue.
    cue = re.search(
        r"\b(?:dated|date|issued|published|released|last updated|as on|w\.e\.f\.?)\b[^\n]{0,40}",
        sample, re.IGNORECASE,
    )
    if cue:
        parsed = _date_in_text(cue.group(0))
        if parsed:
            return parsed
    return _date_in_text(sample)


def _date_in_text(sample: str) -> str:
    for pattern in _FULL_DATE_PATTERNS:
        for match in pattern.finditer(sample):
            parsed = normalise_date(match.group(0))
            if parsed:
                return parsed
    for match in _MONTH_YEAR_RE.finditer(sample):
        month = _MONTHS.get(match.group(1)[:3].lower())
        year = int(match.group(2))
        if month and 1990 <= year <= datetime.now().year + 1:
            return f"{year:04d}-{month:02d}"
    return ""
