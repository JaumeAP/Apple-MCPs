import json
import subprocess
from pathlib import Path

import pytest

from apple_reminders_mcp import reminders_bridge
from apple_reminders_mcp.reminders_bridge import RemindersBridge, RemindersBridgeError


def test_run_helper_maps_timeout(monkeypatch) -> None:
    bridge = RemindersBridge(Path("/tmp/source.swift"), Path("/tmp/helper"))
    monkeypatch.setattr(bridge, "_ensure_helper", lambda: None)

    def fake_run(command, *, timeout):
        assert timeout == bridge._HELPER_TIMEOUT_SECONDS
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(reminders_bridge, "run_helper", fake_run)

    with pytest.raises(RemindersBridgeError) as excinfo:
        bridge.list_lists()
    assert excinfo.value.error_code == "HELPER_TIMEOUT"


def test_mutation_timeout_does_not_suggest_a_blind_retry(monkeypatch) -> None:
    bridge = RemindersBridge(Path("/tmp/source.swift"), Path("/tmp/helper"))
    monkeypatch.setattr(bridge, "_ensure_helper", lambda: None)

    def fake_run(command, *, timeout):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(reminders_bridge, "run_helper", fake_run)

    with pytest.raises(RemindersBridgeError) as excinfo:
        bridge.delete_reminder("x-apple-reminder://r")
    assert excinfo.value.error_code == "HELPER_TIMEOUT"
    assert "write outcome is unknown" in excinfo.value.message
    assert "before retrying" in excinfo.value.suggestion


def test_update_reminder_sends_empty_notes_to_clear_them(monkeypatch) -> None:
    # The helper reads "" as "clear": the only way to remove notes, since None means no change.
    bridge = RemindersBridge(Path("/tmp/source.swift"), Path("/tmp/helper"))
    requests: list[tuple[str, ...]] = []

    def fake_run_helper(command: str, *args: str) -> dict[str, object]:
        requests.append((command, *args))
        return {}

    monkeypatch.setattr(bridge, "_run_helper", fake_run_helper)
    monkeypatch.setattr(reminders_bridge.ReminderDetail, "model_validate", staticmethod(lambda payload: payload))

    bridge.update_reminder("x-apple-reminder://r", title="New", notes="")
    bridge.update_reminder("x-apple-reminder://r", title="New")

    assert requests == [
        ("update-reminder", "x-apple-reminder://r", '{"title": "New", "notes": ""}'),
        ("update-reminder", "x-apple-reminder://r", '{"title": "New"}'),
    ]


@pytest.mark.parametrize("blank", ["   ", "​", " ​‌‍﻿\n"])
def test_blank_notes_are_sent_as_the_empty_string(monkeypatch, blank) -> None:
    bridge = RemindersBridge(Path("/tmp/source.swift"), Path("/tmp/helper"))
    requests: list[tuple[str, ...]] = []

    def fake_run_helper(command: str, *args: str) -> dict[str, object]:
        requests.append((command, *args))
        return {}

    monkeypatch.setattr(bridge, "_run_helper", fake_run_helper)
    monkeypatch.setattr(reminders_bridge.ReminderDetail, "model_validate", staticmethod(lambda payload: payload))

    bridge.update_reminder("x-apple-reminder://r", notes=blank)
    bridge.update_reminder("x-apple-reminder://r", notes=" real ​")

    assert requests == [
        ("update-reminder", "x-apple-reminder://r", '{"notes": ""}'),
        ("update-reminder", "x-apple-reminder://r", json.dumps({"notes": " real ​"})),
    ]


def test_delete_reminder_list_refuses_mixed_event_calendars() -> None:
    # The Swift helper cannot run under pytest; pin the guard in its source.
    source = (Path(reminders_bridge.__file__).parent / "apple_pim_bridge.swift").read_text()

    assert "guard entityTypes.contains(.reminder), !entityTypes.contains(.event) else {" in source
    assert "try validateReminderListDeletion(" in source


@pytest.mark.parametrize("deleted", [True, False])
def test_delete_list_maps_swift_object_id(monkeypatch, deleted) -> None:
    bridge = RemindersBridge(Path("/tmp/source.swift"), Path("/tmp/helper"))

    def fake_run_helper(command: str, *args: str) -> dict[str, object]:
        assert command == "delete-reminder-list"
        assert args == ("list-qa",)
        return {"deleted": deleted, "object_id": "list-qa"}

    monkeypatch.setattr(bridge, "_run_helper", fake_run_helper)
    result = bridge.delete_list("list-qa")
    assert result.ok is True
    assert result.list_id == "list-qa"
    assert result.deleted is deleted


def test_list_lists_normalizes_payload(monkeypatch) -> None:
    bridge = RemindersBridge(Path("/tmp/source.swift"), Path("/tmp/helper"))

    def fake_run_helper(command: str, *args: str) -> dict[str, object]:
        assert command == "list-reminder-lists"
        return {
            "items": [
                {
                    "list_id": "list-1",
                    "title": "Chores",
                    "source_title": "iCloud",
                    "allows_content_modifications": True,
                    "color_hex": "#D9A69F",
                }
            ]
        }

    monkeypatch.setattr(bridge, "_run_helper", fake_run_helper)
    lists = bridge.list_lists()

    assert len(lists) == 1
    assert lists[0].title == "Chores"


def test_create_reminder_rejects_subtask_parent(monkeypatch) -> None:
    bridge = RemindersBridge(Path("/tmp/source.swift"), Path("/tmp/helper"))

    try:
        bridge.create_reminder(title="Child", list_id="list-1", parent_reminder_id="x-apple-reminder://parent")
    except RemindersBridgeError as exc:
        assert exc.error_code == "SUBTASKS_UNSUPPORTED"
    else:
        raise AssertionError("Expected RemindersBridgeError")



def test_execution_uses_the_path_returned_by_ensure(monkeypatch, tmp_path):
    bridge = RemindersBridge(tmp_path / "source.swift", tmp_path / "helper")
    selected = tmp_path / "chosen-version"

    def ensure():
        bridge.helper_binary = tmp_path / "other-version"
        return selected

    def run_helper(command, *, timeout):
        assert command[0] == str(selected)
        return subprocess.CompletedProcess(command, 0, '{"ok":true}', "")

    monkeypatch.setattr(bridge, "_ensure_helper", ensure)
    monkeypatch.setattr(reminders_bridge, "run_helper", run_helper)
    assert bridge._run_helper("test") == {"ok": True}


@pytest.mark.parametrize("write", [False, True])
def test_reminders_helper_reports_timeout(monkeypatch, tmp_path, write):
    bridge = RemindersBridge(tmp_path / "source.swift", tmp_path)
    monkeypatch.setattr(bridge, "_ensure_helper", lambda: tmp_path / "helper")

    def run_helper(command, *, timeout):
        assert timeout > 60
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(reminders_bridge, "run_helper", run_helper)
    with pytest.raises(RemindersBridgeError) as failure:
        if write:
            bridge.set_completed("reminder-id", True)
        else:
            bridge.list_lists()

    assert failure.value.error_code == "HELPER_TIMEOUT"
    assert ("outcome is unknown" in failure.value.message) is write
    if write:
        assert "List or fetch" in failure.value.suggestion
        assert "before retrying" in failure.value.suggestion
