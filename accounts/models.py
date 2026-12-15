from datetime import date, timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme


class User(AbstractUser):
    """Authentication principal.

    The legacy role, company and insurer fields remain temporarily for
    compatibility while views are migrated to RoleAssignment. New permission
    checks must use the centralized accounts.access service.
    """

    class Role(models.TextChoices):
        SYSTEM_ADMIN = "system_admin", "مدیر سامانه"
        DEPARTMENT_HEAD = "department_head", "رئیس اداره بیمه"
        INSURANCE_SPECIALIST = "insurance_specialist", "کارشناس اداره بیمه"
        SUBSIDIARY_REP = "subsidiary_rep", "نماینده شرکت تابعه"
        EMPLOYEE = "employee", "بیمه‌شده"
        INSURER = "insurer", "نماینده شرکت بیمه‌گر"

    username = models.CharField(
        "نام کاربری",
        max_length=50,
        unique=True,
        help_text="برای بیمه‌شده اصلی کد ملی شناسه ورود است؛ حساب‌های سازمانی نیز باید به هویت معتبر متصل شوند.",
    )
    role = models.CharField(
        "نقش قدیمی (سازگاری موقت)",
        max_length=32,
        choices=Role.choices,
        default=Role.EMPLOYEE,
        help_text="منبع نهایی مجوزدهی نیست؛ از انتصاب‌های معتبر استفاده می‌شود.",
    )
    mobile = models.CharField("شماره همراه", max_length=20, blank=True)
    national_id = models.CharField("کد ملی قدیمی", max_length=10, blank=True, db_index=True)
    company = models.ForeignKey(
        "organizations.Company", null=True, blank=True, on_delete=models.PROTECT,
        related_name="legacy_users",
    )
    insurer = models.ForeignKey(
        "insurance.Insurer", null=True, blank=True, on_delete=models.PROTECT,
        related_name="legacy_users", verbose_name="شرکت بیمه‌گر",
    )
    must_change_password = models.BooleanField("نیازمند تغییر رمز", default=True)
    mfa_enabled = models.BooleanField("احراز هویت چندمرحله‌ای فعال", default=False)

    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = ["first_name", "last_name"]

    def __str__(self):
        return self.get_full_name() or self.username


class OrganizationalUnit(models.Model):
    """A node in the insurance department's organization tree."""

    code = models.CharField("کد واحد", max_length=40, unique=True)
    name = models.CharField("عنوان واحد", max_length=180)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="children",
    )
    company = models.ForeignKey(
        "organizations.Company", null=True, blank=True, on_delete=models.PROTECT,
        related_name="organizational_units",
        help_text="برای واحدهای اداره بیمه خالی؛ برای واحدهای وابسته به شرکت مشخص می‌شود.",
    )
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField("ایجاد", auto_now_add=True)

    class Meta:
        ordering = ("name", "pk")
        verbose_name = "واحد سازمانی"
        verbose_name_plural = "واحدهای سازمانی"

    def clean(self):
        super().clean()
        node = self.parent
        visited = {self.pk} if self.pk else set()
        while node is not None:
            if node.pk in visited:
                raise ValidationError({"parent": "ساختار واحدها نمی‌تواند چرخه داشته باشد."})
            visited.add(node.pk)
            if self.company_id and node.company_id and self.company_id != node.company_id:
                raise ValidationError({"parent": "واحد والد و فرزند باید در محدوده سازمانی یکسان باشند."})
            node = node.parent

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class OrganizationalPosition(models.Model):
    class Level(models.IntegerChoices):
        DEPUTY = 1, "معاونت"
        DIRECTOR = 2, "مدیر"
        HEAD = 3, "رئیس"
        SUPERVISOR = 4, "سرپرست"
        RESPONSIBLE = 5, "مسئول"
        SPECIALIST = 6, "کارشناس"

    unit = models.ForeignKey(OrganizationalUnit, on_delete=models.PROTECT, related_name="positions")
    code = models.CharField("کد سمت", max_length=40)
    title = models.CharField("عنوان سمت", max_length=120)
    level = models.PositiveSmallIntegerField("سطح سلسله‌مراتب", choices=Level.choices)
    is_active = models.BooleanField("فعال", default=True)
    allow_multiple_holders = models.BooleanField(
        "امکان انتصاب هم‌زمان چند نفر", default=True,
        help_text="برای سمت‌های رئیس، سرپرست و مسئول، سیستم به‌صورت خودکار انتصاب هم‌زمان چند نفر را ممنوع می‌کند.",
    )

    class Meta:
        ordering = ("level", "title")
        constraints = [
            models.UniqueConstraint(fields=("unit", "code"), name="uniq_position_code_per_unit"),
        ]
        verbose_name = "سمت سازمانی اداره"
        verbose_name_plural = "سمت‌های سازمانی اداره"

    def clean(self):
        super().clean()
        if self.level != self.Level.SPECIALIST:
            self.allow_multiple_holders = False

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.title} — {self.unit.name}"


class ProtectedAuthorizationAssignmentQuerySet(models.QuerySet):
    """Require authorization assignments to pass model validation on every write."""

    def update(self, **kwargs):
        raise ValidationError(
            "انتصاب‌های دسترسی فقط از مسیر ذخیره‌سازی اعتبارسنجی‌شده تغییر می‌کنند."
        )

    def bulk_create(self, objs, **kwargs):
        raise ValidationError(
            "ایجاد گروهی انتصاب دسترسی مجاز نیست؛ هر انتصاب باید جداگانه اعتبارسنجی شود."
        )

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError(
            "ویرایش گروهی انتصاب دسترسی مجاز نیست؛ هر تغییر باید جداگانه اعتبارسنجی شود."
        )

    def delete(self):
        raise ValidationError(
            "سوابق انتصاب دسترسی حذف نمی‌شوند؛ دسترسی را با پایان اعتبار یا غیرفعال‌سازی خاتمه دهید."
        )


class RoleAssignment(models.Model):
    """Time-bounded, scoped operational authorization for a user."""

    objects = ProtectedAuthorizationAssignmentQuerySet.as_manager()

    class Role(models.TextChoices):
        SYSTEM_ADMIN = "system_admin", "مدیر سامانه"
        DEPARTMENT_HEAD = "department_head", "رئیس اداره بیمه"
        INSURANCE_SPECIALIST = "insurance_specialist", "کارشناس اداره بیمه"
        SUBSIDIARY_REP = "subsidiary_rep", "نماینده شرکت"
        INSURER_REP = "insurer_representative", "نماینده شرکت بیمه‌گر"
        INSURED_PERSON = "insured_person", "بیمه‌شده اصلی"

    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="role_assignments")
    role = models.CharField("نقش عملیاتی", max_length=32, choices=Role.choices)
    company = models.ForeignKey(
        "organizations.Company", null=True, blank=True, on_delete=models.PROTECT,
        related_name="role_assignments",
    )
    insurer = models.ForeignKey(
        "insurance.Insurer", null=True, blank=True, on_delete=models.PROTECT,
        related_name="role_assignments",
    )
    organizational_unit = models.ForeignKey(
        OrganizationalUnit, null=True, blank=True, on_delete=models.PROTECT,
        related_name="role_assignments",
    )
    position = models.ForeignKey(
        OrganizationalPosition, null=True, blank=True, on_delete=models.PROTECT,
        related_name="role_assignments",
    )
    # A concrete insurance-line code, or "*" for an explicitly all-line assignment.
    line_code = models.CharField("کد رشته بیمه", max_length=40, blank=True)
    valid_from = models.DateField("اعتبار از", default=timezone.localdate)
    valid_until = models.DateField("اعتبار تا", null=True, blank=True)
    is_active = models.BooleanField("فعال", default=True)
    reason = models.TextField("دلیل انتصاب/تغییر", blank=True)
    granted_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.PROTECT,
        related_name="granted_role_assignments",
    )
    approved_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.PROTECT,
        related_name="approved_role_assignments",
    )
    exception_approved_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.PROTECT,
        related_name="approved_role_assignment_exceptions",
        verbose_name="تأییدکننده استثنای چندشرکتی",
    )
    created_at = models.DateTimeField("ایجاد", auto_now_add=True)
    updated_at = models.DateTimeField("آخرین تغییر", auto_now=True)

    class Meta:
        ordering = ("user_id", "role", "company_id", "insurer_id", "line_code", "valid_from")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=models.F("valid_from")),
                name="role_assignment_valid_dates",
            ),
            models.CheckConstraint(
                condition=~models.Q(role="subsidiary_rep") | (
                    models.Q(company__isnull=False) & models.Q(insurer__isnull=True)
                ),
                name="role_assignment_company_scope",
            ),
            models.CheckConstraint(
                condition=~models.Q(role="insurer_representative") | (
                    models.Q(insurer__isnull=False) & models.Q(company__isnull=True)
                ),
                name="role_assignment_insurer_scope",
            ),
        ]
        indexes = [
            models.Index(fields=("user", "is_active", "valid_from", "valid_until"), name="role_user_active_dates"),
            models.Index(fields=("company", "role", "is_active"), name="role_company_lookup"),
            models.Index(fields=("insurer", "role", "is_active"), name="role_insurer_lookup"),
        ]
        verbose_name = "انتصاب دسترسی"
        verbose_name_plural = "انتصاب‌های دسترسی"

    def clean(self):
        super().clean()
        errors = {}
        if self.is_active and self.user_id and not self.user.is_active:
            errors["user"] = "حساب غیرفعال نمی‌تواند انتصاب دسترسی فعال داشته باشد."
        if self.is_active and self.role == self.Role.SUBSIDIARY_REP and self.company_id and not self.company.is_active:
            errors["company"] = "نماینده فعال نمی‌تواند به شرکت غیرفعال منتسب باشد."
        if self.is_active and self.role == self.Role.INSURER_REP and self.insurer_id and not self.insurer.is_active:
            errors["insurer"] = "نماینده فعال نمی‌تواند به بیمه‌گر غیرفعال منتسب باشد."
        if self.valid_until and self.valid_until < self.valid_from:
            errors["valid_until"] = "پایان اعتبار نمی‌تواند قبل از شروع اعتبار باشد."
        if self.role == self.Role.DEPARTMENT_HEAD and self.is_active and self.valid_from:
            overlapping_heads = type(self)._base_manager.filter(
                role=self.Role.DEPARTMENT_HEAD,
                is_active=True,
                valid_from__lte=self.valid_until or date.max,
            ).filter(
                models.Q(valid_until__isnull=True)
                | models.Q(valid_until__gte=self.valid_from)
            ).exclude(pk=self.pk)
            if overlapping_heads.exists():
                errors["role"] = "سمت رئیس اداره بیمه فقط یک متصدی هم‌زمان می‌تواند داشته باشد."
        if self.role == self.Role.DEPARTMENT_HEAD and self.line_code:
            errors["line_code"] = "نقش رئیس اداره بیمه دارای دسترسی سراسری است و نباید کد رشته داشته باشد."
        if self.role in {self.Role.SYSTEM_ADMIN, self.Role.DEPARTMENT_HEAD}:
            if self.company_id or self.insurer_id:
                errors["role"] = "نقش‌های سراسری مدیر سامانه و رئیس اداره نباید به شرکت یا بیمه‌گر محدود شوند."
            if self.role == self.Role.DEPARTMENT_HEAD and self.organizational_unit_id:
                if self.organizational_unit.code != "insurance-department":
                    errors["organizational_unit"] = "رئیس اداره بیمه فقط به واحد مرکزی اداره بیمه متصل می‌شود."
        if self.position_id:
            position = self.position
            if self.role == self.Role.DEPARTMENT_HEAD and position.code != "department-head":
                errors["position"] = "نقش رئیس اداره بیمه فقط به سمت رئیس کل اداره متصل می‌شود."
            elif position.code == "department-head" and self.role != self.Role.DEPARTMENT_HEAD:
                errors["role"] = "سمت رئیس اداره بیمه فقط دسترسی رئیس اداره بیمه می‌گیرد."
            expected_line = position.code.split("-", 1)[0]
            line_codes = {"health", "life", "liability", "fire", "third_party", "body"}
            if position.code == "department-head":
                if self.line_code:
                    errors["line_code"] = "رئیس کل اداره بیمه نباید به یک رشته خاص محدود شود."
            elif expected_line in line_codes and self.line_code != expected_line:
                errors["line_code"] = "رشته دسترسی با رشته تعریف‌شده برای این سمت یکسان نیست."
            if self.organizational_unit_id and position.unit_id != self.organizational_unit_id:
                errors["organizational_unit"] = "واحد سازمانی دسترسی با واحد تعریف‌شده برای سمت یکسان نیست."
            if self.is_active and not position.allow_multiple_holders and self.valid_from:
                overlapping_post_access = type(self)._base_manager.filter(
                    position_id=self.position_id,
                    is_active=True,
                    valid_from__lte=self.valid_until or date.max,
                ).filter(
                    models.Q(valid_until__isnull=True)
                    | models.Q(valid_until__gte=self.valid_from)
                ).exclude(pk=self.pk)
                if overlapping_post_access.exists():
                    errors["position"] = "این سمت تک‌متصدی است و در بازه انتخاب‌شده قبلاً به شخص دیگری واگذار شده است."
                if PositionAssignment._base_manager.filter(
                    position_id=self.position_id,
                    is_active=True,
                    valid_from__lte=self.valid_until or date.max,
                ).filter(
                    models.Q(valid_until__isnull=True)
                    | models.Q(valid_until__gte=self.valid_from)
                ).exclude(user_id=self.user_id).exists():
                    errors["position"] = "این سمت در بازه انتخاب‌شده از طریق انتصاب سازمانی به شخص دیگری واگذار شده است."
        if self.role == self.Role.SUBSIDIARY_REP:
            if not self.company_id:
                errors["company"] = "نماینده شرکت باید به یک شرکت مشخص متصل باشد."
            if self.insurer_id:
                errors["insurer"] = "انتصاب نماینده شرکت نمی‌تواند بیمه‌گر داشته باشد."

            if (
                self.is_active
                and self.user_id
                and self.company_id
                and self.valid_from
                and (self.valid_until is None or self.valid_until >= self.valid_from)
            ):
                previous = None
                if self.pk:
                    previous = type(self)._base_manager.filter(pk=self.pk).values(
                        "role", "user_id", "company_id", "line_code",
                        "valid_from", "valid_until", "is_active",
                        "reason", "approved_by_id", "exception_approved_by_id",
                    ).first()

                scope_fields = (
                    "role", "user_id", "company_id", "valid_from",
                    "valid_until", "is_active",
                )
                approval_fields = scope_fields + (
                    "line_code", "reason", "approved_by_id", "exception_approved_by_id",
                )
                scope_changed = previous is None or any(
                    previous[field] != getattr(self, field)
                    for field in scope_fields
                )
                approval_changed = previous is None or any(
                    previous[field] != getattr(self, field)
                    for field in approval_fields
                )

                overlapping = type(self)._base_manager.filter(
                    role=self.Role.SUBSIDIARY_REP,
                    is_active=True,
                    valid_from__lte=self.valid_until or date.max,
                ).filter(
                    models.Q(valid_until__isnull=True)
                    | models.Q(valid_until__gte=self.valid_from)
                ).exclude(pk=self.pk)

                if scope_changed:
                    company_rows = list(
                        overlapping.filter(company_id=self.company_id).values(
                            "user_id", "valid_from", "valid_until",
                        )
                    )
                    change_points = {self.valid_from}
                    period_end = self.valid_until or date.max
                    for row in company_rows:
                        if self.valid_from < row["valid_from"] <= period_end:
                            change_points.add(row["valid_from"])
                        row_end = row["valid_until"]
                        if (
                            row_end is not None
                            and self.valid_from <= row_end < period_end
                        ):
                            change_points.add(row_end + timedelta(days=1))

                    exceeds_company_limit = False
                    for day in change_points:
                        active_users = {
                            row["user_id"]
                            for row in company_rows
                            if row["valid_from"] <= day
                            and (row["valid_until"] is None or row["valid_until"] >= day)
                        }
                        if self.user_id not in active_users and len(active_users) >= 3:
                            exceeds_company_limit = True
                            break
                    if exceeds_company_limit:
                        errors["company"] = (
                            "هر شرکت حداکثر سه نماینده فعال هم‌زمان می‌تواند داشته باشد."
                        )

                has_other_company_overlap = overlapping.filter(
                    user_id=self.user_id
                ).exclude(company_id=self.company_id).exists()
                if has_other_company_overlap and approval_changed:
                    if not self.reason.strip():
                        errors["reason"] = (
                            "برای نمایندگی هم‌زمان چند شرکت، ثبت دلیل استثنا الزامی است."
                        )
                    if not self.exception_approved_by_id:
                        errors["exception_approved_by"] = (
                            "نمایندگی هم‌زمان چند شرکت نیازمند تأیید مستقل مدیر سامانه است."
                        )
                    elif self.exception_approved_by_id == self.user_id:
                        errors["exception_approved_by"] = (
                            "مدیر سامانه نمی‌تواند استثنای چندشرکتی مربوط به انتصاب خودش را تأیید کند."
                        )
                    else:
                        from accounts.access import has_role
                        if not has_role(
                            self.exception_approved_by,
                            self.Role.SYSTEM_ADMIN,
                        ):
                            errors["exception_approved_by"] = (
                                "تأیید استثنای چندشرکتی فقط توسط مدیر سامانه فعال مجاز است."
                            )

                # A normal company representative must be an employee or a
                # registered dependent of that company for the full appointment
                # period. The approved multi-company exception is the only
                # cross-company bypass and remains explicitly time/reason bound.
                if not has_other_company_overlap and self.user_id and self.company_id:
                    from organizations.models import (
                        Person,
                        PersonEmployment,
                        PersonRelationship,
                    )
                    linked_person = Person.objects.filter(user_id=self.user_id).select_related(
                        "employee"
                    ).first()
                    if linked_person:
                        if not linked_person.is_active:
                            errors["user"] = (
                                "شخص غیرفعال نمی‌تواند نماینده فعال شرکت باشد."
                            )
                        if (
                            linked_person.relationship != Person.Relationship.EMPLOYEE
                            and not linked_person.employee_id
                        ):
                            errors["user"] = (
                                "نماینده‌ای که بیمه‌شده اصلی نیست باید به رابطه تحت تکفلِ کارمند اصلی متصل باشد."
                            )
                        primary_employee = linked_person.employee if linked_person.employee_id else linked_person
                        if not primary_employee.is_active:
                            errors["company"] = (
                                "بیمه‌شده اصلی غیرفعال نمی‌تواند مبنای نمایندگی فرد تحت تکفل باشد."
                            )
                        assignment_end = self.valid_until or date.max
                        if linked_person.employee_id:
                            active_relationship = PersonRelationship.objects.filter(
                                dependent_person_id=linked_person.pk,
                                primary_person_id=primary_employee.pk,
                                relationship_type=linked_person.relationship,
                                status=PersonRelationship.Status.ACTIVE,
                            ).filter(
                                models.Q(valid_from__isnull=True)
                                | models.Q(valid_from__lte=self.valid_from)
                            ).filter(
                                models.Q(valid_until__isnull=True)
                                | models.Q(valid_until__gte=assignment_end)
                            ).exists()
                            if not active_relationship:
                                errors["user"] = (
                                    "نماینده تحت تکفل باید در تمام بازه انتصاب، رابطه معتبر و فعال با بیمه‌شده اصلی داشته باشد."
                                )

                        employment_rows = PersonEmployment.objects.filter(person_id=primary_employee.pk)
                        if employment_rows.exists():
                            employment_covers_assignment = employment_rows.filter(
                                company_id=self.company_id,
                                status=PersonEmployment.Status.ACTIVE,
                            ).filter(
                                models.Q(valid_from__isnull=True)
                                | models.Q(valid_from__lte=self.valid_from)
                            ).filter(
                                models.Q(valid_until__isnull=True)
                                | models.Q(valid_until__gte=assignment_end)
                            ).exists()
                            if not employment_covers_assignment:
                                errors["company"] = (
                                    "اعتبار نمایندگی باید به‌طور کامل داخل سابقه اشتغال فعال بیمه‌شده اصلی در همان شرکت باشد."
                                )
                        elif primary_employee.company_id != self.company_id:
                            errors["company"] = (
                                "نماینده باید کارمند یا فرد تحت تکفلِ کارمند همان شرکت باشد."
                            )
                    elif self.user.company_id != self.company_id:
                        errors["company"] = (
                            "برای انتصاب نماینده، سابقه شخص/اشتغال همان شرکت یا پیوند سازمانی معتبر حساب کاربری الزامی است."
                        )
        elif self.role == self.Role.INSURER_REP:
            if not self.insurer_id:
                errors["insurer"] = "نماینده بیمه‌گر باید به یک شرکت بیمه مشخص متصل باشد."
            if self.company_id:
                errors["company"] = "انتصاب نماینده بیمه‌گر نمی‌تواند شرکت تابعه داشته باشد."
        elif self.role == self.Role.INSURANCE_SPECIALIST and self.is_active and not self.line_code:
            errors["line_code"] = "کارشناس فعال باید حداقل به یک رشته بیمه‌ای مشخص منتسب باشد."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if self.role == self.Role.DEPARTMENT_HEAD:
                OrganizationalUnit.objects.select_for_update().filter(
                    code="insurance-department"
                ).only("pk").first()
            else:
                lock_unit_id = self.organizational_unit_id
                if not lock_unit_id and self.position_id:
                    lock_unit_id = self.position.unit_id
                if lock_unit_id:
                    OrganizationalUnit.objects.select_for_update().filter(
                        pk=lock_unit_id
                    ).only("pk").first()
            if self.position_id:
                OrganizationalPosition.objects.select_for_update().filter(
                    pk=self.position_id
                ).only("pk").first()
            if self.role == self.Role.SUBSIDIARY_REP:
                User.objects.select_for_update().filter(pk=self.user_id).only("pk").first()
                if self.company_id:
                    company_model = self._meta.get_field("company").remote_field.model
                    company_model.objects.select_for_update().filter(
                        pk=self.company_id
                    ).only("pk").first()

            self.full_clean()
            result = super().save(*args, **kwargs)
            if self.role in {self.Role.SYSTEM_ADMIN, self.Role.DEPARTMENT_HEAD}:
                # is_staff is only Django's technical gate. Set it for any
                # scheduled global appointment; RestrictAdminAccessMiddleware
                # still checks the time-valid business role on every request.
                has_global_appointment = RoleAssignment.objects.filter(
                    user_id=self.user_id,
                    role__in={self.Role.SYSTEM_ADMIN, self.Role.DEPARTMENT_HEAD},
                    is_active=True,
                ).exists()
                if has_global_appointment:
                    User.objects.filter(pk=self.user_id, is_staff=False).update(is_staff=True)
            return result

    def delete(self, *args, **kwargs):
        raise ValidationError(
            "سوابق انتصاب دسترسی حذف نمی‌شوند؛ دسترسی را با پایان اعتبار یا غیرفعال‌سازی خاتمه دهید."
        )

    def is_valid_on(self, on_date=None):
        on_date = on_date or timezone.localdate()
        return (
            self.is_active
            and self.valid_from <= on_date
            and (self.valid_until is None or self.valid_until >= on_date)
        )

    def __str__(self):
        scope = self.company or self.insurer or self.organizational_unit or "سراسری"
        return f"{self.get_role_display()} — {self.user} — {scope}"


class PositionAssignment(models.Model):
    """Time-bounded position in the insurance department hierarchy."""

    objects = ProtectedAuthorizationAssignmentQuerySet.as_manager()

    user = models.ForeignKey("accounts.User", on_delete=models.PROTECT, related_name="position_assignments")
    unit = models.ForeignKey(OrganizationalUnit, on_delete=models.PROTECT, related_name="position_assignments")
    position = models.ForeignKey(OrganizationalPosition, on_delete=models.PROTECT, related_name="assignments")
    line_code = models.CharField("رشته بیمه", max_length=40, blank=True)
    valid_from = models.DateField("اعتبار از", default=timezone.localdate)
    valid_until = models.DateField("اعتبار تا", null=True, blank=True)
    is_active = models.BooleanField("فعال", default=True)
    reason = models.TextField("دلیل انتصاب", blank=True)
    granted_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.PROTECT,
        related_name="granted_position_assignments",
    )
    approved_by = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.PROTECT,
        related_name="approved_position_assignments",
    )
    created_at = models.DateTimeField("ایجاد", auto_now_add=True)

    class Meta:
        ordering = ("unit_id", "position__level", "user_id")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=models.F("valid_from")),
                name="position_assignment_valid_dates",
            ),
        ]
        verbose_name = "انتصاب سمت"
        verbose_name_plural = "انتصاب سمت‌ها"

    def clean(self):
        super().clean()
        errors = {}
        if self.is_active and self.user_id and not self.user.is_active:
            errors["user"] = "حساب غیرفعال نمی‌تواند انتصاب سمت فعال داشته باشد."
        if self.valid_until and self.valid_until < self.valid_from:
            errors["valid_until"] = "پایان اعتبار نمی‌تواند قبل از شروع باشد."
        if self.position_id and self.unit_id and self.position.unit_id != self.unit_id:
            errors["position"] = "سمت انتخاب‌شده متعلق به واحد سازمانی دیگری است."
        if self.is_active and self.unit_id and not self.unit.is_active:
            errors["unit"] = "انتصاب فعال به واحد سازمانی غیرفعال مجاز نیست."
        if self.is_active and self.position_id and not self.position.is_active:
            errors["position"] = "انتصاب فعال به سمت غیرفعال مجاز نیست."
        if self.position_id:
            position = self.position
            expected_line = position.code.split("-", 1)[0]
            line_codes = {"health", "life", "liability", "fire", "third_party", "body"}
            if position.code == "department-head":
                if self.line_code:
                    errors["line_code"] = "رئیس کل اداره بیمه نباید به یک رشته خاص محدود شود."
            elif expected_line in line_codes and self.line_code != expected_line:
                errors["line_code"] = "رشته انتصاب با رشته تعریف‌شده برای این سمت یکسان نیست."
        if self.is_active and self.position_id and self.user_id and self.valid_from:
            overlapping = type(self)._base_manager.filter(
                position_id=self.position_id,
                is_active=True,
                valid_from__lte=self.valid_until or date.max,
            ).filter(
                models.Q(valid_until__isnull=True)
                | models.Q(valid_until__gte=self.valid_from)
            ).exclude(pk=self.pk)
            if overlapping.filter(user_id=self.user_id).exists():
                errors["position"] = "برای این شخص در بازه انتخاب‌شده، انتصاب فعال به همین سمت از قبل ثبت شده است."
            elif not self.position.allow_multiple_holders:
                incumbent = overlapping.select_related("user").first()
                if incumbent:
                    incumbent_name = incumbent.user.get_full_name() or incumbent.user.username
                    errors["position"] = (
                        f"این سمت تک‌متصدی است و در بازه انتخاب‌شده قبلاً به «{incumbent_name}» واگذار شده است. "
                        "ابتدا انتصاب قبلی را با ثبت پایان اعتبار خاتمه دهید."
                    )
                if RoleAssignment._base_manager.filter(
                    position_id=self.position_id,
                    is_active=True,
                    valid_from__lte=self.valid_until or date.max,
                ).filter(
                    models.Q(valid_until__isnull=True)
                    | models.Q(valid_until__gte=self.valid_from)
                ).exists():
                    errors["position"] = "این سمت در بازه انتخاب‌شده از طریق دسترسی سازمانی به شخص دیگری واگذار شده است."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if self.user_id:
                User.objects.select_for_update().filter(pk=self.user_id).only("pk").first()
            if self.unit_id:
                OrganizationalUnit.objects.select_for_update().filter(pk=self.unit_id).only("pk").first()
            if self.position_id:
                OrganizationalPosition.objects.select_for_update().filter(pk=self.position_id).only("pk").first()
            self.full_clean()
            return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            "سوابق انتصاب سمت حذف نمی‌شوند؛ دسترسی را با پایان اعتبار یا غیرفعال‌سازی خاتمه دهید."
        )

    def __str__(self):
        return f"{self.user} — {self.position}"



class ImmutableUserNotificationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("اعلان‌های کاربر فقط از مسیر علامت‌گذاری به‌عنوان خوانده‌شده تغییر می‌کنند.")

    def delete(self):
        raise ValidationError("سوابق اعلان حذف نمی‌شوند.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("ویرایش گروهی اعلان‌ها مجاز نیست.")

    def bulk_create(self, objs, **kwargs):
        raise ValidationError("ثبت گروهی اعلان‌ها مجاز نیست.")


class UserNotification(models.Model):
    objects = ImmutableUserNotificationQuerySet.as_manager()

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="notifications",
        verbose_name="دریافت‌کننده",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="notifications_created",
        verbose_name="ثبت‌کننده رویداد",
    )
    title = models.CharField("عنوان", max_length=180)
    body = models.TextField("متن اعلان", max_length=2000)
    target_url = models.CharField("نشانی داخلی مقصد", max_length=255, blank=True)
    read_at = models.DateTimeField("زمان مشاهده", null=True, blank=True)
    created_at = models.DateTimeField("زمان ایجاد", auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        indexes = [
            models.Index(fields=("recipient", "read_at", "created_at"), name="user_notice_unread"),
        ]
        verbose_name = "اعلان کاربر"
        verbose_name_plural = "اعلان‌های کاربران"

    def clean(self):
        super().clean()
        if self.target_url and (
            not self.target_url.startswith("/")
            or self.target_url.startswith("//")
            or not url_has_allowed_host_and_scheme(
                self.target_url,
                allowed_hosts=set(),
            )
        ):
            raise ValidationError({"target_url": "مقصد اعلان باید یک مسیر داخلی معتبر باشد."})

    def save(self, *args, **kwargs):
        if self.pk:
            update_fields = set(kwargs.get("update_fields") or ())
            if not update_fields or not update_fields.issubset({"read_at"}):
                raise ValidationError("اعلان پس از ثبت قابل ویرایش نیست.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("اعلان‌های ثبت‌شده حذف نمی‌شوند.")

    def mark_read(self, *, user):
        if self.recipient_id != user.pk:
            raise ValidationError("این اعلان متعلق به حساب کاربری شما نیست.")
        if self.read_at is None:
            self.read_at = timezone.now()
            self.save(update_fields=["read_at"])

    @property
    def is_read(self):
        return self.read_at is not None

    def __str__(self):
        return f"{self.recipient} — {self.title}"


class AppointmentProposal(models.Model):
    """Immutable proposal; business access is granted only after department-head approval."""

    objects = ProtectedAuthorizationAssignmentQuerySet.as_manager()

    class Operation(models.TextChoices):
        ASSIGN = "assign", "انتصاب جدید"
        CHANGE = "change", "تغییر یا تمدید"
        END = "end", "خاتمه انتصاب"

    class Status(models.TextChoices):
        PENDING = "pending", "در انتظار تأیید"
        APPROVED = "approved", "تأیید و اجرا شده"
        REJECTED = "rejected", "رد شده"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="appointment_proposals",
    )
    person = models.ForeignKey(
        "organizations.Person", null=True, blank=True, on_delete=models.PROTECT,
        related_name="appointment_proposals",
    )
    operation = models.CharField(max_length=12, choices=Operation.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    role = models.CharField(max_length=32, choices=RoleAssignment.Role.choices, blank=True)
    company = models.ForeignKey(
        "organizations.Company", null=True, blank=True, on_delete=models.PROTECT,
        related_name="appointment_proposals",
    )
    insurer = models.ForeignKey(
        "insurance.Insurer", null=True, blank=True, on_delete=models.PROTECT,
        related_name="appointment_proposals",
    )
    organizational_unit = models.ForeignKey(
        OrganizationalUnit, null=True, blank=True, on_delete=models.PROTECT,
        related_name="appointment_proposals",
    )
    position = models.ForeignKey(
        OrganizationalPosition, null=True, blank=True, on_delete=models.PROTECT,
        related_name="appointment_proposals",
    )
    line_code = models.CharField(max_length=40, blank=True)
    valid_from = models.DateField(default=timezone.localdate)
    valid_until = models.DateField(null=True, blank=True)
    reason = models.TextField()
    target_role_assignment = models.ForeignKey(
        RoleAssignment, null=True, blank=True, on_delete=models.PROTECT,
        related_name="replacement_proposals",
    )
    target_position_assignment = models.ForeignKey(
        PositionAssignment, null=True, blank=True, on_delete=models.PROTECT,
        related_name="replacement_proposals",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="requested_appointment_proposals",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name="reviewed_appointment_proposals",
    )
    exception_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name="approved_appointment_exceptions",
    )
    applied_role_assignment = models.ForeignKey(
        RoleAssignment, null=True, blank=True, on_delete=models.PROTECT,
        related_name="source_appointment_proposals",
    )
    applied_position_assignment = models.ForeignKey(
        PositionAssignment, null=True, blank=True, on_delete=models.PROTECT,
        related_name="source_appointment_proposals",
    )
    review_note = models.TextField(blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    bootstrap_approved_by_system_admin = models.BooleanField(default=False, help_text="فقط برای تعیین نخستین رئیس اداره در نبود رئیس فعال؛ با ثبت ممیزی مدیر سامانه.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("status", "-created_at", "-pk")
        indexes = [
            models.Index(fields=("status", "created_at"), name="appt_proposal_status_time"),
            models.Index(fields=("user", "status"), name="appt_proposal_user_status"),
        ]
        verbose_name = "پیشنهاد انتصاب"
        verbose_name_plural = "پیشنهادهای انتصاب"

    def clean(self):
        super().clean()
        errors = {}
        if self.valid_until and self.valid_until < self.valid_from:
            errors["valid_until"] = "پایان اعتبار نمی‌تواند قبل از شروع باشد."
        if len((self.reason or "").strip()) < 5:
            errors["reason"] = "دلیل پیشنهاد باید حداقل پنج نویسه داشته باشد."
        if self.user_id and not self.user.is_active:
            errors["user"] = "حساب غیرفعال نمی‌تواند موضوع انتصاب باشد."
        if self.person_id and self.person.user_id and self.person.user_id != self.user_id:
            errors["person"] = "شخص انتخاب‌شده به حساب کاربری دیگری متصل است."
        if self.operation == self.Operation.END:
            if bool(self.target_role_assignment_id) == bool(self.target_position_assignment_id):
                errors["operation"] = "برای خاتمه دقیقاً یک انتصاب هدف باید انتخاب شود."
            if self.target_role_assignment_id and (
                self.target_role_assignment.user_id != self.user_id
                or self.target_role_assignment.role in {
                    RoleAssignment.Role.INSURED_PERSON,
                    RoleAssignment.Role.INSURANCE_SPECIALIST,
                    RoleAssignment.Role.DEPARTMENT_HEAD,
                }
                or (self.status == self.Status.PENDING and not self.target_role_assignment.is_active)
            ):
                errors["target_role_assignment"] = "این نقش از مسیر مستقل سمت داخلی/بیمه‌شده مدیریت می‌شود یا انتصاب هدف معتبر نیست."
            if self.target_position_assignment_id and (
                self.target_position_assignment.user_id != self.user_id
                or (self.status == self.Status.PENDING and not self.target_position_assignment.is_active)
            ):
                errors["target_position_assignment"] = "سمت هدف فعال یا متعلق به همین حساب نیست."
            target_start = (
                self.target_role_assignment.valid_from if self.target_role_assignment_id
                else self.target_position_assignment.valid_from if self.target_position_assignment_id
                else None
            )
            if self.status == self.Status.PENDING and target_start and self.valid_from <= target_start:
                errors["valid_from"] = "تاریخ اثر خاتمه باید بعد از شروع انتصاب هدف باشد."
        else:
            if self.operation == self.Operation.ASSIGN and (
                self.target_role_assignment_id or self.target_position_assignment_id
            ):
                errors["operation"] = "برای انتصاب جدید، انتصاب هدف انتخاب نکنید."
            if self.operation == self.Operation.CHANGE and (
                bool(self.target_role_assignment_id) == bool(self.target_position_assignment_id)
            ):
                errors["operation"] = "برای تغییر دقیقاً یک انتصاب هدف باید انتخاب شود."
            if self.target_role_assignment_id and (
                self.target_role_assignment.user_id != self.user_id
                or self.target_role_assignment.role in {
                    RoleAssignment.Role.INSURED_PERSON,
                    RoleAssignment.Role.INSURANCE_SPECIALIST,
                    RoleAssignment.Role.DEPARTMENT_HEAD,
                }
                or (self.status == self.Status.PENDING and not self.target_role_assignment.is_active)
            ):
                errors["target_role_assignment"] = "این نقش از مسیر مستقل سمت داخلی/بیمه‌شده مدیریت می‌شود یا انتصاب هدف معتبر نیست."
            if self.target_position_assignment_id and (self.target_position_assignment.user_id != self.user_id or (self.status == self.Status.PENDING and not self.target_position_assignment.is_active)):
                errors["target_position_assignment"] = "انتصاب هدف متعلق به حساب دیگری است."
            if self.operation == self.Operation.CHANGE:
                target_start = (
                    self.target_role_assignment.valid_from if self.target_role_assignment_id
                    else self.target_position_assignment.valid_from if self.target_position_assignment_id
                    else None
                )
                target_end = (
                    self.target_role_assignment.valid_until if self.target_role_assignment_id
                    else self.target_position_assignment.valid_until if self.target_position_assignment_id
                    else None
                )
                if self.status == self.Status.PENDING and target_start and self.valid_from <= target_start:
                    errors["valid_from"] = "تاریخ اثر تغییر باید بعد از شروع انتصاب فعلی باشد."
                if self.status == self.Status.PENDING and target_end and self.valid_from > target_end:
                    errors["valid_from"] = "تاریخ اثر تغییر خارج از بازه انتصاب فعلی است."
            if self.position_id:
                if not self.person_id:
                    errors["person"] = "برای انتصاب سمت داخلی، انتخاب شخص از فهرست بیمه‌شدگان الزامی است."
                if self.role:
                    errors["role"] = "نقش سمت داخلی از روی سمت سازمانی تعیین می‌شود."
                if self.company_id or self.insurer_id:
                    errors["position"] = "سمت داخلی به شرکت یا بیمه‌گر محدود نمی‌شود."
                if self.position.unit_id != self.organizational_unit_id:
                    errors["organizational_unit"] = "واحد با واحد تعریف‌شده برای سمت یکسان نیست."
            else:
                if self.person_id:
                    errors["person"] = "برای نقش‌های عملیاتی، حساب کاربری مقصد را انتخاب کنید."
                if self.role not in {
                    RoleAssignment.Role.SYSTEM_ADMIN,
                    RoleAssignment.Role.SUBSIDIARY_REP,
                    RoleAssignment.Role.INSURER_REP,
                }:
                    errors["role"] = "نقش انتخاب‌شده از مسیر پیشنهاد نقش قابل انتصاب نیست."
                if self.role == RoleAssignment.Role.SUBSIDIARY_REP:
                    if not self.company_id or self.insurer_id or self.organizational_unit_id:
                        errors["company"] = "نماینده شرکت فقط با شرکت و رشته مشخص تعریف می‌شود."
                elif self.role == RoleAssignment.Role.INSURER_REP:
                    if not self.insurer_id or self.company_id or self.organizational_unit_id:
                        errors["insurer"] = "نماینده بیمه‌گر فقط با شرکت بیمه‌گر تعریف می‌شود."
                elif self.role == RoleAssignment.Role.SYSTEM_ADMIN:
                    if self.company_id or self.insurer_id or self.organizational_unit_id or self.position_id or self.line_code:
                        errors["role"] = "نقش مدیر سامانه سراسری است و دامنه محدود ندارد."
        if self.status == self.Status.PENDING:
            if self.reviewed_by_id or self.reviewed_at or self.applied_role_assignment_id or self.applied_position_assignment_id:
                errors["status"] = "پیشنهاد در انتظار بررسی نباید اطلاعات اجرا یا بازبینی داشته باشد."
        else:
            if not self.reviewed_by_id or not self.reviewed_at:
                errors["reviewed_by"] = "برای پیشنهاد بررسی‌شده، بازبین و زمان بررسی الزامی است."
            if self.reviewed_by_id in {self.requested_by_id, self.user_id}:
                is_valid_initial_head_bootstrap = (
                    self.bootstrap_approved_by_system_admin
                    and self.position_id
                    and self.position.code == "department-head"
                    and self.reviewed_by_id == self.requested_by_id
                    and self.requested_by.role_assignments.filter(
                        role=RoleAssignment.Role.SYSTEM_ADMIN, is_active=True,
                    ).exists()
                )
                if not is_valid_initial_head_bootstrap:
                    errors["reviewed_by"] = "ثبت‌کننده یا صاحب انتصاب نمی‌تواند پیشنهاد را بررسی کند."
        if self.status == self.Status.REJECTED:
            if len((self.review_note or "").strip()) < 5:
                errors["review_note"] = "برای رد پیشنهاد، ثبت دلیل حداقل پنج نویسه‌ای الزامی است."
            if self.applied_role_assignment_id or self.applied_position_assignment_id:
                errors["status"] = "پیشنهاد ردشده نباید هیچ انتصابی ایجاد کرده باشد."
        if self.status == self.Status.APPROVED:
            if self.operation == self.Operation.END:
                if self.target_position_assignment_id and self.applied_position_assignment_id != self.target_position_assignment_id:
                    errors["applied_position_assignment"] = "سابقه سمت خاتمه‌یافته باید به پیشنهاد متصل باشد."
                if self.target_role_assignment_id and self.applied_role_assignment_id != self.target_role_assignment_id:
                    errors["applied_role_assignment"] = "سابقه نقش خاتمه‌یافته باید به پیشنهاد متصل باشد."
            elif self.position_id and (not self.applied_position_assignment_id or not self.applied_role_assignment_id):
                errors["applied_position_assignment"] = "اجرای پیشنهاد سمت داخلی باید سابقه سمت و دسترسی متناظر ایجاد کند."
            elif not self.position_id and not self.applied_role_assignment_id:
                errors["applied_role_assignment"] = "اجرای پیشنهاد نقش باید سابقه دسترسی ایجاد کند."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk:
            previous = type(self)._base_manager.get(pk=self.pk)
            if previous.status != self.Status.PENDING:
                raise ValidationError("پیشنهاد بررسی‌شده قابل ویرایش نیست.")
            if self.status == self.Status.PENDING:
                raise ValidationError("جزئیات پیشنهاد پس از ثبت قابل ویرایش نیست؛ فقط نتیجه بررسی قابل ثبت است.")
            if self.status not in {self.Status.APPROVED, self.Status.REJECTED}:
                raise ValidationError("وضعیت پیشنهاد فقط از انتظار بررسی به تأیید یا رد تغییر می‌کند.")
            immutable_fields = (
                "user_id", "person_id", "operation", "role", "company_id",
                "insurer_id", "organizational_unit_id", "position_id",
                "line_code", "valid_from", "valid_until", "reason",
                "target_role_assignment_id", "target_position_assignment_id",
                "requested_by_id", "exception_approved_by_id",
            )
            if any(getattr(previous, field) != getattr(self, field) for field in immutable_fields):
                raise ValidationError("جزئیات پیشنهاد پس از ثبت قابل تغییر نیست؛ پیشنهاد جدید ثبت کنید.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("سوابق پیشنهاد انتصاب حذف نمی‌شوند.")

    def __str__(self):
        return f"{self.get_operation_display()} — {self.user} — {self.get_status_display()}"
