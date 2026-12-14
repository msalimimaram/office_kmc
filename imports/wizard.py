"""Profile-driven, preview-first Excel imports.

Uploaded rows are validated into a staged ImportBatch. Domain records are only
created after an independent reviewer confirms the batch.
"""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
import secrets
import re
import hashlib

import jdatetime
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from accounts.access import (
    company_ids_for, has_global_access, has_role, insurer_ids_for, line_codes_for,
)
from accounts.models import RoleAssignment
from accounts.provisioning import normalize_mobile, provision_insured_person_account
from assets.models import AssetPolicyPeriod, AssetValuation, InsuredAsset, Vehicle
from auditlog.services import record_event
from claims.models import Claim
from claims.services import record_imported_payment
from core.uploads import MAX_EXCEL_UPLOAD_SIZE, validate_uploaded_file
from insurance.models import Contract, ContractRevision, InsuranceLine, Insurer
from organizations.models import Company, Person, PersonEmployment, normalize_national_id
from workflow.models import WorkflowDefinition
from workflow.services import resolve_initial_assignee, start_workflow

from .forms import (
    FixedInsuredRosterImportForm,
    FixedInsurerClaimsImportForm,
    FlexibleExcelImportForm,
)
from .models import ImportBatch, InsuredRosterRecord
from .profiles import PROFILES, get_profile


MAX_PREVIEW_ROWS = 30


def _chunks(values, chunk_size=500):
    """Yield bounded chunks for database IN queries across SQLite and other backends."""
    values = list(values)
    for start in range(0, len(values), chunk_size):
        yield values[start:start + chunk_size]


PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _column_index(value):
    result = 0
    for char in value:
        result = result * 26 + ord(char) - 64
    return result - 1


def _text(value):
    return "" if value is None else str(value).strip()


def _parse_date(value, row_number, field):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    raw = _text(value).translate(PERSIAN_DIGITS)
    # A year in the 13xx/14xx range is a Jalali year. Parse it with the
    # Jalali calendar before attempting Gregorian parsing: dates such as
    # 1405/04/31 and 1405/06/31 are valid Jalali dates but invalid Gregorian
    # dates, so Gregorian-first parsing incorrectly rejects insurer exports.
    jalali_match = re.fullmatch(r"(1[34][0-9]{2})[/-](\d{1,2})[/-](\d{1,2})", raw[:10])
    if jalali_match:
        year, month, day = (int(part) for part in jalali_match.groups())
        try:
            return jdatetime.date(year, month, day).togregorian()
        except (TypeError, ValueError):
            raise ValueError(
                f"ردیف {row_number}: تاریخ شمسی «{field}» معتبر نیست."
            )

    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(raw[:10], pattern).date()
        except (TypeError, ValueError):
            pass
    raise ValueError(
        f"ردیف {row_number}: تاریخ «{field}» معتبر نیست؛ YYYY-MM-DD یا تاریخ شمسی وارد کنید."
    )


def _parse_amount(value, row_number, field):
    if value in (None, ""):
        return Decimal("0")
    raw = _text(value).translate(PERSIAN_DIGITS).replace(",", "").replace("٬", "").replace("٫", ".")
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError):
        raise ValueError(f"ردیف {row_number}: مبلغ «{field}» عددی نیست.")
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"ردیف {row_number}: مبلغ «{field}» باید عددی معتبر و نامنفی باشد.")
    if max(0, len(amount.as_tuple().digits) + amount.as_tuple().exponent) > 14 or max(0, -amount.as_tuple().exponent) > 2:
        raise ValueError(f"ردیف {row_number}: مبلغ «{field}» حداکثر ۱۴ رقم صحیح و ۲ رقم اعشار می‌پذیرد.")
    return amount


def _staff(user):
    # Uploading is an operational task for the System Admin or an assigned
    # specialist. The Department Head retains independent batch-review rights
    # but does not act as a routine uploader.
    return (
        has_role(user, RoleAssignment.Role.SYSTEM_ADMIN)
        or has_role(user, RoleAssignment.Role.INSURANCE_SPECIALIST)
    )


def _profile_allowed(user, code):
    if code in {"people_roster", "insured_roster"}:
        return has_role(user, RoleAssignment.Role.SYSTEM_ADMIN)
    if code == "claims":
        # The fixed source workbook identifies the patient and source agency,
        # but does not identify a contracted insurer. Restrict upload to the
        # System Admin or a specialist explicitly assigned to health. The Head
        # may independently review eligible batches through the confirmation
        # endpoint, without receiving routine upload privileges.
        return (
            has_role(user, RoleAssignment.Role.SYSTEM_ADMIN)
            or has_role(user, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code="health")
        )
    if code == "contracts":
        return _staff(user)
    if code == "assets":
        return _staff(user)
    return False


def _can_review(user, code):
    if code == "contracts":
        return has_global_access(user)
    if code == "insured_roster":
        return has_role(user, RoleAssignment.Role.SYSTEM_ADMIN)
    if code == "people_roster":
        specialist_lines = line_codes_for(user, role=RoleAssignment.Role.INSURANCE_SPECIALIST)
        return has_global_access(user) or ("health" in specialist_lines or "*" in specialist_lines)
    if code == "claims":
        return (
            has_global_access(user)
            or has_role(user, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code="health")
        )
    if code == "assets":
        return has_global_access(user)
    return False

def _can_review_batch(user, batch):
    if not _can_review(user, batch.source_type):
        return False
    if has_global_access(user):
        return True
    if batch.source_type != "claims":
        return True
    if batch.column_mapping.get("layout") == "insurer_claims_A_O":
        permitted_lines = line_codes_for(user, role=RoleAssignment.Role.INSURANCE_SPECIALIST)
        return "health" in permitted_lines or "*" in permitted_lines
    permitted_lines = line_codes_for(user, role=RoleAssignment.Role.INSURANCE_SPECIALIST)
    if "*" in permitted_lines:
        return True
    if not isinstance(batch.preview_data, list) or not batch.preview_data:
        return False
    if any(
        not isinstance(row, dict) or not row.get("contract_id")
        for row in batch.preview_data
    ):
        return False
    contract_ids = {row["contract_id"] for row in batch.preview_data}
    contracts = Contract.objects.filter(pk__in=contract_ids, is_active=True, status=Contract.Status.ACTIVE)
    return contracts.count() == len(contract_ids) and set(
        contracts.values_list("line", flat=True)
    ).issubset(permitted_lines)


def _company_for_row(user, raw_code, row_number):
    representative_ids = company_ids_for(user, role=RoleAssignment.Role.SUBSIDIARY_REP)
    code = _text(raw_code)
    if representative_ids:
        if len(representative_ids) == 1:
            company_id = next(iter(representative_ids))
            company = Company.objects.filter(pk=company_id, is_active=True).first()
            if not company:
                raise ValueError(f"ردیف {row_number}: شرکت فعال نماینده پیدا نشد.")
            if code and code != company.code:
                raise ValueError(f"ردیف {row_number}: کد شرکت فایل خارج از محدوده انتصاب شماست.")
            return company
        if not code:
            raise ValueError(f"ردیف {row_number}: حساب شما به چند شرکت منتسب است؛ ستون company_code را تکمیل کنید.")
        company = Company.objects.filter(code=code, is_active=True).first()
        if not company or company.pk not in representative_ids:
            raise ValueError(f"ردیف {row_number}: شرکت انتخاب‌شده در محدوده انتصاب شما نیست.")
        return company
    if not has_global_access(user) and not has_role(user, RoleAssignment.Role.INSURANCE_SPECIALIST):
        raise PermissionDenied
    if not code:
        raise ValueError(f"ردیف {row_number}: برای ورود سازمانی، ستون company_code الزامی است.")
    company = Company.objects.filter(code=code, is_active=True).first()
    if not company:
        raise ValueError(f"ردیف {row_number}: شرکت فعال با کد {code} یافت نشد.")
    return company


def _mapped_rows(upload, mapping, header_row):
    workbook = load_workbook(upload, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        headings = next(sheet.iter_rows(min_row=header_row, max_row=header_row, values_only=True), None)
        if not headings or not any(value not in (None, "") for value in headings):
            raise ValueError("ردیف عنوان ستون‌ها خالی است؛ شماره ردیف سرستون را اصلاح کنید.")
        indexes = {key: _column_index(letter) for key, letter in mapping.items()}
        for row_number, row in enumerate(
            sheet.iter_rows(min_row=header_row + 1, values_only=True),
            start=header_row + 1,
        ):
            if not any(value not in (None, "") for value in row):
                continue
            yield row_number, {
                key: row[index] if index < len(row) else None
                for key, index in indexes.items()
            }
    finally:
        workbook.close()



INSURED_ROSTER_COLUMNS = {
    "row_number": 0, "policy_number": 1, "policy_issue_date": 2, "policyholder": 3,
    "member_code": 4, "computer_code": 5, "mobile": 6, "primary_member_code": 7,
    "personnel_code": 8, "organizational_unit": 9, "plan": 10, "bank_account_number": 11,
    "first_name": 12, "last_name": 13, "father_name": 14, "relationship": 15,
    "birth_year": 16, "gender": 17, "birth_month": 18, "birth_day": 19,
    "identity_number": 20, "family_size": 21, "national_id": 22, "place_of_issue": 23,
    "coverage_start": 24, "coverage_end": 25, "card_number": 26, "iban": 27,
    "bank_name": 28, "premium_amount": 29, "insured_type": 30,
    "endorsement_number": 31,
}
INSURED_ROSTER_PERSON_FIELDS = (
    "first_name", "last_name", "birth_date", "personnel_code", "mobile", "iban",
    "father_name", "gender", "identity_number", "place_of_issue",
    "bank_name", "bank_account_number", "bank_card_number", "insurance_member_code",
    "insurance_computer_code", "family_size",
)
INSURED_ROSTER_FIELD_LABELS = {
    "first_name": "نام", "last_name": "نام خانوادگی", "birth_date": "تاریخ تولد",
    "personnel_code": "کد پرسنلی", "mobile": "شماره همراه", "iban": "شماره شبا",
    "father_name": "نام پدر", "gender": "جنسیت", "identity_number": "شماره شناسنامه",
    "place_of_issue": "محل صدور شناسنامه", "bank_name": "نام بانک",
    "bank_account_number": "شماره حساب", "bank_card_number": "شماره کارت",
    "insurance_member_code": "کد بیمه‌شده", "insurance_computer_code": "کد رایانه بیمه‌شده",
    "family_size": "تعداد اعضای خانواده", "policy_number": "شماره بیمه‌نامه",
    "policy_issue_date": "تاریخ صدور بیمه‌نامه", "organizational_unit": "واحد سازمانی",
    "plan": "طرح", "coverage_start": "شروع پوشش", "coverage_end": "پایان پوشش",
    "premium_amount": "حق بیمه", "endorsement_number": "شماره الحاقیه",
    "primary_member_code": "کد بیمه‌شده اصلی",
    "company_name": "نام بیمه‌گذار", "policyholder_code": "کد بیمه‌گذار",
}
INSURED_ROSTER_SOURCE_ONLY_FIELDS = (
    "policy_issue_date", "organizational_unit", "plan", "coverage_start",
    "coverage_end", "premium_amount", "primary_member_code",
    "company_name", "policyholder_code", "policy_number", "endorsement_number",
)


def _roster_text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip().translate(PERSIAN_DIGITS)


def _roster_normalized_text(value):
    value = _roster_text(value).replace("ي", "ی").replace("ك", "ک")
    value = value.replace("\u200c", "").replace("\u200f", "")
    return re.sub(r"\s+", "", value)


def _roster_cell_json(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _roster_identifier(value, *, national=False):
    raw = _roster_text(value)
    if national:
        raw = normalize_national_id(raw)
        if raw.isdigit() and len(raw) == 9:
            raw = raw.zfill(10)
    return raw


def _roster_internal_company_code(external_code):
    # Company.code is an internal identifier; never reuse the insurer's
    # policyholder code in that field.
    digest = hashlib.sha256(external_code.encode("utf-8")).hexdigest()[:18].upper()
    return f"INS-{digest}"


def _roster_company_from_cell(
    value, row_number, *, companies_by_name=None,
    companies_by_policyholder_code=None, companies_by_id=None,
):
    raw = _roster_text(value).replace("ي", "ی").replace("ك", "ک")
    match = re.search(r"کد(?:\s*بیمه.?گذار)?\s*[:：]?\s*([0-9]+)\s*$", raw)
    if not match:
        raise ValueError(f"ردیف {row_number}: سلول بیمه‌گذار باید شامل نام شرکت و عبارت «کد» به‌همراه کد بیمه‌گذار باشد.")
    company_name = raw[:match.start()].strip(" -،؛:")
    external_code = match.group(1)
    if not company_name:
        raise ValueError(f"ردیف {row_number}: نام شرکت از سلول بیمه‌گذار استخراج نشد.")
    normalized_name = _roster_normalized_text(company_name)

    if companies_by_name is None:
        companies_by_name = {}
    if companies_by_policyholder_code is None:
        companies_by_policyholder_code = {}
    if companies_by_id is None:
        companies_by_id = {}
    if not companies_by_name and not companies_by_policyholder_code:
        for existing in Company.objects.all():
            companies_by_name.setdefault(_roster_normalized_text(existing.name), []).append(existing)
            if existing.policyholder_code:
                companies_by_policyholder_code.setdefault(existing.policyholder_code, []).append(existing)
            companies_by_id[existing.pk] = existing

    name_matches = companies_by_name.get(normalized_name, [])
    code_matches = companies_by_policyholder_code.get(external_code, [])
    if len(code_matches) > 1 or len(name_matches) > 1:
        raise ValueError(
            f"ردیف {row_number}: شرکت با نام «{company_name}» و کد بیمه‌گذار «{external_code}» یکتا نیست."
        )

    if code_matches:
        company = code_matches[0]
        if _roster_normalized_text(company.name) != normalized_name:
            raise ValueError(
                f"ردیف {row_number}: کد بیمه‌گذار «{external_code}» قبلاً به شرکت دیگری متصل شده است."
            )
        if not company.is_active and not company.is_import_pending:
            raise ValueError(f"ردیف {row_number}: شرکت «{company_name}» غیرفعال است.")
    elif name_matches:
        company = name_matches[0]
        if company.policyholder_code and company.policyholder_code != external_code:
            raise ValueError(
                f"ردیف {row_number}: شرکت «{company_name}» قبلاً با کد بیمه‌گذار دیگری ثبت شده است."
            )
        if not company.is_active and not company.is_import_pending:
            raise ValueError(f"ردیف {row_number}: شرکت «{company_name}» غیرفعال است.")
    else:
        internal_code = _roster_internal_company_code(external_code)
        collision = Company.objects.filter(code=internal_code).first()
        if collision and collision.policyholder_code != external_code:
            raise ValueError(
                f"ردیف {row_number}: تولید کد داخلی یکتا برای شرکت «{company_name}» ممکن نشد؛ بررسی مدیر سامانه لازم است."
            )
        company = Company.objects.create(
            code=internal_code,
            policyholder_code=external_code,
            name=company_name[:200],
            is_active=False,
            is_import_pending=True,
        )
        companies_by_name.setdefault(normalized_name, []).append(company)
        companies_by_policyholder_code.setdefault(external_code, []).append(company)
        companies_by_id[company.pk] = company

    # Keep a per-preview reservation in memory as well. This prevents two
    # rows in the same workbook from assigning different insurer codes to one
    # existing company whose policyholder_code is not persisted until approval.
    staged_code = getattr(company, "_roster_pending_policyholder_code", "")
    if staged_code and staged_code != external_code:
        raise ValueError(
            f"ردیف {row_number}: نام شرکت «{company_name}» در همین فایل با بیش از یک کد بیمه‌گذار آمده است."
        )
    company._roster_pending_policyholder_code = external_code
    companies_by_policyholder_code.setdefault(external_code, [])
    if not any(item.pk == company.pk for item in companies_by_policyholder_code[external_code]):
        companies_by_policyholder_code[external_code].append(company)
    return company, company_name, external_code


def _roster_birth_date(year, month, day, row_number):
    raw_parts = [_roster_text(year), _roster_text(month), _roster_text(day)]
    # Missing or partially supplied components become a completion task.
    if not all(raw_parts):
        return None
    try:
        parts = [int(value) for value in raw_parts]
        if not (1300 <= parts[0] <= 1499 and 1 <= parts[1] <= 12 and 1 <= parts[2] <= 31):
            raise ValueError
        return jdatetime.date(*parts).togregorian()
    except (TypeError, ValueError):
        raise ValueError(f"ردیف {row_number}: تاریخ تولد واردشده معتبر نیست.")


def _roster_relationship(value, insured_type, row_number):
    kind = _roster_normalized_text(insured_type)
    if kind in {"اصلی", "اصلیبیمهشده", "سرپرست"}:
        return Person.Relationship.EMPLOYEE
    if kind not in {"فرعی", "تبعی", "تحتتکفل", "وابسته"}:
        raise ValueError(f"ردیف {row_number}: نوع بیمه‌شده باید «اصلی» یا «فرعی» باشد.")
    relation = _roster_normalized_text(value)
    mapping = {
        "همسر": Person.Relationship.SPOUSE, "زوج": Person.Relationship.SPOUSE,
        "زوجه": Person.Relationship.SPOUSE, "پسر": Person.Relationship.CHILD,
        "دختر": Person.Relationship.CHILD, "فرزند": Person.Relationship.CHILD,
        "پدر": Person.Relationship.FATHER, "مادر": Person.Relationship.MOTHER,
    }
    if relation in mapping:
        return mapping[relation]
    if relation in {"", "فرعی", "سایر", "سایرافراد"}:
        raise ValueError(f"ردیف {row_number}: نسبت فرد تحت تکفل مشخص یا معتبر نیست.")
    return Person.Relationship.OTHER


def _insured_roster_person_data(source):
    return {
        "first_name": source["first_name"], "last_name": source["last_name"],
        "birth_date": source["birth_date"], "personnel_code": source["personnel_code"],
        "mobile": source["mobile"], "iban": source["iban"], "father_name": source["father_name"],
        "gender": source["gender"], "identity_number": source["identity_number"],
        "place_of_issue": source["place_of_issue"],
        "bank_name": source["bank_name"], "bank_account_number": source["bank_account_number"],
        "bank_card_number": source["card_number"], "email": source.get("email", ""),
        "insurance_member_code": source["member_code"],
        "insurance_computer_code": source["computer_code"], "family_size": source["family_size"],
    }


def _person_roster_snapshot(person):
    fields = INSURED_ROSTER_PERSON_FIELDS + (
        "company_id", "relationship", "employee_id", "is_insured", "is_active",
    )
    result = {}
    for field in fields:
        value = getattr(person, field)
        result[field] = value.isoformat() if isinstance(value, date) else value
    return result


def _roster_changes(person, source, *, previous_source_fields=None):
    before = _person_roster_snapshot(person)
    proposed = _insured_roster_person_data(source)
    changes = {}
    for field in INSURED_ROSTER_PERSON_FIELDS:
        old_value, new_value = before.get(field), proposed.get(field)
        # A blank source value must never erase a previously verified value.
        if new_value in (None, "") and old_value not in (None, ""):
            continue
        if old_value != new_value:
            changes[field] = {"old": old_value, "new": new_value}
    if previous_source_fields is None:
        latest = InsuredRosterRecord.objects.filter(
            person=person, policy_number=source["policy_number"],
            endorsement_number=source["endorsement_number"],
        ).order_by("-version").first()
        previous_source_fields = latest.source_data.get("fields", {}) if latest else {}
    for field in INSURED_ROSTER_SOURCE_ONLY_FIELDS:
        old_value, new_value = previous_source_fields.get(field), source.get(field)
        if new_value in (None, "") and old_value not in (None, ""):
            continue
        if old_value != new_value:
            changes[field] = {"old": old_value, "new": new_value}
    return before, changes


def _roster_person_company_matches(person, company):
    history = PersonEmployment.objects.filter(person=person)
    if history.exists():
        return history.filter(company=company).exists()
    return person.company_id == company.pk


def _preview_insured_roster(user, upload, header_row):
    if not has_role(user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("ورود فهرست مرکزی بیمه‌شدگان فقط برای مدیر سامانه مجاز است.")
    workbook = load_workbook(upload, read_only=True, data_only=True)
    valid, errors = [], []
    try:
        known_companies = list(Company.objects.all())
        companies_by_id = {company.pk: company for company in known_companies}
        companies_by_name = {}
        companies_by_policyholder_code = {}
        for company in known_companies:
            companies_by_name.setdefault(_roster_normalized_text(company.name), []).append(company)
            if company.policyholder_code:
                companies_by_policyholder_code.setdefault(
                    company.policyholder_code, []
                ).append(company)

        sheet = workbook.active
        headers = next(sheet.iter_rows(min_row=header_row, max_row=header_row, values_only=True), None)
        if not headers:
            raise ValueError("ردیف عنوان ستون‌های فایل خالی است.")
        required_headers = {
            0: "ردیف", 3: "بیمهگذار", 4: "کدبیمهشده", 7: "کدبیمهشدهاصلی",
            12: "نامبیمهشده", 13: "نامخانوادگیبیمهشده", 15: "نسبت",
            16: "تاریختولد", 18: "ماهتولد", 19: "روزتولد",
            22: "کدملیبیمهشده", 24: "تاریخشروعپوشش",
            25: "تاریخپایانپوشش", 30: "نوعبیمهشده",
        }
        for index, expected in required_headers.items():
            actual = _roster_normalized_text(headers[index] if index < len(headers) else "")
            if expected not in actual:
                raise ValueError(f"ستون {get_column_letter(index + 1)} با قالب مورد انتظار فهرست بیمه‌شدگان مطابقت ندارد.")
        if any(_roster_normalized_text(value) for value in headers[32:]):
            raise ValueError(
                "قالب ثابت فهرست بیمه‌شدگان باید از A تا AF باشد؛ ستون داده اضافی پذیرفته نمی‌شود."
            )

        parsed, primary_codes, member_to_national, national_to_member = [], {}, {}, {}
        seen_coverages, today = set(), timezone.localdate()
        for row_number, row in enumerate(
            sheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1
        ):
            if not any(value not in (None, "") for value in row):
                continue
            try:
                if any(value not in (None, "") for value in row[32:]):
                    raise ValueError(
                        f"ردیف {row_number}: قالب فهرست بیمه‌شدگان فقط تا ستون AF است؛ داده اضافی پذیرفته نمی‌شود."
                    )
                cells = list(row[:32])
                raw = {key: cells[index] if index < len(cells) else None
                       for key, index in INSURED_ROSTER_COLUMNS.items()}
                company, company_name, policyholder_code = _roster_company_from_cell(
                    raw["policyholder"], row_number,
                    companies_by_name=companies_by_name,
                    companies_by_policyholder_code=companies_by_policyholder_code,
                    companies_by_id=companies_by_id,
                )
                member_code = _roster_identifier(raw["member_code"])
                primary_code = _roster_identifier(raw["primary_member_code"])
                national_id = _roster_identifier(raw["national_id"], national=True)
                if not member_code or not primary_code:
                    raise ValueError(f"ردیف {row_number}: کد بیمه‌شده و کد بیمه‌شده اصلی الزامی است.")
                if len(national_id) != 10 or not national_id.isdigit():
                    raise ValueError(f"ردیف {row_number}: کد ملی باید دقیقاً ۱۰ رقم باشد.")
                first_name, last_name = _roster_text(raw["first_name"]), _roster_text(raw["last_name"])
                if not first_name or not last_name:
                    raise ValueError(f"ردیف {row_number}: نام و نام خانوادگی الزامی است.")
                birth_date = _roster_birth_date(raw["birth_year"], raw["birth_month"], raw["birth_day"], row_number)
                if birth_date and birth_date > today:
                    raise ValueError(f"ردیف {row_number}: تاریخ تولد نمی‌تواند در آینده باشد.")
                coverage_start = _parse_date(raw["coverage_start"], row_number, "coverage_start")
                coverage_end = _parse_date(raw["coverage_end"], row_number, "coverage_end")
                if not coverage_start or not coverage_end or coverage_end < coverage_start:
                    raise ValueError(f"ردیف {row_number}: بازه شروع و پایان پوشش معتبر نیست.")
                policy_number = _roster_text(raw["policy_number"])
                if not policy_number:
                    raise ValueError(f"ردیف {row_number}: شماره بیمه‌نامه الزامی است.")
                relationship = _roster_relationship(raw["relationship"], raw["insured_type"], row_number)
                if relationship == Person.Relationship.EMPLOYEE and primary_code != member_code:
                    raise ValueError(f"ردیف {row_number}: کد بیمه‌شده اصلی در ردیف اصلی باید با کد خود فرد یکسان باشد.")
                if relationship != Person.Relationship.EMPLOYEE and primary_code == member_code:
                    raise ValueError(f"ردیف {row_number}: فرد فرعی نمی‌تواند کد بیمه‌شده اصلی خودش را داشته باشد.")
                raw_mobile = _roster_text(raw["mobile"])
                mobile = normalize_mobile(raw["mobile"])
                if raw_mobile and (len(mobile) != 11 or not mobile.startswith("09")):
                    raise ValueError(f"ردیف {row_number}: شماره همراه واردشده معتبر نیست؛ مقدار خالی برای تکمیل بعدی پذیرفته می‌شود.")
                # The actual source file has no employment-termination column.
                # Coverage expiry alone must never be treated as employment termination.
                has_active_roster = coverage_start <= today <= coverage_end
                # Missing or invalid mobile values are tracked as completion tasks
                # after approval instead of invalidating the complete roster batch.
                iban = _roster_text(raw["iban"]).replace(" ", "").upper()
                if iban and not re.fullmatch(r"IR[0-9]{24}", iban):
                    raise ValueError(f"ردیف {row_number}: شماره شبا باید با IR و ۲۴ رقم ادامه یابد.")
                gender_raw = _roster_normalized_text(raw["gender"])
                gender = "male" if gender_raw in {"مرد", "مذکر"} else "female" if gender_raw in {"زن", "مونث"} else "unknown" if gender_raw else ""
                try:
                    family_size = int(_roster_text(raw["family_size"])) if _roster_text(raw["family_size"]) else None
                except ValueError:
                    raise ValueError(f"ردیف {row_number}: تعداد اعضای خانواده باید عدد صحیح باشد.")
                if family_size is not None and not 0 <= family_size <= 100:
                    raise ValueError(f"ردیف {row_number}: تعداد اعضای خانواده خارج از محدوده معتبر است.")
                premium = _parse_amount(raw["premium_amount"], row_number, "premium_amount")
                source_fields = {
                    "policy_number": policy_number,
                    "policy_issue_date": _parse_date(raw["policy_issue_date"], row_number, "policy_issue_date").isoformat() if raw["policy_issue_date"] not in (None, "") else None,
                    "company_name": company_name, "policyholder_code": policyholder_code,
                    "member_code": member_code, "computer_code": _roster_identifier(raw["computer_code"]),
                    "mobile": mobile, "primary_member_code": primary_code,
                    "personnel_code": _roster_text(raw["personnel_code"]),
                    "organizational_unit": _roster_text(raw["organizational_unit"]),
                    "plan": _roster_text(raw["plan"]),
                    "bank_account_number": _roster_identifier(raw["bank_account_number"]),
                    "first_name": first_name, "last_name": last_name,
                    "father_name": _roster_text(raw["father_name"]), "relationship": relationship,
                    "birth_date": birth_date.isoformat() if birth_date else None, "gender": gender,
                    "identity_number": _roster_identifier(raw["identity_number"]),
                    "family_size": family_size, "national_id": national_id,
                    "place_of_issue": _roster_text(raw["place_of_issue"]),
                    "coverage_start": coverage_start.isoformat(),
                    "coverage_end": coverage_end.isoformat(),
                    "card_number": _roster_identifier(raw["card_number"]), "iban": iban,
                    "bank_name": _roster_text(raw["bank_name"]),
                    "premium_amount": str(premium),
                    "insured_type": _roster_text(raw["insured_type"]),
                    "endorsement_number": _roster_text(raw["endorsement_number"]),
                }
                payload = {
                    "cells": {
                        get_column_letter(i + 1): _roster_cell_json(value)
                        for i, value in enumerate(cells[:32])
                        if value not in (None, "")
                    },
                    "fields": source_fields,
                }
                coverage_key = (
                    company.pk, policy_number, source_fields["endorsement_number"],
                    national_id, coverage_start.isoformat(), coverage_end.isoformat(),
                )
                if coverage_key in seen_coverages:
                    raise ValueError(f"ردیف {row_number}: ردیف تکراری برای همین بیمه‌نامه، الحاقیه و فرد است.")
                seen_coverages.add(coverage_key)
                previous_national = member_to_national.get((company.pk, member_code))
                if previous_national and previous_national != national_id:
                    raise ValueError(f"ردیف {row_number}: کد بیمه‌شده در فایل به دو کد ملی متفاوت متصل شده است.")
                previous_member = national_to_member.get((company.pk, national_id))
                if previous_member and previous_member != member_code:
                    raise ValueError(f"ردیف {row_number}: کد ملی در فایل با دو کد بیمه‌شده متفاوت آمده است.")
                member_to_national[(company.pk, member_code)] = national_id
                national_to_member[(company.pk, national_id)] = member_code
                if relationship == Person.Relationship.EMPLOYEE:
                    primary_codes[(company.pk, member_code)] = national_id
                parsed.append({
                    "source_row": row_number,
                    "source_file_row": _roster_text(raw["row_number"]),
                    "company_id": company.pk,
                    "company_code": company.code, "company_name": company.name,
                    "source_company_name": company_name,
                    "policyholder_code": policyholder_code,
                    "company_is_import_pending": company.is_import_pending,
                    "national_id": national_id, "member_code": member_code,
                    "primary_member_code": primary_code, "relationship": relationship,
                    "birth_date": birth_date.isoformat() if birth_date else None,
                    "coverage_start": coverage_start.isoformat(),
                    "coverage_end": coverage_end.isoformat(),
                    "has_active_roster": has_active_roster, "source_data": payload,
                    "premium_amount": str(premium),
                    "policy_number": policy_number,
                    "endorsement_number": source_fields["endorsement_number"],
                })
            except (ValueError, ValidationError, PermissionDenied) as exc:
                errors.append(str(exc))

        parent_map = dict(primary_codes)
        ambiguous_parent_codes = set()
        company_ids = {item["company_id"] for item in parsed}
        historical_parent_rows = InsuredRosterRecord.objects.filter(
            company_id__in=company_ids, person__relationship=Person.Relationship.EMPLOYEE,
        ).values_list("company_id", "member_code", "person__national_id").distinct()
        for company_id, member_code, national_id in historical_parent_rows:
            key = (company_id, member_code)
            if key in parent_map and parent_map[key] != national_id:
                ambiguous_parent_codes.add(key)
            else:
                parent_map.setdefault(key, national_id)
        people_by_national_id = {}
        requested_national_ids = {item["national_id"] for item in parsed}
        for national_id_chunk in _chunks(requested_national_ids):
            for person in Person.objects.filter(national_id__in=national_id_chunk):
                people_by_national_id[person.national_id] = person

        for person in Person.objects.filter(
            relationship=Person.Relationship.EMPLOYEE,
            insurance_member_code__gt="",
            company_id__in=company_ids,
        ):
            key = (person.company_id, person.insurance_member_code)
            if key in parent_map and parent_map[key] != person.national_id:
                ambiguous_parent_codes.add(key)
            else:
                parent_map.setdefault(key, person.national_id)
            people_by_national_id.setdefault(person.national_id, person)

        missing_parent_ids = set(parent_map.values()) - set(people_by_national_id)
        for national_id_chunk in _chunks(missing_parent_ids):
            for person in Person.objects.filter(national_id__in=national_id_chunk):
                people_by_national_id[person.national_id] = person

        employment_company_ids = {}
        employment_history_person_ids = set()
        person_ids = {
            people_by_national_id[national_id].pk
            for national_id in requested_national_ids
            if national_id in people_by_national_id
        }
        for person_id_chunk in _chunks(person_ids):
            for person_id, company_id in PersonEmployment.objects.filter(
                person_id__in=person_id_chunk
            ).values_list("person_id", "company_id"):
                employment_history_person_ids.add(person_id)
                employment_company_ids.setdefault(person_id, set()).add(company_id)

        latest_source_fields = {}
        for person_id_chunk in _chunks(person_ids):
            records = InsuredRosterRecord.objects.filter(
                person_id__in=person_id_chunk
            ).only(
                "person_id", "policy_number", "endorsement_number", "source_data", "version"
            ).order_by(
                "person_id", "policy_number", "endorsement_number", "-version"
            )
            for record in records:
                key = (record.person_id, record.policy_number, record.endorsement_number)
                latest_source_fields.setdefault(key, record.source_data.get("fields", {}))

        identity_by_person = {}
        consistent_rows = []
        identity_fields = (
            "first_name", "last_name", "birth_date", "personnel_code", "mobile",
            "iban", "father_name", "gender", "identity_number", "place_of_issue",
            "email", "bank_name", "bank_account_number", "card_number",
        )
        for item in parsed:
            source = item["source_data"]["fields"]
            identity = tuple(source.get(field) for field in identity_fields)
            previous = identity_by_person.get(item["national_id"])
            if previous is not None and previous != identity:
                errors.append(
                    f"ردیف {item['source_row']}: اطلاعات هویتی یک کد ملی در ردیف‌های مختلف فایل یکسان نیست؛ "
                    "ابتدا فایل منبع را اصلاح کنید."
                )
                continue
            identity_by_person[item["national_id"]] = identity
            consistent_rows.append(item)
        parsed = consistent_rows

        active_roster_by_person = {}
        for item in parsed:
            if item["has_active_roster"]:
                active_roster_by_person[item["national_id"]] = True
        seen_people = set()
        for item in parsed:
            row_number = item["source_row"]
            try:
                company = companies_by_id.get(item["company_id"])
                if not company:
                    raise Company.DoesNotExist
                employee_national_id = ""
                if item["relationship"] != Person.Relationship.EMPLOYEE:
                    parent_key = (company.pk, item["primary_member_code"])
                    if parent_key in ambiguous_parent_codes:
                        raise ValueError(
                            f"ردیف {row_number}: کد بیمه‌شده اصلی در سوابق قبلی به بیش از یک شخص متصل است؛ "
                            "ابتدا کدهای بیمه‌شده را تعیین تکلیف کنید."
                        )
                    employee_national_id = parent_map.get(parent_key, "")
                    if not employee_national_id:
                        raise ValueError(
                            f"ردیف {row_number}: بیمه‌شده اصلی با کد {item['primary_member_code']} "
                            "در همین فایل یا سوابق قبلی پیدا نشد."
                        )
                    if employee_national_id == item["national_id"]:
                        raise ValueError(f"ردیف {row_number}: فرد نمی‌تواند سرپرست خودش باشد.")
                person = people_by_national_id.get(item["national_id"])
                if person:
                    has_employment_history = person.pk in employment_history_person_ids
                    company_matches = (
                        company.pk in employment_company_ids.get(person.pk, set())
                        if has_employment_history else person.company_id == company.pk
                    )
                    if not company_matches:
                        raise ValueError(f"ردیف {row_number}: شرکت این کد ملی با شرکت ثبت‌شده در سامانه متفاوت است؛ انتقال خودکار ممنوع است.")
                    if person.relationship != item["relationship"]:
                        raise ValueError(f"ردیف {row_number}: نوع اصلی/تحت‌تکفل با سابقه هویتی سامانه مغایر است.")
                    if item["relationship"] != Person.Relationship.EMPLOYEE:
                        parent = people_by_national_id.get(employee_national_id)
                        if not parent or person.employee_id != parent.pk:
                            raise ValueError(f"ردیف {row_number}: سرپرست ثبت‌شده فرد با کد بیمه‌شده اصلی فایل مغایر است.")
                        if person.user_id:
                            raise ValueError(f"ردیف {row_number}: فرد تحت تکفل دارای حساب مستقل است؛ مغایرت باید جداگانه بررسی شود.")
                    source_key = (
                        person.pk, item["policy_number"], item["endorsement_number"]
                    )
                    before, changes = _roster_changes(
                        person, item["source_data"]["fields"],
                        previous_source_fields=latest_source_fields.get(source_key, {}),
                    )
                    item["person_before"], item["changes"] = before, changes
                    item["change_count"] = len(changes)
                    item["is_existing"], item["create_person"] = True, False
                else:
                    item["person_before"], item["changes"] = {}, {}
                    item["change_count"] = 0
                    item["is_existing"] = False
                    item["create_person"] = item["national_id"] not in seen_people
                item["employee_national_id"] = employee_national_id
                item["person_has_active_roster"] = active_roster_by_person.get(item["national_id"], False)
                seen_people.add(item["national_id"])
                valid.append(item)
            except (ValueError, ValidationError, Company.DoesNotExist) as exc:
                errors.append(str(exc))
    finally:
        workbook.close()
    return valid, errors



def _preview_people(user, mapped_rows):
    from organizations.models import Person

    valid, errors, seen = [], [], set()
    staged_employees = {}
    for row_number, raw in list(mapped_rows):
        birth_date = None
        try:
            action = _text(raw.get("action")).lower()
            action = {
                "افزودن": "add_employee",
                "افزودن_کارمند": "add_employee",
                "افزودن_وابسته": "add_dependent",
                "خاتمه": "end_employment",
                "خاتمه_همکاری": "end_employment",
            }.get(action, action)
            if action not in {"add_employee", "add_dependent", "end_employment"}:
                raise ValueError(f"ردیف {row_number}: عملیات باید add_employee، add_dependent یا end_employment باشد.")
            national_id = normalize_national_id(raw.get("national_id"))
            if len(national_id) != 10:
                raise ValueError(f"ردیف {row_number}: کد ملی باید دقیقاً ۱۰ رقم باشد.")
            if national_id in seen:
                raise ValueError(f"ردیف {row_number}: کد ملی در همین فایل تکراری است.")
            company = _company_for_row(user, raw.get("company_code"), row_number)
            person = Person.objects.filter(national_id=national_id).first()
            employment_history = PersonEmployment.objects.filter(person=person) if person else PersonEmployment.objects.none()
            active_employment = employment_history.filter(status=PersonEmployment.Status.ACTIVE).first()

            if action == "add_employee":
                mobile = normalize_mobile(raw.get("mobile"))
                if len(mobile) != 11 or not mobile.startswith("09"):
                    raise ValueError(
                        f"ردیف {row_number}: برای ایجاد حساب بیمه‌شده، شماره همراه معتبر با قالب 09xxxxxxxxx الزامی است."
                    )
                if not _text(raw.get("first_name")) or not _text(raw.get("last_name")):
                    raise ValueError(f"ردیف {row_number}: نام و نام خانوادگی برای افزودن کارمند الزامی است.")
                birth_date = _parse_date(raw.get("birth_date"), row_number, "birth_date")
                if not birth_date or birth_date > timezone.localdate():
                    raise ValueError(f"ردیف {row_number}: تاریخ تولد معتبر و غیرآینده الزامی است.")
                if active_employment:
                    raise ValueError(f"ردیف {row_number}: این شخص در حال حاضر سابقه اشتغال فعال دارد؛ افزودن مجدد مجاز نیست.")
                if person and not employment_history.exists():
                    if person.company_id == company.pk:
                        raise ValueError(f"ردیف {row_number}: این شخص قبلاً در همین شرکت ثبت شده است.")
                    raise ValueError(f"ردیف {row_number}: تغییر شرکت باید از مسیر رسمی انتقال انجام شود.")
                if person and not employment_history.filter(company=company).exists():
                    raise ValueError(f"ردیف {row_number}: انتقال یا استخدام مجدد در شرکت دیگر باید از مسیر رسمی بررسی شود.")

            elif action == "add_dependent":
                # Dependents are linked to the primary insured person and do not
                # receive a separate login account or require a mobile number.
                mobile = normalize_mobile(raw.get("mobile"))
                relationship = _text(raw.get("relationship")).lower()
                allowed_relationships = {
                    Person.Relationship.SPOUSE, Person.Relationship.CHILD,
                    Person.Relationship.FATHER, Person.Relationship.MOTHER,
                    Person.Relationship.OTHER,
                }
                if relationship not in allowed_relationships:
                    raise ValueError(f"ردیف {row_number}: برای فرد تحت تکفل نسبت معتبر وارد کنید.")
                employee_national_id = normalize_national_id(raw.get("employee_national_id"))
                if len(employee_national_id) != 10:
                    raise ValueError(f"ردیف {row_number}: کد ملی بیمه‌شده اصلی معتبر نیست.")
                employee = Person.objects.filter(national_id=employee_national_id, is_active=True).first()
                staged_company_id = staged_employees.get(employee_national_id)
                if not employee and staged_company_id is None:
                    raise ValueError(f"ردیف {row_number}: بیمه‌شده اصلی پیدا نشد؛ ردیف کارمند اصلی باید پیش از فرد تحت تکفل باشد.")
                if staged_company_id is not None:
                    if staged_company_id != company.pk:
                        raise ValueError(f"ردیف {row_number}: فرد تحت تکفل باید با شرکت کارمند اصلی یکسان باشد.")
                else:
                    if employee.relationship != Person.Relationship.EMPLOYEE or employee.employee_id:
                        raise ValueError(f"ردیف {row_number}: کد ملی والد باید متعلق به بیمه‌شده اصلی باشد.")
                    employee_active = PersonEmployment.objects.filter(
                        person=employee, company=company, status=PersonEmployment.Status.ACTIVE
                    ).exists()
                    if not employee_active and not (
                        employee.company_id == company.pk
                        and not PersonEmployment.objects.filter(person=employee).exists()
                    ):
                        raise ValueError(f"ردیف {row_number}: بیمه‌شده اصلی در این شرکت اشتغال فعال ندارد.")
                if person:
                    raise ValueError(f"ردیف {row_number}: کد ملی فرد تحت تکفل قبلاً ثبت شده است.")
                if not _text(raw.get("first_name")) or not _text(raw.get("last_name")):
                    raise ValueError(f"ردیف {row_number}: نام و نام خانوادگی فرد تحت تکفل الزامی است.")
                birth_date = _parse_date(raw.get("birth_date"), row_number, "birth_date")
                if not birth_date or birth_date > timezone.localdate():
                    raise ValueError(f"ردیف {row_number}: تاریخ تولد معتبر و غیرآینده الزامی است.")

            else:
                if not person:
                    raise ValueError(f"ردیف {row_number}: شخصی با این کد ملی یافت نشد.")
                active_employments = PersonEmployment.objects.filter(
                    person=person, company=company, status=PersonEmployment.Status.ACTIVE
                )
                if active_employments.count() != 1:
                    raise ValueError(
                        f"ردیف {row_number}: باید دقیقاً یک سابقه اشتغال فعال در شرکت انتخاب‌شده وجود داشته باشد."
                    )

            normalized_row = {
                "action": action,
                "national_id": national_id,
                "company_id": company.pk,
                "company_code": company.code,
                "first_name": _text(raw.get("first_name"))[:100],
                "last_name": _text(raw.get("last_name"))[:100],
                "birth_date": birth_date.isoformat() if birth_date else None,
                "personnel_code": _text(raw.get("personnel_code"))[:50],
                "mobile": normalize_mobile(raw.get("mobile")),
                "iban": _text(raw.get("iban")).replace(" ", "").upper()[:34],
                "relationship": _text(raw.get("relationship")).lower(),
                "employee_national_id": normalize_national_id(raw.get("employee_national_id")),
                "source_row": row_number,
            }
            valid.append(normalized_row)
            seen.add(national_id)
            if action == "add_employee":
                staged_employees[national_id] = company.pk
        except (ValueError, ValidationError, PermissionDenied) as exc:
            errors.append(str(exc))
    return valid, errors

def _claims_text(value):
    """Normalize invisible whitespace commonly emitted by insurer Excel exports."""
    value = _roster_text(value)
    value = value.replace("\u00a0", " ").replace("\u200b", "").replace("\u200c", "")
    value = value.replace("\u200d", "").replace("\ufeff", "")
    return re.sub(r"\s+", " ", value).strip()


def _claims_national_id(value):
    """Keep leading zeroes when Excel has converted a 9-digit national ID to a number."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    raw = _claims_text(value)
    if re.fullmatch(r"\d+\.0+", raw):
        raw = raw.split(".", 1)[0]
    national_id = normalize_national_id(raw)
    if 0 < len(national_id) < 10:
        national_id = national_id.zfill(10)
    return national_id


def _error_columns_for_message(profile, message):
    message = str(message)
    if profile == "claims":
        rules = (
            (("شماره پرونده",), (2,)),
            (("کد ملی بیمار", "بیمار با این کد ملی", "شخص فعال با کد ملی"), (3,)),
            (("کد ملی بیمه‌شده اصلی", "بیمه‌شده اصلی با این کد ملی", "ارتباط ثبت‌شده بیمار"), (6,)),
            (("گروه هزینه",), (7,)),
            (("تاریخ ثبت هزینه",), (8,)),
            (("تاریخ هزینه",), (9,)),
            (("بیمه‌گذار/مرکز درمانی", "نام بیمه‌گذار", "مرکز درمانی"), (10,)),
            (("تاریخ پرداخت",), (11,)),
            (("مبلغ اظهارشده", "مبلغ اظهار شده"), (12,)),
            (("مبلغ تأییدشده", "مبلغ تائید شده"), (13,)),
            (("مبلغ پرداختی", "قابل پرداخت"), (14,)),
            (("وضعیت",), (15,)),
        )
    elif profile == "insured_roster":
        rules = (
            (("بیمه‌گذار", "نام شرکت"), (4,)),
            (("کد بیمه‌شده و کد بیمه‌شده اصلی",), (5, 8)),
            (("کد بیمه‌شده اصلی",), (8,)),
            (("کد بیمه‌شده",), (5,)),
            (("کد ملی",), (23,)),
            (("نام و نام خانوادگی",), (13, 14)),
            (("نام خانوادگی",), (14,)),
            (("نام",), (13,)),
            (("تاریخ تولد",), (17, 19, 20)),
            (("شماره همراه", "موبایل"), (7,)),
            (("شبا",), (28,)),
            (("شروع و پایان پوشش", "بازه شروع و پایان پوشش"), (25, 26)),
            (("شماره بیمه‌نامه",), (2,)),
            (("نسبت", "فرد فرعی"), (16, 31)),
            (("حق بیمه",), (30,)),
        )
    else:
        return ()
    for phrases, columns in rules:
        if any(phrase in message for phrase in phrases):
            return columns
    return ()


def _structured_error_rows(profile, errors):
    result = []
    for message in errors:
        match = re.search(r"ردیف\s+(\d+)", str(message))
        if not match:
            continue
        row_number = int(match.group(1))
        result.append({
            "row_number": row_number,
            "message": str(message),
            "columns": list(_error_columns_for_message(profile, message)),
        })
    return result


def _claims_header_normalized(value):
    value = _roster_normalized_text(value)
    value = (
        value.replace("ة", "ه")
        .replace("أ", "ا")
        .replace("إ", "ا")
        .replace("ؤ", "و")
        .replace("ئ", "ی")
    )
    # Ignore all layout punctuation and spacing, including a trailing
    # non-breaking space or an Excel-exported line break in a header cell.
    return re.sub(r"[\W_]+", "", value, flags=re.UNICODE)


def _claim_company_for_service_date(
    person, primary, service_date, employment_by_person,
    roster_coverages_by_person, row_number,
):
    histories = employment_by_person.get(primary.pk, [])
    matching = [
        employment for employment in histories
        if (
            employment.valid_from is None or employment.valid_from <= service_date
        ) and (
            employment.valid_until is None or employment.valid_until >= service_date
        )
    ]
    if len(matching) > 1:
        raise ValueError(f"ردیف {row_number}: سوابق اشتغال در تاریخ هزینه هم‌پوشانی دارند.")

    roster_records = roster_coverages_by_person.get(primary.pk, [])
    covered = [
        record for record in roster_records
        if (
            record.coverage_start and record.coverage_end
            and record.coverage_start <= service_date <= record.coverage_end
        )
    ]
    covered_company_ids = {record.company_id for record in covered}
    if len(covered_company_ids) > 1:
        raise ValueError(
            f"ردیف {row_number}: در تاریخ هزینه، سوابق فهرست بیمه‌شدگان به بیش از یک شرکت اشاره می‌کنند."
        )

    if matching:
        employment = matching[0]
        if not employment.company.is_active:
            raise ValueError(f"ردیف {row_number}: شرکت محل اشتغال در تاریخ هزینه غیرفعال است.")
        if covered_company_ids and covered_company_ids != {employment.company_id}:
            raise ValueError(
                f"ردیف {row_number}: سابقه اشتغال و سابقه پوشش بیمه‌ای درباره شرکت با هم مغایرت دارند."
            )
        return employment.company_id

    if covered_company_ids:
        covered_company_id = next(iter(covered_company_ids))
        if not covered[0].company.is_active:
            raise ValueError(f"ردیف {row_number}: شرکت ثبت‌شده در سابقه پوشش بیمه‌ای غیرفعال است.")
        return covered_company_id

    if histories or roster_records:
        raise ValueError(
            f"ردیف {row_number}: برای تاریخ هزینه، سابقه اشتغال یا پوشش بیمه‌ای معتبر پیدا نشد."
        )

    company_id = primary.company_id or person.company_id
    if not company_id:
        raise ValueError(f"ردیف {row_number}: شرکت بیمه‌شده اصلی قابل تعیین نیست.")
    return company_id


def _preview_insurer_claims(user, upload, header_row):
    """Preview the fixed 15-column health-claims export supplied by the insurer."""
    if not (
        has_global_access(user)
        or has_role(user, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code="health")
    ):
        raise PermissionDenied("ورود فایل خسارت این منبع فقط برای مدیر سامانه یا کارشناس مجاز درمان امکان‌پذیر است.")

    workbook = load_workbook(upload, read_only=True, data_only=True)
    valid, errors, parsed = [], [], []
    try:
        sheet = workbook.active
        headers = next(
            sheet.iter_rows(min_row=header_row, max_row=header_row, values_only=True),
            None,
        )
        if not headers:
            raise ValueError("ردیف عنوان ستون‌های فایل خسارت خالی است.")

        expected_headers = {
            0: "ردیف",
            1: "شماره پرونده",
            2: "کد ملی بیمار",
            3: "نام بیمار",
            4: "نام بیمه شده اصلی",
            5: "کد ملی بیمه شده اصلی",
            6: "گروه هزینه",
            7: "تاریخ ثبت هزینه",
            8: "تاریخ هزینه",
            9: "نام بیمه گذار/ مرکز درمانی",
            10: "تاریخ پرداخت",
            11: "مبلغ اظهار شده",
            12: "مبلغ تائید شده",
            13: "مبلغ پرداختی",
            14: "وضعیت",
        }
        header_aliases = {
            "شماره پرونده": ("شمارهپرونده", "شمارهپروندهخسارت", "شمارهپروندهدرمانی"),
            "نام بیمه گذار/ مرکز درمانی": (
                "نامبیمهگذارمرکزدرمانی", "نامبیمهگذارمرکزدرمانیمنبع",
            ),
            "مبلغ تائید شده": ("مبلغتائیدشده", "مبلغتاییدشده"),
        }
        for index, expected in expected_headers.items():
            raw_header = headers[index] if index < len(headers) else ""
            actual = _claims_header_normalized(raw_header)
            expected_key = _claims_header_normalized(expected)
            accepted = header_aliases.get(expected, (expected_key,))
            if not any(_claims_header_normalized(alias) in actual for alias in accepted):
                raise ValueError(
                    f"ستون {get_column_letter(index + 1)} با قالب ثابت فایل خسارت‌ها مطابقت ندارد؛ "
                    f"عنوان مورد انتظار «{expected}» و عنوان موجود «{_roster_text(raw_header)}» است."
                )
        if any(_roster_normalized_text(value) for value in headers[15:]):
            raise ValueError("قالب ثابت فهرست خسارت‌ها باید از ستون A تا O باشد؛ ستون داده اضافی پذیرفته نمی‌شود.")

        for row_number, row in enumerate(
            sheet.iter_rows(min_row=header_row + 1, values_only=True),
            start=header_row + 1,
        ):
            if not any(value not in (None, "") for value in row):
                continue
            try:
                if any(value not in (None, "") for value in row[15:]):
                    raise ValueError(
                        f"ردیف {row_number}: قالب ثابت خسارت‌ها فقط تا ستون O است؛ داده اضافی پذیرفته نمی‌شود."
                    )
                cells = list(row[:15])
                if len(cells) < 15:
                    cells.extend([None] * (15 - len(cells)))
                source_number = _roster_text(cells[1])
                national_id = _claims_national_id(cells[2])
                patient_name = _roster_text(cells[3])
                primary_insured_name = _roster_text(cells[4])
                primary_national_id = _claims_national_id(cells[5])
                service_type = _claims_text(cells[6])
                registered_date = _parse_date(cells[7], row_number, "registered_date")
                service_date = _parse_date(cells[8], row_number, "service_date")
                source_organization = _roster_text(cells[9])
                source_payment_date = _parse_date(cells[10], row_number, "payment_date")
                requested_amount = _parse_amount(cells[11], row_number, "requested_amount")
                assessed_amount = _parse_amount(cells[12], row_number, "assessed_amount")
                payable_amount = _parse_amount(cells[13], row_number, "payable_amount")
                source_status = _roster_text(cells[14])
                normalized_status = _claims_header_normalized(source_status)

                if not source_number or len(source_number) > 120:
                    raise ValueError(f"ردیف {row_number}: شماره پرونده منبع خالی یا بیش از حد مجاز است.")
                if len(national_id) != 10 or not national_id.isdigit():
                    raise ValueError(f"ردیف {row_number}: کد ملی بیمار باید دقیقاً ۱۰ رقم باشد.")
                if len(primary_national_id) != 10 or not primary_national_id.isdigit():
                    raise ValueError(f"ردیف {row_number}: کد ملی بیمه‌شده اصلی باید دقیقاً ۱۰ رقم باشد.")
                if not service_type:
                    raise ValueError(f"ردیف {row_number}: گروه هزینه خالی است؛ مقدار ستون G را تکمیل کنید.")
                if len(service_type) > 120:
                    raise ValueError(
                        f"ردیف {row_number}: گروه هزینه {len(service_type)} نویسه دارد و حداکثر ۱۲۰ نویسه مجاز است."
                    )
                if not registered_date or not service_date:
                    raise ValueError(f"ردیف {row_number}: تاریخ ثبت هزینه و تاریخ هزینه الزامی است.")
                if not source_organization:
                    raise ValueError(f"ردیف {row_number}: نام بیمه‌گذار/مرکز درمانی در منبع خالی است.")
                if assessed_amount > requested_amount:
                    raise ValueError(f"ردیف {row_number}: مبلغ تأییدشده نمی‌تواند از مبلغ اظهارشده بیشتر باشد.")
                if payable_amount > assessed_amount:
                    raise ValueError(f"ردیف {row_number}: مبلغ پرداختی/قابل پرداخت نمی‌تواند از مبلغ تأییدشده بیشتر باشد.")

                if normalized_status == _claims_header_normalized("پرداخت"):
                    if payable_amount <= 0 or not source_payment_date:
                        raise ValueError(f"ردیف {row_number}: ردیف «پرداخت» باید مبلغ مثبت و تاریخ پرداخت معتبر داشته باشد.")
                    claim_status = Claim.Status.PAID
                    paid_amount = payable_amount
                    actual_payment_date = source_payment_date
                elif normalized_status == _claims_header_normalized("در دست پرداخت"):
                    claim_status = Claim.Status.APPROVED
                    paid_amount = Decimal("0")
                    actual_payment_date = None
                else:
                    raise ValueError(
                        f"ردیف {row_number}: وضعیت «{source_status}» شناخته‌شده نیست؛ "
                        "فقط «پرداخت» و «در دست پرداخت» پذیرفته می‌شود."
                    )

                parsed.append({
                    "source_row": row_number,
                    "source_file_row": _roster_text(cells[0]),
                    "source_claim_number": source_number,
                    "national_id": national_id,
                    "primary_national_id": primary_national_id,
                    "patient_name": patient_name,
                    "primary_insured_name": primary_insured_name,
                    "service_type": service_type,
                    "registered_date": registered_date,
                    "service_date": service_date,
                    "source_organization": source_organization,
                    "source_payment_date": source_payment_date,
                    "requested_amount": requested_amount,
                    "assessed_amount": assessed_amount,
                    "payable_amount": payable_amount,
                    "source_status": source_status,
                    "claim_status": claim_status,
                    "paid_amount": paid_amount,
                    "payment_date": actual_payment_date,
                })
            except (ValueError, ValidationError) as exc:
                errors.append(str(exc))

        requested_national_ids = {
            identifier
            for item in parsed
            for identifier in (item["national_id"], item["primary_national_id"])
        }
        people_by_national_id = {}
        for id_chunk in _chunks(requested_national_ids):
            for person in Person.objects.filter(
                national_id__in=id_chunk
            ).select_related("employee"):
                people_by_national_id[person.national_id] = person

        primary_people = {}
        for item in parsed:
            person = people_by_national_id.get(item["national_id"])
            primary = (
                people_by_national_id.get(item["primary_national_id"])
                if item["primary_national_id"] else None
            )
            if person and primary:
                primary_people[primary.pk] = primary

        employment_by_person = {}
        primary_ids = set(primary_people)
        for id_chunk in _chunks(primary_ids):
            for employment in PersonEmployment.objects.filter(
                person_id__in=id_chunk
            ).select_related("company").order_by("person_id", "valid_from", "pk"):
                employment_by_person.setdefault(employment.person_id, []).append(employment)

        roster_coverages_by_person = {}
        for id_chunk in _chunks(primary_ids):
            for coverage in InsuredRosterRecord.objects.filter(
                person_id__in=id_chunk
            ).select_related("company").only(
                "person_id", "company_id", "coverage_start", "coverage_end",
                "company__is_active",
            ):
                roster_coverages_by_person.setdefault(coverage.person_id, []).append(coverage)

        seen_fingerprints = set()
        fingerprints = []
        for item in parsed:
            row_number = item["source_row"]
            try:
                person = people_by_national_id.get(item["national_id"])
                primary = (
                    people_by_national_id.get(item["primary_national_id"])
                    if item["primary_national_id"] else None
                )
                if not person:
                    raise ValueError(
                        f"ردیف {row_number}: بیمار با این کد ملی در سامانه ثبت نشده است؛ "
                        "ابتدا فهرست بیمه‌شدگان را تأیید و ثبت کنید یا کد ملی را اصلاح کنید."
                    )
                if not person.is_active:
                    raise ValueError(f"ردیف {row_number}: پرونده بیمار در سامانه غیرفعال است.")
                if not primary:
                    raise ValueError(
                        f"ردیف {row_number}: بیمه‌شده اصلی با این کد ملی در سامانه ثبت نشده است؛ "
                        "ابتدا فهرست بیمه‌شدگان را تأیید و ثبت کنید یا کد ملی را اصلاح کنید."
                    )
                if not primary.is_active:
                    raise ValueError(f"ردیف {row_number}: پرونده بیمه‌شده اصلی در سامانه غیرفعال است.")
                actual_primary = person.employee if person.employee_id else person
                if actual_primary.pk != primary.pk:
                    raise ValueError(
                        f"ردیف {row_number}: کد ملی بیمه‌شده اصلی فایل با ارتباط ثبت‌شده بیمار در سامانه مطابقت ندارد."
                    )

                company_id = _claim_company_for_service_date(
                    person, primary, item["service_date"],
                    employment_by_person, roster_coverages_by_person, row_number,
                )

                fingerprint_payload = "|".join(str(value or "") for value in (
                    item["source_claim_number"], item["national_id"],
                    item["primary_national_id"], item["patient_name"],
                    item["primary_insured_name"], item["service_type"],
                    item["registered_date"].isoformat(), item["service_date"].isoformat(),
                    item["source_organization"],
                    item["source_payment_date"].isoformat() if item["source_payment_date"] else "",
                    item["requested_amount"], item["assessed_amount"],
                    item["payable_amount"], item["source_status"],
                ))
                fingerprint = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()
                if fingerprint in seen_fingerprints:
                    raise ValueError(f"ردیف {row_number}: این قلم هزینه عیناً در فایل تکرار شده است.")
                seen_fingerprints.add(fingerprint)
                fingerprints.append(f"ExcelClaims:v1:{fingerprint}")

                item.update({
                    "claim_number": "IMP-" + secrets.token_hex(12).upper(),
                    "person_id": person.pk,
                    "primary_insured_id": primary.pk,
                    "company_snapshot_id": company_id,
                    "contract_id": None,
                    "contract_number_snapshot": "",
                    "insurer_id": None,
                    "source_reference": (
                        f"ExcelClaims:v1:{fingerprint}|row={row_number}"
                        f"|status={item['source_status'][:18]}"
                        f"|date={item['source_payment_date'].isoformat() if item['source_payment_date'] else '-'}"
                        f"|org={item['source_organization'][:35]}"
                    )[:200],
                    "source_duplicate_status": Claim.DuplicateStatus.NOT_DECLARED,
                    "source_duplicate_reference": "",
                    "source_duplicate_note": "",
                    "source_duplicate_reported_at": None,
                    "source_duplicate_reported_by_id": None,
                    "registered_date": item["registered_date"].isoformat(),
                    "service_date": item["service_date"].isoformat(),
                    "source_registered_date": None,
                    "source_payment_date": (
                        item["source_payment_date"].isoformat()
                        if item["source_payment_date"] else None
                    ),
                    "payment_date": (
                        item["payment_date"].isoformat() if item["payment_date"] else None
                    ),
                    "requested_amount": str(item["requested_amount"]),
                    "assessed_amount": str(item["assessed_amount"]),
                    "payable_amount": str(item["payable_amount"]),
                    "paid_amount": str(item["paid_amount"]),
                    "status": item["claim_status"],
                    "imported_at": timezone.now().isoformat(),
                    "requires_internal_review": False,
                    "line_code": "health",
                })
                valid.append(item)
            except (ValueError, ValidationError) as exc:
                errors.append(str(exc))

        existing_reference_prefixes = set()
        for reference_chunk in _chunks(fingerprints):
            reference_filter = models.Q()
            for reference in reference_chunk:
                reference_filter |= models.Q(source_reference__startswith=reference + "|")
            if reference_chunk:
                existing_reference_prefixes.update(
                    value.split("|row=", 1)[0]
                    for value in Claim.objects.filter(reference_filter)
                    .values_list("source_reference", flat=True)
                )
        if existing_reference_prefixes:
            retained = []
            for item in valid:
                reference_prefix = item["source_reference"].split("|row=", 1)[0]
                if reference_prefix in existing_reference_prefixes:
                    errors.append(
                        f"ردیف {item['source_row']}: این قلم هزینه قبلاً از همین فایل منبع وارد شده است؛ "
                        "ثبت دوباره آن مجاز نیست."
                    )
                else:
                    retained.append(item)
            valid = retained
    finally:
        workbook.close()

    return valid, errors


def _preview_claims(user, mapped_rows):
    is_insurer = has_role(user, RoleAssignment.Role.INSURER_REP) and not has_global_access(user)
    insurer_ids = insurer_ids_for(user) if is_insurer else set()
    if is_insurer and len(insurer_ids) != 1:
        raise PermissionDenied("نماینده بیمه‌گر باید دقیقاً به یک بیمه‌گر فعال منتسب باشد.")
    insurer_id = next(iter(insurer_ids)) if is_insurer else None
    valid, errors, seen = [], [], set()
    line_choices = dict(InsuranceLine.choices)
    for row_number, raw in mapped_rows:
        try:
            source_number = _text(raw.get("claim_number"))
            national_id = normalize_national_id(raw.get("national_id"))
            service_type = _text(raw.get("service_type"))
            contract_code = _text(raw.get("contract_number"))
            line_code = _text(raw.get("line_code")).lower()
            service_date = _parse_date(raw.get("service_date"), row_number, "service_date")
            if not source_number or not national_id or not service_type or not contract_code or not service_date or not line_code:
                raise ValueError(f"ردیف {row_number}: شناسه پرونده، کد ملی، نوع خدمت، شماره قرارداد و تاریخ خدمت الزامی است.")
            if len(source_number) > 120:
                raise ValueError(f"ردیف {row_number}: شماره پرونده منبع بیش از حد مجاز است.")
            if line_code not in line_choices:
                raise ValueError(f"ردیف {row_number}: کد رشته بیمه معتبر نیست.")
            if not is_insurer and not has_global_access(user) and has_role(user, RoleAssignment.Role.INSURANCE_SPECIALIST):
                if not has_role(user, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code=line_code):
                    raise ValueError(f"ردیف {row_number}: رشته بیمه خارج از محدوده انتصاب شماست.")
            if source_number in seen:
                raise ValueError(f"ردیف {row_number}: شماره پرونده منبع در همین فایل تکراری است.")
            person = Person.objects.filter(national_id=national_id, is_active=True).first()
            if not person:
                raise ValueError(f"ردیف {row_number}: شخص فعال با کد ملی واردشده یافت نشد.")
            primary = person.employee if person.employee_id else person
            history = PersonEmployment.objects.filter(person=primary)
            if service_date:
                matching = history.filter(
                    models.Q(valid_from__isnull=True) | models.Q(valid_from__lte=service_date)
                ).filter(
                    models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=service_date)
                ).order_by("-valid_from", "-pk")
                if matching.count() > 1:
                    raise ValueError(f"ردیف {row_number}: سوابق اشتغال در تاریخ خدمت هم‌پوشانی دارند.")
                employment = matching.first()
            else:
                employment = history.filter(status=PersonEmployment.Status.ACTIVE).first()
            company_id = employment.company_id if employment else None
            if not company_id and not history.exists():
                company_id = primary.company_id or person.company_id
            if not company_id:
                raise ValueError(f"ردیف {row_number}: شرکت شخص در تاریخ خدمت قابل تعیین نیست.")
            contract_qs = Contract.objects.filter(
                code=contract_code,
                line=line_code,
                companies__id=company_id,
                start_date__lte=service_date,
                end_date__gte=service_date,
                is_active=True,
                status=Contract.Status.ACTIVE,
            )
            if is_insurer:
                contract_qs = contract_qs.filter(insurer_id=insurer_id)
            if contract_qs.count() != 1:
                raise ValueError(f"ردیف {row_number}: قرارداد یکتای منطبق با شرکت، رشته و تاریخ خدمت پیدا نشد.")
            contract = contract_qs.select_related("insurer").first()
            if Claim.objects.filter(insurer=contract.insurer, source_claim_number=source_number).exists():
                raise ValueError(f"ردیف {row_number}: این شماره پرونده قبلاً از همین بیمه‌گر وارد شده است.")
            amounts = {
                key: _parse_amount(raw.get(key), row_number, key)
                for key in ("requested_amount", "assessed_amount", "payable_amount", "paid_amount")
            }
            dates = {
                key: _parse_date(raw.get(key), row_number, key)
                for key in ("registered_date", "source_registered_date", "payment_date")
            }
            if amounts["assessed_amount"] > amounts["requested_amount"]:
                raise ValueError(f"ردیف {row_number}: مبلغ ارزیابی‌شده نمی‌تواند از مبلغ درخواستی بیشتر باشد.")
            if amounts["assessed_amount"] and amounts["payable_amount"] > amounts["assessed_amount"]:
                raise ValueError(f"ردیف {row_number}: مبلغ قابل پرداخت نمی‌تواند از مبلغ ارزیابی‌شده بیشتر باشد.")
            if amounts["paid_amount"] > amounts["payable_amount"]:
                raise ValueError(f"ردیف {row_number}: مبلغ پرداخت‌شده از مبلغ قابل پرداخت بیشتر است.")
            if dates["payment_date"] and not amounts["paid_amount"]:
                raise ValueError(f"ردیف {row_number}: تاریخ پرداخت بدون مبلغ پرداخت‌شده مجاز نیست.")
            duplicate_raw = _text(raw.get("source_duplicate_status")).lower()
            duplicate = duplicate_raw in {"1", "yes", "true", "duplicate", "declared_duplicate", "تکراری"}
            duplicate_reference = _text(raw.get("source_duplicate_reference"))
            if duplicate and not is_insurer:
                raise ValueError(f"ردیف {row_number}: اعلام تکراری بودن فقط توسط نماینده بیمه‌گر پذیرفته می‌شود.")
            if duplicate and not duplicate_reference:
                raise ValueError(f"ردیف {row_number}: برای اعلام تکراری بودن، شماره پرونده اصلی الزامی است.")
            valid.append({
                "claim_number": "IMP-" + secrets.token_hex(12).upper(),
                "source_claim_number": source_number,
                "national_id": national_id,
                "person_id": person.pk,
                "primary_insured_id": primary.pk,
                "company_snapshot_id": company_id,
                "service_type": service_type[:120],
                "service_date": service_date.isoformat(),
                "registered_date": (dates["registered_date"] or timezone.localdate()).isoformat(),
                "source_registered_date": dates["source_registered_date"].isoformat() if dates["source_registered_date"] else None,
                "contract_id": contract.pk,
                "contract_number_snapshot": contract.code,
                "insurer_id": contract.insurer_id,
                "source_duplicate_status": Claim.DuplicateStatus.DECLARED_DUPLICATE if duplicate else Claim.DuplicateStatus.NOT_DECLARED,
                "source_duplicate_reference": duplicate_reference[:120],
                "source_duplicate_note": _text(raw.get("source_duplicate_note"))[:4000],
                "source_duplicate_reported_at": timezone.now().isoformat() if duplicate else None,
                "source_duplicate_reported_by_id": user.pk if duplicate else None,
                **{key: str(value) for key, value in amounts.items()},
                **{key: value.isoformat() if value else None for key, value in dates.items()},
                "source_reference": "Excel import",
                "imported_at": timezone.now().isoformat(),
                "_row": row_number,
            })
            seen.add(source_number)
        except (ValueError, ValidationError, PermissionDenied) as exc:
            errors.append(str(exc))
    return valid, errors


def _preview_assets(user, mapped_rows):
    valid, errors, seen_assets, seen_policies = [], [], set(), set()
    asset_types = dict(InsuredAsset.Type.choices)
    owner_types = {"company", "person"}
    valuation_methods = {
        AssetValuation.Method.FORMAL,
        AssetValuation.Method.EXPERT,
        AssetValuation.Method.DECLARED,
    }
    today = timezone.localdate()

    for row_number, raw in mapped_rows:
        try:
            asset_code = _text(raw.get("asset_code"))
            name = _text(raw.get("name"))
            asset_type = _text(raw.get("asset_type")).lower()
            owner_type = _text(raw.get("owner_type")).lower()
            contract_code = _text(raw.get("contract_number"))
            policy_number = _text(raw.get("policy_number"))
            if not all((asset_code, name, asset_type, owner_type, contract_code, policy_number)):
                raise ValueError(f"ردیف {row_number}: کد و عنوان دارایی، نوع مالک، نوع دارایی، شماره قرارداد و شماره بیمه‌نامه الزامی است.")
            if len(asset_code) > 80 or len(name) > 250 or len(policy_number) > 100:
                raise ValueError(f"ردیف {row_number}: طول کد/عنوان دارایی یا شماره بیمه‌نامه بیش از حد مجاز است.")
            if asset_type not in asset_types:
                raise ValueError(f"ردیف {row_number}: نوع دارایی معتبر نیست.")
            if owner_type not in owner_types:
                raise ValueError(f"ردیف {row_number}: مالک باید company یا person باشد.")
            if asset_code in seen_assets or InsuredAsset.objects.filter(asset_code=asset_code).exists():
                raise ValueError(f"ردیف {row_number}: کد دارایی تکراری است.")
            if policy_number in seen_policies or AssetPolicyPeriod.objects.filter(policy_number=policy_number).exists():
                raise ValueError(f"ردیف {row_number}: شماره بیمه‌نامه تکراری است.")

            contract = Contract.objects.filter(
                code=contract_code,
                status=Contract.Status.ACTIVE,
                is_active=True,
            ).select_related("insurer").first()
            if not contract:
                raise ValueError(f"ردیف {row_number}: قرارداد فعال با شماره {contract_code} یافت نشد.")
            if not has_global_access(user) and not has_role(
                user, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code=contract.line
            ):
                raise ValueError(f"ردیف {row_number}: رشته قرارداد خارج از انتصاب فعال شماست.")

            company = None
            person = None
            if owner_type == "company":
                company_code = _text(raw.get("company_code"))
                if not company_code:
                    raise ValueError(f"ردیف {row_number}: کد شرکت مالک الزامی است.")
                company = Company.objects.filter(code=company_code, is_active=True).first()
                if not company:
                    raise ValueError(f"ردیف {row_number}: شرکت فعال با این کد پیدا نشد.")
                if _text(raw.get("owner_national_id")):
                    raise ValueError(f"ردیف {row_number}: برای دارایی شرکتی، کد ملی مالک باید خالی باشد.")
                company_id = company.pk
            else:
                national_id = normalize_national_id(raw.get("owner_national_id"))
                if len(national_id) != 10:
                    raise ValueError(f"ردیف {row_number}: برای دارایی شخصی، کد ملی مالک الزامی و باید ۱۰ رقمی باشد.")
                if _text(raw.get("company_code")):
                    raise ValueError(f"ردیف {row_number}: برای دارایی شخصی، ستون کد شرکت باید خالی باشد.")
                person = Person.objects.filter(national_id=national_id, is_active=True).first()
                if not person:
                    raise ValueError(f"ردیف {row_number}: مالک شخصی فعال با این کد ملی پیدا نشد.")
                primary = person.employee if person.employee_id else person
                history = PersonEmployment.objects.filter(person=primary)
                employment = history.filter(status=PersonEmployment.Status.ACTIVE).filter(
                    models.Q(valid_from__isnull=True) | models.Q(valid_from__lte=today)
                ).filter(
                    models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=today)
                ).order_by("-valid_from", "-pk").first()
                company_id = employment.company_id if employment else (
                    (primary.company_id or person.company_id) if not history.exists() else None
                )
                if not company_id:
                    raise ValueError(f"ردیف {row_number}: شرکت محل اشتغال فعلی مالک شخصی قابل تعیین نیست.")
                if person.company_id and person.company_id != company_id:
                    raise ValueError(
                        f"ردیف {row_number}: شرکت ثبت‌شده در مشخصات مالک با سابقه اشتغال فعلی او مغایرت دارد؛ ابتدا سوابق شرکت اصلاح شود."
                    )
            if not contract.companies.filter(pk=company_id).exists():
                raise ValueError(f"ردیف {row_number}: قرارداد برای شرکت مالک این دارایی تعریف نشده است.")

            insured_value = _parse_amount(raw.get("insured_value"), row_number, "insured_value")
            market_value = _parse_amount(raw.get("market_value"), row_number, "market_value")
            if insured_value <= 0 or market_value <= 0:
                raise ValueError(f"ردیف {row_number}: ارزش بیمه‌شده و ارزش روز باید بزرگ‌تر از صفر باشند.")
            policy_start = _parse_date(raw.get("policy_start"), row_number, "policy_start")
            policy_end = _parse_date(raw.get("policy_end"), row_number, "policy_end")
            valuation_date = _parse_date(raw.get("valuation_date"), row_number, "valuation_date")
            if not policy_start or not policy_end or not valuation_date or policy_end < policy_start:
                raise ValueError(f"ردیف {row_number}: تاریخ شروع/پایان پوشش و تاریخ ارزیابی باید معتبر باشند.")
            if policy_start < contract.start_date or policy_end > contract.end_date:
                raise ValueError(f"ردیف {row_number}: بازه بیمه‌نامه باید داخل بازه قرارداد باشد.")
            if valuation_date > today:
                raise ValueError(f"ردیف {row_number}: تاریخ ارزیابی نمی‌تواند در آینده باشد.")
            valuation_method = _text(raw.get("valuation_method")).lower()
            if valuation_method not in valuation_methods:
                raise ValueError(f"ردیف {row_number}: روش ارزیابی باید formal، expert یا declared باشد.")

            plate_number = _text(raw.get("plate_number"))
            vin = _text(raw.get("vin"))
            engine_number = _text(raw.get("engine_number"))
            make = _text(raw.get("make"))
            model_name = _text(raw.get("model_name"))
            model_year_raw = _text(raw.get("model_year")).translate(PERSIAN_DIGITS)
            model_year = None
            if asset_type == InsuredAsset.Type.VEHICLE:
                if not plate_number:
                    raise ValueError(f"ردیف {row_number}: شماره پلاک برای دارایی خودرو الزامی است.")
                if model_year_raw:
                    try:
                        model_year = int(model_year_raw)
                    except ValueError:
                        raise ValueError(f"ردیف {row_number}: سال ساخت خودرو باید عددی باشد.")
                    if not 1886 <= model_year <= today.year + 1:
                        raise ValueError(f"ردیف {row_number}: سال ساخت خودرو خارج از بازه معتبر است.")
            elif any((plate_number, vin, engine_number, make, model_name, model_year_raw)):
                raise ValueError(f"ردیف {row_number}: مشخصات خودرو فقط برای نوع vehicle مجاز است.")

            valid.append({
                "asset_code": asset_code,
                "name": name,
                "asset_type": asset_type,
                "owner_type": owner_type,
                "company_id": company.pk if company else None,
                "company_code": company.code if company else "",
                "person_id": person.pk if person else None,
                "owner_national_id": person.national_id if person else "",
                "identifier": _text(raw.get("identifier"))[:120],
                "location": _text(raw.get("location"))[:250],
                "insured_value": str(insured_value),
                "contract_id": contract.pk,
                "contract_number": contract.code,
                "insurer_id": contract.insurer_id,
                "policy_number": policy_number,
                "policy_start": policy_start.isoformat(),
                "policy_end": policy_end.isoformat(),
                "valuation_date": valuation_date.isoformat(),
                "market_value": str(market_value),
                "valuation_method": valuation_method,
                "plate_number": plate_number[:40],
                "vin": vin[:80],
                "engine_number": engine_number[:80],
                "make": make[:100],
                "model_name": model_name[:100],
                "model_year": model_year,
                "source_row": row_number,
            })
            seen_assets.add(asset_code)
            seen_policies.add(policy_number)
        except (ValueError, ValidationError, PermissionDenied) as exc:
            errors.append(str(exc))
    return valid, errors


def _preview_contracts(user, mapped_rows):
    valid, errors, seen = [], [], set()
    allowed_lines = line_codes_for(user, role=RoleAssignment.Role.INSURANCE_SPECIALIST)
    for row_number, raw in mapped_rows:
        try:
            code = _text(raw.get("code"))
            title = _text(raw.get("title"))
            insurer_name = _text(raw.get("insurer_name"))
            line = _text(raw.get("line"))
            if not all((code, title, insurer_name, line)):
                raise ValueError(f"ردیف {row_number}: شماره، عنوان، بیمه‌گر و رشته قرارداد الزامی است.")
            if line not in dict(InsuranceLine.choices):
                raise ValueError(f"ردیف {row_number}: رشته بیمه معتبر نیست.")
            if not has_global_access(user) and "*" not in allowed_lines and line not in allowed_lines:
                raise ValueError(f"ردیف {row_number}: رشته قرارداد خارج از انتصاب شماست.")
            if code in seen or Contract.objects.filter(code=code).exists():
                raise ValueError(f"ردیف {row_number}: شماره قرارداد تکراری است.")
            insurer = Insurer.objects.filter(name=insurer_name, is_active=True).first()
            if not insurer:
                raise ValueError(f"ردیف {row_number}: بیمه‌گر فعال با نام دقیق «{insurer_name}» یافت نشد.")
            company_codes = [part.strip() for part in _text(raw.get("company_codes")).replace(",", ";").split(";") if part.strip()]
            if not company_codes or len(company_codes) != len(set(company_codes)):
                raise ValueError(f"ردیف {row_number}: کد شرکت‌ها خالی یا تکراری است.")
            companies = list(Company.objects.filter(code__in=company_codes, is_active=True))
            if len(companies) != len(company_codes):
                raise ValueError(f"ردیف {row_number}: یک یا چند کد شرکت فعال و معتبر نیست.")
            start_date = _parse_date(raw.get("start_date"), row_number, "start_date")
            end_date = _parse_date(raw.get("end_date"), row_number, "end_date")
            effective_date = _parse_date(raw.get("effective_date"), row_number, "effective_date")
            if not start_date or not end_date or not effective_date or end_date < start_date:
                raise ValueError(f"ردیف {row_number}: بازه قرارداد یا تاریخ اثر معتبر نیست.")
            if not start_date <= effective_date <= end_date:
                raise ValueError(f"ردیف {row_number}: تاریخ اثر باید داخل بازه قرارداد باشد.")
            description = _text(raw.get("revision_description"))
            if len(description) < 5:
                raise ValueError(f"ردیف {row_number}: شرح نسخه باید حداقل ۵ نویسه باشد.")
            valid.append({
                "code": code[:80],
                "title": title[:250],
                "insurer_id": insurer.pk,
                "insurer_name": insurer.name,
                "line": line,
                "company_ids": [company.pk for company in companies],
                "company_codes": company_codes,
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "effective_date": effective_date.isoformat(),
                "revision_description": description[:4000],
                "coverage_summary": _text(raw.get("coverage_summary"))[:4000],
                "terms": _text(raw.get("terms"))[:8000],
                "_row": row_number,
            })
            seen.add(code)
        except (ValueError, ValidationError, PermissionDenied) as exc:
            errors.append(str(exc))
    return valid, errors


@login_required
def import_center(request):
    profiles = []
    for code, profile in PROFILES.items():
        if _profile_allowed(request.user, code):
            profiles.append({"code": code, **profile})
    if not profiles:
        raise PermissionDenied
    primary_codes = {"insured_roster", "claims"}
    primary_profiles = [item for item in profiles if item["code"] in primary_codes]
    other_profiles = [item for item in profiles if item["code"] not in primary_codes]
    return render(request, "imports/import_center.html", {
        "profiles": profiles,
        "primary_profiles": primary_profiles,
        "other_profiles": other_profiles,
    })


@login_required
def profile_sample(request, profile):
    spec = get_profile(profile)
    if not spec or not _profile_allowed(request.user, profile):
        raise PermissionDenied
    sample_rows = spec["sample"]
    return render(request, "imports/profile_sample.html", {
        "profile_code": profile,
        "profile": spec,
        "sample_rows": sample_rows,
    })


@login_required
def download_profile_template(request, profile):
    spec = get_profile(profile)
    if not spec or not _profile_allowed(request.user, profile):
        raise PermissionDenied
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "نمونه ورود"
    headers = spec.get("source_headers") or [field[0] for field in spec["fields"]]
    sheet.append(headers)
    for example in spec["sample"]:
        sheet.append(example)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="243B53")
    for column_number, header in enumerate(headers, start=1):
        sheet.column_dimensions[get_column_letter(column_number)].width = min(max(len(header) + 4, 16), 34)
    guide = workbook.create_sheet("راهنما")
    guide.append(["نام فیلد", "شرح و نکته", "ستون پیش‌فرض", "اجباری"])
    for key, label, default, required in spec["fields"]:
        guide.append([key, label, default, "بله" if required else "خیر"])
    guide.freeze_panes = "A2"
    for cell in guide[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="243B53")
    guide.column_dimensions["A"].width = 30
    guide.column_dimensions["B"].width = 70
    guide.column_dimensions["C"].width = 18
    guide.column_dimensions["D"].width = 14
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{spec["template_name"]}"'
    return response


@login_required
def insured_roster_export(request):
    if not has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied

    queryset = Person.objects.filter(is_insured=True).select_related(
        "company", "employee"
    ).order_by("company__name", "relationship", "last_name", "first_name")
    company_id = request.GET.get("company", "").strip()
    if company_id:
        if not company_id.isdigit():
            raise PermissionDenied("فیلتر شرکت معتبر نیست.")
        queryset = queryset.filter(company_id=int(company_id))

    person_type = request.GET.get("person_type", "all")
    if person_type == "primary":
        queryset = queryset.filter(relationship=Person.Relationship.EMPLOYEE, employee__isnull=True)
    elif person_type == "dependent":
        queryset = queryset.exclude(relationship=Person.Relationship.EMPLOYEE)
    elif person_type != "all":
        raise PermissionDenied("نوع بیمه‌شده برای خروجی معتبر نیست.")

    status = request.GET.get("status", "active")
    if status == "active":
        queryset = queryset.filter(is_active=True)
    elif status != "all":
        raise PermissionDenied("فیلتر وضعیت برای خروجی معتبر نیست.")

    batch_id = request.GET.get("batch_id", "").strip()
    if batch_id:
        if not batch_id.isdigit() or not ImportBatch.objects.filter(
            pk=int(batch_id), source_type="insured_roster",
            status=ImportBatch.Status.PROCESSED,
        ).exists():
            raise PermissionDenied("عملیات واردسازی انتخاب‌شده معتبر یا نهایی‌شده نیست.")
        batch_records = InsuredRosterRecord.objects.filter(batch_id=int(batch_id))
        batch_scope = request.GET.get("batch_scope", "all")
        if batch_scope == "new":
            batch_records = batch_records.filter(person_before={})
        elif batch_scope != "all":
            raise PermissionDenied("محدوده خروجی عملیات معتبر نیست.")
        person_ids = batch_records.values_list("person_id", flat=True).distinct()
        queryset = queryset.filter(pk__in=person_ids)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "فهرست بیمه‌شدگان"
    sheet.append([
        "کد ملی", "نام", "نام خانوادگی", "نام پدر", "نوع رابطه",
        "کد ملی سرپرست", "نام سرپرست", "شرکت", "کد داخلی شرکت",
        "کد پرسنلی", "شماره همراه", "تاریخ تولد", "شماره شبا",
        "نام بانک", "شماره حساب", "شماره کارت", "بیمه‌شده فعال",
        "شخص فعال",
    ])
    for person in queryset.iterator(chunk_size=1000):
        primary = person.employee if person.employee_id else person
        sheet.append([
            person.national_id,
            person.first_name,
            person.last_name,
            person.father_name,
            person.get_relationship_display(),
            primary.national_id if primary.pk != person.pk else "",
            f"{primary.first_name} {primary.last_name}" if primary.pk != person.pk else "",
            person.company.name if person.company_id else "",
            person.company.code if person.company_id else "",
            person.personnel_code,
            person.mobile,
            person.birth_date.isoformat() if person.birth_date else "",
            person.iban,
            person.bank_name,
            person.bank_account_number,
            person.bank_card_number,
            "بله" if person.is_insured else "خیر",
            "بله" if person.is_active else "خیر",
        ])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="243B53")
    for column in sheet.columns:
        letter = get_column_letter(column[0].column)
        width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 14), 34)
        sheet.column_dimensions[letter].width = width

    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="insured_roster_current.xlsx"'
    return response


@login_required
def import_batch_errors_export(request, batch_id):
    batch = get_object_or_404(ImportBatch, pk=batch_id)
    if batch.source_type not in {"insured_roster", "claims"}:
        raise PermissionDenied
    if not (
        has_global_access(request.user)
        or _can_review_batch(request.user, batch)
        or (
            batch.uploaded_by_id == request.user.pk
            and _profile_allowed(request.user, batch.source_type)
        )
    ):
        raise PermissionDenied

    error_rows = batch.error_rows or _structured_error_rows(
        batch.source_type, batch.result_report.splitlines()
    )
    if not error_rows:
        raise PermissionDenied("برای این عملیات ردیف خطاداری ثبت نشده است.")

    valid_error_rows = {}
    for item in error_rows:
        try:
            row_number = int(item.get("row_number") or 0)
        except (TypeError, ValueError):
            continue
        if row_number > 0:
            valid_error_rows[row_number] = item
    if not valid_error_rows:
        raise PermissionDenied("شماره ردیف قابل استخراج برای خطاها وجود ندارد؛ فایل اصلی بدون تغییر باقی ماند.")

    # Read the source workbook in streaming mode. The former implementation
    # loaded the whole workbook and called delete_rows once per successful
    # row; for a 46k-row roster that caused quadratic work and stalled downloads.
    batch.file.open("rb")
    try:
        source_workbook = load_workbook(
            BytesIO(batch.file.read()), read_only=True, data_only=False
        )
    finally:
        batch.file.close()

    output_workbook = Workbook()
    sheet = output_workbook.active
    source_sheet = source_workbook.active
    sheet.title = (source_sheet.title or "ردیف‌های خطادار")[:31]
    header_row = int(batch.column_mapping.get("_header_row") or 1)
    original_max_column = max(source_sheet.max_column or 1, 1)

    red_fill = PatternFill("solid", fgColor="F4CCCC")
    red_font = Font(color="9C0006", bold=True)
    original_row_column = original_max_column + 1
    error_text_column = original_max_column + 2
    included_error_rows = set()

    try:
        for source_row, values in enumerate(
            source_sheet.iter_rows(min_row=1, values_only=True), start=1
        ):
            if source_row < header_row:
                row_values = list(values[:original_max_column])
                row_values.extend([None] * (original_max_column - len(row_values)))
                sheet.append(row_values)
                continue

            if source_row == header_row:
                row_values = list(values[:original_max_column])
                row_values.extend([None] * (original_max_column - len(row_values)))
                row_values.extend(["شماره ردیف اصلی فایل", "شرح خطا"])
                sheet.append(row_values)
                continue

            item = valid_error_rows.get(source_row)
            if item is None:
                continue

            row_values = list(values[:original_max_column])
            row_values.extend([None] * (original_max_column - len(row_values)))
            row_values.extend([source_row, item.get("message", "")])
            sheet.append(row_values)
            target_row = sheet.max_row
            included_error_rows.add(source_row)

            columns = [
                int(value) for value in item.get("columns", [])
                if str(value).isdigit()
            ]
            if not columns:
                columns = list(range(1, original_max_column + 1))
            for column_number in columns:
                if 1 <= column_number <= original_max_column:
                    cell = sheet.cell(row=target_row, column=column_number)
                    cell.fill = red_fill
                    cell.font = red_font

        if not included_error_rows:
            raise PermissionDenied(
                "شماره ردیف قابل استخراج برای خطاها در فایل اصلی پیدا نشد؛ فایل اصلی بدون تغییر باقی ماند."
            )
    finally:
        source_workbook.close()

    error_sheet = output_workbook.create_sheet("گزارش خطاها")
    error_sheet.append(["شماره ردیف فایل", "شرح خطا", "ستون‌های نیازمند اصلاح"])
    for cell in error_sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="243B53")
    for source_row in sorted(included_error_rows):
        item = valid_error_rows[source_row]
        columns = [
            int(value) for value in item.get("columns", [])
            if str(value).isdigit()
        ]
        if not columns:
            columns = list(range(1, original_max_column + 1))
        error_sheet.append([
            source_row,
            item.get("message", ""),
            ", ".join(get_column_letter(value) for value in columns),
        ])

    sheet.freeze_panes = f"A{header_row + 1}"
    sheet.auto_filter.ref = sheet.dimensions
    error_sheet.freeze_panes = "A2"
    error_sheet.auto_filter.ref = error_sheet.dimensions
    error_sheet.column_dimensions["A"].width = 20
    error_sheet.column_dimensions["B"].width = 100
    error_sheet.column_dimensions["C"].width = 28
    for row in error_sheet.iter_rows(min_row=2):
        row[1].alignment = Alignment(wrap_text=True, vertical="top")

    buffer = BytesIO()
    output_workbook.save(buffer)
    output_workbook.close()
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="rejected_{batch.batch_number.lower()}.xlsx"'
    )
    return response


@login_required
def discard_insured_roster_batch(request, batch_id):
    if request.method != "POST":
        raise PermissionDenied
    batch = get_object_or_404(
        ImportBatch.objects.select_related("uploaded_by"), pk=batch_id
    )
    if batch.source_type != "insured_roster" or not has_role(
        request.user, RoleAssignment.Role.SYSTEM_ADMIN
    ):
        raise PermissionDenied
    if batch.status not in {
        ImportBatch.Status.UPLOADED,
        ImportBatch.Status.VALIDATED,
        ImportBatch.Status.FAILED,
    }:
        messages.error(
            request,
            "فقط فایل‌های بارگذاری‌شده یا در انتظار تأیید قابل حذف‌اند؛ سوابق ثبت نهایی‌شده حفظ می‌شوند.",
        )
        return redirect("profile_import", profile="insured_roster")
    if InsuredRosterRecord.objects.filter(batch=batch).exists():
        messages.error(
            request,
            "برای این عملیات سابقه نسخه‌ای ثبت شده است؛ حذف آن مجاز نیست.",
        )
        return redirect("profile_import", profile="insured_roster")

    batch_id_value = batch.pk
    batch_number = batch.batch_number
    file_name = batch.file.name if batch.file else ""
    file_storage = batch.file.storage if batch.file else None
    with transaction.atomic():
        record_event(
            actor=request.user,
            action="insured_roster_import_batch_discarded",
            object_type="ImportBatch",
            object_id=batch_id_value,
            summary="فایل فهرست بیمه‌شدگان پیش از ثبت نهایی توسط مدیر سامانه حذف شد.",
            before_data={
                "batch_number": batch_number,
                "status": batch.status,
                "total_rows": batch.total_rows,
                "valid_rows": batch.valid_rows,
                "invalid_rows": batch.invalid_rows,
            },
        )
        batch.delete()
        if file_name and file_storage:
            transaction.on_commit(
                lambda: file_storage.delete(file_name)
            )

    request.session.pop("import_result_batch_insured_roster", None)
    messages.success(request, f"فایل بارگذاری‌نشده {batch_number} حذف شد؛ سوابق ثبت‌شده قبلی دست‌نخورده باقی ماندند.")
    return redirect("profile_import", profile="insured_roster")


@login_required
def profile_import(request, profile):
    spec = get_profile(profile)
    if not spec or not _profile_allowed(request.user, profile):
        raise PermissionDenied
    if profile == "people_roster":
        representative_ids = company_ids_for(request.user, role=RoleAssignment.Role.SUBSIDIARY_REP)
        if not representative_ids and not _staff(request.user):
            raise PermissionDenied

    if request.method == "POST":
        # A new attempt supersedes any result that was not consumed by a GET.
        request.session.pop(f"import_result_batch_{profile}", None)
        # Previous upload batches keep their rejection evidence until the
        # administrator explicitly discards an unprocessed batch.
        if profile == "insured_roster":
            form = FixedInsuredRosterImportForm(request.POST, request.FILES)
        elif profile == "claims":
            form = FixedInsurerClaimsImportForm(request.POST, request.FILES)
        else:
            form = FlexibleExcelImportForm(
                request.POST, request.FILES, profile=spec
            )

        if not form.is_valid():
            messages.error(request, "فایل دریافت نشد؛ قالب یا اطلاعات فرم معتبر نیست. فایل را بررسی و دوباره بارگذاری کنید.")
            return redirect("profile_import", profile=profile)

        upload = form.cleaned_data["file"]
        file_error = validate_uploaded_file(
            upload, max_size=MAX_EXCEL_UPLOAD_SIZE, allowed_extensions={".xlsx", ".xlsm"}
        )
        if file_error:
            messages.error(request, file_error)
            return redirect("profile_import", profile=profile)

        mapping = (
            {"layout": "insurer_roster_A_AF"} if profile == "insured_roster"
            else {"layout": "insurer_claims_A_O"} if profile == "claims"
            else form.column_mapping
        )
        try:
            if profile == "insured_roster":
                valid_rows, errors = _preview_insured_roster(
                    request.user, upload, header_row=1
                )
            elif profile == "claims":
                valid_rows, errors = _preview_insurer_claims(
                    request.user, upload, header_row=1
                )
            else:
                mapped_rows = _mapped_rows(upload, mapping, form.cleaned_data["header_row"])
                if profile == "people_roster":
                    valid_rows, errors = _preview_people(request.user, mapped_rows)
                elif profile == "assets":
                    valid_rows, errors = _preview_assets(request.user, mapped_rows)
                else:
                    valid_rows, errors = _preview_contracts(request.user, mapped_rows)

            upload.seek(0)
            batch = ImportBatch.objects.create(
                batch_number="IMP-" + secrets.token_hex(5).upper(),
                source_type=profile,
                file=upload,
                uploaded_by=request.user,
                status=(
                    ImportBatch.Status.VALIDATED
                    if valid_rows
                    else ImportBatch.Status.FAILED
                ),
                total_rows=len(valid_rows) + len(errors),
                valid_rows=len(valid_rows),
                invalid_rows=len(errors),
                result_report="\n".join(errors[:300]),
                error_rows=_structured_error_rows(profile, errors),
                preview_data=valid_rows,
                column_mapping={
                    **mapping,
                    "_header_row": 1 if profile in {"insured_roster", "claims"}
                    else form.cleaned_data["header_row"],
                },
            )
            request.session[f"import_result_batch_{profile}"] = batch.pk
            if profile == "insured_roster":
                if batch.status == ImportBatch.Status.VALIDATED and batch.invalid_rows:
                    messages.warning(
                        request,
                        f"{batch.valid_rows} ردیف معتبر و {batch.invalid_rows} ردیف خطادار است. "
                        "ردیف‌های معتبر پس از تأیید مدیر سامانه ثبت می‌شوند؛ ردیف‌های خطادار وارد نمی‌شوند. "
                        "برای اصلاح آن‌ها، فایل اکسل خطاها را دریافت کنید.",
                    )
                elif batch.status == ImportBatch.Status.VALIDATED:
                    messages.success(
                        request,
                        f"فایل بررسی شد: {batch.valid_rows} ردیف معتبر. هنوز هیچ اطلاعاتی ثبت نشده است؛ برای ثبت، دکمه «ثبت نهایی» را بزنید.",
                    )
                else:
                    messages.warning(
                        request,
                        f"{batch.invalid_rows} ردیف خطادار است و هیچ ردیف معتبری برای ثبت وجود ندارد. "
                        "فایل اکسل خطاها را دریافت و اصلاح کنید.",
                    )
            elif profile == "claims":
                notice = (
                    f"فایل بررسی شد: {batch.valid_rows} قلم هزینه معتبر و "
                    f"{batch.invalid_rows} ردیف نیازمند اصلاح. هنوز اطلاعاتی ثبت نشده است."
                )
                messages.success(request, notice) if batch.valid_rows and not batch.invalid_rows else messages.warning(request, notice)
            else:
                messages.success(
                    request,
                    f"فایل بررسی شد: {batch.valid_rows} ردیف قابل ثبت و {batch.invalid_rows} ردیف خطادار. ثبت نهایی هنوز انجام نشده است.",
                )
        except (ValueError, ValidationError) as exc:
            messages.error(request, f"فایل پردازش نشد و هیچ اطلاعاتی ثبت نشد: {exc}")
        return redirect("profile_import", profile=profile)

    # A successful upload result is shown exactly once. Refreshing or reopening
    # the page starts a clean upload flow instead of replaying old errors.
    batch_id = request.session.pop(f"import_result_batch_{profile}", None)
    batch = None
    if batch_id:
        batch = ImportBatch.objects.filter(
            pk=batch_id, source_type=profile, uploaded_by=request.user
        ).first()

    form = (
        FixedInsuredRosterImportForm()
        if profile == "insured_roster"
        else FixedInsurerClaimsImportForm()
        if profile == "claims"
        else FlexibleExcelImportForm(profile=spec)
    )

    # Only show the field-level differences that require explicit approval;
    # do not render a sample of the imported data.
    approval_rows = []
    if batch and profile == "insured_roster" and batch.valid_rows:
        for item in batch.preview_data:
            changes = item.get("changes", {})
            if item.get("is_existing") and changes:
                display_item = dict(item)
                display_item["change_items"] = [
                    {
                        "key": key,
                        "label": INSURED_ROSTER_FIELD_LABELS.get(key, key),
                        "old": change.get("old"),
                        "new": change.get("new"),
                    }
                    for key, change in changes.items()
                ]
                approval_rows.append(display_item)

    candidate_batches = ImportBatch.objects.filter(
        status__in=[
            ImportBatch.Status.VALIDATED,
            ImportBatch.Status.PROCESSING,
            ImportBatch.Status.FAILED,
        ],
        source_type=profile,
    ).select_related("uploaded_by").defer(
        "preview_data", "error_rows", "result_report",
    )
    # Insured-roster imports are intentionally approved by a System Admin.
    # Since that administrator is commonly also the uploader, keep their
    # validated batches discoverable after the one-time upload result expires.
    if profile != "insured_roster":
        candidate_batches = candidate_batches.exclude(uploaded_by=request.user)
    if batch:
        candidate_batches = candidate_batches.exclude(pk=batch.pk)
    candidate_batches = candidate_batches.order_by("-created_at")[:100]
    pending_batches = []
    for item in candidate_batches:
        item.can_confirm = (
            item.status == ImportBatch.Status.VALIDATED
            and _can_review_batch(request.user, item)
        )
        item.can_continue = (
            profile == "insured_roster"
            and item.status == ImportBatch.Status.PROCESSING
            and _can_review_batch(request.user, item)
        )
        item.can_discard = (
            profile == "insured_roster"
            and has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN)
            and item.status in {
                ImportBatch.Status.UPLOADED,
                ImportBatch.Status.VALIDATED,
                ImportBatch.Status.FAILED,
            }
        )
        if item.can_confirm or item.can_continue or item.can_discard:
            pending_batches.append(item)
        if len(pending_batches) >= 30:
            break

    export_companies = (
        Company.objects.filter(is_active=True).order_by("name")
        if profile == "insured_roster" else Company.objects.none()
    )
    processed_roster_batches = (
        ImportBatch.objects.filter(
            source_type="insured_roster", status=ImportBatch.Status.PROCESSED
        ).order_by("-reviewed_at")[:20]
        if profile == "insured_roster" else ImportBatch.objects.none()
    )
    confirm_available = bool(
        batch and batch.status == ImportBatch.Status.VALIDATED
        and batch.valid_rows and _can_review_batch(request.user, batch)
        and (batch.uploaded_by_id != request.user.pk or profile == "insured_roster")
    )
    can_discard_batch = bool(
        batch and profile == "insured_roster"
        and has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN)
        and batch.status in {
            ImportBatch.Status.UPLOADED,
            ImportBatch.Status.VALIDATED,
            ImportBatch.Status.FAILED,
        }
    )
    return render(request, "imports/profile_import.html", {
        "export_companies": export_companies,
        "processed_roster_batches": processed_roster_batches,
        "profile_code": profile,
        "profile": spec,
        "form": form,
        "batch": batch,
        "approval_rows": approval_rows,
        "confirm_available": confirm_available,
        "can_discard_batch": can_discard_batch,
        "pending_batches": pending_batches,
        "auto_continue_batch_id": request.GET.get("continue_batch", ""),
        "insured_roster": profile == "insured_roster",
    })


def _process_people_batch(batch, reviewer):
    today = timezone.localdate()
    reviewer_allowed = (
        has_global_access(reviewer)
        or has_role(reviewer, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code="health")
    )
    if not reviewer_allowed:
        raise PermissionDenied("تأییدکننده به فرآیند فهرست بیمه‌شدگان دسترسی معتبر ندارد.")

    for row in batch.preview_data:
        company = Company.objects.filter(pk=row["company_id"], is_active=True).first()
        if not company or company.code != row["company_code"]:
            raise ValidationError("شرکت این ردیف پس از پیش‌نمایش غیرفعال یا تغییر کرده است.")
        uploader = batch.uploaded_by
        uploader_still_authorized = has_role(
            uploader, RoleAssignment.Role.SYSTEM_ADMIN
        )
        if not uploader_still_authorized:
            raise PermissionDenied("انتصاب بارگذار برای شرکت این ردیف معتبر نیست یا لغو شده است.")

        action = row["action"]
        person = Person.objects.filter(national_id=row["national_id"]).first()
        if action == "add_employee":
            if person:
                # A roster import is not an implicit reactivation or update
                # mechanism. Existing identities must go through the reviewed,
                # field-level change workflow so their previous values remain
                # traceable and no source row silently overwrites live data.
                raise ValidationError(
                    "این کد ملی قبلاً در سامانه ثبت شده است؛ ورود مجدد برای این شخص "
                    "تا زمان ثبت اختلاف‌ها و تأیید صریح تغییرات در مسیر اصلاح اطلاعات مجاز نیست."
                )
            else:
                person = Person.objects.create(
                    company=company,
                    national_id=row["national_id"],
                    first_name=row["first_name"],
                    last_name=row["last_name"],
                    birth_date=date.fromisoformat(row["birth_date"]),
                    relationship=Person.Relationship.EMPLOYEE,
                    personnel_code=row["personnel_code"],
                    mobile=row["mobile"],
                    iban=row["iban"],
                    is_insured=True,
                    is_active=True,
                )
            if not person.is_active or not person.is_insured:
                person.is_active = True
                person.is_insured = True
                person.save(update_fields=["is_active", "is_insured", "updated_at"])
            if person.mobile != row["mobile"]:
                person.mobile = row["mobile"]
                person.save(update_fields=["mobile", "updated_at"])
            PersonEmployment.objects.create(
                person=person, company=company, personnel_code=row["personnel_code"],
                job_title="ثبت گروهی فهرست بیمه‌شدگان", valid_from=today,
                status=PersonEmployment.Status.ACTIVE, source_reference=batch.batch_number,
                created_by=batch.uploaded_by, approved_by=reviewer,
            )
            provision_insured_person_account(
                person,
                company=company,
                actor=reviewer,
                source_reference=batch.batch_number,
            )

        elif action == "add_dependent":
            if person:
                raise ValidationError("کد ملی فرد تحت تکفل پس از پیش‌نمایش ثبت شده است؛ هیچ رکوردی بازنویسی نمی‌شود.")
            employee = Person.objects.filter(
                national_id=row["employee_national_id"],
                is_active=True,
                relationship=Person.Relationship.EMPLOYEE,
                employee__isnull=True,
            ).first()
            if not employee:
                raise ValidationError("بیمه‌شده اصلی این ردیف دیگر فعال یا معتبر نیست.")
            employee_active = PersonEmployment.objects.filter(
                person=employee, company=company, status=PersonEmployment.Status.ACTIVE
            ).exists()
            if not employee_active and not (
                employee.company_id == company.pk
                and not PersonEmployment.objects.filter(person=employee).exists()
            ):
                raise ValidationError("بیمه‌شده اصلی دیگر در این شرکت اشتغال معتبر ندارد.")
            person = Person.objects.create(
                company=company, national_id=row["national_id"],
                first_name=row["first_name"], last_name=row["last_name"],
                birth_date=date.fromisoformat(row["birth_date"]),
                relationship=row["relationship"], employee=employee,
                personnel_code=row["personnel_code"], mobile=row["mobile"], iban=row["iban"],
                is_insured=True, is_active=True,
            )
            # A dependent is a covered family member, not an independent login
            # identity. Only the primary insured person receives an account.

        elif action == "end_employment":
            if not person or not person.is_active:
                raise ValidationError("شخص برای خاتمه همکاری دیگر فعال یا موجود نیست.")
            employments = PersonEmployment.objects.select_for_update().filter(
                person=person, company=company, status=PersonEmployment.Status.ACTIVE
            )
            if employments.count() != 1:
                raise ValidationError("در زمان تأیید باید دقیقاً یک سابقه اشتغال فعال در این شرکت وجود داشته باشد.")
            employment = employments.get()
            employment.status = PersonEmployment.Status.TERMINATED
            employment.valid_until = today
            employment.approved_by = reviewer
            employment.save(update_fields=["status", "valid_until", "approved_by", "updated_at"])
            if not PersonEmployment.objects.filter(
                person=person, status=PersonEmployment.Status.ACTIVE
            ).exists():
                person.is_insured = False
                person.save(update_fields=["is_insured", "updated_at"])
            if person.user_id:
                base_assignments = RoleAssignment.objects.select_for_update().filter(
                    user_id=person.user_id,
                    role=RoleAssignment.Role.INSURED_PERSON,
                    company=company,
                    is_active=True,
                )
                for assignment in base_assignments:
                    before = {
                        "user_id": assignment.user_id,
                        "company_id": assignment.company_id,
                        "valid_from": assignment.valid_from.isoformat(),
                        "valid_until": (
                            assignment.valid_until.isoformat()
                            if assignment.valid_until else None
                        ),
                        "is_active": assignment.is_active,
                    }
                    assignment.is_active = False
                    if assignment.valid_from <= today and (
                        assignment.valid_until is None or assignment.valid_until > today
                    ):
                        assignment.valid_until = today
                    assignment.save()
                    record_event(
                        actor=reviewer,
                        action="insured_person_access_ended",
                        obj=assignment,
                        summary="پایان دسترسی بیمه‌شده پس از خاتمه اشتغال",
                        before_data=before,
                        after_data={
                            **before,
                            "valid_until": (
                                assignment.valid_until.isoformat()
                                if assignment.valid_until else None
                            ),
                            "is_active": False,
                        },
                    )



ROSTER_IMPORT_CHUNK_SIZE = 500


def _insured_roster_company_for_row(batch, row, reviewer):
    company = Company.objects.select_for_update().filter(
        pk=row["company_id"]
    ).first()
    external_code = row.get("policyholder_code", "")
    source_name = row.get("source_company_name", row.get("company_name", ""))
    if (
        not company
        or company.code != row["company_code"]
        or _roster_normalized_text(company.name) != _roster_normalized_text(source_name)
    ):
        raise ValidationError("اطلاعات شرکت پس از پیش‌نمایش تغییر کرده است؛ فایل را دوباره بارگذاری کنید.")
    if company.policyholder_code not in (None, "", external_code):
        raise ValidationError("کد بیمه‌گذار شرکت پس از پیش‌نمایش به مقدار دیگری تغییر کرده است.")
    if external_code and Company.objects.exclude(pk=company.pk).filter(
        policyholder_code=external_code
    ).exists():
        raise ValidationError("کد بیمه‌گذار این فایل قبلاً به شرکت دیگری اختصاص یافته است.")

    if company.is_import_pending:
        company.policyholder_code = external_code
        company.is_active = True
        company.is_import_pending = False
        company.save(update_fields=[
            "policyholder_code", "is_active", "is_import_pending",
        ])
        record_event(
            actor=reviewer, action="company_created_from_insured_roster",
            obj=company,
            summary="ایجاد و فعال‌سازی شرکت از فهرست بیمه‌گر پس از تأیید فهرست بیمه‌شدگان",
            after_data={
                "company_code": company.code,
                "company_name": company.name,
                "policyholder_code": company.policyholder_code,
            },
            metadata={"batch_number": batch.batch_number},
        )
    else:
        if not company.is_active:
            raise ValidationError("شرکت مرتبط پس از پیش‌نمایش غیرفعال شده است.")
        if not company.policyholder_code:
            company.policyholder_code = external_code
            company.save(update_fields=["policyholder_code"])
            record_event(
                actor=reviewer, action="company_policyholder_code_assigned",
                obj=company,
                summary="اتصال کد بیمه‌گذار منبع به شرکت موجود پس از تأیید فهرست",
                after_data={
                    "company_code": company.code,
                    "company_name": company.name,
                    "policyholder_code": company.policyholder_code,
                },
                metadata={"batch_number": batch.batch_number},
            )
    return company


def _process_insured_roster_row(batch, reviewer, post_data, row, version_cache):
    # A committed row is a durable idempotency marker. This lets a retried
    # chunk safely skip work already committed before a browser disconnect.
    existing_record = InsuredRosterRecord.objects.filter(
        batch=batch, source_row=row["source_row"]
    ).first()
    if existing_record:
        return False

    company = _insured_roster_company_for_row(batch, row, reviewer)
    person = Person.objects.select_for_update().select_related("user").filter(
        national_id=row["national_id"]
    ).first()

    if row.get("create_person"):
        if person:
            raise ValidationError(
                f"کد ملی ردیف {row['source_row']} پس از پیش‌نمایش توسط عملیات دیگری ثبت شده است."
            )
        source = row["source_data"]["fields"]
        person_data = _insured_roster_person_data(source)
        if person_data["birth_date"]:
            person_data["birth_date"] = date.fromisoformat(person_data["birth_date"])

        if row["relationship"] == Person.Relationship.EMPLOYEE:
            person = Person.objects.create(
                company=company,
                national_id=row["national_id"],
                relationship=Person.Relationship.EMPLOYEE,
                is_active=True,
                is_insured=row["person_has_active_roster"],
                **person_data,
            )
            if row["person_has_active_roster"]:
                PersonEmployment.objects.create(
                    person=person,
                    company=company,
                    personnel_code=source["personnel_code"],
                    job_title="بیمه‌شده ثبت‌شده از فهرست بیمه‌گر",
                    valid_from=timezone.localdate(),
                    valid_until=None,
                    status=PersonEmployment.Status.ACTIVE,
                    source_reference=batch.batch_number,
                    created_by=batch.uploaded_by,
                    approved_by=reviewer,
                )
                if len(person.mobile or "") == 11 and person.mobile.startswith("09"):
                    provision_insured_person_account(
                        person,
                        company=company,
                        actor=reviewer,
                        source_reference=batch.batch_number,
                    )
        else:
            employee = Person.objects.select_for_update().filter(
                national_id=row["employee_national_id"],
                relationship=Person.Relationship.EMPLOYEE,
                employee__isnull=True,
            ).first()
            if not employee or not _roster_person_company_matches(employee, company):
                raise ValidationError(
                    f"ردیف {row['source_row']}: بیمه‌شده اصلی معتبر در شرکت یکسان پیدا نشد."
                )
            employee_active = PersonEmployment.objects.filter(
                person=employee,
                company=company,
                status=PersonEmployment.Status.ACTIVE,
            ).exists()
            if not employee_active and not (
                employee.company_id == company.pk
                and not PersonEmployment.objects.filter(person=employee).exists()
            ):
                raise ValidationError(
                    f"ردیف {row['source_row']}: بیمه‌شده اصلی دیگر در این شرکت اشتغال معتبر ندارد."
                )
            person = Person.objects.create(
                company=company,
                national_id=row["national_id"],
                relationship=row["relationship"],
                employee=employee,
                is_active=True,
                is_insured=row["person_has_active_roster"],
                **person_data,
            )
    elif not person:
        raise ValidationError(
            f"ردیف {row['source_row']}: شخص پس از پیش‌نمایش پیدا نشد؛ فایل را دوباره بررسی کنید."
        )

    if not _roster_person_company_matches(person, company):
        raise ValidationError(
            f"ردیف {row['source_row']}: هویت شخص یا شرکت او پس از پیش‌نمایش تغییر کرده است."
        )
    if person.relationship != row["relationship"]:
        raise ValidationError(
            f"ردیف {row['source_row']}: نوع رابطه شخص پس از پیش‌نمایش تغییر کرده است."
        )
    if person.relationship != Person.Relationship.EMPLOYEE:
        employee = Person.objects.filter(
            national_id=row["employee_national_id"],
            relationship=Person.Relationship.EMPLOYEE,
        ).first()
        if not employee or person.employee_id != employee.pk:
            raise ValidationError(
                f"ردیف {row['source_row']}: ارتباط فرد تحت تکفل با بیمه‌شده اصلی تغییر کرده است."
            )
        if person.user_id:
            raise ValidationError(
                f"ردیف {row['source_row']}: فرد تحت تکفل دارای حساب مستقل است؛ ابتدا مغایرت حساب او را جداگانه بررسی کنید."
            )

    prior_batch_person_record = InsuredRosterRecord.objects.filter(
        batch=batch, person=person
    ).exists()
    before = _person_roster_snapshot(person) if row.get("is_existing") else {}
    changes = row.get("changes", {}) if row.get("is_existing") else {}
    if row.get("is_existing") and not prior_batch_person_record:
        if before != row.get("person_before", {}):
            raise ValidationError(
                f"ردیف {row['source_row']}: اطلاعات شخص پس از پیش‌نمایش تغییر کرده است؛ فایل را دوباره بارگذاری کنید."
            )

    prior_batch_source_record = InsuredRosterRecord.objects.filter(
        batch=batch,
        person=person,
        policy_number=row["policy_number"],
        endorsement_number=row["endorsement_number"],
    ).exists()
    if row.get("is_existing") and not prior_batch_source_record:
        latest_source = InsuredRosterRecord.objects.filter(
            person=person,
            policy_number=row["policy_number"],
            endorsement_number=row["endorsement_number"],
        ).order_by("-version").first()
        latest_fields = latest_source.source_data.get("fields", {}) if latest_source else {}
        for field in INSURED_ROSTER_SOURCE_ONLY_FIELDS:
            if field in changes and latest_fields.get(field) != changes[field].get("old"):
                raise ValidationError(
                    f"ردیف {row['source_row']}: سابقه پوشش پس از پیش‌نمایش تغییر کرده است؛ فایل را دوباره بارگذاری کنید."
                )

    requested_fields = [
        field for field in changes
        if post_data.get(f"approve_{row['source_row']}_{field}") == "1"
    ]
    source = row["source_data"]["fields"]
    person_data = _insured_roster_person_data(source)
    model_fields_changed = []
    for field in requested_fields:
        if field not in INSURED_ROSTER_PERSON_FIELDS:
            continue
        value = person_data[field]
        if field == "birth_date" and value:
            value = date.fromisoformat(value)
        if getattr(person, field) != value:
            setattr(person, field, value)
            model_fields_changed.append(field)
    if model_fields_changed:
        person.save(update_fields=tuple(model_fields_changed) + ("updated_at",))
        if person.user_id:
            user_fields = []
            for user_field in ("first_name", "last_name", "mobile"):
                if user_field in model_fields_changed:
                    setattr(person.user, user_field, getattr(person, user_field))
                    user_fields.append(user_field)
            if user_fields:
                person.user.save(update_fields=user_fields)

    after = _person_roster_snapshot(person)
    approved_fields = sorted(requested_fields)
    if not row.get("is_existing"):
        approved_fields = sorted(
            set(row["source_data"]["fields"].keys()) | set(INSURED_ROSTER_PERSON_FIELDS)
        )
    rejected_fields = sorted(set(changes) - set(approved_fields))
    if person.pk not in version_cache:
        version_cache[person.pk] = (
            InsuredRosterRecord.objects.filter(person=person)
            .aggregate(value=models.Max("version"))["value"] or 0
        )
    next_version = version_cache[person.pk] + 1
    record = InsuredRosterRecord(
        person=person,
        company=company,
        batch=batch,
        version=next_version,
        source_row=row["source_row"],
        member_code=row["member_code"],
        primary_member_code=row["primary_member_code"],
        policy_number=row["policy_number"],
        endorsement_number=row["endorsement_number"],
        coverage_start=date.fromisoformat(row["coverage_start"]),
        coverage_end=date.fromisoformat(row["coverage_end"]),
        premium_amount=Decimal(row["premium_amount"]),
        source_data=row["source_data"],
        person_before=before,
        person_after=after,
        changes=changes,
        approved_fields=approved_fields,
        rejected_fields=rejected_fields,
        imported_by=batch.uploaded_by,
        approved_by=reviewer,
    )
    record.save()
    version_cache[person.pk] = next_version
    record_event(
        actor=reviewer,
        action="insured_roster_version_recorded",
        obj=record,
        summary="نسخه جدید ردیف فهرست بیمه‌شده و پوشش ثبت شد.",
        after_data={
            "person_id": person.pk,
            "record_id": record.pk,
            "version": record.version,
            "source_row": row["source_row"],
            "approved_fields": approved_fields,
            "rejected_fields": rejected_fields,
            "changed_field_names": sorted(changes),
            "is_new_person": not row.get("is_existing", False),
        },
        metadata={"batch_number": batch.batch_number},
    )
    return True


def _append_insured_roster_runtime_error(batch, row, exc):
    row_number = int(row["source_row"])
    if any(int(item.get("row_number") or 0) == row_number for item in batch.error_rows):
        return
    message = f"ردیف {row_number}: {exc}"
    batch.error_rows.append({
        "row_number": row_number,
        "columns": [],
        "message": message,
    })
    batch.valid_rows = max(0, batch.valid_rows - 1)
    batch.invalid_rows += 1
    report_lines = batch.result_report.splitlines() if batch.result_report else []
    if len(report_lines) < 300:
        report_lines.append(message)
    batch.result_report = "\n".join(report_lines)


def _process_insured_roster_batch_chunk(batch, reviewer, post_data):
    if not has_role(reviewer, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("تأیید نهایی فهرست بیمه‌شدگان فقط برای مدیر سامانه مجاز است.")
    if not has_role(batch.uploaded_by, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("انتصاب مدیر سامانه بارگذار در زمان تأیید معتبر نیست.")
    rows = batch.preview_data
    if not isinstance(rows, list) or not rows:
        raise ValidationError("فهرست ردیف‌های آماده ثبت خالی یا نامعتبر است.")

    phase = batch.processing_phase or "primary"
    if phase == "primary":
        stage_rows = [
            row for row in rows
            if row.get("relationship") == Person.Relationship.EMPLOYEE
        ]
        next_phase = "dependent"
    elif phase == "dependent":
        stage_rows = [
            row for row in rows
            if row.get("relationship") != Person.Relationship.EMPLOYEE
        ]
        next_phase = "issues"
    elif phase == "issues":
        national_ids = sorted({row["national_id"] for row in rows})
        start = batch.processing_cursor
        chunk_ids = national_ids[start:start + ROSTER_IMPORT_CHUNK_SIZE]
        import logging
        from organizations.services import synchronize_person_data_issues
        people = Person.objects.filter(
            national_id__in=chunk_ids
        ).select_related("company")
        for person in people:
            try:
                synchronize_person_data_issues(
                    person,
                    actor=reviewer,
                    source_reference=batch.batch_number,
                )
            except Exception:
                # Missing-data work items are a follow-up workflow. A task
                # creation failure must not undo already validated insured rows.
                logging.getLogger(__name__).exception(
                    "Could not synchronize person data issues for person %s in batch %s",
                    person.pk,
                    batch.batch_number,
                )
        batch.processing_cursor = start + len(chunk_ids)
        if batch.processing_cursor >= len(national_ids):
            batch.processing_phase = "complete"
            batch.processing_cursor = 0
        return batch.processing_phase == "complete"

    elif phase == "complete":
        return True
    else:
        raise ValidationError("مرحله پردازش این عملیات ناشناخته است؛ ادامه ثبت ایمن نیست.")

    start = batch.processing_cursor
    if start >= len(stage_rows):
        batch.processing_phase = next_phase
        batch.processing_cursor = 0
        return False

    chunk = stage_rows[start:start + ROSTER_IMPORT_CHUNK_SIZE]
    version_cache = {}
    for row in chunk:
        try:
            # One source row is all-or-nothing. Other valid rows in this chunk
            # continue even when one row encounters a changed or conflicting
            # record at confirmation time.
            with transaction.atomic():
                _process_insured_roster_row(
                    batch, reviewer, post_data, row, version_cache
                )
        except (IntegrityError, ValidationError, ValueError) as exc:
            _append_insured_roster_runtime_error(batch, row, exc)
        batch.processing_completed_rows += 1

    batch.processing_cursor = start + len(chunk)
    if batch.processing_cursor >= len(stage_rows):
        batch.processing_phase = next_phase
        batch.processing_cursor = 0
    return False




def _process_claims_batch(batch, reviewer, request):
    fixed_source_layout = batch.column_mapping.get("layout") == "insurer_claims_A_O"
    requires_internal_review = any(
        row.get("requires_internal_review", True) for row in batch.preview_data
    )
    definition = None
    if requires_internal_review:
        definition = WorkflowDefinition.objects.filter(
            code="claim_review", is_active=True
        ).order_by("-version").first()
        if not definition:
            raise ValidationError(
                "گردش‌کار فعال claim_review موجود نیست؛ ابتدا seed_operational_workflows را اجرا کنید."
            )

    rows = batch.preview_data
    people_by_id = {}
    person_ids = {row.get("person_id") for row in rows if row.get("person_id")}
    for id_chunk in _chunks(person_ids):
        for person in Person.objects.filter(pk__in=id_chunk).select_related("employee"):
            people_by_id[person.pk] = person
    primary_ids = {
        (person.employee_id or person.pk)
        for person in people_by_id.values()
    }

    employment_by_person = {}
    for id_chunk in _chunks(primary_ids):
        for employment in PersonEmployment.objects.filter(
            person_id__in=id_chunk
        ).select_related("company").order_by("person_id", "valid_from", "pk"):
            employment_by_person.setdefault(employment.person_id, []).append(employment)

    roster_coverages_by_person = {}
    for id_chunk in _chunks(primary_ids):
        for coverage in InsuredRosterRecord.objects.filter(
            person_id__in=id_chunk
        ).select_related("company").only(
            "person_id", "company_id", "coverage_start", "coverage_end",
            "company__is_active",
        ):
            roster_coverages_by_person.setdefault(coverage.person_id, []).append(coverage)

    for row in rows:
        contract = None
        if row.get("contract_id"):
            contract = Contract.objects.select_related("insurer").filter(
                pk=row["contract_id"],
                is_active=True,
                status=Contract.Status.ACTIVE,
            ).first()
            if not contract:
                raise ValidationError("قرارداد پس از پیش‌نمایش غیرفعال یا از چرخه فعال خارج شده است.")

        service_date = date.fromisoformat(row["service_date"])
        company_id = row["company_snapshot_id"]
        if contract:
            if not (contract.start_date <= service_date <= contract.end_date):
                raise ValidationError("تاریخ خدمت دیگر در بازه اعتبار قرارداد قرار ندارد.")
            if not contract.companies.filter(pk=company_id).exists():
                raise ValidationError("شرکت این خسارت دیگر در محدوده قرارداد قرار ندارد.")
            line_code = contract.line
        else:
            if not fixed_source_layout:
                raise ValidationError("برای ورود خسارت از قالب عمومی، قرارداد معتبر الزامی است.")
            line_code = "health"
            if not Company.objects.filter(pk=company_id, is_active=True).exists():
                raise ValidationError("شرکت مرتبط با این خسارت پس از پیش‌نمایش غیرفعال شده است.")

        person = people_by_id.get(row["person_id"])
        if not person or not person.is_active:
            raise ValidationError("شخص این خسارت پس از پیش‌نمایش غیرفعال یا حذف‌پذیر نیست.")
        primary = person.employee if person.employee_id else person
        if row.get("primary_insured_id") and primary.pk != row["primary_insured_id"]:
            raise ValidationError("ارتباط بیمار با بیمه‌شده اصلی پس از پیش‌نمایش تغییر کرده است.")
        current_company_id = _claim_company_for_service_date(
            person, primary, service_date,
            employment_by_person, roster_coverages_by_person,
            row.get("source_row", row.get("_row", 0)),
        )
        if current_company_id != company_id:
            raise ValidationError("شرکت شخص در تاریخ خدمت نسبت به زمان پیش‌نمایش تغییر کرده است.")

        insurer_submitter = bool(
            contract and has_role(
                batch.uploaded_by,
                RoleAssignment.Role.INSURER_REP,
                insurer_id=contract.insurer_id,
            )
        )
        specialist_submitter = has_role(
            batch.uploaded_by,
            RoleAssignment.Role.INSURANCE_SPECIALIST,
            line_code=line_code,
        )
        if not (
            has_global_access(batch.uploaded_by)
            or insurer_submitter
            or specialist_submitter
        ):
            raise PermissionDenied("انتصاب بارگذار برای بیمه‌گر یا رشته این پرونده دیگر معتبر نیست.")
        reviewer_allowed = has_global_access(reviewer) or has_role(
            reviewer, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code=line_code
        )
        if not reviewer_allowed:
            raise PermissionDenied("تأییدکننده به رشته بیمه‌ای این پرونده دسترسی ندارد.")

        if fixed_source_layout:
            source_reference_prefix = row["source_reference"].split("|row=", 1)[0]
            if Claim.objects.filter(
                source_reference__startswith=source_reference_prefix + "|"
            ).exists():
                raise ValidationError(
                    f"ردیف {row['source_row']}: این قلم هزینه پس از پیش‌نمایش از منبع دیگری ثبت شده است."
                )
        else:
            source_number = row["source_claim_number"]
            if contract and Claim.objects.filter(
                insurer_id=contract.insurer_id,
                source_claim_number=source_number,
            ).exists():
                raise ValidationError(
                    f"شماره پرونده منبع {source_number} پس از پیش‌نمایش تکراری شده است."
                )

        item = dict(row)
        item.pop("source_row", None)
        source_file_row = item.pop("source_file_row", "")
        item.pop("_row", None)
        item.pop("national_id", None)
        item.pop("primary_national_id", None)
        item.pop("patient_name", None)
        item.pop("primary_insured_name", None)
        item.pop("source_organization", None)
        item.pop("source_status", None)
        item.pop("source_payment_date", None)
        item.pop("claim_status", None)
        item.pop("requires_internal_review", None)
        item.pop("line_code", None)

        # Keep the originating file and source-row reference available for audit.
        if fixed_source_layout:
            item["source_reference"] = (
                f"{item['source_reference']}|sourceA={source_file_row}"
                f"|batch={batch.batch_number}"
            )[:200]

        for field in ("service_date", "registered_date", "source_registered_date", "payment_date"):
            if item.get(field):
                item[field] = date.fromisoformat(item[field])
        if fixed_source_layout:
            item["imported_at"] = timezone.now()
        elif item.get("imported_at") and isinstance(item["imported_at"], str):
            item["imported_at"] = datetime.fromisoformat(item["imported_at"])
        if item.get("source_duplicate_reported_at"):
            item["source_duplicate_reported_at"] = datetime.fromisoformat(
                item["source_duplicate_reported_at"]
            )

        imported_paid_amount = Decimal(str(item.pop("paid_amount", "0") or "0"))
        imported_payment_date = item.pop("payment_date", None)
        claim = Claim.objects.create(**item)
        if imported_paid_amount > 0:
            record_imported_payment(
                claim_id=claim.pk,
                amount=imported_paid_amount,
                paid_at=imported_payment_date,
                source_reference=claim.source_reference[:160],
                source_insurer=contract.insurer if contract else None,
                submitted_by=batch.uploaded_by,
                reviewed_by=reviewer,
                note=(
                    "پرداخت اعلام‌شده در فایل ثابت خسارت‌ها؛ صرفاً ثبت سابقه و بدون انتقال وجه."
                    if fixed_source_layout
                    else "پرداخت اعلام‌شده در فایل Excel؛ صرفاً ثبت سابقه و بدون انتقال وجه."
                ),
                request=request,
            )

        if row.get("requires_internal_review", True):
            assignee, delegation = resolve_initial_assignee(
                definition=definition,
                obj=claim,
                return_delegation=True,
            )
            start_workflow(
                obj=claim,
                code="claim_review",
                actor=reviewer,
                assignee=delegation.delegate_to if delegation else assignee,
                delegation=delegation,
                note=f"خسارت از فایل Excel با شماره عملیات {batch.batch_number} وارد و برای بررسی تخصصی ارجاع شد.",
            )


def _process_assets_batch(batch, reviewer, request):
    if not has_global_access(reviewer):
        raise PermissionDenied("تأیید نهایی ورود دارایی‌ها فقط در اختیار رئیس اداره یا مدیر سامانه است.")
    valuation_definition = WorkflowDefinition.objects.filter(
        code="asset_valuation_approval", is_active=True
    ).order_by("-version").first()
    policy_definition = WorkflowDefinition.objects.filter(
        code="asset_policy_approval", is_active=True
    ).order_by("-version").first()
    if not valuation_definition or not policy_definition:
        raise ValidationError("گردش‌کار تصویب ارزیابی یا بیمه‌نامه دارایی فعال نیست؛ seed_operational_workflows را اجرا کنید.")

    today = timezone.localdate()
    for row in batch.preview_data:
        contract = Contract.objects.select_related("insurer").filter(
            pk=row["contract_id"], is_active=True, status=Contract.Status.ACTIVE
        ).first()
        if not contract or contract.code != row["contract_number"]:
            raise ValidationError("قرارداد پس از پیش‌نمایش غیرفعال شده یا تغییر کرده است.")
        if not has_global_access(batch.uploaded_by) and not has_role(
            batch.uploaded_by, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code=contract.line
        ):
            raise PermissionDenied("انتصاب بارگذار برای رشته بیمه‌ای این دارایی دیگر معتبر نیست.")
        policy_start = date.fromisoformat(row["policy_start"])
        policy_end = date.fromisoformat(row["policy_end"])
        valuation_date = date.fromisoformat(row["valuation_date"])
        if (
            policy_start < contract.start_date
            or policy_end > contract.end_date
            or policy_end < policy_start
            or valuation_date > today
        ):
            raise ValidationError("تاریخ‌های بیمه‌نامه یا ارزیابی پس از پیش‌نمایش نامعتبر شده‌اند.")
        if InsuredAsset.objects.filter(asset_code=row["asset_code"]).exists():
            raise ValidationError(f"کد دارایی {row['asset_code']} پس از پیش‌نمایش ثبت شده است.")
        if AssetPolicyPeriod.objects.filter(policy_number=row["policy_number"]).exists():
            raise ValidationError(f"شماره بیمه‌نامه {row['policy_number']} پس از پیش‌نمایش ثبت شده است.")

        company = None
        person = None
        if row["owner_type"] == "company":
            company = Company.objects.filter(
                pk=row["company_id"], code=row["company_code"], is_active=True
            ).first()
            if not company:
                raise ValidationError("شرکت مالک این دارایی پس از پیش‌نمایش غیرفعال شده یا تغییر کرده است.")
            company_id = company.pk
        else:
            person = Person.objects.filter(
                pk=row["person_id"],
                national_id=row["owner_national_id"],
                is_active=True,
            ).first()
            if not person:
                raise ValidationError("مالک شخصی این دارایی پس از پیش‌نمایش غیرفعال شده یا تغییر کرده است.")
            primary = person.employee if person.employee_id else person
            history = PersonEmployment.objects.filter(person=primary)
            employment = history.filter(status=PersonEmployment.Status.ACTIVE).filter(
                models.Q(valid_from__isnull=True) | models.Q(valid_from__lte=today)
            ).filter(
                models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=today)
            ).order_by("-valid_from", "-pk").first()
            company_id = employment.company_id if employment else (
                (primary.company_id or person.company_id) if not history.exists() else None
            )
            if not company_id:
                raise ValidationError("شرکت محل اشتغال فعلی مالک شخصی دیگر قابل تعیین نیست.")
            if person.company_id and person.company_id != company_id:
                raise ValidationError("شرکت ثبت‌شده در مشخصات مالک با سابقه اشتغال فعلی او مغایرت دارد.")
        if not contract.companies.filter(pk=company_id).exists():
            raise ValidationError("شرکت مالک این دارایی دیگر در محدوده قرارداد قرار ندارد.")

        asset = InsuredAsset.objects.create(
            asset_code=row["asset_code"],
            name=row["name"],
            asset_type=row["asset_type"],
            company=company,
            person=person,
            identifier=row["identifier"],
            location=row["location"],
            # Imported valuation and policy remain pending until their own
            # approval workflows complete; do not publish them as current yet.
            is_active=True,
            notes=f"ثبت گروهی از فایل Excel؛ شماره عملیات {batch.batch_number}.",
            created_by=batch.uploaded_by,
        )
        if asset.asset_type == InsuredAsset.Type.VEHICLE:
            Vehicle.objects.create(
                asset=asset,
                plate_number=row["plate_number"],
                vin=row["vin"],
                engine_number=row["engine_number"],
                make=row["make"],
                model_name=row["model_name"],
                model_year=row["model_year"],
            )

        valuation = AssetValuation.objects.create(
            asset=asset,
            valuation_date=valuation_date,
            market_value=Decimal(row["market_value"]),
            insured_value=Decimal(row["insured_value"]),
            method=row["valuation_method"],
            status=AssetValuation.Status.PENDING_APPROVAL,
            source_reference=batch.batch_number,
            note="ارزیابی پیشنهادی واردشده از Excel؛ در انتظار تصویب مستقل.",
            created_by=batch.uploaded_by,
        )
        policy_period = AssetPolicyPeriod.objects.create(
            asset=asset,
            insurer=contract.insurer,
            contract=contract,
            policy_number=row["policy_number"],
            policy_start=policy_start,
            policy_end=policy_end,
            status=AssetPolicyPeriod.Status.PENDING_APPROVAL,
            source_reference=batch.batch_number,
            note="دوره بیمه‌نامه واردشده از Excel؛ تا تصویب نهایی فعال نمی‌شود.",
            created_by=batch.uploaded_by,
        )

        valuation_assignee, valuation_delegation = resolve_initial_assignee(
            definition=valuation_definition,
            obj=valuation,
            return_delegation=True,
        )
        start_workflow(
            obj=valuation,
            code="asset_valuation_approval",
            actor=reviewer,
            assignee=valuation_delegation.delegate_to if valuation_delegation else valuation_assignee,
            delegation=valuation_delegation,
            note=f"ثبت ارزیابی از عملیات {batch.batch_number}",
        )
        policy_assignee, policy_delegation = resolve_initial_assignee(
            definition=policy_definition,
            obj=policy_period,
            return_delegation=True,
        )
        start_workflow(
            obj=policy_period,
            code="asset_policy_approval",
            actor=reviewer,
            assignee=policy_delegation.delegate_to if policy_delegation else policy_assignee,
            delegation=policy_delegation,
            note=f"ثبت دوره بیمه‌نامه از عملیات {batch.batch_number}",
        )
        record_event(
            actor=reviewer,
            action="asset_excel_import_registered",
            obj=asset,
            summary="دارایی و دو پرونده تصویب ارزیابی/بیمه‌نامه از فایل Excel ثبت شدند.",
            after_data={
                "batch_id": batch.pk,
                "valuation_id": valuation.pk,
                "policy_period_id": policy_period.pk,
                "asset_code": asset.asset_code,
            },
            request=request,
        )


def _process_contracts_batch(batch, reviewer):
    from workflow.models import WorkflowDefinition

    if not has_global_access(reviewer):
        raise PermissionDenied("تصویب دسته قراردادهای جدید فقط در اختیار رئیس اداره یا مدیر سامانه است.")
    definition = WorkflowDefinition.objects.filter(code="contract_approval", is_active=True).order_by("-version").first()
    if not definition:
        raise ValidationError("گردش‌کار فعال contract_approval موجود نیست؛ ابتدا seed_operational_workflows را اجرا کنید.")
    for row in batch.preview_data:
        if not has_global_access(batch.uploaded_by) and not has_role(
            batch.uploaded_by, RoleAssignment.Role.INSURANCE_SPECIALIST, line_code=row["line"]
        ):
            raise PermissionDenied("انتصاب بارگذار برای رشته این قرارداد دیگر معتبر نیست.")
        if Contract.objects.filter(code=row["code"]).exists():
            raise ValidationError(f"شماره قرارداد {row['code']} پس از پیش‌نمایش ثبت شده است.")
        insurer = Insurer.objects.filter(pk=row["insurer_id"], is_active=True).first()
        if not insurer:
            raise ValidationError("بیمه‌گر انتخاب‌شده پس از پیش‌نمایش غیرفعال شده است.")
        companies = list(Company.objects.filter(pk__in=row["company_ids"], is_active=True))
        if len(companies) != len(set(row["company_ids"])):
            raise ValidationError("یک یا چند شرکت انتخاب‌شده پس از پیش‌نمایش غیرفعال شده‌اند.")
        start_date = date.fromisoformat(row["start_date"])
        end_date = date.fromisoformat(row["end_date"])
        effective_date = date.fromisoformat(row["effective_date"])
        if end_date < start_date or not start_date <= effective_date <= end_date:
            raise ValidationError("بازه قرارداد یا تاریخ اثر هنگام تأیید معتبر نیست.")

        contract = Contract.objects.create(
            code=row["code"],
            title=row["title"],
            insurer=insurer,
            line=row["line"],
            start_date=start_date,
            end_date=end_date,
            coverage_summary=row["coverage_summary"],
            terms=row["terms"],
            status=Contract.Status.DRAFT,
            is_active=False,
        )
        contract.companies.set(companies)
        snapshot = {
            "code": contract.code,
            "title": contract.title,
            "insurer_id": insurer.pk,
            "line": contract.line,
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "coverage_summary": contract.coverage_summary,
            "terms": contract.terms,
            "company_ids": sorted(row["company_ids"]),
        }
        revision = ContractRevision.objects.create(
            contract=contract,
            revision_number=1,
            description=row["revision_description"],
            created_by=batch.uploaded_by,
            status=ContractRevision.Status.PENDING_APPROVAL,
            snapshot=snapshot,
            effective_date=effective_date,
        )
        assignee, delegation = resolve_initial_assignee(
            definition=definition,
            obj=revision,
            return_delegation=True,
            insurer_id=insurer.pk,
            line_code=contract.line,
        )
        case = start_workflow(
            obj=revision,
            code="contract_approval",
            actor=reviewer,
            assignee=assignee,
            delegation=delegation,
            note=row["revision_description"],
        )
        record_event(
            actor=reviewer,
            action="contract_excel_import_submitted",
            obj=contract,
            summary="قرارداد واردشده از Excel به‌صورت پیش‌نویس ثبت و برای تأیید ارسال شد.",
            after_data={"revision_id": revision.pk, "workflow_case_id": case.pk, "batch_id": batch.pk},
            request=None,
        )



@login_required
def profile_import_confirm(request, batch_id):
    if request.method != "POST":
        raise PermissionDenied
    batch = get_object_or_404(
        ImportBatch.objects.select_related("uploaded_by"), pk=batch_id
    )
    profile = batch.source_type
    if profile not in PROFILES or not _can_review_batch(request.user, batch):
        raise PermissionDenied
    if batch.uploaded_by_id == request.user.pk and profile != "insured_roster":
        raise PermissionDenied("بارگذار فایل اجازه تأیید نهایی همان فایل را ندارد.")

    if profile == "insured_roster":
        try:
            with transaction.atomic():
                batch = get_object_or_404(
                    ImportBatch.objects.select_for_update(),
                    pk=batch_id,
                    status__in=[
                        ImportBatch.Status.VALIDATED,
                        ImportBatch.Status.PROCESSING,
                    ],
                )
                if batch.status == ImportBatch.Status.VALIDATED:
                    if (
                        not isinstance(batch.preview_data, list)
                        or len(batch.preview_data) != batch.valid_rows
                        or not batch.preview_data
                    ):
                        raise PermissionDenied("پیش‌نمایش این فایل معتبر یا قابل ثبت نیست.")
                    batch.status = ImportBatch.Status.PROCESSING
                    batch.processing_phase = "primary"
                    batch.processing_cursor = 0
                    batch.processing_completed_rows = 0
                    batch.review_note = request.POST.get(
                        "review_note", batch.review_note
                    ).strip()[:4000]
                    batch.column_mapping = dict(batch.column_mapping or {})
                    batch.column_mapping["_approved_change_flags"] = sorted(
                        key for key in request.POST.keys()
                        if key.startswith("approve_") and request.POST.get(key) == "1"
                    )
                    batch.save(update_fields=[
                        "status", "processing_phase", "processing_cursor",
                        "processing_completed_rows", "review_note", "column_mapping",
                    ])

                approved_change_post_data = {
                    key: "1"
                    for key in batch.column_mapping.get("_approved_change_flags", [])
                }
                finished = _process_insured_roster_batch_chunk(
                    batch, request.user, approved_change_post_data
                )
                if not finished:
                    batch.save(update_fields=[
                        "processing_phase", "processing_cursor",
                        "processing_completed_rows", "valid_rows",
                        "invalid_rows", "error_rows", "result_report",
                    ])
                if finished:
                    batch.status = (
                        ImportBatch.Status.PROCESSED
                        if batch.valid_rows else ImportBatch.Status.FAILED
                    )
                    batch.reviewed_by = request.user
                    batch.reviewed_at = timezone.now()
                    batch.preview_data = []
                    batch.processing_phase = ""
                    batch.processing_cursor = 0
                    batch.save(update_fields=[
                        "status", "reviewed_by", "reviewed_at", "preview_data",
                        "processing_phase", "processing_cursor",
                        "processing_completed_rows", "valid_rows",
                        "invalid_rows", "error_rows", "result_report",
                    ])
                    record_event(
                        actor=request.user,
                        action="excel_import_batch_confirmed",
                        obj=batch,
                        summary=(
                            f"ثبت فهرست بیمه‌شدگان با {batch.valid_rows} ردیف موفق "
                            f"و {batch.invalid_rows} ردیف خطادار پایان یافت."
                        ),
                        after_data={
                            "source_type": profile,
                            "valid_rows": batch.valid_rows,
                            "invalid_rows": batch.invalid_rows,
                            "uploaded_by_id": batch.uploaded_by_id,
                            "processing_completed_rows": batch.processing_completed_rows,
                        },
                        request=request,
                    )
        except (IntegrityError, ValidationError, ValueError, PermissionDenied) as exc:
            messages.error(
                request,
                "این بخش از ثبت انجام نشد و در همان مرحله متوقف ماند؛ "
                "می‌توانی با «ادامه ثبت» دوباره از همین نقطه تلاش کنی. "
                f"شرح خطا: {exc}",
            )
            return redirect("profile_import", profile=profile)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "Unexpected failure while confirming insured roster batch %s",
                batch_id,
            )
            messages.error(
                request,
                "خطای فنی در یکی از بسته‌های ثبت رخ داد. بخش‌های قبلی ثبت‌شده حفظ شده‌اند؛ "
                "عملیات از آخرین نقطه امن قابل ادامه است. شناسه عملیات: "
                f"{batch.batch_number}",
            )
            return redirect("profile_import", profile=profile)

        if finished:
            if batch.valid_rows:
                messages.success(
                    request,
                    f"ثبت فهرست پایان یافت: {batch.valid_rows} ردیف ثبت شد و "
                    f"{batch.invalid_rows} ردیف خطادار ثبت نشد.",
                )
            else:
                messages.warning(
                    request,
                    f"هیچ ردیفی ثبت نشد؛ {batch.invalid_rows} ردیف برای اصلاح در فایل خطاها باقی ماند.",
                )
            return redirect("profile_import", profile=profile)

        return redirect(
            f"{reverse('profile_import', kwargs={'profile': profile})}?continue_batch={batch_id}"
        )

    try:
        with transaction.atomic():
            batch = get_object_or_404(
                ImportBatch.objects.select_for_update(),
                pk=batch_id,
                status=ImportBatch.Status.VALIDATED,
            )
            if (
                not isinstance(batch.preview_data, list)
                or len(batch.preview_data) != batch.valid_rows
                or not batch.preview_data
            ):
                raise PermissionDenied("پیش‌نمایش این فایل معتبر یا قابل ثبت نیست.")
            if profile == "people_roster":
                _process_people_batch(batch, request.user)
            elif profile == "claims":
                _process_claims_batch(batch, request.user, request)
            elif profile == "assets":
                _process_assets_batch(batch, request.user, request)
            else:
                _process_contracts_batch(batch, request.user)
            batch.status = ImportBatch.Status.PROCESSED
            batch.reviewed_by = request.user
            batch.reviewed_at = timezone.now()
            batch.review_note = request.POST.get("review_note", "").strip()[:4000]
            batch.preview_data = []
            batch.error_rows = []
            batch.result_report = ""
            batch.save(update_fields=[
                "status", "reviewed_by", "reviewed_at", "review_note",
                "preview_data", "error_rows", "result_report",
            ])
            record_event(
                actor=request.user,
                action="excel_import_batch_confirmed",
                obj=batch,
                summary=f"ورود گروهی {profile} با {batch.valid_rows} ردیف معتبر تأیید شد.",
                after_data={
                    "source_type": profile,
                    "valid_rows": batch.valid_rows,
                    "invalid_rows": batch.invalid_rows,
                    "uploaded_by_id": batch.uploaded_by_id,
                },
                request=request,
            )
    except (IntegrityError, ValidationError, ValueError, PermissionDenied) as exc:
        messages.error(request, f"ثبت نهایی انجام نشد؛ هیچ ردیفی ثبت نشد: {exc}")
        return redirect("profile_import", profile=profile)
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Unexpected failure while confirming import batch %s (%s)",
            batch_id, profile,
        )
        messages.error(
            request,
            "ثبت نهایی به علت خطای داخلی انجام نشد و هیچ بخشی از عملیات ذخیره نماند. "
            "شماره عملیات را برای بررسی فنی نگه دارید: "
            f"{batch.batch_number}",
        )
        return redirect("profile_import", profile=profile)
    messages.success(request, f"ثبت نهایی انجام شد: {batch.valid_rows} ردیف.")
    return redirect("profile_import", profile=profile)
