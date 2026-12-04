"""Load ArtBox Solutions' payroll history from its hand-made monthly payroll sheets.

    cd backend
    # Check everything; nothing is saved (the default):
    .venv/Scripts/python.exe -I scripts/import_artbox_payroll.py --workspace artbox-solutions \
        --entity LE01 --dir <folder of the sheets> --people <people file>
    # Save it:
    ... --apply
    # Keep the report (JSON) and the issues workbook:
    ... --report out.json --issues out.xlsx

ArtBox ran payroll on Excel, one workbook a month, in seven layouts over the
years: a gross figure with leave, advance and OT columns (2024 to mid-2025),
then Basic / HRA / Special / Bonus with PF, ESI and medical insurance (from
September 2025). Each layout is read by its headers; every figure is taken as
typed, and each month goes through the payroll-history import
(`app/services/payroll/history_import.py`) as a locked, published run marked
"imported" from "ArtBox payroll sheets", one payslip per person exactly as paid.

What is particular to ArtBox, decided with HR on 2026-12-04, is in the people
file (JSON, `--people`). It names staff, so it is kept with HR's records and
never in this repository:

* `new_people`: people paid in the sheets with no AskMiraa record. They are
  added here (code, name, joining and leaving dates; no PAN, bank or e-mail),
  in the same transaction as the payroll, each with its audit row.
* `recode`: a sheet code that is another AskMiraa code, told apart by a word of
  the name (a code the sheets used for two people; a person with no code).
* `skip_sheets`: words in the titles of sheets that are no salary (a
  consultant's 194J fee, loan schedules); they are not read.

April 2025 is the numbered "1.ArtBox Payroll Sheet Apr-25.xlsx"; the unnumbered
copy is an earlier draft and is skipped.

The database is the one in DATABASE_URL; its host is printed first. The import
acts as the workspace's first admin login.
"""

from __future__ import annotations

import argparse
import asyncio
import calendar
import hashlib
import json
import re
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.models.audit import AuditAction
from app.models.employee import Employee, EmploymentStatus, EmploymentType
from app.models.user import User
from app.services import audit
from app.services.payroll import history_import, history_parse
from app.services.payroll.history_parse import (
    Issue,
    RegisterFile,
    RegisterMonth,
    RegisterRow,
    RegisterSheet,
)

SOURCE = history_import.Source(
    name="ArtBox payroll sheets",
    register="ArtBox payroll sheet",
    registers="ArtBox payroll sheets",
    month_file="payroll sheet",
    people_record="AskMiraa",
)

#: An earlier draft of April 2025; "1.ArtBox Payroll Sheet Apr-25.xlsx" is what was paid.
SKIP_FILES = frozenset({"artbox payroll sheet apr-25.xlsx"})


@dataclass(frozen=True, slots=True)
class NewPerson:
    code: str
    first: str
    last: str | None
    joined: date
    left: date | None
    exit_type: str | None = None
    kind: EmploymentType = EmploymentType.FULL_TIME
    designation: str | None = None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class Decisions:
    """The people file: what HR decided, with names, kept out of the repository."""

    #: Lower-case words: a sheet whose title has one is not salary.
    skip_sheets: tuple[str, ...]
    #: (code in the sheet, a lower-case word of the name) -> AskMiraa code.
    recode: dict[tuple[str, str], str]
    #: Paid in the sheets, never entered in AskMiraa. Dates are the sheets' own
    #: (Date of Joining; the LWD in Remarks), except where `note` says otherwise.
    new_people: tuple[NewPerson, ...]


def _day(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def load_decisions(path: Path) -> Decisions:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Decisions(
        skip_sheets=tuple(str(w).casefold() for w in data.get("skip_sheets", [])),
        recode={
            (_code(r["sheet_code"]), str(r["name_word"]).casefold()): _code(r["code"])
            for r in data.get("recode", [])
        },
        new_people=tuple(
            NewPerson(
                code=_code(p["code"]),
                first=p["first"],
                last=p.get("last"),
                joined=date.fromisoformat(p["joined"]),
                left=_day(p.get("left")),
                exit_type=p.get("exit_type"),
                kind=EmploymentType(p.get("kind") or EmploymentType.FULL_TIME.value),
                designation=p.get("designation"),
                note=p.get("note"),
            )
            for p in data.get("new_people", [])
        ),
    )


_MAX_ROWS = 400
_MAX_COLUMNS = 60
_HEADER_SCAN_ROWS = 8
_CODE_HEADERS = frozenset({"s. no", "s.no", "sl no", "sl. no"})
#: Never read, not even as a cell.
_IDENTIFIER_HEADERS = frozenset(
    {"uan number", "esi number", "bank name", "bank account no", "ifsc code"}
)
_IDENTIFIER_WORDS = ("account no", "ifsc", "uan", "pan no", "aadha", "email")
_PARTS = {
    "basic salary": "basic",
    "house rent allowance (hra)": "hra",
    "special allowance": "special",
    "bonus": "bonus",
}
_KEYS = {
    "employee name": "name",
    "date of joining": "doj",
    "status": "status",
    "monthly ctc": "ctc_monthly",
    "earning ctc": "ctc_earned",
    "monthly days": "workable_days",
    "working days": "days_worked",
    "lop": "lop_days",
    # Days of leave without pay: Monthly Days - these = Working Days.
    "leave (deduction)": "lop_days",
    "fix gross salary": "actual_gross",
    "earning salary": "earned_gross",
    "earning gross": "earned_gross",
    "pf": "pf_employee",
    "esi": "esi_employee",
    "medical": "medical_insurance",
    "tds": "tds",
    "advance salary deduction": "advance_recovery",
    "ot": "overtime",
    "leave deduction": "leave_deduction",
    "total deduction": "total_deduction",
    "net salary": "net_salary",
    "net payable": "net_salary",
    "adjustment": "adjustment",
    "bank trasnfer salary": "bank_transfer",
    "bank transfer salary": "bank_transfer",
    "employer pf": "pf_employer",
    "employer esi": "esi_employer",
    "remarks": "remarks",
    "salary status": "payment_status",
}
_TEXT_KEYS = frozenset({"name", "doj", "status", "remarks", "payment_status"})
_DAY_KEYS = frozenset({"workable_days", "days_worked", "lop_days"})
_REFERENCE = r"(?<![A-Z$])\$?{col}\$?\d+"
_DIVISOR = re.compile(r"/\s*(\d+(?:\.\d+)?)\s*\*")
_SHEET_DATE = re.compile(r"(\d{1,2})\s*(?:st|nd|rd|th)?\s*([A-Za-z]+)\W*(\d{2,4})")
_MONTHS = {name.casefold(): i for i, name in enumerate(calendar.month_abbr) if name}


def _norm(value: object) -> str:
    return re.sub(r"\s+", " ", str(value)).strip().casefold()


def _code(value: object) -> str:
    return re.sub(r"\s+", "", str(value)).upper() if value is not None else ""


def _words(name: str | None) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", (name or "").casefold()) if len(w) >= 3}


def sheet_date(value: object) -> date | None:
    """A Date of Joining as the sheets type it: a date, or "01st Sept'25"."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    found = _SHEET_DATE.search(value)
    if not found:
        return None
    month = _MONTHS.get(found.group(2)[:3].casefold())
    year = int(found.group(3))
    year = year + 2000 if year < 100 else year
    try:
        return date(year, month, int(found.group(1))) if month else None
    except ValueError:
        return None


def _grid(ws) -> list[tuple[Any, ...]]:
    rows = min(ws.max_row or 0, _MAX_ROWS)
    cols = min(ws.max_column or 0, _MAX_COLUMNS)
    return [tuple(r) for r in ws.iter_rows(max_row=rows, max_col=cols, values_only=True)]


def _at(grid: list[tuple[Any, ...]], r: int, c: int) -> Any:
    """1-based (row, column); None outside the grid."""
    if r < 1 or r > len(grid):
        return None
    values = grid[r - 1]
    return values[c - 1] if 1 <= c <= len(values) else None


def _header_row(grid: list[tuple[Any, ...]]) -> int | None:
    for r, values in enumerate(grid[:_HEADER_SCAN_ROWS], start=1):
        norms = {_norm(v) for v in values if isinstance(v, str)}
        if norms & _CODE_HEADERS and "employee name" in norms:
            return r
    return None


def read_sheet(ws, wsf, *, file: str, month_key: str, issues: list[Issue]) -> RegisterSheet | None:
    """One payroll sheet, by its headers; None when the sheet has no payroll header."""
    grid, fgrid = _grid(ws), _grid(wsf)
    header_row = _header_row(grid)
    if header_row is None:
        return None
    where = {"month": month_key, "file": file, "sheet": ws.title}
    headers = grid[header_row - 1]
    norms = [_norm(h) if isinstance(h, str) else "" for h in headers]
    has_earned = any(n in ("earning salary", "earning gross") for n in norms)

    index: dict[str, int] = {}
    columns: dict[str, tuple[str, str]] = {}
    cell_columns: dict[int, str] = {}
    cells_only: list[str] = []
    code_col: int | None = None
    parts_seen: dict[str, int] = {}
    for i, (header, norm) in enumerate(zip(headers, norms, strict=True), start=1):
        if not norm:
            continue  # helper columns with no header: checks, look-ups
        if norm in _IDENTIFIER_HEADERS or any(word in norm for word in _IDENTIFIER_WORDS):
            continue
        letter = get_column_letter(i)
        label = f"{str(header).strip()} ({letter})"
        cell_columns[i] = label
        if norm in _CODE_HEADERS:
            code_col = i
            continue
        key: str | None
        if norm in _PARTS:
            part = _PARTS[norm]
            seen = parts_seen.get(part, 0)
            parts_seen[part] = seen + 1
            key = ("actual_" if seen == 0 else "earned_") + part if seen < 2 else None
        elif norm == "gross salary":
            # The rate where an Earning Salary column says what was paid; else what was paid.
            key = "actual_gross" if has_earned else "earned_gross"
        else:
            key = _KEYS.get(norm)
        if key is None or key in index:
            cells_only.append(label)  # repeated further right: a helper copy
            continue
        index[key] = i
        columns[key] = (letter, str(header).strip())
    if code_col is None or "name" not in index or "earned_gross" not in index:
        issues.append(Issue("error", "missing_column", "No code, name or earning column.", **where))
        return None
    structured = "earned_basic" in index
    notes: list[str] = []

    # Leave Deduction is money off the pay only where the sheet's net subtracts it.
    if "leave_deduction" in index:
        letter = get_column_letter(index["leave_deduction"])
        net_col = index.get("net_salary")
        pattern = re.compile(_REFERENCE.format(col=letter))
        formulas = [
            _at(fgrid, r, net_col) for r in range(header_row + 1, len(fgrid) + 1) if net_col
        ]
        if not any(isinstance(f, str) and pattern.search(f) for f in formulas):
            label = cell_columns[index.pop("leave_deduction")]
            columns.pop("leave_deduction")
            cells_only.append(label)
            notes.append(f"{ws.title}: {label} is not in the net's formula; kept as a cell only.")
    if cells_only:
        notes.append(f"{ws.title}: kept only as the row's cells: " + ", ".join(cells_only))

    rows: list[RegisterRow] = []
    last = header_row
    for r in range(header_row + 1, len(grid) + 1):
        name = _at(grid, r, index["name"])
        if not isinstance(name, str) or not name.strip():
            continue
        last = r
        values = grid[r - 1]
        row = RegisterRow(
            file=file,
            sheet=ws.title,
            row=r,
            kind="main",
            hidden=bool(ws.row_dimensions[r].hidden),
            code=_code(_at(grid, r, code_col)),
            columns=columns,
        )
        earned: dict[str, Decimal | None] = {}
        actual: dict[str, Decimal | None] = {}
        for key, col in index.items():
            value = values[col - 1] if col <= len(values) else None
            raw = history_parse._raw(value)
            if isinstance(value, str) and raw is not None:
                raw, _ = history_parse._scrub(raw)
            if raw is not None:
                row.raw[key] = raw
            if key in _TEXT_KEYS:
                setattr(row, key, raw)
                continue
            number, is_text = history_parse._number(value)
            if is_text and raw is not None:
                issues.append(
                    Issue(
                        "warning",
                        "text_in_figure",
                        f"Row {r}, {columns[key][1]}: '{raw}' is not a figure; read as empty.",
                        row=r,
                        **where,
                    )
                )
            if key.startswith("actual_"):
                actual[key[7:]] = number
            elif key.startswith("earned_"):
                earned[key[7:]] = number
            else:
                setattr(row, key, number)
        row.earned = {k: earned.get(k) for k in (*history_parse.EARNING_PARTS, "gross")}
        if structured:
            row.actual = {k: actual.get(k) for k in (*history_parse.EARNING_PARTS, "gross")}
        # The month's days, where the sheet divides by a typed number (=ROUND(F5/31*E5,0)).
        if row.workable_days is None:
            formula = _at(fgrid, r, index["earned_basic" if structured else "earned_gross"])
            found = _DIVISOR.search(formula) if isinstance(formula, str) else None
            if found:
                row.workable_days = Decimal(found.group(1))
                row.raw["workable_days"] = found.group(1)
        for col, label in cell_columns.items():
            value = values[col - 1] if col <= len(values) else None
            raw = history_parse._raw(value)
            if raw is None:
                continue
            if isinstance(value, str):
                raw, _ = history_parse._scrub(raw)
            elif col not in index.values() and history_parse._looks_like_identifier(raw):
                continue
            row.cells[label] = raw
        rows.append(row)

    # The totals row straight after the people, if it holds figures.
    totals: dict[str, str] = {}
    totals_row: int | None = last + 1
    summable = {k for k in index if k not in _TEXT_KEYS and (structured or k != "actual_gross")}
    for key in summable:
        value = _at(grid, totals_row, index[key])
        number, _ = history_parse._number(value)
        if number is not None and not isinstance(value, str):
            totals[key] = history_parse._raw(value) or ""
    if not any(k in history_parse.MONEY_KEYS for k in totals) or _at(
        grid, totals_row, index["name"]
    ):
        totals, totals_row = {}, None

    return RegisterSheet(
        name=ws.title,
        role="main",
        header_row=header_row,
        columns=columns,
        rows=rows,
        first_row=rows[0].row if rows else None,
        last_row=rows[-1].row if rows else None,
        has_actual=structured,
        has_rounded=False,
        has_domain=False,
        register_totals=totals,
        totals_row=totals_row,
        notes=notes,
    )


def read_file(path: Path, skip_sheets: tuple[str, ...]) -> RegisterFile:
    data = path.read_bytes()
    found = history_parse.month_from_text(re.sub(r"^\d+\.\s*", "", path.name))
    result = RegisterFile(
        name=path.name,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
        year=found[0] if found else None,
        month=found[1] if found else None,
        title=None,
    )
    month_key = f"{found[0]}-{found[1]:02d}" if found else ""
    if found is None:
        result.issues.append(Issue("error", "month", "No month in the file name.", file=path.name))
        return result
    book = load_workbook(path, data_only=True)
    formulas = load_workbook(path, data_only=False)
    for ws in book.worksheets:
        if any(word in ws.title.casefold() for word in skip_sheets):
            result.other_sheets.append((ws.title, min(ws.max_row or 0, _MAX_ROWS)))
            continue
        sheet = read_sheet(
            ws, formulas[ws.title], file=path.name, month_key=month_key, issues=result.issues
        )
        if sheet is None:
            result.other_sheets.append((ws.title, min(ws.max_row or 0, _MAX_ROWS)))
            continue
        # The title row ("Payroll Sheet For the M/o of APR-2025") must be the file's month.
        for value in _grid(ws)[: sheet.header_row - 1]:
            for cell in value:
                if not isinstance(cell, str) or "payroll" not in cell.casefold():
                    continue
                said = history_parse.month_from_text(cell)
                if said and said != found:
                    result.issues.append(
                        Issue(
                            "error",
                            "month",
                            f"{ws.title} says '{cell.strip()}', not the file's month.",
                            month=month_key,
                            file=path.name,
                        )
                    )
                if said:
                    result.title = result.title or cell.strip()
        result.sheets.append(sheet)
        result.notes.extend(sheet.notes)
    if not result.sheets:
        result.issues.append(Issue("error", "no_sheet", "No payroll sheet.", file=path.name))
    for name, _rows in result.other_sheets:
        result.notes.append(f"Sheet '{name}' is not salary and was not read.")
    return result


def read_months(
    folder: Path, skip_sheets: tuple[str, ...]
) -> tuple[list[RegisterMonth], list[str]]:
    skipped: list[str] = []
    by_month: dict[tuple[int, int], list[RegisterFile]] = {}
    for path in sorted(folder.rglob("*.xlsx")):
        if path.name.startswith("~$"):
            continue
        if path.name.casefold() in SKIP_FILES:
            skipped.append(path.name)
            continue
        parsed = read_file(path, skip_sheets)
        by_month.setdefault((parsed.year or 0, parsed.month or 0), []).append(parsed)
    months = []
    for (year, month), files in sorted(by_month.items()):
        result = RegisterMonth(year=year, month=month, files=files)
        if len(files) > 1:
            result.issues.append(
                Issue(
                    "error",
                    "duplicate_month",
                    f"{len(files)} files are for {result.label}: "
                    + ", ".join(f.name for f in files),
                    month=result.key,
                )
            )
        months.append(result)
    return months, skipped


def recode(
    months: list[RegisterMonth],
    people: dict[str, set[str]],
    codes: dict[tuple[str, str], str],
) -> list[Issue]:
    """Sheet codes → AskMiraa codes; every row's name checked against the record."""
    issues: list[Issue] = []
    for month in months:
        for row in month.rows:
            sheet_code = row.code
            words = _words(row.name)
            code = next(
                (new for (c, word), new in codes.items() if c == sheet_code and word in words),
                sheet_code,
            )
            known = people.get(code)
            if known is None or not (words & known):
                issues.append(
                    Issue(
                        "error",
                        "unmatched_person",
                        f"{sheet_code or 'no code'} ({row.name}) matches no AskMiraa employee"
                        + (f" (AskMiraa {code} has another name)" if known is not None else ""),
                        month=month.key,
                        file=row.file,
                        sheet=row.sheet,
                        row=row.row,
                        code=sheet_code,
                    )
                )
            row.code = code
    return issues


def loss_of_pay(months: list[RegisterMonth], dates: dict[str, tuple[date | None, date | None]]):
    """LOP where a sheet has no LOP column: Monthly Days - Working Days.

    The sheets compute LOP this way themselves from December 2025 (=G-I). For a
    person who joined or left during the month the gap is left as days not
    employed instead.
    """
    for month in months:
        start = date(month.year, month.month, 1)
        end = date(month.year, month.month, calendar.monthrange(month.year, month.month)[1])
        derived = 0
        for row in month.rows:
            if "lop_days" in row.columns or row.workable_days is None or row.days_worked is None:
                continue
            gap = row.workable_days - row.days_worked
            joined, left = dates.get(row.code, (None, None))
            if gap <= 0 or (joined and joined > start) or (left and left < end):
                continue
            row.lop_days = gap
            derived += 1
        if derived:
            month.files[0].notes.append(
                f"No LOP column: loss of pay = Monthly Days - Working Days for {derived} people "
                "on the books all month (the sheets' own rule from December 2025)."
            )


async def add_people(
    session: AsyncSession,
    user: User,
    entity_id: uuid.UUID,
    files: list[str],
    new_people: tuple[NewPerson, ...],
) -> list[Employee]:
    taken = (
        (
            await session.execute(
                text(
                    "select employee_code from employees where tenant_id = :t "
                    "and employee_code = any(:codes)"
                ),
                {"t": user.tenant_id, "codes": [p.code for p in new_people]},
            )
        )
        .scalars()
        .all()
    )
    if taken:
        raise SystemExit(f"Already in the workspace (deleted or not): {', '.join(taken)}")
    added = []
    for p in new_people:
        employee = Employee(
            id=uuid.uuid4(),
            tenant_id=user.tenant_id,
            legal_entity_id=entity_id,
            employee_code=p.code,
            first_name=p.first,
            last_name=p.last,
            work_email="",
            designation=p.designation,
            employment_type=p.kind,
            status=EmploymentStatus.EXITED if p.left else EmploymentStatus.ACTIVE,
            is_active=p.left is None,
            date_of_joining=p.joined,
            date_of_exit=p.left,
            exit_type=p.exit_type,
            custom_fields={},
        )
        session.add(employee)
        added.append(employee)
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            action=AuditAction.CREATE,
            entity_type="employee",
            entity_id=employee.id,
            actor=user,
            changes={
                "source": SOURCE.name,
                "reason": "paid in the payroll sheets, no AskMiraa record",
                "status": employee.status.value,
                "exit_type": p.exit_type,
                "date_of_joining": p.joined.isoformat(),
                "date_of_exit": p.left.isoformat() if p.left else None,
                "note": p.note,
                "files": files,
            },
            summary=f"Added employee {p.code} from the {SOURCE.registers}",
            flush=False,
        )
    await session.flush()
    return added


def _paid(months: list[RegisterMonth]) -> dict[str, tuple[int, Decimal]]:
    """Each month's rows and what reached the bank, straight from the sheets."""
    out = {}
    for m in months:
        total = Decimal(0)
        for row in m.rows:
            total += row.bank_transfer if row.bank_transfer is not None else row.net_salary or 0
        out[m.key] = (len(m.rows), total)
    return out


async def main(args: argparse.Namespace) -> int:
    url = make_url(settings.DATABASE_URL)
    print(f"Database: {url.host}:{url.port}/{url.database}")
    started = time.perf_counter()
    decisions = load_decisions(Path(args.people))
    months, skipped = read_months(Path(args.dir), decisions.skip_sheets)
    print(f"Read {sum(len(m.files) for m in months)} files in {time.perf_counter() - started:.1f}s")
    for name in skipped:
        print(f"  skipped: {name}")
    sheet_paid = _paid(months)
    files = [f.name for m in months for f in m.files]

    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            tenant = (
                await session.execute(
                    text("select id, name from tenants where slug = :s and deleted_at is null"),
                    {"s": args.workspace},
                )
            ).one_or_none()
            if tenant is None:
                print(f"No workspace {args.workspace}.")
                return 1
            admin_id = await session.scalar(
                text(
                    "select id from users where tenant_id = :t and role::text = 'ADMIN' "
                    "order by created_at limit 1"
                ),
                {"t": tenant.id},
            )
            entity_id = await session.scalar(
                text("select id from legal_entities where tenant_id = :t and code = :c"),
                {"t": tenant.id, "c": args.entity},
            )
            if admin_id is None or entity_id is None:
                print("No admin login, or no company with that code.")
                return 1
            user = await session.get(User, admin_id)
            assert user is not None
            print(f"{tenant.name}: acting as {user.email}")

            added = await add_people(session, user, entity_id, files, decisions.new_people)
            records = (
                await session.execute(
                    text(
                        "select employee_code, first_name, last_name, display_name, "
                        "date_of_joining, date_of_exit from employees "
                        "where tenant_id = :t and deleted_at is null"
                    ),
                    {"t": tenant.id},
                )
            ).all()
            people = {
                r.employee_code: _words(
                    f"{r.first_name} {r.last_name or ''} {r.display_name or ''}"
                )
                for r in records
            }
            name_issues = recode(months, people, decisions.recode)
            loss_of_pay(
                months, {r.employee_code: (r.date_of_joining, r.date_of_exit) for r in records}
            )
            if name_issues:
                months[0].issues.extend(name_issues)

            result = await history_import.plan(
                session, user, months, legal_entity_id=entity_id, source=SOURCE
            )
            if not result.blocking:
                result = await history_import.apply(session, user, result, dry_run=not args.apply)
            else:
                await session.rollback()
    finally:
        await engine.dispose()

    report = history_import.preview(result)
    print("\nMonth     rows slips  gross           net paid        sheets paid     diff")
    for m in report["months"]:
        rows, paid = sheet_paid.get(f"{m['year']}-{m['month']:02d}", (0, Decimal(0)))
        diff = Decimal(m["totals"]["net"]) - paid
        print(
            f"{m['label']:<9} {m['rows_read']:>4} {m['payslips']:>5}  {m['totals']['gross']:>14}  "
            f"{m['totals']['net']:>14}  {paid:>14}  {diff:>6}"
            + ("  REFUSED" if m["refused"] else "")
        )
    print(f"\nPayslips: {report['payslips']}; lines: {report['line_counts']}")
    salary = report["salary"]
    print(
        f"Salary revisions: {salary['revisions_new']} new, {salary['revisions_redated']} re-dated, "
        f"{salary['revisions_deleted']} replaced; left as they are: {len(salary['left_as_is'])}"
    )
    print("Salary actions:", salary["actions"])
    print(f"People added: {', '.join(e.employee_code for e in added)}")
    for level in ("error", "warning", "note"):
        counts = report["issue_counts"].get(level, {})
        if counts:
            print(f"{level}s:", dict(sorted(counts.items())))
    for issue in report["issues"]:
        if issue["level"] in ("error", "warning"):
            print(
                " ",
                issue["level"].upper(),
                issue["month"] or "",
                issue["code"] or "",
                issue["message"],
            )
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
        print(f"Report: {args.report}")
    if args.issues:
        Path(args.issues).write_bytes(history_import.issues_xlsx(result))
        print(f"Issues workbook: {args.issues}")

    if result.blocking:
        print(f"\n{result.blocking} error(s): nothing saved, the people neither.")
        return 2
    if not args.apply:
        print("\nDry run: everything was written and rolled back; nothing saved. Add --apply.")
        return 0
    print(f"\nSaved: {len(result.run_ids)} months and {len(added)} people.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", required=True, help="workspace address (slug)")
    parser.add_argument("--entity", required=True, help="company code the months were paid by")
    parser.add_argument("--dir", required=True, help="folder holding the sheets (read recursively)")
    parser.add_argument(
        "--people", required=True, help="HR's decisions with staff names (JSON; not in the repo)"
    )
    parser.add_argument("--apply", action="store_true", help="save; without it, a dry run")
    parser.add_argument("--report", help="write the full report here (JSON)")
    parser.add_argument("--issues", help="write the issues workbook here (.xlsx)")
    sys.exit(asyncio.run(main(parser.parse_args())))
