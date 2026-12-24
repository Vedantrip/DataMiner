# Public-Source Cybersecurity & Defence Research Miner

A conservative first prototype for collecting and organising public government documents for an academic research project.

## What it does

- Downloads explicitly listed public HTML pages and PDFs.
- Restricts collection to an allowlist of government/public-sector domains.
- Checks `robots.txt` and skips a URL if access cannot be verified or is disallowed.
- Uses a low request rate and a 35 MB per-file limit.
- Extracts text from HTML and PDF documents.
- Tags documents using transparent keyword rules.
- Stores metadata and extracted text in SQLite.
- Exports a document register (CSV) and extracted text (JSONL).

## What it does not do

- It does not bypass login pages, CAPTCHAs, paywalls, rate limits or access controls.
- It does not crawl an entire website or enumerate hidden endpoints.
- It does not automatically retrieve dynamic Sansad search results. Use the official portal to discover records, then add direct public document URLs to `sources.json`.
- It does not make research conclusions automatically. Human verification is required.

## Setup

Use Python 3.10 or newer.

### Windows PowerShell

```powershell
cd public_source_research_miner
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python miner.py
```

### macOS / Linux

```bash
cd public_source_research_miner
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python miner.py
```

## First run

The starter `sources.json` contains:
- CERT-In public advisory listing
- Digital Sansad Lok Sabha questions and answers discovery page
- Parliament Digital Library discovery page
- Ministry of Defence Annual Reports 2024-25 and 2023-24

The Sansad portals may render results dynamically. If a question/answer or committee report is found, add its direct public PDF/HTML URL as a new `source` entry in `sources.json`. Do not attempt to reverse-engineer or call undocumented endpoints without permission.

## Outputs

- `data/research_miner.sqlite3` — research database
- `data/raw/` — downloaded source files
- `data/exports/document_register.csv` — searchable document metadata
- `data/exports/extracted_text.jsonl` — extracted full text and source URL

## Important research practice

1. Verify every extracted number and quotation against the original document.
2. Record publication date separately from collection date.
3. Keep `reported incident`, `controlled demonstration`, `policy statement`, and `capability announcement` as distinct evidence types.
4. Do not infer military vulnerabilities from public procurement or supplier records.
5. Record unavailable information as `not publicly disclosed` rather than `non-existent`.
6. Check the source website's terms, copyright and reuse policies before large-scale collection or redistribution.

## Next development milestones

1. Add document-specific metadata extraction (date, ministry, report number, question number).
2. Add a manual review interface for evidence coding.
3. Add a controlled parliamentary question/answer import workflow.
4. Add defence AI project and procurement category coding.
5. Add international country-policy comparison.
