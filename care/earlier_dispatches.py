"""The practice's dispatch list from before the app (Dr Czech, 8 Dec 2026): a CSV kept for reference.

A Super Admin uploads it under Dispatch History. Staff who see Dispatch History can view it as the sheet was laid out,
search it and download the file unchanged. It isn't matched to patients or turned into shipments: the sheet is free
form (a week written as "30/7 wed" or "Wednesday 29 July", then a line per patient), so nothing here reads its dates.
"""

import csv
import hashlib
import io
from dataclasses import dataclass, field

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from practices.models import CompanyMembership

from .models import EarlierDispatchList
from .services import record_audit

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 20000
MAX_COLUMNS = 60
MAX_CELL = 500


def latest_list(company):
    """The list shown and downloaded: the last one uploaded, or None."""
    return EarlierDispatchList.objects.for_company(company).select_related('uploaded_by').first()


def _decode(content):
    """Text from a spreadsheet's CSV export: UTF-8 (with or without Excel's byte-order mark), else Windows-1252."""
    if content.startswith(b'PK\x03\x04'):
        raise ValidationError('This is an Excel workbook. In Excel or Google Sheets, save the sheet as CSV and upload that.')
    if b'\x00' in content:
        raise ValidationError('This file isn’t a CSV. In Excel or Google Sheets, save the sheet as CSV and upload that.')
    try:
        return content.decode('utf-8-sig')
    except UnicodeDecodeError:
        return content.decode('cp1252', errors='replace')


def read_rows(content):
    """Every row of the CSV as a list of trimmed cells, blank rows included, so row numbers match the sheet."""
    text = _decode(content)
    try:
        dialect = csv.Sniffer().sniff(text[:20000], delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    rows = []
    try:
        for row in csv.reader(io.StringIO(text, newline=''), dialect):
            if len(rows) == MAX_ROWS:
                raise ValidationError(f'Keep the list to {MAX_ROWS:,} rows or fewer.')
            if len(row) > MAX_COLUMNS:
                if any(cell.strip() for cell in row[MAX_COLUMNS:]):
                    raise ValidationError(f'Keep the list to {MAX_COLUMNS} columns or fewer.')
                row = row[:MAX_COLUMNS]
            rows.append([cell.strip()[:MAX_CELL] for cell in row])
    except csv.Error as error:
        raise ValidationError(f'This CSV can’t be read: {error}.') from None
    if not any(any(row) for row in rows):
        raise ValidationError('This CSV is empty.')
    return rows


@transaction.atomic
def upload_list(*, company, actor, upload, request=None):
    """Keep an uploaded CSV as the practice's earlier dispatch list. The same file as the latest saves nothing."""
    if not CompanyMembership.objects.filter(company=company, user=actor, user__is_active=True, is_active=True,
                                            role=CompanyMembership.Role.SUPER_ADMIN).exists():
        raise PermissionDenied('Only a Super Admin can upload the earlier dispatch list.')
    name = (getattr(upload, 'name', '') or '').rsplit('/', 1)[-1].rsplit('\\', 1)[-1].strip()
    if not name.lower().endswith('.csv'):
        raise ValidationError('Choose a CSV file (.csv).')
    if upload.size > MAX_BYTES:
        raise ValidationError('Keep the CSV under 5 MB.')
    content = upload.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise ValidationError('Keep the CSV under 5 MB.')
    rows = read_rows(content)
    digest = hashlib.sha256(content).hexdigest()
    latest = latest_list(company)
    if latest is not None and latest.sha256 == digest:
        return latest, False
    saved = EarlierDispatchList.objects.create(
        company=company, filename=name[:160], content=content, size=len(content), sha256=digest,
        row_count=sum(1 for row in rows if sum(1 for cell in row if cell) > 1), uploaded_by=actor)
    record_audit(company=company, actor=actor, target=saved, action='dispatch.earlier_uploaded', request=request,
                 metadata={'rows': saved.row_count, 'size': saved.size})
    return saved, True


def column_letter(index):
    """A spreadsheet column's letter from its 0-based index: 0 is A, 26 is AA."""
    letters = ''
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


@dataclass
class SheetRow:
    number: int
    cells: list
    heading: bool
    under: int | None = None  # The row number of the heading this row sits under.
    text: str = field(default='', repr=False)


@dataclass
class Sheet:
    columns: list
    rows: list


def sheet(content):
    """The list as the sheet shows it: its blank rows and outer blank columns left out, row numbers and column letters
    kept. A row with a single filled cell is a heading (a shipping week, written however it was)."""
    rows = read_rows(content)
    used = sorted({index for row in rows for index, cell in enumerate(row) if cell})
    first, last = used[0], used[-1]
    shown, heading = [], None
    for number, row in enumerate(rows, 1):
        cells = (row + [''] * (last + 1 - len(row)))[first:last + 1]
        filled = [cell for cell in cells if cell]
        if not filled:
            continue
        is_heading = len(filled) == 1
        if is_heading:
            heading = number
        shown.append(SheetRow(number=number, cells=cells, heading=is_heading, under=None if is_heading else heading,
                              text=' '.join(filled).casefold()))
    return Sheet(columns=[column_letter(index) for index in range(first, last + 1)], rows=shown)


def search(rows, query):
    """The rows with every word of the search, each after the heading it sits under. A heading that matches (a week
    such as "29 July") brings all of its rows."""
    words = query.casefold().split()
    if not words:
        return rows

    def matches(row):
        return all(word in row.text for word in words)

    by_number = {row.number: row for row in rows}
    weeks = {row.number for row in rows if row.heading and matches(row)}
    found, shown = [], set()
    for row in rows:
        if row.heading:
            if row.number in weeks:
                found.append(row)
                shown.add(row.number)
        elif row.under in weeks or matches(row):
            if row.under and row.under not in shown:
                found.append(by_number[row.under])
                shown.add(row.under)
            found.append(row)
    return found
