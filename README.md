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
- Stores metadata and extracted text in SQLite, and logs every run with the software version.
- Builds source-specific records for CERT-In advisories, CAG audit recommendations and MoD/DRDO AI paragraphs, and imports parliamentary Q&A sheets from CSV.
- Refuses private and local network addresses, checks every redirect and every sitemap against the allowlist, and fails closed.
- Exports a document register, extracted text, coding sheet, verified final dataset, structured record files and a reproducibility manifest.

## What it does not do

- It does not bypass login pages, CAPTCHAs, paywalls, rate limits or access controls.
- It does not crawl an entire website or enumerate hidden endpoints.
- It does not scrape the dynamic Sansad search portal. Use the official portal to find questions, then import them from a CSV sheet.
- It does not make research conclusions automatically. Keyword tags are a discovery filter only. A human must verify every code before it enters the final dataset.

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
| `python miner.py verify` | Check that each saved quote sits in the stored text, on the page you recorded, and show the five separate checks. |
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
| `python miner.py dashboard` | Open the local control dashboard: run commands, view status and manage the queue. |
| `python miner.py dashboard --open` | Same, and open the browser. |
| `python miner.py search "agentic ai"` | Search stored text and show the page number. |
| `python miner.py search-index` | Rebuild the full-text search index. |
| `python miner.py ocr --limit 5` | Read scanned PDFs again with OCR. Needs the Tesseract program. |
| `python miner.py discover --domains` | Also seed discovery from the root page of every allowlisted domain. |
| `python miner.py export` | Rebuild all export files, including citations, the evidence matrix and the manifest. |
| `python miner.py stats` | Counts by status, source, type, category and evidence code. |
| `python miner.py records` | Build CERT-In, CAG and MoD/DRDO records from stored documents. |
| `python miner.py records --collector cag` | Rebuild one record set only. |
| `python miner.py sansad-template` | Write an empty question/answer sheet. |
| `python miner.py sansad-import --file sheet.csv` | Import official questions and answers from CSV. |
| `python miner.py evidence-status --list` | Show codes and their verification status. |
| `python miner.py evidence-status --id 12 --status verified --by vt` | Verify one code. A reviewer name is required. |
| `python miner.py evidence-status --id 12 --context --source --by vt` | Mark the context and the source of one code as checked. |
| `python miner.py record-status --list` | Show structured collector records and their confirmation status. |
| `python miner.py record-status --id 5 --status confirmed --by vt` | Confirm one structured record for final analysis. |
| `python miner.py mine --priority 1` | Collect only core sources. |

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

## Source-specific collectors

A generic crawler reads one kind of page well and another badly. These collectors read a known government page shape and return labelled fields, so the dataset is more than a pile of PDFs.

1. Run `python miner.py records`. It reads the stored text and writes rows to the `source_records` table.
2. The export writes one file per collector:

| Collector | File | Fields |
| --- | --- | --- |
| CERT-In | `certin_advisories.csv` | advisory number, date, title, affected technology, category, recommended action |
| CAG | `cag_audit_findings.csv` | report title, department, audit period, finding, recommendation, page |
| MoD and DRDO | `mod_drdo_ai.csv` | report title, year, organisation, AI project, application area, page, quote |
| Sansad | `sansad_qa.csv` | house, session, question number, date, ministry, member, subject, question, answer |

A CERT-In listing page lists many advisories, so it gives one row per listed advisory. A detail page gives the full record. CERT-In guidelines are left to the evidence layer as policy documents.

These rows are a starting point. The parsers use patterns and keywords, so a record can be wrong: a recommendation can be missed, a paragraph about AI can be read as a project, or a date can be read from the wrong place. Do not treat a parsed record as an authoritative extraction.

Every record keeps the original file, the passage, the page and the source URL that produced it. A new record starts as `unreviewed`. Only a named human can confirm it, and only confirmed records go to the `_confirmed.csv` files for the final analysis:

```bash
python miner.py record-status --list
python miner.py record-status --id 5 --status confirmed --by vt
```

A rebuild of the records keeps the human decision for the same record key.

### Parliamentary questions and answers

The Sansad portal builds its search results in the browser. Do not point a sitemap crawler at it.

1. Run `python miner.py sansad-template`. This writes `data/sansad_qa_template.csv`.
2. Fill the sheet from the official portal. Keep one question per row. Do not retype an answer; copy the official text.
3. Run `python miner.py sansad-import --file data/sansad_qa_template.csv`.

Each row becomes a document with type `parliamentary_qa` and one structured record. A missing column stops the import and names the column.

## Evidence coding

`python miner.py review` starts a local screen at `http://127.0.0.1:8765/`. Nothing leaves your computer.
The dashboard serves the same screen at `/review`, so the header link always works while the dashboard runs.

1. Pick a document on the left, or search its text.
2. Select a passage in the stored text. The tool copies it to the quote box and fills the page number.
3. Or click one of the **Suggested quotes** under the text. The tool fills the quote and page for you.
3. Set the evidence type, ministry, project, theme and coder, then press **Save code**.
4. Type your name in **Coder**, then press **Verify** or **Reject** on a code. **Unreviewed** clears the decision.
5. Press **Download coding sheet** to get `coding_sheet.csv`.

Evidence types: `reported_incident`, `controlled_demonstration`, `policy_statement`, `capability_announcement`, `procurement_record`, `audit_finding`, `budget_figure`, `other`.

Each code keeps the quote, the page, the evidence type and the coder name in the `evidence` table. A document can hold many codes; a quote may only be counted once by a human reader.

Each code also has these fields:

| Field | Meaning |
| --- | --- |
| Evidence ID | Unique record number. |
| Document ID | Link to the stored source document. |
| Evidence type | Incident, policy, audit finding, demonstration and so on. |
| Quote | The exact passage, copied from the stored text. |
| Page number | Page where the passage appears. |
| Publication date | Taken from the document unless you override it. |
| Organisation | Issuing ministry or institution. |
| Theme | Research theme. |
| Verification status | `unreviewed`, `verified` or `rejected`. |
| Research relevance | Why the passage matters to the research question. |

### Verification gate

A new code starts as `unreviewed`. It enters the final dataset only after a named reviewer marks it `verified`.

```bash
python miner.py evidence-status --list
python miner.py evidence-status --id 12 --status verified --by vt --relevance "Shows the incident reporting duty"
```

`final_evidence.csv` holds verified codes only. `coding_sheet.csv` keeps every code, with its status, so a reader can audit what was rejected and why.

Finding a quote is not the same as confirming what it means. `python miner.py verify` keeps five checks apart:

| Status | Meaning | Who sets it |
| --- | --- | --- |
| Text verified | The quote exists in the stored text. | `verify` |
| Page verified | The quote is on the recorded page. | `verify` |
| Context verified | The surrounding passage supports the reading. | A human, with `--context` |
| Source verified | The original official file and issuing authority are confirmed. | A human, with `--source` |
| Research verified | The evidence type and research relevance are confirmed. | A human, with `--status verified` and `--relevance` |

A quote can pass the first two checks and still be read wrongly, for example when it describes a plan and not a capability in use.

Keep the evidence types apart in every count. A reported incident is not a controlled demonstration, and a policy statement is not an incident. The matrix counts each type in its own column.

## Citations and evidence matrix

`python miner.py export` writes two citation files:

- `citations_draft.md` holds one entry per code in the coding sheet, including codes that no human has verified. Do not treat it as a list of confirmed citations.
- `citations_verified.md` holds human-verified codes only, with the reviewer name. Check the title, issuer, publication date, URL and page number against the original document before you publish. A citation is built from stored metadata, so a wrong title or an inferred issuer can still reach it.
- `references.bib` holds one BibTeX entry per cited document from the verified codes. Use it in Zotero, Mendeley or LaTeX.

A key looks like `certin-2025-technicalguidelines`. All codes from one document share a key.
A document with no date in the file name, the page or the title page gets `nd`, and its reference shows `(n.d.)`.

Page numbers are PDF page numbers, not the number printed on the page. A cover page moves the two apart. Check the page in a PDF viewer before you publish a quote.

The same export writes `evidence_matrix.csv` and `evidence_matrix.md`. The matrix counts codes per theme and evidence type. It shows which themes have one code only, so you can see thin evidence before you draw a conclusion.

The export also writes two evidence coverage matrices. Both group codes into four pillars: policy and guidance, independent assurance, capability and spend, and observed incidents. The `evidence_coverage_level` column is the number of pillars that have a code (0 to 4). It is a map of evidence coverage, not a national readiness score. One audit report and one policy document do not show national preparedness. An empty incident column means no public report was found, not that no incident happened. The matrix lists the source link for each document.

- `india_readiness_matrix.csv` and `india_readiness_matrix.md` count human-verified codes only. This is the matrix to cite.
- `india_readiness_matrix_draft.csv` and `india_readiness_matrix_draft.md` count every code, including unverified ones. Keep this as a working draft.

## Search

`python miner.py search "word or phrase"` uses SQLite FTS5 over the stored text. Each hit shows a snippet and the page number, taken from the `[PAGE n]` markers that the PDF reader writes.

Run `python miner.py search-index` after a large import if the results look stale.

## OCR for scanned PDFs

A PDF with almost no text per page, or with text that is mostly broken characters, is stored with status `needs_ocr`. The check counts letters, not digits, so a normal policy page with tables and dates is not treated as a scan.

1. Install the Tesseract program: https://github.com/UB-Mannheim/tesseract/wiki
   On Windows you can also run `winget install UB-Mannheim.TesseractOCR`.
2. Install the Python packages: `pip install -r requirements.txt` (this includes `pytesseract` and `Pillow`)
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

## Safety checks

- The allowlist is checked before a page, a sitemap, a linked detail page and every redirect hop is fetched. A redirect off the allowlist stops the download.
- A host that resolves to a loopback, private, link-local, reserved or multicast address is refused. This blocks a public name that points back into a local network.
- A failed DNS lookup fails closed.
- The `robots.txt` request uses the same guarded download as a document: the allowlist and the address rule apply to every redirect hop, and the size is limited.
- After a connection opens, the tool reads the address that really answered and refuses a local or private address before it reads the body. This is a connection-level check, not DNS pinning: the client still resolves the name itself.
- Every streamed response is closed, including one that hit the size limit.
- The per-host delay, `robots.txt` check, file-size limit and domain restriction are unchanged. Do not raise the speed to collect more.

## Reproducibility

Each export writes `manifest.csv` and `run_manifest.json`.

- `manifest.csv` has the software version, collection date, source URL, final URL, SHA-256 hash and extraction status for every document.
- `run_manifest.json` has the software version, build time, counts, verification counts and the last collection runs.
- Each collection run stores the software version in `collection_runs`.

To rebuild a dataset, use the same code version and the same hashes. A changed hash means the source file changed after collection.

## Outputs

- `data/research_miner.sqlite3` — research database (`documents`, `discovered_urls`, `evidence`, `source_records`, `collection_runs`)
- `data/raw/` — downloaded source files
- `data/exports/document_register.csv` — metadata, one row per document
- `data/exports/extracted_text.jsonl` — full text with source URL
- `data/exports/documents_by_category.csv` — one row per document-category pair, with score
- `data/exports/quality_report.csv` — documents that need a human look
- `data/exports/coding_sheet.csv` — one row per evidence code with all fields and its verification status
- `data/exports/final_evidence.csv` — verified codes only; the final research dataset
- `data/exports/certin_advisories.csv`, `cag_audit_findings.csv`, `mod_drdo_ai.csv`, `sansad_qa.csv` — candidate structured source records, each with its document, passage, page, URL and confirmation status
- `data/exports/certin_advisories_confirmed.csv`, `cag_audit_findings_confirmed.csv`, `mod_drdo_ai_confirmed.csv`, `sansad_qa_confirmed.csv` — human-confirmed records only; use these in the final analysis
- `data/exports/manifest.csv` — document URL, hash, collection date and extraction status
- `data/exports/run_manifest.json` — software version, counts and verification totals
- `data/exports/citations_draft.md` — one reference per code, including unreviewed codes
- `data/exports/citations_verified.md` — one reference per human-verified code, with the reviewer name
- `data/exports/references.bib` — BibTeX entries for the documents that carry verified codes
- `data/exports/evidence_matrix.csv` — counts per theme and evidence type
- `data/exports/evidence_matrix.md` — the same matrix as a Markdown table
- `data/exports/india_readiness_matrix.csv` — evidence coverage level per capability area, with source links
- `data/exports/india_readiness_matrix.md` — the evidence coverage matrix with a source link for each document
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

## Scope and source priority

Not every page from the Army, the Air Force, the BSF or the CRPF answers the research questions. Each source has a `priority`:

| Priority | Meaning |
| --- | --- |
| 1 | Core: CERT-In, CAG, MoD annual reports, Sansad, MHA. |
| 2 | Supporting: DRDO, DDP, SRIJAN, service doctrine, SEBI. |
| 3 | Incidental: BSF, CRPF, PIB, DESW, MeitY. |

A narrow run uses `--priority 1` for both discovery and collection. A domain root found by `--domains` is always priority 3.

## Tests and continuous integration

```bash
python -m unittest discover -s tests -v
```

`.github/workflows/tests.yml` runs the tests on Python 3.10, 3.11 and 3.12 for every push and pull request. It also runs `python miner.py validate`.

Keyword tags are a discovery aid. They are not the final classifier, and no code enters the final dataset without a human `verified` mark.

## Next development milestones

1. Extend the review screen with a second coder, a verification button and a check for disputed codes.
2. Add defence AI project and procurement category coding with a reviewed taxonomy.
3. Add international country-policy comparison and a RIS citation export.
4. Add near-duplicate detection and a change check for pages that are updated in place.
5. Add a collector for Sansad API or bulk data, if an official feed is published.
