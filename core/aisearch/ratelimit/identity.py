"""Who is the visitor? (ADR-0003, docs/governance.md section 4.)

* A request with a **secret site key** comes from the plugin's proxy, which forwards the real
  visitor in ``X-End-User-IP``. Honour it (when it is a valid IP).
* Any other request (**public key**) is a browser calling directly: the header is client
  controlled and must be ignored. Use the socket address.
* The IP is personal information: counters are keyed on a salted hash with a salt that rotates
  daily, never on the raw address, and the hash is not logged.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
from datetime import datetime
from typing import Literal

from aisearch.db import utcnow

UNKNOWN_ADDRESS = "unknown"


def resolve_visitor_ip(
    key_kind: Literal["secret", "public"],
    end_user_ip_header: str | None,
    socket_address: str | None,
) -> str:
    """The address that identifies the visitor, by the trust rule above."""
    candidate = socket_address
    if key_kind == "secret" and end_user_ip_header:
        candidate = end_user_ip_header.strip()
    return _normalise(candidate) or _normalise(socket_address) or UNKNOWN_ADDRESS


def _normalise(value: str | None) -> str | None:
    if not value:
        return None
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if address.version == 6:
        # One /64 is one subscriber: stops a visitor rotating through their prefix.
        return str(ipaddress.ip_network(f"{address}/64", strict=False).network_address)
    return str(address)


class VisitorHasher:
    """Turns (tenant, address) into an opaque counter key that rotates every UTC day."""

    def __init__(self, secret: bytes) -> None:
        self._secret = secret

    def visitor_key(self, tenant_id: str, address: str, now: datetime | None = None) -> str:
        day = (now or utcnow()).strftime("%Y-%m-%d")
        daily_salt = hmac.new(self._secret, day.encode(), hashlib.sha256).digest()
        digest = hashlib.sha256(daily_salt + f"{tenant_id}|{address}".encode()).hexdigest()
        return f"v:{tenant_id}:{digest[:32]}"
