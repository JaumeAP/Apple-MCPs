from __future__ import annotations

from typing import Any

from .client import MCPToolCaller, call_tool_json


async def files_replace_docx_text(
    client: MCPToolCaller,
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool | None = None
) -> Any:
    """Replace Text In Word Document

    Replace old_text with new_text in an existing .docx file inside the allowed roots: document body, headers and footers. Text split across formatting runs matches; a match cannot cross paragraphs, tabs or line breaks. old_text must appear exactly once unless replace_all is true. The replacement takes the formatting of the start of the match. The edit is atomic. Close the document in Word first.

    Example:
        await files_replace_docx_text(client, path='/path/to/item', old_text='example_old_text', new_text='example_new_text')
    """
    arguments = {
        "path": path,
        "old_text": old_text,
        "new_text": new_text,
        "replace_all": replace_all,
    }
    payload = {key: value for key, value in arguments.items() if value is not None}
    return await call_tool_json(client, "files_replace_docx_text", payload)
