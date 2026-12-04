"""Load full and final settlements HR worked out outside Ask Miraa, from their F&F sheet.

    cd backend
    # Check everything; nothing is saved (the default):
    .venv/Scripts/python.exe scripts/import_fnf_settlements.py --workspace <slug> \
        --file "<F&F sheet>.xlsx" --as <admin login email>
    # Save it:
    ... --apply
    # A row the sheet marks paid is recorded as paid only with its bank reference:
    ... --paid CBL26-755=<UTR>

The sheet is HR's "Full & Final Pending" list: one row per leaver with Employee
ID, Last Working Day, Net Bank Transfer and STATUS ("FNF Pending" or
"Paid <date>"). The people are already in the workspace as Exited (they came in
from factoHR), so each row becomes:

- an exit record for the leaver, closed (settled, access already revoked), with
  the last working day from the sheet. The sheet has no resignation date or
  notice, so the last working day stands in for the resignation date and the
  notice is nil; the record's reason says so.
- a settlement with ONE earning line, AGREED_NET, for the net bank transfer, and
  a basis naming the sheet. The split into salary, encashment and the rest was
  never recorded here, and is not guessed.
- approved for payment ("FNF Pending"), or paid on the sheet's date with the
  bank reference given on the command line ("Paid <date>").

The employee row is left as it is (Exited, same date of exit) apart from its
exit type. Nobody is notified: these leavers have no login. Every write has its
audit row, in the same transaction. Nothing is saved while any row has an error,
and a leaver who already has an exit record is refused, never duplicated. The dry
run writes everything inside a transaction and rolls it back, so the database's
own checks run too.

The database is the one in DATABASE_URL; its host is printed before anything runs.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openpyxl import load_workbook
from sqlalchemy import Row as DbRow
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.models.audit import AuditAction
from app.models.disbursement import EmployeeBankAccount
from app.models.employee import Employee, EmploymentStatus
from app.models.exit_workflow import (
    ExitRecord,
    ExitStatus,
    ExitType,
    Settlement,
    SettlementLine,
    SettlementStatus,
)
from app.models.user import User
from app.services import audit
from app.services.exit_workflow import settlement as engine

IST = ZoneInfo("Asia/Kolkata")
HEADERS = {
    "code": "employee id",
    "name": "employee name",
    "client": "client",
    "month": "month",
    "last_day": "last working day",
    "net": "net bank transfer",
    "bank": "bank name",
    "ifsc": "ifsc code",
    "status": "status",
}
_PAID = re.compile(r"^\s*paid\s+(\d{1,2})\s+([a-z]{3})[a-z]*\s+(\d{2}|\d{4})\s*$", re.I)
_REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 /._-]{2,119}$")


@dataclass
class Row:
    line: int
    code: str
    name: str
    client: str
    month: date | None
    last_day: date
    net: Decimal
    bank: str
    ifsc: str
    status_text: str
    paid_on: date | None = None
    reference: str | None = None
    # id, employee_code, first_name, last_name, status, date_of_exit
    employee: DbRow | None = None
    notes: list[str] = field(default_factory=list)


def _as_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _paid_on(status_text: str) -> date | None:
    """ "Paid 26 Nov 26" -> 2026-11-26; anything else -> None."""
    match = _PAID.match(status_text)
    if not match:
        return None
    day, mon, year = match.groups()
    year = int(year) + (2000 if len(year) == 2 else 0)
    return datetime.strptime(f"{int(day)} {mon.title()} {year}", "%d %b %Y").date()


def read_sheet(path: Path) -> tuple[list[Row], list[str]]:
    """Every data row of the sheet, and the errors that stop the import."""
    errors: list[str] = []
    sheet = load_workbook(path, data_only=True).worksheets[0]
    header_row, columns = None, {}
    for row in sheet.iter_rows(min_row=1, max_row=30):
        found = {
            str(cell.value).strip().lower(): cell.column
            for cell in row
            if isinstance(cell.value, str)
        }
        if HEADERS["code"] in found and HEADERS["net"] in found:
            header_row = row[0].row
            columns = {key: found.get(label) for key, label in HEADERS.items()}
            break
    if header_row is None:
        return [], [
            "No header row with 'Employee ID' and 'Net Bank Transfer' in the first 30 rows."
        ]
    missing = [HEADERS[key] for key, col in columns.items() if col is None]
    if missing:
        return [], [f"Columns not found: {', '.join(missing)}."]

    rows: list[Row] = []
    for number in range(header_row + 1, sheet.max_row + 1):

        def cell(key: str, number: int = number) -> object:
            return sheet.cell(row=number, column=columns[key]).value

        code = str(cell("code") or "").strip()
        if not code:
            continue  # the Total row, blank rows
        last_day = _as_date(cell("last_day"))
        try:
            net = Decimal(str(cell("net"))).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            net = None
        status_text = str(cell("status") or "").strip()
        if last_day is None:
            errors.append(f"Row {number} {code}: no last working day.")
            continue
        if net is None or net <= 0:
            errors.append(
                f"Row {number} {code}: net bank transfer {cell('net')!r} is not positive."
            )
            continue
        row = Row(
            line=number,
            code=code,
            name=str(cell("name") or "").strip(),
            client=str(cell("client") or "").strip(),
            month=_as_date(cell("month")),
            last_day=last_day,
            net=net,
            bank=str(cell("bank") or "").strip(),
            ifsc=str(cell("ifsc") or "").strip().upper(),
            status_text=status_text,
            paid_on=_paid_on(status_text),
        )
        if not status_text:
            errors.append(f"Row {number} {code}: STATUS is empty.")
        elif row.paid_on is None and status_text.lower() != "fnf pending":
            errors.append(f"Row {number} {code}: STATUS '{status_text}' is not understood.")
        rows.append(row)
    codes = [r.code for r in rows]
    for code in {c for c in codes if codes.count(c) > 1}:
        errors.append(f"{code} appears more than once in the sheet.")
    return rows, errors


def _ist_midnight(day: date) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=IST).astimezone(UTC)


async def main(args: argparse.Namespace) -> int:
    url = make_url(settings.DATABASE_URL)
    print(f"Database: {url.host}:{url.port}/{url.database}")
    path = Path(args.file)
    rows, errors = read_sheet(path)
    print(f"Sheet: {path.name}: {len(rows)} rows")

    references: dict[str, str] = {}
    for item in args.paid or []:
        code, _, reference = item.partition("=")
        reference = " ".join(reference.split())
        if not _REFERENCE.match(reference):
            errors.append(f"--paid {item}: the bank reference is not a UTR/NEFT/cheque number.")
        references[code.strip()] = reference
    exit_type = ExitType(args.exit_type)

    db = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    try:
        async with AsyncSession(db, expire_on_commit=False) as session:
            tenant = (
                await session.execute(
                    text("select id, name from tenants where slug = :s and deleted_at is null"),
                    {"s": args.workspace},
                )
            ).one_or_none()
            if tenant is None:
                print(f"No workspace {args.workspace}.")
                return 1
            user = await session.scalar(
                select(User).where(
                    User.tenant_id == tenant.id,
                    User.email == args.actor,
                    User.is_active.is_(True),
                )
            )
            if user is None or user.role.value.upper() not in {"ADMIN", "SUPER_ADMIN"}:
                print(f"{args.actor} is not an active admin login of {args.workspace}.")
                return 1
            print(f"{tenant.name}: acting as {user.email}")

            for row in rows:
                # Columns, never whole rows: an Employee carries fields encrypted
                # with the server's key, which a copy run elsewhere cannot open.
                employee = (
                    await session.execute(
                        select(
                            Employee.id,
                            Employee.employee_code,
                            Employee.first_name,
                            Employee.last_name,
                            Employee.status,
                            Employee.date_of_exit,
                        ).where(Employee.tenant_id == tenant.id, Employee.employee_code == row.code)
                    )
                ).one_or_none()
                if employee is None:
                    errors.append(f"{row.code}: not in {args.workspace}.")
                    continue
                row.employee = employee
                if employee.status is not EmploymentStatus.EXITED:
                    errors.append(f"{row.code}: status is {employee.status.value}, not exited.")
                if employee.date_of_exit != row.last_day:
                    errors.append(
                        f"{row.code}: last working day {row.last_day} in the sheet, "
                        f"{employee.date_of_exit} in Ask Miraa."
                    )
                existing = await session.scalar(
                    select(ExitRecord).where(
                        ExitRecord.tenant_id == tenant.id,
                        ExitRecord.employee_id == employee.id,
                        ExitRecord.status != ExitStatus.CANCELLED,
                    )
                )
                if existing is not None:
                    errors.append(
                        f"{row.code}: already has an exit record ({existing.status.value}); "
                        "refused rather than duplicated."
                    )
                # The IFSC only: account numbers are encrypted.
                ifsc = await session.scalar(
                    select(EmployeeBankAccount.ifsc).where(
                        EmployeeBankAccount.tenant_id == tenant.id,
                        EmployeeBankAccount.employee_id == employee.id,
                        EmployeeBankAccount.active.is_(True),
                        EmployeeBankAccount.is_primary.is_(True),
                    )
                )
                if ifsc is None:
                    row.notes.append("no bank account in Ask Miraa")
                elif ifsc.upper() != row.ifsc:
                    row.notes.append(f"IFSC {row.ifsc} in the sheet, {ifsc} in Ask Miraa")
                live_name = " ".join(filter(None, [employee.first_name, employee.last_name]))
                if (row.name.lower().split() or [""])[0] != (live_name.lower().split() or [""])[0]:
                    row.notes.append(f"named '{row.name}' in the sheet, '{live_name}' here")
                if row.paid_on is not None:
                    if row.code in references:
                        row.reference = references[row.code]
                    else:
                        row.notes.append(
                            f"sheet says paid {row.paid_on:%d %b %Y} but no bank reference "
                            "was given: imported as approved, not paid"
                        )
            unknown = set(references) - {r.code for r in rows if r.paid_on is not None}
            for code in sorted(unknown):
                errors.append(f"--paid {code}: no row in the sheet is marked paid for this code.")

            print(f"\n{'Code':<10} {'Name in Ask Miraa':<28} {'Last day':<11} {'Net':>12}  Outcome")
            for row in rows:
                employee = row.employee
                name = (
                    " ".join(filter(None, [employee.first_name, employee.last_name]))
                    if employee
                    else "?"
                )
                outcome = (
                    f"paid {row.paid_on:%d %b %Y} ref {row.reference}"
                    if row.reference
                    else "approved, payment pending"
                )
                print(
                    f"{row.code:<10} {name[:28]:<28} {row.last_day.isoformat():<11} "
                    f"{row.net:>12,}  {outcome}"
                )
                for note in row.notes:
                    print(f"{'':<10} note: {note}")
            total = sum((r.net for r in rows), Decimal(0))
            paid = sum((r.net for r in rows if r.reference), Decimal(0))
            print(f"\nTotal {total:,}; paid {paid:,}; payment pending {total - paid:,}")

            if errors:
                print("\nNOT IMPORTED. Errors:")
                for error in errors:
                    print("  ERROR", error)
                await session.rollback()
                return 1

            now = datetime.now(UTC)
            for row in rows:
                await _write(session, user, row, exit_type=exit_type, source=path.name, now=now)

            if args.apply:
                await session.commit()
                print(f"\nSaved: {len(rows)} exit records and settlements.")
            else:
                await session.rollback()
                print(
                    f"\nDry run: {len(rows)} exit records and settlements were written and "
                    "rolled back; nothing saved. Add --apply."
                )
    finally:
        await db.dispose()
    return 0


async def _write(
    session: AsyncSession,
    user: User,
    row: Row,
    *,
    exit_type: ExitType,
    source: str,
    now: datetime,
) -> None:
    employee = row.employee
    assert employee is not None
    month = f"{row.month:%b %Y}" if row.month else "the final month"
    record = ExitRecord(
        id=uuid.uuid4(),
        tenant_id=user.tenant_id,
        employee_id=employee.id,
        exit_type=exit_type,
        status=ExitStatus.SETTLED,
        resignation_date=row.last_day,
        requested_last_working_day=row.last_day,
        approved_last_working_day=row.last_day,
        notice_period_days=0,
        notice_shortfall_days=0,
        reason=(
            f"Full and final imported from HR's sheet '{source}' on "
            f"{now.astimezone(IST):%d %b %Y}. "
            "The sheet has no resignation date or notice period, so the last working day "
            "stands in for the resignation date."
        ),
        initiated_by_employee=False,
        accepted_at=now,
        accepted_by_user_id=user.id,
        access_revoked_at=now,
    )
    session.add(record)
    await session.flush()

    result = engine.compute_settlement(
        engine.SettlementInput(
            agreed_net=row.net,
            agreed_net_basis=(
                f"Net bank transfer for {month} on HR's full and final sheet ('{source}'). "
                "The split into salary, leave encashment and other heads was not recorded "
                "in Ask Miraa."
            ),
        )
    )
    paid = row.reference is not None
    approved_at = _ist_midnight(row.paid_on) if row.paid_on is not None else now
    settlement = Settlement(
        id=uuid.uuid4(),
        tenant_id=user.tenant_id,
        exit_record_id=record.id,
        employee_id=employee.id,
        status=SettlementStatus.PAID if paid else SettlementStatus.APPROVED,
        total_earnings=result.total_earnings,
        total_recoveries=result.total_recoveries,
        total_tax=result.total_tax,
        net_amount=result.net_amount,
        tax_working={},
        computed_at=now,
        approved_by_user_id=user.id,
        approved_at=approved_at,
        paid_on=row.paid_on if paid else None,
        payment_reference=row.reference if paid else None,
        paid_by_user_id=user.id if paid else None,
        paid_at=now if paid else None,
    )
    session.add(settlement)
    await session.flush()
    for line in result.lines:
        session.add(
            SettlementLine(
                tenant_id=user.tenant_id,
                settlement_id=settlement.id,
                line_type=line.line_type,
                code=line.code,
                label=line.label,
                amount=line.amount,
                basis=line.basis,
                source="hr_sheet",
                display_order=line.display_order,
            )
        )
    # The exit type is the one change to the employee row (as revoking access
    # would record it); status, date of exit and is_active are already right.
    await session.execute(
        update(Employee)
        .where(Employee.tenant_id == user.tenant_id, Employee.id == employee.id)
        .values(exit_type=exit_type.value)
        .execution_options(synchronize_session=False)
    )
    await session.flush()

    imported = {"source": "import", "file": source, "sheet_row": row.line}
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        actor=user,
        action=AuditAction.CREATE,
        entity_type="exit_record",
        entity_id=record.id,
        summary=(
            f"Imported a {exit_type.word} exit for {employee.employee_code} from HR's full and "
            f"final sheet: last working day {row.last_day}, access already revoked"
        ),
        changes={**imported, "exit_type": exit_type.value, "last_working_day": str(row.last_day)},
    )
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        actor=user,
        action=AuditAction.CREATE,
        entity_type="settlement",
        entity_id=settlement.id,
        summary=(
            f"Imported the settlement from HR's full and final sheet: net {result.net_amount} "
            "as one agreed line"
        ),
        changes={**imported, "net_amount": str(result.net_amount), "line_count": 1},
    )
    await audit.record(
        session,
        tenant_id=user.tenant_id,
        actor=user,
        action=AuditAction.APPROVE,
        entity_type="settlement",
        entity_id=settlement.id,
        summary=(
            f"Approved a settlement of {result.net_amount} for payment (imported; HR's sheet "
            f"says '{row.status_text}')"
        ),
        changes={
            **imported,
            "net_amount": str(result.net_amount),
            "approved_at": approved_at.isoformat(),
        },
    )
    if paid:
        await audit.record(
            session,
            tenant_id=user.tenant_id,
            actor=user,
            action=AuditAction.UPDATE,
            entity_type="settlement",
            entity_id=settlement.id,
            summary=(
                f"Recorded payment of the settlement: {result.net_amount} on "
                f"{row.paid_on.isoformat()}, reference {row.reference} (imported)"
            ),
            changes={
                **imported,
                "status": SettlementStatus.PAID.value,
                "paid_on": row.paid_on.isoformat(),
                "payment_reference": row.reference,
            },
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", required=True, help="workspace address (slug)")
    parser.add_argument("--file", required=True, help="HR's F&F sheet (.xlsx)")
    parser.add_argument("--as", dest="actor", required=True, help="admin login email to act as")
    parser.add_argument(
        "--exit-type",
        default=ExitType.RESIGNATION.value,
        choices=[t.value for t in ExitType],
        help="exit type for every row (the sheet has none); default resignation",
    )
    parser.add_argument(
        "--paid",
        action="append",
        metavar="CODE=REFERENCE",
        help="bank reference (UTR) for a row the sheet marks paid; repeat per row",
    )
    parser.add_argument("--apply", action="store_true", help="save; without it, a dry run")
    sys.exit(asyncio.run(main(parser.parse_args())))
