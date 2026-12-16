from __future__ import annotations

import base64
import binascii
import ctypes
import errno
import heapq
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypeVar

from apple_files_mcp.config import load_settings
from apple_files_mcp.models import FileEntry, SkippedRoot
from apple_files_mcp.permissions import SAFETY_ENV_VAR
from apple_mcp_common.atomic import rename_without_replacement
from apple_mcp_common.safety import safety_block_suggestion

T = TypeVar("T")

_LAUNCHABLE_SUFFIXES = {
    "bundles": {".app", ".workflow", ".action", ".pkg", ".mpkg", ".osax", ".prefpane", ".scptd"},
    "files": {".command", ".tool", ".terminal", ".jar", ".inetloc", ".fileloc", ".shortcut", ".scpt", ".applescript"},
    "executable_scripts": {"", ".sh", ".zsh", ".bash", ".csh", ".fish", ".py", ".rb", ".pl", ".js"},
}


@dataclass(frozen=True)
class FilesBridgeError(Exception):
    error_code: str
    message: str
    suggestion: str | None = None


def _iso_timestamp(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat().replace("+00:00", "Z")


class FilesBridge:
    _ICLOUD_SUFFIX = Path("Library/Mobile Documents/com~apple~CloudDocs")
    _MAX_READ_BYTES = 1_000_000
    _MAX_WRITE_BYTES = 10_000_000

    def __init__(self, allowed_roots: tuple[Path, ...]) -> None:
        self.allowed_roots = tuple(path.expanduser().resolve(strict=False) for path in allowed_roots)

    def list_allowed_roots(self) -> list[str]:
        return [str(path) for path in self.allowed_roots]

    def _icloud_root(self) -> Path | None:
        root = Path.home() / self._ICLOUD_SUFFIX
        return root if root.exists() else None

    def _is_icloud_path(self, path: Path) -> bool:
        icloud_root = self._icloud_root()
        return icloud_root is not None and path.is_relative_to(icloud_root)

    def _location_kind(self, path: Path) -> str:
        return "icloud" if self._is_icloud_path(path) else "local"

    def _ensure_allowed(
        self,
        path: str,
        *,
        allow_missing: Literal["leaf", "parents"] | None = None,
        follow_leaf: bool = True,
        refuse_hidden: bool = False,
    ) -> Path:
        self._validate_path(path)
        candidate = Path(path).expanduser()
        if not follow_leaf and candidate.name == "..":
            raise FilesBridgeError("INVALID_INPUT", "A mutation path cannot end in '..'.")
        resolved = candidate.resolve(strict=False) if follow_leaf else candidate.parent.resolve(strict=False) / candidate.name
        if not any(resolved.is_relative_to(root) for root in self.allowed_roots):
            raise FilesBridgeError(
                "PATH_NOT_ALLOWED",
                f"Path is outside the allowed roots: {path}",
                "Use files_list_allowed_roots to find an allowed base path.",
            )
        if not allow_missing and not (resolved.exists() or (not follow_leaf and resolved.is_symlink())):
            raise FilesBridgeError("PATH_NOT_FOUND", f"Path does not exist: {resolved}", "Choose an existing file or folder.")
        if allow_missing == "leaf" and not resolved.parent.exists():
            raise FilesBridgeError("PARENT_NOT_FOUND", f"Parent folder does not exist: {resolved.parent}", "Choose a destination inside an existing folder.")
        if allow_missing == "parents" and not resolved.exists():
            ancestor = next((parent for parent in resolved.parents if parent.exists()), None)
            if ancestor is None or not any(ancestor.is_relative_to(root) for root in self.allowed_roots):
                raise FilesBridgeError(
                    "PATH_NOT_ALLOWED",
                    f"Path has no existing parent inside the allowed roots: {path}",
                    "Use files_list_allowed_roots to find an allowed base path.",
                )
        # Hidden segments below the root are refused for destinations, as search already skips them.
        if refuse_hidden:
            root = next(root for root in self.allowed_roots if resolved.is_relative_to(root))
            if any(part.startswith(".") for part in resolved.relative_to(root).parts):
                raise FilesBridgeError(
                    "PATH_NOT_ALLOWED",
                    f"Destination has a hidden path segment: {resolved}",
                    "Choose a destination without a segment that starts with a dot.",
                )
        return resolved

    def _entry(self, path: Path) -> FileEntry:
        metadata = path.lstat()
        is_directory = stat.S_ISDIR(metadata.st_mode)
        return FileEntry(
            path=str(path),
            name=path.name or str(path),
            parent=str(path.parent),
            is_directory=is_directory,
            size_bytes=None if is_directory else metadata.st_size,
            modified_at=_iso_timestamp(metadata.st_mtime),
            extension=path.suffix.lower() or None,
            tags=[],
            is_icloud=self._is_icloud_path(path),
            location_kind=self._location_kind(path),
        )

    def _run(self, *command: str) -> str:
        try:
            result = subprocess.run(
                list(command),
                capture_output=True,
                check=True,
                text=True,
                timeout=5,
            )
        except FileNotFoundError as exc:
            raise FilesBridgeError("COMMAND_NOT_FOUND", f"Missing command: {command[0]}", "Run this server on macOS.") from exc
        except OSError as exc:
            raise FilesBridgeError("COMMAND_FAILED", f"Could not run {command[0]}: {exc}", "Run this server on macOS.") from exc
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.strip() or exc.stdout.strip()
            raise FilesBridgeError("COMMAND_FAILED", stderr or "File system command failed.", "Retry the request.") from exc
        except subprocess.TimeoutExpired as exc:
            raise FilesBridgeError("COMMAND_TIMEOUT", f"Timed out while running {command[0]}.", "Retry the request.") from exc
        return result.stdout.strip()

    def _read_tag_attribute(self, path: Path) -> list[str]:
        try:
            raw = self._run("xattr", "-px", "com.apple.metadata:_kMDItemUserTags", str(path))
        except FilesBridgeError as exc:
            if exc.error_code == "COMMAND_FAILED" and "no such xattr" in exc.message.lower():
                return []
            raise
        if not raw:
            return []
        payload = bytes.fromhex("".join(raw.split()))
        try:
            values = plistlib.loads(payload)
        except Exception as exc:
            raise FilesBridgeError("TAG_READ_FAILED", f"Could not decode Finder tags for {path}.", "Retry the request.") from exc
        if not isinstance(values, list):
            return []
        tags: list[str] = []
        for item in values:
            if not isinstance(item, str):
                continue
            visible = item.split("\n", 1)[0].strip()
            if visible and visible not in tags:
                tags.append(visible)
        return tags

    def _write_tag_attribute(self, path: Path, tags: list[str]) -> None:
        normalized = []
        seen: set[str] = set()
        for tag in tags:
            cleaned = tag.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        if not normalized:
            try:
                self._run("xattr", "-d", "com.apple.metadata:_kMDItemUserTags", str(path))
            except FilesBridgeError as exc:
                if exc.error_code == "COMMAND_FAILED" and "no such xattr" in exc.message.lower():
                    return
                raise
            return
        payload = plistlib.dumps(normalized, fmt=plistlib.FMT_BINARY).hex()
        self._run("xattr", "-wx", "com.apple.metadata:_kMDItemUserTags", payload, str(path))

    def list_directory(self, path: str) -> list[FileEntry]:
        directory = self._ensure_allowed(path)
        if not directory.is_dir():
            raise FilesBridgeError("NOT_A_DIRECTORY", f"Path is not a directory: {directory}", "Choose a folder path.")
        entries = [self._entry(item) for item in directory.iterdir()]
        return sorted(entries, key=lambda entry: (not entry.is_directory, entry.name.lower()))

    def search_files(self, query: str, base_path: str | None = None, limit: int = 25) -> list[FileEntry]:
        needle = query.strip().lower()
        if not needle:
            raise FilesBridgeError("INVALID_INPUT", "query must not be empty", "Provide part of a file or folder name.")
        roots = [self._ensure_allowed(base_path)] if base_path else list(self.allowed_roots)
        if limit <= 0:
            return []
        matches: list[FileEntry] = []
        for root in roots:
            for current_root, dirnames, filenames in os.walk(root):
                dirnames[:] = [name for name in dirnames if not name.startswith(".")]
                for name in [*dirnames, *filenames]:
                    if needle in name.lower():
                        path = Path(current_root) / name
                        matches.append(self._entry(path))
                        if len(matches) >= limit:
                            return matches
        return matches

    def file_info(self, path: str) -> FileEntry:
        return self._entry(self._ensure_allowed(path))

    def read_text_file(self, path: str, max_bytes: int = 100_000) -> tuple[str, bool]:
        file_path = self._ensure_allowed(path)
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 1 <= max_bytes <= 10 * 1024 * 1024:
            raise FilesBridgeError("INVALID_INPUT", "max_bytes must be an integer between 1 and 10485760.")
        if not file_path.is_file():
            raise FilesBridgeError("NOT_A_FILE", f"Path is not a regular file: {file_path}", "Choose a text file path.")
        # One call never returns more than the read cap; files_read_chunk covers the rest.
        max_bytes = min(max_bytes, self._MAX_READ_BYTES)
        with file_path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        truncated = len(raw) > max_bytes
        payload = raw[:max_bytes]
        return payload.decode("utf-8", errors="replace"), truncated

    _MAX_EDIT_BYTES = 10 * 1024 * 1024

    def replace_text(self, path: str, old_text: str, new_text: str, replace_all: bool = False) -> tuple[str, int]:
        """Replace exact UTF-8 bytes without normalizing the rest of the document."""
        if not old_text:
            raise FilesBridgeError("INVALID_INPUT", "old_text must not be empty.", "Pass the exact text to replace.")

        def transform(raw: bytes) -> tuple[bytes, int]:
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise FilesBridgeError("READ_FAILED", "Only UTF-8 text files can be edited.") from exc
            old, new = old_text.encode(), new_text.encode()
            count = raw.count(old)
            if count == 0:
                raise FilesBridgeError("TEXT_NOT_FOUND", "old_text does not appear in the file.", "Read the file and copy the exact text.")
            if not replace_all and raw.find(old) != raw.rfind(old):
                raise FilesBridgeError("TEXT_NOT_UNIQUE", "old_text appears more than once.", "Add surrounding text or pass replace_all=true.")
            if len(raw) + count * (len(new) - len(old)) > self._MAX_EDIT_BYTES:
                raise FilesBridgeError("TOO_LARGE", "The edited file would exceed the 10 MiB limit.", "Make a smaller edit.")
            return raw.replace(old, new), count

        return self._rewrite(path, transform)

    def edit_xlsx(self, path: str, sheet: str, cells: Mapping[str, str | int | float | bool | None]) -> str:
        from apple_files_mcp import office_edit

        self._require_suffix(path, ".xlsx")
        edited, _ = self._rewrite(path, lambda raw: (office_edit.edit_xlsx(raw, sheet, cells), None))
        return edited

    def replace_docx_text(self, path: str, old_text: str, new_text: str, replace_all: bool = False) -> tuple[str, int]:
        from apple_files_mcp import office_edit

        self._require_suffix(path, ".docx")
        return self._rewrite(path, lambda raw: office_edit.replace_docx_text(raw, old_text, new_text, replace_all))

    @staticmethod
    def _require_suffix(path: str, suffix: str) -> None:
        if Path(path).suffix.lower() != suffix:
            raise FilesBridgeError("INVALID_INPUT", f"Path must be a {suffix} file: {path}")

    def _rewrite(self, path: str, transform: Callable[[bytes], tuple[bytes, T]]) -> tuple[str, T]:
        """Atomically replace a file with transform(contents); nothing is written if transform raises."""
        target = self._ensure_allowed(path, follow_leaf=False, refuse_hidden=True)
        if not stat.S_ISREG(target.lstat().st_mode):
            raise FilesBridgeError("NOT_A_FILE", f"Path is not a regular file: {target}", "Choose a file without a symbolic link.")
        self._ensure_not_root(target)

        # Require write access to the original even when its directory allows renames.
        with open(target, "r+b", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise FilesBridgeError("NOT_A_FILE", "Choose a regular file.")
            if info.st_nlink != 1:
                raise FilesBridgeError("MULTIPLE_LINKS", "Replacing this file would leave other hard links pointing to the old contents.")
            raw = source.read(self._MAX_EDIT_BYTES + 1)
            if len(raw) > self._MAX_EDIT_BYTES:
                raise FilesBridgeError("TOO_LARGE", "The file exceeds the 10 MiB limit.", "Edit a smaller file.")
            updated, result = transform(raw)
            if updated == raw:
                return str(target), result

            with tempfile.TemporaryDirectory(dir=target.parent, prefix=".apple-files-") as directory:
                temporary = Path(directory) / "replacement"
                with temporary.open("xb") as staged:
                    staged.write(updated)
                    staged.flush()
                    self._copy_edit_metadata(source.fileno(), staged.fileno(), info)
                current = target.lstat()
                if not os.path.samestat(info, current) or info.st_ctime_ns != current.st_ctime_ns or info.st_mtime_ns != current.st_mtime_ns:
                    raise FilesBridgeError("FILE_CHANGED", "The file changed during the edit.", "Read it again before retrying.")
                os.replace(temporary, target)
        return str(target), result

    @staticmethod
    def _copy_edit_metadata(source: int, destination: int, info: os.stat_result) -> None:
        staged = os.fstat(destination)
        if (staged.st_uid, staged.st_gid) != (info.st_uid, info.st_gid):
            os.fchown(destination, info.st_uid, info.st_gid)
        os.fchmod(destination, info.st_mode & 0o777)
        if sys.platform == "darwin":
            # Preserve Finder tags, other extended attributes and the access list.
            copy = ctypes.CDLL(None, use_errno=True).fcopyfile
            copy.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            copy.restype = ctypes.c_int
            copy_acl, copy_xattr = 1 << 0, 1 << 2  # <copyfile.h>
            if copy(source, destination, None, copy_acl | copy_xattr) != 0:
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error))

    def recent_files(self, limit: int = 25) -> tuple[list[FileEntry], list[SkippedRoot]]:
        if limit <= 0:
            return [], []
        newest_by_path: dict[str, int] = {}
        skipped_roots: list[SkippedRoot] = []
        for root in self.allowed_roots:
            try:
                candidates = self._recent_files_for_root(root)
            except FilesBridgeError as exc:
                if exc.error_code in {"COMMAND_TIMEOUT", "COMMAND_FAILED"}:
                    reason = "timeout" if exc.error_code == "COMMAND_TIMEOUT" else "error"
                    skipped_roots.append(SkippedRoot(path=str(root), reason=reason))
                    continue
                raise
            for modified_ts, path_text in candidates:
                newest_by_path[path_text] = max(modified_ts, newest_by_path.get(path_text, modified_ts))
        entries: list[FileEntry] = []
        newest = heapq.nlargest(limit, ((modified_ts, path) for path, modified_ts in newest_by_path.items()))
        for _, path_text in newest:
            try:
                entries.append(self._entry(self._ensure_allowed(path_text)))
            except (FilesBridgeError, OSError):
                continue
        return entries, skipped_roots

    def _recent_files_for_root(self, root: Path) -> list[tuple[int, str]]:
        scanner = Path(__file__).with_name("_recent_files_scan.py")
        try:
            completed = subprocess.run(
                [sys.executable, "-I", "-S", str(scanner), str(root)],
                capture_output=True,
                text=True,
                check=True,
                timeout=8,
            )
        except FileNotFoundError as exc:
            raise FilesBridgeError("COMMAND_NOT_FOUND", "Missing Python executable.", "Check the server installation.") from exc
        except OSError as exc:
            raise FilesBridgeError("COMMAND_FAILED", f"Could not start the recent file scan: {exc}", "Retry the request.") from exc
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.strip() or exc.stdout.strip()
            raise FilesBridgeError("COMMAND_FAILED", stderr or f"Recent file scan failed for {root}.", "Retry the request.") from exc
        except subprocess.TimeoutExpired as exc:
            raise FilesBridgeError("COMMAND_TIMEOUT", f"Recent file scan timed out for {root}.", "Retry the request with fewer allowed roots.") from exc
        return [(modified_ts, path) for modified_ts, path in json.loads(completed.stdout)]

    def open_path(self, path: str) -> str:
        target = self._ensure_allowed(path)
        if load_settings().safety_mode != "full_access":
            suffix = target.suffix.lower()
            try:
                mode = target.stat().st_mode
            except OSError as exc:
                raise FilesBridgeError("COMMAND_FAILED", f"Could not inspect path before opening: {path}", "Check the path and retry.") from exc
            if (
                suffix in _LAUNCHABLE_SUFFIXES["bundles"]
                or (not stat.S_ISDIR(mode) and suffix in _LAUNCHABLE_SUFFIXES["files"])
                or (stat.S_ISREG(mode) and mode & 0o111 and suffix in _LAUNCHABLE_SUFFIXES["executable_scripts"])
            ):
                raise FilesBridgeError(
                    "OPEN_REQUIRES_FULL_ACCESS",
                    f"Opening {path} requires full access because this kind of file runs when opened.",
                    "Use files_reveal_in_finder to show it. " + safety_block_suggestion(SAFETY_ENV_VAR, "full_access"),
                )
        self._run("open", str(target))
        return str(target)

    def reveal_in_finder(self, path: str) -> str:
        target = self._ensure_allowed(path)
        self._run("open", "-R", str(target))
        return str(target)

    def get_tags(self, path: str) -> tuple[str, list[str], bool]:
        target = self._ensure_allowed(path)
        tags = self._read_tag_attribute(target)
        return str(target), tags, self._is_icloud_path(target)

    def set_tags(self, path: str, tags: list[str]) -> tuple[str, list[str], bool]:
        target = self._ensure_allowed(path)
        self._write_tag_attribute(target, tags)
        current_tags = self._read_tag_attribute(target)
        return str(target), current_tags, self._is_icloud_path(target)

    def add_tags(self, path: str, tags: list[str]) -> tuple[str, list[str], bool]:
        target = self._ensure_allowed(path)
        current = self._read_tag_attribute(target)
        merged = [*current]
        for tag in tags:
            cleaned = tag.strip()
            if cleaned and cleaned not in merged:
                merged.append(cleaned)
        self._write_tag_attribute(target, merged)
        return str(target), self._read_tag_attribute(target), self._is_icloud_path(target)

    def remove_tags(self, path: str, tags: list[str]) -> tuple[str, list[str], bool]:
        target = self._ensure_allowed(path)
        remove_set = {tag.strip() for tag in tags if tag.strip()}
        current = [tag for tag in self._read_tag_attribute(target) if tag not in remove_set]
        self._write_tag_attribute(target, current)
        return str(target), self._read_tag_attribute(target), self._is_icloud_path(target)

    def list_recent_locations(self, limit: int = 15) -> list[FileEntry]:
        files, _ = self.recent_files(limit=max(limit * 4, limit))
        latest_by_parent: dict[str, FileEntry] = {}
        for item in files:
            if item.parent not in latest_by_parent:
                try:
                    latest_by_parent[item.parent] = self._entry(self._ensure_allowed(item.parent))
                except (FilesBridgeError, OSError):
                    continue
            if len(latest_by_parent) >= limit:
                break
        locations = list(latest_by_parent.values())
        locations.sort(key=lambda item: item.modified_at or "", reverse=True)
        return locations[:limit]

    def icloud_status(self) -> dict[str, object]:
        icloud_root = self._icloud_root()
        allowed_roots = []
        for root in self.allowed_roots:
            allowed_roots.append(
                {
                    "path": str(root),
                    "is_icloud": self._is_icloud_path(root),
                    "location_kind": self._location_kind(root),
                }
            )
        return {
            "available": icloud_root is not None,
            "root_path": str(icloud_root) if icloud_root is not None else None,
            "allowed_root_present": any(item["is_icloud"] for item in allowed_roots),
            "allowed_roots": allowed_roots,
        }

    def create_folder(self, path: str) -> str:
        folder = self._ensure_allowed(path, allow_missing="parents")
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except FileExistsError as exc:
            raise FilesBridgeError("PATH_ALREADY_EXISTS", f"A file already exists at {folder}.", "Choose a different folder path.") from exc
        except NotADirectoryError as exc:
            raise FilesBridgeError("NOT_A_DIRECTORY", f"A parent of {folder} is not a folder.", "Choose a different folder path.") from exc
        return str(folder)

    @staticmethod
    def _validate_path(path: str) -> None:
        if "\0" in path:
            raise FilesBridgeError("INVALID_INPUT", "Paths cannot contain embedded NUL characters.")

    def _rename_without_replace(self, source: Path, destination: Path) -> None:
        try:
            rename_without_replacement(source, destination)
        except ValueError as error:
            raise FilesBridgeError("INVALID_INPUT", str(error)) from error
        except OSError as error:
            if error.errno == errno.EEXIST:
                raise FilesBridgeError("PATH_ALREADY_EXISTS", f"Destination already exists: {destination}", "Choose a new destination path.") from error
            if error.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}:
                raise FilesBridgeError("UNSUPPORTED_OPERATION", "This filesystem cannot safely move files without replacing a destination.") from error
            raise FilesBridgeError("MOVE_FAILED", f"Could not move path: {error.strerror}", "Check the source and destination paths.") from error

    def _ensure_not_root(self, path: Path) -> None:
        # A root passes _ensure_allowed because it is relative to itself, so
        # without this check a move or delete could relocate or remove a whole
        # allowed root, or a folder that holds one when roots are nested.
        # Paths are also compared as entries on disk: on a case-insensitive
        # volume outer/INNER is the root outer/Inner but doesn't match it as text.
        for root in self.allowed_roots:
            if root.is_relative_to(path) or any(_same_entry(path, folder) for folder in (root, *root.parents)):
                raise FilesBridgeError(
                    "PATH_NOT_ALLOWED",
                    f"Allowed roots and folders that contain them cannot be moved or deleted: {path}",
                    "Move or delete items inside the root instead.",
                )

    def move_path(self, source: str, destination: str) -> tuple[str, str]:
        self._validate_path(source)
        self._validate_path(destination)
        source_path = self._ensure_allowed(source, follow_leaf=False)
        self._ensure_not_root(source_path)
        destination_path = self._ensure_allowed(destination, allow_missing="leaf", follow_leaf=False, refuse_hidden=True)
        self._rename_without_replace(source_path, destination_path)
        return str(source_path), str(destination_path)

    def _payload(self, text: str | None, content_base64: str | None) -> bytes:
        # An empty string on the unused parameter means unset; text="" alone is an empty payload.
        if content_base64 == "" and text is not None:
            content_base64 = None
        elif text == "" and content_base64 is not None:
            text = None
        if (text is None) == (content_base64 is None):
            raise FilesBridgeError("INVALID_INPUT", "Pass exactly one of text or content_base64.", "Use text for UTF-8 content, content_base64 for binary content.")
        if content_base64 is not None:
            try:
                payload = base64.b64decode(content_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise FilesBridgeError("INVALID_INPUT", "content_base64 is not valid base64.", "Send standard base64 without line breaks.") from exc
        else:
            payload = (text or "").encode("utf-8")
        if len(payload) > self._MAX_WRITE_BYTES:
            raise FilesBridgeError("TOO_LARGE", f"Content is {len(payload)} bytes; the limit is {self._MAX_WRITE_BYTES}.", "Create the file in smaller parts or copy it instead.")
        return payload

    def read_chunk(self, path: str, offset: int = 0, length: int = 100_000) -> tuple[bytes, int, bool]:
        """Read length bytes from offset; returns the bytes, the next offset and whether the end was reached."""
        file_path = self._ensure_allowed(path)
        if not stat.S_ISREG(file_path.stat().st_mode):
            raise FilesBridgeError("NOT_A_FILE", f"Path is not a regular file: {file_path}", "Choose a file path.")
        if offset < 0:
            raise FilesBridgeError("INVALID_INPUT", "offset must not be negative.", "Start at 0 or at the previous next_offset.")
        length = max(1, min(length, self._MAX_READ_BYTES))
        with file_path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read(length)
            eof = not handle.read(1)
        return data, offset + len(data), eof

    def append_file(self, path: str, text: str | None = None, content_base64: str | None = None) -> str:
        payload = self._payload(text, content_base64)
        target = self._ensure_allowed(path, refuse_hidden=True)
        if not stat.S_ISREG(target.stat().st_mode):
            raise FilesBridgeError("NOT_A_FILE", f"Path is not a regular file: {target}", "Choose a file path.")
        # No O_CREAT: appending never creates a file, files_create_file does.
        fd = os.open(target, os.O_WRONLY | os.O_APPEND)
        with os.fdopen(fd, "ab") as handle:
            handle.write(payload)
        return str(target)

    def create_file(self, path: str, text: str | None = None, content_base64: str | None = None) -> str:
        payload = self._payload(text, content_base64)
        destination = self._ensure_allowed(path, allow_missing="leaf", follow_leaf=False, refuse_hidden=True)
        # Exclusive create: an existing file or folder is never overwritten.
        try:
            with destination.open("xb") as handle:
                handle.write(payload)
        except FileExistsError as exc:
            raise FilesBridgeError(
                "DESTINATION_EXISTS",
                f"Destination already exists: {destination}",
                "Choose a path that does not exist yet.",
            ) from exc
        except OSError:
            # Only reachable after the exclusive create succeeded, so the partial file is ours.
            destination.unlink(missing_ok=True)
            raise
        return str(destination)

    @staticmethod
    def _clear_execute_bits(path: Path) -> None:
        os.chmod(path, stat.S_IMODE(path.stat().st_mode) & ~0o111)

    @classmethod
    def _copy_file_without_execute(cls, source: str, destination: str) -> str:
        shutil.copy2(source, destination)
        cls._clear_execute_bits(Path(destination))
        return destination

    def copy_path(self, source: str, destination: str) -> tuple[str, str]:
        source_path = self._ensure_allowed(source)
        destination_path = self._ensure_allowed(destination, allow_missing="leaf", follow_leaf=False, refuse_hidden=True)
        if source_path.is_dir():
            return self._copy_folder(source_path, destination_path)
        if not source_path.is_file():
            raise FilesBridgeError("NOT_A_FILE", f"Not a regular file or folder: {source_path}", "Choose a file or a folder path.")
        # Exclusive create: an existing destination is never overwritten.
        created = False
        try:
            with source_path.open("rb") as reader, destination_path.open("xb") as writer:
                created = True
                shutil.copyfileobj(reader, writer)
            shutil.copystat(source_path, destination_path)
            # Execute bits are not carried over: a copy never becomes runnable by itself.
            self._clear_execute_bits(destination_path)
        except OSError as exc:
            if not created and isinstance(exc, FileExistsError):
                raise FilesBridgeError(
                    "DESTINATION_EXISTS",
                    f"Destination already exists: {destination_path}",
                    "Choose a destination path that does not exist yet.",
                ) from exc
            # The exclusive create succeeded, so a partial destination is ours to remove.
            if created:
                destination_path.unlink(missing_ok=True)
            raise FilesBridgeError(
                "COPY_FAILED",
                f"Copy failed: {exc.strerror or exc}",
                "The partial destination was removed; retry the copy.",
            ) from exc
        return str(source_path), str(destination_path)

    def _copy_folder(self, source_path: Path, destination_path: Path) -> tuple[str, str]:
        if os.path.lexists(destination_path):
            raise FilesBridgeError(
                "DESTINATION_EXISTS",
                f"Destination already exists: {destination_path}",
                "Choose a destination path that does not exist yet.",
            )
        if destination_path.is_relative_to(source_path):
            raise FilesBridgeError(
                "DESTINATION_INSIDE_SOURCE",
                f"Cannot copy a folder into itself: {source_path} -> {destination_path}",
                "Choose a destination outside the source folder.",
            )
        # Atomic create: if it succeeds, the folder and everything under it is ours to clean up.
        try:
            destination_path.mkdir()
        except FileExistsError as exc:
            raise FilesBridgeError(
                "DESTINATION_EXISTS",
                f"Destination already exists: {destination_path}",
                "Choose a destination path that does not exist yet.",
            ) from exc
        try:
            # Links inside the tree are copied as links, never followed, so nothing outside the roots is read.
            shutil.copytree(
                source_path,
                destination_path,
                symlinks=True,
                dirs_exist_ok=True,
                copy_function=self._copy_file_without_execute,
            )
        except OSError as exc:  # shutil.Error is an OSError subclass
            shutil.rmtree(destination_path, ignore_errors=True)
            detail = str(exc)[:300] if isinstance(exc, shutil.Error) else (exc.strerror or str(exc))
            raise FilesBridgeError(
                "COPY_FAILED",
                f"Copy failed: {detail}",
                "The partial destination was removed; retry the copy.",
            ) from exc
        return str(source_path), str(destination_path)

    def delete_path(self, path: str, recursive: bool = False) -> str:
        target = self._ensure_allowed(path, follow_leaf=False)
        self._ensure_not_root(target)
        if target.is_dir() and not target.is_symlink():
            if any(target.iterdir()):
                if not recursive:
                    raise FilesBridgeError(
                        "DIRECTORY_NOT_EMPTY",
                        f"Directory is not empty: {target}",
                        "Move or delete the contents first, or pass recursive=true to delete the folder and everything in it.",
                    )
                # Links inside the tree are removed as links, never followed.
                shutil.rmtree(target)
            else:
                target.rmdir()
        else:
            target.unlink()
        return str(target)


def _same_entry(first: Path, second: Path) -> bool:
    try:
        return os.path.samestat(first.lstat(), second.lstat())
    except OSError:
        return False


def build_bridge() -> FilesBridge:
    return FilesBridge(load_settings().allowed_roots)
