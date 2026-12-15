"""The visitor's own IP address, when it can be trusted.

Behind a hosting proxy the app's peer address is the proxy's, not the
visitor's, so every visitor looks the same. X-Forwarded-For carries the real
address, but a visitor can send that header too: each proxy only appends the
address it received the connection from, so anything to the left of what our
own proxies wrote is whatever the visitor typed.

TRUSTED_PROXY_HOPS says how many proxies of ours stand in front of the app.
Reading the chain from the right (the X-Forwarded-For entries, then the peer
address itself), the first `hops` entries were written by those proxies and the
next one is the address that connected to the outermost of them: the visitor.

With TRUSTED_PROXY_HOPS=0 (the default) nothing is trusted and this returns
None, so features keyed on a visitor's address stay off rather than putting
every visitor on one shared key. Set it only after checking, on the real
deployment, how many entries the proxies add.
"""

from __future__ import annotations

import ipaddress

from fastapi import Request

from app.config import get_settings


def _valid_ip(value: str) -> str | None:
    value = value.strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def client_ip_from_chain(
    forwarded_for: str | None, peer: str | None, hops: int
) -> str | None:
    """The visitor's address from an X-Forwarded-For value and the peer
    address, given `hops` trusted proxies; None when it can't be known."""
    if hops <= 0 or not peer:
        return None
    chain = [part.strip() for part in (forwarded_for or "").split(",") if part.strip()]
    chain.append(peer)
    # chain[-1] is the proxy that connected to us; the trusted proxies wrote
    # the last `hops` entries, so the visitor is the one before them.
    if len(chain) < hops + 1:
        return None
    return _valid_ip(chain[-(hops + 1)])


def trusted_client_ip(request: Request) -> str | None:
    """The visitor's IP address, or None when it can't be trusted (including
    whenever TRUSTED_PROXY_HOPS is 0)."""
    hops = get_settings().trusted_proxy_hops
    peer = request.client.host if request.client else None
    return client_ip_from_chain(request.headers.get("x-forwarded-for"), peer, hops)
