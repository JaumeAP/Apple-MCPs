from __future__ import annotations

from typing import Any

from .client import MCPToolCaller, call_tool_json


async def files_read_chunk(
    client: MCPToolCaller,
    path: str,
    offset: int | None = None,
    length: int | None = None
) -> Any:
    """Read File Chunk

    Read length bytes of any file inside the allowed roots, starting at offset, as base64. Repeat with next_offset until eof is true to read a large file without loading it whole.

    Example:
        await files_read_chunk(client, path='/path/to/item', offset=1)
    """
    arguments = {
        "path": path,
        "offset": offset,
        "length": length,
    }
    payload = {key: value for key, value in arguments.items() if value is not None}
    return await call_tool_json(client, "files_read_chunk", payload)
