from __future__ import annotations

from typing import Any

from .client import MCPToolCaller, call_tool_json


async def files_edit_xlsx(
    client: MCPToolCaller,
    path: str,
    sheet: str,
    cells: dict[str, Any]
) -> Any:
    """Edit Excel Cells

    Set cells of one sheet in an existing .xlsx file inside the allowed roots. cells maps A1 references to a string, a number, a boolean, null (clears the value) or a formula string starting with '='. Cell styles are kept and missing rows and cells are created. A cell that already holds a formula is never overwritten. The edit is atomic: if any cell is refused, the file is not changed. Close the workbook in Excel first. Formulas that read the edited cells keep their cached result until the spreadsheet app recalculates.

    Example:
        await files_edit_xlsx(client, path='/path/to/item', sheet='example_sheet', cells={})
    """
    arguments = {
        "path": path,
        "sheet": sheet,
        "cells": cells,
    }
    payload = {key: value for key, value in arguments.items() if value is not None}
    return await call_tool_json(client, "files_edit_xlsx", payload)
