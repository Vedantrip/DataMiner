from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_SETTINGS = {
    "workers": 4,
    "delay_seconds": 2.0,
    "timeout": 25,
    "max_bytes": 35 * 1024 * 1024,
    "max_retries": 2,
    "user_agent": "AcademicResearchMiner/0.2 (public-source research; contact: researcher)",
    "discovery": {
        "mode": "auto",
        "max_pages": 20,
        "max_urls": 300,
        "max_sitemaps": 25,
        "max_follow": 20,
    },
}

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "sources.json"


def normalise_host(host: str | None) -> str:
    return (host or "").lower().split(":")[0].strip(".")


def is_allowed_url(url: str, allowed_domains) -> tuple[bool, str]:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False, "Only HTTP(S) URLs are accepted."
    host = normalise_host(parsed.hostname)
    if not host:
        return False, "URL has no hostname."
    allowed = any(host == d or host.endswith("." + d) for d in allowed_domains)
    if not allowed:
        return False, f"Domain not on allowlist: {host}"
    return True, ""


@dataclass
class Source:
    url: str
    name: str = ""
    type: str = ""
    notes: str = ""
    tags: tuple[str, ...] = ()
    enabled: bool = True
    # 1 = core source for the research questions, 2 = supporting,
    # 3 = incidental. Collection can be limited with --priority.
    priority: int = 2
    discover: str = ""
    max_pages: int | None = None
    max_urls: int | None = None
    url_pattern: str = ""
    exclude_pattern: str = ""
    # Detail pages that hold the file. Each one is opened once.
    follow_pattern: str = ""
    follow_limit: int | None = None

    @property
    def label(self) -> str:
        return self.name or self.url


@dataclass
class Config:
    path: Path
    allowed_domains: list[str]
    sources: list[Source]
    settings: dict = field(default_factory=lambda: dict(DEFAULT_SETTINGS))
    keywords: dict | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def data_dir(self) -> Path:
        return self.path.parent / self.settings.get("data_dir", "data")

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def export_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def db_path(self) -> Path:
        name = self.settings.get("db_name", "research_miner.sqlite3")
        return self.data_dir / name

    def enabled_sources(self) -> list[Source]:
        return [s for s in self.sources if s.enabled]

    @property
    def discovery(self) -> dict:
        merged = dict(DEFAULT_SETTINGS["discovery"])
        merged.update(self.settings.get("discovery") or {})
        return merged


def _parse_sources(raw_sources) -> list[Source]:
    sources = []
    for item in raw_sources or []:
        if isinstance(item, str):
            sources.append(Source(url=item))
            continue
        if not isinstance(item, dict) or not item.get("url"):
            continue
        tags = item.get("tags") or ()
        if isinstance(tags, str):
            tags = (tags,)
        sources.append(
            Source(
                url=str(item["url"]).strip(),
                name=str(item.get("source_name") or item.get("name") or ""),
                type=str(item.get("source_type") or item.get("type") or ""),
                notes=str(item.get("notes") or ""),
                tags=tuple(str(t) for t in tags),
                enabled=bool(item.get("enabled", True)),
                priority=int(item.get("priority", 2) or 2),
                discover=str(item.get("discover", "") or ""),
                max_pages=item.get("max_pages"),
                max_urls=item.get("max_urls"),
                url_pattern=str(item.get("url_pattern", "") or ""),
                exclude_pattern=str(item.get("exclude_pattern", "") or ""),
                follow_pattern=str(item.get("follow_pattern", "") or ""),
                follow_limit=item.get("follow_limit"),
            )
        )
    return sources


def _load_keywords(path: Path) -> dict | None:
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    categories = data.get("categories", data)
    if not isinstance(categories, dict) or not categories:
        return None
    return categories


def load_config(path: str | Path | None = None) -> Config:
    config_path = Path(path or DEFAULT_CONFIG_PATH).expanduser().resolve()
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    settings = dict(DEFAULT_SETTINGS)
    settings.update(raw.get("settings") or {})

    keywords = raw.get("keywords")
    if not keywords:
        keywords_file = settings.get("keywords_file", "keywords.json")
        candidate = (config_path.parent / keywords_file).resolve()
        keywords = _load_keywords(candidate)

    cfg = Config(
        path=config_path,
        allowed_domains=[normalise_host(d) for d in raw.get("allowed_domains", [])],
        sources=_parse_sources(raw.get("sources")),
        settings=settings,
        keywords=keywords,
    )
    cfg.problems = validate_config(cfg)
    return cfg


def validate_config(cfg: Config) -> list[str]:
    problems = []
    if not cfg.allowed_domains:
        problems.append("No allowed_domains in config.")
    if not cfg.sources:
        problems.append("No sources in config.")
    seen = {}
    for source in cfg.sources:
        allowed, reason = is_allowed_url(source.url, cfg.allowed_domains)
        if not allowed:
            problems.append(f"{source.label}: {reason}")
        if source.url in seen:
            problems.append(f"Duplicate source URL: {source.url}")
        seen[source.url] = True
        if not 1 <= source.priority <= 3:
            problems.append(f"{source.label}: priority must be 1, 2 or 3.")
    if int(cfg.settings.get("workers", 1)) < 1:
        problems.append("settings.workers must be 1 or more.")
    if float(cfg.settings.get("delay_seconds", 0)) < 0:
        problems.append("settings.delay_seconds must not be negative.")
    return problems
