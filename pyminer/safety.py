from __future__ import annotations

import ipaddress
import socket
import threading
from urllib.parse import urlparse

# Hosts that must never be fetched: loopback, private, link-local, reserved,
# multicast and unspecified addresses. A public name can resolve to one of
# these too, so the check runs after DNS resolution.
_LOCK = threading.Lock()
_CACHE: dict[str, tuple[bool, str]] = {}


def _ip_is_public(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def _resolve(host: str) -> tuple[set[str] | None, str]:
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        return None, f"DNS lookup failed for {host}: {exc}"
    return {info[4][0] for info in infos if info[4]}, ""


def check_public_url(url: str, *, allow_private: bool = False,
                     resolve: bool = True) -> tuple[bool, str]:
    """Refuse a URL that points at this machine or a local network.

    The allowlist says which sites are in scope. This check says which
    addresses may be contacted at all, even if a name is on the allowlist.
    """
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False, "Only HTTP(S) URLs are accepted."
    host = (parsed.hostname or "").strip(".").lower()
    if not host:
        return False, "URL has no hostname."
    if allow_private:
        return True, ""

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _ip_is_public(str(literal)):
            return True, ""
        return False, f"Blocked local or private address: {host}"

    with _LOCK:
        cached = _CACHE.get(host)
    if cached is not None:
        return cached

    if not resolve:
        return True, ""
    addresses, error = _resolve(host)
    if addresses is None:
        result = (False, error)
    elif not addresses:
        result = (False, f"DNS lookup returned no address for {host}.")
    else:
        bad = sorted(address for address in addresses if not _ip_is_public(address))
        result = (True, "") if not bad else (
            False, f"Blocked local or private address for {host}: {bad[0]}"
        )
    with _LOCK:
        _CACHE[host] = result
    return result


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()
