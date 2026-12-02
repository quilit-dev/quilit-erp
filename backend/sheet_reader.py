"""Read the first sheet of an uploaded .xlsx or .csv into rows of text.

The web app reads spreadsheets in the browser with SheetJS. The phone app does
not ship a spreadsheet library (it is a lot of weight for one screen), so it
sends the file here and gets back the same thing the browser would produce: a
header row and the data rows, every cell as text.

Standard library only. An .xlsx is a zip of XML parts, and reading cell values
out of it needs nothing more than `zipfile` and ElementTree, so the backend
takes on no new dependency.

An uploaded file is untrusted, so the reader is defensive about size: the
upload, each part inside the zip, and the number of rows are all capped. The
XML parser does not fetch external entities, and the expat bundled with
Python 3.12 refuses entity-expansion bombs.
"""
import csv
import io
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from typing import List, Tuple

MAX_UPLOAD = 5 * 1024 * 1024        # the file as sent
MAX_PART = 40 * 1024 * 1024         # any one XML part once unzipped
MAX_ROWS = 5001                     # a header row plus the import limit

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "rel": "http://schemas.openxmlformats.org/package/2006/relationships"}
_REF = re.compile(r"^([A-Z]+)")


class SheetError(ValueError):
    """A file this reader cannot or will not read; the message is for the user."""


def _col_index(ref: str) -> int:
    m = _REF.match(ref or "")
    if not m:
        return -1
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _part(z: zipfile.ZipFile, name: str) -> bytes:
    try:
        info = z.getinfo(name)
    except KeyError:
        return b""
    if info.file_size > MAX_PART:
        raise SheetError("The spreadsheet is too large to read.")
    return z.read(info)


def _number(v: str) -> str:
    """'12.0' reads as '12', as a person typed it; other numbers unchanged."""
    try:
        f = float(v)
    except ValueError:
        return v
    if f.is_integer() and abs(f) < 1e15:
        return str(int(f))
    return v


def _xlsx(data: bytes) -> List[List[str]]:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise SheetError("This file is not a valid .xlsx spreadsheet.")
    with z:
        shared: List[str] = []
        raw = _part(z, "xl/sharedStrings.xml")
        if raw:
            for si in ET.fromstring(raw).findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")))

        # The first sheet in the workbook's own order, wherever its part lives.
        sheet_path = "xl/worksheets/sheet1.xml"
        wb, rels = _part(z, "xl/workbook.xml"), _part(z, "xl/_rels/workbook.xml.rels")
        if wb and rels:
            first = ET.fromstring(wb).find("m:sheets/m:sheet", _NS)
            rid = first.get(f"{{{_NS['r']}}}id") if first is not None else None
            for rel in ET.fromstring(rels).findall("rel:Relationship", _NS):
                if rel.get("Id") == rid:
                    target = rel.get("Target") or ""
                    sheet_path = (target.lstrip("/") if target.startswith("/")
                                  else posixpath.normpath(posixpath.join("xl", target)))
        raw = _part(z, sheet_path)
        if not raw:
            raise SheetError("The spreadsheet has no sheet to read.")

        rows: List[List[str]] = []
        for row in ET.fromstring(raw).iter(f"{{{_NS['m']}}}row"):
            if len(rows) >= MAX_ROWS:
                raise SheetError(f"The file has more than {MAX_ROWS - 1} rows.")
            cells: List[str] = []
            for cell in row.findall("m:c", _NS):
                idx = _col_index(cell.get("r", ""))
                if idx < 0:
                    idx = len(cells)
                kind = cell.get("t")
                if kind == "inlineStr":
                    text = "".join(t.text or "" for t in cell.iter(f"{{{_NS['m']}}}t"))
                else:
                    v = cell.find("m:v", _NS)
                    text = v.text if v is not None and v.text is not None else ""
                    if kind == "s":
                        try:
                            text = shared[int(text)]
                        except (ValueError, IndexError):
                            text = ""
                    elif kind == "b":
                        text = "TRUE" if text == "1" else "FALSE"
                    elif kind in (None, "n"):
                        text = _number(text)
                while len(cells) < idx:
                    cells.append("")
                if idx < len(cells):
                    cells[idx] = text
                else:
                    cells.append(text)
            rows.append(cells)
        return rows


def _csv(data: bytes) -> List[List[str]]:
    for enc in ("utf-8-sig", "cp1256", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = []
    for r in csv.reader(io.StringIO(text), dialect):
        if len(rows) >= MAX_ROWS:
            raise SheetError(f"The file has more than {MAX_ROWS - 1} rows.")
        rows.append(r)
    return rows


def read(filename: str, data: bytes) -> Tuple[List[str], List[List[str]]]:
    """(headers, data rows): blank rows dropped, cells trimmed."""
    if not data:
        raise SheetError("The file is empty.")
    if len(data) > MAX_UPLOAD:
        raise SheetError("The file is larger than 5 MB.")
    name = (filename or "").lower()
    if name.endswith(".csv") or name.endswith(".txt"):
        rows = _csv(data)
    elif name.endswith(".xlsx") or data[:2] == b"PK":
        rows = _xlsx(data)
    elif name.endswith(".xls"):
        raise SheetError("Old .xls files cannot be read. Save it as .xlsx or .csv and try again.")
    else:
        raise SheetError("Choose an Excel (.xlsx) or CSV file.")
    rows = [[str(c).strip() for c in r] for r in rows]
    rows = [r for r in rows if any(r)]
    if len(rows) < 2:
        raise SheetError("No data rows found in that file.")
    headers, body = rows[0], rows[1:]
    width = len(headers)
    return headers, [(r + [""] * width)[:width] for r in body]
