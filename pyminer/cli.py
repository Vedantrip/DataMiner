from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import replace
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from . import db, discover, export, ocr, search, verify
from .classify import DEFAULT_KEYWORDS, classify
from .config import Config, Source, is_allowed_url, load_config, normalise_host, validate_config
from .extract import (
    date_from_url,
    detect_language,
    extract_html,
    extract_pdf,
    guess_document_type,
    issuer_for,
    normalise_date,
    published_date_from_meta,
    safe_filename,
    sha256_bytes,
)
from .fetch import HostThrottle, RobotsCache, fetch, make_session


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Context:
    cfg: Config
    robots: RobotsCache
    throttle: HostThrottle
    keywords: dict = field(default_factory=lambda: DEFAULT_KEYWORDS)
    # sha256 -> document id. -1 means this run has claimed the content but not
    # stored the document yet.
    digests: dict = field(default_factory=dict)
    _digest_lock: threading.Lock = field(default_factory=threading.Lock)
    _local: threading.local = field(default_factory=threading.local)

    def claim_digest(self, digest: str) -> int | None:
        """Return None if this worker owns new content, else the stored id (or -1)."""
        with self._digest_lock:
            if digest in self.digests:
                return self.digests[digest]
            self.digests[digest] = -1
            return None

    def set_digest(self, digest: str, doc_id: int) -> None:
        with self._digest_lock:
            self.digests[digest] = doc_id

    def release_digest(self, digest: str) -> None:
        with self._digest_lock:
            if self.digests.get(digest) == -1:
                del self.digests[digest]

    def session(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = make_session(self.cfg.settings["user_agent"])
            self._local.session = session
        return session


def _host(url: str) -> str:
    return normalise_host(urlparse(url).hostname)


def _empty_record(source: Source) -> dict:
    return {
        "source_name": source.name,
        "source_type": source.type,
        "url": source.url,
        "final_url": "",
        "title": "",
        "issuer": issuer_for(_host(source.url)),
        "document_type": "",
        "published_date": "",
        "content_type": "",
        "language": "",
        "pages": 0,
        "local_path": "",
        "sha256": "",
        "extracted_chars": 0,
        "text_quality": 0.0,
        "categories": "[]",
        "category_scores": "{}",
        "keyword_hits": "{}",
        "extracted_text": "",
        "collected_at": now_iso(),
        "status": "pending",
        "duplicate_of": None,
        "notes": source.notes,
    }


def process_one(source: Source, ctx: Context) -> tuple[dict, list[str]]:
    """Collect one source. Returns the record to store and log lines."""
    cfg = ctx.cfg
    messages: list[str] = []
    record = _empty_record(source)

    allowed, reason = is_allowed_url(source.url, cfg.allowed_domains)
    if not allowed:
        record["status"] = "failed_policy"
        record["notes"] = f"{source.notes} | {reason}".strip(" |")
        return record, [f"[SKIP] {source.url} - {reason}"]

    robots_ok, robots_reason = ctx.robots.allows(source.url)
    if not robots_ok:
        record["status"] = "failed_robots"
        record["notes"] = f"{source.notes} | {robots_reason}".strip(" |")
        return record, [f"[SKIP] {source.url} - {robots_reason}"]

    result = fetch(
        source.url,
        ctx.session(),
        ctx.throttle,
        timeout=float(cfg.settings["timeout"]),
        max_bytes=int(cfg.settings["max_bytes"]),
        max_retries=int(cfg.settings["max_retries"]),
    )
    if not result.ok:
        record["status"] = "failed_download"
        record["notes"] = f"{source.notes} | {result.error}".strip(" |")
        return record, [f"[ERROR] {source.url} - {result.error}"]

    redirect_ok, redirect_reason = is_allowed_url(result.final_url, cfg.allowed_domains)
    if not redirect_ok:
        record["status"] = "failed_policy"
        record["notes"] = f"{source.notes} | redirect: {redirect_reason}".strip(" |")
        return record, [f"[SKIP] {source.url} - redirect left allowlist: {redirect_reason}"]

    body = result.body
    digest = sha256_bytes(body)
    content_type = result.content_type

    # Check the hash before writing anything. Known content costs one lookup.
    existing_id = ctx.claim_digest(digest)
    if existing_id is not None:
        record.update(
            {
                "final_url": result.final_url,
                "content_type": content_type,
                "sha256": digest,
                "status": "duplicate",
                "duplicate_of": existing_id if existing_id > 0 else None,
            }
        )
        return record, [
            f"[DUP] {source.label} - same content already stored (document {existing_id if existing_id > 0 else 'in this run'})"
        ]

    cfg.raw_dir.mkdir(parents=True, exist_ok=True)
    local_path = cfg.raw_dir / f"{digest[:12]}_{safe_filename(result.final_url, content_type)}"
    if not local_path.exists():
        local_path.write_bytes(body)

    text = ""
    pages = 0
    title = ""
    meta: dict[str, str] = {}
    if "pdf" in content_type or body[:4] == b"%PDF":
        text, pages, pdf_title, error = extract_pdf(local_path)
        title = pdf_title or local_path.name
        if error:
            messages.append(f"[WARN] {source.url} - {error}")
            record["status"] = "failed_extract"
    elif "html" in content_type or b"<html" in body[:1000].lower():
        title, text, meta = extract_html(body)
        record["status"] = "collected"
    else:
        messages.append(f"[WARN] {source.url} - unsupported content type: {content_type}")
        record["status"] = "downloaded_no_text"

    if text.strip() and record["status"] not in {"failed_extract"}:
        record["status"] = "collected"

    # A scan with almost no text per page is stored, then queued for OCR.
    # HTML pages have no page count, so they are never marked for OCR.
    quality = ocr.text_quality(text, pages)
    record["text_quality"] = quality["score"]
    if quality["needs_ocr"] and record["status"] == "collected":
        record["status"] = "needs_ocr"
        messages.append(f"[OCR] {source.url} - low text quality ({quality['chars_per_page']} chars/page)")

    published = published_date_from_meta(meta)
    if not published:
        published = normalise_date(meta.get("citation_date")) or date_from_url(result.final_url)

    categories, hits, scores = classify(text, ctx.keywords)
    record.update(
        {
            "final_url": result.final_url,
            "title": title.strip()[:400],
            "issuer": issuer_for(_host(result.final_url)),
            "document_type": guess_document_type(result.final_url, title, content_type),
            "published_date": published,
            "content_type": content_type,
            "language": detect_language(text),
            "pages": pages,
            "local_path": str(local_path.relative_to(cfg.path.parent)) if local_path.is_relative_to(cfg.path.parent) else str(local_path),
            "sha256": digest,
            "extracted_chars": len(text),
            "categories": json.dumps(categories, ensure_ascii=False),
            "category_scores": json.dumps(scores, ensure_ascii=False),
            "keyword_hits": json.dumps(hits, ensure_ascii=False),
            "extracted_text": text,
        }
    )
    messages.append(
        f"[OK] {source.name or source.url} | {len(text):,} chars | {categories or '-'}"
    )
    return record, messages


def select_sources(cfg: Config, args, conn=None) -> list[Source]:
    pending = []
    for source in cfg.enabled_sources():
        if args.source:
            needle = args.source.lower()
            if needle not in source.url.lower() and needle not in source.name.lower():
                continue
        pending.append(source)

    # URLs found by discovery join the queue without being pasted into sources.json.
    if conn is not None and not getattr(args, "no_discovered", False):
        for row in db.pending_discovered(conn, require_approval=bool(cfg.discovery.get("require_approval"))):
            label = f"{row['source_name']} (discovered)" if row.get("source_name") else "Discovered URL"
            source = Source(url=row["url"], name=label, type="discovered")
            if args.source:
                needle = args.source.lower()
                if needle not in source.url.lower() and needle not in source.name.lower():
                    continue
            pending.append(source)
    return pending


def filter_pending(sources, states, args) -> tuple[list[Source], int]:
    selected = []
    skipped = 0
    for source in sources:
        status = states.get(source.url, "")
        if status and not args.refresh:
            retry = args.retry_failed and status.startswith("failed")
            if not retry:
                skipped += 1
                continue
        selected.append(source)
    if args.limit is not None:
        if len(selected) > args.limit:
            skipped += len(selected) - args.limit
            selected = selected[: args.limit]
    return selected, skipped


def cmd_mine(args) -> int:
    cfg = load_config(args.config)
    if cfg.problems:
        for problem in cfg.problems:
            print(f"[CONFIG] {problem}")
    conn = db.connect(cfg.db_path)
    states = db.known_states(conn)

    if getattr(args, "discover", False):
        run_discovery(cfg, conn, args)
        states = db.known_states(conn)

    sources = select_sources(cfg, args, conn)
    selected, skipped = filter_pending(sources, states, args)

    if args.dry_run:
        print(f"{len(selected)} source(s) would be collected, {skipped} skipped as done.")
        for source in selected:
            print(f"  - {source.label}: {source.url}")
        conn.close()
        return 0 if not cfg.problems else 1

    if args.export_only:
        written = export.export_all(conn, cfg.export_dir)
        _print_exports(written)
        conn.close()
        return 0

    workers = max(1, int(args.workers or cfg.settings["workers"]))
    ctx = Context(
        cfg=cfg,
        robots=RobotsCache(cfg.settings["user_agent"]),
        throttle=HostThrottle(args.delay if args.delay is not None else cfg.settings["delay_seconds"]),
        keywords=cfg.keywords or DEFAULT_KEYWORDS,
        digests=db.digest_index(conn),
    )

    started_at = now_iso()
    summary = {"selected": len(selected), "collected": 0, "duplicates": 0, "skipped": skipped, "failed": 0, "workers": workers}
    print(f"Collecting {len(selected)} source(s) with {workers} worker(s); {skipped} skipped.")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(process_one, source, ctx): source for source in selected}
        for future in as_completed(futures):
            source = futures[future]
            try:
                record, messages = future.result()
            except Exception as exc:  # keep the run going if one source breaks
                record, messages = _empty_record(source), [f"[FAIL] {source.label} - {exc}"]
                record["status"] = "failed_internal"
            for message in messages:
                print(message)
            if record["status"] == "pending":
                continue
            digest = record.get("sha256") or ""
            if digest and record["status"] in db.DONE_STATUSES and record["status"] != "duplicate":
                # Safety net for two workers finding the same content at once.
                duplicate_of = db.find_duplicate(conn, digest, record["url"])
                if duplicate_of:
                    record["duplicate_of"] = duplicate_of
                    record["status"] = "duplicate"
                    record["extracted_text"] = ""
                    record["extracted_chars"] = 0
            if record["status"] == "duplicate":
                summary["duplicates"] += 1
                _drop_raw_file(conn, cfg, record)

            doc_id = db.upsert_document(conn, record)
            if digest:
                if record["status"].startswith("failed"):
                    ctx.release_digest(digest)
                elif record["status"] == "duplicate":
                    ctx.set_digest(digest, int(record.get("duplicate_of") or 0))
                else:
                    ctx.set_digest(digest, doc_id)
                    db.link_duplicates(conn, digest, doc_id)

            if record["status"] in db.DONE_STATUSES:
                summary["collected"] += 1
            elif record["status"].startswith("failed"):
                summary["failed"] += 1

    if not args.no_export:
        written = export.export_all(conn, cfg.export_dir)
        _print_exports(written)
    db.reconcile_discovered(conn)
    db.record_run(conn, started_at, now_iso(), summary)
    print(
        f"\nRun done: {summary['collected']} stored ({summary['duplicates']} duplicate), "
        f"{summary['failed']} failed, {skipped} already done."
    )
    conn.close()
    return 0


def domain_sources(cfg: Config) -> list[Source]:
    """One root seed for every allowlisted domain that has no config source."""
    covered = {_host(source.url) for source in cfg.sources}
    sources = []
    for domain in cfg.allowed_domains:
        if any(host == domain or host.endswith("." + domain) for host in covered):
            continue
        sources.append(
            Source(url=f"https://{domain}/", name=f"{domain} (root)",
                   type="domain_root", discover="auto", max_pages=3)
        )
    return sources


def run_discovery(cfg: Config, conn, args) -> int:
    """Find document URLs for each source and add them to the discovery queue."""
    robots = RobotsCache(cfg.settings["user_agent"])
    throttle = HostThrottle(
        getattr(args, "delay", None) if getattr(args, "delay", None) is not None else cfg.settings["delay_seconds"]
    )
    session = discover.new_session(cfg)
    mode = getattr(args, "mode", None)
    max_pages = getattr(args, "max_pages", None)
    max_urls = getattr(args, "max_urls", None)
    dry_run = bool(getattr(args, "dry_run", False))
    found_total = 0

    sources = cfg.enabled_sources()
    if getattr(args, "domains", False) or cfg.discovery.get("scan_all_domains"):
        sources = sources + domain_sources(cfg)

    for source in sources:
        if getattr(args, "source", None):
            needle = args.source.lower()
            if needle not in source.url.lower() and needle not in source.name.lower():
                continue
        source = replace(
            source,
            discover=(mode or source.discover or cfg.discovery["mode"]),
            max_pages=max_pages or source.max_pages,
            max_urls=max_urls or source.max_urls,
        )
        links = discover.discover_source(source, cfg, robots, session, throttle)
        rows = [
            {
                "url": link["url"],
                "host": _host(link["url"]),
                "source_name": source.name,
                "found_via": f"{source.type or 'source'}:{source.discover}",
                "title": link.get("title", ""),
                "score": link.get("score", 0),
            }
            for link in links
        ]
        found_total += len(rows)
        print(f"[FOUND] {source.label}: {len(rows)} URL(s)")
        if dry_run:
            for row in rows[:10]:
                print(f"    {row['url']}")
            continue
        db.upsert_discovered(conn, rows, now_iso())
        for row in rows[:3]:
            print(f"    {row['url']}")

    conn.commit()
    if not dry_run:
        queue = db.pending_discovered(conn)
        print(f"Discovery added {found_total} URL(s); {len(queue)} waiting in the queue.")
    return found_total


def cmd_queue(args) -> int:
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    if args.approve or args.reject:
        changed = db.set_queue_decisions(
            conn, approve=bool(args.approve), pattern=args.pattern, source=args.source,
            min_score=args.min_score, limit=args.limit,
        )
        print(f"{'Approved' if args.approve else 'Rejected'} {changed} URL(s).")
    summary = db.queue_summary(conn)
    print(
        f"Queue: {summary['new']} new - {summary['approved']} approved, "
        f"{summary['rejected']} rejected, {summary['pending']} unreviewed"
    )
    rows = db.queue_rows(conn, decision=args.show, limit=args.list)
    for row in rows:
        mark = {1: "+", 0: "-", None: "?"}[row["approved"]]
        print(f"  {mark} [{row['score']:5.1f}] {row['url'][:110]}")
    conn.close()
    return 0


def cmd_ocr(args) -> int:
    cfg = load_config(args.config)
    available, message = ocr.ocr_available()
    if not available:
        print(message)
        return 1
    conn = db.connect(cfg.db_path)
    rows = conn.execute(
        "SELECT id, title, local_path, pages, status FROM documents "
        "WHERE status = 'needs_ocr' OR (status = 'downloaded_no_text' AND pages > 0) "
        "ORDER BY id LIMIT ?",
        (int(args.limit or 10),),
    ).fetchall()
    if not rows:
        print("No documents need OCR.")
        conn.close()
        return 0
    for row in rows:
        path = Path(row["local_path"])
        if not path.is_absolute():
            path = cfg.path.parent / row["local_path"]
        if not path.exists():
            print(f"[SKIP] {row['title']} - file missing: {path}")
            continue
        text, pages, error = ocr.ocr_pdf(path, lang=args.lang)
        if error:
            print(f"[FAIL] {row['title']} - {error}")
            break
        quality = ocr.text_quality(text, pages or 1)
        status = "collected" if text.strip() and not quality["needs_ocr"] else "downloaded_no_text"
        db.update_document_text(conn, row["id"], text, quality["score"], status)
        print(f"[OCR] {row['title']} - {len(text):,} chars, quality {quality['score']:.2f}, {status}")
    conn.close()
    return 0


def cmd_search(args) -> int:
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    try:
        indexed = conn.execute("SELECT COUNT(*) FROM documents_fts").fetchone()[0]
    except sqlite3.OperationalError:
        indexed = 0
    if indexed == 0:
        print(f"Building the search index: {search.build_index(conn)} document(s).")
    hits = search.search_documents(conn, args.query, limit=args.limit)
    if not hits:
        print("No matches.")
    for hit in hits:
        page = f"page {hit['page_number']}" if hit.get("page_number") else "page unknown"
        print(f"\n{hit['title'] or '(no title)'} | {page} | {hit['url']}")
        print(f"  {hit['snippet']}")
    conn.close()
    return 0


def cmd_search_index(args) -> int:
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    count = search.build_index(conn)
    print(f"Indexed {count} document(s).")
    conn.close()
    return 0


def cmd_review(args) -> int:
    from . import review

    cfg = load_config(args.config)
    review.serve(cfg.db_path, port=args.port, open_browser=args.open)
    return 0


def cmd_verify(args) -> int:
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    result = verify.check_quotes(conn)
    conn.close()
    for line in verify.report_lines(result):
        print(line)
    problems = result[verify.WRONG_PAGE] + result[verify.MISSING] + result[verify.NO_TEXT]
    return 1 if problems else 0


def cmd_discover(args) -> int:
    cfg = load_config(args.config)
    if cfg.problems:
        for problem in cfg.problems:
            print(f"[CONFIG] {problem}")
    conn = db.connect(cfg.db_path)
    run_discovery(cfg, conn, args)
    conn.close()
    return 0


def _drop_raw_file(conn, cfg: Config, record: dict) -> None:
    """Keep one copy of the content. Remove this duplicate file only if no other row uses it."""
    stored = record.get("local_path") or ""
    record["extracted_text"] = ""
    record["extracted_chars"] = 0
    if not stored:
        return
    shared = conn.execute(
        "SELECT 1 FROM documents WHERE local_path = ? AND url != ? LIMIT 1",
        (stored, record["url"]),
    ).fetchone()
    if shared:
        return
    path = Path(stored)
    if not path.is_absolute():
        path = cfg.path.parent / stored
    try:
        path.unlink(missing_ok=True)
        record["local_path"] = ""
    except OSError:
        pass


def _print_exports(written: dict[str, Path]) -> None:
    print("\nExported:")
    for name, path in written.items():
        print(f"  {name:12} {path}")


def cmd_export(args) -> int:
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    _print_exports(export.export_all(conn, cfg.export_dir))
    conn.close()
    return 0


def cmd_stats(args) -> int:
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    summary = db.summary_rows(conn)
    print(f"Documents: {summary['documents']}  Characters: {summary['characters']:,}  Unique files: {summary['unique_files']}")
    for label, key in (("Status", "by_status"), ("Source", "by_source"), ("Type", "by_type"),
                       ("Category", "by_category"), ("Discovered queue", "discovery"),
                       ("Evidence codes", "evidence")):
        rows = summary[key]
        if not rows:
            continue
        print(f"\n{label}:")
        for row in rows:
            name = next(
                (row[key] for key in ("status", "source_name", "document_type",
                                      "categories", "evidence_type") if row.get(key)),
                "(none)",
            )
            print(f"  {str(name)[:60]:60} {row['count']}")
    conn.close()
    return 0


def cmd_validate(args) -> int:
    cfg = load_config(args.config)
    print(f"Config: {cfg.path}")
    print(f"Allowed domains: {len(cfg.allowed_domains)}")
    print(f"Sources: {len(cfg.sources)} ({len(cfg.enabled_sources())} enabled)")
    print(f"Keyword categories: {len(cfg.keywords or DEFAULT_KEYWORDS)}")
    if cfg.problems:
        for problem in cfg.problems:
            print(f"[PROBLEM] {problem}")
        return 1
    print("No problems found.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="miner", description="Public-source research document miner"
    )
    parser.add_argument("--config", default=None, help="Path to sources.json")
    sub = parser.add_subparsers(dest="command")

    mine = sub.add_parser("mine", help="Collect pending sources and export")
    mine.add_argument("--config", default=argparse.SUPPRESS)
    mine.add_argument("--workers", type=int, default=None, help="Parallel downloads")
    mine.add_argument("--delay", type=float, default=None, help="Seconds between requests to one host")
    mine.add_argument("--limit", type=int, default=None, help="Collect at most N sources")
    mine.add_argument("--source", default=None, help="Only sources whose name or URL contains this text")
    mine.add_argument("--refresh", action="store_true", help="Collect URLs that are already stored")
    mine.add_argument("--retry-failed", action="store_true", help="Retry sources that failed before")
    mine.add_argument("--dry-run", action="store_true", help="Show what would be collected")
    mine.add_argument("--export-only", action="store_true", help="Only export the database")
    mine.add_argument("--no-export", action="store_true", help="Skip export after collection")
    mine.add_argument("--discover", action="store_true", help="Find new URLs before collecting")
    mine.add_argument("--no-discovered", action="store_true", help="Ignore URLs found by discovery")
    mine.set_defaults(func=cmd_mine)

    disc = sub.add_parser("discover", help="Find document URLs from sitemaps and listing pages")
    disc.add_argument("--config", default=argparse.SUPPRESS)
    disc.add_argument("--source", default=None, help="Only sources whose name or URL contains this text")
    disc.add_argument("--mode", choices=["auto", "sitemap", "listing", "none"], default=None)
    disc.add_argument("--max-pages", type=int, default=None, help="Listing pages per source")
    disc.add_argument("--max-urls", type=int, default=None, help="URLs kept per source")
    disc.add_argument("--delay", type=float, default=None, help="Seconds between requests to one host")
    disc.add_argument("--dry-run", action="store_true", help="Show results without saving them")
    disc.add_argument("--domains", action="store_true", help="Also use the root page of every allowlisted domain")
    disc.set_defaults(func=cmd_discover)

    queue = sub.add_parser("queue", help="Review the discovery queue before collection")
    queue.add_argument("--config", default=argparse.SUPPRESS)
    queue.add_argument("--show", choices=["pending", "approved", "rejected"], default="pending")
    queue.add_argument("--list", type=int, default=30, help="Rows to print")
    queue.add_argument("--approve", action="store_true", help="Approve matching URLs")
    queue.add_argument("--reject", action="store_true", help="Reject matching URLs")
    queue.add_argument("--pattern", default=None, help="Only URLs that contain this text")
    queue.add_argument("--min-score", type=float, default=None)
    queue.add_argument("--limit", type=int, default=None)
    queue.set_defaults(func=cmd_queue)

    run_ocr = sub.add_parser("ocr", help="Read scanned PDFs again with OCR")
    run_ocr.add_argument("--config", default=argparse.SUPPRESS)
    run_ocr.add_argument("--limit", type=int, default=10)
    run_ocr.add_argument("--lang", default="eng", help="Tesseract language code")
    run_ocr.set_defaults(func=cmd_ocr)

    verify_cmd = sub.add_parser("verify", help="Check that every quote is in the stored text")
    verify_cmd.add_argument("--config", default=argparse.SUPPRESS)
    verify_cmd.set_defaults(func=cmd_verify)

    search_cmd = sub.add_parser("search", help="Search stored text and see the page number")
    search_cmd.add_argument("--config", default=argparse.SUPPRESS)
    search_cmd.add_argument("query", help="Words to find")
    search_cmd.add_argument("--limit", type=int, default=10)
    search_cmd.set_defaults(func=cmd_search)

    index_cmd = sub.add_parser("search-index", help="Rebuild the full-text search index")
    index_cmd.add_argument("--config", default=argparse.SUPPRESS)
    index_cmd.set_defaults(func=cmd_search_index)

    review_cmd = sub.add_parser("review", help="Open the local evidence coding screen")
    review_cmd.add_argument("--config", default=argparse.SUPPRESS)
    review_cmd.add_argument("--port", type=int, default=8765)
    review_cmd.add_argument("--open", action="store_true", help="Open the browser")
    review_cmd.set_defaults(func=cmd_review)

    exp = sub.add_parser("export", help="Write CSV, JSONL and summary files")
    exp.add_argument("--config", default=argparse.SUPPRESS)
    exp.set_defaults(func=cmd_export)

    stats = sub.add_parser("stats", help="Show database counts")
    stats.add_argument("--config", default=argparse.SUPPRESS)
    stats.set_defaults(func=cmd_stats)

    valid = sub.add_parser("validate", help="Check the config without collecting")
    valid.add_argument("--config", default=argparse.SUPPRESS)
    valid.set_defaults(func=cmd_validate)
    return parser


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # Backwards compatible: plain `python miner.py` collects and exports.
        args = parser.parse_args(["mine"])
    if not hasattr(args, "limit"):
        args.limit = None
    for flag in ("refresh", "retry_failed", "dry_run", "export_only", "no_export",
                 "discover", "no_discovered", "domains", "approve", "reject", "open"):
        if not hasattr(args, flag):
            setattr(args, flag, False)
    for value in ("mode", "max_pages", "max_urls"):
        if not hasattr(args, value):
            setattr(args, value, None)
    if not hasattr(args, "source"):
        args.source = None
    if not hasattr(args, "workers"):
        args.workers = None
    if not hasattr(args, "delay"):
        args.delay = None
    if not hasattr(args, "lang"):
        args.lang = "eng"
    if not hasattr(args, "port"):
        args.port = 8765
    if not hasattr(args, "pattern"):
        args.pattern = None
    if not hasattr(args, "min_score"):
        args.min_score = None
    if not hasattr(args, "list"):
        args.list = 30
    if not hasattr(args, "show"):
        args.show = "pending"
    return args.func(args)
