# Public-Source Cybersecurity & Defence Research Miner

A conservative tool for collecting and organising public government documents for an academic research project.

## What it does

- Finds document URLs by itself from sitemaps and listing pages, inside the allowlist, and adds them to a queue.
- Downloads listed public HTML pages and PDFs, several at a time.
- Restricts collection to an allowlist of government/public-sector domains.
- Checks `robots.txt` once per host and skips a URL if access cannot be verified or is disallowed.
- Retries failed downloads with backoff and respects `Retry-After`.
- Keeps a minimum delay between requests to the same host, even with parallel workers.
- Resumes: URLs already stored are skipped, so each run only does new work.
- Extracts text from HTML and PDF documents, plus page count, title and publication date where available.
- Detects duplicates by SHA-256 before saving: the hash is checked first, so a known file is not written to disk a second time and its text is not stored again.
- Tags documents with transparent, weighted keyword rules from `keywords.json`.
- Stores metadata and extracted text in SQLite, and logs every run.
- Exports a document register (CSV), extracted text (JSONL), a category table, a quality report and a summary.

## What it does not do

- It does not bypass login pages, CAPTCHAs, paywalls, rate limits or access controls.
- It does not crawl an entire website or enumerate hidden endpoints.
- It does not automatically retrieve dynamic Sansad search results. Use the official portal to discover records, then add direct public document URLs to `sources.json`.
- It does not make research conclusions automatically. Human verification is required.

## Setup

Use Python 3.10 or newer.

### Windows PowerShell

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python miner.py validate
python miner.py mine
```

### macOS / Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python miner.py validate
python miner.py mine
```

## Commands

| Command | Use |
| --- | --- |
| `python miner.py validate` | Check the config, domains and source URLs. No network access. |
| `python miner.py discover` | Find document URLs from sitemaps and listing pages, and queue them. |
| `python miner.py verify` | Check that each saved quote sits in the stored text, on the page you recorded. |
| `python miner.py mine --discover` | Find new URLs, then collect them in the same run. |
| `python miner.py mine` | Collect pending sources, then export. |
| `python miner.py mine --dry-run` | List what would be collected now. |
| `python miner.py mine --limit 20` | Collect at most 20 sources in this run. |
| `python miner.py mine --workers 8` | More parallel downloads (delay per host still applies). |
| `python miner.py mine --source cert-in` | Only sources whose name or URL matches. |
| `python miner.py mine --retry-failed` | Retry sources that failed in an earlier run. |
| `python miner.py mine --refresh` | Collect URLs again, even if already stored. |
| `python miner.py mine --no-discovered` | Ignore the discovery queue; collect only `sources.json`. |
| `python miner.py discover --dry-run` | Show found URLs without saving them. |
| `python miner.py discover --mode sitemap` | Use only sitemaps (or `listing`). |
| `python miner.py discover --max-pages 5` | Limit listing pages per source. |
| `python miner.py queue` | Show the discovery queue and its counts. |
| `python miner.py queue --approve --pattern cert-in` | Approve queued URLs that match. Use `--reject` to block them. |
| `python miner.py queue --show approved` | List approved URLs (also `pending`, `rejected`). |
| `python miner.py review` | Open the local evidence coding screen. |
| `python miner.py review --open` | Same, and open the browser. |
| `python miner.py search "agentic ai"` | Search stored text and show the page number. |
| `python miner.py search-index` | Rebuild the full-text search index. |
| `python miner.py ocr --limit 5` | Read scanned PDFs again with OCR. Needs the Tesseract program. |
| `python miner.py discover --domains` | Also seed discovery from the root page of every allowlisted domain. |
| `python miner.py export` | Rebuild all export files, including citations and the evidence matrix. |
| `python miner.py stats` | Counts by status, source, type, category and evidence code. |

`python miner.py` with no arguments still collects and exports, as before.

## Discovery

Discovery fills the queue, so you do not paste each document URL into `sources.json`.

A run does this for each source:

1. It reads the `Sitemap:` lines in `robots.txt` for that host, then walks child sitemaps. If there are no sitemap lines, it tries `/sitemap.xml`.
2. If no sitemap URL is found, or the mode is `listing`, it reads the source page and collects the document links.
3. It follows the "next page" link, up to `max_pages` pages.
4. It drops links that are outside the allowlist, images, scripts, search URLs and login URLs.
5. It scores each URL (PDF first, then dated paths, then keyword matches) and keeps the best `max_urls`.
6. It writes the kept URLs to the `discovered_urls` table with status `new`.

The next `mine` run collects everything with status `new`. When a document is stored, its queue row becomes `collected`. When it fails, the row becomes `skipped`.

Choose the mode per source in `sources.json`:

```json
{ "url": "https://www.cert-in.org.in/...", "discover": "listing", "max_pages": 10, "max_urls": 300 }
```

| `discover` | Use |
| --- | --- |
| `auto` | Sitemap first, listing page as fallback. Default. |
| `sitemap` | Sitemap only. |
| `listing` | Listing page and its next pages only. |
| `none` | No discovery, for direct document URLs. |

You can also narrow discovery per source with `url_pattern` and `exclude_pattern`, which are regular expressions on the full URL.

Settings for all sources live under `settings.discovery`: `mode`, `max_pages`, `max_urls`, `max_sitemaps`, `require_approval`, `scan_all_domains`.

### Review gate

Set `settings.discovery.require_approval` to `true` to collect only URLs that you approve.

1. Run `python miner.py discover`.
2. Look at the queue: `python miner.py queue --list 40`.
3. Approve the good ones: `python miner.py queue --approve --pattern files/annual`.
4. Run `python miner.py mine`.

The gate is off by default, so an existing workflow does not change.

## Evidence coding

`python miner.py review` starts a local screen at `http://127.0.0.1:8765/`. Nothing leaves your computer.

1. Pick a document on the left, or search its text.
2. Select a passage in the stored text. The tool copies it to the quote box and fills the page number.
3. Set the evidence type, ministry, project, theme and coder, then press **Save code**.
4. Press **Download coding sheet** to get `coding_sheet.csv`.

Evidence types: `reported_incident`, `controlled_demonstration`, `policy_statement`, `capability_announcement`, `procurement_record`, `audit_finding`, `budget_figure`, `other`.

Each code keeps the quote, the page, the evidence type and the coder name in the `evidence` table. A document can hold many codes; a quote can only be counted once by a human reader.

## Citations and evidence matrix

`python miner.py export` writes two citation files from the coding sheet:

- `citations.md` holds one entry per code: a short key, the page, the type, the theme, the quote and a full reference.
- `references.bib` holds one BibTeX entry per cited document. Use it in Zotero, Mendeley or LaTeX.

A key looks like `certin-2025-technicalguidelines`. All codes from one document share a key.
A document with no date in the file name, the page or the title page gets `nd`, and its reference shows `(n.d.)`.

Page numbers are PDF page numbers, not the number printed on the page. A cover page moves the two apart. Check the page in a PDF viewer before you publish a quote.

The same export writes `evidence_matrix.csv` and `evidence_matrix.md`. The matrix counts codes per theme and evidence type. It shows which themes have one code only, so you can see thin evidence before you draw a conclusion.

## Search

`python miner.py search "word or phrase"` uses SQLite FTS5 over the stored text. Each hit shows a snippet and the page number, taken from the `[PAGE n]` markers that the PDF reader writes.

Run `python miner.py search-index` after a large import if the results look stale.

## OCR for scanned PDFs

A PDF with almost no text per page, or with text that is mostly broken characters, is stored with status `needs_ocr`. The check counts letters, not digits, so a normal policy page with tables and dates is not treated as a scan.

1. Install the Tesseract program: https://github.com/UB-Mannheim/tesseract/wiki
2. Install the Python packages: `pip install -r requirements.txt`
3. Run `python miner.py ocr --limit 10`. Use `--lang hin` for Hindi pages.

Without Tesseract, the `ocr` command prints what is missing and stops.

## Configuration

`sources.json` holds the allowlist, the sources and the run settings:

```json
{
  "settings": { "workers": 4, "delay_seconds": 2.0 },
  "allowed_domains": ["mod.gov.in"],
  "sources": [
    { "source_name": "MoD Annual Report", "source_type": "document",
      "url": "https://mod.gov.in/sites/default/files/Annual-Report-of-MoD-2024-25.pdf",
      "tags": ["annual_report"], "enabled": true, "notes": "Verify URL before use." }
  ]
}
```

`keywords.json` holds the categories, their terms and their weights. Edit it to change coding rules without touching code. Terms match whole words only, so `audit` does not match `audits` inside another word, and hyphen/space variants are counted together.

The category score is the weighted keyword hits per 1,000 words. A long report does not rank high just because it is long. A text of fewer than 1,000 words uses 1,000 words as its base, so a few hits in a short page do not give a large score.

The document type uses the same whole-word rule, so `act` does not match `impact assessment` and `bill` does not match `billion`.

The starter list has CERT-In advisories, Digital Sansad Lok Sabha questions, the Parliament Digital Library, and the Ministry of Defence annual reports for 2024-25 and 2023-24. It also holds listing pages for the Ministry of Home Affairs, the Indian Army, the Indian Air Force, the Border Security Force, the Central Reserve Police Force, DRDO, the Department of Defence Production, SRIJAN Defence and CAG. The allowlist currently covers 19 domains, and it includes SEBI.

MeitY is on the allowlist, but its source is off: `robots.txt` allows access, yet the site answers HTTP 403 to the miner's user agent.

RBI and NCIIPC are not on the allowlist. RBI answers the `robots.txt` request with an access-denied page (HTTP 418), and the NCIIPC host does not answer. The tool cannot read their rules, so it fails closed. Collect those files by hand. PIB and DESW are also off, because their `robots.txt` returns 403.

## Outputs

- `data/research_miner.sqlite3` — research database (`documents`, `discovered_urls`, `collection_runs`)
- `data/raw/` — downloaded source files
- `data/exports/document_register.csv` — metadata, one row per document
- `data/exports/extracted_text.jsonl` — full text with source URL
- `data/exports/documents_by_category.csv` — one row per document-category pair, with score
- `data/exports/quality_report.csv` — documents that need a human look
- `data/exports/coding_sheet.csv` — one row per evidence code: quote, page, type, coder
- `data/exports/citations.md` — one reference per code, with the quote, the page and the access date
- `data/exports/references.bib` — BibTeX entries for the documents that carry codes
- `data/exports/evidence_matrix.csv` — counts per theme and evidence type
- `data/exports/evidence_matrix.md` — the same matrix as a Markdown table
- `data/exports/summary.json` — counts by status, source, type, category and evidence code

## Document status

| Status | Meaning |
| --- | --- |
| `collected` | Text was extracted and stored. |
| `downloaded_no_text` | File was stored but has no readable text. |
| `needs_ocr` | Text is too thin to cite. Run `python miner.py ocr`. |
| `duplicate` | Same file content already stored; `duplicate_of` gives the first ID. No second raw file and no second text copy. |
| `failed_download` | Network or HTTP error after retries. |
| `failed_robots` | `robots.txt` disallows access or could not be read. |
| `failed_policy` | URL or redirect was outside the allowlist. |
| `failed_extract` | PDF could not be read (corrupt or encrypted). |

## Adding sources at scale

1. Discover URLs in the official portal by hand or from a public index.
2. Add only direct document URLs to `sources.json`, with `tags` for the theme.
3. Run `python miner.py validate` to catch typos and disallowed domains.
4. Collect a small batch first: `python miner.py mine --limit 10`.
5. Check `quality_report.csv` before a full run.

## Important research practice

1. Verify every extracted number and quotation against the original document.
2. Record publication date separately from collection date.
3. Keep `reported incident`, `controlled demonstration`, `policy statement`, and `capability announcement` as distinct evidence types.
4. Do not infer military vulnerabilities from public procurement or supplier records.
5. Record unavailable information as `not publicly disclosed` rather than `non-existent`.
6. Check the source website's terms, copyright and reuse policies before large-scale collection or redistribution.

## Tests

```bash
python -m unittest discover -s tests -v
```

## Next development milestones

1. Add document-specific metadata extraction (ministry, report number, question number, table of contents).
2. Extend the review screen with a second coder and a check for disputed codes.
3. Add a controlled parliamentary question/answer import workflow.
4. Add defence AI project and procurement category coding with a reviewed taxonomy.
5. Add international country-policy comparison and a RIS citation export.
6. Add near-duplicate detection and a change check for pages that are updated in place.
