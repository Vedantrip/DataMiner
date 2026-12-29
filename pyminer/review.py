from __future__ import annotations

import csv
import io
import json
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import db, suggest, verify
from .classify import DEFAULT_KEYWORDS
from .search import build_index


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Evidence review</title>
<style>
  :root { color-scheme: light; --line: #d7d7d7; --ink: #1d1d1f; --muted: #666; }
  * { box-sizing: border-box; }
  body { margin: 0; height: 100vh; display: flex; flex-direction: column; overflow: hidden;
         overflow-wrap: anywhere;
         font: 15px/1.45 system-ui, -apple-system, Segoe UI, sans-serif; color: var(--ink); }
  header { flex: 0 0 auto; display: flex; gap: 12px; align-items: center; padding: 10px 14px; border-bottom: 1px solid var(--line); flex-wrap: wrap; }
  header h1 { font-size: 16px; margin: 0 8px 0 0; }
  input, select, textarea, button { font: inherit; padding: 6px 8px; border: 1px solid var(--line); border-radius: 6px; background: #fff; }
  button { cursor: pointer; }
  button.primary { background: #1a5fb4; border-color: #1a5fb4; color: #fff; }
  /* The header wraps on a narrow screen, so the bar takes its real height. */
  main { flex: 1 1 auto; min-height: 0; display: grid; grid-template-columns: 340px minmax(0, 1fr); }
  #list { border-right: 1px solid var(--line); overflow: auto; min-height: 0; background: #fff; }
  .item { display: block; width: 100%; text-align: left; padding: 10px 12px; border: 0;
          border-bottom: 1px solid #eee; border-radius: 0; background: #fff;
          color: inherit; font: inherit; cursor: pointer; }
  .item:hover { background: #f6f8fb; }
  .item:focus-visible { outline: 2px solid #1a5fb4; outline-offset: -2px; }
  .item.active { background: #eaf1fb; }
  .item .title { font-weight: 600; }
  .item .meta { color: var(--muted); font-size: 12px; }
  .badge { display: inline-block; padding: 0 6px; border-radius: 10px; background: #eef; font-size: 12px; }
  #doc { overflow: auto; min-width: 0; padding: 14px 18px; }
  @media (max-width: 900px) {
    main { grid-template-columns: minmax(0, 1fr); grid-template-rows: minmax(120px, 35vh) minmax(0, 1fr); }
    #list { border-right: 0; border-bottom: 1px solid var(--line); }
    form { grid-template-columns: 1fr 1fr; }
  }
  #doc h2 { font-size: 18px; margin: 0 0 6px; }
  #docmeta { color: var(--muted); font-size: 13px; margin-bottom: 12px; }
  #text { white-space: pre-wrap; font: 14px/1.55 ui-monospace, Consolas, monospace; background: #fcfcfc; border: 1px solid var(--line); border-radius: 8px; padding: 12px; margin: 14px 0; }
  .code { border: 1px solid var(--line); border-left: 4px solid #1a5fb4; border-radius: 6px; padding: 8px 10px; margin-bottom: 8px; }
  #suggestions { margin: 10px 0; }
  .sug { border: 1px dashed #b7c9e7; border-radius: 6px; padding: 8px 10px; margin-bottom: 6px; cursor: pointer; background: #f6f9fd; }
  .sug:hover { background: #eaf1fb; }
  .sug .score { color: #1a5fb4; font-size: 12px; }
  .sug .terms { color: var(--muted); font-size: 12px; }
  .code .quote { font-style: italic; margin: 4px 0; }
  .code .meta { color: var(--muted); font-size: 12px; }
  .code .actions { display: flex; gap: 6px; margin-top: 6px; flex-wrap: wrap; }
  .code.verified { border-left-color: #1e7a3c; }
  .code.rejected { border-left-color: #c0392b; opacity: .75; }
  .code .badge.verified { background: #e6f4ea; }
  .code .badge.rejected { background: #fde2e2; }
  form { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; border: 1px solid var(--line); border-radius: 8px; padding: 12px; background: #fafafa; }
  form .wide { grid-column: 1 / -1; }
  form label { display: grid; gap: 3px; font-size: 12px; color: var(--muted); }
  .hint { color: var(--muted); font-size: 12px; }
</style>
</head>
<body>
<header>
  <h1>Evidence review</h1>
  <input id="q" placeholder="Search text, e.g. agentic ai" size="28">
  <select id="filter">
    <option value="all">All documents</option>
    <option value="uncoded">Uncoded only</option>
  </select>
  <button id="go">Search</button>
  <span class="hint" id="stats"></span>
  <a href="/api/coding-sheet.csv" download>Download coding sheet</a>
</header>
<main>
  <section id="list"></section>
  <section id="doc">
    <h2 id="title">Pick a document</h2>
    <div id="docmeta"></div>
    <div id="codes"></div>
    <div id="suggestions"></div>
    <form id="form">
      <label>Page <input id="page" type="number" min="1"></label>
      <label>Evidence type <select id="etype"></select></label>
      <label>Coder <input id="coder" placeholder="your name"></label>
      <label>Ministry <input id="ministry"></label>
      <label>Project <input id="project"></label>
      <label>Theme <input id="theme"></label>
      <label class="wide">Quote
        <textarea id="quote" rows="3" placeholder="Select text on the page, or type the quote"></textarea>
      </label>
      <label class="wide">Notes <input id="notes"></label>
      <div class="wide"><button class="primary" id="save">Save code</button></div>
    </form>
    <pre id="text"></pre>
  </section>
</main>
<script>
const TYPES = ["reported_incident","controlled_demonstration","policy_statement",
  "capability_announcement","procurement_record","audit_finding","budget_figure","other"];
let current = null;

const $ = (id) => document.getElementById(id);
const etype = $("etype");
TYPES.forEach((t) => { const o = document.createElement("option"); o.value = t; o.textContent = t.replace(/_/g, " "); etype.appendChild(o); });
$("coder").value = localStorage.getItem("coder") || "";
$("coder").onchange = () => localStorage.setItem("coder", $("coder").value);

async function api(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) { throw new Error(await response.text()); }
  return response.json();
}

function meta(item) {
  return [item.published_date, item.issuer || item.source_name, item.document_type,
          item.extracted_chars ? item.extracted_chars.toLocaleString() + " chars" : ""]
    .filter(Boolean).join(" · ");
}

async function loadDocs() {
  const q = $("q").value.trim();
  const filter = $("filter").value;
  const params = new URLSearchParams({ limit: "60", filter });
  if (q) params.set("q", q);
  const data = await api("/api/documents?" + params.toString());
  const v = data.verification || {};
  $("stats").textContent = data.documents + " documents, " + data.evidence + " codes ("
    + (v.verified || 0) + " verified, " + (v.rejected || 0) + " rejected, "
    + (v.unreviewed || 0) + " unreviewed)";
  const list = $("list");
  list.innerHTML = "";
  data.items.forEach((item) => {
    const div = document.createElement("button");
    div.type = "button";
    div.className = "item" + (current && current.id === item.id ? " active" : "");
    const title = document.createElement("div");
    title.className = "title";
    title.textContent = item.title || "(no title)";
    const m = document.createElement("div");
    m.className = "meta";
    m.textContent = meta(item);
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = (item.evidence_count || 0) + " codes";
    div.append(title, m, badge);
    div.onclick = () => openDoc(item.id);
    list.appendChild(div);
  });
}

async function openDoc(id) {
  const data = await api("/api/documents/" + id);
  current = data.document;
  $("title").textContent = current.title || "(no title)";
  $("docmeta").textContent = meta(current) + " · " + current.url;
  $("text").textContent = current.extracted_text || "(no text stored)";
  renderCodes(data.evidence);
  renderSuggestions(data.suggestions || []);
  loadDocs();
}

async function setStatus(id, status) {
  const by = $("coder").value.trim();
  if ((status === "verified" || status === "rejected") && !by) {
    alert("Type your name in Coder first. A code needs a named reviewer.");
    return;
  }
  try {
    await api("/api/evidence/" + id + "/verification", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status, by }),
    });
    openDoc(current.id);
  } catch (error) { alert(error.message); }
}

function renderCodes(codes) {
  const box = $("codes");
  box.innerHTML = "";
  if (!codes.length) {
    const empty = document.createElement("div");
    empty.className = "hint";
    empty.textContent = "No codes on this document yet.";
    box.appendChild(empty);
    return;
  }
  codes.forEach((code) => {
    const status = code.verification_status || "unreviewed";
    const div = document.createElement("div");
    div.className = "code " + status;
    const quote = document.createElement("div");
    quote.className = "quote";
    quote.textContent = '"' + code.quote + '"';
    const m = document.createElement("div");
    m.className = "meta";
    m.textContent = [code.evidence_type, code.page_number ? "page " + code.page_number : "",
      code.ministry, code.project, code.theme, code.coder].filter(Boolean).join(" · ");
    const st = document.createElement("span");
    st.className = "badge " + status;
    st.textContent = status + (code.verified_by ? " by " + code.verified_by : "");
    const actions = document.createElement("div");
    actions.className = "actions";
    const verify = document.createElement("button");
    verify.className = "primary";
    verify.textContent = "Verify";
    verify.disabled = status === "verified";
    verify.onclick = () => setStatus(code.id, "verified");
    const reject = document.createElement("button");
    reject.textContent = "Reject";
    reject.disabled = status === "rejected";
    reject.onclick = () => setStatus(code.id, "rejected");
    const reset = document.createElement("button");
    reset.textContent = "Unreviewed";
    reset.disabled = status === "unreviewed";
    reset.onclick = () => setStatus(code.id, "unreviewed");
    const del = document.createElement("button");
    del.textContent = "Delete";
    del.onclick = async () => {
      await api("/api/evidence/" + code.id, { method: "DELETE" });
      openDoc(current.id);
    };
    actions.append(verify, reject, reset, del);
    div.append(quote, m, st, actions);
    box.appendChild(div);
  });
}

function renderSuggestions(items) {
  const box = $("suggestions");
  box.innerHTML = "";
  if (!items || !items.length) return;
  const title = document.createElement("div");
  title.className = "hint";
  title.textContent = "Suggested quotes (click to use):";
  box.appendChild(title);
  items.forEach((item) => {
    const div = document.createElement("div");
    div.className = "sug";
    const quote = document.createElement("div");
    quote.textContent = item.quote;
    const meta = document.createElement("div");
    meta.className = "score";
    meta.textContent = "score " + item.score + (item.page_number ? " · page " + item.page_number : "");
    const terms = document.createElement("div");
    terms.className = "terms";
    terms.textContent = (item.terms || []).join(", ");
    div.append(quote, meta, terms);
    div.onclick = () => {
      $("quote").value = item.quote;
      if (item.page_number) $("page").value = item.page_number;
    };
    box.appendChild(div);
  });
}

$("save").onclick = async (event) => {
  event.preventDefault();
  if (!current) { alert("Pick a document first."); return; }
  const body = {
    document_id: current.id,
    page_number: $("page").value,
    quote: $("quote").value,
    evidence_type: $("etype").value,
    ministry: $("ministry").value,
    project: $("project").value,
    theme: $("theme").value,
    coder: $("coder").value,
    notes: $("notes").value,
  };
  try {
    await api("/api/evidence", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    $("quote").value = "";
    $("notes").value = "";
    openDoc(current.id);
  } catch (error) { alert(error.message); }
};

$("go").onclick = loadDocs;
$("filter").onchange = loadDocs;
$("q").onkeydown = (event) => { if (event.key === "Enter") loadDocs(); };

// Copy the selected text into the quote box, with its page number.
document.addEventListener("mouseup", () => {
  const selection = window.getSelection();
  const pre = $("text");
  if (!selection || selection.rangeCount === 0 || !pre.contains(selection.anchorNode)) return;
  const chosen = selection.toString().trim();
  if (chosen.length < 8) return;
  $("quote").value = chosen;
  const probe = document.createRange();
  probe.selectNodeContents(pre);
  probe.setEnd(selection.anchorNode, selection.anchorOffset);
  const pages = [...probe.toString().matchAll(/\\[PAGE (\\d+)\\]/g)];
  if (pages.length) { $("page").value = pages[pages.length - 1][1]; }
});

loadDocs();
</script>
</body>
</html>
"""


def make_handler(db_path: Path, keywords=None):
    keywords = keywords or DEFAULT_KEYWORDS

    class Handler(BaseHTTPRequestHandler):
        server_version = "MinerReview/0.1"

        def log_message(self, *_args) -> None:  # keep the console quiet
            return

        def _send(self, status: int, body: bytes, content_type: str,
                  headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload, status: int = 200) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            path = parts.path
            if path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/api/documents":
                params = parse_qs(parts.query)
                query = (params.get("q", [""])[0] or "").strip()
                limit = min(int(params.get("limit", ["50"])[0] or 50), 500)
                filter_name = params.get("filter", ["all"])[0]
                conn = db.connect(db_path)
                try:
                    items = db.list_documents(
                        conn, query=query or None,
                        only_uncoded=(filter_name == "uncoded"), limit=limit,
                    )
                    total = conn.execute(
                        "SELECT COUNT(*) FROM documents WHERE status IN "
                        "('collected', 'needs_ocr', 'downloaded_no_text') "
                        "AND COALESCE(extracted_text, '') != ''"
                    ).fetchone()[0]
                    codes = conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
                    self._json({"items": items, "documents": total, "evidence": codes,
                                "verification": db.evidence_status_counts(conn)})
                finally:
                    conn.close()
                return
            if path.startswith("/api/documents/"):
                try:
                    document_id = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self._json({"error": "bad document id"}, 400)
                    return
                conn = db.connect(db_path)
                try:
                    document = db.document_detail(conn, document_id)
                    if document is None:
                        self._json({"error": "not found"}, 404)
                        return
                    evidence = db.list_evidence(conn, document_id)
                    coded = {verify.normalise(e["quote"]) for e in evidence if e.get("quote")}
                    suggestions = suggest.candidate_quotes(
                        document.get("extracted_text") or "", keywords, limit=8,
                        already_coded=coded,
                    )
                    self._json({
                        "document": document, "evidence": evidence,
                        "suggestions": suggestions,
                    })
                finally:
                    conn.close()
                return
            if path == "/api/coding-sheet.csv":
                conn = db.connect(db_path)
                try:
                    rows = db.coding_sheet(conn)
                finally:
                    conn.close()
                buffer = io.StringIO()
                columns = (
                    "id", "document_id", "title", "issuer", "published_date", "document_type",
                    "url", "page_number", "evidence_type", "ministry", "project", "theme",
                    "quote", "coder", "notes", "created_at",
                )
                writer = csv.DictWriter(buffer, fieldnames=columns)
                writer.writeheader()
                for row in rows:
                    writer.writerow({key: row.get(key, "") for key in columns})
                body = ("\ufeff" + buffer.getvalue()).encode("utf-8")
                self._send(200, body, "text/csv; charset=utf-8", {
                    "Content-Disposition": 'attachment; filename="coding_sheet.csv"'
                })
                return
            self._json({"error": "unknown path"}, 404)

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            if path.startswith("/api/evidence/") and path.endswith("/verification"):
                self._verify(path)
                return
            if path != "/api/evidence":
                self._json({"error": "unknown path"}, 404)
                return
            payload = self._read_json()
            if payload is None:
                return
            conn = db.connect(db_path)
            try:
                evidence_id = db.add_evidence(conn, payload, _now())
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
                return
            finally:
                conn.close()
            self._json({"id": evidence_id}, 201)

        def _read_json(self) -> dict | None:
            """Read the request body, or send a 400 and return None."""
            length = int(self.headers.get("Content-Length", "0"))
            try:
                return json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._json({"error": "invalid JSON"}, 400)
                return None

        def _verify(self, path: str) -> None:
            """Mark one code verified, rejected or unreviewed. A human does this."""
            middle = path[len("/api/evidence/"):-len("/verification")]
            try:
                evidence_id = int(middle.strip("/"))
            except ValueError:
                self._json({"error": "bad id"}, 400)
                return
            payload = self._read_json()
            if payload is None:
                return
            status = (payload.get("status") or "").strip().lower()
            reviewer = (payload.get("by") or "").strip()
            if status not in db.VERIFICATION_STATUSES:
                self._json({"error": f"status must be one of {db.VERIFICATION_STATUSES}"}, 400)
                return
            if status in ("verified", "rejected") and not reviewer:
                self._json({"error": "A code needs a named reviewer. Type your name in Coder."}, 400)
                return
            conn = db.connect(db_path)
            try:
                changed = db.set_evidence_verification(
                    conn, evidence_id, status, reviewed_by=reviewer, now=_now()
                )
            finally:
                conn.close()
            if changed:
                self._json({"id": evidence_id, "status": status, "by": reviewer})
            else:
                self._json({"error": "not found"}, 404)

        def do_DELETE(self) -> None:
            path = urlsplit(self.path).path
            if not path.startswith("/api/evidence/"):
                self._json({"error": "unknown path"}, 404)
                return
            try:
                evidence_id = int(path.rsplit("/", 1)[-1])
            except ValueError:
                self._json({"error": "bad id"}, 400)
                return
            conn = db.connect(db_path)
            try:
                removed = db.delete_evidence(conn, evidence_id)
            finally:
                conn.close()
            if removed:
                self._json({"deleted": evidence_id})
            else:
                self._json({"error": "not found"}, 404)

    return Handler


def make_server(db_path: Path, port: int = 8765, keywords=None) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", int(port)), make_handler(Path(db_path), keywords))


def serve(db_path: Path, port: int = 8765, open_browser: bool = False, keywords=None) -> None:
    conn = db.connect(Path(db_path))
    try:
        indexed = build_index(conn)
    finally:
        conn.close()
    server = make_server(db_path, port, keywords)
    host, real_port = server.server_address[:2]
    url = f"http://{host}:{real_port}/"
    print(f"Search index ready: {indexed} document(s).")
    print(f"Review screen: {url}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
