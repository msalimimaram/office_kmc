from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0007_position_holder_capacity_and_catalog"),
        ("organizations", "0008_person_insured_roster_fields"),
        ("insurance", "0005_one_unapplied_contract_change"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="roleassignment",
            name="exception_approved_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="approved_role_assignment_exceptions",
                to=settings.AUTH_USER_MODEL,
                verbose_name="تأییدکننده استثنای چندشرکتی",
            ),
        ),
        migrations.CreateModel(
            name="AppointmentProposal",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("operation", models.CharField(choices=[("assign", "انتصاب جدید"), ("change", "تغییر یا تمدید"), ("end", "خاتمه انتصاب")], max_length=12)),
                ("status", models.CharField(choices=[("pending", "در انتظار تأیید"), ("approved", "تأیید و اجرا شده"), ("rejected", "رد شده")], default="pending", max_length=12)),
                ("role", models.CharField(blank=True, choices=[("system_admin", "مدیر سامانه"), ("department_head", "رئیس اداره بیمه"), ("insurance_specialist", "کارشناس اداره بیمه"), ("subsidiary_rep", "نماینده شرکت"), ("insurer_representative", "نماینده شرکت بیمه‌گر"), ("insured_person", "بیمه‌شده اصلی")], max_length=32)),
                ("line_code", models.CharField(blank=True, max_length=40)),
                ("valid_from", models.DateField(default=django.utils.timezone.localdate)),
                ("valid_until", models.DateField(blank=True, null=True)),
                ("reason", models.TextField()),
                ("review_note", models.TextField(blank=True)),
                ("reviewed_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("applied_position_assignment", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="source_appointment_proposals", to="accounts.positionassignment")),
                ("applied_role_assignment", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="source_appointment_proposals", to="accounts.roleassignment")),
                ("company", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="appointment_proposals", to="organizations.company")),
                ("exception_approved_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="approved_appointment_exceptions", to=settings.AUTH_USER_MODEL)),
                ("insurer", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="appointment_proposals", to="insurance.insurer")),
                ("organizational_unit", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="appointment_proposals", to="accounts.organizationalunit")),
                ("person", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="appointment_proposals", to="organizations.person")),
                ("position", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="appointment_proposals", to="accounts.organizationalposition")),
                ("requested_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="requested_appointment_proposals", to=settings.AUTH_USER_MODEL)),
                ("reviewed_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="reviewed_appointment_proposals", to=settings.AUTH_USER_MODEL)),
                ("target_position_assignment", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="replacement_proposals", to="accounts.positionassignment")),
                ("target_role_assignment", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="replacement_proposals", to="accounts.roleassignment")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="appointment_proposals", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "verbose_name": "پیشنهاد انتصاب",
                "verbose_name_plural": "پیشنهادهای انتصاب",
                "ordering": ("status", "-created_at", "-pk"),
            },
        ),
        migrations.AddIndex(
            model_name="appointmentproposal",
            index=models.Index(fields=["status", "created_at"], name="appt_proposal_status_time"),
        ),
        migrations.AddIndex(
            model_name="appointmentproposal",
            index=models.Index(fields=["user", "status"], name="appt_proposal_user_status"),
        ),
    ]
