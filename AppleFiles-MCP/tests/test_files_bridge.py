import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from apple_files_mcp import _recent_files_scan, tools
from apple_files_mcp.files_bridge import FilesBridge, FilesBridgeError


def test_recent_files_preserves_names_and_order_in_the_allowed_tree(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = (tmp_path / "allowed").resolve()
    root.mkdir()
    ordinary = root / 'project "café" notes.txt'
    padded = root / ' "draft" '
    multiline_folder = root / "draft\n2026\tApril"
    multiline_folder.mkdir()
    multiline = multiline_folder / "meeting\nnotes\tfinal.txt"
    hidden_folder = root / ".cache"
    hidden_folder.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    for path, modified in (
        (ordinary, 1_700_000_001.25),
        (padded, 1_700_000_001.75),
        (multiline, 1_700_000_002),
        (root / ".hidden.txt", 1_700_000_003),
        (hidden_folder / "visible.txt", 1_700_000_004),
        (outside / "private.txt", 1_700_000_005),
    ):
        path.write_text("test")
        os.utime(path, (modified, modified))
    (root / "dir-link").symlink_to(outside, target_is_directory=True)
    (root / "file-link").symlink_to(outside / "private.txt")

    bridge = FilesBridge((root, multiline_folder))
    monkeypatch.setattr(tools, "_bridge", lambda: bridge)
    result = tools.files_recent_files(limit=3)
    assert result.entries == [bridge.file_info(str(path)) for path in (multiline, ordinary, padded)]
    assert result.skipped_roots == []


@pytest.mark.parametrize("reason", ["timeout", "error"])
def test_recent_files_reports_skipped_roots(monkeypatch, tmp_path, reason) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tmp_path = tmp_path.resolve()
    failed_root = tmp_path / "Downloads"
    failed_root.mkdir()
    docs_root = tmp_path / "Documents"
    docs_root.mkdir()
    file_path = docs_root / "a.txt"
    file_path.write_text("hello")

    bridge = FilesBridge((failed_root, docs_root))

    def fake_run(command, capture_output, text, check, timeout):
        assert timeout == 8
        if command[-1] == str(failed_root):
            if reason == "timeout":
                raise subprocess.TimeoutExpired(command, timeout)
            raise subprocess.CalledProcessError(1, command, output="", stderr="Permission denied")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps([(1712530000, str(file_path))]))

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(tools, "_bridge", lambda: bridge)

    result = tools.files_recent_files(limit=5)
    assert result.count == 1
    assert result.entries[0].path == str(file_path)
    assert result.model_dump()["skipped_roots"] == [{"path": str(failed_root), "reason": reason}]


def test_move_path_refuses_existing_destination(tmp_path) -> None:
    source = tmp_path / "a.txt"
    destination = tmp_path / "b.txt"
    source.write_text("new")
    destination.write_text("keep")
    bridge = FilesBridge((tmp_path,))

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.move_path(str(source), str(destination))

    assert excinfo.value.error_code == "PATH_ALREADY_EXISTS"
    assert destination.read_text() == "keep"
    assert source.exists()


def test_copy_path_copies_binary_and_keeps_source(tmp_path) -> None:
    source = tmp_path / "invoice.doc"
    payload = bytes(range(256)) * 64  # every byte value, as in an OLE .doc
    source.write_bytes(payload)
    destination = tmp_path / "copy" / "invoice.doc"
    destination.parent.mkdir()
    bridge = FilesBridge((tmp_path,))

    original, copied = bridge.copy_path(str(source), str(destination))

    assert (original, copied) == (str(source.resolve()), str(destination.resolve()))
    assert destination.read_bytes() == payload
    assert source.read_bytes() == payload
    assert destination.stat().st_mtime == source.stat().st_mtime


def test_copy_path_refuses_existing_destination_folder_and_outside_root(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    source = root / "a.txt"
    source.write_text("new")
    existing = root / "b.txt"
    existing.write_text("keep")
    bridge = FilesBridge((root,))

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.copy_path(str(source), str(existing))
    assert excinfo.value.error_code == "DESTINATION_EXISTS"
    assert existing.read_text() == "keep"

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.copy_path(str(root), str(root / "folder-copy"))
    assert excinfo.value.error_code == "DESTINATION_INSIDE_SOURCE"
    assert not (root / "folder-copy").exists()

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.copy_path(str(source), str(tmp_path / "outside.txt"))
    assert excinfo.value.error_code == "PATH_NOT_ALLOWED"
    assert not (tmp_path / "outside.txt").exists()


def test_copy_path_copies_a_folder_tree_and_keeps_source(tmp_path) -> None:
    root = tmp_path / "root"
    source = root / "src"
    (source / "nested").mkdir(parents=True)
    payload = bytes(range(256)) * 8
    (source / "a.doc").write_bytes(payload)
    (source / "nested" / "b.txt").write_text("deep")
    (source / "empty").mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    (source / "link").symlink_to(outside)
    bridge = FilesBridge((root,))

    original, copied = bridge.copy_path(str(source), str(root / "dst"))

    destination = root / "dst"
    assert (original, copied) == (str(source.resolve()), str(destination.resolve()))
    assert (destination / "a.doc").read_bytes() == payload
    assert (destination / "nested" / "b.txt").read_text() == "deep"
    assert (destination / "empty").is_dir()
    # The link is copied as a link: the file it points at, outside the roots, is not read.
    assert (destination / "link").is_symlink()
    assert (source / "a.doc").read_bytes() == payload

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.copy_path(str(source), str(destination))
    assert excinfo.value.error_code == "DESTINATION_EXISTS"


def test_create_file_writes_text_and_binary_and_never_overwrites(tmp_path) -> None:
    bridge = FilesBridge((tmp_path,))
    text_path = tmp_path / "note.md"
    binary_path = tmp_path / "blob.bin"
    payload = bytes(range(256))

    assert bridge.create_file(str(text_path), text="# Título\n") == str(text_path.resolve())
    assert bridge.create_file(str(binary_path), content_base64=base64.b64encode(payload).decode()) == str(binary_path.resolve())

    assert text_path.read_text(encoding="utf-8") == "# Título\n"
    assert binary_path.read_bytes() == payload
    # An empty string is content too: it makes an empty file.
    assert bridge.create_file(str(tmp_path / "empty.txt"), text="") == str((tmp_path / "empty.txt").resolve())
    assert (tmp_path / "empty.txt").read_bytes() == b""

    for existing in (text_path, tmp_path):
        with pytest.raises(FilesBridgeError) as excinfo:
            bridge.create_file(str(existing), text="new")
        assert excinfo.value.error_code == "DESTINATION_EXISTS"
    assert text_path.read_text(encoding="utf-8") == "# Título\n"


def test_a_file_is_written_in_chunks_and_read_back_in_chunks(tmp_path) -> None:
    bridge = FilesBridge((tmp_path,))
    target = tmp_path / "big.bin"
    payload = bytes(range(256)) * 10
    bridge.create_file(str(target), text="")

    for start in range(0, len(payload), 1000):
        bridge.append_file(str(target), content_base64=base64.b64encode(payload[start : start + 1000]).decode())
    assert target.read_bytes() == payload

    collected, offset, eof = b"", 0, False
    while not eof:
        data, offset, eof = bridge.read_chunk(str(target), offset=offset, length=700)
        collected += data
    assert collected == payload
    assert bridge.read_chunk(str(target), offset=len(payload)) == (b"", len(payload), True)


def test_append_file_never_creates_and_refuses_bad_input(tmp_path) -> None:
    bridge = FilesBridge((tmp_path,))
    (tmp_path / "a.txt").write_text("x")

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.append_file(str(tmp_path / "missing.txt"), text="y")
    assert excinfo.value.error_code == "PATH_NOT_FOUND"
    assert not (tmp_path / "missing.txt").exists()
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.append_file(str(tmp_path), text="y")
    assert excinfo.value.error_code == "NOT_A_FILE"
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.append_file(str(tmp_path / "a.txt"), text="y", content_base64="eQ==")
    assert excinfo.value.error_code == "INVALID_INPUT"
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.read_chunk(str(tmp_path / "a.txt"), offset=-1)
    assert excinfo.value.error_code == "INVALID_INPUT"
    assert (tmp_path / "a.txt").read_text() == "x"


def test_replace_text_edits_in_place_and_refuses_ambiguity(tmp_path) -> None:
    bridge = FilesBridge((tmp_path,))
    target = tmp_path / "a.txt"
    target.write_text("uno dos uno\n", encoding="utf-8")
    target.chmod(0o640)

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.replace_text(str(target), "uno", "tres")
    assert excinfo.value.error_code == "TEXT_NOT_UNIQUE"
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.replace_text(str(target), "cuatro", "x")
    assert excinfo.value.error_code == "TEXT_NOT_FOUND"
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.replace_text(str(target), "", "x")
    assert excinfo.value.error_code == "INVALID_INPUT"
    assert target.read_text(encoding="utf-8") == "uno dos uno\n"

    assert bridge.replace_text(str(target), "dos", "DOS") == (str(target.resolve()), 1)
    assert bridge.replace_text(str(target), "uno", "1", replace_all=True) == (str(target.resolve()), 2)
    assert target.read_text(encoding="utf-8") == "1 DOS 1\n"
    assert target.stat().st_mode & 0o777 == 0o640
    assert [item.name for item in tmp_path.iterdir()] == ["a.txt"]


def test_replace_text_refuses_folders_binary_and_outside_roots(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    bridge = FilesBridge((root,))
    (root / "b.bin").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "outside.txt").write_text("x")

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.replace_text(str(root), "x", "y")
    assert excinfo.value.error_code == "NOT_A_FILE"
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.replace_text(str(root / "b.bin"), "x", "y")
    assert excinfo.value.error_code == "READ_FAILED"
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.replace_text(str(tmp_path / "outside.txt"), "x", "y")
    assert excinfo.value.error_code == "PATH_NOT_ALLOWED"
    assert (tmp_path / "outside.txt").read_text() == "x"


def test_create_file_rejects_bad_input_and_locations(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    bridge = FilesBridge((root,))
    target = root / "a.txt"

    for kwargs in ({}, {"text": "x", "content_base64": "eA=="}, {"content_base64": "not base64!"}):
        with pytest.raises(FilesBridgeError) as excinfo:
            bridge.create_file(str(target), **kwargs)
        assert excinfo.value.error_code == "INVALID_INPUT"
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.create_file(str(root / "missing" / "a.txt"), text="x")
    assert excinfo.value.error_code == "PARENT_NOT_FOUND"
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.create_file(str(tmp_path / "outside.txt"), text="x")
    assert excinfo.value.error_code == "PATH_NOT_ALLOWED"
    monkeypatch.setattr(FilesBridge, "_MAX_WRITE_BYTES", 3)
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.create_file(str(target), text="four")
    assert excinfo.value.error_code == "TOO_LARGE"
    assert list(root.iterdir()) == []


def test_delete_path_recursive_deletes_a_tree_and_protects_roots(tmp_path) -> None:
    root = tmp_path / "root"
    folder = root / "old"
    (folder / "nested").mkdir(parents=True)
    (folder / "nested" / "a.txt").write_text("x")
    outside = tmp_path / "keep.txt"
    outside.write_text("keep")
    (folder / "link").symlink_to(outside)
    empty = root / "empty"
    empty.mkdir()
    bridge = FilesBridge((root,))

    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.delete_path(str(folder))
    assert excinfo.value.error_code == "DIRECTORY_NOT_EMPTY"
    assert (folder / "nested" / "a.txt").exists()

    assert bridge.delete_path(str(folder), recursive=True) == str(folder.resolve())
    assert not folder.exists()
    # The link was removed as a link; the file it pointed at is untouched.
    assert outside.read_text() == "keep"
    assert bridge.delete_path(str(empty)) == str(empty.resolve())

    for protected in (root, tmp_path):
        with pytest.raises(FilesBridgeError) as excinfo:
            bridge.delete_path(str(protected), recursive=True)
        assert excinfo.value.error_code in {"ROOT_PROTECTED", "PATH_NOT_ALLOWED"}
    assert root.exists()


def test_destinations_refuse_hidden_segments_below_the_root(tmp_path) -> None:
    root = tmp_path / "root"
    (root / ".hidden").mkdir(parents=True)
    source = root / "a.txt"
    source.write_text("x")
    folder = root / "folder"
    folder.mkdir()
    bridge = FilesBridge((root,))

    for call in (
        lambda: bridge.copy_path(str(source), str(root / ".copy")),
        lambda: bridge.copy_path(str(source), str(root / ".hidden" / "a.txt")),
        lambda: bridge.copy_path(str(folder), str(root / ".folder-copy")),
        lambda: bridge.move_path(str(source), str(root / ".moved")),
        lambda: bridge.create_file(str(root / ".env"), text="x"),
        lambda: bridge.create_file(str(root / ".hidden" / "b.txt"), text="x"),
    ):
        with pytest.raises(FilesBridgeError) as excinfo:
            call()
        assert excinfo.value.error_code == "PATH_NOT_ALLOWED"
    assert source.exists()
    assert sorted(path.name for path in root.iterdir()) == [".hidden", "a.txt", "folder"]
    assert list((root / ".hidden").iterdir()) == []


def test_hidden_segments_above_the_root_do_not_matter(tmp_path) -> None:
    root = tmp_path / ".config" / "root"
    root.mkdir(parents=True)
    bridge = FilesBridge((root,))

    assert bridge.create_file(str(root / "a.txt"), text="x") == str((root / "a.txt").resolve())


def test_copy_path_clears_execute_bits_but_keeps_other_modes_and_mtime(tmp_path) -> None:
    source = tmp_path / "tool.sh"
    source.write_text("echo hi")
    source.chmod(0o755)
    folder = tmp_path / "bundle"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "run").write_text("x")
    (folder / "sub" / "run").chmod(0o750)
    bridge = FilesBridge((tmp_path,))

    bridge.copy_path(str(source), str(tmp_path / "tool-copy.sh"))
    bridge.copy_path(str(folder), str(tmp_path / "bundle-copy"))

    copied = tmp_path / "tool-copy.sh"
    assert copied.stat().st_mode & 0o777 == 0o644
    assert copied.stat().st_mtime == source.stat().st_mtime
    assert (tmp_path / "bundle-copy" / "sub" / "run").stat().st_mode & 0o777 == 0o640
    assert (tmp_path / "bundle-copy" / "sub").stat().st_mode & 0o100  # folders stay traversable
    assert source.stat().st_mode & 0o777 == 0o755


def test_copy_path_removes_a_partial_file_and_allows_a_retry(monkeypatch, tmp_path) -> None:
    source = tmp_path / "a.bin"
    source.write_bytes(b"payload")
    destination = tmp_path / "b.bin"
    bridge = FilesBridge((tmp_path,))

    def broken_copy(reader, writer):
        writer.write(b"pay")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("apple_files_mcp.files_bridge.shutil.copyfileobj", broken_copy)
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.copy_path(str(source), str(destination))
    assert excinfo.value.error_code == "COPY_FAILED"
    assert not destination.exists()

    monkeypatch.undo()
    bridge.copy_path(str(source), str(destination))
    assert destination.read_bytes() == b"payload"


def test_copy_path_removes_a_partial_folder_and_never_removes_a_foreign_one(monkeypatch, tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.txt").write_text("a")
    (source / "b.txt").write_text("b")
    destination = tmp_path / "dst"
    bridge = FilesBridge((tmp_path,))
    real_copy2 = shutil.copy2
    calls = []

    def flaky_copy2(src, dst, **kwargs):
        calls.append(src)
        if len(calls) == 2:
            raise OSError(5, "Input/output error")
        return real_copy2(src, dst, **kwargs)

    monkeypatch.setattr("apple_files_mcp.files_bridge.shutil.copy2", flaky_copy2)
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.copy_path(str(source), str(destination))
    assert excinfo.value.error_code == "COPY_FAILED"
    assert not destination.exists()

    monkeypatch.undo()
    bridge.copy_path(str(source), str(destination))
    assert (destination / "b.txt").read_text() == "b"

    # A destination that already exists is refused and left alone.
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.copy_path(str(source), str(destination))
    assert excinfo.value.error_code == "DESTINATION_EXISTS"
    assert (destination / "a.txt").exists()


def test_move_path_protects_allowed_roots_and_their_ancestors(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("x")
    bridge = FilesBridge((root, tmp_path))

    # The root itself, and a folder above it that another root makes reachable.
    for source in (root, tmp_path):
        with pytest.raises(FilesBridgeError) as excinfo:
            bridge.move_path(str(source), str(tmp_path / "elsewhere"))
        assert excinfo.value.error_code == "PATH_NOT_ALLOWED"
    assert root.exists()

    # Ordinary files and folders inside a root still move.
    bridge.move_path(str(root / "a.txt"), str(root / "b.txt"))
    assert (root / "b.txt").exists()


def test_create_file_treats_an_empty_unused_parameter_as_unset(tmp_path) -> None:
    bridge = FilesBridge((tmp_path,))

    bridge.create_file(str(tmp_path / "a.txt"), text="hi", content_base64="")
    bridge.create_file(str(tmp_path / "b.bin"), text="", content_base64=base64.b64encode(b"\x00\x01").decode())
    bridge.create_file(str(tmp_path / "c.txt"), text="", content_base64="")
    bridge.create_file(str(tmp_path / "d.txt"), content_base64="")

    assert (tmp_path / "a.txt").read_text() == "hi"
    assert (tmp_path / "b.bin").read_bytes() == b"\x00\x01"
    assert (tmp_path / "c.txt").read_bytes() == b""
    assert (tmp_path / "d.txt").read_bytes() == b""
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.create_file(str(tmp_path / "e.txt"), text="x", content_base64="eA==")
    assert excinfo.value.error_code == "INVALID_INPUT"


def test_recent_files_ignores_injected_paths_outside_roots(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.keychain-db"
    outside.write_text("secret")
    # A name holding newline + tab + an outside path, as in the old line-parsing attack.
    tricky = root / "x\n0\t" / str(outside).lstrip("/")
    tricky.parent.mkdir(parents=True)
    tricky.write_text("bait")
    bridge = FilesBridge((root,))

    entries, _ = bridge.recent_files(limit=10)
    paths = [entry.path for entry in entries]

    assert paths == [str(tricky)]


def test_read_text_file_bounds_read_and_rejects_non_regular(tmp_path) -> None:
    text_file = tmp_path / "a.txt"
    text_file.write_text("abcdef")
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    bridge = FilesBridge((tmp_path,))

    assert bridge.read_text_file(str(text_file), max_bytes=1) == ("a", True)
    for invalid in (-1, 10**12):
        with pytest.raises(FilesBridgeError):
            bridge.read_text_file(str(text_file), max_bytes=invalid)
    with pytest.raises(FilesBridgeError) as excinfo:
        bridge.read_text_file(str(fifo))
    assert excinfo.value.error_code == "NOT_A_FILE"


@pytest.mark.parametrize("problem", ["unreadable-directory", "vanished-file"])
def test_recent_scan_skips_unreadable_entries(monkeypatch, tmp_path, problem) -> None:
    visible = tmp_path / "visible.txt"
    visible.touch()
    stat = os.stat

    def fake_stat(path, **kwargs):
        if path == "vanished.txt":
            raise FileNotFoundError(path)
        return stat(path, **kwargs)

    def fake_fwalk(root, *, onerror=None, follow_symlinks):
        assert not follow_symlinks
        if problem == "unreadable-directory" and onerror is not None:
            onerror(PermissionError("unreadable folder"))
        names = ["vanished.txt", visible.name] if problem == "vanished-file" else [visible.name]
        fd = os.open(root, os.O_RDONLY)
        try:
            yield root, [], names, fd
        finally:
            os.close(fd)

    monkeypatch.setattr(os, "fwalk", fake_fwalk)
    monkeypatch.setattr(os, "stat", fake_stat)
    assert [Path(path) for _, path in _recent_files_scan._scan(tmp_path)] == [visible]


@pytest.mark.parametrize("limit", [0, -1])
def test_search_files_returns_nothing_for_a_non_positive_limit(monkeypatch, tmp_path, limit) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = (tmp_path / "allowed").resolve()
    root.mkdir()
    (root / "report.txt").write_text("test")

    assert FilesBridge((root,)).search_files("report", limit=limit) == []


def test_replace_text_edits_in_place_and_refuses_ambiguity(tmp_path) -> None:
    bridge = FilesBridge((tmp_path,))
    target = tmp_path / "a.txt"
    target.write_text("uno dos uno\n", encoding="utf-8")
    target.chmod(0o640)

    for old_text, code in (("uno", "TEXT_NOT_UNIQUE"), ("cuatro", "TEXT_NOT_FOUND"), ("", "INVALID_INPUT")):
        with pytest.raises(FilesBridgeError) as excinfo:
            bridge.replace_text(str(target), old_text, "x")
        assert excinfo.value.error_code == code
    assert target.read_text(encoding="utf-8") == "uno dos uno\n"

    assert bridge.replace_text(str(target), "dos", "DOS") == (str(target.resolve()), 1)
    assert bridge.replace_text(str(target), "uno", "1", replace_all=True) == (str(target.resolve()), 2)
    assert target.read_text(encoding="utf-8") == "1 DOS 1\n"
    assert target.stat().st_mode & 0o777 == 0o640
    assert [item.name for item in tmp_path.iterdir()] == ["a.txt"]


def test_replace_text_refuses_folders_binary_and_outside_roots(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    bridge = FilesBridge((root,))
    (root / "b.bin").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "outside.txt").write_text("x")

    for path, code in ((root, "NOT_A_FILE"), (root / "b.bin", "READ_FAILED"), (tmp_path / "outside.txt", "PATH_NOT_ALLOWED")):
        with pytest.raises(FilesBridgeError) as excinfo:
            bridge.replace_text(str(path), "x", "y")
        assert excinfo.value.error_code == code
    assert (tmp_path / "outside.txt").read_text() == "x"


def test_replace_text_preserves_unmatched_bytes_and_requires_an_exact_match(tmp_path) -> None:
    target = tmp_path / "mixed.txt"
    data = "\ufefffirst\r\ncafé\r\nlast\rplain\n".encode()
    target.write_bytes(data)
    bridge = FilesBridge((tmp_path,))

    with pytest.raises(FilesBridgeError, match="TEXT_NOT_FOUND"):
        bridge.replace_text(str(target), "first\ncafé", "no")
    bridge.replace_text(str(target), "café", "tea")
    assert target.read_bytes() == data.replace("café".encode(), b"tea")


def test_replace_text_limits_input_and_result_in_bytes(tmp_path, monkeypatch) -> None:
    target = tmp_path / "tiny.txt"
    bridge = FilesBridge((tmp_path,))
    monkeypatch.setattr(bridge, "_MAX_EDIT_BYTES", 4)
    for original in (b"aaaaa", b"aaaa"):
        target.write_bytes(original)
        with pytest.raises(FilesBridgeError, match="TOO_LARGE"):
            bridge.replace_text(str(target), "a", "é", replace_all=True)
        assert target.read_bytes() == original
    assert bridge.replace_text(str(target), "aa", "é", replace_all=True)[1] == 2


def test_replace_text_does_not_split_links_or_change_link_targets(tmp_path) -> None:
    target = tmp_path / "data.txt"
    target.write_text("original")
    bridge = FilesBridge((tmp_path,))
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(FilesBridgeError, match="NOT_A_FILE"):
        bridge.replace_text(str(link), "original", "new")
    (tmp_path / "another-name").hardlink_to(target)
    with pytest.raises(FilesBridgeError, match="MULTIPLE_LINKS"):
        bridge.replace_text(str(target), "original", "new")
    assert target.read_text() == "original"


def test_replace_text_stops_if_another_writer_saved_the_file(tmp_path, monkeypatch) -> None:
    target = tmp_path / "data.txt"
    target.write_text("original")
    bridge = FilesBridge((tmp_path,))
    copy_metadata = bridge._copy_edit_metadata

    def save_other_edit(*args):
        copy_metadata(*args)
        other = tmp_path / "other.txt"
        other.write_text("newer")
        other.replace(target)

    monkeypatch.setattr(bridge, "_copy_edit_metadata", save_other_edit)
    with pytest.raises(FilesBridgeError, match="FILE_CHANGED"):
        bridge.replace_text(str(target), "original", "mine")
    assert target.read_text() == "newer"
    assert list(tmp_path.iterdir()) == [target]


def test_replace_text_failed_rename_keeps_original_and_removes_only_its_own_tempfile(tmp_path, monkeypatch) -> None:
    target = tmp_path / "data.txt"
    target.write_text("original")
    other = tmp_path / f".{target.name}.{os.getpid()}.tmp"
    other.write_text("unrelated")

    def fail(*args):
        raise OSError("could not rename")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="could not rename"):
        FilesBridge((tmp_path,)).replace_text(str(target), "original", "new")
    assert target.read_text() == "original"
    assert other.read_text() == "unrelated"
    assert set(tmp_path.iterdir()) == {target, other}


@pytest.mark.skipif(sys.platform != "darwin", reason="Finder metadata requires macOS")
def test_replace_text_keeps_finder_tags(tmp_path) -> None:
    import plistlib

    target = tmp_path / "report.txt"
    target.write_text("before")
    tags = plistlib.dumps(["Work\n4"], fmt=plistlib.FMT_BINARY)
    name = "com.apple.metadata:_kMDItemUserTags"
    subprocess.run(["/usr/bin/xattr", "-wx", name, tags.hex(), str(target)], check=True)
    FilesBridge((tmp_path,)).replace_text(str(target), "before", "after")
    actual = subprocess.check_output(["/usr/bin/xattr", "-px", name, str(target)], text=True)
    assert bytes.fromhex(actual) == tags
