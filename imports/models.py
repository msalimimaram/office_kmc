from django.db import models
from django.conf import settings


class ImportBatch(models.Model):
    class Status(models.TextChoices):
        UPLOADED = "uploaded", "بارگذاری‌شده"
        VALIDATED = "validated", "اعتبارسنجی‌شده و در انتظار تأیید"
        PROCESSING = "processing", "در حال ثبت گروهی"
        PROCESSED = "processed", "تأیید و پردازش‌شده"
        FAILED = "failed", "ناموفق"

    batch_number = models.CharField("شماره عملیات", max_length=40, unique=True)
    source_type = models.CharField("نوع داده", max_length=50, default="claims")
    file = models.FileField("فایل اکسل", upload_to="imports/")
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    status = models.CharField("وضعیت", max_length=16, choices=Status.choices, default=Status.UPLOADED)
    total_rows = models.PositiveIntegerField(default=0)
    valid_rows = models.PositiveIntegerField(default=0)
    invalid_rows = models.PositiveIntegerField(default=0)
    result_report = models.TextField("گزارش نتیجه", blank=True)
    error_rows = models.JSONField("ردیف‌های دارای خطا", default=list, blank=True)
    preview_data = models.JSONField("داده موقت پیش‌نمایش", default=list, blank=True)
    column_mapping = models.JSONField("نگاشت ستون‌های اکسل", default=dict, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="reviewed_import_batches")
    reviewed_at = models.DateTimeField("زمان تأیید", null=True, blank=True)
    review_note = models.TextField("یادداشت بررسی", blank=True)
    processing_phase = models.CharField("مرحله ثبت", max_length=20, blank=True)
    processing_cursor = models.PositiveIntegerField("موقعیت پردازش", default=0)
    processing_completed_rows = models.PositiveIntegerField("ردیف‌های پردازش‌شده", default=0)
    created_at = models.DateTimeField(auto_now_add=True)


class ImmutableInsuredRosterQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("سوابق نسخه‌ای فهرست بیمه‌شدگان قابل بازنویسی نیستند.")

    def delete(self):
        from django.core.exceptions import ValidationError
        raise ValidationError("سوابق نسخه‌ای فهرست بیمه‌شدگان قابل حذف نیستند.")

    def bulk_create(self, objs, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("ثبت گروهی مستقیم نسخه‌ها مجاز نیست؛ هر نسخه باید اعتبارسنجی شود.")

    def bulk_update(self, objs, fields, batch_size=None):
        from django.core.exceptions import ValidationError
        raise ValidationError("ویرایش گروهی نسخه‌های بیمه‌شدگان مجاز نیست.")


class InsuredRosterRecord(models.Model):
    """Append-only source and coverage snapshot for every imported roster row."""

    objects = ImmutableInsuredRosterQuerySet.as_manager()

    person = models.ForeignKey(
        "organizations.Person", on_delete=models.PROTECT,
        related_name="insured_roster_versions",
    )
    company = models.ForeignKey(
        "organizations.Company", on_delete=models.PROTECT,
        related_name="insured_roster_records",
    )
    batch = models.ForeignKey(
        ImportBatch, on_delete=models.PROTECT,
        related_name="insured_roster_records",
    )
    version = models.PositiveIntegerField()
    source_row = models.PositiveIntegerField()
    member_code = models.CharField(max_length=50, blank=True, db_index=True)
    primary_member_code = models.CharField(max_length=50, blank=True, db_index=True)
    policy_number = models.CharField(max_length=100, blank=True, db_index=True)
    endorsement_number = models.CharField(max_length=80, blank=True)
    coverage_start = models.DateField(null=True, blank=True)
    coverage_end = models.DateField(null=True, blank=True)
    premium_amount = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    source_data = models.JSONField(default=dict)
    person_before = models.JSONField(default=dict, blank=True)
    person_after = models.JSONField(default=dict)
    changes = models.JSONField(default=dict, blank=True)
    approved_fields = models.JSONField(default=list, blank=True)
    rejected_fields = models.JSONField(default=list, blank=True)
    imported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="imported_insured_roster_records",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="approved_insured_roster_records",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("person_id", "version")
        constraints = [
            models.UniqueConstraint(
                fields=("person", "version"),
                name="insured_roster_person_version_uniq",
            ),
            models.UniqueConstraint(
                fields=("batch", "source_row"),
                name="insured_roster_batch_row_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(coverage_end__isnull=True)
                | models.Q(coverage_start__isnull=True)
                | models.Q(coverage_end__gte=models.F("coverage_start")),
                name="insured_roster_coverage_dates_ordered",
            ),
        ]
        indexes = [
            models.Index(fields=("person", "created_at"), name="insured_roster_person_time"),
            models.Index(fields=("company", "policy_number"), name="insured_roster_company_policy"),
        ]
        verbose_name = "نسخه فهرست بیمه‌شده و پوشش"
        verbose_name_plural = "نسخه‌های فهرست بیمه‌شدگان و پوشش"

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if self.pk:
            raise ValidationError("نسخه ثبت‌شده فهرست بیمه‌شدگان غیرقابل بازنویسی است.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError("نسخه ثبت‌شده فهرست بیمه‌شدگان غیرقابل حذف است.")

    def __str__(self):
        return f"{self.person_id} — نسخه {self.version} — {self.policy_number}"
