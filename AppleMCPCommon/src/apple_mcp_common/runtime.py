from __future__ import annotations

import logging
from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types.version import MODERN_PROTOCOL_VERSIONS, is_version_at_least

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
    """Return a normalized loopback HTTP host or reject anything else.

    Only ``127.0.0.1``, ``::1`` and ``localhost`` are accepted, not other
    loopback addresses or other spellings of these.
    """
    normalized = host.strip().lower()
    if normalized not in CANONICAL_LOOPBACK_HOSTS:
        raise ValueError(f"Streamable HTTP host must be a loopback address (127.0.0.1, ::1 or localhost), got {host!r}")
    return normalized


CANONICAL_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_STANDARD_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")


def loopback_transport_security(host: str) -> TransportSecuritySettings:
    """Host and Origin checks for a server bound to ``host``.

    A foreign Host or Origin is what DNS rebinding needs, so the checks are
    always on, whatever the SDK would decide from the host's spelling.
    """
    require_loopback_host(host)
    names = _STANDARD_LOOPBACK_NAMES
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        # With and without a port: a client on port 80 sends the bare name.
        allowed_hosts=[entry for name in names for entry in (name, f"{name}:*")],
        allowed_origins=[entry for name in names for entry in (f"http://{name}", f"http://{name}:*")],
    )


def client_answers_forms(ctx: Context) -> bool:
    capabilities = ctx.client_capabilities
    elicitation = capabilities.elicitation if capabilities is not None else None
    if elicitation is None or (elicitation.form is None and elicitation.url is not None):
        return False
    version = ctx.protocol_version
    return (version is not None and is_version_at_least(version, "2026-07-28")) or ctx.session.can_send_request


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
