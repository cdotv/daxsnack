"""Build URLs for the broker's REST resources without accepting arbitrary origins."""

import re
from urllib.parse import quote

from core.capital_auth import checked_base


def broker_url(base: str, resource: str, identifier: str) -> str:
    origin = checked_base(base)
    if resource not in ("prices", "markets", "positions", "confirms"):
        raise ValueError("Unexpected broker resource")
    if not isinstance(identifier, str) or not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9._+@:=~-]{0,255}", identifier
    ):
        raise ValueError("Invalid broker resource identifier")
    return f"{origin}/api/v1/{resource}/{quote(identifier,safe='')}"
