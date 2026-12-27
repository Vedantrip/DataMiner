from __future__ import annotations

import gzip
import re
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from .config import Config, Source, is_allowed_url, normalise_host
from .fetch import HostThrottle, RobotsCache, fetch, make_session

PAGE_EXT = {
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "txt",
    "html", "htm", "php", "aspx", "jsp", "shtml", "xml",
}
BINARY_EXT = {
    "jpg", "jpeg", "png", "gif", "webp", "svg", "ico", "css", "js", "map",
    "woff", "woff2", "ttf", "eot", "mp4", "mp3", "avi", "zip", "rar", "7z",
    "gz", "tar", "exe", "dmg", "apk",
}
FILE_EXT = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx"}
REPORT_HINT = re.compile(r"(audit[-_]?report|download[-_]?audit)", re.IGNORECASE)
QUERY_BLOCKERS = ("q=", "search", "login", "signin", "sign-in", "logout")
NEXT_TEXTS = {"next", "next page", "next »", "›", "»", "→", ">>", "older", "older posts"}
# Menu and housekeeping pages that are never research documents.
DEFAULT_EXCLUDE_RE = re.compile(
    r"/(contact[-_]?us|feedback|help|about[-_]?us|privacy|terms|disclaimer|"
    r"sitemap|site[-_]?map|screen[-_]?reader|social[-_]?media|login|register|"
    r"copyright|accessibility|faq|cookie[s]?)([-_/].*|\.|\?|$)",
    re.IGNORECASE,
)


def _same_site(first: str, second: str) -> bool:
    """True for the same host, with or without a www. prefix."""
    left = normalise_host(urlparse(first).hostname)
    right = normalise_host(urlparse(second).hostname)
    if not left or not right:
        return False
    return left == right or left.endswith("." + right) or right.endswith("." + left)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_sitemap(data: bytes) -> tuple[list[str], list[str]]:
    """Return (page URLs, child sitemap URLs) from a sitemap or sitemap index."""
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except OSError:
            return [], []
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return [], []
    urls: list[str] = []
    children: list[str] = []
    for node in root:
        loc = ""
        for child in node:
            if _local(child.tag) == "loc" and child.text:
                loc = child.text.strip()
        if not loc:
            continue
        if _local(node.tag) == "sitemap":
            children.append(loc)
        elif _local(node.tag) == "url":
            urls.append(loc)
    return urls, children


def extract_links(html: bytes | str, base_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        links.append({"url": url, "title": anchor.get_text(" ", strip=True)[:300]})
    return links


def next_page_url(html: bytes | str, base_url: str) -> str:
    """Find the 'next page' link, using rel=next or the link text."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["link", "a"], href=True):
        rel = tag.get("rel") or []
        if isinstance(rel, str):
            rel = [rel]
        if any(str(value).lower() == "next" for value in rel):
            return urljoin(base_url, tag["href"]).split("#")[0]
    for anchor in soup.find_all("a", href=True):
        text = anchor.get_text(" ", strip=True).lower()
        if text in NEXT_TEXTS:
            return urljoin(base_url, anchor["href"]).split("#")[0]
    return ""


def file_links(html: bytes | str, base_url: str) -> list[dict]:
    """Links on a page that point at a file, not another page."""
    links = []
    for link in extract_links(html, base_url):
        filename = urlparse(link["url"]).path.rsplit("/", 1)[-1].lower()
        ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
        if ext in FILE_EXT:
            links.append(link)
    return links


def pick_report_link(html: bytes | str, base_url: str, titles=()) -> str:
    """Pick the report file on a detail page. Return "" when unsure.

    A detail page holds the report plus site links to unrelated files. Keep a
    link only when its path looks like a report, or when its text matches the
    title of the report.
    """
    wanted = [" ".join((title or "").split()).lower() for title in titles]
    wanted = [title for title in wanted if title]
    best_url, best_score = "", 0
    for link in file_links(html, base_url):
        score = 0
        if REPORT_HINT.search(link["url"]):
            score += 5
        text = " ".join((link.get("title") or "").split()).lower()
        if text and any(text in title or title in text for title in wanted):
            score += 4
        if score > best_score:
            best_url, best_score = link["url"], score
    return best_url if best_score >= 3 else ""


def page_title(html: bytes | str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", _as_text(html), re.IGNORECASE | re.DOTALL)
    return " ".join(match.group(1).split()) if match else ""


def _as_text(html: bytes | str) -> str:
    if isinstance(html, bytes):
        return html.decode("utf-8", errors="replace")
    return html


def is_candidate(
    url: str,
    allowed_domains,
    seed: str,
    include_re: re.Pattern | None = None,
    exclude_re: re.Pattern | None = None,
) -> bool:
    parsed = urlparse(url)
    allowed, _ = is_allowed_url(url, allowed_domains)
    if not allowed:
        return False
    if url.rstrip("/") == seed.rstrip("/"):
        return False
    if parsed.query and any(blocker in parsed.query.lower() for blocker in QUERY_BLOCKERS):
        return False
    filename = parsed.path.rsplit("/", 1)[-1].lower()
    ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
    if ext in BINARY_EXT:
        return False
    if ext and ext not in PAGE_EXT:
        return False
    if DEFAULT_EXCLUDE_RE.search(parsed.path):
        return False
    if exclude_re and exclude_re.search(url):
        return False
    if include_re and not include_re.search(url):
        return False
    return True


def score_url(url: str, terms) -> float:
    """Rank a URL by how likely it links to a document."""
    parsed = urlparse(url)
    path = parsed.path.lower()
    filename = path.rsplit("/", 1)[-1]
    ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
    score = 0.0
    if ext == "pdf":
        score += 3
    elif ext in {"doc", "docx", "xls", "xlsx", "ppt", "pptx"}:
        score += 2
    if re.search(r"/\d{4}([/-]\d{2}){1,2}/", path):
        score += 1
    if len([part for part in path.split("/") if part]) >= 2:
        score += 1
    slug = path.replace("-", " ").replace("_", " ")
    score += 2 * sum(1 for term in terms if term in slug)
    return score


def keyword_terms(cfg: Config) -> list[str]:
    specs = cfg.keywords or {}
    terms = []
    for spec in specs.values():
        values = spec.get("terms", []) if isinstance(spec, dict) else spec
        terms.extend(str(term).lower() for term in values)
    return terms


def allowlist_guard(cfg: Config):
    """A policy check for fetch. Every hop, sitemap and detail page uses it."""
    def guard(url: str) -> tuple[bool, str]:
        return is_allowed_url(url, cfg.allowed_domains)
    return guard


def _compile(pattern: str) -> re.Pattern | None:
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return None


def sitemap_urls(source: Source, cfg: Config, robots: RobotsCache, session, throttle: HostThrottle) -> list[str]:
    """Read robots.txt Sitemap lines and walk sitemap indexes."""
    from urllib.parse import urljoin as _join

    parsed = urlparse(source.url)
    root = f"{parsed.scheme}://{parsed.netloc}"
    queue = robots.sitemaps(source.url) or [_join(root, "/sitemap.xml")]
    max_sitemaps = int(cfg.discovery["max_sitemaps"])
    guard = allowlist_guard(cfg)
    seen: set[str] = set()
    pages: list[str] = []
    while queue and len(seen) < max_sitemaps:
        sitemap = queue.pop(0)
        if sitemap in seen:
            continue
        # A sitemap is a document too. Check it before it is fetched, not
        # after its URLs come back.
        allowed, _ = is_allowed_url(sitemap, cfg.allowed_domains)
        if not allowed:
            continue
        seen.add(sitemap)
        ok, _ = robots.allows(sitemap)
        if not ok:
            continue
        result = fetch(
            sitemap, session, throttle,
            timeout=float(cfg.settings["timeout"]),
            max_bytes=int(cfg.settings["max_bytes"]),
            max_retries=int(cfg.settings["max_retries"]),
            guard=guard,
        )
        if not result.ok:
            continue
        urls, children = parse_sitemap(result.body)
        pages.extend(url for url in urls if is_allowed_url(url, cfg.allowed_domains)[0])
        queue.extend(url for url in children if is_allowed_url(url, cfg.allowed_domains)[0])
    return pages


def listing_urls(
    source: Source,
    cfg: Config,
    robots: RobotsCache,
    session,
    throttle: HostThrottle,
    max_pages: int,
    follow_re: re.Pattern | None = None,
    follow_limit: int = 0,
) -> list[dict]:
    """Walk a listing page and its 'next' pages, collecting document links."""
    include_re = _compile(source.url_pattern)
    exclude_re = _compile(source.exclude_pattern)
    guard = allowlist_guard(cfg)
    seen_pages: set[str] = set()
    queue = [source.url]
    found: dict[str, dict] = {}
    follow: dict[str, dict] = {}

    while queue and len(seen_pages) < max_pages:
        page = queue.pop(0)
        if page in seen_pages:
            continue
        ok, _ = robots.allows(page)
        if not ok:
            continue
        seen_pages.add(page)
        result = fetch(
            page, session, throttle,
            timeout=float(cfg.settings["timeout"]),
            max_bytes=int(cfg.settings["max_bytes"]),
            max_retries=int(cfg.settings["max_retries"]),
            guard=guard,
        )
        if not result.ok:
            continue
        for link in extract_links(result.body, result.final_url):
            url = link["url"]
            # Some pages link to their own host with plain http, which often
            # times out. Use https when the page itself was served over https.
            if (
                url.startswith("http://")
                and result.final_url.startswith("https://")
                and _same_site(url, result.final_url)
            ):
                url = "https://" + url[len("http://"):]
            if follow_re is not None and follow_re.search(url):
                # A detail page. Its file link is read once, below.
                if is_allowed_url(url, cfg.allowed_domains)[0]:
                    follow.setdefault(url, {**link, "url": url})
                continue
            if not is_candidate(url, cfg.allowed_domains, source.url, include_re, exclude_re):
                continue
            found.setdefault(url, {**link, "url": url})

        nxt = next_page_url(result.body, result.final_url)
        if nxt and _same_site(nxt, source.url) and nxt not in seen_pages:
            ok_next, _ = is_allowed_url(nxt, cfg.allowed_domains)
            if ok_next:
                queue.append(nxt)

    # Open each detail page once and keep the report file it holds.
    for url in list(follow)[: max(0, int(follow_limit))]:
        if not robots.allows(url)[0]:
            continue
        detail = fetch(
            url, session, throttle,
            timeout=float(cfg.settings["timeout"]),
            max_bytes=int(cfg.settings["max_bytes"]),
            max_retries=int(cfg.settings["max_retries"]),
            guard=guard,
        )
        if not detail.ok:
            continue
        titles = [follow[url].get("title", ""), page_title(detail.body)]
        file_url = pick_report_link(detail.body, detail.final_url, titles)
        if not file_url:
            continue
        name = " ".join((titles[0] or titles[1] or "").split())[:300]
        if is_candidate(file_url, cfg.allowed_domains, source.url, include_re, None):
            found.setdefault(file_url, {"url": file_url, "title": name})
    return list(found.values())


def discover_source(
    source: Source, cfg: Config, robots: RobotsCache, session, throttle: HostThrottle
) -> list[dict]:
    """Find document URLs for one source. Returns rows ready for the database."""
    mode = (source.discover or cfg.discovery["mode"] or "auto").lower()
    if mode == "none":
        return []
    max_pages = int(source.max_pages or cfg.discovery["max_pages"])
    max_urls = int(source.max_urls or cfg.discovery["max_urls"])

    links: list[dict] = []
    if mode in {"auto", "sitemap"}:
        for url in sitemap_urls(source, cfg, robots, session, throttle):
            if is_candidate(url, cfg.allowed_domains, source.url):
                links.append({"url": url, "title": ""})
    if mode in {"auto", "listing"} and (mode == "listing" or not links):
        links.extend(listing_urls(
            source, cfg, robots, session, throttle, max_pages,
            follow_re=_compile(source.follow_pattern),
            follow_limit=int(source.follow_limit or cfg.discovery.get("max_follow", 20)),
        ))

    terms = keyword_terms(cfg)
    unique: dict[str, dict] = {}
    for link in links:
        row = unique.setdefault(link["url"], link)
        row.setdefault("score", score_url(link["url"], terms))
        row["score"] = max(score_url(link["url"], terms), row.get("score", 0))
    ranked = sorted(unique.values(), key=lambda row: (-row["score"], row["url"]))
    return ranked[:max_urls]


def new_session(cfg: Config):
    return make_session(cfg.settings["user_agent"])
