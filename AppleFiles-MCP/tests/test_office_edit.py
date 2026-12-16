"""In-place xlsx and docx edits, on synthetic packages built here."""

import asyncio
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from apple_files_mcp import tools
from apple_files_mcp.files_bridge import FilesBridge, FilesBridgeError

S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


def _package(path: Path, parts: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
        for name, content in parts.items():
            package.writestr(name, content)
    return path


def _parts(path: Path) -> dict[str, str]:
    with zipfile.ZipFile(path) as package:
        return {name: package.read(name).decode() for name in package.namelist()}


def _xlsx(path: Path, rows: str, calc_pr: str = '<calcPr calcId="1"/>') -> Path:
    return _package(path, {
        "xl/workbook.xml": f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets>'
        f'<sheet name="Facturas" sheetId="1" r:id="rId7"/></sheets>{calc_pr}</workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId7" Type="t" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{S}"><dimension ref="A1:C3"/><sheetData>{rows}</sheetData></worksheet>',
        "xl/styles.xml": f'<styleSheet xmlns="{S}"/>',
        "custom/untouched.bin": "  keep <me> exactly  ",
    })


ROWS = (
    '<row r="1"><c r="A1" s="4" t="s"><v>0</v></c><c r="C1" s="2"><v>7</v></c></row>'
    '<row r="3"><c r="B3" s="9"><f>SUM(C1:C2)</f><v>7</v></c></row>'
)


@pytest.fixture
def bridge(tmp_path) -> FilesBridge:
    return FilesBridge((tmp_path,))


def _sheet(path: Path) -> str:
    return _parts(path)["xl/worksheets/sheet1.xml"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("A & B", '<c r="A1" s="4" t="inlineStr"><is><t xml:space="preserve">A &amp; B</t></is></c>'),
        (12.5, '<c r="A1" s="4"><v>12.5</v></c>'),
        (3, '<c r="A1" s="4"><v>3</v></c>'),
        (True, '<c r="A1" s="4" t="b"><v>1</v></c>'),
        (False, '<c r="A1" s="4" t="b"><v>0</v></c>'),
        (None, '<c r="A1" s="4"/>'),
        ("=C1*2", '<c r="A1" s="4"><f>C1*2</f></c>'),
    ],
)
def test_xlsx_writes_each_value_kind_and_keeps_the_style(bridge, tmp_path, value, expected) -> None:
    target = _xlsx(tmp_path / "book.xlsx", ROWS)
    assert bridge.edit_xlsx(str(target), "Facturas", {"A1": value}) == str(target.resolve())
    assert expected in _sheet(target)


def test_xlsx_leaves_every_other_part_alone(bridge, tmp_path) -> None:
    target = _xlsx(tmp_path / "book.xlsx", ROWS)
    before = _parts(target)
    bridge.edit_xlsx(str(target), "Facturas", {"C1": 8})
    after = _parts(target)
    assert list(after) == list(before)
    changed = {name for name in before if before[name] != after[name]}
    assert changed == {"xl/worksheets/sheet1.xml"}


def test_xlsx_inserts_missing_rows_and_cells_in_order(bridge, tmp_path) -> None:
    target = _xlsx(tmp_path / "book.xlsx", ROWS)
    bridge.edit_xlsx(str(target), "Facturas", {"AA5": 4, "B1": 1, "a2": 2, "A3": 3, "D1": 5})
    sheet = _sheet(target)
    order = [sheet.index(f'r="{ref}"') for ref in
             ["1", "A1", "B1", "C1", "D1", "2", "A2", "3", "A3", "B3", "5", "AA5"]]
    assert order == sorted(order)
    assert '<dimension ref="A1:AA5"/>' in sheet


def test_xlsx_fills_an_empty_sheet_data(bridge, tmp_path) -> None:
    target = _xlsx(tmp_path / "book.xlsx", "")
    bridge.edit_xlsx(str(target), "Facturas", {"B2": 1})
    assert '<row r="2"><c r="B2"><v>1</v></c></row>' in _sheet(target)


def test_xlsx_keeps_a_namespace_prefix(bridge, tmp_path) -> None:
    target = _xlsx(tmp_path / "book.xlsx", "")
    parts = _parts(target)
    parts["xl/worksheets/sheet1.xml"] = f'<x:worksheet xmlns:x="{S}"><x:sheetData/></x:worksheet>'
    _package(target, parts)
    bridge.edit_xlsx(str(target), "Facturas", {"A1": "hi"})
    assert '<x:row r="1"><x:c r="A1" t="inlineStr"><x:is><x:t xml:space="preserve">hi</x:t>' in _sheet(target)


@pytest.mark.parametrize(
    "calc_pr", ['<calcPr calcId="1"/>', '<calcPr calcId="1" fullCalcOnLoad="0"/>', ""]
)
def test_xlsx_sets_full_calc_on_load_when_writing_a_formula(bridge, tmp_path, calc_pr) -> None:
    target = _xlsx(tmp_path / "book.xlsx", ROWS, calc_pr)
    bridge.edit_xlsx(str(target), "Facturas", {"A2": "=C1+1"})
    workbook = _parts(target)["xl/workbook.xml"]
    assert workbook.count("<calcPr") == 1
    assert 'fullCalcOnLoad="1"' in workbook
    assert workbook.index("</sheets>") < workbook.index("<calcPr")


@pytest.mark.parametrize(
    ("sheet", "cells", "code"),
    [
        ("Facturas", {"B3": 1}, "FORMULA_CELL"),
        ("Facturas", {"B3": None}, "FORMULA_CELL"),
        ("Facturas", {"B3": "=1+1"}, "FORMULA_CELL"),
        ("Facturas", {"A1": 1, "B3": 1}, "FORMULA_CELL"),
        ("Nope", {"A1": 1}, "SHEET_NOT_FOUND"),
        ("Facturas", {}, "INVALID_INPUT"),
        ("Facturas", {"A0": 1}, "INVALID_INPUT"),
        ("Facturas", {"XFE1": 1}, "INVALID_INPUT"),
        ("Facturas", {"A1048577": 1}, "INVALID_INPUT"),
        ("Facturas", {"A1:B2": 1}, "INVALID_INPUT"),
        ("Facturas", {"A1": 1, "a1": 2}, "INVALID_INPUT"),
        ("Facturas", {"A1": float("nan")}, "INVALID_INPUT"),
        ("Facturas", {"A1": "bad\x01char"}, "INVALID_INPUT"),
        ("Facturas", {"A1": "="}, "INVALID_INPUT"),
        ("Facturas", {"A1": "x" * 32768}, "INVALID_INPUT"),
    ],
)
def test_xlsx_refusals_leave_the_file_byte_identical(bridge, tmp_path, sheet, cells, code) -> None:
    target = _xlsx(tmp_path / "book.xlsx", ROWS)
    before = target.read_bytes()
    with pytest.raises(FilesBridgeError) as error:
        bridge.edit_xlsx(str(target), sheet, cells)
    assert error.value.error_code == code
    assert target.read_bytes() == before
    assert os.listdir(tmp_path) == ["book.xlsx"]


def test_xlsx_refuses_a_cell_inside_an_array_formula(bridge, tmp_path) -> None:
    target = _xlsx(tmp_path / "book.xlsx", '<row r="1"><c r="A1"><f t="array" ref="A1:A3">C1:C3</f></c></row>')
    with pytest.raises(FilesBridgeError) as error:
        bridge.edit_xlsx(str(target), "Facturas", {"A2": 1})
    assert error.value.error_code == "FORMULA_CELL"


def _docx(path: Path, body: str, **extra: str) -> Path:
    def part(root: str, inner: str) -> str:
        return f'<w:{root} xmlns:w="{W}" xmlns:mc="{MC}">{inner}</w:{root}>'

    parts = {"word/document.xml": part("document", f"<w:body>{body}</w:body>")}
    for name, inner in extra.items():
        parts[f"word/{name}.xml"] = part("hdr" if name.startswith("header") else "ftr", inner)
    parts["word/styles.xml"] = part("styles", _p("Factura 41"))
    return _package(path, parts)


def _p(*runs: str) -> str:
    return "<w:p>" + "".join(f"<w:r><w:t>{run}</w:t></w:r>" for run in runs) + "</w:p>"


def test_docx_replaces_text_split_across_runs(bridge, tmp_path) -> None:
    body = (
        '<w:p><w:r><w:t>No. Fac</w:t></w:r><w:proofErr w:type="spellStart"/>'
        "<w:r><w:rPr><w:b/></w:rPr><w:t>tura </w:t></w:r><w:r><w:t>41 paid</w:t></w:r></w:p>"
    )
    target = _docx(tmp_path / "a.docx", body)
    before = _parts(target)
    assert bridge.replace_docx_text(str(target), "Factura 41", "Factura 42") == (str(target.resolve()), 1)
    after = _parts(target)
    assert (
        '<w:t xml:space="preserve">No. Factura 42</w:t></w:r><w:proofErr w:type="spellStart"/>'
        '<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve"/></w:r><w:r><w:t xml:space="preserve"> paid</w:t>'
    ) in after["word/document.xml"]
    assert after["word/styles.xml"] == before["word/styles.xml"]


@pytest.mark.parametrize("part", ["header1", "footer2"])
def test_docx_replaces_in_headers_and_footers(bridge, tmp_path, part) -> None:
    target = _docx(tmp_path / "a.docx", _p("body"), **{part: _p("IBAN ES00")})
    bridge.replace_docx_text(str(target), "ES00", "ES11")
    assert "IBAN ES11" in _parts(target)[f"word/{part}.xml"]


def test_docx_replace_all_covers_every_part_and_repeated_matches(bridge, tmp_path) -> None:
    target = _docx(tmp_path / "a.docx", _p("ab a", "b ab"), header1=_p("ab"))
    assert bridge.replace_docx_text(str(target), "ab", "Z", replace_all=True)[1] == 4
    parts = _parts(target)
    assert "ab" not in parts["word/document.xml"] + parts["word/header1.xml"]


def test_docx_counts_a_text_box_once_and_updates_its_fallback(bridge, tmp_path) -> None:
    box = f"<w:txbxContent>{_p('Total 100')}</w:txbxContent>"
    body = (
        "<w:p><w:r><mc:AlternateContent><mc:Choice Requires=\"wps\">" + box
        + "</mc:Choice><mc:Fallback>" + box + "</mc:Fallback></mc:AlternateContent></w:r></w:p>"
    )
    target = _docx(tmp_path / "a.docx", body)
    assert bridge.replace_docx_text(str(target), "100", "200")[1] == 1
    assert _parts(target)["word/document.xml"].count("Total 200") == 2


@pytest.mark.parametrize(
    ("body", "extra", "old", "new", "code"),
    [
        (_p("uno uno"), {}, "uno", "dos", "TEXT_NOT_UNIQUE"),
        (_p("uno"), {"footer1": _p("uno")}, "uno", "dos", "TEXT_NOT_UNIQUE"),
        (_p("uno"), {}, "tres", "dos", "TEXT_NOT_FOUND"),
        (_p("un") + _p("o"), {}, "uno", "dos", "TEXT_NOT_FOUND"),
        ("<w:p><w:r><w:t>un</w:t><w:tab/><w:t>o</w:t></w:r></w:p>", {}, "uno", "dos", "TEXT_NOT_FOUND"),
        ("<w:p><w:r><w:t>un</w:t><w:br/><w:t>o</w:t></w:r></w:p>", {}, "uno", "dos", "TEXT_NOT_FOUND"),
        (_p("uno"), {}, "", "dos", "INVALID_INPUT"),
        (_p("uno"), {}, "uno", "two\nlines", "INVALID_INPUT"),
        (_p("uno"), {}, "uno", "bad\x01", "INVALID_INPUT"),
    ],
)
def test_docx_refusals_leave_the_file_byte_identical(bridge, tmp_path, body, extra, old, new, code) -> None:
    target = _docx(tmp_path / "a.docx", body, **extra)
    before = target.read_bytes()
    with pytest.raises(FilesBridgeError) as error:
        bridge.replace_docx_text(str(target), old, new)
    assert error.value.error_code == code
    assert target.read_bytes() == before
    assert os.listdir(tmp_path) == ["a.docx"]


def _edit(bridge: FilesBridge, path: Path):
    if path.suffix == ".docx":
        return bridge.replace_docx_text(str(path), "uno", "dos")
    return bridge.edit_xlsx(str(path), "Facturas", {"A1": 1})


@pytest.mark.parametrize("suffix", [".xlsx", ".docx"])
@pytest.mark.parametrize("content", [b"not a zip", b""])
def test_office_refuses_a_file_that_is_not_a_package(bridge, tmp_path, suffix, content) -> None:
    target = tmp_path / f"broken{suffix}"
    target.write_bytes(content)
    with pytest.raises(FilesBridgeError) as error:
        _edit(bridge, target)
    assert error.value.error_code == "INVALID_FILE"
    assert target.read_bytes() == content


@pytest.mark.parametrize("xml", ["<broken", '<!DOCTYPE d [<!ENTITY e "uno">]><d>&e;</d>'])
def test_office_refuses_malformed_xml_and_doctypes(bridge, tmp_path, xml) -> None:
    target = _package(tmp_path / "a.docx", {"word/document.xml": xml})
    before = target.read_bytes()
    with pytest.raises(FilesBridgeError) as error:
        _edit(bridge, target)
    assert error.value.error_code == "INVALID_FILE"
    assert target.read_bytes() == before


@pytest.mark.parametrize(
    ("name", "code"),
    [("../outside.docx", "PATH_NOT_ALLOWED"), (".hidden.docx", "PATH_NOT_ALLOWED"), ("wrong.txt", "INVALID_INPUT")],
)
def test_office_path_guards(tmp_path, name, code) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = _docx(root / name, _p("uno"))
    before = target.read_bytes()
    with pytest.raises(FilesBridgeError) as error:
        FilesBridge((root,)).replace_docx_text(str(target), "uno", "dos")
    assert error.value.error_code == code
    assert target.read_bytes() == before


def test_office_failed_rename_leaves_the_file_and_no_temporary(bridge, tmp_path, monkeypatch) -> None:
    target = _docx(tmp_path / "a.docx", _p("uno"))
    before = target.read_bytes()

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        _edit(bridge, target)
    assert target.read_bytes() == before
    assert os.listdir(tmp_path) == ["a.docx"]


def test_office_edit_keeps_permissions(bridge, tmp_path) -> None:
    target = _docx(tmp_path / "a.docx", _p("uno"))
    target.chmod(0o600)
    _edit(bridge, target)
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("mode", "allowed"), [("safe_readonly", False), ("safe_manage", True)])
def test_office_tools_need_safe_manage(monkeypatch, tmp_path, mode, allowed) -> None:
    monkeypatch.setenv("APPLE_FILES_MCP_SAFETY_MODE", mode)
    tools.load_settings.cache_clear()
    monkeypatch.setattr(tools, "_bridge", lambda: FilesBridge((tmp_path,)))

    async def _no_notify(_ctx) -> None:
        return None

    monkeypatch.setattr(tools, "notify_resources_changed", _no_notify)
    book = _xlsx(tmp_path / "book.xlsx", ROWS)
    letter = _docx(tmp_path / "a.docx", _p("uno"))
    responses = [
        asyncio.run(tools.files_edit_xlsx(str(book), "Facturas", {"A1": 1}, SimpleNamespace())),
        asyncio.run(tools.files_replace_docx_text(str(letter), "uno", "dos", SimpleNamespace())),
    ]
    if allowed:
        assert [response.action for response in responses] == ["replaced", "replaced"]
    else:
        assert [response.error.error_code for response in responses] == ["SAFETY_RESTRICTION"] * 2
