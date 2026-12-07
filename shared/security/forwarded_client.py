"""The client address the platform rate limit keys on (DT-07, live deep test 2026-12-06).

The limit used to take the **left-most** ``X-Forwarded-For`` element. The gateway forwards
``X-Forwarded-For: $proxy_add_x_forwarded_for`` (``nginx/proxy_params.conf``), which keeps
whatever the client sent and appends the real peer on the right, so the left-most element
is the client's own choice. Measured live: 125 requests with ``XFF=203.0.113.7`` gave
120×200 then 5×429, and switching to ``XFF=203.0.113.8`` gave 5 more 200s.

Same rule auth already applies (``services/auth/client_address.py``, gap
AUTH-IP-RATE-LIMIT-KEYS-ON-THE-GATEWAY-ADDRESS-01): read ``X-Forwarded-For`` only when the
direct peer is a trusted proxy, walk it from the right skipping trusted hops, and key on
the first untrusted element. Anything a client writes lands to the left of what the
proxies append, so it is never reached while the real client address is untrusted.

**Opt-in (owner decision, 2026-12-06).** The resolver applies only where
``PLATFORM_TRUSTED_PROXY_CIDRS`` is set. On Railway, X-Forwarded-For reaches the platform as
``<client>, 152.233.30.x, 100.64.0.y`` (``certification/evidence/edge_hop_measure_staging_20261018``),
so with the default trust list the key would stop at one of three Railway edge nodes and every
client on a node would share one bucket (lab receipt 1764-v1). Until the owner decides how
Railway is keyed (gap RATE-LIMIT-KEY-IS-A-RAILWAY-NODE-NOT-THE-CLIENT-01), an unset variable
keeps the previous behaviour: left-most XFF element, then X-Real-IP, then the peer. The v9
compose stack sets the variable, so behind its nginx the forged left-most element no longer
selects the bucket.

Values (comma/space separated): ``default`` ⇒ loopback, RFC 1918, IPv6 ULA and RFC 6598;
a list of networks; ``none`` ⇒ peer address only. An invalid value raises at import.

**Exact hop count (``PLATFORM_TRUSTED_PROXY_HOPS``).** Walking left past every address in a
trusted range has a hole (owner probe on 0baf6ee5): a client whose own address is private
(``10.0.0.77`` behind a proxy at ``10.0.0.10``) is skipped as if it were a proxy, so the
forged element to its left becomes the key. When the topology is known, set the number of
proxies that append to X-Forwarded-For; the key is then the element that many places from
the right — the address the outermost proxy saw — and nothing further left is read. v9 has
exactly one (its nginx), so the stack sets ``1``.

**Edge token (``PLATFORM_EDGE_TOKEN``, owner decision 2026-12-06).** The platform port is not
published, but every service on ``sahool-internal`` can still call ``sahool-platform:8000``
directly, and a private peer address does not prove the caller is nginx. In resolver mode,
X-Forwarded-For is read only when the request carries exactly one ``X-Sahool-Edge-Token``
equal to the configured secret (constant-time compare). Missing, wrong, duplicated or empty ⇒
the key is the connection address; JWT authentication and permissions are unaffected. nginx
drops any client-sent copy (``proxy_params.conf``) and sets it only on platform locations.
Resolver mode without a secret of at least 32 characters is a configuration error at import.
The secret must match ``[A-Za-z0-9_-]{32,}``: nginx interpolates it inside a double-quoted
``proxy_set_header`` (``nginx/nginx.v9.conf``), where ``"``, ``$`` or whitespace would break
the directive or send a value the platform's copy does not equal; such a value is refused at
import, like a short one, instead of failing every attestation silently. When a trusted peer
sends X-Forwarded-For without a valid token, one warning per process names the peer (never
the token) so an nginx/platform token mismatch is visible.
The token is never logged or returned. Uvicorn runs with its default forwarded-allow-ips
(127.0.0.1), so ``request.client`` is the TCP peer, not an address it rewrote.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import re
from collections.abc import Iterable
from typing import Any

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

DEFAULT_TRUSTED_PROXY_CIDRS: tuple[str, ...] = (
    "127.0.0.0/8",
    "::1/128",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "fc00::/7",
    "100.64.0.0/10",
)
_ENV = "PLATFORM_TRUSTED_PROXY_CIDRS"
UNKNOWN = "unknown"


def parse_trusted_networks(value: str | None) -> tuple[IPNetwork, ...]:
    """Unset/blank/``default`` ⇒ defaults; ``none`` ⇒ (); a bad element raises naming it."""
    if value is None or not value.strip() or value.strip().lower() == "default":
        items: Iterable[str] = DEFAULT_TRUSTED_PROXY_CIDRS
    elif value.strip().lower() == "none":
        return ()
    else:
        items = [p for p in value.replace(",", " ").split() if p]
    nets: list[IPNetwork] = []
    for item in items:
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise ValueError(f"{_ENV}: invalid network {item!r}: {exc}") from exc
    return tuple(nets)


TRUSTED_NETWORKS: tuple[IPNetwork, ...] = parse_trusted_networks(os.getenv(_ENV))
_HOPS_ENV = "PLATFORM_TRUSTED_PROXY_HOPS"


def parse_trusted_hops(value: str | None) -> int | None:
    """Unset/blank ⇒ None (walk the trusted ranges); otherwise a positive integer."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if not text.isdigit() or int(text) < 1:
        raise ValueError(f"{_HOPS_ENV}: expected a positive integer, got {value!r}")
    return int(text)


TRUSTED_HOPS: int | None = parse_trusted_hops(os.getenv(_HOPS_ENV))
#: False ⇒ the previous, client-selectable key (see the module docstring).
RESOLVER_ENABLED: bool = bool((os.getenv(_ENV) or "").strip())
_EDGE_ENV = "PLATFORM_EDGE_TOKEN"
EDGE_HEADER = "x-sahool-edge-token"
_MIN_EDGE_TOKEN_LEN = 32
#: Safe inside nginx's double-quoted ``proxy_set_header`` and in an HTTP header value.
_EDGE_TOKEN_FORMAT = re.compile(rf"[A-Za-z0-9_-]{{{_MIN_EDGE_TOKEN_LEN},}}")
_log = logging.getLogger(__name__)


def parse_edge_token(value: str | None, *, required: bool) -> str | None:
    """The configured edge secret; never echoed in an error.

    Not stripped: nginx's envsubst copies the value verbatim, so surrounding whitespace
    would make the two sides differ. It is refused instead."""
    token = value or ""
    if not token.strip():
        if required:
            raise ValueError(f"{_EDGE_ENV} is required when {_ENV} is set (DT-07 edge mode)")
        return None
    if not _EDGE_TOKEN_FORMAT.fullmatch(token):
        raise ValueError(
            f"{_EDGE_ENV} must be at least {_MIN_EDGE_TOKEN_LEN} characters of [A-Za-z0-9_-] "
            "(nginx quotes it in proxy_set_header)"
        )
    return token


EDGE_TOKEN: str | None = parse_edge_token(os.getenv(_EDGE_ENV), required=RESOLVER_ENABLED)


def edge_attested(values: list[str], token: str | None) -> bool:
    """Exactly one header value, equal to a configured non-empty secret."""
    if not token or len(values) != 1 or not values[0]:
        return False
    return hmac.compare_digest(values[0].encode("utf-8"), token.encode("utf-8"))


def _address(raw: str) -> IPAddress | None:
    """``v4``, ``v4:port``, ``v6``, ``[v6]``, ``[v6]:port`` ⇒ IP (IPv4-mapped unwrapped)."""
    text = raw.strip().strip('"')
    if not text:
        return None
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return None
        rest = text[end + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        text = text[1:end]
    elif text.count(":") == 1:
        host, _, port = text.partition(":")
        if not port.isdigit():
            return None
        text = host
    try:
        addr = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_trusted(addr: IPAddress, nets: tuple[IPNetwork, ...]) -> bool:
    return any(addr.version == net.version and addr in net for net in nets)


def resolve_rate_client(
    peer: str | None,
    forwarded_for: Iterable[str] = (),
    trusted: tuple[IPNetwork, ...] | None = None,
    hops: int | None = None,
) -> str:
    """The client address for a connection from ``peer`` carrying ``forwarded_for``.

    ``hops`` (default :data:`TRUSTED_HOPS`) set ⇒ the element that many places from the right;
    unset ⇒ the first element from the right outside the trusted ranges."""
    nets = TRUSTED_NETWORKS if trusted is None else trusted
    hops = TRUSTED_HOPS if hops is None else hops
    if not peer:
        return UNKNOWN
    peer_addr = _address(peer)
    peer_text = str(peer_addr) if peer_addr is not None else peer
    if peer_addr is None or not _is_trusted(peer_addr, nets):
        return peer_text
    elements = [e for value in forwarded_for for e in value.split(",")]
    if hops is not None:
        if len(elements) < hops:
            return peer_text  # fewer appended hops than proxies: no client address to trust
        addr = _address(elements[-hops])
        return str(addr) if addr is not None else peer_text
    outermost: IPAddress | None = None
    for element in reversed(elements):
        addr = _address(element)
        if addr is None:
            # Garbage between us and the client: nothing to its left is trustworthy.
            return peer_text
        if not _is_trusted(addr, nets):
            return str(addr)
        outermost = addr
    # Every hop is in a trusted range (a LAN client behind the compose gateway): the
    # outermost one is the client. Keying on the peer would put every LAN client in the
    # gateway's single bucket. A client inside a trusted range can already name any
    # address by prepending it, so this grants nothing the trust list did not.
    return str(outermost) if outermost is not None else peer_text


def legacy_rate_client_key(request: Any) -> str:
    """The key before DT-07, kept while ``PLATFORM_TRUSTED_PROXY_CIDRS`` is unset."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    client = getattr(request, "client", None)
    return request.headers.get("x-real-ip") or (getattr(client, "host", None) or UNKNOWN)


_unattested_warned = False


def _warn_unattested_forwarding(peer: str | None, edge_values: list[str], xff: list[str]) -> None:
    """Once per process: a trusted peer forwarded a client without proving it is nginx.

    The usual cause is a ``PLATFORM_EDGE_TOKEN`` mismatch between nginx and the platform,
    which silently puts every client behind nginx in nginx's single bucket. The token and
    the header values are never logged; only the peer and why attestation failed."""
    global _unattested_warned
    if _unattested_warned or not peer or not any(v.strip() for v in xff):
        return
    addr = _address(peer)
    if addr is None or not _is_trusted(addr, TRUSTED_NETWORKS):
        return
    _unattested_warned = True
    reason = (
        "absent"
        if not edge_values
        else "duplicated"
        if len(edge_values) > 1
        else "not the configured value"
    )
    _log.warning(
        "DT-07: trusted peer %s sent X-Forwarded-For but its %s header is %s; rate-limiting "
        "on the peer address. Check that %s is identical for nginx and the platform. "
        "Logged once per process.",
        addr,
        EDGE_HEADER,
        reason,
        _EDGE_ENV,
    )


def rate_client_key(request: Any) -> str:
    if not RESOLVER_ENABLED:
        return legacy_rate_client_key(request)
    client = getattr(request, "client", None)
    peer = getattr(client, "host", None) if client else None
    edge_values = request.headers.getlist(EDGE_HEADER)
    xff = request.headers.getlist("x-forwarded-for")
    if not edge_attested(edge_values, EDGE_TOKEN):
        # Not nginx (or not proven): the caller's own connection address, never its XFF.
        _warn_unattested_forwarding(peer, edge_values, xff)
        return resolve_rate_client(peer, ())
    return resolve_rate_client(peer, xff)
