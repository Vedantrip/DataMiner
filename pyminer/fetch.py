from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests

from . import safety

RETRY_STATUS = {429, 500, 502, 503, 504}
REDIRECT_STATUS = {301, 302, 303, 307, 308}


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
    """Fetch robots.txt once per host and reuse the answer for every URL.

    The robots.txt request goes through the same guarded download as a
    document: the allowlist and the address rule are checked on every redirect
    hop, the size is limited, the peer address is checked, and the streamed
    response is always closed.
    """

    MAX_BYTES = 512 * 1024

    def __init__(self, user_agent: str, timeout: int = 10, check_addresses: bool = True,
                 session: requests.Session | None = None,
                 throttle: HostThrottle | None = None, guard=None):
        self.user_agent = user_agent
        self.timeout = timeout
        # A robots.txt request is a request too. Do not send it to a local or
        # private address, even when the name is on the allowlist.
        self.check_addresses = check_addresses
        self.guard = guard
        self._session = session
        self._throttle = throttle or HostThrottle(0)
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
        if self._session is None:
            self._session = make_session(self.user_agent)
        try:
            result = fetch(
                robots_url, self._session, self._throttle,
                timeout=float(self.timeout), max_bytes=self.MAX_BYTES,
                max_retries=0, guard=self.guard,
                allow_private=not self.check_addresses, max_redirects=3,
            )
        except Exception as exc:  # a guard or a fake response must not crash a run
            return RobotsEntry(False, None, f"robots.txt could not be checked: {exc}", [])
        status = result.status_code
        if not result.ok:
            if status == 429:
                return RobotsEntry(False, None, "robots.txt answered HTTP 429.", [])
            if 400 <= status < 500:
                # RFC 9309: a robots.txt that is not there puts no limit on the
                # crawler. Many file hosts answer 403 for a missing file.
                return RobotsEntry(True, None, "", [])
            if status >= 500:
                return RobotsEntry(False, None, f"robots.txt returned HTTP {status}.", [])
            # No status means the request itself failed: fail closed.
            return RobotsEntry(
                False, None, f"robots.txt could not be checked: {result.error}", []
            )
        text = result.body.decode("utf-8", "replace")
        sitemaps = []
        for line in text.splitlines():
            key, _, value = line.partition(":")
            if key.strip().lower() == "sitemap" and value.strip():
                sitemaps.append(value.strip())
        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(text.splitlines())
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


def _policy_check(url: str, guard, allow_private: bool) -> tuple[bool, str]:
    """Apply the allowlist first, then the address rule.

    The allowlist is a cheap local check. The address rule may need a DNS
    lookup, so it runs only for a URL the allowlist already accepted.
    """
    if guard is not None:
        ok, reason = guard(url)
        if not ok:
            return False, reason
    return safety.check_public_url(url, allow_private=allow_private)


def fetch(
    url: str,
    session: requests.Session,
    throttle: HostThrottle,
    *,
    timeout: float = 25,
    max_bytes: int = 35 * 1024 * 1024,
    max_retries: int = 2,
    guard=None,
    allow_private: bool = False,
    max_redirects: int = 5,
) -> FetchResult:
    """Download one URL with retries and a size limit. Never raises.

    Redirects are followed by hand so that every hop is checked against the
    allowlist and the private-address rule before it is fetched. A redirect
    off the allowlist stops the download instead of being followed.
    """
    current = url
    redirects = 0
    attempt = 0
    last_error = ""
    while True:
        ok, reason = _policy_check(current, guard, allow_private)
        if not ok:
            return FetchResult(ok=False, url=url, final_url=current, error=reason)
        throttle.wait(current)
        try:
            response = session.get(current, timeout=timeout, stream=True, allow_redirects=False)
        except requests.RequestException as exc:
            last_error = str(exc)
            if attempt < max_retries:
                attempt += 1
                time.sleep(2.0 * attempt)
                continue
            return FetchResult(ok=False, url=url, final_url=current, error=last_error)

        if response.status_code in REDIRECT_STATUS:
            location = response.headers.get("Location", "")
            response.close()
            if not location:
                return FetchResult(
                    ok=False, url=url, final_url=current,
                    status_code=response.status_code,
                    error="Redirect without a Location header.",
                )
            redirects += 1
            if redirects > max_redirects:
                return FetchResult(
                    ok=False, url=url, final_url=current,
                    error="Too many redirects.",
                )
            current = urljoin(current, location)
            continue

        if response.status_code in RETRY_STATUS and attempt < max_retries:
            last_error = f"HTTP {response.status_code}"
            pause = _retry_after_seconds(response, 2.0 * (attempt + 1))
            response.close()
            attempt += 1
            time.sleep(pause)
            continue

        try:
            # The safety check resolved the name before the request. The HTTP
            # client resolved it again when it connected. Check the address
            # that really answered before any body is read.
            peer_ok, peer_reason = safety.check_peer_address(
                response, current, allow_private=allow_private
            )
            if not peer_ok:
                return FetchResult(ok=False, url=url, final_url=current,
                                   status_code=response.status_code, error=peer_reason)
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
                        ok=False, url=url, final_url=current,
                        status_code=response.status_code,
                        error=f"File exceeded {max_bytes} byte limit.",
                    )
                chunks.append(chunk)
            return FetchResult(
                ok=True,
                url=url,
                final_url=current,
                body=b"".join(chunks),
                content_type=content_type,
                status_code=response.status_code,
            )
        except requests.RequestException as exc:
            return FetchResult(ok=False, url=url, final_url=current,
                               status_code=response.status_code, error=str(exc))
        finally:
            # Close every stream, including one that hit the size limit or a
            # read error, so the socket goes back at once.
            response.close()
