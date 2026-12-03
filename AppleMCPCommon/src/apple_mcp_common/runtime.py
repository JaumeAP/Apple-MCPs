from __future__ import annotations

import ipaddress
import logging
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

# Exactly Foundation's CharacterSet.whitespacesAndNewlines (enumerated with
# swiftc on macOS 26). It differs from str.strip(): it trims U+200B and keeps
# U+001C-U+001F.
SWIFT_WHITESPACE = "".join(
    map(chr, (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0x85, 0xA0, 0x1680, *range(0x2000, 0x200C), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000))
)


def swift_trim(value: str) -> str:
    """Trim the way the Swift helpers trim ids and strings.

    Python must see the same id the helper will act on: an allowlist lookup on
    an id the helper later trims differently is an allowlist bypass.
    """
    return value.strip(SWIFT_WHITESPACE)


ZERO_WIDTH = "​‌‍﻿"


def clear_if_blank(value: str | None) -> str | None:
    """Return "" for a value that is blank once whitespace and zero-width characters go.

    A notes or location field set to such a value clears the field. Sending the
    explicit empty string makes the native helper and the automation fallback
    agree, instead of the fallback storing an invisible value. None stays None
    (no change); any other value is returned untouched.
    """
    if value is not None and not value.strip(SWIFT_WHITESPACE + ZERO_WIDTH):
        return ""
    return value


def python_log_level(value: str | None) -> int:
    """Map a LOG_LEVEL setting to a logging level; unknown names fall back to INFO.

    Only real level names count. ``getattr(logging, value)`` would also accept
    module attributes such as ``BASIC_FORMAT`` and crash ``basicConfig``.
    """
    return logging.getLevelNamesMapping().get((value or "").strip().upper(), logging.INFO)


def require_loopback_host(host: str) -> str:
    """Return a normalized loopback HTTP host or reject network exposure.

    ``localhost`` is lowercased and an address is returned in its canonical
    spelling, so ``Localhost`` and ``0:0:0:0:0:0:0:1`` come back as ``localhost``
    and ``::1``.
    """
    normalized = host.strip()
    if normalized.lower() == "localhost":
        return "localhost"
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise ValueError(f"Streamable HTTP host must be a loopback address, got {host!r}") from exc
    if not address.is_loopback:
        raise ValueError(f"Streamable HTTP host must be a loopback address, got {host!r}")
    return str(address)


_STANDARD_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")


def loopback_transport_security(host: str) -> TransportSecuritySettings:
    """Host and Origin checks for a server bound to ``host``.

    The SDK turns these checks on by itself only when the host is exactly
    ``127.0.0.1``, ``localhost`` or ``::1``. Any other loopback host, such as
    ``127.0.0.2``, would bind locally but accept requests carrying a foreign
    Host or Origin, which is what DNS rebinding needs. This always turns the
    checks on and allows the bound host next to the three standard names.
    """
    bound = require_loopback_host(host)
    names = list(_STANDARD_LOOPBACK_NAMES)
    own = f"[{bound}]" if ":" in bound else bound
    if own not in names:
        names.append(own)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        # With and without a port: a client on port 80 sends the bare name.
        allowed_hosts=[entry for name in names for entry in (name, f"{name}:*")],
        allowed_origins=[entry for name in names for entry in (f"http://{name}", f"http://{name}:*")],
    )


def _uses_modern_subscriptions(ctx: Any) -> bool:
    return ctx.protocol_version in MODERN_PROTOCOL_VERSIONS


async def notify_resource_updated(ctx: Any, uri: str) -> None:
    """Notify the resource update over the negotiated protocol's API."""
    if _uses_modern_subscriptions(ctx):
        await ctx.notify_resource_updated(uri)
    else:
        await ctx.request_context.session.send_resource_updated(uri)


async def notify_resources_changed(ctx: Any) -> None:
    """Notify the resource-list change over the negotiated protocol's API."""
    if _uses_modern_subscriptions(ctx):
        await ctx.notify_resources_changed()
    else:
        await ctx.request_context.session.send_resource_list_changed()
