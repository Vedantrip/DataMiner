from __future__ import annotations

import csv
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# A readiness pillar is a group of evidence types. The matrix counts how many
# codes of each pillar a theme has. This shows what kind of proof exists, not
# how strong the proof is. A human must check each quote before use.
PILLARS = (
    ("policy", "Policy and guidance", ("policy_statement",)),
    ("assurance", "Independent assurance", ("audit_finding",)),
    ("capability", "Capability and spend", (
        "capability_announcement", "procurement_record", "budget_figure",
        "controlled_demonstration",
    )),
    ("incident", "Observed incidents", ("reported_incident",)),
)

OTHER_PILLAR = "other"
OTHER_LABEL = "Other evidence"
OTHER_TYPES = ("other",)

LEVELS = (
    (0, "No evidence"),
    (1, "Stated only"),
    (2, "Partly evidenced"),
    (3, "Broadly evidenced"),
    (4, "Covered by all four pillars"),
)

# Readable names for the themes used by the coders. An unknown theme keeps
# its own name, with underscores replaced by spaces.
AREA_NAMES = {
    "ai_governance": "AI governance and accountability",
    "ai_threat_landscape": "AI threat landscape",
    "assurance_and_audit": "Audit and assurance",
    "critical_infrastructure_resilience": "Critical infrastructure resilience",
    "data_protection": "Data protection",
    "defence_indigenisation": "Defence indigenisation",
    "evidence_hygiene": "Evidence hygiene (research method)",
    "incident_reporting": "Cyber incident reporting",
    "msme_readiness": "MSME readiness",
    "supply_chain_control": "Supply chain control",
}

CSV_COLUMNS = (
    "theme", "capability_area", "policy_codes", "assurance_codes",
    "capability_codes", "incident_codes", "other_codes", "pillars_covered",
    "evidence_coverage_level", "coverage_label", "codes_total", "verified_codes",
    "documents", "source_links",
)


def area_name(theme: str) -> str:
    return AREA_NAMES.get(theme) or (theme or "(untagged)").replace("_", " ").capitalize()


def _pillar_of(evidence_type: str) -> str:
    for key, _label, types in PILLARS:
        if evidence_type in types:
            return key
    return OTHER_PILLAR


def level_label(level: int) -> str:
    for number, name in LEVELS:
        if number == level:
            return name
    return "No evidence"


def build(conn: sqlite3.Connection, verified_only: bool = False) -> dict:
    """Count codes per capability area and pillar, with their source links.

    Set verified_only to count human-verified codes only. The default counts
    every code, which gives a draft view for sources that no human has checked.
    """
    sql = (
        "SELECT e.id, COALESCE(NULLIF(e.theme, ''), '(untagged)') AS theme, "
        "COALESCE(NULLIF(e.evidence_type, ''), 'other') AS evidence_type, "
        "COALESCE(NULLIF(e.verification_status, ''), 'unreviewed') AS verification_status, "
        "d.id AS document_id, d.title, d.url, "
        "COALESCE(NULLIF(e.organisation, ''), d.issuer) AS organisation, "
        "COALESCE(NULLIF(e.publication_date, ''), d.published_date) AS published_date "
        "FROM evidence e JOIN documents d ON d.id = e.document_id "
    )
    if verified_only:
        sql += "WHERE e.verification_status = 'verified' "
    sql += "ORDER BY e.id"
    rows = [dict(row) for row in conn.execute(sql)]
    themes: list[str] = []
    counts: dict[str, dict[str, int]] = {}
    verified: dict[str, int] = {}
    sources: dict[str, dict[int, dict]] = {}
    for row in rows:
        theme = row["theme"]
        if theme not in counts:
            themes.append(theme)
            counts[theme] = {key: 0 for key, _label, _types in PILLARS}
            counts[theme][OTHER_PILLAR] = 0
            verified[theme] = 0
            sources[theme] = {}
        pillar = _pillar_of(row["evidence_type"])
        counts[theme][pillar] += 1
        if row["verification_status"] == "verified":
            verified[theme] += 1
        doc = sources[theme].setdefault(
            row["document_id"],
            {
                "document_id": row["document_id"],
                "title": row["title"] or "(untitled)",
                "url": row["url"] or "",
                "organisation": row["organisation"] or "",
                "published_date": row["published_date"] or "",
                "pillars": {},
                "codes": 0,
            },
        )
        doc["codes"] += 1
        doc["pillars"][pillar] = doc["pillars"].get(pillar, 0) + 1

    table_rows = []
    for theme in themes:
        counts_for_theme = counts[theme]
        covered = sum(
            1 for key, _label, _types in PILLARS if counts_for_theme[key] > 0
        )
        docs = sorted(
            sources[theme].values(), key=lambda item: (-item["codes"], item["document_id"])
        )
        table_rows.append({
            "theme": theme,
            "capability_area": area_name(theme),
            "policy_codes": counts_for_theme["policy"],
            "assurance_codes": counts_for_theme["assurance"],
            "capability_codes": counts_for_theme["capability"],
            "incident_codes": counts_for_theme["incident"],
            "other_codes": counts_for_theme[OTHER_PILLAR],
            "pillars_covered": covered,
            # This counts pillars with a code. It is not a readiness score.
            "evidence_coverage_level": covered,
            "coverage_label": level_label(covered),
            "codes_total": sum(counts_for_theme.values()),
            "verified_codes": verified[theme],
            "documents": len(docs),
            "source_links": "; ".join(
                f"doc {doc['document_id']} | {doc['organisation']} | {doc['url']}"
                for doc in docs if doc["url"]
            ),
            "sources": docs,
        })
    table_rows.sort(key=lambda row: (-row["evidence_coverage_level"], -row["codes_total"], row["capability_area"]))

    covered_rows = [row for row in table_rows if row["theme"] != "(untagged)"]
    untagged = next((row for row in table_rows if row["theme"] == "(untagged)"), None)
    return {
        "rows": table_rows,
        "themes": len(covered_rows),
        "total_codes": sum(row["codes_total"] for row in table_rows),
        "total_documents": sum(1 for doc in {doc["document_id"]: doc for row in table_rows for doc in row["sources"]}.values()),
        "verified_codes": sum(row["verified_codes"] for row in table_rows),
        "untagged": untagged,
        "weak_areas": [row["capability_area"] for row in covered_rows if row["evidence_coverage_level"] <= 1],
        "built_on": datetime.now(timezone.utc).date().isoformat(),
        "verified_only": bool(verified_only),
    }


def _cell(value: int) -> str:
    return str(value) if value else "-"


def _count(value: int, singular: str) -> str:
    return f"{value} {singular}" if value == 1 else f"{value} {singular}s"


def markdown(table: dict) -> str:
    verified_only = bool(table.get("verified_only"))
    if not table["total_codes"]:
        if verified_only:
            return (
                "# India evidence coverage matrix\n\n"
                "No human-verified codes yet. Open the review screen (the link on "
                "the dashboard, or `python miner.py review`) and press Verify on a "
                "code. The draft file `india_readiness_matrix_draft.md` shows every code.\n"
            )
        return "# India evidence coverage matrix\n\nNo evidence codes yet. Code a quote first.\n"
    title = "# India evidence coverage matrix"
    if not verified_only:
        title = "# India evidence coverage matrix (draft, all codes)"
    if verified_only:
        intro = (
            f"Built on {table['built_on']} from "
            f"{_count(table['total_codes'], 'human-verified evidence code')} in "
            f"{_count(table['total_documents'], 'document')}. "
            "Only codes that a human marked verified are counted."
        )
    else:
        intro = (
            f"Built on {table['built_on']} from "
            f"{_count(table['total_codes'], 'evidence code')} in "
            f"{_count(table['total_documents'], 'document')}. "
            f"{table['verified_codes']} of these codes "
            + ("is" if table["verified_codes"] == 1 else "are")
            + " human-verified. This is a draft: it counts codes that no human "
            "has checked yet."
        )
    lines = [
        title,
        "",
        intro,
        "",
        "## What this matrix measures",
        "",
        "The matrix shows which kinds of proof this corpus holds for each "
        "capability area. The evidence coverage level is not a national "
        "readiness score, and it is not an official measure.",
        "",
        "- **Policy and guidance:** a document states a rule, plan or standard.",
        "- **Independent assurance:** an audit or review records a finding.",
        "- **Capability and spend:** a document reports a capability, purchase, "
        "budget or test.",
        "- **Observed incidents:** a document reports an incident that happened.",
        "",
        "The evidence coverage level is the number of pillars that have at least "
        "one code: 0 no evidence, 1 stated only, 2 partly evidenced, 3 broadly "
        "evidenced, 4 covered by all four pillars.",
        "",
        "Read the level with care. One audit report and one policy document do "
        "not establish national preparedness. A level of 4 means every pillar has "
        "a code, not that India is ready. An empty incident column means no public "
        "report was found, not that no incident happened.",
        "",
        "## Matrix",
        "",
        "| Capability area | Policy | Assurance | Capability and spend | Incidents | Other | Evidence coverage | Documents |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in table["rows"]:
        lines.append(
            f"| {row['capability_area']} | {_cell(row['policy_codes'])} "
            f"| {_cell(row['assurance_codes'])} | {_cell(row['capability_codes'])} "
            f"| {_cell(row['incident_codes'])} | {_cell(row['other_codes'])} "
            f"| {row['evidence_coverage_level']} - {row['coverage_label']} "
            f"| {row['documents']} |"
        )
    lines.extend(["", "## Evidence gaps", ""])
    if table["weak_areas"]:
        lines.append(
            "These areas have only one pillar, or none: "
            + ", ".join(table["weak_areas"]) + ". "
            "Collect sources that add audit findings and incident records for them."
        )
    else:
        lines.append("Every capability area has two or more pillars.")
    if table["untagged"]:
        lines.append(
            f"{table['untagged']['codes_total']} code(s) have no theme. "
            "Give them a theme before you read the matrix as complete."
        )

    lines.extend(["", "## Sources per capability area", ""])
    for row in table["rows"]:
        lines.append(
            f"### {row['capability_area']} - evidence coverage "
            f"{row['evidence_coverage_level']} ({row['coverage_label']}), "
            f"{row['codes_total']} code(s)"
        )
        lines.append("")
        if not row["sources"]:
            lines.append("No source documents.")
            lines.append("")
            continue
        lines.append("| Pillar | Codes | Document | Organisation | Date | Link |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for doc in row["sources"]:
            pillar_names = ", ".join(
                next(label for key, label, _types in PILLARS if key == pillar)
                if pillar != OTHER_PILLAR else OTHER_LABEL
                for pillar, count in doc["pillars"].items() if count
            )
            title = " ".join(str(doc["title"]).split())[:90]
            link = f"[{title}]({doc['url']})" if doc["url"] else title
            lines.append(
                f"| {pillar_names} | {doc['codes']} | doc {doc['document_id']} "
                f"| {doc['organisation'] or '-'} | {doc['published_date'] or '-'} | {link} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _write_one(conn: sqlite3.Connection, export_dir: Path, stem: str,
               verified_only: bool) -> tuple[Path, Path]:
    table = build(conn, verified_only=verified_only)
    csv_path = export_dir / f"{stem}.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(table["rows"])
    md_path = export_dir / f"{stem}.md"
    md_path.write_text(markdown(table), encoding="utf-8")
    return csv_path, md_path


def write(conn: sqlite3.Connection, export_dir: Path) -> dict[str, Path]:
    """Write the verified matrix and, beside it, the all-code draft."""
    export_dir.mkdir(parents=True, exist_ok=True)
    csv_path, md_path = _write_one(conn, export_dir, "india_readiness_matrix", True)
    draft_csv, draft_md = _write_one(
        conn, export_dir, "india_readiness_matrix_draft", False
    )
    return {
        "readiness": csv_path,
        "readiness_md": md_path,
        "readiness_draft": draft_csv,
        "readiness_draft_md": draft_md,
    }
