import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    server_name: str
    version: str
    safety_mode: str
    allowed_roots: tuple[Path, ...]
    transport: str
    host: str
    port: int
    log_level: str


def _parse_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _default_roots() -> tuple[Path, ...]:
    home = Path.home()
    candidates = (
        home / "Desktop",
        home / "Documents",
        home / "Downloads",
        home / "Library" / "Mobile Documents" / "com~apple~CloudDocs",
    )
    existing = [path for path in candidates if path.exists()]
    return tuple(existing or [home / "Downloads"])


def roots_file() -> Path:
    return Path.home() / ".config" / "apple-files-mcp" / "allowed-roots"


def _roots_value(env_value: str | None) -> str | None:
    # The roots file wins over the environment variable. Its directory is outside every
    # path the Claude Code sandbox may write, so only an unsandboxed process edits the list.
    path = roots_file()
    if not path.is_file():
        return env_value
    lines = (line.split("#", 1)[0].strip() for line in path.read_text().splitlines())
    # An empty file fails closed with no roots, like a blank variable.
    return ",".join(line for line in lines if line) or ","


def _parse_roots(value: str | None) -> tuple[Path, ...]:
    # Unset, or an empty string that some clients pass for an optional variable: the defaults.
    if not value:
        return _default_roots()
    roots = []
    for raw in value.split(","):
        entry = raw.strip()
        if not entry:
            continue
        path = Path(entry).expanduser()
        if not path.is_absolute():
            raise ValueError(
                f"APPLE_FILES_MCP_ALLOWED_ROOTS entry {entry!r} is not an absolute path; "
                "use absolute paths or ~/ prefixes."
            )
        roots.append(path)
    # Set but blank (',', ' '): fail closed with no roots, never the broad defaults.
    return tuple(roots)


def _roots_mtime() -> int | None:
    try:
        return roots_file().stat().st_mtime_ns
    except OSError:
        return None


@lru_cache(maxsize=1)
def _load_settings(roots_mtime: int | None) -> Settings:  # roots_mtime only keys the cache
    safety_mode = os.environ.get("APPLE_FILES_MCP_SAFETY_MODE", "safe_manage").strip().lower()
    if safety_mode not in {"safe_readonly", "safe_manage", "full_access"}:
        safety_mode = "safe_readonly"
    return Settings(
        server_name="Apple Files MCP",
        version="1.1.11",
        safety_mode=safety_mode,
        allowed_roots=_parse_roots(_roots_value(os.environ.get("APPLE_FILES_MCP_ALLOWED_ROOTS"))),
        transport=os.environ.get("APPLE_FILES_MCP_TRANSPORT", "stdio").strip().lower() or "stdio",
        host=os.environ.get("APPLE_FILES_MCP_HOST", "127.0.0.1"),
        port=_parse_int(os.environ.get("APPLE_FILES_MCP_PORT"), 8000),
        log_level=os.environ.get("APPLE_FILES_MCP_LOG_LEVEL", "INFO").strip().upper() or "INFO",
    )


def load_settings() -> Settings:
    # Keyed on the roots file mtime, so editing the file takes effect without a restart.
    return _load_settings(_roots_mtime())


load_settings.cache_clear = _load_settings.cache_clear  # pyright: ignore[reportFunctionMemberAccess]  # ty: ignore[missing-attribute]
