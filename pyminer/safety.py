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


def peer_address(response) -> str | None:
    """The address the HTTP client really connected to, or None.

    The name was resolved once for check_public_url. The client resolves it
    again when it connects, so the answer can differ. This reads the address
    of the open socket, which is the one that answered.
    """
    raw = getattr(response, "raw", None)
    for holder in (getattr(raw, "_connection", None), raw):
        sock = getattr(holder, "sock", None) if holder is not None else None
        if sock is None:
            continue
        try:
            return str(sock.getpeername()[0])
        except (OSError, AttributeError, IndexError, TypeError):
            continue
    # Older urllib3 wraps the socket deeper in the response object.
    sock = getattr(getattr(getattr(raw, "_fp", None), "fp", None), "raw", None)
    sock = getattr(sock, "_sock", None)
    if sock is not None:
        try:
            return str(sock.getpeername()[0])
        except (OSError, AttributeError, IndexError, TypeError):
            return None
    return None


def check_peer_address(response, url: str, *,
                       allow_private: bool = False) -> tuple[bool, str]:
    """Stop a response from a local or private address.

    This is a connection-level check, not DNS pinning. It runs after the
    connection opens and before the body is read, so a name that changes its
    answer between the check and the request cannot pass data back.
    """
    if allow_private:
        return True, ""
    host = (urlparse(url).hostname or "").lower()
    address = peer_address(response)
    if not address:
        return False, f"Could not confirm the address that answered for {host}."
    if not _ip_is_public(address):
        return False, f"Blocked local or private address that answered for {host}: {address}"
    return True, ""


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()
