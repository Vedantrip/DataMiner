from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import requests

RETRY_STATUS = {429, 500, 502, 503, 504}


@dataclass
class RobotsEntry:
    default_allow: bool
    parser: RobotFileParser | None
    reason: str
    sitemaps: list[str]


@dataclass
class FetchResult:
    ok: bool
    url: str
    final_url: str = ""
    body: bytes = b""
    content_type: str = ""
    status_code: int = 0
    error: str = ""


class RobotsCache:
    """Fetch robots.txt once per host and reuse the answer for every URL."""

    def __init__(self, user_agent: str, timeout: int = 10):
        self.user_agent = user_agent
        self.timeout = timeout
        self._lock = threading.Lock()
        self._entries: dict[str, RobotsEntry] = {}

    def _entry(self, url: str) -> RobotsEntry:
        parsed = urlparse(url)
        host_key = f"{parsed.scheme}://{parsed.netloc}"
        entry = self._entries.get(host_key)
        if entry is None:
            entry = self._load(host_key)
            with self._lock:
                self._entries.setdefault(host_key, entry)
        return entry

    def allows(self, url: str) -> tuple[bool, str]:
        entry = self._entry(url)
        if entry.parser is None:
            return entry.default_allow, entry.reason
        allowed = entry.parser.can_fetch(self.user_agent, url)
        return allowed, "" if allowed else "robots.txt disallows this URL."

    def sitemaps(self, url: str) -> list[str]:
        """Sitemap URLs declared in robots.txt for this host."""
        return list(self._entry(url).sitemaps)

    def _load(self, host_key: str) -> RobotsEntry:
        robots_url = f"{host_key}/robots.txt"
        try:
            response = requests.get(
                robots_url, headers={"User-Agent": self.user_agent}, timeout=self.timeout
            )
        except requests.RequestException as exc:
            return RobotsEntry(False, None, f"robots.txt could not be checked: {exc}", [])
        if response.status_code == 429:
            return RobotsEntry(False, None, "robots.txt answered HTTP 429.", [])
        if 400 <= response.status_code < 500:
            # RFC 9309: a robots.txt that is not there puts no limit on the
            # crawler. Many file hosts answer 403 for a missing file.
            return RobotsEntry(True, None, "", [])
        if response.status_code >= 500:
            return RobotsEntry(False, None, f"robots.txt returned HTTP {response.status_code}.", [])
        sitemaps = []
        for line in response.text.splitlines():
            key, _, value = line.partition(":")
            if key.strip().lower() == "sitemap" and value.strip():
                sitemaps.append(value.strip())
        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(response.text.splitlines())
        return RobotsEntry(True, parser, "", sitemaps)


class HostThrottle:
    """Keep a minimum delay between requests to the same host, even with workers."""

    def __init__(self, delay_seconds: float):
        self.delay = max(0.0, float(delay_seconds))
        self._lock = threading.Lock()
        self._next_slot: dict[str, float] = {}

    def wait(self, url: str) -> None:
        host = urlparse(url).netloc.lower()
        if not host or self.delay == 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(self._next_slot.get(host, 0.0), now)
            self._next_slot[host] = slot + self.delay
        pause = slot - time.monotonic()
        if pause > 0:
            time.sleep(pause)


def make_session(user_agent: str) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": user_agent})
    return session


def _retry_after_seconds(response: requests.Response, default: float) -> float:
    value = response.headers.get("Retry-After", "")
    try:
        return min(max(float(value), 1.0), 60.0)
    except (TypeError, ValueError):
        return default


def fetch(
    url: str,
    session: requests.Session,
    throttle: HostThrottle,
    *,
    timeout: float = 25,
    max_bytes: int = 35 * 1024 * 1024,
    max_retries: int = 2,
) -> FetchResult:
    """Download one URL with retries and a size limit. Never raises."""
    last_error = ""
    for attempt in range(max_retries + 1):
        throttle.wait(url)
        try:
            response = session.get(url, timeout=timeout, stream=True, allow_redirects=True)
            if response.status_code in RETRY_STATUS and attempt < max_retries:
                last_error = f"HTTP {response.status_code}"
                response.close()
                time.sleep(_retry_after_seconds(response, 2.0 * (attempt + 1)))
                continue
            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "").split(";")[0].lower()
            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return FetchResult(
                        ok=False, url=url, final_url=response.url, status_code=response.status_code,
                        error=f"File exceeded {max_bytes} byte limit.",
                    )
                chunks.append(chunk)
            return FetchResult(
                ok=True,
                url=url,
                final_url=response.url,
                body=b"".join(chunks),
                content_type=content_type,
                status_code=response.status_code,
            )
        except requests.RequestException as exc:
            last_error = str(exc)
            if attempt < max_retries:
                time.sleep(2.0 * (attempt + 1))
    return FetchResult(ok=False, url=url, error=last_error)
