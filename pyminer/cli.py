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

from . import collectors, db, dashboard, discover, export, ocr, search, verify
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
    published_date_from_text,
    title_from_text,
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
        guard=discover.allowlist_guard(cfg),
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
    is_pdf = "pdf" in content_type or body[:4] == b"%PDF"
    if is_pdf:
        text, pages, pdf_title, error = extract_pdf(local_path)
        title = pdf_title or title_from_text(text) or local_path.name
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
    if not published and is_pdf:
        # Web pages often hold dates in menus and footers, so the text
        # fallback runs on PDF covers only.
        published = published_date_from_text(text)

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
    max_priority = getattr(args, "priority", None)
    for source in cfg.enabled_sources():
        if max_priority and source.priority > int(max_priority):
            continue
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
    # Core sources first, so a limited run covers the research questions.
    pending.sort(key=lambda source: (source.priority, source.name or source.url))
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
        robots=RobotsCache(
            cfg.settings["user_agent"], guard=discover.allowlist_guard(cfg)
        ),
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
                   type="domain_root", discover="auto", max_pages=3, priority=3)
        )
    return sources


def run_discovery(cfg: Config, conn, args) -> int:
    """Find document URLs for each source and add them to the discovery queue."""
    robots = RobotsCache(
        cfg.settings["user_agent"], guard=discover.allowlist_guard(cfg)
    )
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

    max_priority = getattr(args, "priority", None)
    for source in sources:
        if max_priority and source.priority > int(max_priority):
            continue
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
    review.serve(cfg.db_path, port=args.port, open_browser=args.open, keywords=cfg.keywords)
    return 0


def cmd_dashboard(args) -> int:
    cfg = load_config(args.config)
    dashboard.serve(
        cfg.db_path, port=args.port, open_browser=args.open, config_path=cfg.path,
    )
    return 0


def cmd_verify(args) -> int:
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    result = verify.check_quotes(conn)
    checks = verify.ladder(conn, result)
    conn.close()
    for line in verify.report_lines(result):
        print(line)
    for line in verify.ladder_lines(checks):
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


def cmd_record_status(args) -> int:
    """A named human confirms or rejects one structured collector record."""
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    if args.list:
        for row in conn.execute(
            "SELECT id, collector, document_id, confirmation, confirmed_by, "
            "SUBSTR(fields, 1, 90) AS fields FROM source_records ORDER BY id DESC "
            "LIMIT ?", (int(args.limit or 20),)
        ):
            print(f"  {row['id']:4} doc {str(row['document_id'] or '-'):<4} "
                  f"{row['collector']:<8} {row['confirmation'] or 'unreviewed':<11} "
                  f"{row['confirmed_by'] or '-'}")
            print(f"       {row['fields']}")
        conn.close()
        return 0
    if args.id is None or not args.status:
        print("Give --id and --status (unreviewed, confirmed or rejected).")
        conn.close()
        return 1
    if args.status != "unreviewed" and not args.by:
        print("Give --by with the reviewer name. A record needs a named human reviewer.")
        conn.close()
        return 1
    changed = db.set_record_confirmation(
        conn, args.id, args.status, reviewed_by=args.by or "", now=now_iso(),
    )
    print(f"Record {args.id}: {args.status}" if changed else f"Record {args.id} not found.")
    if not changed:
        conn.close()
        return 1
    if not args.no_export:
        _print_exports(export.export_all(conn, cfg.export_dir))
    conn.close()
    return 0


def cmd_records(args) -> int:
    """Build the source-specific records from stored documents."""
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    counts = collectors.build_records(conn, now_iso(), collector=args.collector)
    for name, count in counts.items():
        print(f"  {name:10} {count}")
    if args.no_export:
        conn.close()
        return 0
    _print_exports(export.export_all(conn, cfg.export_dir))
    conn.close()
    return 0


def cmd_sansad_import(args) -> int:
    """Import an official question-and-answer sheet from CSV."""
    cfg = load_config(args.config)
    try:
        rows = collectors.read_sansad_csv(args.file)
    except (OSError, ValueError) as exc:
        print(f"[ERROR] {exc}")
        return 1
    if not rows:
        print("No rows with a question or an answer were found.")
        return 1
    conn = db.connect(cfg.db_path)
    stored = collectors.import_sansad(conn, rows, now_iso())
    print(f"Imported {stored} question(s) from {args.file}.")
    if not args.no_export:
        _print_exports(export.export_all(conn, cfg.export_dir))
    conn.close()
    return 0


def cmd_sansad_template(args) -> int:
    cfg = load_config(args.config)
    path = Path(args.file) if args.file else cfg.data_dir / "sansad_qa_template.csv"
    collectors.sansad_template(path)
    print(f"Wrote an empty sheet: {path}")
    print("Fill it with official questions and answers, then run:")
    print(f"  python miner.py sansad-import --file \"{path}\"")
    return 0


def cmd_evidence_status(args) -> int:
    """A human marks a code as verified or rejected."""
    cfg = load_config(args.config)
    conn = db.connect(cfg.db_path)
    if args.list:
        counts = db.evidence_status_counts(conn)
        print("Evidence by verification status: " + ", ".join(
            f"{name} {count}" for name, count in counts.items()))
        for row in conn.execute(
            "SELECT id, document_id, page_number, verification_status, theme, "
            "SUBSTR(quote, 1, 90) AS quote FROM evidence ORDER BY id DESC LIMIT ?",
            (int(args.limit or 20),),
        ):
            print(f"  {row['id']:4} doc {row['document_id']:<4} p{row['page_number'] or '-'} "
                  f"{row['verification_status']:<10} {row['theme'] or '-'}")
            print(f"       {row['quote']}")
        conn.close()
        return 0
    if args.id is None or not (args.status or args.context or args.source):
        print("Give --id and at least one of --status, --context or --source "
              "(--status is unreviewed, verified or rejected).")
        conn.close()
        return 1
    if not args.by:
        print("Give --by with the reviewer name. A code needs a named human reviewer.")
        conn.close()
        return 1
    changed = False
    if args.status:
        changed = db.set_evidence_verification(
            conn, args.id, args.status, reviewed_by=args.by, now=now_iso(),
            relevance=args.relevance,
        )
        print(f"Evidence {args.id}: {args.status}" if changed else f"Evidence {args.id} not found.")
    if args.context or args.source:
        db.set_evidence_checks(
            conn, args.id, context=True if args.context else None,
            source=True if args.source else None, reviewed_by=args.by, now=now_iso(),
        )
        print(f"Evidence {args.id}: context checked {bool(args.context)}, "
              f"source checked {bool(args.source)}")
        changed = True
    if not changed:
        conn.close()
        return 1
    if not args.no_export:
        _print_exports(export.export_all(conn, cfg.export_dir))
    conn.close()
    return 0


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
    mine.add_argument("--priority", type=int, choices=[1, 2, 3], default=None,
                      help="Collect sources at this priority or better (1 is core)")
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
    disc.add_argument("--priority", type=int, choices=[1, 2, 3], default=None,
                      help="Use sources at this priority or better (1 is core)")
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

    dash_cmd = sub.add_parser("dashboard", help="Open the local control dashboard")
    dash_cmd.add_argument("--config", default=argparse.SUPPRESS)
    dash_cmd.add_argument("--port", type=int, default=8766)
    dash_cmd.add_argument("--open", action="store_true", help="Open the browser")
    dash_cmd.set_defaults(func=cmd_dashboard)

    rec = sub.add_parser("records", help="Build source-specific records (CERT-In, CAG, MoD/DRDO)")
    rec.add_argument("--config", default=argparse.SUPPRESS)
    rec.add_argument("--collector", choices=["cert_in", "cag", "mod_drdo"], default=None)
    rec.add_argument("--no-export", action="store_true", help="Skip export after the build")
    rec.set_defaults(func=cmd_records)

    san = sub.add_parser("sansad-import", help="Import a parliamentary Q&A sheet from CSV")
    san.add_argument("--config", default=argparse.SUPPRESS)
    san.add_argument("--file", required=True, help="CSV file to import")
    san.add_argument("--no-export", action="store_true")
    san.set_defaults(func=cmd_sansad_import)

    tpl = sub.add_parser("sansad-template", help="Write an empty parliamentary Q&A sheet")
    tpl.add_argument("--config", default=argparse.SUPPRESS)
    tpl.add_argument("--file", default=None, help="Where to write the sheet")
    tpl.set_defaults(func=cmd_sansad_template)

    stat_ev = sub.add_parser("evidence-status", help="Verify or reject an evidence code")
    stat_ev.add_argument("--config", default=argparse.SUPPRESS)
    stat_ev.add_argument("--id", type=int, default=None)
    stat_ev.add_argument("--status", choices=list(db.VERIFICATION_STATUSES), default=None)
    stat_ev.add_argument("--by", default="", help="Reviewer name")
    stat_ev.add_argument("--relevance", default=None, help="Why the quote matters")
    stat_ev.add_argument("--context", action="store_true",
                         help="Mark the surrounding passage as checked")
    stat_ev.add_argument("--source", action="store_true",
                         help="Mark the original file and issuer as checked")
    stat_ev.add_argument("--list", action="store_true", help="Show the current status")
    stat_ev.add_argument("--limit", type=int, default=20)
    stat_ev.add_argument("--no-export", action="store_true")
    stat_ev.set_defaults(func=cmd_evidence_status)

    stat_rec = sub.add_parser(
        "record-status", help="Confirm or reject a structured collector record"
    )
    stat_rec.add_argument("--config", default=argparse.SUPPRESS)
    stat_rec.add_argument("--id", type=int, default=None)
    stat_rec.add_argument("--status", choices=list(db.RECORD_CONFIRMATIONS), default=None)
    stat_rec.add_argument("--by", default="", help="Reviewer name")
    stat_rec.add_argument("--list", action="store_true", help="Show record statuses")
    stat_rec.add_argument("--limit", type=int, default=20)
    stat_rec.add_argument("--no-export", action="store_true")
    stat_rec.set_defaults(func=cmd_record_status)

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
                 "discover", "no_discovered", "domains", "approve", "reject", "open",
                 "context", "source"):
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
    if not hasattr(args, "priority"):
        args.priority = None
    for value in ("collector", "file", "relevance", "by", "status", "id"):
        if not hasattr(args, value):
            setattr(args, value, None)
    if not hasattr(args, "list"):
        args.list = 30
    if not hasattr(args, "show"):
        args.show = "pending"
    return args.func(args)
