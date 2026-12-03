from __future__ import annotations

import json
import os
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlencode

from apple_maps_mcp.config import load_settings


@dataclass(frozen=True)
class MapsBridgeError(Exception):
    error_code: str
    message: str
    suggestion: str | None = None


class AppleMapsBridge:
    def __init__(self, helper_source: Path, helper_binary: Path) -> None:
        self.helper_source = helper_source
        self.helper_binary = helper_binary
        self.timeout_seconds = 20

    def helper_available(self) -> tuple[bool, bool]:
        return self.helper_source.exists(), self.helper_binary.exists()

    def _ensure_helper(self) -> None:
        if not self.helper_source.exists():
            raise MapsBridgeError(
                "HELPER_SOURCE_MISSING",
                f"Missing Apple Maps helper source at '{self.helper_source}'.",
                "Reinstall apple-maps-mcp and retry.",
            )
        if self.helper_binary.exists() and self.helper_binary.stat().st_mtime >= self.helper_source.stat().st_mtime:
            return
        # Compile beside the target and rename atomically, so a concurrent caller never runs a half-written binary.
        # A per-call name: the pid is shared by every thread of this server.
        temp_binary = self.helper_binary.with_name(f".{self.helper_binary.name}.{uuid.uuid4().hex}.tmp")
        try:
            try:
                self.helper_binary.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise MapsBridgeError("HELPER_INSTALL_FAILED", f"Could not create the helper directory: {exc}.", "Retry the request.") from exc
            subprocess.run(
                ["swiftc", "-parse-as-library", "-O", str(self.helper_source), "-o", str(temp_binary)],
                capture_output=True,
                check=True,
                text=True,
                timeout=self.timeout_seconds,
            )
            try:
                os.replace(temp_binary, self.helper_binary)
            except OSError as exc:
                raise MapsBridgeError("HELPER_INSTALL_FAILED", f"Could not install the compiled Apple Maps helper: {exc}.", "Retry the request.") from exc
        except subprocess.TimeoutExpired as exc:
            raise MapsBridgeError(
                "HELPER_COMPILE_TIMEOUT",
                "Timed out while compiling the Apple Maps helper.",
                "Confirm Xcode command line tools are installed, then retry.",
            ) from exc
        except OSError as exc:
            raise MapsBridgeError(
                "SWIFTC_UNAVAILABLE",
                f"Could not run 'swiftc': {exc}.",
                "This server requires macOS with the Swift toolchain (swiftc) available.",
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.strip() if exc.stderr else ""
            raise MapsBridgeError(
                "HELPER_COMPILE_FAILED",
                stderr or "Failed to compile the Apple Maps helper.",
                "Install Xcode command line tools and retry.",
            ) from exc
        finally:
            temp_binary.unlink(missing_ok=True)

    def _run_helper(self, command: str, payload: dict[str, object]) -> dict[str, Any]:
        # Decoded helper JSON; callers validate the shape with the response models.
        self._ensure_helper()
        try:
            result = subprocess.run(
                [str(self.helper_binary), command, json.dumps(payload)],
                capture_output=True,
                check=True,
                text=True,
                timeout=self.timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise MapsBridgeError(
                "HELPER_TIMEOUT",
                "Apple Maps helper timed out while waiting for MapKit.",
                "Retry the request, or confirm Maps and Location Services are available on this Mac.",
            ) from exc
        except OSError as exc:
            raise MapsBridgeError(
                "HELPER_UNAVAILABLE",
                f"Could not run the Apple Maps helper '{self.helper_binary}': {exc}.",
                "This server requires macOS with the compiled Apple Maps helper available.",
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.strip() or exc.stdout.strip()
            raise MapsBridgeError("HELPER_FAILED", stderr or "Apple Maps helper failed.", "Retry the request.") from exc
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise MapsBridgeError("INVALID_RESPONSE", "Apple Maps helper returned invalid JSON.", "Retry the request.") from exc

    def search_places(self, query: str, limit: int = 5) -> dict[str, Any]:
        return self._run_helper("search-places", {"query": query, "limit": limit})

    def directions(self, origin: str, destination: str, transport: str = "driving") -> dict[str, Any]:
        payload = self._run_helper("directions", {"origin": origin, "destination": destination, "transport": transport})
        payload["maps_url"] = self.maps_url(destination=destination, origin=origin, transport=transport)
        return payload

    def maps_url(self, destination: str, origin: str | None = None, transport: str = "driving") -> str:
        params = {"daddr": destination}
        if origin:
            params["saddr"] = origin
        transport_flag = {"driving": "d", "walking": "w", "transit": "r"}.get(transport, "d")
        params["dirflg"] = transport_flag
        return f"https://maps.apple.com/?{urlencode(params, quote_via=quote_plus)}"


def build_bridge() -> AppleMapsBridge:
    settings = load_settings()
    return AppleMapsBridge(settings.helper_source, settings.helper_binary)
