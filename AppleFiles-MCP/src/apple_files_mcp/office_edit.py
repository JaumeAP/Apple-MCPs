"""In-place edits of xlsx and docx packages with zipfile and minidom.

Every function takes the package bytes and returns new bytes, or raises before
returning anything, so the caller only ever writes a complete result. Parts that
are not edited keep their content; edited parts are re-serialized by minidom.
"""

from __future__ import annotations

import io
import math
import posixpath
import re
import zipfile
import zlib
from collections.abc import Mapping
from xml.dom import Node, minidom
from xml.parsers.expat import ExpatError

from apple_files_mcp.files_bridge import FilesBridgeError

CellValue = str | int | float | bool | None

_MAX_UNPACKED_BYTES = 200 * 1024 * 1024
_INVALID_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_CELL_REF = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")
_DOCX_TEXT_PART = re.compile(r"word/(document|header[0-9]*|footer[0-9]*)\.xml")
# Inline content that renders as something between two w:t, so a match cannot cross it.
_DOCX_BREAKS = {
    "tab", "ptab", "br", "cr", "noBreakHyphen", "sym", "drawing", "pict", "object",
    "fldChar", "footnoteReference", "endnoteReference", "AlternateContent", "p",
}


def _invalid_input(message: str) -> FilesBridgeError:
    return FilesBridgeError("INVALID_INPUT", message)


def _invalid_file(message: str) -> FilesBridgeError:
    return FilesBridgeError("INVALID_FILE", message, "Check that the file opens in its app and is not password protected.")


def _read_parts(raw: bytes) -> tuple[list[tuple[zipfile.ZipInfo, bytes]], bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as package:
            infos = package.infolist()
            if sum(info.file_size for info in infos) > _MAX_UNPACKED_BYTES:
                raise FilesBridgeError("TOO_LARGE", "The file unpacks to more than 200 MiB.")
            if len({info.filename for info in infos}) != len(infos):
                raise _invalid_file("The package contains two parts with the same name.")
            return [(info, package.read(info)) for info in infos], package.comment
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
        raise _invalid_file(f"Not a readable Office package: {exc}") from exc


def _write_parts(parts: list[tuple[zipfile.ZipInfo, bytes]], comment: bytes, changed: Mapping[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as package:
        package.comment = comment
        for info, data in parts:
            package.writestr(info, changed.get(info.filename, data))
    return output.getvalue()


def _parse(data: bytes | None, name: str) -> minidom.Document:
    if data is None:
        raise _invalid_file(f"The package has no {name}.")
    # Office never writes a DTD, and refusing one rules out entity expansion.
    if b"<!DOCTYPE" in data or b"\0" in data:
        raise _invalid_file(f"{name} has a DOCTYPE or is not UTF-8.")
    try:
        return minidom.parseString(data)
    except (ExpatError, ValueError) as exc:
        raise _invalid_file(f"{name} is not valid XML: {exc}") from exc


def _serialize(document: minidom.Document) -> bytes:
    return document.toxml(encoding="UTF-8", standalone=document.standalone)


def _children(parent: minidom.Element, local_name: str) -> list[minidom.Element]:
    return [node for node in parent.childNodes if node.nodeType == Node.ELEMENT_NODE and node.localName == local_name]


def _new(like: minidom.Element, local_name: str) -> minidom.Element:
    qualified = f"{like.prefix}:{local_name}" if like.prefix else local_name
    return like.ownerDocument.createElementNS(like.namespaceURI, qualified)


def _column_number(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


def _position(reference: str) -> tuple[int, int]:
    match = _CELL_REF.fullmatch(reference.upper()) if reference.isascii() else None
    if match:
        row, column = int(match[2]), _column_number(match[1])
        if row <= 1_048_576 and column <= 16_384:
            return row, column
    raise _invalid_input(f"Not a single A1 cell reference: {reference!r}")


def _validate_value(reference: str, value: CellValue) -> None:
    if isinstance(value, str):
        if _INVALID_XML_CHARS.search(value):
            raise _invalid_input(f"{reference}: the value contains a character that XML cannot store.")
        if len(value) > 32_767:
            raise _invalid_input(f"{reference}: an Excel cell holds at most 32767 characters.")
        if value == "=":
            raise _invalid_input(f"{reference}: the formula is empty.")
    elif isinstance(value, float) and not math.isfinite(value):
        raise _invalid_input(f"{reference}: NaN and infinity cannot be stored.")


def _sheet_part(parts: Mapping[str, bytes], workbook: minidom.Document, sheet: str) -> str:
    matches = [node for node in workbook.getElementsByTagNameNS("*", "sheet") if node.getAttribute("name") == sheet]
    if len(matches) != 1:
        names = [node.getAttribute("name") for node in workbook.getElementsByTagNameNS("*", "sheet")]
        raise FilesBridgeError("SHEET_NOT_FOUND", f"No sheet named {sheet!r}.", f"Sheets in this workbook: {names}")
    attributes = matches[0].attributes
    relation_id = next(
        (attributes.item(i).value for i in range(attributes.length) if attributes.item(i).localName == "id"), None
    )
    rels_name = "xl/_rels/workbook.xml.rels"
    for relation in _parse(parts.get(rels_name), rels_name).getElementsByTagNameNS("*", "Relationship"):
        if relation.getAttribute("Id") == relation_id:
            target = relation.getAttribute("Target")
            return posixpath.normpath(target.lstrip("/") if target.startswith("/") else f"xl/{target}")
    raise _invalid_file(f"The workbook does not say where sheet {sheet!r} is stored.")


def _refuse_formula(reference: str) -> FilesBridgeError:
    return FilesBridgeError("FORMULA_CELL", f"{reference} holds a formula. Nothing was changed.", "Edit the cells the formula reads instead.")


def _set_value(cell: minidom.Element, value: CellValue) -> None:
    for child in list(cell.childNodes):
        cell.removeChild(child)
    for attribute in ("t", "cm", "vm"):
        if cell.hasAttribute(attribute):
            cell.removeAttribute(attribute)
    document = cell.ownerDocument
    if value is None:
        return
    if isinstance(value, str) and value.startswith("="):
        holder, text = _new(cell, "f"), value[1:]
        cell.appendChild(holder)
    elif isinstance(value, str):
        cell.setAttribute("t", "inlineStr")
        inline = _new(cell, "is")
        holder, text = _new(cell, "t"), value
        holder.setAttribute("xml:space", "preserve")
        inline.appendChild(holder)
        cell.appendChild(inline)
    else:
        if isinstance(value, bool):
            cell.setAttribute("t", "b")
            text = "1" if value else "0"
        else:
            text = repr(value)
        holder = _new(cell, "v")
        cell.appendChild(holder)
    holder.appendChild(document.createTextNode(text))


def _find_or_insert_cell(sheet_data: minidom.Element, row_number: int, column: int, reference: str) -> minidom.Element:
    row = None
    following_row = None
    for candidate in _children(sheet_data, "row"):
        number = int(candidate.getAttribute("r"))
        if number == row_number:
            row = candidate
        elif number > row_number:
            following_row = candidate
        if number >= row_number:
            break
    if row is None:
        row = _new(sheet_data, "row")
        row.setAttribute("r", str(row_number))
        sheet_data.insertBefore(row, following_row)
    following_cell = None
    for candidate in _children(row, "c"):
        number = _position(candidate.getAttribute("r"))[1]
        if number == column:
            return candidate
        if number > column:
            following_cell = candidate
            break
    # spans is an optional hint that a new cell could make false.
    if row.hasAttribute("spans"):
        row.removeAttribute("spans")
    cell = _new(sheet_data, "c")
    cell.setAttribute("r", reference)
    row.insertBefore(cell, following_cell)
    return cell


def _letters(column: int) -> str:
    letters = ""
    while column:
        column, remainder = divmod(column - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def _request_full_calculation(workbook: minidom.Document) -> None:
    root = workbook.documentElement
    found = _children(root, "calcPr")
    if found:
        calc = found[0]
    else:
        calc = _new(root, "calcPr")
        previous = [node for name in ("sheets", "functionGroups", "externalReferences", "definedNames") for node in _children(root, name)]
        last = max(previous, key=root.childNodes.index)
        root.insertBefore(calc, last.nextSibling)
    calc.setAttribute("fullCalcOnLoad", "1")


def edit_xlsx(raw: bytes, sheet: str, cells: Mapping[str, CellValue]) -> bytes:
    if not cells:
        raise _invalid_input("cells must name at least one cell.")
    edits: dict[tuple[int, int], CellValue] = {}
    for reference, value in cells.items():
        position = _position(reference)
        if position in edits:
            raise _invalid_input(f"{reference} is listed twice.")
        _validate_value(reference, value)
        edits[position] = value

    entries, comment = _read_parts(raw)
    parts = {info.filename: data for info, data in entries}
    workbook = _parse(parts.get("xl/workbook.xml"), "xl/workbook.xml")
    part_name = _sheet_part(parts, workbook, sheet)
    worksheet = _parse(parts.get(part_name), part_name)
    found = _children(worksheet.documentElement, "sheetData")
    if len(found) != 1:
        raise _invalid_file(f"{part_name} is not a worksheet.")
    sheet_data = found[0]
    rows = _children(sheet_data, "row")
    existing = [cell for row in rows for cell in _children(row, "c")]
    if any(not node.getAttribute("r") for node in [*rows, *existing]):
        raise _invalid_file(f"{part_name} has rows or cells without a reference, which this tool does not edit.")

    for formula in worksheet.getElementsByTagNameNS("*", "f"):
        # Cells filled by an array formula or a data table carry no f of their own.
        if formula.getAttribute("t") in {"array", "dataTable"} and formula.getAttribute("ref"):
            first, _, last = formula.getAttribute("ref").partition(":")
            (top, left), (bottom, right) = _position(first), _position(last or first)
            for row_number, column in edits:
                if top <= row_number <= bottom and left <= column <= right:
                    raise _refuse_formula(f"{_letters(column)}{row_number}")

    for (row_number, column), value in sorted(edits.items()):
        reference = f"{_letters(column)}{row_number}"
        cell = _find_or_insert_cell(sheet_data, row_number, column, reference)
        if _children(cell, "f"):
            raise _refuse_formula(reference)
        _set_value(cell, value)

    for dimension in _children(worksheet.documentElement, "dimension"):
        first, _, last = dimension.getAttribute("ref").partition(":")
        corners = [_position(first), _position(last or first), *edits]
        top, bottom = min(r for r, _ in corners), max(r for r, _ in corners)
        left, right = min(c for _, c in corners), max(c for _, c in corners)
        dimension.setAttribute("ref", f"{_letters(left)}{top}:{_letters(right)}{bottom}")

    changed = {part_name: _serialize(worksheet)}
    if any(isinstance(value, str) and value.startswith("=") for value in edits.values()):
        _request_full_calculation(workbook)
        changed["xl/workbook.xml"] = _serialize(workbook)
    return _write_parts(entries, comment, changed)


def _text_segments(document: minidom.Document) -> list[tuple[list[minidom.Element], str]]:
    """Runs of w:t that read as continuous text, each with the mc branch it sits in."""
    segments: list[tuple[list[minidom.Element], str]] = []

    def walk(node: minidom.Node, current: list[minidom.Element], branch: str) -> list[minidom.Element]:
        for child in node.childNodes:
            if child.nodeType != Node.ELEMENT_NODE:
                continue
            name = child.localName
            if name == "t":
                if not current:
                    segments.append((current, branch))
                current.append(child)
            elif name in _DOCX_BREAKS:
                inner = branch if name != "AlternateContent" else ""
                walk(child, [], inner)
                current = []
            elif name in {"Choice", "Fallback"}:
                walk(child, [], "Fallback" if branch == "Fallback" else name)
                current = []
            else:
                current = walk(child, current, branch)
        return current

    walk(document, [], "")
    return segments


def _content(node: minidom.Element) -> str:
    return "".join(child.data for child in node.childNodes if child.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE))


def _set_content(node: minidom.Element, text: str) -> None:
    for child in list(node.childNodes):
        node.removeChild(child)
    if text:
        node.appendChild(node.ownerDocument.createTextNode(text))
    node.setAttribute("xml:space", "preserve")


def _replace_in_segment(nodes: list[minidom.Element], old: str, new: str) -> None:
    texts = [_content(node) for node in nodes]
    starts = [0]
    for text in texts:
        starts.append(starts[-1] + len(text))
    matches = [match.start() for match in re.finditer(re.escape(old), "".join(texts))]
    # Right to left, so the offsets of the matches still to do stay valid.
    for begin in reversed(matches):
        end = begin + len(old)
        first = next(i for i in range(len(nodes)) if starts[i] <= begin < starts[i + 1])
        last = next(i for i in range(len(nodes)) if starts[i] < end <= starts[i + 1])
        prefix = _content(nodes[first])[: begin - starts[first]]
        suffix = _content(nodes[last])[end - starts[last] :]
        # The replacement takes the formatting of the run where the match starts.
        if first == last:
            _set_content(nodes[first], prefix + new + suffix)
            continue
        _set_content(nodes[first], prefix + new)
        for node in nodes[first + 1 : last]:
            _set_content(node, "")
        _set_content(nodes[last], suffix)


def replace_docx_text(raw: bytes, old_text: str, new_text: str, replace_all: bool) -> tuple[bytes, int]:
    if not old_text:
        raise _invalid_input("old_text must not be empty.")
    if _INVALID_XML_CHARS.search(new_text) or any(character in new_text for character in "\t\r\n"):
        raise _invalid_input("new_text cannot contain tabs, line breaks or control characters.")

    entries, comment = _read_parts(raw)
    parts = {info.filename: data for info, data in entries}
    names = [name for name in parts if _DOCX_TEXT_PART.fullmatch(name)]
    if "word/document.xml" not in names:
        raise _invalid_file("The package has no word/document.xml.")
    documents = {name: _parse(parts[name], name) for name in names}

    hits = []
    for name, document in documents.items():
        for nodes, branch in _text_segments(document):
            found = "".join(_content(node) for node in nodes).count(old_text)
            if found:
                hits.append((name, nodes, branch, found))
    # Word stores a text box twice (mc:Choice and mc:Fallback); the copy is not a second match.
    count = sum(found for _, _, branch, found in hits if branch != "Fallback")
    if count == 0:
        raise FilesBridgeError("TEXT_NOT_FOUND", "old_text does not appear in the document, headers or footers.", "Copy the exact text. A match cannot cross paragraphs, tabs or line breaks.")
    if count > 1 and not replace_all:
        raise FilesBridgeError("TEXT_NOT_UNIQUE", f"old_text appears {count} times.", "Add surrounding text or pass replace_all=true.")
    in_text_box = any(branch == "Choice" for _, _, branch, _ in hits)
    changed: dict[str, bytes] = {}
    touched = set()
    for name, nodes, branch, _ in hits:
        if branch == "Fallback" and not (replace_all or in_text_box):
            continue
        _replace_in_segment(nodes, old_text, new_text)
        touched.add(name)
    for name in touched:
        changed[name] = _serialize(documents[name])
    return _write_parts(entries, comment, changed), count
