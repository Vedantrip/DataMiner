#!/usr/bin/env python3


from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, unquote
from urllib.robotparser import RobotFileParser

import pandas as pd
import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
RAW_DIR = DATA_DIR / "raw"
EXPORT_DIR = DATA_DIR / "exports"
DB_PATH = DATA_DIR / "research_miner.sqlite3"
CONFIG_PATH = BASE_DIR / "sources.json"

USER_AGENT = "AcademicResearchMiner/0.1 (public-source research; contact: researcher)"
TIMEOUT = 25
MAX_BYTES = 35 * 1024 * 1024
DELAY_SECONDS = 2.0

KEYWORDS = {
    "agentic_ai": [
        "agentic ai", "ai agent", "autonomous agent", "multi-agent",
        "agentic", "tool use", "agent autonomy"
    ],
    "cybersecurity": [
        "cybersecurity", "cyber security", "cyber attack", "cyber incident",
        "information security", "ransomware", "malware", "vulnerability",
        "critical information infrastructure", "cert-in", "nciipc"
    ],
    "defence_ai": [
        "artificial intelligence", "machine learning", "ai in defence",
        "defence ai", "defense ai", "autonomous systems", "drdo",
        "indian army", "armed forces", "defence cyber", "military ai"
    ],
    "policy_governance": [
        "guidelines", "framework", "policy", "audit", "governance",
        "risk management", "standard", "compliance", "preparedness"
    ],
    "supply_chain": [
        "supply chain", "vendor", "procurement", "supplier",
        "indigenisation", "srijan", "defence industry"
    ]
}

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)

def normalise_domain(host):
    return (host or "").lower().split(":")[0].strip(".")

def is_allowed_url(url, allowed_domains):
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False, "Only HTTP(S) URLs are accepted."
    host = normalise_domain(parsed.hostname)
    if not host:
        return False, "URL has no hostname."
    allowed = any(host == d or host.endswith("." + d) for d in allowed_domains)
    if not allowed:
        return False, f"Domain not on allowlist: {host}"
    return True, ""

def robots_allows(url):
    """Respect explicit robots.txt disallow rules. Fail closed if robots cannot be checked."""
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = RobotFileParser()
    rp.set_url(robots_url)
    try:
        response = requests.get(
            robots_url, headers={"User-Agent": USER_AGENT}, timeout=10
        )
        if response.status_code == 404:
            return True
        if response.status_code >= 400:
            return False
        rp.parse(response.text.splitlines())
        return rp.can_fetch(USER_AGENT, url)
    except requests.RequestException:
        return False

def connect_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_name TEXT,
            source_type TEXT,
            url TEXT UNIQUE,
            final_url TEXT,
            title TEXT,
            published_date TEXT,
            content_type TEXT,
            local_path TEXT,
            sha256 TEXT,
            extracted_chars INTEGER,
            categories TEXT,
            keyword_hits TEXT,
            extracted_text TEXT,
            collected_at TEXT,
            status TEXT,
            notes TEXT
        )
    """)
    conn.commit()
    return conn

def extract_pdf(path):
    try:
        import fitz
    except ImportError:
        return "", "PyMuPDF is not installed. Run: pip install -r requirements.txt"
    chunks = []
    with fitz.open(path) as doc:
        for page_no, page in enumerate(doc, start=1):
            text = page.get_text("text")
            if text.strip():
                chunks.append(f"\n[PAGE {page_no}]\n{text}")
    return "\n".join(chunks), ""

def extract_html(content):
    soup = BeautifulSoup(content, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
        tag.decompose()
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return title, text

def classify(text):
    lowered = text.lower()
    hits = {}
    categories = []
    for category, terms in KEYWORDS.items():
        found = sorted({term for term in terms if term in lowered})
        if found:
            categories.append(category)
            hits[category] = found
    return categories, hits

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def safe_filename(url, content_type):
    parsed = urlparse(url)
    name = Path(unquote(parsed.path)).name or "document"
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:90]
    if "." not in name:
        name += ".pdf" if "pdf" in (content_type or "").lower() else ".html"
    return name

def upsert_document(conn, record):
    conn.execute("""
        INSERT INTO documents (
            source_name, source_type, url, final_url, title, published_date,
            content_type, local_path, sha256, extracted_chars, categories,
            keyword_hits, extracted_text, collected_at, status, notes
        ) VALUES (
            :source_name, :source_type, :url, :final_url, :title, :published_date,
            :content_type, :local_path, :sha256, :extracted_chars, :categories,
            :keyword_hits, :extracted_text, :collected_at, :status, :notes
        )
        ON CONFLICT(url) DO UPDATE SET
            final_url=excluded.final_url,
            title=excluded.title,
            content_type=excluded.content_type,
            local_path=excluded.local_path,
            sha256=excluded.sha256,
            extracted_chars=excluded.extracted_chars,
            categories=excluded.categories,
            keyword_hits=excluded.keyword_hits,
            extracted_text=excluded.extracted_text,
            collected_at=excluded.collected_at,
            status=excluded.status,
            notes=excluded.notes
    """, record)
    conn.commit()

def collect_one(conn, source, allowed_domains, session):
    url = source["url"]
    allowed, reason = is_allowed_url(url, allowed_domains)
    if not allowed:
        print(f"[SKIP] {url} — {reason}")
        return
    if not robots_allows(url):
        print(f"[SKIP] robots.txt could not be checked or disallows access: {url}")
        return

    print(f"[GET] {url}")
    try:
        response = session.get(url, timeout=TIMEOUT, stream=True, allow_redirects=True)
        response.raise_for_status()

        final_allowed, final_reason = is_allowed_url(response.url, allowed_domains)
        if not final_allowed:
            print(f"[SKIP] Redirect left allowlist: {final_reason}")
            return

        content_type = response.headers.get("Content-Type", "").split(";")[0].lower()
        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_BYTES:
                print(f"[SKIP] File exceeded {MAX_BYTES} byte limit.")
                return
            chunks.append(chunk)
        body = b"".join(chunks)

        digest = hashlib.sha256(body).hexdigest()
        filename = safe_filename(response.url, content_type)
        # Avoid collisions between documents with the same filename.
        filename = f"{digest[:12]}_{filename}"
        RAW_DIR.mkdir(parents=True, exist_ok=True)
        local_path = RAW_DIR / filename
        local_path.write_bytes(body)

        title = ""
        if "pdf" in content_type or body[:4] == b"%PDF":
            text, error = extract_pdf(local_path)
            title = filename
            if error:
                print(f"[WARN] {error}")
        elif "html" in content_type or b"<html" in body[:1000].lower():
            title, text = extract_html(body)
        else:
            text = ""
            print(f"[WARN] Unsupported content type: {content_type}")

        categories, hits = classify(text)
        record = {
            "source_name": source.get("source_name", ""),
            "source_type": source.get("source_type", ""),
            "url": url,
            "final_url": response.url,
            "title": title,
            "published_date": "",
            "content_type": content_type,
            "local_path": str(local_path.relative_to(BASE_DIR)),
            "sha256": digest,
            "extracted_chars": len(text),
            "categories": json.dumps(categories, ensure_ascii=False),
            "keyword_hits": json.dumps(hits, ensure_ascii=False),
            "extracted_text": text,
            "collected_at": now_iso(),
            "status": "collected" if text.strip() else "downloaded_no_text",
            "notes": source.get("notes", "")
        }
        upsert_document(conn, record)
        print(f"[OK] {title or filename} | {len(text):,} chars | {categories}")
    except requests.RequestException as exc:
        print(f"[ERROR] {url}: {exc}")
    finally:
        time.sleep(DELAY_SECONDS)

def export_data(conn):
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    df = pd.read_sql_query("""
        SELECT id, source_name, source_type, url, final_url, title,
               published_date, content_type, local_path, sha256,
               extracted_chars, categories, keyword_hits, collected_at,
               status, notes
        FROM documents ORDER BY id
    """, conn)
    csv_path = EXPORT_DIR / "document_register.csv"
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    # Export a separate evidence text file for easier review.
    text_df = pd.read_sql_query(
        "SELECT id, title, url, extracted_text FROM documents ORDER BY id", conn
    )
    text_path = EXPORT_DIR / "extracted_text.jsonl"
    with text_path.open("w", encoding="utf-8") as f:
        for row in text_df.to_dict(orient="records"):
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    print(f"\nExported {len(df)} records:")
    print(f"  {csv_path}")
    print(f"  {text_path}")

def main():
    parser = argparse.ArgumentParser(description="Public-source research document miner")
    parser.add_argument("--config", default=str(CONFIG_PATH), help="Path to sources.json")
    parser.add_argument("--export-only", action="store_true", help="Export existing database")
    args = parser.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    conn = connect_db()

    if not args.export_only:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        for source in config.get("sources", []):
            collect_one(conn, source, config["allowed_domains"], session)

    export_data(conn)
    conn.close()

if __name__ == "__main__":
    main()
