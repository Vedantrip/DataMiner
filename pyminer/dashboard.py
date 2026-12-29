from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import db, review
from .search import build_index


PROJECT_ROOT = Path(__file__).resolve().parent.parent
MINER_PATH = PROJECT_ROOT / "miner.py"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_JOB_LOCK = threading.Lock()
_JOB = {
    "id": 0,
    "command": None,
    "proc": None,
    "lines": [],
    "status": "idle",  # idle | running | done
    "exit_code": None,
    "started_at": None,
}


def _start_job(command: str, argv: list[str]) -> tuple[bool, str]:
    with _JOB_LOCK:
        proc = _JOB["proc"]
        if proc is not None and proc.poll() is None:
            return False, "A job is already running."
        _JOB["id"] += 1
        _JOB["command"] = command
        _JOB["lines"] = []
        _JOB["status"] = "running"
        _JOB["exit_code"] = None
        _JOB["started_at"] = _now()

    new_proc = subprocess.Popen(
        argv,
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    with _JOB_LOCK:
        _JOB["proc"] = new_proc

    def worker() -> None:
        try:
            assert new_proc.stdout is not None
            for line in new_proc.stdout:
                with _JOB_LOCK:
                    _JOB["lines"].append(line.rstrip("\n"))
        except Exception as exc:  # keep the dashboard alive if reading fails
            with _JOB_LOCK:
                _JOB["lines"].append(f"[dashboard] read error: {exc}")
        new_proc.wait()
        with _JOB_LOCK:
            _JOB["status"] = "done"
            _JOB["exit_code"] = new_proc.returncode
            if _JOB["proc"] is new_proc:
                _JOB["proc"] = None

    threading.Thread(target=worker, daemon=True).start()
    return True, "started"


def _kill_job() -> bool:
    with _JOB_LOCK:
        proc = _JOB["proc"]
    if proc is None or proc.poll() is not None:
        return False
    try:
        proc.kill()
    except OSError:
        return False
    return True


def _job_snapshot() -> dict:
    with _JOB_LOCK:
        return {
            "id": _JOB["id"],
            "command": _JOB["command"],
            "status": _JOB["status"],
            "exit_code": _JOB["exit_code"],
            "started_at": _JOB["started_at"],
            "lines_total": len(_JOB["lines"]),
        }


def _job_lines(after: int) -> list[str]:
    with _JOB_LOCK:
        lines = _JOB["lines"]
        if after < 0:
            after = 0
        if after > len(lines):
            after = len(lines)
        return list(lines[after:])


def _build_argv(command: str, opts: dict, config_path: Path | None) -> list[str]:
    base = [sys.executable, str(MINER_PATH)]
    if config_path is not None:
        base += ["--config", str(config_path)]
    if command == "validate":
        return base + ["validate"]
    if command == "verify":
        return base + ["verify"]
    if command == "export":
        return base + ["export"]
    if command == "stats":
        return base + ["stats"]
    if command == "search-index":
        return base + ["search-index"]
    if command == "discover":
        argv = base + ["discover"]
        if opts.get("dry_run"):
            argv.append("--dry-run")
        if opts.get("mode"):
            argv += ["--mode", str(opts["mode"])]
        if opts.get("max_pages") is not None:
            argv += ["--max-pages", str(opts["max_pages"])]
        if opts.get("max_urls") is not None:
            argv += ["--max-urls", str(opts["max_urls"])]
        if opts.get("source"):
            argv += ["--source", str(opts["source"])]
        if opts.get("domains"):
            argv.append("--domains")
        return argv
    if command == "mine":
        argv = base + ["mine"]
        if opts.get("dry_run"):
            argv.append("--dry-run")
        if opts.get("limit") is not None:
            argv += ["--limit", str(opts["limit"])]
        if opts.get("source"):
            argv += ["--source", str(opts["source"])]
        if opts.get("workers") is not None:
            argv += ["--workers", str(opts["workers"])]
        if opts.get("delay") is not None:
            argv += ["--delay", str(opts["delay"])]
        if opts.get("retry_failed"):
            argv.append("--retry-failed")
        if opts.get("refresh"):
            argv.append("--refresh")
        if opts.get("discover"):
            argv.append("--discover")
        if opts.get("no_discovered"):
            argv.append("--no-discovered")
        if opts.get("no_export"):
            argv.append("--no-export")
        if opts.get("export_only"):
            argv.append("--export-only")
        return argv
    if command == "ocr":
        argv = base + ["ocr"]
        if opts.get("limit") is not None:
            argv += ["--limit", str(opts["limit"])]
        if opts.get("lang"):
            argv += ["--lang", str(opts["lang"])]
        return argv
    if command == "queue":
        argv = base + ["queue"]
        if opts.get("show"):
            argv += ["--show", str(opts["show"])]
        if opts.get("list") is not None:
            argv += ["--list", str(opts["list"])]
        if opts.get("approve"):
            argv.append("--approve")
        if opts.get("reject"):
            argv.append("--reject")
        if opts.get("pattern"):
            argv += ["--pattern", str(opts["pattern"])]
        if opts.get("min_score") is not None:
            argv += ["--min-score", str(opts["min_score"])]
        if opts.get("source"):
            argv += ["--source", str(opts["source"])]
        if opts.get("limit") is not None and "list" not in opts:
            argv += ["--limit", str(opts["limit"])]
        return argv
    if command == "search":
        query = opts.get("query")
        if not query:
            raise ValueError("search needs a query")
        argv = base + ["search", str(query)]
        if opts.get("limit") is not None:
            argv += ["--limit", str(opts["limit"])]
        return argv
    raise ValueError(f"unknown command: {command}")


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PyMiner dashboard</title>
<style>
  :root { --line:#d7d7d7; --ink:#1d1d1f; --muted:#666; --accent:#1a5fb4; --bg:#f5f7fa; }
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif; color:var(--ink); background:var(--bg); }
  header { display:flex; gap:12px; align-items:center; padding:12px 18px; background:#fff; border-bottom:1px solid var(--line); flex-wrap:wrap; }
  header h1 { font-size:18px; margin:0; }
  header a { color:var(--accent); text-decoration:none; }
  .badge { padding:3px 8px; border-radius:10px; background:#eef; font-size:12px; }
  .badge.running { background:#fff3cd; }
  .badge.done { background:#e6f4ea; }
  .badge.fail { background:#fde2e2; }
  main { display:grid; grid-template-columns: 320px 1fr; gap:14px; padding:14px 18px; }
  @media (max-width:900px){ main { grid-template-columns:1fr; } }
  .card { background:#fff; border:1px solid var(--line); border-radius:10px; padding:12px; }
  .card h2 { font-size:14px; margin:0 0 8px; }
  .stat { display:flex; justify-content:space-between; padding:4px 0; border-bottom:1px solid #f0f0f0; }
  .stat:last-child { border-bottom:0; }
  .stat .v { font-weight:600; }
  button { font:inherit; padding:6px 10px; border:1px solid var(--line); border-radius:6px; background:#fff; cursor:pointer; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
  button.danger { background:#c0392b; border-color:#c0392b; color:#fff; }
  button:disabled { opacity:.5; cursor:not-allowed; }
  .row { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:8px; }
  input,select,textarea { font:inherit; padding:6px 8px; border:1px solid var(--line); border-radius:6px; background:#fff; }
  .cmd { margin-bottom:10px; }
  .cmd h3 { font-size:13px; margin:0 0 6px; color:var(--muted); }
  .opts { display:grid; grid-template-columns:1fr 1fr; gap:6px; margin:6px 0; }
  .opts label { font-size:12px; color:var(--muted); display:grid; gap:2px; }
  .opts input,.opts select { width:100%; }
  .log { background:#111; color:#e6e6e6; font:12px/1.4 ui-monospace,Consolas,monospace; padding:10px; border-radius:8px; height:360px; overflow:auto; white-space:pre-wrap; }
  .queue { max-height:320px; overflow:auto; }
  .qrow { display:flex; gap:8px; align-items:flex-start; padding:6px 0; border-bottom:1px solid #eee; font-size:12px; }
  .qrow .url { flex:1; word-break:break-all; }
  .right { display:grid; gap:14px; }
  .actions { display:grid; gap:10px; }
  .hint { color:var(--muted); font-size:12px; }
</style>
</head>
<body>
<header>
  <h1>PyMiner dashboard</h1>
  <span class="badge" id="jobbadge">idle</span>
  <a href="/review" target="_blank">Evidence review screen</a>
  <span class="hint" id="jobinfo"></span>
</header>
<main>
  <section class="actions">
    <div class="card">
      <h2>Status</h2>
      <div id="stats"></div>
      <button id="refreshstatus" style="margin-top:8px">Refresh</button>
    </div>

    <div class="card">
      <h2>Quick actions</h2>
      <div class="row">
        <button class="primary" data-cmd="validate">Validate</button>
        <button class="primary" data-cmd="verify">Verify</button>
        <button class="primary" data-cmd="export">Export</button>
        <button data-cmd="stats">Stats</button>
        <button data-cmd="search-index">Build search index</button>
      </div>
      <div class="row">
        <button id="kill" class="danger">Stop job</button>
      </div>
    </div>

    <div class="card cmd">
      <h3>Mine</h3>
      <div class="opts">
        <label>Limit <input id="mine_limit" type="number" min="1" placeholder="all"></label>
        <label>Workers <input id="mine_workers" type="number" min="1" placeholder="4"></label>
        <label>Source filter <input id="mine_source" placeholder="cert-in"></label>
        <label>Delay (s) <input id="mine_delay" type="number" step="0.1" placeholder="2"></label>
      </div>
      <div class="row">
        <label><input type="checkbox" id="mine_dry"> dry run</label>
        <label><input type="checkbox" id="mine_discover"> discover first</label>
        <label><input type="checkbox" id="mine_retry"> retry failed</label>
        <label><input type="checkbox" id="mine_refresh"> refresh</label>
        <label><input type="checkbox" id="mine_noexport"> no export</label>
      </div>
      <button class="primary" id="run_mine">Run mine</button>
    </div>

    <div class="card cmd">
      <h3>Discover</h3>
      <div class="opts">
        <label>Mode <select id="disc_mode"><option value="">auto</option><option value="sitemap">sitemap</option><option value="listing">listing</option><option value="none">none</option></select></label>
        <label>Max pages <input id="disc_pages" type="number" min="1"></label>
        <label>Max urls <input id="disc_urls" type="number" min="1"></label>
        <label>Source filter <input id="disc_source" placeholder="cert-in"></label>
      </div>
      <div class="row">
        <label><input type="checkbox" id="disc_dry"> dry run</label>
        <label><input type="checkbox" id="disc_domains"> scan all domains</label>
      </div>
      <button class="primary" id="run_discover">Run discover</button>
    </div>

    <div class="card cmd">
      <h3>OCR</h3>
      <div class="opts">
        <label>Limit <input id="ocr_limit" type="number" min="1" value="10"></label>
        <label>Lang <input id="ocr_lang" value="eng"></label>
      </div>
      <button class="primary" id="run_ocr">Run OCR</button>
    </div>

    <div class="card cmd">
      <h3>Search stored text</h3>
      <div class="opts">
        <label>Query <input id="search_q" placeholder="agentic ai"></label>
        <label>Limit <input id="search_limit" type="number" min="1" value="10"></label>
      </div>
      <button class="primary" id="run_search">Search</button>
    </div>

    <div class="card cmd">
      <h3>Queue decisions</h3>
      <div class="opts">
        <label>Pattern <input id="q_pattern" placeholder="files/annual"></label>
        <label>Min score <input id="q_minscore" type="number" step="0.1"></label>
      </div>
      <div class="row">
        <button id="q_approve">Approve matching</button>
        <button id="q_reject">Reject matching</button>
      </div>
      <div class="hint">Uses the queue command. Run discover first.</div>
    </div>
  </section>

  <section class="right">
    <div class="card">
      <h2>Live output</h2>
      <pre class="log" id="log"></pre>
    </div>
    <div class="card">
      <h2>Discovery queue</h2>
      <div class="row">
        <select id="q_show"><option value="pending">pending</option><option value="approved">approved</option><option value="rejected">rejected</option></select>
        <button id="q_refresh">Refresh queue</button>
      </div>
      <div class="queue" id="queue"></div>
    </div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
let logCursor = 0;
let jobRunning = false;

function setBadge(snap) {
  const b = $("jobbadge");
  b.textContent = snap.status + (snap.command ? " (" + snap.command + ")" : "");
  b.className = "badge" + (snap.status === "running" ? " running" : snap.status === "done" ? (snap.exit_code === 0 ? " done" : " fail") : "");
  $("jobinfo").textContent = snap.started_at ? ("started " + snap.started_at + (snap.exit_code !== null ? " | exit " + snap.exit_code : "")) : "";
}

async function api(path, options) {
  const r = await fetch(path, options);
  const text = await r.text();
  let data = null;
  try { data = JSON.parse(text); } catch (e) { data = { raw: text }; }
  if (!r.ok) throw new Error(data && data.error ? data.error : text);
  return data;
}

async function refreshStatus() {
  const data = await api("/api/status");
  const box = $("stats");
  box.innerHTML = "";
  const stats = [
    ["Documents", data.documents],
    ["Characters", (data.characters || 0).toLocaleString()],
    ["Unique files", data.unique_files],
    ["Evidence codes", data.evidence],
  ];
  stats.forEach(([k,v]) => {
    const d = document.createElement("div"); d.className = "stat";
    d.innerHTML = "<span>" + k + "</span><span class='v'>" + v + "</span>";
    box.appendChild(d);
  });
  if (data.by_status) {
    const h = document.createElement("div"); h.className = "hint"; h.textContent = "Status:"; box.appendChild(h);
    Object.entries(data.by_status).forEach(([k,v]) => {
      const d = document.createElement("div"); d.className = "stat";
      d.innerHTML = "<span>" + k + "</span><span class='v'>" + v + "</span>";
      box.appendChild(d);
    });
  }
  if (data.queue) {
    const h = document.createElement("div"); h.className = "hint"; h.style.marginTop = "6px"; h.textContent = "Queue:"; box.appendChild(h);
    Object.entries(data.queue).forEach(([k,v]) => {
      const d = document.createElement("div"); d.className = "stat";
      d.innerHTML = "<span>" + k + "</span><span class='v'>" + v + "</span>";
      box.appendChild(d);
    });
  }
}

async function runCommand(command, opts) {
  if (jobRunning) { alert("A job is already running."); return; }
  const data = await api("/api/run", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({command, args: opts || {}}) });
  logCursor = 0;
  $("log").textContent = "";
  pollJob();
}

function num(id) { const v = $(id).value.trim(); return v === "" ? null : Number(v); }
function str(id) { const v = $(id).value.trim(); return v === "" ? null : v; }
function chk(id) { return $(id).checked; }

document.querySelectorAll("[data-cmd]").forEach((btn) => {
  btn.onclick = () => runCommand(btn.dataset.cmd, {});
});

$("run_mine").onclick = () => runCommand("mine", {
  limit: num("mine_limit"), workers: num("mine_workers"), source: str("mine_source"),
  delay: num("mine_delay"), dry_run: chk("mine_dry"), discover: chk("mine_discover"),
  retry_failed: chk("mine_retry"), refresh: chk("mine_refresh"), no_export: chk("mine_noexport"),
});

$("run_discover").onclick = () => runCommand("discover", {
  dry_run: chk("disc_dry"), domains: chk("disc_domains"), mode: str("disc_mode"),
  max_pages: num("disc_pages"), max_urls: num("disc_urls"), source: str("disc_source"),
});

$("run_ocr").onclick = () => runCommand("ocr", { limit: num("ocr_limit"), lang: str("ocr_lang") });

$("run_search").onclick = () => runCommand("search", { query: str("search_q"), limit: num("search_limit") });

$("q_approve").onclick = async () => {
  await api("/api/queue", { method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({ action:"approve", pattern: str("q_pattern"), min_score: num("q_minscore") }) });
  refreshQueue();
};
$("q_reject").onclick = async () => {
  await api("/api/queue", { method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({ action:"reject", pattern: str("q_pattern"), min_score: num("q_minscore") }) });
  refreshQueue();
};

$("kill").onclick = async () => { await api("/api/kill", { method:"POST" }); };

async function refreshQueue() {
  const show = $("q_show").value;
  const data = await api("/api/queue?show=" + encodeURIComponent(show) + "&limit=50");
  const box = $("queue");
  box.innerHTML = "";
  (data.rows || []).forEach((row) => {
    const d = document.createElement("div"); d.className = "qrow";
    const url = document.createElement("div"); url.className = "url"; url.textContent = row.url;
    const meta = document.createElement("div"); meta.className = "hint"; meta.textContent = "score " + (row.score || 0).toFixed(1);
    d.append(url, meta);
    box.appendChild(d);
  });
  if (!data.rows || data.rows.length === 0) {
    box.textContent = "No rows.";
  }
}
$("q_refresh").onclick = refreshQueue;
$("q_show").onchange = refreshQueue;

async function pollJob() {
  try {
    const snap = await api("/api/job");
    jobRunning = snap.status === "running";
    setBadge(snap);
    const logData = await api("/api/log?after=" + logCursor);
    if (logData.lines && logData.lines.length) {
      const pre = $("log");
      pre.textContent += logData.lines.join("\n") + "\n";
      pre.scrollTop = pre.scrollHeight;
      logCursor = logData.cursor;
    }
    document.querySelectorAll("button.primary, button.danger").forEach((b) => {
      if (b.id !== "kill") b.disabled = jobRunning;
    });
  } catch (e) { /* ignore */ }
}

setInterval(pollJob, 1200);
setInterval(refreshStatus, 5000);
$("refreshstatus").onclick = refreshStatus;
refreshStatus();
refreshQueue();
pollJob();
</script>
</body>
</html>
"""


def make_handler(db_path: Path, config_path: Path | None):
    # The review screen runs inside this server, so the header link always
    # works and you do not need a second `review` command in another window.
    review_handler = review.make_handler(Path(db_path))

    class Handler(review_handler):
        server_version = "PyMinerDashboard/0.1"

        # _send, _json and log_message come from the review handler.
        def do_GET(self):
            parts = urlsplit(self.path)
            path = parts.path
            if path == "/":
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path in ("/review", "/review/"):
                self._send(200, review.PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/api/status":
                conn = db.connect(db_path)
                try:
                    summary = db.summary_rows(conn)
                    queue = db.queue_summary(conn)
                    by_status = {}
                    for row in summary.get("by_status", []):
                        by_status[row.get("status") or "(none)"] = row["count"]
                    evidence_total = sum(int(r.get("count", 0)) for r in summary.get("evidence", []))
                    self._json({
                        "documents": summary.get("documents", 0),
                        "characters": summary.get("characters", 0),
                        "unique_files": summary.get("unique_files", 0),
                        "evidence": evidence_total,
                        "by_status": by_status,
                        "queue": queue,
                    })
                finally:
                    conn.close()
                return
            if path == "/api/queue":
                params = parse_qs(parts.query)
                show = (params.get("show", ["pending"])[0] or "pending")
                limit = min(int(params.get("limit", ["50"])[0] or 50), 500)
                conn = db.connect(db_path)
                try:
                    rows = db.queue_rows(conn, decision=show, limit=limit)
                    out = []
                    for row in rows:
                        out.append({
                            "id": row.get("id"),
                            "url": row.get("url"),
                            "score": row.get("score"),
                            "approved": row.get("approved"),
                            "source_name": row.get("source_name"),
                        })
                    self._json({"rows": out})
                finally:
                    conn.close()
                return
            if path == "/api/job":
                self._json(_job_snapshot())
                return
            if path == "/api/log":
                params = parse_qs(parts.query)
                try:
                    after = int(params.get("after", ["0"])[0] or 0)
                except ValueError:
                    after = 0
                lines = _job_lines(after)
                snap = _job_snapshot()
                self._json({"lines": lines, "cursor": after + len(lines), "running": snap["status"] == "running"})
                return
            # Documents, codes and the coding sheet belong to the review screen.
            review_handler.do_GET(self)

        def do_POST(self):
            path = urlsplit(self.path).path
            if path not in ("/api/run", "/api/queue", "/api/kill"):
                review_handler.do_POST(self)
                return
            length = int(self.headers.get("Content-Length", "0"))
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._json({"error": "invalid JSON"}, 400)
                return

            if path == "/api/run":
                command = payload.get("command")
                opts = payload.get("args") or {}
                try:
                    argv = _build_argv(command, opts, config_path)
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)
                    return
                ok, message = _start_job(command, argv)
                if not ok:
                    self._json({"error": message}, 409)
                    return
                self._json({"started": True, "command": command})
                return

            if path == "/api/queue":
                action = payload.get("action")
                if action not in ("approve", "reject"):
                    self._json({"error": "action must be approve or reject"}, 400)
                    return
                approve = action == "approve"
                conn = db.connect(db_path)
                try:
                    changed = db.set_queue_decisions(
                        conn,
                        approve=approve,
                        pattern=payload.get("pattern"),
                        source=payload.get("source"),
                        min_score=payload.get("min_score"),
                        limit=payload.get("limit"),
                    )
                finally:
                    conn.close()
                self._json({"changed": changed})
                return

            if path == "/api/kill":
                killed = _kill_job()
                self._json({"killed": killed})
                return

    return Handler


def make_server(db_path: Path, port: int = 8766, config_path: Path | None = None) -> ThreadingHTTPServer:
    handler = make_handler(Path(db_path), config_path)
    return ThreadingHTTPServer(("127.0.0.1", int(port)), handler)


def ensure_search_index(db_path: Path) -> int:
    """Build the text index once when it is missing.

    The review screen searches this index. An empty index makes every search
    return nothing, so the dashboard fills it on first start.
    """
    conn = db.connect(Path(db_path))
    try:
        try:
            count = conn.execute("SELECT COUNT(*) FROM documents_fts").fetchone()[0]
        except sqlite3.OperationalError:
            count = 0
        if count:
            return int(count)
        return build_index(conn)
    finally:
        conn.close()


def serve(db_path: Path, port: int = 8766, open_browser: bool = False,
          config_path: Path | None = None) -> None:
    print(f"Search index ready: {ensure_search_index(db_path)} document(s).")
    server = make_server(db_path, port, config_path)
    host, real_port = server.server_address[:2]
    url = f"http://{host}:{real_port}/"
    print(f"Dashboard: {url}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        import threading as _t
        import webbrowser as _w
        _t.Timer(0.6, lambda: _w.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
