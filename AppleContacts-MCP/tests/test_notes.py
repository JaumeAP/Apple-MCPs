from pathlib import Path

import pytest

from apple_contacts_mcp.contacts_bridge import UPDATE_FIELDS_SCRIPT, WRITE_NOTE_SCRIPT, AppleContactsBridge, ContactsBridgeError
from apple_contacts_mcp.models import ContactMethod


def _bridge(monkeypatch: pytest.MonkeyPatch, note_calls: list[tuple[str, ...]], fail: bool = False) -> tuple[AppleContactsBridge, list[tuple[str, ...]]]:
    bridge = AppleContactsBridge(helper_source=Path("unused.swift"))
    helper_calls: list[tuple[str, ...]] = []

    def helper(name: str, *args: str, timeout: float | None = None) -> dict[str, object]:
        helper_calls.append((name, *args))
        contact = {"contact_id": "id-1", "name": "A", "first_name": "A", "last_name": "", "note": ""}
        return {"found": True, "updated": True, "contact_id": "id-1", "name": "A", "contact": contact}

    def note(script: str, *args: str) -> str:
        if fail:
            raise ContactsBridgeError("CONTACT_NOTE_UNAVAILABLE", "denied")
        note_calls.append((script, *args))
        return "stored"

    monkeypatch.setattr(bridge, "_run_script", helper)
    monkeypatch.setattr(bridge, "_run_note_script", note)
    return bridge, helper_calls


def test_note_goes_through_applescript_not_the_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    bridge, helper_calls = _bridge(monkeypatch, calls)

    assert bridge.update_contact("id-1", note="hello").note == "stored"
    assert calls[0] == (WRITE_NOTE_SCRIPT, "id-1", "hello")
    assert helper_calls[0][-1] == ""


def test_save_blocked_by_a_note_falls_back_to_contacts_app(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    bridge, _ = _bridge(monkeypatch, calls)
    helper = bridge._run_script

    def blocked(name: str, *args: str, timeout: float | None = None) -> dict[str, object]:
        if name.startswith("update"):
            raise ContactsBridgeError("X", "Contacts refused the change (Cocoa error 134092.)")
        return helper(name, *args)

    monkeypatch.setattr(bridge, "_run_script", blocked)
    bridge.update_contact("id-1", organization="Org", phones=[ContactMethod(label="mobile", value="1")])

    assert calls[0] == (UPDATE_FIELDS_SCRIPT, "id-1", "", "", "Org", "1", "mobile", "1", "-1")


def test_note_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge, _ = _bridge(monkeypatch, [], fail=True)

    assert bridge.get_contact("id-1").note_error == "denied"
    assert bridge.create_contact(first_name="A", note="x").note_error == "denied"
    with pytest.raises(ContactsBridgeError, match="note was not"):
        bridge.update_contact("id-1", note="x")
