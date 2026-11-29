"""What a joining form can ask, where each answer goes, and checking the answers.

A joining form is a list of fields. A field may name a `saves_to` target from
`CATALOGUE`: its answer then fills that part of the employee record when HR
adds the person as a joiner — their name and date of birth, an address, the
salary bank account, PAN, UAN and so on. A field without one is still asked
and kept with the form for HR to read; it just goes nowhere on its own.

A target fixes the field's type (an IFSC is text checked as an IFSC, a gender
is one of three choices), so the answer always fits where it goes. The checks
that the employee record makes — a valid PAN, a six-digit PIN code, a date of
birth in the past — are made here, when the person sends the form, so they
can correct it then rather than HR finding it out later.

`DEFAULT_TEMPLATE` is the joining form every workspace starts with: CGB's own
"Employee Joining Form", field for field.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.schemas.employee_profile import PHONE, BloodGroup, EducationLevel, MaritalStatus
from app.schemas.org import INDIAN_STATE_CODES, PINCODE
from app.services import employee_identifiers as ids

__all__ = [
    "CATALOGUE",
    "DEFAULT_TEMPLATE",
    "FIELD_TYPES",
    "MAX_FILES_PER_FIELD",
    "AnswerProblems",
    "Target",
    "check_answers",
    "normalise_fields",
    "state_name",
]

FIELD_TYPES = (
    "text",
    "long_text",
    "date",
    "email",
    "phone",
    "number",
    "choice",
    "state",
    "file",
    "consent",
)
MAX_FILES_PER_FIELD = 5
MAX_FIELDS = 150
_KEY = re.compile(r"^[a-z][a-z0-9_]{0,59}$")
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
_PHONE = re.compile(PHONE)
_PINCODE = re.compile(PINCODE)
_TEXT_LIMITS = {"text": 255, "long_text": 2000, "email": 320, "phone": 32}

_STATE_NAMES = {
    "AN": "Andaman and Nicobar Islands", "AP": "Andhra Pradesh", "AR": "Arunachal Pradesh",
    "AS": "Assam", "BR": "Bihar", "CH": "Chandigarh", "CG": "Chhattisgarh", "CT": "Chhattisgarh",
    "DH": "Dadra and Nagar Haveli and Daman and Diu",
    "DN": "Dadra and Nagar Haveli and Daman and Diu", "DD": "Daman and Diu", "DL": "Delhi",
    "GA": "Goa", "GJ": "Gujarat", "HR": "Haryana", "HP": "Himachal Pradesh",
    "JK": "Jammu and Kashmir", "JH": "Jharkhand", "KA": "Karnataka", "KL": "Kerala",
    "LA": "Ladakh", "LD": "Lakshadweep", "MP": "Madhya Pradesh", "MH": "Maharashtra",
    "MN": "Manipur", "ML": "Meghalaya", "MZ": "Mizoram", "NL": "Nagaland", "OD": "Odisha",
    "OR": "Odisha", "PY": "Puducherry", "PB": "Punjab", "RJ": "Rajasthan", "SK": "Sikkim",
    "TN": "Tamil Nadu", "TG": "Telangana", "TS": "Telangana", "TR": "Tripura",
    "UK": "Uttarakhand", "UT": "Uttarakhand", "UP": "Uttar Pradesh", "WB": "West Bengal",
}  # fmt: skip


def state_name(code: str | None) -> str:
    return _STATE_NAMES.get((code or "").upper(), code or "")


# ── Where an answer can go ─────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Target:
    key: str
    label: str
    group: str
    type: str
    #: For a choice: what the person picks from, and the record's value for each.
    choices: tuple[tuple[str, str], ...] = ()
    #: An extra check on top of the type's own (PAN, IFSC, PIN code…).
    check: Any = None
    #: Several fields may fill it (documents); otherwise one field per target.
    many: bool = False

    @property
    def options(self) -> list[str]:
        return [label for label, _ in self.choices]

    def value_of(self, label: str) -> str:
        return dict(self.choices).get(label, label)


def _pincode(value: str) -> str:
    if not _PINCODE.match(value):
        raise ValueError("Enter a six-digit PIN code.")
    return value


def _identifier(check):
    def run(value: str) -> str:
        try:
            return check(value)
        except ids.IdentifierError as exc:
            raise ValueError(str(exc)) from exc

    return run


_GENDERS = (("Male", "male"), ("Female", "female"), ("Other", "non_binary"))
_MARITAL = tuple((m.value.capitalize(), m.value) for m in MaritalStatus if m.value != "undisclosed")
_BLOOD = tuple((b, b) for b in BloodGroup.__args__)  # type: ignore[attr-defined]
_LEVELS = (
    ("10th (Secondary)", EducationLevel.SECONDARY.value),
    ("12th (Higher secondary)", EducationLevel.HIGHER_SECONDARY.value),
    ("Diploma", EducationLevel.DIPLOMA.value),
    ("Graduate", EducationLevel.GRADUATE.value),
    ("Post graduate", EducationLevel.POSTGRADUATE.value),
    ("Doctorate", EducationLevel.DOCTORATE.value),
    ("Certification", EducationLevel.CERTIFICATION.value),
    ("Other", EducationLevel.OTHER.value),
)
_RELATIONSHIPS = (
    ("Father", "father"),
    ("Mother", "mother"),
    ("Spouse", "spouse"),
    ("Sibling", "sibling"),
    ("Child", "child"),
    ("Friend", "friend"),
    ("Other", "other"),
)
_DOCUMENTS = (
    ("id_proof", "Identity proof"),
    ("address_proof", "Address proof"),
    ("education", "Education"),
    ("experience", "Previous employment"),
    ("offer_letter", "Offer letter"),
    ("payslip", "Payslips"),
    ("tax", "Tax"),
    ("bank", "Bank proof"),
    ("medical", "Medical"),
    ("other", "Other document"),
)


def _address(prefix: str, label: str) -> list[Target]:
    group = f"{label} address"
    return [
        Target(f"{prefix}.line1", f"{label} address — street", group, "long_text"),
        Target(f"{prefix}.city", f"{label} address — city", group, "text"),
        Target(f"{prefix}.state", f"{label} address — state", group, "state"),
        Target(f"{prefix}.pincode", f"{label} address — PIN code", group, "text", check=_pincode),
    ]


_TARGETS: list[Target] = [
    Target("full_name", "Full name (first and last)", "Basic details", "text"),
    Target("first_name", "First name", "Basic details", "text"),
    Target("last_name", "Last name", "Basic details", "text"),
    Target("date_of_birth", "Date of birth", "Basic details", "date"),
    Target("gender", "Gender", "Basic details", "choice", choices=_GENDERS),
    Target("phone", "Mobile number", "Basic details", "phone"),
    Target("personal_email", "Personal email", "Basic details", "email"),
    Target("father_name", "Father's name", "Personal details", "text"),
    Target("mother_name", "Mother's name", "Personal details", "text"),
    Target("spouse_name", "Spouse's name", "Personal details", "text"),
    Target("marital_status", "Marital status", "Personal details", "choice", choices=_MARITAL),
    Target("blood_group", "Blood group", "Personal details", "choice", choices=_BLOOD),
    Target("nationality", "Nationality", "Personal details", "text"),
    Target("alternate_phone", "Alternate phone", "Personal details", "phone"),
    *_address("permanent_address", "Permanent"),
    *_address("current_address", "Current"),
    Target("emergency_contact.name", "Emergency contact — name", "Emergency contact", "text"),
    Target("emergency_contact.phone", "Emergency contact — phone", "Emergency contact", "phone"),
    Target(
        "emergency_contact.relationship",
        "Emergency contact — relationship",
        "Emergency contact",
        "choice",
        choices=_RELATIONSHIPS,
    ),
    Target("education.qualification", "Highest qualification", "Education", "text"),
    Target("education.level", "Education level", "Education", "choice", choices=_LEVELS),
    Target("education.specialisation", "Specialisation", "Education", "text"),
    Target("education.institution", "College or university", "Education", "text"),
    Target("education.year", "Year of passing", "Education", "text"),
    Target("previous_employment.employer", "Last employer", "Previous employment", "text"),
    Target("previous_employment.designation", "Designation there", "Previous employment", "text"),
    Target("previous_employment.location", "Location there", "Previous employment", "text"),
    Target("previous_employment.from_date", "Worked there from", "Previous employment", "date"),
    Target("previous_employment.to_date", "Worked there until", "Previous employment", "date"),
    Target(
        "previous_employment.reason_for_leaving",
        "Reason for leaving",
        "Previous employment",
        "long_text",
    ),
    Target("pan", "PAN", "PF, ESI and tax", "text", check=_identifier(ids.validate_pan)),
    Target(
        "aadhaar",
        "Aadhaar number",
        "PF, ESI and tax",
        "text",
        check=_identifier(ids.validate_aadhaar),
    ),  # fmt: skip
    Target("uan", "UAN", "PF, ESI and tax", "text", check=_identifier(ids.validate_uan)),
    Target(
        "pf_number",
        "PF number",
        "PF, ESI and tax",
        "text",
        check=_identifier(ids.validate_pf_number),
    ),  # fmt: skip
    Target(
        "esi_number", "ESI number", "PF, ESI and tax", "text", check=_identifier(ids.validate_esi)
    ),  # fmt: skip
    Target("bank.bank_name", "Bank name", "Salary bank account", "text"),
    Target("bank.account_holder_name", "Account holder name", "Salary bank account", "text"),
    Target(
        "bank.account_number",
        "Account number",
        "Salary bank account",
        "text",
        check=_identifier(ids.validate_account_number),
    ),  # fmt: skip
    Target(
        "bank.ifsc", "IFSC", "Salary bank account", "text", check=_identifier(ids.validate_ifsc)
    ),  # fmt: skip
    *(
        Target(f"document.{key}", f"Document — {label}", "Documents", "file", many=True)
        for key, label in _DOCUMENTS
    ),
]

CATALOGUE: dict[str, Target] = {target.key: target for target in _TARGETS}


# ── A template's fields ────────────────────────────────────────────────────


class FieldsError(ValueError):
    """A template's fields do not make a form."""


def _clean_text(value: Any, limit: int) -> str | None:
    text = " ".join(str(value or "").split())
    return text[:limit] or None


def normalise_fields(raw: Any) -> list[dict[str, Any]]:
    """A template's fields, checked and tidied, or `FieldsError` saying what is wrong.

    A field with a target takes its type and choices from the target.
    """
    if not isinstance(raw, list) or not raw:
        raise FieldsError("A joining form needs at least one field.")
    if len(raw) > MAX_FIELDS:
        raise FieldsError(f"A joining form can have at most {MAX_FIELDS} fields.")
    out: list[dict[str, Any]] = []
    keys: set[str] = set()
    single_targets: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise FieldsError(f"Field {index} is not a field.")
        label = _clean_text(item.get("label"), 160)
        if not label:
            raise FieldsError(f"Field {index} needs a label.")
        key = str(item.get("key") or "").strip()
        if not _KEY.match(key):
            raise FieldsError(f"“{label}”: its key must be lower-case letters, digits and _.")
        if key in keys:
            raise FieldsError(f"Two fields share the key “{key}”.")
        keys.add(key)
        section = _clean_text(item.get("section"), 80) or "Details"
        saves_to = str(item.get("saves_to") or "").strip() or None
        target = CATALOGUE.get(saves_to) if saves_to else None
        if saves_to and target is None:
            raise FieldsError(f"“{label}”: “{saves_to}” is not a part of the record.")
        if target is not None and not target.many:
            if saves_to in single_targets:
                raise FieldsError(f"Two fields fill “{target.label}”. Keep one.")
            single_targets.add(saves_to)
        kind = target.type if target else str(item.get("type") or "text")
        if kind not in FIELD_TYPES:
            raise FieldsError(f"“{label}”: “{kind}” is not a field type.")
        options: list[str] = []
        if target is not None and target.choices:
            options = target.options
        elif kind == "choice":
            seen: set[str] = set()
            for option in item.get("options") or []:
                text = _clean_text(option, 80)
                if text and text.lower() not in seen:
                    seen.add(text.lower())
                    options.append(text)
            if len(options) < 2:
                raise FieldsError(f"“{label}”: a choice needs at least two options.")
            if len(options) > 40:
                raise FieldsError(f"“{label}”: a choice can have at most 40 options.")
        out.append(
            {
                "key": key,
                "label": label,
                "type": kind,
                "section": section,
                "required": bool(item.get("required")),
                "options": options,
                "saves_to": saves_to,
                "help": _clean_text(item.get("help"), 300),
            }
        )
    return out


# ── Checking what a person sent ────────────────────────────────────────────


@dataclass(slots=True)
class AnswerProblems:
    """Per-field problems, keyed by the field's key."""

    fields: dict[str, str] = field(default_factory=dict)

    def add(self, key: str, message: str) -> None:
        self.fields.setdefault(key, message)

    def __bool__(self) -> bool:
        return bool(self.fields)


def _check_one(spec: dict[str, Any], raw: Any, today: date) -> tuple[Any, str | None]:
    """(clean value, problem). An empty answer is (None, None)."""
    kind = spec["type"]
    target = CATALOGUE.get(spec.get("saves_to") or "")
    if kind == "consent":
        return (True, None) if raw is True or str(raw).lower() == "true" else (None, None)
    text = " ".join(str(raw).split()) if kind != "long_text" else str(raw or "").strip()
    if raw is None or text == "":
        return None, None
    if kind in _TEXT_LIMITS and len(text) > _TEXT_LIMITS[kind]:
        return None, f"Keep it to {_TEXT_LIMITS[kind]} characters."
    if kind == "email":
        if not _EMAIL.match(text):
            return None, "Enter a valid email address."
        return text.lower(), None
    if kind == "phone":
        if not _PHONE.match(text) or sum(ch.isdigit() for ch in text) < 6:
            return None, "Enter a valid phone number: digits, with + - ( ) and spaces only."
        return text, None
    if kind == "date":
        try:
            day = date.fromisoformat(text)
        except ValueError:
            return None, "Enter a date."
        if not date(1900, 1, 1) <= day <= date(2100, 12, 31):
            return None, "Enter a real date."
        if spec.get("saves_to") == "date_of_birth":
            if day >= today:
                return None, "A date of birth has to be in the past."
            if today.year - day.year < 14:
                return None, "Check the year: that makes them younger than 14."
        return day.isoformat(), None
    if kind == "number":
        try:
            number = Decimal(text.replace(",", ""))
        except InvalidOperation:
            return None, "Enter a number."
        if not number.is_finite() or number < 0 or number > Decimal("1e12"):
            return None, "Enter a number of 0 or more."
        return format(number.normalize(), "f"), None
    if kind == "choice":
        if text not in spec.get("options", []):
            return None, "Choose one of the options."
        return text, None
    if kind == "state":
        code = text.upper()
        if code not in INDIAN_STATE_CODES:
            by_name = {name.lower(): c for c, name in _STATE_NAMES.items()}
            code = by_name.get(text.lower(), "")
        if code not in INDIAN_STATE_CODES:
            return None, "Choose a state."
        return code, None
    if target is not None and target.check is not None:
        try:
            return target.check(text), None
        except ValueError as exc:
            return None, str(exc)
    return text, None


def check_answers(
    fields: list[dict[str, Any]],
    raw: dict[str, Any],
    file_counts: dict[str, int],
    today: date,
) -> tuple[dict[str, Any], AnswerProblems]:
    """The clean answers to every non-file field, and what is wrong.

    `file_counts` is how many files arrived for each file field.
    """
    answers: dict[str, Any] = {}
    problems = AnswerProblems()
    by_target: dict[str, str] = {}
    for spec in fields:
        key = spec["key"]
        if spec["type"] == "file":
            count = file_counts.get(key, 0)
            if spec.get("required") and count == 0:
                problems.add(key, "Attach this document.")
            if count > MAX_FILES_PER_FIELD:
                problems.add(key, f"Attach at most {MAX_FILES_PER_FIELD} files here.")
            continue
        value, problem = _check_one(spec, raw.get(key), today)
        if problem:
            problems.add(key, problem)
            continue
        if value is None:
            if spec.get("required"):
                problems.add(
                    key,
                    "Tick to confirm." if spec["type"] == "consent" else "This is required.",
                )
            continue
        answers[key] = value
        if spec.get("saves_to"):
            by_target[spec["saves_to"]] = key

    start = by_target.get("previous_employment.from_date")
    end = by_target.get("previous_employment.to_date")
    if start and end and answers[end] < answers[start]:
        problems.add(end, "This is before the start date.")
    return answers, problems


# ── The form every workspace starts with ───────────────────────────────────


def _f(
    key: str,
    label: str,
    section: str,
    *,
    saves_to: str | None = None,
    type: str = "text",
    required: bool = False,
    options: tuple[str, ...] = (),
    help: str | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "section": section,
        "saves_to": saves_to,
        "type": type,
        "required": required,
        "options": list(options),
        "help": help,
    }


_P, _PA, _TA = "Personal details", "Permanent address", "Temporary address"
_C, _E, _W = "Contact", "Education", "Previous employment"
_B, _S, _D = "Bank details", "PF & ESI details", "Documents"

DEFAULT_TEMPLATE: dict[str, Any] = {
    "name": "Employee joining form",
    "intro": (
        "Welcome! Please fill in your joining details below. Fields marked * are required. "
        "All information you give is treated confidentially and in accordance with "
        "applicable privacy laws."
    ),
    "fields": [
        _f("full_name", "Full name (as per PAN card)", _P, saves_to="full_name", required=True),
        _f("date_of_birth", "Date of birth", _P, saves_to="date_of_birth", required=True),
        _f("gender", "Gender", _P, saves_to="gender", required=True),
        _f("marital_status", "Marital status", _P, saves_to="marital_status"),
        _f("spouse_name", "Husband/Wife name (as per PAN)", _P, saves_to="spouse_name"),
        _f("father_name", "Father's name (as per PAN)", _P, saves_to="father_name", required=True),
        _f("mother_name", "Mother's name", _P, saves_to="mother_name"),
        _f("blood_group", "Blood group", _P, saves_to="blood_group"),
        _f("permanent_address", "Address", _PA, saves_to="permanent_address.line1", required=True),
        _f("permanent_city", "City", _PA, saves_to="permanent_address.city", required=True),
        _f("permanent_state", "State", _PA, saves_to="permanent_address.state", required=True),
        _f(
            "permanent_pincode",
            "ZIP code",
            _PA,
            saves_to="permanent_address.pincode",
            required=True,
        ),  # fmt: skip
        _f(
            "temporary_address",
            "Address",
            _TA,
            saves_to="current_address.line1",
            help="Where you live now, if it is not your permanent address.",
        ),  # fmt: skip
        _f("temporary_city", "City", _TA, saves_to="current_address.city"),
        _f("temporary_state", "State", _TA, saves_to="current_address.state"),
        _f("temporary_pincode", "ZIP code", _TA, saves_to="current_address.pincode"),
        _f("phone", "Phone number", _C, saves_to="phone", required=True),
        _f("email", "Email", _C, saves_to="personal_email", required=True),
        _f(
            "emergency_contact_name",
            "Emergency contact name",
            _C,
            saves_to="emergency_contact.name",
            required=True,
        ),  # fmt: skip
        _f(
            "emergency_contact_phone",
            "Emergency contact phone number",
            _C,
            saves_to="emergency_contact.phone",
            required=True,
        ),  # fmt: skip
        _f(
            "highest_education",
            "Highest education",
            _E,
            saves_to="education.qualification",
            required=True,
        ),  # fmt: skip
        _f("specialization", "Specialization", _E, saves_to="education.specialisation"),
        _f(
            "total_experience",
            "Total experience till date",
            _E,
            help="For example: 4 years 6 months. Write Fresher if this is your first job.",
        ),  # fmt: skip
        _f(
            "previous_organisation",
            "Name of the organisation",
            _W,
            saves_to="previous_employment.employer",
            help="Your most recent employer. Leave this section empty if you are a fresher.",
        ),  # fmt: skip
        _f("previous_location", "Address & location", _W, saves_to="previous_employment.location"),
        _f("previous_employee_id", "Employee ID", _W),
        _f("previous_designation", "Designation", _W, saves_to="previous_employment.designation"),
        _f("previous_from", "From", _W, saves_to="previous_employment.from_date"),
        _f("previous_to", "To", _W, saves_to="previous_employment.to_date"),
        _f("reporting_manager_name", "Immediate reporting manager — name", _W),
        _f(
            "reporting_manager_phone", "Immediate reporting manager — contact no.", _W, type="phone"
        ),  # fmt: skip
        _f("reporting_manager_email", "Immediate reporting manager — email ID", _W, type="email"),
        _f("hr_manager_name", "HR manager — name", _W),
        _f("hr_manager_phone", "HR manager — contact no.", _W, type="phone"),
        _f("hr_manager_email", "HR manager — email ID", _W, type="email"),
        _f(
            "last_drawn_salary", "Last drawn salary", _W, type="number", help="Monthly, in rupees."
        ),  # fmt: skip
        _f(
            "reason_for_leaving",
            "Reason for leaving",
            _W,
            saves_to="previous_employment.reason_for_leaving",
        ),  # fmt: skip
        _f("bank_name", "Bank name", _B, saves_to="bank.bank_name", required=True),
        _f("branch_name", "Branch name", _B),
        _f(
            "account_holder_name",
            "Account holder name",
            _B,
            saves_to="bank.account_holder_name",
            required=True,
        ),  # fmt: skip
        _f(
            "account_number", "Account number", _B, saves_to="bank.account_number", required=True
        ),  # fmt: skip
        _f("ifsc", "IFSC code", _B, saves_to="bank.ifsc", required=True),
        _f(
            "account_type", "Type of account", _B, type="choice", options=("Savings", "Current")
        ),  # fmt: skip
        _f("uan", "UAN number", _S, saves_to="uan", help="Leave empty if you have never had PF."),
        _f("esi_number", "ESI number", _S, saves_to="esi_number"),
        _f(
            "doc_offer_letter",
            "Signed copy of your offer letter / contract",
            _D,
            saves_to="document.offer_letter",
            help="Upon receiving the offer letter.",
        ),  # fmt: skip
        _f(
            "doc_identity",
            "Proof of identification (passport, driving licence, voter card or birth certificate)",
            _D,
            saves_to="document.id_proof",
        ),  # fmt: skip
        _f("doc_aadhaar", "Aadhaar card", _D, saves_to="document.id_proof"),
        _f("doc_pan", "PAN card", _D, saves_to="document.id_proof"),
        _f("doc_form16", "Completed tax forms (Form 16)", _D, saves_to="document.tax"),
        _f(
            "doc_payslips",
            "Last 3 months' payslips and bank statement",
            _D,
            saves_to="document.payslip",
        ),  # fmt: skip
        _f(
            "doc_education",
            "All educational documents (10th, 12th, graduation and post-graduation)",
            _D,
            saves_to="document.education",
        ),  # fmt: skip
        _f(
            "doc_relieving",
            "Relieving letter(s) from all previous organisations",
            _D,
            saves_to="document.experience",
        ),  # fmt: skip
        _f(
            "doc_resignation",
            "Last organisation's resignation acceptance email",
            _D,
            saves_to="document.experience",
        ),  # fmt: skip
        _f("doc_cheque", "Cancelled cheque", _D, saves_to="document.bank"),
        _f("doc_police", "Police verification certificate", _D, saves_to="document.other"),
        _f("doc_photo", "Passport-size photo", _D, saves_to="document.other"),
        _f("doc_resume", "Updated resume", _D, saves_to="document.other"),
        _f(
            "doc_work_authorisation",
            "Work authorisation documents (if applicable)",
            _D,
            saves_to="document.other",
        ),  # fmt: skip
        _f(
            "doc_address_proof",
            "Proof of address (e.g. utility bill, rental agreement)",
            _D,
            saves_to="document.address_proof",
        ),  # fmt: skip
        _f(
            "doc_other",
            "Other documents mentioned in your offer letter",
            _D,
            saves_to="document.other",
        ),  # fmt: skip
        _f(
            "declaration",
            "I confirm that all the information I have given is accurate, and I "
            "understand the importance of complying with HR requirements and regulations.",
            "Declaration",
            type="consent",
            required=True,
        ),  # fmt: skip
    ],
}
