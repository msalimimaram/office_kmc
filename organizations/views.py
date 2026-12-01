from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.core.paginator import Paginator
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.access import company_ids_for, has_global_access, has_role, line_codes_for
from accounts.models import RoleAssignment
from core.permissions import scoped_claims_for, scoped_requests_for
from auditlog.services import record_event
from workflow.models import WorkflowCase, WorkflowDefinition
from workflow.services import (
    _case_actor_authorized,
    _scope_for_object,
    is_delegated_assignee,
    resolve_initial_assignee,
    start_workflow,
)
from organizations.models import Company, CompanyLeadershipTitle, Person, PersonEmployment, PersonChangeRequest
from .forms import CompanyLeadershipTitleForm, PersonChangeRequestForm, current_company_id_for_person


@login_required
def people_list(request):
    user = request.user

    if has_global_access(user):
        people = Person.objects.all()
    else:
        # A user may hold several simultaneous assignments. Build the union of
        # each valid scope instead of letting the first matching role shadow the
        # rest. Specialists must never receive the unrestricted people register.
        visible_people = Q(pk__in=[])
        has_people_scope = False

        if has_role(user, RoleAssignment.Role.SUBSIDIARY_REP):
            company_ids = company_ids_for(user, role=RoleAssignment.Role.SUBSIDIARY_REP)
            if company_ids:
                today = timezone.localdate()
                active_employee_ids = PersonEmployment.objects.filter(
                    company_id__in=company_ids,
                    status=PersonEmployment.Status.ACTIVE,
                ).filter(
                    Q(valid_from__isnull=True) | Q(valid_from__lte=today)
                ).filter(
                    Q(valid_until__isnull=True) | Q(valid_until__gte=today)
                ).values_list("person_id", flat=True)
                any_employment_ids = PersonEmployment.objects.values_list(
                    "person_id", flat=True
                )
                # A company representative's people register is a current
                # employment directory, not a historical-person archive.
                # Dependents inherit the active employee's company scope.
                legacy_person_ids = Person.objects.filter(
                    company_id__in=company_ids
                ).exclude(
                    pk__in=any_employment_ids
                ).exclude(
                    employee_id__in=any_employment_ids
                ).values_list("pk", flat=True)
                visible_people |= (
                    Q(pk__in=active_employee_ids)
                    | Q(employee_id__in=active_employee_ids)
                    | Q(pk__in=legacy_person_ids)
                )
                has_people_scope = True

        if has_role(user, RoleAssignment.Role.INSURANCE_SPECIALIST):
            claims = scoped_claims_for(user)
            assigned_requests = scoped_requests_for(user).exclude(person__isnull=True)
            visible_people |= (
                Q(pk__in=claims.values("person_id"))
                | Q(pk__in=claims.exclude(primary_insured__isnull=True).values("primary_insured_id"))
                | Q(pk__in=assigned_requests.values("person_id"))
            )
            has_people_scope = True

        if has_role(user, RoleAssignment.Role.INSURED_PERSON):
            visible_people |= Q(user_id=user.pk) | Q(employee__user_id=user.pk)
            if user.national_id:
                visible_people |= Q(national_id=user.national_id) | Q(employee__national_id=user.national_id)
            has_people_scope = True

        if not has_people_scope:
            raise PermissionDenied
        people = Person.objects.filter(visible_people)

    if has_global_access(user):
        title_queryset = CompanyLeadershipTitle.objects.select_related("company")
    else:
        # Company representatives may see titles declared by their own
        # company only. Insured users can see titles on their own profile;
        # insurer representatives and specialists see titles only for
        # companies represented in their scoped claims/requests.
        title_company_ids = set()
        if has_role(user, RoleAssignment.Role.SUBSIDIARY_REP):
            title_company_ids.update(
                company_ids_for(user, role=RoleAssignment.Role.SUBSIDIARY_REP)
            )
        if has_role(
            user,
            RoleAssignment.Role.INSURANCE_SPECIALIST,
            RoleAssignment.Role.INSURER_REP,
        ):
            title_company_ids.update(
                scoped_claims_for(user)
                .exclude(company_snapshot_id__isnull=True)
                .values_list("company_snapshot_id", flat=True)
            )
            title_company_ids.update(
                scoped_requests_for(user)
                .exclude(company_id__isnull=True)
                .values_list("company_id", flat=True)
            )
        title_scope = Q(company_id__in=title_company_ids)
        if has_role(user, RoleAssignment.Role.INSURED_PERSON):
            title_scope |= (
                Q(person__user_id=user.pk)
                | Q(person__employee__user_id=user.pk)
            )
        title_queryset = CompanyLeadershipTitle.objects.filter(
            title_scope
        ).select_related("company")

    people = people.select_related("company", "employee", "user").prefetch_related(
        Prefetch("leadership_titles", queryset=title_queryset)
    )

    query = request.GET.get("q", "").strip()[:100]
    if query and (
        has_global_access(user)
        or has_role(user, RoleAssignment.Role.SUBSIDIARY_REP, RoleAssignment.Role.INSURANCE_SPECIALIST)
    ):
        people = people.filter(
            Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(personnel_code__icontains=query)
            | Q(national_id__icontains=query)
        )
    page_obj = Paginator(
        people.distinct().order_by("last_name", "first_name", "pk"), 25
    ).get_page(request.GET.get("page"))
    return render(request, "organizations/people_list.html", {
        "people": page_obj.object_list,
        "page_obj": page_obj,
        "search_query": query,
    })


@login_required
def company_leadership_titles(request):
    user = request.user
    if not (has_global_access(user) or has_role(user, RoleAssignment.Role.SUBSIDIARY_REP)):
        raise PermissionDenied

    if has_global_access(user):
        company_ids = set(Company.objects.filter(is_active=True).values_list("pk", flat=True))
    else:
        company_ids = company_ids_for(user, role=RoleAssignment.Role.SUBSIDIARY_REP)

    titles = CompanyLeadershipTitle.objects.select_related(
        "company", "person", "declared_by"
    ).filter(company_id__in=company_ids)

    company_filter = request.GET.get("company", "").strip()
    if company_filter:
        if not company_filter.isdigit() or int(company_filter) not in company_ids:
            raise PermissionDenied
        titles = titles.filter(company_id=int(company_filter))

    if request.method == "POST":
        form = CompanyLeadershipTitleForm(request.POST, user=user)
        if form.is_valid():
            with transaction.atomic():
                item = form.save(commit=False)
                item.declared_by = user
                item.save()
                record_event(
                    actor=user,
                    action="company_leadership_title_declared",
                    obj=item,
                    summary=f"سمت {item.title} برای {item.person} در {item.company} ثبت شد.",
                    after_data={
                        "company_id": item.company_id,
                        "person_id": item.person_id,
                        "title": item.title,
                        "valid_from": item.valid_from.isoformat() if item.valid_from else None,
                        "valid_until": item.valid_until.isoformat() if item.valid_until else None,
                    },
                    request=request,
                )
            messages.success(request, "سمت مدیریتی با موفقیت ثبت شد.")
            return redirect("company_leadership_titles")
    else:
        form = CompanyLeadershipTitleForm(user=user)

    companies = Company.objects.filter(pk__in=company_ids, is_active=True).order_by("name")
    return render(request, "organizations/leadership_titles.html", {
        "titles": titles.order_by("-valid_from", "company__name", "person__last_name"),
        "companies": companies,
        "selected_company": company_filter,
        "form": form,
        "can_manage_all": has_global_access(user),
    })




def _is_authorized_current_person_change_assignee(user, case):
    """Return True only while the current workflow owner still holds its exact grant."""
    if (
        case is None
        or case.current_assignee_id != getattr(user, "pk", None)
        or not case.current_step_id
        or case.status not in {WorkflowCase.Status.OPEN, WorkflowCase.Status.WAITING}
    ):
        return False

    if case.delegation_id:
        return is_delegated_assignee(case, user)

    return _case_actor_authorized(
        case,
        user,
        case.current_step.allowed_roles,
        position_levels=case.current_step.allowed_position_levels,
        scope=_scope_for_object(case.content_object),
    )

def _person_change_scope(user):
    queryset = PersonChangeRequest.objects.select_related(
        "person", "company", "contract", "contract__insurer",
        "requested_by", "approved_by", "rejected_by",
    )
    if has_global_access(user):
        return queryset

    allowed = Q(requested_by_id=user.pk)
    if has_role(user, RoleAssignment.Role.INSURED_PERSON):
        # A company representative may submit a change on behalf of the
        # insured person; the person (or primary employee for a dependent)
        # must still be able to follow their own request.
        allowed |= (
            Q(person__user_id=user.pk)
            | Q(person__employee__user_id=user.pk)
        )
    company_ids = company_ids_for(user, role=RoleAssignment.Role.SUBSIDIARY_REP)
    if company_ids:
        representative_lines = line_codes_for(
            user, role=RoleAssignment.Role.SUBSIDIARY_REP
        )
        if "*" in representative_lines:
            allowed |= Q(company_id__in=company_ids)
        elif representative_lines:
            allowed |= Q(
                company_id__in=company_ids,
                contract__line__in=representative_lines,
            )

    content_type = ContentType.objects.get_for_model(
        PersonChangeRequest, for_concrete_model=False
    )
    assigned_cases = WorkflowCase.objects.filter(
        content_type=content_type,
        current_assignee_id=user.pk,
        status__in=[WorkflowCase.Status.OPEN, WorkflowCase.Status.WAITING],
    ).select_related("current_step", "definition", "delegation")
    assigned_ids = [
        int(case.object_id)
        for case in assigned_cases
        if str(case.object_id).isdigit()
        and _is_authorized_current_person_change_assignee(user, case)
    ]
    if assigned_ids:
        allowed |= Q(pk__in=assigned_ids)

    can_access = any(
        has_role(user, role)
        for role in (
            RoleAssignment.Role.INSURED_PERSON,
            RoleAssignment.Role.SUBSIDIARY_REP,
            RoleAssignment.Role.INSURER_REP,
            RoleAssignment.Role.INSURANCE_SPECIALIST,
        )
    )
    if not can_access:
        raise PermissionDenied
    return queryset.filter(allowed).distinct()


@login_required
def person_change_list(request):
    changes = _person_change_scope(request.user)
    page_obj = Paginator(
        changes.order_by("-created_at", "-pk"),
        25,
    ).get_page(request.GET.get("page"))
    return render(request, "organizations/person_change_list.html", {
        "changes": page_obj.object_list,
        "page_obj": page_obj,
        "can_create": has_role(request.user, RoleAssignment.Role.INSURED_PERSON),
    })


@login_required
def person_change_create(request):
    if not has_role(request.user, RoleAssignment.Role.INSURED_PERSON):
        raise PermissionDenied("ثبت درخواست اصلاح اطلاعات فقط برای بیمه‌شده اصلی مجاز است.")
    form = PersonChangeRequestForm(
        request.POST or None,
        user=request.user,
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                person = form.cleaned_data["person"]
                contract = form.cleaned_data["contract"]
                change_type = form.cleaned_data["change_type"]
                field_name = PersonChangeRequest.FIELD_MAP[change_type]
                company_id = current_company_id_for_person(person)
                if not company_id:
                    raise ValidationError("شرکت محل اشتغال فعال برای شخص انتخاب‌شده پیدا نشد.")

                if change_type == PersonChangeRequest.ChangeType.PERSONNEL_CODE:
                    today = timezone.localdate()
                    employment = PersonEmployment.objects.filter(
                        person_id=person.pk,
                        company_id=company_id,
                        status=PersonEmployment.Status.ACTIVE,
                    ).filter(
                        Q(valid_from__isnull=True) | Q(valid_from__lte=today)
                    ).filter(
                        Q(valid_until__isnull=True) | Q(valid_until__gte=today)
                    ).order_by("-valid_from", "-pk").first()
                    current = employment.personnel_code if employment else person.personnel_code
                else:
                    current = getattr(person, field_name)
                current_value = current.isoformat() if hasattr(current, "isoformat") else str(current or "")

                item = PersonChangeRequest(
                    person=person,
                    company_id=company_id,
                    contract=contract,
                    requested_by=request.user,
                    change_type=change_type,
                    current_value=current_value,
                    requested_value=form.cleaned_data["requested_value"].strip(),
                    reason=form.cleaned_data["reason"].strip(),
                )
                item.save()

                definition = WorkflowDefinition.objects.filter(
                    code="person_change",
                    is_active=True,
                ).order_by("-version").first()
                if not definition:
                    raise ValidationError(
                        "گردش‌کار فعال person_change برای بررسی اصلاح اطلاعات پیکربندی نشده است."
                    )
                assignee, delegation = resolve_initial_assignee(
                    definition=definition,
                    obj=item,
                    return_delegation=True,
                    company_id=company_id,
                    insurer_id=contract.insurer_id,
                    line_code=contract.line,
                    owner_user_id=request.user.pk,
                    exclude_user_id=(
                        None
                        if has_role(
                            request.user,
                            RoleAssignment.Role.SUBSIDIARY_REP,
                            company_id=company_id,
                        )
                        else request.user.pk
                    ),
                )
                case = start_workflow(
                    obj=item,
                    code="person_change",
                    actor=request.user,
                    assignee=assignee,
                    delegation=delegation,
                    note=item.reason,
                )

                requested_value = item.requested_value
                if item.change_type in {
                    PersonChangeRequest.ChangeType.MOBILE,
                    PersonChangeRequest.ChangeType.IBAN,
                    PersonChangeRequest.ChangeType.NATIONAL_ID,
                }:
                    requested_value = "*" * max(0, len(requested_value) - 4) + requested_value[-4:]
                record_event(
                    actor=request.user,
                    action="person_change_requested",
                    obj=item,
                    summary=f"درخواست اصلاح {item.get_change_type_display()} ثبت و برای بررسی ارجاع شد.",
                    after_data={
                        "person_id": person.pk,
                        "company_id": company_id,
                        "contract_id": contract.pk,
                        "workflow_case_id": case.pk,
                        "change_type": item.change_type,
                        "current_value": (
                            "*" * max(0, len(current_value) - 4) + current_value[-4:]
                            if item.change_type in {
                                PersonChangeRequest.ChangeType.MOBILE,
                                PersonChangeRequest.ChangeType.IBAN,
                                PersonChangeRequest.ChangeType.NATIONAL_ID,
                            }
                            else current_value
                        ),
                        "requested_value": requested_value,
                    },
                    request=request,
                )
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "درخواست اصلاح اطلاعات ثبت و برای بررسی نماینده شرکت ارجاع شد.")
            return redirect("person_change_detail", pk=item.pk)

    return render(request, "organizations/person_change_form.html", {
        "form": form,
    })


@login_required
def person_change_detail(request, pk):
    item = get_object_or_404(_person_change_scope(request.user), pk=pk)
    content_type = ContentType.objects.get_for_model(
        PersonChangeRequest, for_concrete_model=False
    )
    case = WorkflowCase.objects.filter(
        content_type=content_type,
        object_id=str(item.pk),
    ).select_related("current_step", "current_assignee").first()
    is_current_assignee = _is_authorized_current_person_change_assignee(
        request.user, case
    )
    can_open_workflow = bool(
        case and (has_global_access(request.user) or is_current_assignee)
    )
    is_person_owner = bool(
        item.person.user_id == request.user.pk
        or (
            item.person.employee_id
            and item.person.employee.user_id == request.user.pk
        )
    )
    can_view_full_values = bool(
        has_global_access(request.user)
        or item.requested_by_id == request.user.pk
        or is_person_owner
        or is_current_assignee
    )
    current_value_display = item.current_value
    requested_value_display = item.requested_value
    reason_display = item.reason if can_view_full_values else (
        "شرح درخواست فقط برای درخواست‌کننده، مسئول جاری و مدیران مجاز قابل مشاهده است."
    )
    if not can_view_full_values:
        current_text = str(item.current_value or "")
        requested_text = str(item.requested_value or "")
        if item.change_type == PersonChangeRequest.ChangeType.IBAN:
            current_value_display = f"••••{current_text[-4:]}" if current_text else "—"
            requested_value_display = f"••••{requested_text[-4:]}" if requested_text else "—"
        elif item.change_type == PersonChangeRequest.ChangeType.MOBILE:
            current_value_display = f"{current_text[:3]}••••{current_text[-2:]}" if current_text else "—"
            requested_value_display = f"{requested_text[:3]}••••{requested_text[-2:]}" if requested_text else "—"
        elif item.change_type == PersonChangeRequest.ChangeType.NATIONAL_ID:
            current_value_display = f"••••••{current_text[-4:]}" if current_text else "—"
            requested_value_display = f"••••••{requested_text[-4:]}" if requested_text else "—"
        elif item.change_type == PersonChangeRequest.ChangeType.BIRTH_DATE:
            current_value_display = "••••/••/••" if current_text else "—"
            requested_value_display = "••••/••/••" if requested_text else "—"
    return render(request, "organizations/person_change_detail.html", {
        "item": item,
        "workflow_case": case,
        "can_open_workflow": can_open_workflow,
        "can_view_full_values": can_view_full_values,
        "current_value_display": current_value_display,
        "requested_value_display": requested_value_display,
        "reason_display": reason_display,
    })


@login_required
def person_data_issue_list(request):
    if not has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("مدیریت نواقص اطلاعات فقط برای مدیر سامانه مجاز است.")
    from organizations.models import PersonDataIssue
    from organizations.forms import PersonDataIssueAssignmentForm

    issues = PersonDataIssue.objects.all().select_related(
        "person", "person__company", "person__employee",
        "assigned_to", "assigned_by",
    )
    query = request.GET.get("q", "").strip()[:100]
    if query:
        issues = issues.filter(
            Q(person__national_id__icontains=query)
            | Q(person__first_name__icontains=query)
            | Q(person__last_name__icontains=query)
            | Q(person__company__name__icontains=query)
        )
    status_filter = request.GET.get("status", "").strip()
    if status_filter in {
        PersonDataIssue.Status.OPEN,
        PersonDataIssue.Status.ASSIGNED,
        PersonDataIssue.Status.RESOLVED,
    }:
        issues = issues.filter(status=status_filter)
    else:
        issues = issues.filter(
            status__in=[PersonDataIssue.Status.OPEN, PersonDataIssue.Status.ASSIGNED]
        )
    page_obj = Paginator(issues.order_by("status", "created_at", "pk"), 40).get_page(
        request.GET.get("page")
    )
    for issue in page_obj.object_list:
        if issue.status != PersonDataIssue.Status.RESOLVED:
            issue.assignment_form = PersonDataIssueAssignmentForm(issue=issue)
    return render(request, "organizations/person_data_issue_list.html", {
        "issues": page_obj.object_list,
        "page_obj": page_obj,
        "search_query": query,
        "status_filter": status_filter,
        "open_count": PersonDataIssue.objects.filter(status=PersonDataIssue.Status.OPEN).count(),
        "assigned_count": PersonDataIssue.objects.filter(status=PersonDataIssue.Status.ASSIGNED).count(),
        "resolved_count": PersonDataIssue.objects.filter(status=PersonDataIssue.Status.RESOLVED).count(),
    })


@login_required
@require_POST
def person_data_issue_assign(request, pk):
    if not has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("ارجاع نواقص اطلاعات فقط برای مدیر سامانه مجاز است.")
    from organizations.models import PersonDataIssue
    from organizations.forms import PersonDataIssueAssignmentForm

    issue = get_object_or_404(
        PersonDataIssue.objects.select_related("person", "person__company"),
        pk=pk,
        status__in=[PersonDataIssue.Status.OPEN, PersonDataIssue.Status.ASSIGNED],
    )
    form = PersonDataIssueAssignmentForm(request.POST, issue=issue)
    if not form.is_valid():
        messages.error(request, "ارجاع انجام نشد؛ مسئول انتخاب‌شده معتبر نیست یا انتصاب فعالی ندارد.")
        return redirect("person_data_issue_list")
    try:
        with transaction.atomic():
            issue = PersonDataIssue.objects.select_for_update().get(pk=pk)
            if issue.status == PersonDataIssue.Status.RESOLVED:
                raise ValidationError("این نقص قبلاً برطرف شده است.")
            previous_assignee_id = issue.assigned_to_id
            issue.assigned_to = form.cleaned_data["assigned_to"]
            issue.assigned_by = request.user
            issue.assigned_at = timezone.now()
            issue.status = PersonDataIssue.Status.ASSIGNED
            from organizations.services import is_current_person_data_issue_assignee
            if not is_current_person_data_issue_assignee(issue.assigned_to, issue):
                raise ValidationError("انتصاب مسئول انتخاب‌شده برای شرکت این بیمه‌شده معتبر نیست.")
            issue.save(update_fields=[
                "assigned_to", "assigned_by", "assigned_at", "status", "updated_at",
            ])
            from accounts.models import UserNotification
            from django.urls import reverse
            UserNotification.objects.create(
                recipient=issue.assigned_to,
                actor=request.user,
                title="وظیفه تکمیل اطلاعات بیمه‌شده",
                body=f"تکمیل فیلد «{issue.get_field_name_display()}» برای {issue.person} به شما ارجاع شده است.",
                target_url=reverse("person_data_issue_complete", args=[issue.pk]),
            )
            record_event(
                actor=request.user,
                action="person_data_issue_assigned",
                obj=issue,
                summary=f"نقص {issue.get_field_name_display()} برای رسیدگی ارجاع شد.",
                before_data={"assigned_to_id": previous_assignee_id},
                after_data={
                    "person_id": issue.person_id,
                    "field_name": issue.field_name,
                    "assigned_to_id": issue.assigned_to_id,
                },
                request=request,
            )
    except ValidationError as exc:
        messages.error(request, f"ارجاع انجام نشد: {exc}")
    else:
        messages.success(request, "نقص اطلاعات با موفقیت ارجاع شد.")
    return redirect("person_data_issue_list")


@login_required
def person_data_issue_complete(request, pk):
    from organizations.models import PersonDataIssue
    from organizations.forms import PersonDataIssueCompletionForm

    issue = get_object_or_404(
        PersonDataIssue.objects.select_related("person", "person__company", "assigned_to"),
        pk=pk,
        assigned_to=request.user,
        status=PersonDataIssue.Status.ASSIGNED,
    )
    from organizations.services import is_current_person_data_issue_assignee
    if not is_current_person_data_issue_assignee(request.user, issue):
        raise PermissionDenied("انتصاب فعال شما برای رسیدگی به این نقص معتبر نیست؛ مدیر سامانه باید آن را دوباره ارجاع دهد.")
    form = PersonDataIssueCompletionForm(request.POST or None, issue=issue)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                issue = PersonDataIssue.objects.select_for_update().select_related(
                    "person", "person__company"
                ).get(
                    pk=pk,
                    assigned_to=request.user,
                    status=PersonDataIssue.Status.ASSIGNED,
                )
                person = Person.objects.select_for_update().get(pk=issue.person_id)
                field_name = issue.field_name
                from organizations.services import missing_person_data_fields
                old_value = getattr(person, field_name)
                already_completed = field_name not in missing_person_data_fields(person)
                new_value = old_value if already_completed else form.cleaned_data["value"]
                if not already_completed:
                    setattr(person, field_name, new_value)
                    person.save(update_fields=[field_name, "updated_at"])

                if not already_completed and field_name == PersonDataIssue.Field.MOBILE and person.user_id:
                    linked_user = person.user
                    linked_user.mobile = new_value
                    linked_user.save(update_fields=["mobile"])
                elif (
                    not already_completed
                    and field_name == PersonDataIssue.Field.MOBILE
                    and person.relationship == Person.Relationship.EMPLOYEE
                    and not person.employee_id
                    and person.is_active and person.is_insured
                ):
                    from accounts.provisioning import provision_insured_person_account
                    company = Company.objects.filter(
                        pk=current_company_id_for_person(person), is_active=True
                    ).first()
                    if company:
                        try:
                            provision_insured_person_account(
                                person, company=company, actor=request.user,
                                source_reference=f"person-data-issue-{issue.pk}",
                            )
                            person.refresh_from_db()
                        except ValidationError:
                            messages.warning(
                                request,
                                "شماره همراه اصلاح شد، اما ایجاد حساب کاربری به بررسی مدیریتی جداگانه نیاز دارد.",
                            )

                issue.status = PersonDataIssue.Status.RESOLVED
                issue.resolved_value = (
                    new_value.isoformat() if hasattr(new_value, "isoformat") else str(new_value)
                )
                issue.resolved_by = request.user
                issue.resolved_at = timezone.now()
                issue.save(update_fields=[
                    "status", "resolved_value", "resolved_by", "resolved_at", "updated_at",
                ])
                safe_old = str(old_value.isoformat() if hasattr(old_value, "isoformat") else old_value or "")
                safe_new = str(new_value.isoformat() if hasattr(new_value, "isoformat") else new_value or "")
                if field_name in {PersonDataIssue.Field.MOBILE, PersonDataIssue.Field.IBAN}:
                    safe_old = f"••••{safe_old[-4:]}" if safe_old else ""
                    safe_new = f"••••{safe_new[-4:]}" if safe_new else ""
                record_event(
                    actor=request.user,
                    action=(
                        "person_data_issue_already_completed"
                        if already_completed else "person_data_issue_completed"
                    ),
                    obj=issue,
                    summary=(
                        f"فیلد {issue.get_field_name_display()} پیش از ثبت این وظیفه تکمیل شده بود."
                        if already_completed else
                        f"نقص {issue.get_field_name_display()} تکمیل و ثبت شد."
                    ),
                    before_data={"person_id": person.pk, "field_name": field_name, "value": safe_old},
                    after_data={"person_id": person.pk, "field_name": field_name, "value": safe_new},
                    request=request,
                )
        except (ValidationError, IntegrityError) as exc:
            messages.error(request, f"اطلاعات ثبت نشد: {exc}")
        else:
            messages.success(request, "اطلاعات ثبت شد و این مورد از فهرست نواقص باز خارج شد.")
            next_issue = PersonDataIssue.objects.filter(
                assigned_to=request.user,
                status=PersonDataIssue.Status.ASSIGNED,
            ).order_by("created_at", "pk").first()
            if next_issue:
                return redirect("person_data_issue_complete", pk=next_issue.pk)
            return redirect("dashboard")

    return render(request, "organizations/person_data_issue_complete.html", {
        "issue": issue,
        "form": form,
    })
