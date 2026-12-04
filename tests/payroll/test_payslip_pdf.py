"""The payslip PDF: what is on the page, and that it adds up."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.services.payroll.payslip_pdf import (
    PayslipMismatchError,
    build_payslip_document,
    mask_identifier,
    payslip_html,
    render_payslip_pdf,
)

LINES = [
    {"code": "BASIC", "name": "Basic", "type": "earning", "amount": "40000.00"},
    {"code": "SPECIAL", "name": "Special allowance", "type": "earning", "amount": "60000.00"},
    {
        "code": "PF_EMPLOYEE",
        "name": "Provident Fund (employee)",
        "type": "deduction",
        "amount": "1800.00",
    },
    {
        "code": "PF_EMPLOYER",
        "name": "Provident Fund (employer)",
        "type": "employer_contribution",
        "amount": "1800.00",
    },
    {"code": "PT", "name": "Professional Tax", "type": "deduction", "amount": "200.00"},
]
INPUTS = [
    {
        "code": "EXPENSE_REIMB",
        "name": "Expense reimbursement: Taxi",
        "kind": "reimbursement",
        "amount": "1250.00",
        "skipped": False,
    },
    {
        "code": "LOAN_EMI",
        "name": "Salary advance instalment",
        "kind": "recovery",
        "amount": "1000.00",
        "skipped": False,
    },
    {
        "code": "ADVANCE_RECOVERY",
        "name": "Travel advance recovery",
        "kind": "recovery",
        "amount": "0.00",
        "skipped": True,
    },
    {
        "code": "REWARD_PERQUISITE",
        "name": "Reward perquisite (non-cash)",
        "kind": "perquisite",
        "amount": "500.00",
        "skipped": False,
    },
]


def document(**overrides):
    values = dict(
        company_name="Acme <Technologies> Pvt Ltd",
        company_address="12 MG Road, Bengaluru",
        period_year=2026,
        period_month=9,
        employee_name="Meera Iyer",
        employee_code="DEMO005",
        designation="Engineer",
        date_of_joining=date(2026, 9, 15),
        pan="ABCDE1234F",
        uan="100200300400",
        payment_date=date(2026, 9, 30),
        working_days="30",
        paid_days="16",
        lop_days="0",
        not_employed_days="14",
        line_items=LINES,
        input_lines=INPUTS,
        tds="10000.00",
        gross_earnings="100000.00",
        other_earnings="1250.00",
        total_deductions="13000.00",
        net_pay="88250.00",
    )
    values.update(overrides)
    return build_payslip_document(**values)


def test_the_page_adds_up_to_the_payslip() -> None:
    doc = document()
    assert doc.total_earnings == Decimal("101250.00")
    assert doc.total_deductions == Decimal("13000.00")
    assert doc.net_pay == Decimal("88250.00")
    assert ("Income tax (TDS)", Decimal("10000.00")) in doc.deductions
    assert ("Expense reimbursement: Taxi", Decimal("1250.00")) in doc.earnings
    # A skipped recovery took nothing and is not a deduction line.
    assert all("Travel advance" not in name for name, _ in doc.deductions)
    assert doc.employer_contributions == [("Provident Fund (employer)", Decimal("1800.00"))]
    assert doc.perquisites == [("Reward perquisite (non-cash)", Decimal("500.00"))]


def test_a_payslip_that_does_not_add_up_is_not_rendered() -> None:
    with pytest.raises(PayslipMismatchError):
        document(net_pay="90000.00")


def test_mask_identifier_still_keeps_the_last_four() -> None:
    assert mask_identifier("ABCDE1234F") == "XXXXXX234F"
    assert mask_identifier("100200300400") == "XXXXXXXX0400"
    assert mask_identifier(None) is None
    assert mask_identifier("  ") is None


def test_the_payslip_prints_pan_and_uan_in_full() -> None:
    doc = document()
    assert (doc.pan, doc.uan) == ("ABCDE1234F", "100200300400")
    page = payslip_html(doc)
    assert "ABCDE1234F" in page and "100200300400" in page
    assert "XXXXXX" not in page


def test_the_page_is_factohrs_salary_slip_and_escapes_what_it_prints() -> None:
    """The layout the user asked for on 2026-11-03: their old factoHR payslip."""
    page = payslip_html(
        document(
            pf_number="PYKRP00536030000010667",
            bank_name="HSBC BANK",
            bank_account="074112855006",
            department="IT",
            payment_mode="NEFT",
        )
    )
    assert "ACME &lt;TECHNOLOGIES&gt; PVT LTD" in page  # the name in capitals, escaped
    assert "<Technologies>" not in page
    assert "SALARY SLIP FOR THE MONTH OF SEP-26" in page
    for label, value in (
        ("Employee Name", "Meera Iyer"),
        ("Employee Code", "DEMO005"),
        ("Designation", "Engineer"),
        ("Department", "IT"),
        ("DOJ", "15-09-2026"),
        ("PAN", "ABCDE1234F"),
        ("PF A/c No", "PYKRP00536030000010667"),
        ("UAN", "100200300400"),
        ("Bank Name", "HSBC BANK"),
        ("Bank A/c No", "074112855006"),
        ("Payable Days", "30.0"),
        ("Net Paid Days", "16.00"),
    ):
        assert f">{label}</td>" in page and f": {value}</td>" in page, label
    for heading in ("EARNINGS", "Actual", "Arrears", "Amount", "DEDUCTIONS"):
        assert heading in page
    assert "Gross Earnings" in page and "Total Deductions" in page
    assert "INR Eighty Eight Thousand Two Hundred Fifty Only" in page
    assert "Mode of Payment : NEFT" in page
    assert "*This is a system generated payslip and does not require" in page
    # Names print in capitals, as factoHR's did.
    assert "EXPENSE REIMBURSEMENT: TAXI" in page and "INCOME TAX (TDS)" in page


def test_actual_is_the_full_month_rate_and_arrears_have_their_column() -> None:
    doc = document(
        monthly_rates={"BASIC": "75000.00", "SPECIAL": "112500.00"},
        input_lines=[
            *INPUTS,
            {
                "provider": "arrears",
                "code": "ARREARS",
                "name": "Salary arrears",
                "kind": "earning",
                "amount": "500.00",
                "skipped": False,
            },
        ],
        other_earnings="1750.00",
        net_pay="88750.00",
    )
    rows = {row.name: row for row in doc.earning_rows}
    assert (rows["Basic"].actual, rows["Basic"].amount) == (
        Decimal("75000.00"),
        Decimal("40000.00"),
    )
    assert rows["Salary arrears"].arrears == Decimal("500.00")
    assert rows["Salary arrears"].actual is None
    assert doc.total_actual == Decimal("187500.00")
    assert doc.total_arrears == Decimal("500.00")
    assert doc.total_earnings == Decimal("101750.00")


def test_an_imported_month_reads_its_rate_from_the_register_row() -> None:
    """factoHR's register holds each component twice: the rate, then what was earned."""
    from app.services.payroll.payslip_pdf import register_value

    details = {
        "cells": {
            "Basic Salary (Q)": "25833",
            "Basic Salary (V)": "23250",
            "Designation (E)": "Senior Software Engineer",
            "Department (F)": "IT",
        }
    }
    line = {
        "code": "BASIC",
        "name": "BASIC SALARY",
        "type": "earning",
        "amount": "23250",
        "source": {"column": "V", "header": "Basic Salary", "raw": "23250"},
    }
    doc = document(
        line_items=[line],
        input_lines=[],
        tds="0",
        gross_earnings="23250",
        other_earnings="0",
        total_deductions="0",
        net_pay="23250",
        import_details=details,
    )
    assert doc.earning_rows[0].actual == Decimal("25833")
    assert register_value(details, "Designation") == "Senior Software Engineer"
    assert register_value(details, "department") == "IT"
    assert register_value(details, "Grade") is None


def test_it_renders_to_a_pdf_with_the_rupee_sign_and_a_logo() -> None:
    import io

    from PIL import Image
    from pypdf import PdfReader

    logo = io.BytesIO()
    Image.new("RGBA", (600, 200), (0, 120, 200, 0)).save(logo, format="PNG")
    data = render_payslip_pdf(document(logo=logo.getvalue()))
    assert data[:5] == b"%PDF-"
    page = PdfReader(io.BytesIO(data)).pages[0]
    text = page.extract_text()
    assert "₹" in text  # ₹, from the bundled glyph
    assert "SALARY SLIP FOR THE MONTH OF SEP-26" in text
    assert len(page.images) == 1
    # Small enough for a year of payslips in one ZIP.
    assert len(data) < 60_000


def test_a_logo_that_is_not_an_image_is_left_out() -> None:
    data = render_payslip_pdf(document(logo=b"not an image"))
    assert data[:5] == b"%PDF-"


def test_a_person_on_several_register_rows_gets_the_main_rows_rate() -> None:
    """A main row and an arrears row: the line's source is a list, and the
    cells live per row. The rate is the main row's; nothing crashes."""
    details = {
        "cells": {},
        "row_details": [
            {
                "file": "Sep.xlsx",
                "sheet": "Arrears",
                "row": 9,
                "kind": "arrears",
                "cells": {
                    "Basic Salary (Q)": "0",
                    "Basic Salary (V)": "1000",
                    "Designation (E)": "",
                },
            },
            {
                "file": "Sep.xlsx",
                "sheet": "Salary Register",
                "row": 4,
                "kind": "main",
                "cells": {
                    "Basic Salary (Q)": "25833",
                    "Basic Salary (V)": "23250",
                    "Designation (E)": "Senior Software Engineer",
                },
            },
        ],
    }
    line = {
        "code": "BASIC",
        "name": "BASIC SALARY",
        "type": "earning",
        "amount": "24250",
        "source": [
            {
                "file": "Sep.xlsx",
                "sheet": "Salary Register",
                "row": 4,
                "column": "V",
                "header": "Basic Salary",
                "raw": "23250",
            },
            {
                "file": "Sep.xlsx",
                "sheet": "Arrears",
                "row": 9,
                "column": "V",
                "header": "Basic Salary",
                "raw": "1000",
            },
        ],
    }
    from app.services.payroll.payslip_pdf import register_value

    doc = document(
        line_items=[line],
        input_lines=[],
        tds="0",
        gross_earnings="24250",
        other_earnings="0",
        total_deductions="0",
        net_pay="24250",
        import_details=details,
    )
    assert doc.earning_rows[0].actual == Decimal("25833")
    assert register_value(details, "Designation") == "Senior Software Engineer"
    # Neither an odd source nor odd details stops the payslip.
    odd = dict(line, source="not a dict")
    assert (
        document(
            line_items=[odd],
            input_lines=[],
            tds="0",
            gross_earnings="24250",
            other_earnings="0",
            total_deductions="0",
            net_pay="24250",
            import_details=["x"],
        )
        .earning_rows[0]
        .actual
        is None
    )


def test_without_a_rate_on_record_a_full_month_shows_what_was_paid() -> None:
    """factoHR's 2023 registers had only the paid column. Full month: the rate is
    what was paid. Part month: left blank, never guessed."""
    line = {
        "code": "BASIC",
        "name": "BASIC SALARY",
        "type": "earning",
        "amount": "28192",
        "source": {"column": "M", "header": "BASIC SALARY", "raw": "28192"},
    }
    details = {"cells": {"BASIC SALARY (M)": "28192"}}
    kwargs = dict(
        line_items=[line],
        input_lines=[],
        tds="0",
        gross_earnings="28192",
        other_earnings="0",
        total_deductions="0",
        net_pay="28192",
        import_details=details,
    )
    full = document(working_days="30", paid_days="30", not_employed_days="0", **kwargs)
    assert full.earning_rows[0].actual == Decimal("28192")
    part = document(working_days="30", paid_days="27", not_employed_days="0", **kwargs)
    assert part.earning_rows[0].actual is None


def test_the_pay_table_keeps_its_columns_in_the_rendered_pdf() -> None:
    """Read back where each value was drawn. On xhtml2pdf 0.2.17 a <th> header
    row lost its widths and the columns collapsed into each other: the amounts
    ran into the deductions ("23,250.00239.00INSURANCE"). Passing in the HTML
    proved nothing; this checks the PDF."""
    import io

    from pypdf import PdfReader

    data = render_payslip_pdf(document(monthly_rates={"BASIC": "75000.00", "SPECIAL": "112500.00"}))
    page = PdfReader(io.BytesIO(data)).pages[0]
    drawn: dict[str, tuple[float, float]] = {}

    def visit(text, cm, tm, _font, _size) -> None:
        if text.strip():
            x = cm[0] * tm[4] + cm[2] * tm[5] + cm[4]
            y = cm[1] * tm[4] + cm[3] * tm[5] + cm[5]
            drawn.setdefault(text.strip(), (x, y))

    page.extract_text(visitor_text=visit)
    # The page's margins (1.1 cm left, 0.9 cm right) and the six columns' shares.
    left = 1.1 / 2.54 * 72
    usable = float(page.mediabox.width) - left - 0.9 / 2.54 * 72
    edges = [left]
    for share in (0.26, 0.11, 0.11, 0.11, 0.29, 0.12):
        edges.append(edges[-1] + usable * share)

    def column(text: str) -> int:
        x = drawn[text][0]
        return next(i for i in range(6) if edges[i] - 1 <= x < edges[i + 1])

    assert column("EARNINGS") == 0 and column("DEDUCTIONS") == 4
    assert column("Actual") == 1 and column("Arrears") == 2
    assert [column(t) for t in ("BASIC", "75,000.00", "40,000.00")] == [0, 1, 3]
    assert [column(t) for t in ("PROVIDENT FUND (EMPLOYEE)", "1,800.00")] == [4, 5]
    # One row: the earning and the deduction beside it share a line.
    assert abs(drawn["BASIC"][1] - drawn["PROVIDENT FUND (EMPLOYEE)"][1]) < 2


def test_the_pdf_libraries_are_the_ones_the_server_installs() -> None:
    """The payslip is laid out by xhtml2pdf and reportlab, and their versions
    change how it looks. requirements.txt pins what the server installs; a
    machine running other versions tests a different page."""
    import importlib.metadata
    import re
    from pathlib import Path

    pins = dict(
        re.findall(
            r"^(xhtml2pdf|reportlab|pillow|svglib|pypdf)==(\S+)",
            (Path(__file__).resolve().parents[2] / "requirements.txt").read_text(),
            flags=re.MULTILINE | re.IGNORECASE,
        )
    )
    assert set(pins) == {"xhtml2pdf", "reportlab", "pillow", "svglib", "pypdf"}
    installed = {name: importlib.metadata.version(name) for name in pins}
    assert installed == pins, (
        f"Installed {installed}, requirements.txt pins {pins}. Run "
        "`pip install -r requirements.txt` so you test what the server renders."
    )


def test_a_semi_transparent_logo_prints_at_full_strength() -> None:
    """A logo saved at 40% opacity all over printed washed out on white."""
    import base64
    import io

    from PIL import Image

    from app.services.payroll.payslip_pdf import _print_logo

    logo = io.BytesIO()
    Image.new("RGBA", (300, 100), (20, 40, 60, 100)).save(logo, format="PNG")
    uri, _width, _height = _print_logo(logo.getvalue())
    printed = Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))).convert("RGB")
    assert printed.getpixel((150, 50)) == (20, 40, 60)


def test_an_imported_month_shows_its_registers_rate_not_a_later_revision() -> None:
    """A revision set up later and dated back must not stand in for the month's own rate."""
    details = {"cells": {"Basic Salary (J)": "25000", "Basic Salary (P)": "25000"}}
    line = {
        "code": "BASIC",
        "name": "BASIC SALARY",
        "type": "earning",
        "amount": "25000",
        "source": {"column": "P", "header": "Basic Salary", "raw": "25000"},
    }
    doc = document(
        line_items=[line],
        input_lines=[],
        tds="0",
        gross_earnings="25000",
        other_earnings="0",
        total_deductions="0",
        net_pay="25000",
        working_days="31",
        paid_days="31",
        not_employed_days="0",
        import_details=details,
        monthly_rates={"BASIC": "32000.00"},
    )
    assert doc.earning_rows[0].actual == Decimal("25000")


def test_a_sheets_gross_line_reads_the_rate_it_points_at() -> None:
    """Gross-only sheets: the Actual column is the Gross Salary rate, even in a part month."""
    line = {
        "code": "GROSS",
        "name": "GROSS SALARY",
        "type": "earning",
        "amount": "64000",
        "source": {
            "column": "L",
            "header": "Earning Salary",
            "raw": "64000",
            "rate": {"column": "F", "header": "Gross Salary", "raw": "120000"},
        },
    }
    doc = document(
        line_items=[line],
        input_lines=[],
        tds="12000",
        gross_earnings="64000",
        other_earnings="0",
        total_deductions="12000",
        net_pay="52000",
        working_days="31",
        paid_days="17",
        not_employed_days="14",
        import_details={"cells": {"Gross Salary (F)": "120000", "Earning Salary (L)": "64000"}},
    )
    assert doc.earning_rows[0].actual == Decimal("120000")
    broken = {**line, "source": {**line["source"], "rate": {"raw": "n/a"}}}
    assert (
        document(
            line_items=[broken],
            input_lines=[],
            tds="12000",
            gross_earnings="64000",
            other_earnings="0",
            total_deductions="12000",
            net_pay="52000",
            working_days="31",
            paid_days="17",
            import_details={},
        )
        .earning_rows[0]
        .actual
        is None
    )
