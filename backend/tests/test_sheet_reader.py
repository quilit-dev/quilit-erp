"""Reading an uploaded spreadsheet for the phone app.

The phone sends the file; the server hands back the rows exactly as the web
wizard reads them in the browser, and nothing is written.
"""
import io
import zipfile

import pytest

import sheet_reader


def _xlsx(rows, title="Clients"):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title
    for r in rows:
        ws.append(r)
    ws2 = wb.create_sheet("Notes")
    ws2.append(["not", "this", "sheet"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_an_excel_file_reads_as_text_rows():
    data = _xlsx([["ID", "Name", "Address", "Phone"],
                  [9, "Client Iota", "Batroun", None],
                  [None, None, None, None],
                  [12.0, "عميل", None, "+961 71 123 456"]])
    headers, rows = sheet_reader.read("clients.xlsx", data)
    assert headers == ["ID", "Name", "Address", "Phone"]
    assert rows == [["9", "Client Iota", "Batroun", ""], ["12", "عميل", "", "+961 71 123 456"]], \
        "blank rows dropped, whole numbers as typed, gaps kept in their columns"


def test_a_csv_reads_the_same_way_including_quoted_commas():
    data = "﻿ID,Name,Address\r\n9,Client Iota,\"Hamra, Beirut\"\r\n".encode("utf-8")
    assert sheet_reader.read("c.csv", data) == (["ID", "Name", "Address"], [["9", "Client Iota", "Hamra, Beirut"]])


@pytest.mark.parametrize("name,data,msg", [
    ("c.xlsx", b"", "empty"),
    ("c.xls", b"\xd0\xcf\x11\xe0junk", ".xlsx or .csv"),
    ("c.pdf", b"%PDF-1.4", "Excel"),
    ("c.xlsx", b"PK\x03\x04broken", "not a valid"),
    ("c.csv", b"ID,Name\r\n", "No data rows"),
])
def test_files_it_cannot_read_are_refused_with_a_reason(name, data, msg):
    with pytest.raises(sheet_reader.SheetError, match=msg):
        sheet_reader.read(name, data)


def test_a_zip_bomb_is_refused(monkeypatch):
    monkeypatch.setattr(sheet_reader, "MAX_PART", 1000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", "<a>" + "x" * 5000 + "</a>")
    with pytest.raises(sheet_reader.SheetError, match="too large"):
        sheet_reader.read("c.xlsx", buf.getvalue())


def test_the_endpoint_parses_and_writes_nothing(make_client):
    c = make_client("superadmin")
    before = len(c.get("/api/clients/").json())
    data = _xlsx([["ID", "Name", "Address"], [1, "Somebody", "Tyre"]])
    r = c.post("/api/imports/clients/parse", files={"file": ("c.xlsx", data)})
    assert r.status_code == 200, r.text
    assert r.json() == {"headers": ["ID", "Name", "Address"], "rows": [["1", "Somebody", "Tyre"]]}
    assert len(c.get("/api/clients/").json()) == before
    bad = c.post("/api/imports/clients/parse", files={"file": ("c.pdf", b"%PDF")})
    assert bad.status_code == 400


def test_the_endpoint_needs_import_rights(make_client):
    r = make_client("Auditor").post("/api/imports/clients/parse",
                                    files={"file": ("c.csv", b"ID,Name\r\n1,X\r\n")})
    assert r.status_code == 403
