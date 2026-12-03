from __future__ import annotations

from typing import Any

from .client import MCPToolCaller, call_tool_json


async def files_append_file(
    client: MCPToolCaller,
    path: str,
    text: str | None = None,
    content_base64: str | None = None
) -> Any:
    """Append To File

    Append text or content_base64 (exactly one) to the end of an existing file inside the allowed roots. Create the file empty with files_create_file (text=""), then call this once per chunk to write a large file in parts. Never creates a file, and no segment below the allowed root may start with a dot.

    Example:
        await files_append_file(client, path='/path/to/item', text='example_text')
    """
    arguments = {
        "path": path,
        "text": text,
        "content_base64": content_base64,
    }
    payload = {key: value for key, value in arguments.items() if value is not None}
    return await call_tool_json(client, "files_append_file", payload)
