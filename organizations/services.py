"""Services for detecting and tracking incomplete insured-person data."""
import re

from django.utils import timezone

from auditlog.services import record_event
from .models import PersonDataIssue


DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"
)


def valid_iranian_iban(value):
    iban = str(value or "").translate(DIGIT_TRANSLATION).replace(" ", "").upper()
    if not re.fullmatch(r"IR[0-9]{24}", iban):
        return False
    rearranged = iban[4:] + iban[:4]
    numeric = "".join(str(ord(char) - 55) if char.isalpha() else char for char in rearranged)
    remainder = 0
    for digit in numeric:
        remainder = (remainder * 10 + int(digit)) % 97
    return remainder == 1


def missing_person_data_fields(person):
    missing = []
    if not person.birth_date:
        missing.append(PersonDataIssue.Field.BIRTH_DATE)
    mobile = "".join(
        char for char in str(person.mobile or "").translate(DIGIT_TRANSLATION)
        if char.isdigit()
    )
    if len(mobile) != 11 or not mobile.startswith("09"):
        missing.append(PersonDataIssue.Field.MOBILE)
    if not valid_iranian_iban(person.iban):
        missing.append(PersonDataIssue.Field.IBAN)
    return missing


def synchronize_person_data_issues(person, *, actor=None, source_reference=""):
    """Open one task per missing field; close tasks only when the field is populated."""
    active_statuses = [PersonDataIssue.Status.OPEN, PersonDataIssue.Status.ASSIGNED]
    existing = {
        issue.field_name: issue
        for issue in PersonDataIssue.objects.filter(
            person=person, status__in=active_statuses
        )
    }
    missing = set(missing_person_data_fields(person))
    for field_name in missing:
        if field_name not in existing:
            issue = PersonDataIssue.objects.create(
                person=person,
                field_name=field_name,
                status=PersonDataIssue.Status.OPEN,
                source_reference=(source_reference or "person-record-audit")[:160],
                previous_value=str(getattr(person, field_name) or ""),
            )
            if actor:
                record_event(
                    actor=actor,
                    action="person_data_issue_detected",
                    obj=issue,
                    summary=f"نقص {issue.get_field_name_display()} برای بیمه‌شده شناسایی شد.",
                    after_data={
                        "person_id": person.pk,
                        "field_name": field_name,
                        "source_reference": issue.source_reference,
                    },
                )
    for field_name, issue in existing.items():
        if field_name not in missing:
            value = getattr(person, field_name)
            issue.status = PersonDataIssue.Status.RESOLVED
            issue.resolved_value = value.isoformat() if hasattr(value, "isoformat") else str(value or "")
            issue.resolved_by = actor
            issue.resolved_at = timezone.now()
            issue.save(update_fields=[
                "status", "resolved_value", "resolved_by", "resolved_at", "updated_at",
            ])
            if actor:
                record_event(
                    actor=actor,
                    action="person_data_issue_resolved_by_import",
                    obj=issue,
                    summary=f"نقص {issue.get_field_name_display()} با تأیید اطلاعات واردشده برطرف شد.",
                    after_data={"person_id": person.pk, "field_name": field_name},
                )
