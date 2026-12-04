"""factoHR payslip figures from register rows. Pure: no database.

Gates:
  * Lines come in register order, zero lines left out, TDS never a line.
  * The register's net, adjustment and rounding reach the paid amount through
    lines of their own; what is left over may only be paisa rounding.
  * A row that cannot be made to add up, and a payslip the PDF would refuse,
    are errors (the import does not run while any remains).
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import date
from decimal import Decimal

from app.models.employee import EmploymentStatus
from app.services.payroll import history_import
from app.services.payroll.history_parse import RegisterRow, parse_register
from tests.payroll.payroll_history_books import FEB25, FNF, Sheet, book, person

D = Decimal


def _person(code: str = "CHD24-600") -> history_import.Person:
    return history_import.Person(
        id=uuid.uuid4(),
        code=code,
        name="Test Person",
        first_last="Test Person",
        status=EmploymentStatus.ACTIVE,
        joined=date(2024, 1, 1),
        exited=None,
        legal_entity_id=None,
        project_id=None,
    )


def _rows(**cells):
    row = person("CHD24-600", "Test Person", date(2024, 1, 1), ctc=30000, basic=12000, hra=4800,
                 special=10000, bonus=1000, workable=28, whole=True, tds=500, esi=0, **cells)
    sheet = Sheet("External", FEB25, [row], above=[["Salary Register  FEB- 2025"], None])
    return parse_register("Final Consolidated Salary Register Feb-2025.xlsx", book([sheet])).rows


def _slip(rows, issues):
    return history_import._build_payslip(
        _person(), rows, 2025, 2, projects={}, unmatched_accounts=Counter(), issues=issues
    )


def test_lines_follow_the_register_and_tds_is_only_the_payslip_tds() -> None:
    issues: list = []
    slip = _slip(_rows(), issues)
    assert [line["code"] for line in slip.line_items] == [
        "BASIC", "HRA", "SPECIAL", "BONUS", "PF_EMPLOYEE", "INSURANCE", "PT", "PF_EMPLOYER",
        "GRATUITY_PROVISION",
    ]
    assert slip.tds == D("500.00")
    assert slip.gross_earnings == D("27800.00")
    assert slip.total_deductions == D("1440") + D("239") + D("200") + D("500")
    assert slip.net_pay == slip.gross_earnings - slip.total_deductions
    assert slip.employer_cost == slip.gross_earnings + D("1560") + _q(D(12000) / 26 * 15 / 12)
    assert slip.input_lines == [] and not issues
    line = slip.line_items[0]
    assert line["source"] == {"column": "T", "header": "BASIC SALARY", "raw": "12000"}
    assert line["basis"] == (
        "As paid in factoHR — Feb 2025 register, Final Consolidated Salary Register "
        "Feb-2025.xlsx, row 4"
    )
    assert slip.pf_wage_base == D("12000.00") and slip.esi_wage_base == D("0.00")


def _q(value: Decimal) -> Decimal:
    return value.quantize(D("0.01"))


def test_a_hand_set_net_is_a_net_diff_line_and_the_bank_follows() -> None:
    issues: list = []
    rows = _rows(net=20000, bank=20000, rounded=20000)
    slip = _slip(rows, issues)
    lines = {line["code"]: D(line["amount"]) for line in slip.input_lines}
    assert lines == {"NET_DIFF": D("20000") - (slip.gross_earnings - slip.total_deductions)}
    assert slip.net_pay == D("20000.00") and not issues
    assert slip.input_lines[0]["taxable_amount"] == "0.00"


def test_a_row_that_cannot_reach_the_paid_amount_is_an_error(monkeypatch) -> None:
    # With the net check switched off, a net set 5 rupees off by hand has
    # nothing to explain it: more than paisa rounding is left over.
    monkeypatch.setattr(history_import, "_CELL_TOLERANCE", D("10"))
    issues: list = []
    base = _rows()[0]
    rows = _rows(net=base.net_salary + 5, bank=base.net_salary + 5,
                 rounded=base.net_salary + 5)
    slip = _slip(rows, issues)
    assert [i.category for i in issues] == ["row_does_not_add_up"]
    assert {line["code"] for line in slip.input_lines} == {"PAISA_ROUNDING"}


def test_a_payslip_the_pdf_would_refuse_is_an_error() -> None:
    issues: list = []
    slip = _slip(_rows(), issues)
    slip.net_pay += D("1.00")
    history_import._pdf_check(slip, "Acme", issues)
    assert [i.category for i in issues] == ["pdf_check"]


def test_an_fnf_row_without_a_divisor_works_on_paid_days() -> None:
    ff = person("CHD24-600", "Test Person", date(2024, 1, 1), ctc=18000, basic=7200, hra=2880,
                special=5510, bonus=600, worked=10)
    rows = parse_register(
        "Final Consolidated Salary Register Feb-2025.xlsx",
        book([
            Sheet("External", FEB25, [], above=[["Salary Register  FEB- 2025"], None]),
            Sheet("F&F", FNF, [ff], above=[None]),
        ]),
    ).rows
    issues: list = []
    slip = _slip(rows, issues)
    assert slip.working_days == D("10.00") and slip.paid_days == D("10.00")
    assert slip.not_employed_days == D("0.00")
    assert slip.kind == "fnf"


# ── Hand-made payroll sheets (another source than factoHR) ─────────────────

SHEETS = history_import.Source(
    name="ArtBox payroll sheets",
    register="ArtBox payroll sheet",
    registers="ArtBox payroll sheets",
    month_file="payroll sheet",
    people_record="AskMiraa",
)


def _sheet_row(columns: dict[str, tuple[str, str]], **figures) -> RegisterRow:
    """A row of a sheet that pays one gross figure, as a sheet reader builds it."""
    earned = {"gross": figures.pop("earned_gross")} if "earned_gross" in figures else {}
    row = RegisterRow(
        file="ArtBox Payroll Sheet Feb-2025.xlsx", sheet="Sheet1", row=11, kind="main",
        hidden=False, code="AB9001", name="Test Person", earned=earned, columns=columns,
        **figures,
    )
    row.raw = {k: str(v) for k, v in figures.items() if isinstance(v, Decimal)}
    return row


GROSS_ONLY = {
    "actual_gross": ("F", "Gross Salary"),
    "earned_gross": ("L", "Earning Salary"),
    "advance_recovery": ("I", "Advance Salary Deduction"),
    "tds": ("J", "TDS"),
    "overtime": ("K", "OT"),
    "net_salary": ("M", "Net Payable"),
}


def _sheet_slip(row: RegisterRow, issues: list):
    return history_import._build_payslip(
        _person("AB9001"), [row], 2025, 2, projects={}, unmatched_accounts=Counter(),
        issues=issues, source=SHEETS,
    )


def test_a_sheet_without_a_breakup_pays_one_gross_line_and_its_overtime() -> None:
    issues: list = []
    row = _sheet_row(GROSS_ONLY, earned_gross=D("24000"), overtime=D("1000"),
                     advance_recovery=D("0"), tds=D("0"), net_salary=D("25000"),
                     workable_days=D("28"), days_worked=D("25.25"))
    slip = _sheet_slip(row, issues)
    assert [(line["code"], line["name"], line["amount"]) for line in slip.line_items] == [
        ("GROSS", "GROSS SALARY", "24000.00"), ("OVERTIME", "Overtime", "1000.00"),
    ]
    assert slip.gross_earnings == D("25000.00") and slip.net_pay == D("25000.00")
    assert slip.input_lines == [] and not issues
    assert slip.line_items[1]["source"] == {"column": "K", "header": "OT", "raw": "1000"}
    assert slip.line_items[0]["basis"] == (
        "As paid in ArtBox payroll sheets — Feb 2025 payroll sheet, "
        "ArtBox Payroll Sheet Feb-2025.xlsx, row 11"
    )
    assert slip.import_details["system"] == "ArtBox payroll sheets"
    # No breakup is no salary rate: nothing is made up for the Salary master.
    assert history_import._rate(row) is None


def test_an_advance_recovered_and_tds_come_off_the_gross_line() -> None:
    issues: list = []
    row = _sheet_row(GROSS_ONLY, earned_gross=D("120000"), advance_recovery=D("5000"),
                     tds=D("10000"), overtime=D("0"), net_salary=D("105000"))
    slip = _sheet_slip(row, issues)
    assert [line["code"] for line in slip.line_items] == ["GROSS", "ADVANCE_RECOVERY"]
    assert slip.tds == D("10000.00")
    assert slip.total_deductions == D("15000.00")
    assert slip.net_pay == D("105000.00") and slip.input_lines == [] and not issues


def test_a_listed_row_paid_nothing_keeps_its_deduction_and_a_net_difference() -> None:
    # July 2026: absconded, nothing earned, Medical 239 typed, net typed 0.
    columns = {
        "earned_basic": ("P", "Basic Salary"),
        "earned_gross": ("T", "Earning Gross"),
        "medical_insurance": ("W", "Medical"),
        "total_deduction": ("Y", "Total Deduction"),
        "net_salary": ("Z", "Net Salary"),
    }
    issues: list = []
    row = _sheet_row(columns, earned_gross=D("0"), medical_insurance=D("239"),
                     total_deduction=D("239"), net_salary=D("0"))
    row.earned["basic"] = D("0")
    slip = _sheet_slip(row, issues)
    assert [line["code"] for line in slip.line_items] == ["INSURANCE"]
    assert {line["code"]: line["amount"] for line in slip.input_lines} == {"NET_DIFF": "239.00"}
    assert slip.net_pay == D("0.00") and not issues


def test_the_employer_pf_line_names_the_payroll_it_came_from() -> None:
    issues: list = []
    columns = {"earned_basic": ("P", "Basic Salary"), "earned_gross": ("T", "Earning Gross"),
               "pf_employee": ("U", "PF"), "total_deduction": ("Y", "Total Deduction"),
               "net_salary": ("Z", "Net Salary"), "bank_transfer": ("AB", "Bank Trasnfer Salary"),
               "pf_employer": ("AC", "Employer PF")}
    row = _sheet_row(columns, earned_gross=D("22000"), pf_employee=D("1800"),
                     total_deduction=D("1800"), net_salary=D("20200"),
                     bank_transfer=D("15200"), pf_employer=D("1950"))
    row.earned["basic"] = D("22000")
    slip = _sheet_slip(row, issues)
    names = {line["code"]: line["name"] for line in slip.line_items}
    assert names["PF_EMPLOYER"] == (
        "Provident fund (employer, incl. admin & EDLI as in ArtBox payroll sheets)"
    )
    # The loan instalment the sheet took between net salary and the bank.
    assert {line["code"]: line["amount"] for line in slip.input_lines} == {
        "ADJUSTMENT": "-5000.00"
    }
    assert slip.net_pay == D("15200.00") and not issues


def test_factohr_stays_the_default_source() -> None:
    slip = _slip(_rows(), [])
    assert slip.import_details["system"] == "factoHR"
    names = {line["code"]: line["name"] for line in slip.line_items}
    assert names["PF_EMPLOYER"] == "Provident fund (employer, incl. admin & EDLI as in factoHR)"


def test_a_gross_only_line_points_at_the_sheets_full_month_rate() -> None:
    """The payslip's Actual column needs the Gross Salary rate beside the earned figure."""
    issues: list = []
    row = _sheet_row(GROSS_ONLY, earned_gross=D("26500"), tds=D("0"), net_salary=D("26500"),
                     workable_days=D("31"), days_worked=D("29.5"))
    row.raw["actual_gross"] = "28000"
    row.raw["earned_gross"] = "26500"
    slip = _sheet_slip(row, issues)
    assert slip.line_items[0]["source"] == {
        "column": "L", "header": "Earning Salary", "raw": "26500",
        "rate": {"column": "F", "header": "Gross Salary", "raw": "28000"},
    }
    # A sheet with no rate column (Feb 2024 had Gross Salary only) points at nothing.
    bare = _sheet_row({"earned_gross": ("D", "Gross Salary"), "net_salary": ("I", "Net Payable")},
                      earned_gross=D("40000"), net_salary=D("40000"))
    assert "rate" not in _sheet_slip(bare, issues).line_items[0]["source"]
    assert not issues
