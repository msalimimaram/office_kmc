"""Presentation-grade, deterministic fixture expansion for office_kmc.

This module is intentionally separate from the normal application workflows.
It creates synthetic, namespaced records only and fails closed when a model
cannot reach its declared coverage floor.
"""
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
import os

import jdatetime
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management.base import CommandError
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from openpyxl import Workbook
from io import BytesIO


MINIMUM_PER_MODEL = 50


def _count(model):
    return model._base_manager.count()


def _sample_xlsx(filename, category, index):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Demo"
    sheet.append(["شناسه", "نوع سناریو", "شماره نمونه", "توضیحات"])
    sheet.append([f"DEMO-{category}-{index:04d}", category, index, "داده ساختگی برای ارائه"])
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    return ContentFile(buffer.getvalue(), name=filename)


def _ensure_user(*, username, role, company=None, insurer=None, national_id="", first_name="", last_name="", mobile=""):
    from accounts.models import User

    password = os.environ.get("DEMO_SEED_PASSWORD", "")
    if not password:
        raise CommandError("DEMO_SEED_PASSWORD is required before presentation accounts can be created.")

    defaults = {
        "role": role,
        "company": company,
        "insurer": insurer,
        "national_id": national_id,
        "first_name": first_name,
        "last_name": last_name,
        "mobile": mobile,
        "is_active": True,
        "must_change_password": False,
        "is_staff": False,
    }
    user = User.objects.filter(username=username).first()
    if user is None:
        user = User(username=username, **defaults)
        user.set_password(password)
        user.save()
        return user

    for field in ("role", "company", "insurer", "is_active"):
        if getattr(user, field) != defaults[field]:
            raise CommandError(
                f"Demo account collision: {username}.{field} does not match "
                "its declared fixture scope; the existing account was not changed."
            )
    if national_id and user.national_id != national_id:
        raise CommandError(
            f"Demo account collision: {username} has a different or missing national ID; "
            "the existing account was not changed."
        )
    if not user.has_usable_password():
        raise CommandError(
            f"Demo account collision: {username} has no usable password; "
            "seed setup will not change existing credentials."
        )
    return user


def _ensure_role_assignment(record, *, user, role, company=None, insurer=None, line_code="", granted_by, approved_by, reason):
    from accounts.models import RoleAssignment

    return record(
        RoleAssignment,
        {
            "user": user,
            "role": role,
            "company": company,
            "insurer": insurer,
            "line_code": line_code,
        },
        {
            "valid_from": date(2026, 1, 1),
            "valid_until": None,
            "is_active": True,
            "reason": reason,
            "granted_by": granted_by,
            "approved_by": approved_by,
        },
        # A representative or insurer may already have received this exact
        # scoped assignment in the base seed. Reuse is allowed only when the
        # authority, validity window, and active state match exactly; the
        # descriptive reason may differ between the two fixture layers.
        verify_fields=("valid_from", "valid_until", "is_active", "granted_by", "approved_by"),
    )[0]


def _make_unique_value(field, old_value, token):
    internal = field.get_internal_type()
    if field.is_relation:
        if field.name in {"content_type"}:
            return old_value
        related = field.remote_field.model
        candidates = list(related._base_manager.exclude(pk=old_value).order_by("pk").values_list("pk", flat=True)[:500])
        return candidates[(token - 1) % len(candidates)] if candidates else old_value
    if field.name == "solar_date":
        return jdatetime.date.fromgregorian(date=date(2026, 1, 1) + timedelta(days=token)).strftime("%Y%m%d")
    if internal in {"DateField"}:
        return (old_value or date(2026, 1, 1)) + timedelta(days=token)
    if internal in {"DateTimeField"}:
        return (old_value or timezone.now()) + timedelta(days=token)
    if internal in {"UUIDField"}:
        import uuid
        return uuid.uuid5(uuid.NAMESPACE_URL, f"office-kmc:{field.model._meta.label_lower}:{token}")
    if internal in {"IntegerField", "BigIntegerField", "PositiveIntegerField", "PositiveSmallIntegerField", "SmallIntegerField", "AutoField", "BigAutoField"}:
        return int(old_value or 0) + token
    if internal in {"DecimalField", "FloatField"}:
        return (old_value or 0) + token
    max_length = getattr(field, "max_length", None) or 120
    if field.name in {"email", "contact_email"}:
        candidate = f"demo-{field.model._meta.model_name}-{token:04d}@example.invalid"
    else:
        candidate = f"DEMO-{field.model._meta.model_name.upper()}-{token:04d}"
    return candidate[:max_length]


def _unique_field_groups(model):
    groups = []
    for field in model._meta.concrete_fields:
        if field.unique and not field.primary_key:
            groups.append((field.name,))
    for constraint in model._meta.constraints:
        if isinstance(constraint, models.UniqueConstraint) and constraint.fields:
            groups.append(tuple(constraint.fields))
    for group in getattr(model._meta, "unique_together", ()) or ():
        groups.append(tuple(group))
    return groups


def _clone_until_minimum(model, *, target=MINIMUM_PER_MODEL, created_counts=None, preferred_sources=None):
    """Clone already-valid synthetic archetypes while changing natural keys.

    Model-specific lifecycle records are handled before this fallback. Every
    clone passes the model's normal save()/full_clean() path; no bulk_create,
    QuerySet.update, or constraint bypass is used.
    """
    if _count(model) >= target:
        return
    source_rows = list(preferred_sources or model._base_manager.order_by("pk"))
    if not source_rows:
        raise CommandError(f"No valid fixture archetype exists for {model._meta.label}; cannot create presentation examples.")

    sequence = _count(model)
    failures = []
    while _count(model) < target:
        token = sequence + 1
        created = None
        attempts = max(1, min(len(source_rows), 100))
        for attempt in range(attempts):
            source = source_rows[(token + attempt - 1) % len(source_rows)]
            values = {}
            for field in model._meta.concrete_fields:
                if field.primary_key or field.auto_created:
                    continue
                if getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False):
                    continue
                value = getattr(source, field.attname)
                if isinstance(field, models.FileField):
                    value = value.name if value else ""
                elif isinstance(field, models.JSONField):
                    value = deepcopy(value)
                values[field.attname] = value

            for group in _unique_field_groups(model):
                # Prefer a scalar key in a composite constraint; special
                # relationship cases are adjusted below.
                candidates = [model._meta.get_field(name) for name in group]
                field = next(
                    (f for f in reversed(candidates) if f.get_internal_type() in {
                        "CharField", "SlugField", "EmailField", "DateField", "DateTimeField",
                        "IntegerField", "BigIntegerField", "PositiveIntegerField",
                    }),
                    candidates[0],
                )
                old = values.get(field.attname)
                values[field.attname] = _make_unique_value(field, old, token + attempt)

            label = model._meta.label_lower
            if label == "documents.documentversion":
                current_max = model._base_manager.filter(document_id=values["document_id"]).aggregate(v=models.Max("version_number"))["v"] or 0
                values["version_number"] = current_max + 1
                values["is_current"] = False
            elif label == "organizations.personchangerequest":
                from organizations.models import PersonChangeRequest
                values["status"] = PersonChangeRequest.Status.REJECTED
                values["rejected_by_id"] = values.get("rejected_by_id") or values.get("approved_by_id")
                values["rejected_at"] = values.get("rejected_at") or timezone.now()
            elif label == "assets.assetpolicyendorsement":
                from assets.models import AssetPolicyEndorsement
                choices = list(AssetPolicyEndorsement.Status.values)
                status = choices[(token - 1) % len(choices)]
                values["status"] = status
                if status == AssetPolicyEndorsement.Status.APPROVED:
                    values["approved_by_id"] = values.get("approved_by_id") or values.get("created_by_id")
            elif label == "claims.claimobjection":
                from claims.models import ClaimObjection
                choices = list(ClaimObjection.Status.values)
                status = choices[(token - 1) % len(choices)]
                values["status"] = status
                if status in {ClaimObjection.Status.ANSWERED, ClaimObjection.Status.CLOSED}:
                    values["response"] = f"پاسخ نمایشی سناریوی {token:04d}"
            elif label == "imports.importbatch":
                from imports.models import ImportBatch
                choices = list(ImportBatch.Status.values)
                values["status"] = choices[(token - 1) % len(choices)]
            elif label == "tasks.internaltask":
                from tasks.models import InternalTask
                values["status"] = list(InternalTask.Status.values)[(token - 1) % len(InternalTask.Status.values)]
                values["priority"] = list(InternalTask.Priority.values)[(token - 1) % len(InternalTask.Priority.values)]
            elif label == "tasks.taskevent":
                from tasks.models import TaskEvent
                values["event_type"] = list(TaskEvent.EventType.values)[(token - 1) % len(TaskEvent.EventType.values)]
            elif label == "announcements.announcement":
                from announcements.models import Announcement
                values["audience"] = list(Announcement.Audience.values)[(token - 1) % len(Announcement.Audience.values)]
            elif label == "documents.documentaccessevent":
                from documents.models import DocumentAccessEvent
                values["action"] = list(DocumentAccessEvent.Action.values)[(token - 1) % len(DocumentAccessEvent.Action.values)]
            elif label == "correspondence.correspondenceevent":
                from correspondence.models import CorrespondenceEvent
                values["event_type"] = list(CorrespondenceEvent.EventType.values)[(token - 1) % len(CorrespondenceEvent.EventType.values)]
            elif label == "delegations.delegationevent":
                from delegations.models import DelegationEvent
                values["event_type"] = list(DelegationEvent.EventType.values)[(token - 1) % len(DelegationEvent.EventType.values)]
            elif label == "workflow.workflowevent":
                from workflow.models import WorkflowEvent
                values["event_type"] = list(WorkflowEvent.EventType.values)[(token - 1) % len(WorkflowEvent.EventType.values)]

            # Append recognizable, unique scenario text without changing
            # Choice fields or business-critical numerical relationships.
            for field in model._meta.concrete_fields:
                if field.primary_key or field.name not in {
                    "title", "subject", "summary", "description", "note", "reason",
                    "external_reference", "source_reference", "batch_number",
                }:
                    continue
                old = values.get(field.attname) or ""
                marker = f" | نمونه ارائه {token:04d}"
                values[field.attname] = (str(old) + marker)[: (field.max_length or 2000)]

            clone = model(**values)
            try:
                with transaction.atomic():
                    # Model.save() does not call full_clean() by default.
                    # Validate each generic clone explicitly before persisting
                    # so presentation fixtures cannot bypass model-level rules.
                    clone.full_clean()
                    clone.save()
                    for field in model._meta.many_to_many:
                        getattr(clone, field.name).set(getattr(source, field.name).all())
                created = clone
                break
            except (ValidationError, IntegrityError, ValueError, TypeError) as exc:
                failures.append(f"{model._meta.label}: {exc}")
                continue

        if created is None:
            detail = failures[-1] if failures else "all valid archetypes were exhausted"
            raise CommandError(f"Unable to expand {model._meta.label} to {target} valid records. Last validation error: {detail}")
        source_rows.append(created)
        sequence += 1
        if created_counts is not None:
            created_counts[model._meta.label] = created_counts.get(model._meta.label, 0) + 1


@transaction.atomic
def expand_presentation_dataset(*, record, users, created_counts, reused_counts, company_a, company_b, company_c, company_d, insurer, insurer_b, employee_a, employee_b, service_requests, seeded_claims, today, now):
    from accounts.models import (
        AppointmentProposal, OrganizationalPosition, OrganizationalUnit, PositionAssignment, RoleAssignment, User, UserNotification,
    )
    from announcements.models import Announcement
    from assets.models import (
        AssetPolicyEndorsement, AssetPolicyPeriod, AssetValuation, InsuredAsset, Vehicle,
    )
    from auditlog.models import AuditEvent
    from claims.models import Claim, ClaimObjection, ClaimPayment
    from correspondence.models import (
        Correspondence, CorrespondenceEvent, CorrespondenceLink, CorrespondenceSequence,
    )
    from delegations.models import DelegationEvent, WorkDelegation
    from documents.models import (
        DocumentAccessEvent, DocumentLink, DocumentRecord, DocumentVersion,
    )
    from imports.models import ImportBatch, InsuredRosterRecord
    from insurance.models import Contract, ContractRevision, InsuranceLine, Insurer
    from organizations.models import (
        Company, CompanyLeadershipPosition, CompanyLeadershipTitle,
        Person, PersonChangeRequest, PersonDataIssue, PersonEmployment, PersonRelationship,
    )
    from requests_portal.models import ServiceRequest
    from tasks.models import InternalTask, TaskEvent
    from workflow.models import (
        BusinessCalendar, CalendarHoliday, WorkflowCase, WorkflowDefinition,
        WorkflowEvent, WorkflowSatisfactionSurvey, WorkflowStep, WorkflowTransition,
    )

    admin = users["admin.demo"]
    head = users["head.demo"]
    health_lead = users["supervisor.demo"]
    health_specialist = users["specialist.demo"]
    fire_specialist = users["specialist.fire.demo"]
    motor_specialist = users["Mahbod"]
    start_date = date(2026, 1, 1)
    end_date = date(2028, 12, 29)

    def ensure(model, lookup, defaults, verify_fields=None, *, return_created=False):
        obj, created = record(model, lookup, defaults, verify_fields)
        return (obj, created) if return_created else obj

    # 1) Enterprise scope: one parent, 49 subsidiaries, 50 insurers and
    # named company/insurer representatives. This makes scoping visible.
    companies = [company_a, company_b, company_c, company_d]
    company_index = 5
    while len(companies) < MINIMUM_PER_MODEL:
        company = ensure(
            Company,
            {"code": f"DEMO-PRES-COMP-{company_index:03d}"},
            {
                "name": f"شرکت تابعه نمایشی {company_index:03d}",
                "parent": company_a,
                "is_parent": False,
                "is_active": True,
            },
            verify_fields=(),
        )
        companies.append(company)
        company_index += 1

    insurers = [insurer, insurer_b]
    insurer_index = 3
    while len(insurers) < MINIMUM_PER_MODEL:
        insurer_row = ensure(
            Insurer,
            {"name": f"بیمه‌گر نمایشی شماره {insurer_index:03d}"},
            {
                "contact_name": f"کارشناس بیمه‌گر {insurer_index:03d}",
                "contact_email": f"demo-insurer-{insurer_index:03d}@example.invalid",
                "contact_phone": f"0219000{insurer_index:04d}",
                "is_active": True,
            },
            verify_fields=(),
        )
        insurers.append(insurer_row)
        insurer_index += 1

    company_representatives = {}
    persons_by_company = {}
    health_contracts = {}
    company_users = {}
    insurer_representatives = {}

    for index, company in enumerate(companies, start=1):
        national_id = f"982000{index:04d}"
        representative = _ensure_user(
            username=f"Namayande{index}",
            role=User.Role.SUBSIDIARY_REP,
            company=company,
            national_id=national_id,
            first_name="نماینده",
            last_name=f"شرکت {index:02d}",
            mobile=f"091200{index:06d}",
        )
        company_representatives[company.pk] = representative
        company_users[company.pk] = representative
        users[f"Namayande{index}"] = representative
        _ensure_role_assignment(
            record,
            user=representative,
            role=RoleAssignment.Role.SUBSIDIARY_REP,
            company=company,
            line_code="*",
            granted_by=admin,
            approved_by=head,
            reason="انتصاب نماینده شرکت در داده نمایشی؛ محدود به همان شرکت",
        )
        # A company representative is also an insured employee in the demo,
        # so the same persona can submit requests for self and dependents.
        _ensure_role_assignment(
            record,
            user=representative,
            role=RoleAssignment.Role.INSURED_PERSON,
            company=company,
            line_code="*",
            granted_by=admin,
            approved_by=head,
            reason="ثبت نقش هم‌زمان بیمه‌شده برای نماینده شاغل شرکت",
        )

        person = ensure(
            Person,
            {"national_id": national_id},
            {
                "company": company,
                "user": representative,
                "personnel_code": f"PRES-{index:04d}",
                "first_name": "کاربر",
                "last_name": f"نمایشی {index:02d}",
                "birth_date": date(1980 + (index % 25), 1 + (index % 12), 1 + (index % 27)),
                "relationship": Person.Relationship.EMPLOYEE,
                "gender": ("male", "female", "unknown")[(index - 1) % 3],
                "employee": None,
                "mobile": representative.mobile,
                "iban": f"IR{index + 9000:024d}",
                "is_insured": True,
                "is_active": True,
            },
            verify_fields=("company", "user", "personnel_code", "relationship", "gender"),
        )
        persons_by_company[company.pk] = person

        ensure(
            PersonEmployment,
            {"person": person, "company": company, "source_reference": f"DEMO-PRES-EMP-{index:04d}"},
            {
                "personnel_code": person.personnel_code,
                "job_title": "نماینده شرکت / کارمند",
                "valid_from": start_date,
                "valid_until": None,
                "status": PersonEmployment.Status.ACTIVE,
                "created_by": head,
                "approved_by": head,
            },
            verify_fields=("personnel_code", "status"),
        )
        ensure(
            CompanyLeadershipTitle,
            {"company": company, "person": person, "title": "نماینده شرکت"},
            {
                "valid_from": start_date,
                "valid_until": None,
                "declared_by": representative,
            },
            verify_fields=(),
        )

        unit = ensure(
            OrganizationalUnit,
            {"code": f"DEMO-PRES-UNIT-{index:03d}"},
            {
                "name": f"واحد اداری شرکت {index:02d}",
                "parent": None,
                "company": company,
                "is_active": True,
            },
            verify_fields=(),
        )
        level_titles = {
            OrganizationalPosition.Level.DEPUTY: "معاون",
            OrganizationalPosition.Level.DIRECTOR: "مدیر",
            OrganizationalPosition.Level.HEAD: "رئیس",
            OrganizationalPosition.Level.SUPERVISOR: "سرپرست",
            OrganizationalPosition.Level.RESPONSIBLE: "مسئول",
            OrganizationalPosition.Level.SPECIALIST: "کارشناس",
        }
        for level in OrganizationalPosition.Level.values:
            position = ensure(
                OrganizationalPosition,
                {"unit": unit, "code": f"DEMO-COMPANY-LEVEL-{level}"},
                {
                    "title": f"{level_titles[level]} واحد {company.name}",
                    "level": level,
                    "is_active": True,
                },
                verify_fields=(),
            )
            ensure(
                PositionAssignment,
                {"user": representative, "unit": unit, "position": position, "line_code": "*"},
                {
                    "valid_from": start_date,
                    "valid_until": None,
                    "is_active": True,
                    "reason": f"انتصاب نمایشی سمت {level_titles[level]} برای نمایش چندسمتی بودن اشخاص",
                    "granted_by": admin,
                    "approved_by": head,
                },
                verify_fields=(),
            )

    for index, insurer_row in enumerate(insurers, start=1):
        username = "Saman" if index == 1 else f"Saman{index}"
        insurer_user = _ensure_user(
            username=username,
            role=User.Role.INSURER,
            insurer=insurer_row,
            first_name="نماینده",
            last_name=f"بیمه‌گر {index:02d}",
            mobile=f"091233{index:06d}",
        )
        insurer_representatives[insurer_row.pk] = insurer_user
        users[username] = insurer_user
        _ensure_role_assignment(
            record,
            user=insurer_user,
            role=RoleAssignment.Role.INSURER_REP,
            insurer=insurer_row,
            line_code="",
            granted_by=admin,
            approved_by=head,
            reason="انتصاب نماینده بیمه‌گر در محدوده همان بیمه‌گر",
        )

    # Dependents: every relationship type is represented, connected to a
    # valid primary insured person and constrained to the same company.
    dependent_relationships = [
        Person.Relationship.SPOUSE,
        Person.Relationship.CHILD,
        Person.Relationship.FATHER,
        Person.Relationship.MOTHER,
        Person.Relationship.OTHER,
    ]
    dependents_by_company = {}
    for index, company in enumerate(companies, start=1):
        primary = persons_by_company[company.pk]
        relationship = dependent_relationships[(index - 1) % len(dependent_relationships)]
        if relationship == Person.Relationship.CHILD:
            birth = date(2010 + index % 10, 1 + index % 12, 1 + index % 27)
        elif relationship in {Person.Relationship.FATHER, Person.Relationship.MOTHER}:
            birth = date(1950 + index % 20, 1 + index % 12, 1 + index % 27)
        else:
            birth = date(1980 + index % 20, 1 + index % 12, 1 + index % 27)
        dependent = ensure(
            Person,
            {"national_id": f"982100{index:04d}"},
            {
                "company": company,
                "user": None,
                "personnel_code": "",
                "first_name": "عضو خانواده",
                "last_name": f"خانواده {index:03d}",
                "birth_date": birth,
                "relationship": relationship,
                "employee": primary,
                "mobile": f"091288{index:06d}",
                "iban": "",
                "is_insured": True,
                "is_active": True,
            },
            verify_fields=("company", "relationship", "employee"),
        )
        dependents_by_company[company.pk] = dependent

    # Explicit, synthetic coverage for the three append-only governance/import
    # models introduced after the original presentation fixture manifest.
    # These examples exercise their real validation paths and never mutate
    # operational records or grant live roles in a production database.
    representative_rows = [
        (company, company_representatives[company.pk], persons_by_company[company.pk])
        for company in companies
    ]

    for index, (company, representative, _person) in enumerate(representative_rows, start=1):
        active_assignment = RoleAssignment.objects.filter(
            user=representative,
            role=RoleAssignment.Role.SUBSIDIARY_REP,
            company=company,
            line_code="*",
            is_active=True,
        ).order_by("pk").first()
        if active_assignment is None:
            raise CommandError(
                f"Missing active demo representative assignment for {company.code}; "
                "appointment proposal fixtures cannot be generated."
            )

        scenario = (index - 1) % 3
        if scenario == 0:
            operation = AppointmentProposal.Operation.ASSIGN
            status = AppointmentProposal.Status.PENDING
            assignable_roles = (
                RoleAssignment.Role.SUBSIDIARY_REP,
                RoleAssignment.Role.INSURER_REP,
                RoleAssignment.Role.SYSTEM_ADMIN,
            )
            proposed_role = assignable_roles[((index - 1) // 3) % len(assignable_roles)]
            proposal_fields = {"role": proposed_role}
            if proposed_role == RoleAssignment.Role.SUBSIDIARY_REP:
                proposal_fields.update({"company": company, "line_code": "*"})
            elif proposed_role == RoleAssignment.Role.INSURER_REP:
                proposal_fields["insurer"] = insurer if index % 2 else insurer_b
            review_fields = {}
        elif scenario == 1:
            operation = AppointmentProposal.Operation.CHANGE
            status = AppointmentProposal.Status.REJECTED
            proposal_fields = {
                "role": RoleAssignment.Role.SUBSIDIARY_REP,
                "company": company,
                "line_code": "*",
                "target_role_assignment": active_assignment,
            }
            review_fields = {
                "reviewed_by": head,
                "reviewed_at": now,
                "review_note": "پیشنهاد نمونه برای نمایش نتیجه رد توسط رئیس اداره.",
            }
        else:
            operation = AppointmentProposal.Operation.END
            status = AppointmentProposal.Status.APPROVED
            historical_assignment = ensure(
                RoleAssignment,
                {
                    "user": representative,
                    "role": RoleAssignment.Role.SUBSIDIARY_REP,
                    "company": company,
                    "line_code": "*",
                    "is_active": False,
                    "valid_from": start_date,
                },
                {
                    "valid_until": today - timedelta(days=1),
                    "reason": "انتصاب تاریخی نمایشی؛ خاتمه‌یافته پیش از تاریخ جاری.",
                    "granted_by": admin,
                    "approved_by": head,
                },
                verify_fields=("valid_until", "reason"),
            )
            proposal_fields = {
                "target_role_assignment": historical_assignment,
                "applied_role_assignment": historical_assignment,
            }
            review_fields = {
                "reviewed_by": head,
                "reviewed_at": now,
            }

        ensure(
            AppointmentProposal,
            {
                "user": representative,
                "operation": operation,
                "status": status,
            },
            {
                **proposal_fields,
                "valid_from": today + timedelta(days=30),
                "reason": f"سناریوی نمایشی انتصاب شماره {index:04d}؛ بدون تغییر دسترسی عملیاتی.",
                "requested_by": admin,
                **review_fields,
            },
            verify_fields=(),
        )

    roster_batch = ensure(
        ImportBatch,
        {"batch_number": "DEMO-PRES-INSURED-ROSTER"},
        {
            "source_type": "insured_roster",
            "file": _sample_xlsx("demo-insured-roster.xlsx", "insured_roster", 1),
            "uploaded_by": admin,
            "status": ImportBatch.Status.PROCESSED,
            "total_rows": len(representative_rows),
            "valid_rows": len(representative_rows),
            "invalid_rows": 0,
            "result_report": "فهرست بیمه‌شدگان ساختگی برای آزمون پوشش داده نمایشی.",
            "reviewed_by": admin,
            "reviewed_at": now,
            "review_note": "داده ساختگی؛ صرفاً برای محیط نمایشی.",
        },
        verify_fields=("source_type", "status", "total_rows", "valid_rows"),
    )
    for index, (company, _representative, person) in enumerate(representative_rows, start=1):
        ensure(
            InsuredRosterRecord,
            {"person": person, "version": 1},
            {
                "company": company,
                "batch": roster_batch,
                "source_row": index,
                "member_code": f"PRES-{index:04d}",
                "primary_member_code": f"PRES-{index:04d}",
                "policy_number": "DEMO-PRES-ROSTER-2026",
                "coverage_start": start_date,
                "coverage_end": end_date,
                "premium_amount": Decimal("1000000.00"),
                "source_data": {"fixture": "DEMO-PRESENTATION", "row": index},
                "person_before": {},
                "person_after": {
                    "national_id": person.national_id,
                    "first_name": person.first_name,
                    "last_name": person.last_name,
                    "company": company.name,
                },
                "changes": {},
                "approved_fields": [],
                "rejected_fields": [],
                "imported_by": admin,
                "approved_by": admin,
            },
            verify_fields=("company", "batch", "source_row", "policy_number"),
        )

    primary_people = [person for _company, _rep, person in representative_rows]
    dependent_people = [dependents_by_company[company.pk] for company in companies]
    for index, person in enumerate(primary_people[:10], start=1):
        ensure(
            PersonDataIssue,
            {"person": person, "field_name": PersonDataIssue.Field.BIRTH_DATE},
            {
                "status": PersonDataIssue.Status.RESOLVED,
                "previous_value": "",
                "resolved_value": person.birth_date.isoformat(),
                "resolved_by": admin,
                "resolved_at": now,
                "source_reference": f"DEMO-PRES-BIRTHDATE-{index:04d}",
            },
            verify_fields=("status", "resolved_value"),
        )
    for index, person in enumerate(primary_people[10:20], start=1):
        ensure(
            PersonDataIssue,
            {"person": person, "field_name": PersonDataIssue.Field.MOBILE},
            {
                "status": PersonDataIssue.Status.RESOLVED,
                "previous_value": "",
                "resolved_value": person.mobile,
                "resolved_by": admin,
                "resolved_at": now,
                "source_reference": f"DEMO-PRES-MOBILE-{index:04d}",
            },
            verify_fields=("status", "resolved_value"),
        )
    for index, person in enumerate(dependent_people[:15], start=1):
        ensure(
            PersonDataIssue,
            {"person": person, "field_name": PersonDataIssue.Field.IBAN},
            {
                "status": PersonDataIssue.Status.OPEN,
                "previous_value": "",
                "source_reference": f"DEMO-PRES-IBAN-OPEN-{index:04d}",
            },
            verify_fields=("status", "source_reference"),
        )
    for index, person in enumerate(dependent_people[15:30], start=1):
        ensure(
            PersonDataIssue,
            {"person": person, "field_name": PersonDataIssue.Field.IBAN},
            {
                "status": PersonDataIssue.Status.ASSIGNED,
                "assigned_to": company_representatives[person.company_id],
                "assigned_by": admin,
                "assigned_at": now,
                "previous_value": "",
                "source_reference": f"DEMO-PRES-IBAN-ASSIGNED-{index:04d}",
            },
            verify_fields=("status", "assigned_to", "assigned_by"),
        )

    # Historical employment examples include transfers, retirement and
    # termination without changing the current active employment pointer.
    employment_statuses = [
        PersonEmployment.Status.TRANSFERRED,
        PersonEmployment.Status.RETIRED,
        PersonEmployment.Status.TERMINATED,
    ]
    historical_employments_by_person = {}
    for index, company in enumerate(companies, start=1):
        person = persons_by_company[company.pk]
        previous_company = companies[index % len(companies)]
        if previous_company.pk == company.pk:
            previous_company = companies[(index + 1) % len(companies)]
        status = employment_statuses[(index - 1) % len(employment_statuses)]
        historical_employment = ensure(
            PersonEmployment,
            {"person": person, "company": previous_company, "source_reference": f"DEMO-PRES-HISTORY-{index:04d}"},
            {
                "personnel_code": f"HIST-{index:04d}",
                "job_title": "سمت پیشین ثبت‌شده در تاریخچه",
                "valid_from": start_date - timedelta(days=900),
                "valid_until": start_date - timedelta(days=100),
                "status": status,
                "created_by": head,
                "approved_by": head,
            },
            verify_fields=("status", "valid_from", "valid_until"),
        )
        # Keep the actual persisted employment row as the sole source of
        # company and date boundaries for any historical appointment.
        historical_employments_by_person[person.pk] = historical_employment

    # Company-declared leadership and operational titles intentionally allow
    # several concurrent positions for one person, with a historical title.
    company_titles = (
        "مدیرعامل", "عضو هیئت‌مدیره", "رئیس هیئت‌مدیره",
        "معاون منابع انسانی", "مدیر منابع انسانی", "نماینده سلامت و درمان",
        "نماینده بیمه خودرو", "مسئول بیمه اموال",
    )
    # Each company owns its own selectable leadership-title catalog. Keep the
    # catalog records separate from a person's dated appointment, and link
    # appointments to the matching company-scoped option below.
    leadership_positions_by_company = {}
    for company in companies:
        positions = {}
        for title_index, title in enumerate(company_titles, start=1):
            positions[title_index] = ensure(
                CompanyLeadershipPosition,
                {"company": company, "code": f"demo-title-{title_index:02d}"},
                {"title": title, "is_active": True},
                verify_fields=("title", "is_active"),
            )
        leadership_positions_by_company[company.pk] = positions

    for index, company in enumerate(companies, start=1):
        person = persons_by_company[company.pk]
        for title_index, title in enumerate(company_titles, start=1):
            # The historical CEO example belongs to the person's previous
            # employer, whose employment interval was created above. Keeping
            # the appointment on the current company would place its dates
            # outside every valid employment row and correctly fail model
            # validation.
            historical_title = title_index == 1 and index % 4 == 0
            title_company = company
            valid_from = start_date
            valid_until = None
            if historical_title:
                historical_employment = historical_employments_by_person.get(person.pk)
                if historical_employment is None:
                    raise CommandError(
                        f"No historical employment fixture exists for person {person.pk}; "
                        "historical leadership title was not created."
                    )
                title_company = historical_employment.company
                valid_from = historical_employment.valid_from
                valid_until = historical_employment.valid_until

            position = leadership_positions_by_company[title_company.pk][title_index]
            ensure(
                CompanyLeadershipTitle,
                {"company": title_company, "person": person, "title": title},
                {
                    "position": position,
                    "valid_from": valid_from,
                    "valid_until": valid_until,
                    "declared_by": company_representatives[title_company.pk],
                },
                verify_fields=("position",),
            )

    # Historical dependent relationships: create synthetic, inactive dependents
    # through Person.save() so its normal relationship synchronization runs,
    # then close/void only the freshly-created namespaced relationship row.
    # Existing active dependents from the base seed are deliberately untouched.
    relationship_history_specs = (
        (
            "9829999001", "DEMO-PRES-REL-ENDED-001",
            Person.Relationship.CHILD, PersonRelationship.Status.ENDED,
            date(2025, 1, 1), date(2025, 12, 31),
        ),
        (
            "9829999002", "DEMO-PRES-REL-VOIDED-002",
            Person.Relationship.SPOUSE, PersonRelationship.Status.VOIDED,
            date(2025, 5, 1), date(2025, 5, 2),
        ),
    )
    primary_person = persons_by_company[company_a.pk]
    for (
        national_id, source_reference, relationship_type, status,
        valid_from, valid_until,
    ) in relationship_history_specs:
        dependent = ensure(
            Person,
            {"national_id": national_id},
            {
                "company": company_a,
                "user": None,
                "personnel_code": source_reference,
                "first_name": "وابسته",
                "last_name": "تاریخی نمایشی",
                "birth_date": (
                    date(2012, 4, 1)
                    if relationship_type == Person.Relationship.CHILD
                    else date(1985, 6, 1)
                ),
                "relationship": relationship_type,
                "employee": primary_person,
                "mobile": "",
                "iban": "",
                "is_insured": False,
                "is_active": False,
            },
            verify_fields=(
                "company", "user", "personnel_code", "relationship",
                "employee", "is_insured", "is_active",
            ),
        )
        relationship = PersonRelationship.objects.filter(
            primary_person=primary_person,
            dependent_person=dependent,
            source_reference="legacy-person-employee",
        ).first()
        if relationship is not None:
            relationship.relationship_type = relationship_type
            relationship.status = status
            relationship.valid_from = valid_from
            relationship.valid_until = valid_until
            relationship.source_reference = source_reference
            relationship.save()
        else:
            relationship = PersonRelationship.objects.filter(
                primary_person=primary_person,
                dependent_person=dependent,
                source_reference=source_reference,
            ).first()
            if relationship is None or (
                relationship.relationship_type != relationship_type
                or relationship.status != status
                or relationship.valid_from != valid_from
                or relationship.valid_until != valid_until
            ):
                raise CommandError(
                    f"Presentation relationship fixture collision for {source_reference}; "
                    "the existing relationship was not changed."
                )

    # All insurance lines have active contracts for each company. This keeps
    # every generated claim/asset/person-change within a valid contract scope.
    line_specs = (
        (InsuranceLine.HEALTH, "health"),
        (InsuranceLine.LIFE, "life"),
        (InsuranceLine.LIABILITY, "liability"),
        (InsuranceLine.FIRE, "fire"),
        (InsuranceLine.THIRD_PARTY, "third_party"),
        (InsuranceLine.BODY, "body"),
        (InsuranceLine.OTHER, "other"),
    )
    contracts_by_company_line = {}
    for company_number, company in enumerate(companies, start=1):
        insurer_for_company = insurers[(company_number - 1) % len(insurers)]
        for line, line_code in line_specs:
            code = f"DEMO-PRES-{company_number:03d}-{line_code.upper()}"
            contract, contract_created = ensure(
                Contract,
                {"code": code},
                {
                    "title": f"قرارداد نمایشی {line_code} شرکت {company_number:02d}",
                    "insurer": insurer_for_company,
                    "line": line,
                    "start_date": start_date,
                    "end_date": end_date,
                    "coverage_summary": f"پوشش نمونه رشته {line_code} برای شرکت {company_number:02d}",
                    "terms": "شرایط، سقف‌ها و استثناهای ساختگی؛ فاقد اثر حقوقی.",
                    "status": Contract.Status.ACTIVE,
                    "is_active": True,
                },
                verify_fields=("insurer", "line", "start_date", "end_date"),
                return_created=True,
            )
            if contract_created:
                contract.companies.set([company])
            elif set(contract.companies.values_list("pk", flat=True)) != {company.pk}:
                raise CommandError(
                    f"Seed collision in Contract ({code}): company scope differs; "
                    "the existing many-to-many relation was not changed."
                )
            contracts_by_company_line[(company.pk, line)] = contract
        health_contracts[company.pk] = contracts_by_company_line[(company.pk, InsuranceLine.HEALTH)]

    # Contract lifecycle: all defined states appear in the presentation,
    # with dates and is_active kept consistent with each state.
    contract_status_examples = (
        Contract.Status.DRAFT,
        Contract.Status.PENDING_APPROVAL,
        Contract.Status.APPROVED,
        Contract.Status.ACTIVE,
        Contract.Status.EXPIRED,
        Contract.Status.TERMINATED,
        Contract.Status.REJECTED,
        Contract.Status.LEGACY_INACTIVE,
    )
    for index, status in enumerate(contract_status_examples, start=1):
        if status in {Contract.Status.EXPIRED, Contract.Status.TERMINATED, Contract.Status.LEGACY_INACTIVE}:
            start_at = today - timedelta(days=365)
            end_at = today - timedelta(days=30)
        elif status == Contract.Status.APPROVED:
            start_at = today + timedelta(days=30)
            end_at = today + timedelta(days=395)
        else:
            start_at = today
            end_at = today + timedelta(days=365)
        lifecycle_contract, lifecycle_created = ensure(
            Contract,
            {"code": f"DEMO-PRES-LIFECYCLE-{status.upper()}"},
            {
                "title": f"نمونه چرخه عمر قرارداد — {status}",
                "insurer": insurers[(index - 1) % len(insurers)],
                "line": line_specs[(index - 1) % len(line_specs)][0],
                "start_date": start_at,
                "end_date": end_at,
                "coverage_summary": "نمونه وضعیت چرخه عمر قرارداد برای پرزنتیشن.",
                "terms": "شرایط ساختگی؛ بدون اثر حقوقی یا مالی.",
                "status": status,
                "is_active": status == Contract.Status.ACTIVE,
            },
            verify_fields=("status", "start_date", "end_date", "insurer", "line"),
            return_created=True,
        )
        lifecycle_company = companies[(index - 1) % len(companies)]
        if lifecycle_created:
            lifecycle_contract.companies.set([lifecycle_company])
        elif set(lifecycle_contract.companies.values_list("pk", flat=True)) != {lifecycle_company.pk}:
            raise CommandError(
                f"Seed collision in lifecycle contract ({lifecycle_contract.code}): "
                "company scope differs; the existing relation was not changed."
            )

    # A distinct contract revision for each state; every unapplied revision
    # belongs to a different contract to respect the one-open-revision rule.
    revision_statuses = list(ContractRevision.Status.values)
    revision_contracts = list(
        Contract.objects.filter(code__startswith="DEMO-PRES-").exclude(code__startswith="DEMO-PRES-LIFECYCLE-").order_by("pk")[:50]
    )
    for index, contract in enumerate(revision_contracts, start=1):
        status = revision_statuses[(index - 1) % len(revision_statuses)]
        is_termination = status == ContractRevision.Status.TERMINATED
        snapshot = {
            "code": contract.code,
            "title": contract.title,
            "insurer_id": contract.insurer_id,
            "line": contract.line,
            "start_date": contract.start_date.isoformat(),
            "end_date": contract.end_date.isoformat(),
            "coverage_summary": contract.coverage_summary,
            "terms": contract.terms,
            "company_ids": sorted(contract.companies.values_list("pk", flat=True)),
        }
        ensure(
            ContractRevision,
            {"contract": contract, "revision_number": 1},
            {
                "description": f"نسخه نمایشی شماره {index:03d} با وضعیت {status}",
                "created_by": health_specialist,
                "status": status,
                "snapshot": snapshot,
                "effective_date": today + timedelta(days=30) if status in {
                    ContractRevision.Status.APPROVED, ContractRevision.Status.TERMINATED
                } else None,
                "approved_by": admin if status in {
                    ContractRevision.Status.APPROVED, ContractRevision.Status.TERMINATED
                } else None,
                "approved_at": now if status in {
                    ContractRevision.Status.APPROVED, ContractRevision.Status.TERMINATED
                } else None,
                "is_termination": is_termination,
                "termination_reason": "نمونه فسخ با رعایت مهلت اعلام" if is_termination else "",
                "notice_date": today if is_termination else None,
            },
            verify_fields=("status", "snapshot", "is_termination"),
        )

    # The base script's initial contract remains valid for its original scope;
    # generated records use the company-specific contracts above.
    change_types = list(PersonChangeRequest.ChangeType.values)
    change_statuses = list(PersonChangeRequest.Status.values)
    for index, company in enumerate(companies, start=1):
        person = persons_by_company[company.pk]
        contract = health_contracts[company.pk]
        change_type = change_types[(index - 1) % len(change_types)]
        field_name = PersonChangeRequest.FIELD_MAP[change_type]
        current = getattr(person, field_name)
        current_value = current.isoformat() if hasattr(current, "isoformat") else str(current or "")
        requested_values = {
            PersonChangeRequest.ChangeType.MOBILE: f"091299{index:06d}",
            PersonChangeRequest.ChangeType.IBAN: f"IR{index + 19000:024d}",
            PersonChangeRequest.ChangeType.NATIONAL_ID: f"982200{index:04d}",
            PersonChangeRequest.ChangeType.FIRST_NAME: f"نام جایگزین {index:03d}",
            PersonChangeRequest.ChangeType.LAST_NAME: f"نام‌خانوادگی جایگزین {index:03d}",
            PersonChangeRequest.ChangeType.PERSONNEL_CODE: f"PRES-NEW-{index:04d}",
            PersonChangeRequest.ChangeType.BIRTH_DATE: (date(1990, 1, 1) + timedelta(days=index)).isoformat(),
        }
        status = change_statuses[(index - 1) % len(change_statuses)]
        ensure(
            PersonChangeRequest,
            {"person": person, "change_type": change_type},
            {
                "company": company,
                "contract": contract,
                "requested_by": person.user,
                "current_value": current_value,
                "requested_value": requested_values[change_type],
                "reason": f"درخواست نمایشی اصلاح {dict(PersonChangeRequest.ChangeType.choices)[change_type]}؛ سناریو {index:03d}.",
                "status": status,
                "approved_by": head if status == PersonChangeRequest.Status.APPROVED else None,
                "approved_at": now if status == PersonChangeRequest.Status.APPROVED else None,
                "rejected_by": head if status == PersonChangeRequest.Status.REJECTED else None,
                "rejected_at": now if status == PersonChangeRequest.Status.REJECTED else None,
            },
            verify_fields=("company", "contract", "requested_by", "current_value", "requested_value", "reason"),
        )

    # Claims cover final decision, rejection, partial settlement, full
    # settlement, closure, insurer-declared duplicates, and all insurance lines.
    generated_claims = []
    claim_statuses = (
        Claim.Status.APPROVED,
        Claim.Status.REJECTED,
        Claim.Status.PARTIALLY_PAID,
        Claim.Status.PAID,
        Claim.Status.CLOSED,
    )
    line_codes_by_line = {line: line_code for line, line_code in line_specs}
    specialist_by_line = {
        InsuranceLine.HEALTH: health_specialist,
        InsuranceLine.LIFE: health_lead,
        InsuranceLine.LIABILITY: fire_specialist,
        InsuranceLine.FIRE: fire_specialist,
        InsuranceLine.THIRD_PARTY: motor_specialist,
        InsuranceLine.BODY: motor_specialist,
        InsuranceLine.OTHER: health_lead,
    }
    for index in range(1, 51):
        company = companies[(index - 1) % len(companies)]
        line, line_code = line_specs[(index - 1) % len(line_specs)]
        contract = contracts_by_company_line[(company.pk, line)]
        person = persons_by_company[company.pk] if index % 2 else dependents_by_company[company.pk]
        insurer_user = insurer_representatives[contract.insurer_id]
        status = claim_statuses[(index - 1) % len(claim_statuses)]
        requested = Decimal("900000") + Decimal(index * 1000)
        assessed = Decimal("700000") + Decimal(index * 500)
        payable = Decimal("0") if status == Claim.Status.REJECTED else assessed
        paid = (
            Decimal("200000") if status == Claim.Status.PARTIALLY_PAID
            else payable if status in {Claim.Status.PAID, Claim.Status.CLOSED}
            else Decimal("0")
        )
        service_date = today - timedelta(days=45 + index)
        registered_date = today - timedelta(days=30 + index)
        duplicate = index % 13 == 0
        claim = ensure(
            Claim,
            {"claim_number": f"DEMO-PRES-CLM-{index:04d}"},
            {
                "source_claim_number": f"INS-PRES-{index:04d}",
                "person": person,
                "company_snapshot": company,
                "contract": contract,
                "insurer": contract.insurer,
                "service_date": service_date,
                "registered_date": registered_date,
                "source_registered_date": registered_date,
                "contract_number_snapshot": contract.code,
                "service_type": f"خسارت نمونه رشته {line_code} شماره {index:04d}",
                "requested_amount": requested,
                "assessed_amount": assessed,
                "payable_amount": payable,
                "paid_amount": paid,
                "payment_date": registered_date if paid > 0 else None,
                "status": status,
                "source_reference": "DEMO-PRESENTATION-CLAIMS",
                "source_duplicate_status": (
                    Claim.DuplicateStatus.DECLARED_DUPLICATE if duplicate
                    else Claim.DuplicateStatus.NOT_DECLARED
                ),
                "source_duplicate_reference": f"INS-PRES-{max(1, index - 1):04d}" if duplicate else "",
                "source_duplicate_note": "تکراری بودن فقط با اعلام رسمی نماینده بیمه‌گر ثبت شده است." if duplicate else "",
                "source_duplicate_reported_at": now if duplicate else None,
                "source_duplicate_reported_by": insurer_user if duplicate else None,
                "assessment_note": f"ارزیابی غیرپزشکی نمونه رشته {line_code}.",
                "assessed_by": specialist_by_line[line],
                "assessed_at": now - timedelta(days=2),
                "result_sent_at": now - timedelta(days=1),
                "result_sent_by": specialist_by_line[line],
            },
            verify_fields=("person", "company_snapshot", "contract", "insurer", "status", "source_claim_number"),
        )
        generated_claims.append(claim)

        if paid > 0:
            tranche_amount = paid / Decimal("4")
            for tranche in range(1, 5):
                ensure(
                    ClaimPayment,
                    {
                        "claim": claim,
                        "entry_type": ClaimPayment.EntryType.PAYMENT,
                        "source_reference": f"DEMO-PRES-PAY-{index:04d}-{tranche}",
                    },
                    {
                        "amount": tranche_amount,
                        "paid_at": registered_date,
                        "source_insurer": contract.insurer,
                        "recorded_by": insurer_user,
                        "confirmed_by": head,
                        "note": f"قسط {tranche} از چهار قسط پرداخت اعلام‌شده برای خسارت نمایشی.",
                        "is_legacy_import": False,
                    },
                    verify_fields=("amount", "source_insurer", "recorded_by", "confirmed_by"),
                )

        objection_statuses = list(ClaimObjection.Status.values)
        objection_status = objection_statuses[(index - 1) % len(objection_statuses)]
        ensure(
            ClaimObjection,
            {"claim": claim, "description": f"اعتراض نمایشی شماره {index:04d} به نتیجه خسارت."},
            {
                "submitted_by": persons_by_company[company.pk].user,
                "status": objection_status,
                "response": (
                    f"پاسخ نمایشی اعتراض شماره {index:04d}."
                    if objection_status in {ClaimObjection.Status.ANSWERED, ClaimObjection.Status.CLOSED}
                    else ""
                ),
                "deadline_at": claim.result_sent_at + timedelta(days=60),
            },
            verify_fields=("submitted_by", "status", "deadline_at"),
        )

    # Service-request coverage is deliberately larger than the set of request
    # kinds. Each case starts through the production workflow service.
    from workflow.services import resolve_initial_assignee, start_workflow, transition_case, set_final_lock

    def start_case(obj, code, actor, note):
        content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
        existing_case = WorkflowCase.objects.filter(
            definition__code=code,
            definition__is_active=True,
            content_type=content_type,
            object_id=str(obj.pk),
        ).first()
        if existing_case:
            return existing_case, False
        definition = WorkflowDefinition.objects.filter(code=code, is_active=True).order_by("-version").first()
        if definition is None:
            raise CommandError(f"Missing active workflow definition for demo scenario: {code}")
        assignee, delegation = resolve_initial_assignee(definition=definition, obj=obj, return_delegation=True)
        case = start_workflow(
            obj=obj,
            code=code,
            actor=actor,
            assignee=delegation.delegate_to if delegation else assignee,
            delegation=delegation,
            note=note,
        )
        return case, True

    demo_requests = list(ServiceRequest.objects.filter(reference__startswith="DEMO-PRES-REQ").order_by("pk"))
    request_kinds = list(ServiceRequest.Kind.values)
    demo_workflow_cases = []
    while ServiceRequest.objects.count() < MINIMUM_PER_MODEL:
        index = ServiceRequest.objects.count() + 1
        company = companies[(index - 1) % len(companies)]
        person = persons_by_company[company.pk]
        submitter = company_representatives[company.pk]
        kind = request_kinds[(index - 1) % len(request_kinds)]
        state_slot = index % 8
        # Keep insurer-referral samples in a non-confidential health request.
        if state_slot == 3:
            kind = ServiceRequest.Kind.EXCESS_COVERAGE
        item = ensure(
            ServiceRequest,
            {"reference": f"DEMO-PRES-REQ-{index:04d}"},
            {
                "kind": kind,
                "submitted_by": submitter,
                "person": person,
                "company": company,
                "title": f"درخواست نمایشی {index:04d} — {dict(ServiceRequest.Kind.choices)[kind]}",
                "description": "سناریوی ساختگی برای نمایش ثبت، ارجاع، پیگیری و ثبت نتیجه.",
                "status": ServiceRequest.Status.SUBMITTED,
                "assigned_to": None,
                "is_confidential": kind == ServiceRequest.Kind.MEDICAL_ASSISTANCE,
            },
            verify_fields=("kind", "submitted_by", "person", "company", "is_confidential"),
        )
        demo_requests.append(item)
        case, case_created = start_case(
            item, kind, submitter, f"شروع گردش کار نمایشی درخواست {item.reference}"
        )
        if case_created:
            demo_workflow_cases.append(case)
            def move(action, actor, recipient=None, note="اقدام نمایشی گردش کار"):
                return transition_case(
                    case_id=case.pk,
                    actor=actor,
                    action_code=action,
                    recipient=recipient,
                    note=note,
                )

            if state_slot == 1:
                move("accept_for_review", submitter, admin, "پذیرش اولیه برای نمایش تایم‌لاین بررسی")
            elif state_slot == 2:
                move("accept_for_review", submitter, admin)
                move("request_information", admin, submitter, "مدرک تکمیلی نمونه برای ادامه بررسی لازم است.")
            elif state_slot == 3:
                move("accept_for_review", submitter, admin)
                applicable_contract = contracts_by_company_line[(company.pk, InsuranceLine.HEALTH)]
                insurer_recipient = insurer_representatives[applicable_contract.insurer_id]
                move("refer_to_insurer", admin, insurer_recipient, "ارجاع کنترل‌شده برای اعلام نظر بیمه‌گر.")
            elif state_slot == 4:
                move("accept_for_review", submitter, admin)
                move("approve", admin, admin, "درخواست پس از بررسی نمونه تأیید شد.")
            elif state_slot == 5:
                move("accept_for_review", submitter, admin)
                move("reject", admin, admin, "درخواست نمونه با شرایط قرارداد منطبق نیست.")
            elif state_slot == 6:
                move("accept_for_review", submitter, admin)
                move("approve", admin, admin)
                move("mark_completed", admin, admin)
            elif state_slot == 7:
                move("accept_for_review", submitter, admin)
                move("approve", admin, admin)
                move("mark_completed", admin, admin)
                move("finalize_completion", admin, None, "بستن نهایی سناریوی نمایشی.")

    # WorkflowCase carries a distinct COMPLETED status in addition to a
    # domain request being completed-but-awaiting-final-close. Keep one explicit
    # closed lifecycle snapshot so every model state can be presented.
    completed_request = ensure(
        ServiceRequest,
        {"reference": "DEMO-PRES-WF-COMPLETED"},
        {
            "kind": ServiceRequest.Kind.OTHER,
            "submitted_by": company_representatives[companies[0].pk],
            "person": persons_by_company[companies[0].pk],
            "company": companies[0],
            "title": "نمونه پرونده گردش‌کار تکمیل‌شده",
            "description": "پرونده تکمیل‌شده مستقل برای نمایش وضعیت نهایی گردش‌کار.",
            "status": ServiceRequest.Status.COMPLETED,
            "assigned_to": None,
            "is_confidential": False,
        },
        verify_fields=("kind", "company", "status"),
    )
    completed_definition = WorkflowDefinition.objects.filter(
        code=ServiceRequest.Kind.OTHER, is_active=True
    ).order_by("-version").first()
    if completed_definition is None:
        raise CommandError("The OTHER service-request workflow is required for completion-state coverage.")
    request_content_type = ContentType.objects.get_for_model(ServiceRequest, for_concrete_model=False)
    completed_case = ensure(
        WorkflowCase,
        {
            "definition": completed_definition,
            "content_type": request_content_type,
            "object_id": str(completed_request.pk),
        },
        {
            "current_step": None,
            "current_assignee": None,
            "status": WorkflowCase.Status.COMPLETED,
            "opened_at": now - timedelta(days=2),
            "first_viewed_at": now - timedelta(days=2, hours=-1),
            "first_action_at": now - timedelta(days=1),
            "sla_due_at": None,
            "closed_at": now - timedelta(days=1),
            "is_locked": False,
            "locked_by": None,
        },
        verify_fields=("status", "current_step", "current_assignee"),
    )
    ensure(
        WorkflowEvent,
        {
            "workflow_case": completed_case,
            "event_type": WorkflowEvent.EventType.ACTION,
            "action_code": "presentation_completed_snapshot",
            "note": "پرونده نمونه تکمیل و بسته شد.",
        },
        {
            "actor": admin,
            "from_step": completed_definition.steps.filter(is_initial=True).first(),
            "to_step": None,
            "from_assignee": admin,
            "to_assignee": None,
            "acted_at": now - timedelta(days=1),
            "sent_at": now - timedelta(days=1),
            "metadata": {"fixture": "DEMO-PRESENTATION", "lifecycle": "completed"},
        },
        verify_fields=(),
    )

    # Satisfaction answers must belong to genuinely completed workflow cases
    # and to the request's actual submitter. Create a distinct completed
    # request/case pair for each respondent so the model's ownership and
    # one-response-per-case constraints remain authoritative.
    for index in range(1, MINIMUM_PER_MODEL + 1):
        company = companies[(index - 1) % len(companies)]
        respondent = company_representatives[company.pk]
        request = ensure(
            ServiceRequest,
            {"reference": f"DEMO-PRES-SURVEY-{index:04d}"},
            {
                "kind": ServiceRequest.Kind.OTHER,
                "submitted_by": respondent,
                "person": persons_by_company[company.pk],
                "company": company,
                "title": f"درخواست تکمیل‌شده برای ارزیابی رضایت {index:04d}",
                "description": "درخواست ساختگی تکمیل‌شده برای نمایش ارزیابی رضایت از رسیدگی.",
                "status": ServiceRequest.Status.COMPLETED,
                "assigned_to": None,
                "is_confidential": False,
            },
            verify_fields=("kind", "submitted_by", "person", "company", "status"),
        )
        survey_case = ensure(
            WorkflowCase,
            {
                "definition": completed_definition,
                "content_type": request_content_type,
                "object_id": str(request.pk),
            },
            {
                "current_step": None,
                "current_assignee": None,
                "status": WorkflowCase.Status.COMPLETED,
                "opened_at": now - timedelta(days=4, minutes=index),
                "first_viewed_at": now - timedelta(days=3, minutes=index),
                "first_action_at": now - timedelta(days=2, minutes=index),
                "sla_due_at": None,
                "closed_at": now - timedelta(days=1, minutes=index),
                "is_locked": False,
                "locked_by": None,
            },
            verify_fields=("status", "current_step", "current_assignee"),
        )
        ensure(
            WorkflowEvent,
            {
                "workflow_case": survey_case,
                "event_type": WorkflowEvent.EventType.ACTION,
                "action_code": "presentation_completed_snapshot",
                "note": f"تکمیل درخواست نمایشی نظرسنجی {index:04d}",
            },
            {
                "actor": admin,
                "from_step": completed_definition.steps.filter(is_initial=True).first(),
                "to_step": None,
                "from_assignee": admin,
                "to_assignee": None,
                "acted_at": now - timedelta(days=1, minutes=index),
                "sent_at": now - timedelta(days=1, minutes=index),
                "metadata": {
                    "fixture": "DEMO-PRESENTATION",
                    "lifecycle": "completed",
                    "survey_sample": index,
                },
            },
            verify_fields=(),
        )
        ensure(
            WorkflowSatisfactionSurvey,
            {"workflow_case": survey_case, "respondent": respondent},
            {
                "rating": (index - 1) % 5 + 1,
                "comment": f"ارزیابی رضایت ساختگی شماره {index:04d} برای آزمون نمایش و گزارش‌گیری.",
            },
            verify_fields=("rating", "comment"),
        )

    # Position-routing examples use real internal (company-independent) units.
    # The workflow resolver intentionally excludes company-owned units, so the
    # sample hierarchy mirrors the Insurance Department organization tree.
    route_root = ensure(
        OrganizationalUnit,
        {"code": "DEMO-INS-ROUTE-ROOT"},
        {
            "name": "ریشه ساختار ارجاع نمایشی",
            "parent": None,
            "company": None,
            "is_active": True,
        },
        verify_fields=("name", "parent", "company", "is_active"),
    )
    route_child_same = ensure(
        OrganizationalUnit,
        {"code": "DEMO-INS-ROUTE-HEALTH"},
        {
            "name": "واحد رسیدگی سلامت نمایشی",
            "parent": route_root,
            "company": None,
            "is_active": True,
        },
        verify_fields=("name", "parent", "company", "is_active"),
    )
    route_child_linewide = ensure(
        OrganizationalUnit,
        {"code": "DEMO-INS-ROUTE-CLAIMS"},
        {
            "name": "واحد بررسی خسارت سلامت نمایشی",
            "parent": route_root,
            "company": None,
            "is_active": True,
        },
        verify_fields=("name", "parent", "company", "is_active"),
    )

    route_root_supervisor_position = ensure(
        OrganizationalPosition,
        {"unit": route_root, "code": "DEMO-INS-ROUTE-SUP"},
        {
            "title": "سرپرست ساختار ارجاع نمایشی",
            "level": int(OrganizationalPosition.Level.SUPERVISOR),
            "is_active": True,
        },
        verify_fields=("title", "level", "is_active"),
    )
    route_health_specialist_position = ensure(
        OrganizationalPosition,
        {"unit": route_child_same, "code": "DEMO-INS-ROUTE-SPEC"},
        {
            "title": "کارشناس سلامت ساختار ارجاع نمایشی",
            "level": int(OrganizationalPosition.Level.SPECIALIST),
            "is_active": True,
        },
        verify_fields=("title", "level", "is_active"),
    )
    route_same_unit_supervisor_position = ensure(
        OrganizationalPosition,
        {"unit": route_child_same, "code": "DEMO-INS-ROUTE-SAME-SUP"},
        {
            "title": "سرپرست واحد سلامت نمایشی",
            "level": int(OrganizationalPosition.Level.SUPERVISOR),
            "is_active": True,
        },
        verify_fields=("title", "level", "is_active"),
    )
    route_linewide_supervisor_position = ensure(
        OrganizationalPosition,
        {"unit": route_child_linewide, "code": "DEMO-INS-ROUTE-LINE-SUP"},
        {
            "title": "سرپرست واحد خسارت سلامت نمایشی",
            "level": int(OrganizationalPosition.Level.SUPERVISOR),
            "is_active": True,
        },
        verify_fields=("title", "level", "is_active"),
    )

    def ensure_route_assignment(user, unit, position, reason):
        ensure(
            PositionAssignment,
            {"user": user, "unit": unit, "position": position, "line_code": "health"},
            {
                "valid_from": start_date,
                "valid_until": None,
                "is_active": True,
                "reason": reason,
                "granted_by": admin,
                "approved_by": admin,
            },
            verify_fields=(
                "valid_from", "valid_until", "is_active", "reason",
                "granted_by", "approved_by",
            ),
        )

    ensure_route_assignment(
        health_specialist, route_child_same, route_health_specialist_position,
        "انتصاب مبنای ارجاع نمایشی از واحد سلامت",
    )
    ensure_route_assignment(
        head, route_root, route_root_supervisor_position,
        "انتصاب مبنای ارجاع نمایشی از واحد بالادست",
    )
    ensure_route_assignment(
        health_lead, route_child_same, route_same_unit_supervisor_position,
        "انتصاب مبنای ارجاع نمایشی در همان واحد",
    )
    ensure_route_assignment(
        health_lead, route_child_linewide, route_linewide_supervisor_position,
        "انتصاب مبنای ارجاع نمایشی در واحد دیگر همان رشته",
    )

    # Fifty active, versioned workflow definitions with two steps and explicit
    # approval/closure transitions. The first definitions are the real domain
    # workflows; the additional examples expose valid position-routing scopes.
    workflow_roles = list(RoleAssignment.Role.values)
    position_route_specs = {
        1: (
            WorkflowTransition.PositionRouteScope.ANCESTORS,
            RoleAssignment.Role.INSURANCE_SPECIALIST,
            int(OrganizationalPosition.Level.SUPERVISOR),
        ),
        2: (
            WorkflowTransition.PositionRouteScope.DESCENDANTS,
            RoleAssignment.Role.DEPARTMENT_HEAD,
            int(OrganizationalPosition.Level.SPECIALIST),
        ),
        3: (
            WorkflowTransition.PositionRouteScope.SAME_UNIT,
            RoleAssignment.Role.INSURANCE_SPECIALIST,
            int(OrganizationalPosition.Level.SUPERVISOR),
        ),
        4: (
            WorkflowTransition.PositionRouteScope.LINE_WIDE,
            RoleAssignment.Role.INSURANCE_SPECIALIST,
            int(OrganizationalPosition.Level.SUPERVISOR),
        ),
    }
    workflow_index = 1
    while WorkflowDefinition.objects.count() < MINIMUM_PER_MODEL:
        code = f"presentation-showcase-{workflow_index:03d}"
        if not WorkflowDefinition.objects.filter(code=code, version=1).exists():
            route_spec = position_route_specs.get(workflow_index)
            role = (
                route_spec[1]
                if route_spec
                else workflow_roles[(workflow_index - 1) % len(workflow_roles)]
            )
            recipient_levels = [route_spec[2]] if route_spec else []
            definition = WorkflowDefinition.objects.create(
                code=code,
                title=f"گردش نمایشی پیشرفته {workflow_index:03d}",
                version=1,
                created_by=admin,
                description=(
                    "تعریف نمونه برای نمایش ارجاع سمت‌محور و محدوده سازمانی معتبر."
                    if route_spec
                    else "تعریف نمونه برای نمایش نقش مجاز، مرحله آغازین، تصمیم، بازگشت‌پذیری و بستن پرونده."
                ),
            )
            pending = WorkflowStep.objects.create(
                definition=definition,
                code="pending",
                title="در انتظار اقدام",
                order=1,
                allowed_roles=[role],
                is_initial=True,
                sla_minutes=480,
                allow_return=True,
            )
            approved = WorkflowStep.objects.create(
                definition=definition,
                code="approved",
                title="تأییدشده",
                order=2,
                allowed_roles=[] if route_spec else [role],
                allowed_position_levels=recipient_levels,
                sla_minutes=480,
                is_terminal=False,
                allow_return=True,
            )
            for step in (pending, approved):
                step.sla_confirmed_by = head
                step.sla_confirmed_at = now
                step.save(update_fields=[
                    "sla_minutes", "sla_confirmed_by", "sla_confirmed_at",
                ])
            WorkflowTransition.objects.create(
                definition=definition,
                source_step=pending,
                target_step=approved,
                action_code="approve",
                title="ارجاع/تأیید",
                allowed_roles=[role],
                recipient_roles=[] if route_spec else [role],
                recipient_position_levels=recipient_levels,
                position_route_scope=(
                    route_spec[0]
                    if route_spec
                    else WorkflowTransition.PositionRouteScope.RELATED_UNITS
                ),
                requires_note=True,
            )
            WorkflowTransition.objects.create(
                definition=definition,
                source_step=approved,
                target_step=None,
                action_code="close",
                title="بستن پرونده",
                allowed_roles=[] if route_spec else [role],
                allowed_position_levels=recipient_levels,
                recipient_roles=[],
                closes_case=True,
                requires_note=True,
            )
            definition.approved_by = head
            definition.is_active = True
            definition.save()
        workflow_index += 1

    # Build 50 distinct vehicle policy files and vehicle details; the other
    # asset types are already represented by the base fixture archetypes.
    vehicle_assets = []
    for index, company in enumerate(companies, start=1):
        contract = contracts_by_company_line[(company.pk, InsuranceLine.THIRD_PARTY)]
        asset = ensure(
            InsuredAsset,
            {"asset_code": f"DEMO-PRES-VEH-{index:04d}"},
            {
                "name": f"خودروی سازمانی نمایشی {index:03d}",
                "asset_type": InsuredAsset.Type.VEHICLE,
                "company": company,
                "person": None,
                "identifier": f"DEMO-PLATE-REF-{index:04d}",
                "location": f"پارکینگ شرکت {index:02d}",
                "insured_value": 850000000 + index * 1250000,
                "insurer": contract.insurer,
                "contract": contract,
                "policy_number": f"DEMO-PRES-POL-{index:04d}",
                "policy_start": today - timedelta(days=30),
                "policy_end": today + timedelta(days=335),
                "is_active": True,
                "notes": "دارایی ساختگی برای نمایش تفکیک خودرو، شرکت، بیمه‌گر و بیمه‌نامه.",
                "created_by": motor_specialist,
            },
            verify_fields=("name", "asset_type", "company", "contract", "policy_number"),
        )
        vehicle_assets.append(asset)
        ensure(
            Vehicle,
            {"asset": asset},
            {
                "plate_number": f"ایران 11-{index:02d}-{100 + index} الف",
                "vin": f"DEMO-VIN-{index:08d}",
                "engine_number": f"DEMO-ENG-{index:08d}",
                "make": "سازنده نمایشی",
                "model_name": ("سواری", "وانت", "کامیون", "مینی‌بوس", "خدماتی")[index % 5],
                "model_year": 1400 + index % 6,
            },
            verify_fields=("plate_number", "vin", "model_name"),
        )

    # Full asset policy lifecycle and valuation method/status coverage.
    valuation_methods = list(AssetValuation.Method.values)
    valuation_statuses = list(AssetValuation.Status.values)
    policy_statuses = list(AssetPolicyPeriod.Status.values)
    endorsement_statuses = list(AssetPolicyEndorsement.Status.values)
    asset_policy_periods = []
    for index, asset in enumerate(vehicle_assets, start=1):
        company = asset.company
        contract = contracts_by_company_line[(company.pk, InsuranceLine.THIRD_PARTY)]
        valuation_status = valuation_statuses[(index - 1) % len(valuation_statuses)]
        ensure(
            AssetValuation,
            {"asset": asset, "source_reference": f"DEMO-PRES-VALUATION-{index:04d}"},
            {
                "valuation_date": today - timedelta(days=index),
                "market_value": Decimal("950000000") + Decimal(index * 2500000),
                "insured_value": Decimal("850000000") + Decimal(index * 2000000),
                "method": valuation_methods[(index - 1) % len(valuation_methods)],
                "status": valuation_status,
                "note": f"ارزیابی نمایشی دارایی {asset.asset_code}.",
                "created_by": motor_specialist,
                "approved_by": admin if valuation_status == AssetValuation.Status.APPROVED else None,
            },
            verify_fields=("method", "status", "market_value", "insured_value"),
        )

        policy_status = policy_statuses[(index - 1) % len(policy_statuses)]
        # Policy coverage must always remain inside the selected contract's
        # validity window, including historical/expired presentation states.
        # Keep model validation authoritative; derive fixture dates from the
        # persisted contract instead of weakening AssetPolicyPeriod.clean().
        if policy_status in {
            AssetPolicyPeriod.Status.EXPIRED,
            AssetPolicyPeriod.Status.TERMINATED,
            AssetPolicyPeriod.Status.SUPERSEDED,
        }:
            policy_start = contract.start_date
            policy_end = min(today - timedelta(days=30), contract.end_date)
        elif policy_status == AssetPolicyPeriod.Status.APPROVED:
            policy_start = max(today + timedelta(days=30), contract.start_date)
            policy_end = min(today + timedelta(days=395), contract.end_date)
        else:
            policy_start = max(today - timedelta(days=30), contract.start_date)
            policy_end = min(today + timedelta(days=335), contract.end_date)

        if policy_end < policy_start:
            raise CommandError(
                "Invalid synthetic asset policy dates: "
                f"contract={contract.code}, status={policy_status}, "
                f"contract_window={contract.start_date}..{contract.end_date}, "
                f"policy_window={policy_start}..{policy_end}. "
                "The fixture must be corrected; model validation remains enabled."
            )
        period = ensure(
            AssetPolicyPeriod,
            {"policy_number": f"DEMO-PRES-ASSET-POL-{index:04d}"},
            {
                "asset": asset,
                "insurer": contract.insurer,
                "contract": contract,
                "policy_start": policy_start,
                "policy_end": policy_end,
                "status": policy_status,
                "source_reference": f"DEMO-PRES-ASSET-PERIOD-{index:04d}",
                "note": f"دوره بیمه‌نامه نمایشی با وضعیت {policy_status}.",
                "created_by": motor_specialist,
                "approved_by": (
                    admin if policy_status in {
                        AssetPolicyPeriod.Status.APPROVED,
                        AssetPolicyPeriod.Status.ACTIVE,
                        AssetPolicyPeriod.Status.EXPIRED,
                        AssetPolicyPeriod.Status.TERMINATED,
                        AssetPolicyPeriod.Status.SUPERSEDED,
                    } else None
                ),
            },
            verify_fields=("asset", "contract", "status", "policy_start", "policy_end"),
        )
        asset_policy_periods.append(period)

        endorsement_status = endorsement_statuses[(index - 1) % len(endorsement_statuses)]
        ensure(
            AssetPolicyEndorsement,
            {"policy_period": period, "endorsement_number": f"DEMO-PRES-END-{index:04d}"},
            {
                "effective_date": today + timedelta(days=15),
                "description": f"الحاقیه نمایشی {index:04d} برای تغییر مشخصات یا حدود پوشش.",
                "document": ContentFile(
                    b"%PDF-1.4\\nSynthetic asset endorsement presentation sample\\n%%EOF",
                    name=f"demo-asset-endorsement-{index:04d}.pdf",
                ),
                "status": endorsement_status,
                "created_by": motor_specialist,
                "approved_by": admin if endorsement_status == AssetPolicyEndorsement.Status.APPROVED else None,
            },
            verify_fields=("policy_period", "endorsement_number", "status"),
        )

    # A minimum of 50 calendars and 50 serial-date counters make SLA and
    # correspondence numbering demonstrations visible across time windows.
    calendar_defaults = {
        "title": "تقویم کاری نمونه مجموعه",
        "timezone_name": "Asia/Tehran",
        "working_weekdays": [5, 6, 0, 1, 2, 3],
        "start_time": datetime.strptime("08:00", "%H:%M").time(),
        "end_time": datetime.strptime("16:00", "%H:%M").time(),
        "is_active": True,
    }
    base_calendar, calendar_created = BusinessCalendar.objects.get_or_create(
        code="demo-iran-calendar",
        defaults=calendar_defaults,
    )
    if not calendar_created:
        calendar_mismatches = [
            field for field, expected in calendar_defaults.items()
            if getattr(base_calendar, field) != expected
        ]
        if calendar_mismatches:
            raise CommandError(
                "Demo calendar collision: existing demo-iran-calendar differs for "
                + ", ".join(calendar_mismatches)
                + "; the existing calendar was not changed."
            )
    while BusinessCalendar.objects.count() < MINIMUM_PER_MODEL:
        index = BusinessCalendar.objects.count() + 1
        ensure(
            BusinessCalendar,
            {"code": f"demo-iran-calendar-{index:03d}"},
            {
                "title": f"تقویم کاری نمایشی {index:03d}",
                "timezone_name": "Asia/Tehran",
                "working_weekdays": [5, 6, 0, 1, 2, 3],
                "start_time": datetime.strptime("08:00", "%H:%M").time(),
                "end_time": datetime.strptime("16:00", "%H:%M").time(),
                "is_active": True,
            },
            verify_fields=(),
        )

    # Create 50 incoming/outgoing/internal correspondence records using the
    # real central serial-number service (one counter for every direction).
    from correspondence.services import next_internal_number
    corr_rows = list(Correspondence.objects.filter(external_reference__startswith="DEMO-PRES-CORR").order_by("pk"))
    channels = list(Correspondence.Channel.values)
    directions = list(Correspondence.Direction.values)
    followups = list(Correspondence.FollowUp.values)
    while Correspondence.objects.count() < MINIMUM_PER_MODEL:
        index = Correspondence.objects.count() + 1
        company = companies[(index - 1) % len(companies)]
        contract = health_contracts[company.pk]
        occurred_at = timezone.make_aware(datetime.combine(today - timedelta(days=index), datetime.min.time()))
        number = next_internal_number(occurred_at)
        direction = directions[(index - 1) % len(directions)]
        channel = channels[(index - 1) % len(channels)]
        follow_up = followups[(index - 1) % len(followups)]
        item = ensure(
            Correspondence,
            {"internal_number": number},
            {
                "subject": f"مکاتبه نمایشی {index:04d}",
                "channel": channel,
                "direction": direction,
                "company": company,
                "insurer": contract.insurer,
                "contract": contract,
                "external_reference": f"DEMO-PRES-CORR-{index:04d}",
                "summary": "مکاتبه ساختگی برای نمایش ثبت ورودی، خروجی، داخلی و پیگیری.",
                "occurred_at": occurred_at,
                "follow_up_due": today + timedelta(days=index % 20),
                "follow_up_status": follow_up,
                "assigned_to": health_specialist,
                "is_confidential": index % 7 == 0,
                "created_by": head,
            },
            verify_fields=("external_reference", "direction", "channel", "company", "insurer", "contract"),
        )
        corr_rows.append(item)
        ensure(
            CorrespondenceEvent,
            {"correspondence": item, "event_type": CorrespondenceEvent.EventType.CREATED, "summary": f"ثبت مکاتبه نمایشی {index:04d}"},
            {"actor": head, "metadata": {"fixture": "DEMO-PRESENTATION", "number": item.internal_number}},
        )
        follow_event = list(CorrespondenceEvent.EventType.values)[index % len(CorrespondenceEvent.EventType.values)]
        ensure(
            CorrespondenceEvent,
            {"correspondence": item, "event_type": follow_event, "summary": f"پیگیری مکاتبه نمایشی {index:04d}"},
            {"actor": health_specialist, "metadata": {"fixture": "DEMO-PRESENTATION", "step": index}},
        )

    # The same correspondence list is linked to independent claims for a
    # realistic traceable document/claim/letter timeline.
    claim_type = ContentType.objects.get_for_model(Claim, for_concrete_model=False)
    claims_for_link = list(Claim.objects.order_by("pk"))
    for index, correspondence in enumerate(Correspondence.objects.order_by("pk")[:MINIMUM_PER_MODEL], start=1):
        claim = claims_for_link[(index - 1) % len(claims_for_link)]
        ensure(
            CorrespondenceLink,
            {"correspondence": correspondence, "content_type": claim_type, "object_id": str(claim.pk)},
            {"created_by": head},
            verify_fields=("created_by",),
        )

    # Additional workflow requests above normally provide at least 50 cases.
    # If a domain configuration has no workflow for a kind, do not fabricate a
    # case; fail with a clear contract error rather than write an invalid record.
    if WorkflowCase.objects.count() < MINIMUM_PER_MODEL:
        raise CommandError(
            f"Only {WorkflowCase.objects.count()} workflow cases were created; "
            f"the presentation gate requires {MINIMUM_PER_MODEL}. Check active request workflows."
        )

    # Exercise the production final-lock service so LOCKED is a real workflow
    # state, not just a manually fabricated status value.
    lockable_case = WorkflowCase.objects.filter(
        status__in=(WorkflowCase.Status.OPEN, WorkflowCase.Status.WAITING),
        is_locked=False,
        current_assignee__isnull=False,
    ).order_by("pk").first()
    if lockable_case is not None:
        set_final_lock(
            case_id=lockable_case.pk,
            actor=admin,
            reason="قفل نهایی سناریوی نمایشی پس از ثبت و ممیزی کامل پرونده.",
        )

    # Create a full set of import batches with representative statuses and
    # synthetic XLSX files. The files are not processed automatically.
    while ImportBatch.objects.count() < MINIMUM_PER_MODEL:
        index = ImportBatch.objects.count() + 1
        status = list(ImportBatch.Status.values)[(index - 1) % len(ImportBatch.Status.values)]
        category = ("claims", "people_roster", "contracts")[(index - 1) % 3]
        actor = company_representatives[companies[(index - 1) % len(companies)].pk] if category == "people_roster" else insurer_representatives[insurers[(index - 1) % len(insurers)].pk] if category == "claims" else health_specialist
        batch = ensure(
            ImportBatch,
            {"batch_number": f"DEMO-PRES-IMPORT-{index:04d}"},
            {
                "source_type": category,
                "file": _sample_xlsx(f"demo-presentation-{category}-{index:04d}.xlsx", category, index),
                "uploaded_by": actor,
                "status": status,
                "total_rows": 50,
                "valid_rows": 45,
                "invalid_rows": 5,
                "result_report": "گزارش نمایشی اعتبارسنجی؛ هیچ داده‌ای به صورت خودکار اعمال نشده است.",
                "preview_data": [{"row": 2, "status": "valid"}, {"row": 3, "status": "invalid", "error": "نمونه خطا"}],
                "column_mapping": {"national_id": "A", "service_type": "C", "amount": "D"},
                "reviewed_by": head if status == ImportBatch.Status.PROCESSED else None,
                "reviewed_at": now if status == ImportBatch.Status.PROCESSED else None,
                "review_note": "تأیید نمونه" if status == ImportBatch.Status.PROCESSED else "",
            },
            verify_fields=("source_type", "uploaded_by", "status", "total_rows", "valid_rows", "invalid_rows"),
        )

    # Create 50 task work items and append-only timelines.
    priorities = list(InternalTask.Priority.values)
    task_statuses = list(InternalTask.Status.values)
    task_rows = list(InternalTask.objects.order_by("pk"))
    while InternalTask.objects.count() < MINIMUM_PER_MODEL:
        index = InternalTask.objects.count() + 1
        actor = health_lead if index % 2 else health_specialist
        task, task_created = ensure(
            InternalTask,
            {"title": f"وظیفه ارائه {index:04d}"},
            {
                "description": f"وظیفه نمایشی {index:04d} برای آزمون مهلت، اولویت، مسئول و وضعیت.",
                "created_by": actor,
                "priority": priorities[(index - 1) % len(priorities)],
                "status": task_statuses[(index - 1) % len(task_statuses)],
                "due_at": now + timedelta(days=(index % 15) - 7),
                "related_request": ServiceRequest.objects.order_by("pk")[(index - 1) % ServiceRequest.objects.count()],
            },
            verify_fields=(),
            return_created=True,
        )
        assignee = (health_lead, health_specialist, fire_specialist, motor_specialist)[index % 4]
        existing_assignees = set(task.assignees.values_list("pk", flat=True))
        if task_created:
            task.assignees.add(assignee)
        elif assignee.pk not in existing_assignees:
            raise CommandError(
                f"Seed collision in InternalTask ({task.title}): "
                "the expected assignee is missing; the existing task was not changed."
            )
        ensure(
            TaskEvent,
            {"task": task, "event_type": TaskEvent.EventType.CREATED, "note": f"ایجاد وظیفه نمایشی {index:04d}"},
            {"actor": actor, "from_value": "", "to_value": task.status, "occurred_at": now - timedelta(minutes=index)},
        )
        event_type = list(TaskEvent.EventType.values)[index % len(TaskEvent.EventType.values)]
        ensure(
            TaskEvent,
            {"task": task, "event_type": event_type, "note": f"اقدام روی وظیفه نمایشی {index:04d}"},
            {"actor": assignee, "from_value": "", "to_value": task.status, "occurred_at": now - timedelta(minutes=index - 1)},
        )

    # Fifty immutable delegation records and their audit events, scoped to
    # actual company representatives. Existing manager/admin permissions are
    # used only as grantors; no fictitious staff identity is introduced.
    delegatable_lines = ("health", "liability", "fire", "third_party", "body")
    specialist_by_delegation_line = {
        "health": health_specialist,
        "liability": fire_specialist,
        "fire": fire_specialist,
        "third_party": motor_specialist,
        "body": motor_specialist,
    }
    delegation_roles = (
        RoleAssignment.Role.SUBSIDIARY_REP,
        RoleAssignment.Role.INSURANCE_SPECIALIST,
        RoleAssignment.Role.INSURER_REP,
    )
    delegation_statuses = list(WorkDelegation.Status.values)
    delegation_workflows = ("medical_assistance", "claim_review", "claim_review")
    active_specialist_delegations = set(
        WorkDelegation.objects.filter(
            status=WorkDelegation.Status.ACTIVE,
            delegate_role=RoleAssignment.Role.INSURANCE_SPECIALIST,
        ).values_list("workflow_code", "line_code")
    )
    # A specialist may receive only one presentation grant per workflow/line.
    # Repeated cycles must use another valid scoped recipient instead of
    # attempting to rewrite an immutable delegation with a different reason.
    existing_specialist_grants = set(
        WorkDelegation.objects.filter(
            workflow_code="claim_review",
            item_type="",
            delegate_role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            granted_by=admin,
            company__isnull=True,
            insurer__isnull=True,
        ).values_list("delegate_to_id", "line_code")
    )
    while WorkDelegation.objects.count() < MINIMUM_PER_MODEL:
        index = WorkDelegation.objects.count() + 1
        role = delegation_roles[(index - 1) % len(delegation_roles)]
        status = delegation_statuses[(index - 1) % len(delegation_statuses)]
        company = companies[(index - 1) % len(companies)]
        insurer_row = insurers[(index - 1) % len(insurers)]
        if role == RoleAssignment.Role.INSURANCE_SPECIALIST:
            candidate_line = delegatable_lines[(index // 3) % len(delegatable_lines)]
            candidate_delegate = specialist_by_delegation_line[candidate_line]
            specialist_key = (candidate_delegate.pk, candidate_line)
            if specialist_key in existing_specialist_grants:
                # The remaining rows are represented by distinct company
                # representatives; their company scope makes each grant unique.
                role = RoleAssignment.Role.SUBSIDIARY_REP
            else:
                existing_specialist_grants.add(specialist_key)
        if role == RoleAssignment.Role.SUBSIDIARY_REP:
            delegate = company_representatives[company.pk]
            workflow_code = delegation_workflows[0]
            item_type = "medical_assistance"
            scope_company, scope_insurer = company, None
            line_code = "health"
        elif role == RoleAssignment.Role.INSURANCE_SPECIALIST:
            line_code = delegatable_lines[(index // 3) % len(delegatable_lines)]
            delegate = specialist_by_delegation_line[line_code]
            workflow_code = delegation_workflows[1]
            item_type = ""
            scope_company, scope_insurer = None, None
            # The base fixture already has one active health delegation. Keep
            # additional specialist grants non-active unless the line is distinct.
            delegation_key = (workflow_code, line_code)
            if status == WorkDelegation.Status.ACTIVE and delegation_key in active_specialist_delegations:
                status = WorkDelegation.Status.SUSPENDED
            if status == WorkDelegation.Status.ACTIVE:
                active_specialist_delegations.add(delegation_key)
        else:
            delegate = insurer_representatives[insurer_row.pk]
            workflow_code = delegation_workflows[2]
            item_type = ""
            scope_company, scope_insurer = None, insurer_row
            # Insurer representatives receive a delegation example, but are
            # not granted an unsupported initial claim-review role.
            if status == WorkDelegation.Status.ACTIVE:
                status = WorkDelegation.Status.REVOKED

        valid_until = today - timedelta(days=1) if status == WorkDelegation.Status.EXPIRED else today + timedelta(days=30)
        revoked = status == WorkDelegation.Status.REVOKED
        suspended = status == WorkDelegation.Status.SUSPENDED
        delegation, _ = record(
            WorkDelegation,
            {
                "workflow_code": workflow_code,
                "item_type": item_type,
                "delegate_role": role,
                "delegate_to": delegate,
                "granted_by": admin,
                "company": scope_company,
                "insurer": scope_insurer,
                "line_code": line_code if role != RoleAssignment.Role.INSURER_REP else "",
            },
            {
                "reason": f"تفویض نمایشی شماره {index:04d}؛ نقش، محدوده و بازه اعتبار قابل ممیزی.",
                "status": status,
                "valid_from": today - timedelta(days=5),
                "valid_until": valid_until,
                "revoked_at": now if revoked else None,
                "revoked_by": head if revoked else None,
                "revocation_reason": (
                    "لغو رسمی نمونه" if revoked else
                    "تعلیق موقت نمونه" if suspended else
                    "پایان مهلت تفویض نمونه" if status == WorkDelegation.Status.EXPIRED else ""
                ),
            },
            verify_fields=("reason", "delegate_to", "delegate_role", "company", "insurer", "line_code"),
        )
        ensure(
            DelegationEvent,
            {"delegation": delegation, "event_type": DelegationEvent.EventType.CREATED, "summary": f"ایجاد تفویض نمایشی {index:04d}"},
            {"actor": admin, "metadata": {"fixture": "DEMO-PRESENTATION", "company_id": company.pk}},
        )
        state_event = {
            WorkDelegation.Status.ACTIVE: None,
            WorkDelegation.Status.SUSPENDED: DelegationEvent.EventType.SUSPENDED,
            WorkDelegation.Status.REVOKED: DelegationEvent.EventType.REVOKED,
            WorkDelegation.Status.EXPIRED: DelegationEvent.EventType.EXPIRED,
        }[status]
        if state_event:
            ensure(
                DelegationEvent,
                {"delegation": delegation, "event_type": state_event, "summary": f"تغییر وضعیت تفویض نمایشی {index:04d}"},
                {"actor": admin, "metadata": {"fixture": "DEMO-PRESENTATION", "status": status}},
            )

    # Expand the append-only records and lookup tables that are naturally
    # high-volume. The model's own save validation remains enabled.
    generic_labels = (
        "accounts.usernotification",
        "announcements.announcement",
        "auditlog.auditevent",
        "claims.claim",
        "correspondence.correspondenceevent",
        "delegations.delegationevent",
        "documents.documentaccessevent",
        "tasks.taskevent",
        "workflow.workflowevent",
        "workflow.businesscalendar",
        "workflow.calendarholiday",
    )
    for label in generic_labels:
        model = apps.get_model(label)
        sources = None
        if label == "claims.claimpayment":
            sources = list(model._base_manager.filter(entry_type=ClaimPayment.EntryType.PAYMENT).order_by("pk"))
        if label == "workflow.workflowevent":
            sources = list(model._base_manager.order_by("pk"))
        _clone_until_minimum(
            model,
            target=MINIMUM_PER_MODEL,
            created_counts=created_counts,
            preferred_sources=sources,
        )

    # Ensure 50 documents (and therefore 50+ versions) using the secure
    # document service so checksums and initial version rows are generated.
    from documents.services import create_document, record_document_access
    from documents.models import DocumentRecord, DocumentVersion, DocumentLink

    while DocumentRecord.objects.count() < MINIMUM_PER_MODEL:
        index = DocumentRecord.objects.count() + 1
        company = companies[(index - 1) % len(companies)]
        person = persons_by_company[company.pk]
        security = list(DocumentRecord.SecurityLevel.values)[(index - 1) % len(DocumentRecord.SecurityLevel.values)]
        medical = security == DocumentRecord.SecurityLevel.VERY_CONFIDENTIAL
        doc = create_document(
            title=f"پرونده سند نمایشی {index:04d}",
            category=("قرارداد", "پرسنلی", "مکاتبه", "خسارت", "دارایی")[index % 5],
            upload=ContentFile(b"%PDF-1.4\nSynthetic office_kmc presentation document\n%%EOF", name=f"demo-presentation-doc-{index:04d}.pdf"),
            uploaded_by=health_specialist,
            company=company,
            person=person,
            security_level=security,
            is_medical=medical,
            change_reason="نسخه اولیه سند نمایشی",
        )
        if index % 5 == 0:
            from documents.services import add_document_version
            add_document_version(
                document_id=doc.pk,
                upload=ContentFile(b"%PDF-1.4\nSynthetic revised presentation document\n%%EOF", name=f"demo-presentation-doc-{index:04d}-v2.pdf"),
                uploaded_by=head,
                change_reason="نسخه دوم برای نمایش تاریخچه تغییرات",
            )

    document_rows = list(DocumentRecord.objects.order_by("pk"))
    claim_rows = list(Claim.objects.order_by("pk"))
    document_type = ContentType.objects.get_for_model(DocumentRecord, for_concrete_model=False)
    claim_type = ContentType.objects.get_for_model(Claim, for_concrete_model=False)
    person_type = ContentType.objects.get_for_model(Person, for_concrete_model=False)
    for index, document in enumerate(document_rows[:MINIMUM_PER_MODEL], start=1):
        target = claim_rows[(index - 1) % len(claim_rows)]
        ensure(
            DocumentLink,
            {"document": document, "content_type": claim_type, "object_id": str(target.pk)},
            {"created_by": health_specialist},
            verify_fields=("created_by",),
        )
        version = document.current_version
        if version:
            action = list(DocumentAccessEvent.Action.values)[(index - 1) % len(DocumentAccessEvent.Action.values)]
            if not DocumentAccessEvent.objects.filter(document=document, actor=head, action=action).exists():
                record_document_access(document=document, version=version, actor=head, action=action)

    # Coverage expansion for the remaining smaller model tables.
    for label in (
        "organizations.personchangerequest",
        "insurance.contractrevision",
    ):
        model = apps.get_model(label)
        if _count(model) >= MINIMUM_PER_MODEL:
            continue
        _clone_until_minimum(model, target=MINIMUM_PER_MODEL, created_counts=created_counts)

    # Ensure calendars have enough dated exceptions, since holidays are unique
    # by calendar/date and should not be cloned with the same date.
    while CalendarHoliday.objects.count() < MINIMUM_PER_MODEL:
        index = CalendarHoliday.objects.count() + 1
        ensure(
            CalendarHoliday,
            {"calendar": base_calendar, "date": today + timedelta(days=60 + index)},
            {
                "title": f"تعطیلی/استثنای نمایشی {index:04d}",
                "is_working_override": index % 5 == 0,
            },
            verify_fields=(),
        )

    # Ensure audit rows are diverse and explicitly synthetic.
    while AuditEvent.objects.count() < MINIMUM_PER_MODEL:
        index = AuditEvent.objects.count() + 1
        ensure(
            AuditEvent,
            {
                "action": f"presentation_demo_event_{index:04d}",
                "object_type": "PresentationScenario",
                "object_id": str(index),
                "summary": f"رویداد ممیزی نمایشی {index:04d}",
            },
            {
                "actor": head,
                "before_data": {"fixture": True},
                "after_data": {"fixture": "DEMO-PRESENTATION", "scenario": index},
                "metadata": {"synthetic": True, "environment": "presentation"},
            },
        )

    # Complete the append-only event vocabularies with explicit, namespaced
    # presentation-history snapshots. These are historical timeline entries,
    # not mutations of the underlying delegation or workflow state.
    delegation_sample = WorkDelegation.objects.order_by("pk").first()
    if delegation_sample is None:
        raise CommandError("A valid delegation is required for delegation-event coverage.")
    existing_delegation_event_types = set(
        DelegationEvent.objects.values_list("event_type", flat=True).distinct()
    )
    for event_type in DelegationEvent.EventType.values:
        if event_type in existing_delegation_event_types:
            continue
        summary = f"رویداد تاریخی نمایشی برای پوشش نوع {event_type}"
        ensure(
            DelegationEvent,
            {
                "delegation": delegation_sample,
                "event_type": event_type,
                "summary": summary,
            },
            {
                "actor": admin,
                "metadata": {
                    "fixture": "DEMO-PRESENTATION",
                    "kind": "choice-coverage-history",
                    "historical_event_type": event_type,
                },
            },
            verify_fields=(),
        )

    existing_workflow_event_types = set(
        WorkflowEvent.objects.values_list("event_type", flat=True).distinct()
    )
    for event_type in WorkflowEvent.EventType.values:
        if event_type in existing_workflow_event_types:
            continue
        event_time = now - timedelta(minutes=10 + len(existing_workflow_event_types))
        ensure(
            WorkflowEvent,
            {
                "workflow_case": completed_case,
                "event_type": event_type,
                "action_code": f"presentation_choice_{event_type}",
            },
            {
                "actor": admin,
                "from_step": completed_definition.steps.filter(is_initial=True).first(),
                "to_step": completed_case.current_step,
                "from_assignee": admin,
                "to_assignee": admin,
                "note": f"ثبت تاریخی نمایشی برای پوشش نوع رویداد {event_type}.",
                "opened_at": event_time if event_type == WorkflowEvent.EventType.OPENED else None,
                "acknowledged_at": event_time if event_type == WorkflowEvent.EventType.ACKNOWLEDGED else None,
                "acted_at": event_time if event_type in {
                    WorkflowEvent.EventType.ACTION,
                    WorkflowEvent.EventType.RETURNED,
                    WorkflowEvent.EventType.UNLOCKED,
                } else None,
                "sent_at": event_time,
                "metadata": {
                    "fixture": "DEMO-PRESENTATION",
                    "kind": "choice-coverage-history",
                    "historical_event_type": event_type,
                    "not_a_current_case_state": True,
                },
            },
            verify_fields=(),
        )

    # Final, exhaustive gate: every concrete model named in the manifest must
    # have at least 50 linked examples. No green summary is printed otherwise.
    from core.management.commands.demo_seed_support import EXPECTED_MODEL_LABELS

    coverage = {}
    choice_coverage = {}
    missing_choices = {}
    for label in EXPECTED_MODEL_LABELS:
        model = apps.get_model(label)
        coverage[label] = _count(model)
        for field in model._meta.concrete_fields:
            if not field.choices:
                continue
            expected = {
                str(value)
                for value, _display in field.flatchoices
                if value not in (None, "")
            }
            if label == "accounts.appointmentproposal" and field.name == "role":
                # Appointment proposals intentionally support only these three
                # grantable operational roles; insured/internal roles are
                # assigned through their separate controlled appointment paths.
                expected = {
                    RoleAssignment.Role.SYSTEM_ADMIN,
                    RoleAssignment.Role.SUBSIDIARY_REP,
                    RoleAssignment.Role.INSURER_REP,
                }
            if not expected:
                continue
            observed = {
                str(value)
                for value in model._base_manager.values_list(field.attname, flat=True).distinct()
                if value is not None and value != ""
            }
            absent = sorted(expected - observed)
            key = f"{label}.{field.name}"
            choice_coverage[key] = {
                "expected_count": len(expected),
                "covered_count": len(expected & observed),
                "missing": absent,
            }
            if absent:
                missing_choices[key] = absent

    missing = {label: count for label, count in coverage.items() if count < MINIMUM_PER_MODEL}
    if missing:
        detail = ", ".join(f"{label}={count}" for label, count in sorted(missing.items()))
        raise CommandError(
            f"Presentation data is incomplete. Each of the {len(EXPECTED_MODEL_LABELS)} models requires "
            f"at least {MINIMUM_PER_MODEL} records. Below target: {detail}"
        )
    if missing_choices:
        detail = "; ".join(
            f"{field}: {', '.join(values)}"
            for field, values in sorted(missing_choices.items())
        )
        raise CommandError(
            "Presentation data does not cover every declared Choice value. Missing examples: " + detail
        )

    return {
        "model_coverage": len(coverage),
        "minimum_per_model": MINIMUM_PER_MODEL,
        "model_counts": coverage,
        "choice_coverage": choice_coverage,
        "choice_fields_checked": len(choice_coverage),
        "total_model_rows": sum(coverage.values()),
        "companies": Company.objects.count(),
        "insurers": Insurer.objects.count(),
        "company_representatives": len(company_representatives),
        "insurer_representatives": len(insurer_representatives),
        "service_requests": ServiceRequest.objects.count(),
        "workflow_cases": WorkflowCase.objects.count(),
        "claims": Claim.objects.count(),
        "assets": InsuredAsset.objects.count(),
        "documents": DocumentRecord.objects.count(),
        "correspondence": Correspondence.objects.count(),
        "delegations": WorkDelegation.objects.count(),
    }
