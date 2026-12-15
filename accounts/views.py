from datetime import date

from django.contrib.auth import views as auth_views
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .models import UserNotification, RoleAssignment
from .access import active_internal_position_assignments, company_ids_for, has_role, is_insurance_staff


def _can_access_notifications(user):
    has_active_position = active_internal_position_assignments(user).exists()
    return (
        is_insurance_staff(user)
        or has_role(user, RoleAssignment.Role.INSURED_PERSON)
        or has_role(user, RoleAssignment.Role.SUBSIDIARY_REP)
        or has_role(user, RoleAssignment.Role.INSURER_REP)
        or has_active_position
    )


class RequiredPasswordChangeView(auth_views.PasswordChangeView):
    """Clear the forced-change flag only after a successful password change."""

    def form_valid(self, form):
        response = super().form_valid(form)
        self.request.user.must_change_password = False
        self.request.user.save(update_fields=["must_change_password"])
        return response



@login_required
def notification_list(request):
    if not _can_access_notifications(request.user):
        raise PermissionDenied("شما مجاز به مشاهده اعلان‌ها نیستید.")
    notifications = UserNotification.objects.filter(
        recipient=request.user
    ).order_by("-created_at", "-pk")
    page_obj = Paginator(notifications, 30).get_page(request.GET.get("page"))
    return render(request, "accounts/notification_list.html", {
        "notifications": page_obj.object_list,
        "page_obj": page_obj,
    })


@login_required
@require_POST
def notification_mark_read(request, pk):
    if not _can_access_notifications(request.user):
        raise PermissionDenied("شما مجاز به مدیریت اعلان‌ها نیستید.")
    notification = get_object_or_404(
        UserNotification,
        pk=pk,
        recipient=request.user,
    )
    notification.mark_read(user=request.user)
    target = notification.target_url
    if (
        target.startswith("/")
        and not target.startswith("//")
        and url_has_allowed_host_and_scheme(
            target,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
    ):
        return redirect(target)
    return redirect("notification_list")



@login_required
@require_POST
def select_active_company(request):
    """Change the active subsidiary context without expanding authorization."""
    allowed_company_ids = company_ids_for(
        request.user, role=RoleAssignment.Role.SUBSIDIARY_REP
    )
    if not allowed_company_ids:
        raise PermissionDenied("برای این حساب محدوده نمایندگی شرکت فعالی تعریف نشده است.")
    try:
        selected_company_id = int(request.POST.get("company_id", ""))
    except (TypeError, ValueError):
        raise PermissionDenied("شرکت انتخاب‌شده معتبر نیست.")
    if selected_company_id not in allowed_company_ids:
        raise PermissionDenied("انتخاب شرکت خارج از محدوده انتصاب معتبر شماست.")

    request.session["active_company_id"] = selected_company_id
    request.session.modified = True
    target = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        target = reverse("dashboard")
    return redirect(target)


@login_required
def personnel_assignments(request):
    """System Admin proposes an internal position; a department head must approve it."""
    if not has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("ثبت پیشنهاد انتصاب سمت داخلی فقط برای مدیر سامانه مجاز است.")
    from datetime import date
    from organizations.models import Person, PersonEmployment, normalize_national_id
    from .forms import PersonnelPositionAssignmentForm
    from .models import AppointmentProposal, PositionAssignment
    from .provisioning import provision_insured_person_account
    from auditlog.services import record_event

    raw_national_id = request.POST.get("national_id") if request.method == "POST" else request.GET.get("national_id")
    national_id = normalize_national_id(raw_national_id)
    person = None
    search_error = ""
    if raw_national_id:
        if len(national_id) != 10:
            search_error = "کد ملی باید دقیقاً ده رقم باشد."
        else:
            person = Person.objects.select_related("user", "company", "employee").filter(national_id=national_id).first()
            if person is None:
                search_error = "شخصی با این کد ملی در فهرست بیمه‌شدگان پیدا نشد."

    form = PersonnelPositionAssignmentForm(request.POST or None)
    if request.method == "POST" and request.POST.get("action") == "propose_assign" and person and form.is_valid():
        try:
            with transaction.atomic():
                person = Person.objects.select_for_update().select_related("user", "company", "employee").get(pk=person.pk)
                if not person.is_active or not person.is_insured or person.relationship != Person.Relationship.EMPLOYEE or person.employee_id:
                    raise ValidationError("انتصاب سمت داخلی فقط برای بیمه‌شده اصلیِ فعال مجاز است.")
                valid_from = form.cleaned_data["valid_from"]
                valid_until = form.cleaned_data["valid_until"]
                coverage_end = valid_until or date.max
                employment = PersonEmployment.objects.filter(
                    person=person, status=PersonEmployment.Status.ACTIVE,
                ).filter(
                    models.Q(valid_from__isnull=True) | models.Q(valid_from__lte=valid_from)
                ).filter(
                    models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=coverage_end)
                ).select_related("company").first()
                if not employment or not employment.company.is_active:
                    raise ValidationError("برای تمام بازه پیشنهادی باید سابقه اشتغال معتبر در شرکت فعال وجود داشته باشد.")
                user = provision_insured_person_account(
                    person, company=employment.company, actor=request.user,
                    source_reference="system-admin-appointment-proposal",
                )
                position = form.cleaned_data["position"]
                proposal = AppointmentProposal.objects.create(
                    user=user, person=person, operation=AppointmentProposal.Operation.ASSIGN,
                    organizational_unit=position.unit, position=position,
                    line_code=form.cleaned_data["line_code"] or "",
                    valid_from=valid_from, valid_until=valid_until,
                    reason=form.cleaned_data["reason"], requested_by=request.user,
                )
                record_event(
                    actor=request.user, action="appointment_proposed", obj=proposal,
                    summary="پیشنهاد انتصاب سمت داخلی توسط مدیر سامانه",
                    after_data={"proposal_id": proposal.pk, "user_id": user.pk, "person_id": person.pk,
                        "position_id": position.pk, "line_code": proposal.line_code,
                        "valid_from": valid_from.isoformat(),
                        "valid_until": valid_until.isoformat() if valid_until else None,
                        "status": proposal.status}, request=request,
                )

                # The first Department Head is the one controlled exception:
                # with no active head, the System Admin (system custodian)
                # directly approves the initial appointment. Later appointments
                # return to the independent Department Head review queue.
                first_department_head = False
                if position.code == "department-head":
                    today = timezone.localdate()
                    active_head_role = RoleAssignment.objects.filter(
                        role=RoleAssignment.Role.DEPARTMENT_HEAD,
                        is_active=True,
                        valid_from__lte=today,
                    ).filter(
                        models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=today)
                    ).exists()
                    active_head_position = PositionAssignment.objects.filter(
                        position__code="department-head",
                        is_active=True,
                        valid_from__lte=today,
                    ).filter(
                        models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=today)
                    ).exists()
                    first_department_head = not (active_head_role or active_head_position)

                if first_department_head:
                    _apply_appointment_proposal(proposal, request.user, request)
                    record_event(
                        actor=request.user,
                        action="accounts.initial_department_head_designated",
                        obj=proposal,
                        summary="تعیین نخستین رئیس اداره بیمه توسط مدیر سامانه در نبود رئیس فعال",
                        after_data={
                            "proposal_id": proposal.pk,
                            "user_id": user.pk,
                            "position_assignment_id": proposal.applied_position_assignment_id,
                            "role_assignment_id": proposal.applied_role_assignment_id,
                            "reviewed_by_id": request.user.pk,
                            "bootstrap_exception": True,
                        },
                        request=request,
                    )
        except (ValidationError, IntegrityError) as exc:
            messages.error(request, f"پیشنهاد ثبت نشد: {exc}")
        else:
            if first_department_head:
                messages.success(request, "نخستین رئیس اداره بیمه با تأیید و ثبت ممیزی مدیر سامانه منصوب شد.")
            else:
                messages.success(request, "پیشنهاد ثبت شد؛ پس از تأیید رئیس اداره، دسترسی ناشی از این سمت فعال می‌شود.")
            return redirect(f"{request.path}?national_id={national_id}")
    elif request.method == "POST" and request.POST.get("action") == "propose_assign" and not person:
        messages.error(request, search_error or "ابتدا شخص معتبر را با کد ملی جست‌وجو کنید.")

    current_assignments = []
    person_proposals = []
    if person and person.user_id:
        today = timezone.localdate()
        current_assignments = PositionAssignment.objects.filter(user_id=person.user_id, is_active=True).filter(
            models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=today)
        ).select_related("unit", "position").order_by("position__level", "position__title")
        person_proposals = AppointmentProposal.objects.filter(user_id=person.user_id).select_related(
            "position", "requested_by", "reviewed_by"
        ).order_by("-created_at")[:30]
    return render(request, "accounts/personnel_assignments.html", {
        "national_id": national_id, "person": person, "search_error": search_error,
        "form": form, "current_assignments": current_assignments,
        "person_proposals": person_proposals,
        "can_review_appointments": has_role(request.user, RoleAssignment.Role.DEPARTMENT_HEAD),
        "today": timezone.localdate(),
    })


@login_required
def personnel_assignment_change(request, assignment_id):
    if not has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("ثبت پیشنهاد تغییر انتصاب فقط برای مدیر سامانه مجاز است.")
    from datetime import timedelta
    from .forms import PersonnelPositionAssignmentForm
    from .models import AppointmentProposal, PositionAssignment
    from organizations.models import Person, PersonEmployment
    from auditlog.services import record_event
    assignment = get_object_or_404(
        PositionAssignment.objects.select_related("user", "position", "unit"), pk=assignment_id, is_active=True,
    )
    person = Person.objects.filter(user_id=assignment.user_id).first()
    if not person:
        raise ValidationError("برای انتصاب فعلی، شخص متناظر در فهرست بیمه‌شدگان پیدا نشد.")
    initial = {
        "position": assignment.position_id, "line_code": assignment.line_code,
        "valid_from": max(timezone.localdate(), assignment.valid_from + timedelta(days=1)),
        "valid_until": assignment.valid_until, "reason": "",
    }
    form = PersonnelPositionAssignmentForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                locked = PositionAssignment.objects.select_for_update().get(pk=assignment.pk, is_active=True)
                effective_date = form.cleaned_data["valid_from"]
                if effective_date <= locked.valid_from:
                    raise ValidationError("تاریخ اثر تغییر باید بعد از شروع انتصاب فعلی باشد.")
                if locked.valid_until and effective_date > locked.valid_until:
                    raise ValidationError("تاریخ اثر تغییر خارج از بازه انتصاب فعلی است.")
                position = form.cleaned_data["position"]
                if (
                    not person.is_active
                    or not person.is_insured
                    or person.relationship != Person.Relationship.EMPLOYEE
                    or person.employee_id
                ):
                    raise ValidationError("تغییر سمت فقط برای بیمه‌شده اصلیِ فعال مجاز است.")
                coverage_end = form.cleaned_data["valid_until"] or date.max
                employment = PersonEmployment.objects.filter(
                    person=person, status=PersonEmployment.Status.ACTIVE,
                ).filter(
                    models.Q(valid_from__isnull=True) | models.Q(valid_from__lte=effective_date)
                ).filter(
                    models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=coverage_end)
                ).select_related("company").first()
                if not employment or not employment.company.is_active:
                    raise ValidationError("برای تمام بازه سمت جدید باید سابقه اشتغال معتبر در شرکت فعال وجود داشته باشد.")
                proposal = AppointmentProposal.objects.create(
                    user=locked.user, person=person, operation=AppointmentProposal.Operation.CHANGE,
                    target_position_assignment=locked, organizational_unit=position.unit,
                    position=position, line_code=form.cleaned_data["line_code"] or "",
                    valid_from=effective_date, valid_until=form.cleaned_data["valid_until"],
                    reason=form.cleaned_data["reason"], requested_by=request.user,
                )
                record_event(actor=request.user, action="appointment_change_proposed", obj=proposal,
                    summary="پیشنهاد تغییر یا تمدید سمت برای تأیید رئیس اداره بیمه",
                    after_data={"proposal_id": proposal.pk, "target_position_assignment_id": locked.pk,
                        "new_position_id": position.pk, "effective_date": effective_date.isoformat()},
                    request=request)
        except (ValidationError, IntegrityError) as exc:
            messages.error(request, f"پیشنهاد تغییر ثبت نشد: {exc}")
        else:
            messages.success(request, "پیشنهاد تغییر ثبت شد؛ سمت فعلی تا زمان اثر و تأیید، مطابق انتصاب معتبر باقی می‌ماند.")
            return redirect(f"{reverse('personnel_assignments')}?national_id={person.national_id}")
    return render(request, "accounts/personnel_assignment_change.html", {
        "assignment": assignment, "person": person, "form": form,
    })


@login_required
@require_POST
def personnel_assignment_end(request, assignment_id):
    if not has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("ثبت پیشنهاد خاتمه سمت فقط برای مدیر سامانه مجاز است.")
    from datetime import date
    from organizations.models import Person
    from .models import AppointmentProposal, PositionAssignment
    from auditlog.services import record_event
    assignment = get_object_or_404(PositionAssignment.objects.select_related("user", "position"), pk=assignment_id, is_active=True)
    person = Person.objects.filter(user_id=assignment.user_id).first()
    try:
        effective_date = date.fromisoformat(request.POST.get("effective_date", ""))
        reason = (request.POST.get("reason") or "").strip()
        if effective_date < timezone.localdate():
            raise ValidationError("تاریخ اثر خاتمه نمی‌تواند در گذشته باشد.")
        if effective_date <= assignment.valid_from:
            raise ValidationError("تاریخ خاتمه باید بعد از تاریخ شروع انتصاب باشد.")
        if len(reason) < 5:
            raise ValidationError("دلیل خاتمه باید حداقل پنج نویسه داشته باشد.")
        with transaction.atomic():
            proposal = AppointmentProposal.objects.create(
                user=assignment.user, person=person, operation=AppointmentProposal.Operation.END,
                target_position_assignment=assignment, valid_from=effective_date,
                reason=reason, requested_by=request.user,
            )
            record_event(actor=request.user, action="appointment_end_proposed", obj=proposal,
                summary="پیشنهاد خاتمه سمت برای تأیید رئیس اداره بیمه",
                after_data={"proposal_id": proposal.pk, "target_position_assignment_id": assignment.pk,
                    "effective_date": effective_date.isoformat()}, request=request)
    except (ValueError, ValidationError, IntegrityError) as exc:
        messages.error(request, f"پیشنهاد خاتمه ثبت نشد: {exc}")
    else:
        messages.success(request, "پیشنهاد خاتمه ثبت شد؛ دسترسی فعلی تا تأیید رئیس اداره برقرار می‌ماند.")
    target = f"{reverse('personnel_assignments')}?national_id={person.national_id}" if person else reverse("personnel_assignments")
    return redirect(target)


def _close_role_assignment(assignment, effective_date):
    from datetime import timedelta
    today = timezone.localdate()
    if effective_date <= today:
        assignment.is_active = False
        proposed_end = max(assignment.valid_from, today)
    else:
        proposed_end = effective_date - timedelta(days=1)
    assignment.valid_until = min(assignment.valid_until, proposed_end) if assignment.valid_until else proposed_end
    assignment.save()


def _close_position_assignment(assignment, effective_date):
    from datetime import timedelta
    today = timezone.localdate()
    if effective_date <= today:
        assignment.is_active = False
        proposed_end = max(assignment.valid_from, today)
    else:
        proposed_end = effective_date - timedelta(days=1)
    assignment.valid_until = min(assignment.valid_until, proposed_end) if assignment.valid_until else proposed_end
    assignment.save()


def _apply_appointment_proposal(proposal, reviewer, request):
    from datetime import timedelta
    from .models import AppointmentProposal, PositionAssignment
    from auditlog.services import record_event
    today = timezone.localdate()
    effective_date = proposal.valid_from
    proposal.full_clean()
    if not has_role(proposal.requested_by, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("انتصاب مدیر سامانه ثبت‌کننده پیشنهاد دیگر معتبر نیست.")
    if proposal.position_id:
        from organizations.models import Person, PersonEmployment
        person = Person.objects.select_for_update().filter(pk=proposal.person_id).first()
        if (
            not person or person.user_id != proposal.user_id or not person.is_active
            or not person.is_insured
            or person.relationship != Person.Relationship.EMPLOYEE
            or person.employee_id
        ):
            raise ValidationError("هویت یا وضعیت بیمه‌شده اصلی از زمان ثبت پیشنهاد تغییر کرده است.")
        employment_end = proposal.valid_until or date.max
        employment = PersonEmployment.objects.filter(
            person=person, status=PersonEmployment.Status.ACTIVE,
        ).filter(
            models.Q(valid_from__isnull=True) | models.Q(valid_from__lte=effective_date)
        ).filter(
            models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=employment_end)
        ).select_related("company").first()
        if not employment or not employment.company.is_active:
            raise ValidationError("سابقه اشتغال معتبر در شرکت فعال، کل بازه سمت پیشنهادی را پوشش نمی‌دهد.")
    before = {
        "proposal_id": proposal.pk, "user_id": proposal.user_id,
        "operation": proposal.operation, "role": proposal.role,
        "position_id": proposal.position_id, "company_id": proposal.company_id,
        "insurer_id": proposal.insurer_id, "line_code": proposal.line_code,
        "target_role_assignment_id": proposal.target_role_assignment_id,
        "target_position_assignment_id": proposal.target_position_assignment_id,
        "valid_from": effective_date.isoformat(),
        "valid_until": proposal.valid_until.isoformat() if proposal.valid_until else None,
    }

    if proposal.operation == AppointmentProposal.Operation.END:
        if proposal.target_position_assignment_id:
            target = PositionAssignment.objects.select_for_update().get(pk=proposal.target_position_assignment_id)
            _close_position_assignment(target, effective_date)
            related_role = RoleAssignment.objects.select_for_update().filter(
                user_id=target.user_id, position_id=target.position_id, is_active=True,
            )
            for item in related_role:
                _close_role_assignment(item, effective_date)
        else:
            target = RoleAssignment.objects.select_for_update().get(pk=proposal.target_role_assignment_id)
            _close_role_assignment(target, effective_date)
        applied_position = target if proposal.target_position_assignment_id else None
        applied_role = target if proposal.target_role_assignment_id else None
    else:
        if proposal.operation == AppointmentProposal.Operation.CHANGE:
            if proposal.target_position_assignment_id:
                target = PositionAssignment.objects.select_for_update().get(pk=proposal.target_position_assignment_id)
                _close_position_assignment(target, effective_date)
                related_role = RoleAssignment.objects.select_for_update().filter(
                    user_id=target.user_id, position_id=target.position_id, is_active=True,
                )
                for item in related_role:
                    _close_role_assignment(item, effective_date)
            else:
                target = RoleAssignment.objects.select_for_update().get(pk=proposal.target_role_assignment_id)
                _close_role_assignment(target, effective_date)

        if proposal.position_id:
            position = proposal.position
            role = RoleAssignment.Role.DEPARTMENT_HEAD if position.code == "department-head" else RoleAssignment.Role.INSURANCE_SPECIALIST
            applied_position = PositionAssignment.objects.create(
                user=proposal.user, unit=proposal.organizational_unit, position=position,
                line_code=proposal.line_code, valid_from=effective_date,
                valid_until=proposal.valid_until, is_active=True, reason=proposal.reason,
                granted_by=proposal.requested_by, approved_by=reviewer,
            )
            applied_role = RoleAssignment.objects.create(
                user=proposal.user, role=role, organizational_unit=proposal.organizational_unit,
                position=position, line_code=proposal.line_code, valid_from=effective_date,
                valid_until=proposal.valid_until, is_active=True, reason=proposal.reason,
                granted_by=proposal.requested_by, approved_by=reviewer,
            )
        else:
            applied_position = None
            applied_role = RoleAssignment.objects.create(
                user=proposal.user, role=proposal.role, company=proposal.company,
                insurer=proposal.insurer, organizational_unit=proposal.organizational_unit,
                line_code=proposal.line_code, valid_from=effective_date,
                valid_until=proposal.valid_until, is_active=True, reason=proposal.reason,
                granted_by=proposal.requested_by, approved_by=reviewer,
                exception_approved_by=proposal.exception_approved_by,
            )

    if proposal.position_id and proposal.position.code == "department-head" and reviewer.pk == proposal.requested_by_id:
        proposal.bootstrap_approved_by_system_admin = True
    proposal.status = AppointmentProposal.Status.APPROVED
    proposal.reviewed_by = reviewer
    proposal.reviewed_at = timezone.now()
    proposal.review_note = "تأیید شد."
    proposal.applied_role_assignment = applied_role
    proposal.applied_position_assignment = applied_position
    proposal.save()
    if not RoleAssignment.objects.filter(
        user_id=proposal.user_id,
        role__in={RoleAssignment.Role.SYSTEM_ADMIN, RoleAssignment.Role.DEPARTMENT_HEAD},
        is_active=True,
    ).exists():
        proposal.user.is_staff = False
        proposal.user.save(update_fields=["is_staff"])
    record_event(
        actor=reviewer, action="appointment_proposal_approved", obj=proposal,
        summary="تأیید پیشنهاد انتصاب و اجرای تغییر دسترسی",
        before_data=before,
        after_data={**before, "status": proposal.status, "reviewed_by_id": reviewer.pk,
            "applied_role_assignment_id": applied_role.pk if applied_role else None,
            "applied_position_assignment_id": applied_position.pk if applied_position else None},
        request=request,
    )


@login_required
def appointment_proposals(request):
    if not has_role(request.user, RoleAssignment.Role.DEPARTMENT_HEAD):
        raise PermissionDenied("بررسی پیشنهادهای انتصاب فقط برای رئیس اداره بیمه مجاز است.")
    from .forms import AppointmentReviewForm
    from .models import AppointmentProposal
    from auditlog.services import record_event
    if request.method == "POST":
        form = AppointmentReviewForm(request.POST)
        if form.is_valid():
            proposal_id = request.POST.get("proposal_id")
            try:
                with transaction.atomic():
                    proposal = get_object_or_404(
                        AppointmentProposal.objects.select_for_update().select_related(
                            "user", "person", "position", "company", "insurer",
                            "target_role_assignment", "target_position_assignment",
                            "requested_by", "exception_approved_by",
                        ), pk=proposal_id, status=AppointmentProposal.Status.PENDING,
                    )
                    if proposal.requested_by_id == request.user.pk or proposal.user_id == request.user.pk:
                        raise PermissionDenied("ثبت‌کننده یا صاحب انتصاب نمی‌تواند پیشنهاد را بررسی کند.")
                    if form.cleaned_data["decision"] == "reject":
                        proposal.status = AppointmentProposal.Status.REJECTED
                        proposal.reviewed_by = request.user
                        proposal.reviewed_at = timezone.now()
                        proposal.review_note = form.cleaned_data["review_note"]
                        proposal.save()
                        record_event(actor=request.user, action="appointment_proposal_rejected",
                            obj=proposal, summary="رد پیشنهاد انتصاب توسط رئیس اداره بیمه",
                            after_data={
                                "proposal_id": proposal.pk,
                                "target_role_assignment_id": proposal.target_role_assignment_id,
                                "target_position_assignment_id": proposal.target_position_assignment_id,
                                "review_note": proposal.review_note,
                            },
                            request=request)
                    else:
                        _apply_appointment_proposal(proposal, request.user, request)
            except (ValidationError, IntegrityError) as exc:
                messages.error(request, f"بررسی پیشنهاد انجام نشد: {exc}")
            else:
                messages.success(request, "نتیجه بررسی پیشنهاد ثبت شد.")
                return redirect("appointment_proposals")
    else:
        form = AppointmentReviewForm()
    pending = AppointmentProposal.objects.filter(
        status=AppointmentProposal.Status.PENDING,
    ).exclude(requested_by=request.user).exclude(user=request.user).select_related(
        "user", "person", "position", "company", "insurer", "organizational_unit",
        "requested_by", "target_role_assignment", "target_position_assignment",
    ).order_by("created_at")
    return render(request, "accounts/appointment_proposals.html", {
        "pending_proposals": pending, "form": form,
    })


@login_required
def role_appointment_proposals(request):
    if not has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("مدیریت پیشنهاد نقش‌های عملیاتی فقط برای مدیر سامانه مجاز است.")
    from .forms import RoleAppointmentProposalForm
    from .models import AppointmentProposal
    from auditlog.services import record_event
    form = RoleAppointmentProposalForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        role = data["operation"]
        target = data["change_target"]
        operation = AppointmentProposal.Operation.CHANGE if target else AppointmentProposal.Operation.ASSIGN
        exception_approver = None
        if role == RoleAssignment.Role.SUBSIDIARY_REP:
            overlap_query = RoleAssignment.objects.filter(
                user=data["user"], role=RoleAssignment.Role.SUBSIDIARY_REP, is_active=True,
                valid_from__lte=data["valid_until"] or date.max,
            ).filter(
                models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=data["valid_from"])
            ).exclude(company=data["company"])
            if target:
                overlap_query = overlap_query.exclude(pk=target.pk)
            overlap = overlap_query.exists()
            if overlap:
                exception_approver = request.user
                if data["user"].pk == request.user.pk:
                    form.add_error("user", "برای استثنای چندشرکتی مربوط به حساب خودتان، تأیید مدیر سامانه دیگری لازم است.")
                    return render(request, "accounts/role_appointment_proposals.html", {"form": form})
        try:
            with transaction.atomic():
                proposal = AppointmentProposal.objects.create(
                    user=data["user"], operation=operation, role=role,
                    company=data["company"], insurer=data["insurer"],
                    line_code=data["line_code"], valid_from=data["valid_from"],
                    valid_until=data["valid_until"], reason=data["reason"],
                    target_role_assignment=target, requested_by=request.user,
                    exception_approved_by=exception_approver,
                )
                record_event(actor=request.user, action="role_appointment_proposed", obj=proposal,
                    summary="پیشنهاد ایجاد یا تغییر نقش عملیاتی برای تأیید رئیس اداره بیمه",
                    after_data={"proposal_id": proposal.pk, "user_id": proposal.user_id,
                        "role": proposal.role, "company_id": proposal.company_id,
                        "insurer_id": proposal.insurer_id, "line_code": proposal.line_code,
                        "valid_from": proposal.valid_from.isoformat(),
                        "valid_until": proposal.valid_until.isoformat() if proposal.valid_until else None,
                        "status": proposal.status,
                        "exception_approved_by_id": proposal.exception_approved_by_id},
                    request=request)
        except (ValidationError, IntegrityError) as exc:
            messages.error(request, f"پیشنهاد نقش ثبت نشد: {exc}")
        else:
            messages.success(request, "پیشنهاد نقش ثبت شد و تا تأیید رئیس اداره فعال نخواهد شد.")
            return redirect("role_appointment_proposals")
    today = timezone.localdate()
    active_assignments = RoleAssignment.objects.filter(
        is_active=True, valid_from__lte=today,
    ).filter(models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=today)).exclude(
        role=RoleAssignment.Role.INSURED_PERSON,
    ).filter(
        role__in=(RoleAssignment.Role.SYSTEM_ADMIN, RoleAssignment.Role.SUBSIDIARY_REP, RoleAssignment.Role.INSURER_REP)
    ).select_related("user", "company", "insurer", "position", "organizational_unit").order_by("user__username")
    proposals = AppointmentProposal.objects.filter(requested_by=request.user).select_related(
        "user", "reviewed_by", "company", "insurer",
    ).order_by("-created_at")[:50]
    return render(request, "accounts/role_appointment_proposals.html", {
        "form": form, "active_assignments": active_assignments,
        "proposals": proposals, "today": today,
        "can_review_appointments": has_role(request.user, RoleAssignment.Role.DEPARTMENT_HEAD),
    })


@login_required
@require_POST
def role_appointment_end(request, assignment_id):
    if not has_role(request.user, RoleAssignment.Role.SYSTEM_ADMIN):
        raise PermissionDenied("ثبت پیشنهاد خاتمه نقش فقط برای مدیر سامانه مجاز است.")
    from datetime import date
    from .models import AppointmentProposal, RoleAssignment
    from auditlog.services import record_event
    assignment = get_object_or_404(
        RoleAssignment,
        pk=assignment_id,
        is_active=True,
        role__in=(RoleAssignment.Role.SYSTEM_ADMIN, RoleAssignment.Role.SUBSIDIARY_REP, RoleAssignment.Role.INSURER_REP),
    )
    try:
        effective_date = date.fromisoformat(request.POST.get("effective_date", ""))
        reason = (request.POST.get("reason") or "").strip()
        if effective_date < timezone.localdate():
            raise ValidationError("تاریخ اثر خاتمه نمی‌تواند در گذشته باشد.")
        if effective_date <= assignment.valid_from:
            raise ValidationError("تاریخ خاتمه باید بعد از تاریخ شروع نقش باشد.")
        if len(reason) < 5:
            raise ValidationError("دلیل خاتمه باید حداقل پنج نویسه داشته باشد.")
        proposal = AppointmentProposal.objects.create(
            user=assignment.user, operation=AppointmentProposal.Operation.END,
            target_role_assignment=assignment, valid_from=effective_date,
            reason=reason, requested_by=request.user,
        )
        record_event(actor=request.user, action="role_appointment_end_proposed", obj=proposal,
            summary="پیشنهاد خاتمه نقش عملیاتی برای تأیید رئیس اداره بیمه",
            after_data={"proposal_id": proposal.pk, "target_role_assignment_id": assignment.pk,
                "effective_date": effective_date.isoformat()}, request=request)
    except (ValueError, ValidationError, IntegrityError) as exc:
        messages.error(request, f"پیشنهاد خاتمه نقش ثبت نشد: {exc}")
    else:
        messages.success(request, "پیشنهاد خاتمه نقش ثبت شد؛ دسترسی فعلی تا تأیید رئیس اداره برقرار می‌ماند.")
    return redirect("role_appointment_proposals")

