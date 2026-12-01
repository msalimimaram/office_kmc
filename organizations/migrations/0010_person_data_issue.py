from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import re


def create_existing_person_data_issues(apps, schema_editor):
    Person = apps.get_model("organizations", "Person")
    Issue = apps.get_model("organizations", "PersonDataIssue")
    pending = []
    digit_translation = str.maketrans(
        "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"
    )
    for person in Person.objects.filter(is_active=True).only(
        "id", "birth_date", "mobile", "iban", "relationship", "employee_id"
    ).iterator(chunk_size=2000):
        missing = []
        if not person.birth_date:
            missing.append("birth_date")
        if person.relationship == "employee" and not person.employee_id:
            mobile = "".join(
                char for char in str(person.mobile or "").translate(digit_translation)
                if char in "0123456789"
            )
            if len(mobile) != 11 or not mobile.startswith("09"):
                missing.append("mobile")
            iban = str(person.iban or "").translate(digit_translation).replace(" ", "").upper()
            valid_iban = bool(re.fullmatch(r"IR[0-9]{24}", iban))
            if valid_iban:
                rearranged = iban[4:] + iban[:4]
                numeric = "".join(
                    str(ord(char) - 55) if char.isalpha() else char
                    for char in rearranged
                )
                remainder = 0
                for digit in numeric:
                    remainder = (remainder * 10 + int(digit)) % 97
                valid_iban = remainder == 1
            if not valid_iban:
                missing.append("iban")
        for field_name in missing:
            pending.append(Issue(
                person_id=person.pk,
                field_name=field_name,
                status="open",
                source_reference="migration-0010-existing-person-records",
                previous_value=str(getattr(person, field_name) or ""),
            ))
        if len(pending) >= 1000:
            Issue.objects.bulk_create(pending, batch_size=1000)
            pending = []
    if pending:
        Issue.objects.bulk_create(pending, batch_size=1000)


class Migration(migrations.Migration):
    dependencies = [
        ("organizations", "0009_company_policyholder_code"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PersonDataIssue",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("field_name", models.CharField(choices=[("birth_date", "تاریخ تولد"), ("mobile", "شماره همراه"), ("iban", "شماره شبا")], max_length=24, verbose_name="فیلد ناقص")),
                ("status", models.CharField(choices=[("open", "جدید و ارجاع‌نشده"), ("assigned", "ارجاع‌شده و در انتظار تکمیل"), ("resolved", "تکمیل‌شده")], default="open", max_length=16, verbose_name="وضعیت")),
                ("assigned_at", models.DateTimeField(blank=True, null=True, verbose_name="زمان ارجاع")),
                ("source_reference", models.CharField(blank=True, max_length=160, verbose_name="مرجع شناسایی نقص")),
                ("previous_value", models.TextField(blank=True, verbose_name="مقدار پیش از اصلاح")),
                ("resolved_value", models.TextField(blank=True, verbose_name="مقدار تأییدشده")),
                ("resolved_at", models.DateTimeField(blank=True, null=True, verbose_name="زمان تکمیل")),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="زمان شناسایی")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="آخرین تغییر")),
                ("assigned_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="assigned_person_data_issues_by_me", to=settings.AUTH_USER_MODEL, verbose_name="ارجاع‌دهنده")),
                ("assigned_to", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="assigned_person_data_issues", to=settings.AUTH_USER_MODEL, verbose_name="مسئول رسیدگی")),
                ("person", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="data_issues", to="organizations.person", verbose_name="بیمه‌شده")),
                ("resolved_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="resolved_person_data_issues", to=settings.AUTH_USER_MODEL, verbose_name="اصلاح‌کننده")),
            ],
            options={
                "verbose_name": "نقص اطلاعات بیمه‌شده",
                "verbose_name_plural": "نواقص اطلاعات بیمه‌شدگان",
                "ordering": ("status", "created_at", "pk"),
            },
        ),
        migrations.AddConstraint(
            model_name="persondataissue",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ["open", "assigned"])),
                fields=("person", "field_name"),
                name="uniq_open_person_data_issue_field",
            ),
        ),
        migrations.AddIndex(
            model_name="persondataissue",
            index=models.Index(
                fields=["status", "assigned_to", "created_at"],
                name="person_issue_assignee",
            ),
        ),
        migrations.AddIndex(
            model_name="persondataissue",
            index=models.Index(
                fields=["person", "status"],
                name="person_issue_person_state",
            ),
        ),
        migrations.RunPython(create_existing_person_data_issues, migrations.RunPython.noop),
    ]
