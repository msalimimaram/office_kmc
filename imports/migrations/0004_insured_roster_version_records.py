from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("imports", "0003_importbatch_column_mapping"),
        ("organizations", "0008_person_insured_roster_fields"),
        ("accounts", "0007_position_holder_capacity_and_catalog"),
    ]

    operations = [
        migrations.CreateModel(
            name="InsuredRosterRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("version", models.PositiveIntegerField()),
                ("source_row", models.PositiveIntegerField()),
                ("member_code", models.CharField(blank=True, db_index=True, max_length=50)),
                ("primary_member_code", models.CharField(blank=True, db_index=True, max_length=50)),
                ("policy_number", models.CharField(blank=True, db_index=True, max_length=100)),
                ("endorsement_number", models.CharField(blank=True, max_length=80)),
                ("coverage_start", models.DateField(blank=True, null=True)),
                ("coverage_end", models.DateField(blank=True, null=True)),
                ("premium_amount", models.DecimalField(decimal_places=2, default=0, max_digits=16)),
                ("source_data", models.JSONField(default=dict)),
                ("person_before", models.JSONField(default=dict)),
                ("person_after", models.JSONField(default=dict)),
                ("changes", models.JSONField(default=dict)),
                ("approved_fields", models.JSONField(default=list)),
                ("rejected_fields", models.JSONField(default=list)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("approved_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="approved_insured_roster_records", to=settings.AUTH_USER_MODEL)),
                ("batch", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="insured_roster_records", to="imports.importbatch")),
                ("company", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="insured_roster_records", to="organizations.company")),
                ("imported_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="imported_insured_roster_records", to=settings.AUTH_USER_MODEL)),
                ("person", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="insured_roster_versions", to="organizations.person")),
            ],
            options={
                "verbose_name": "نسخه فهرست بیمه‌شده و پوشش",
                "verbose_name_plural": "نسخه‌های فهرست بیمه‌شدگان و پوشش",
                "ordering": ("person_id", "version"),
            },
        ),
        migrations.AddConstraint(
            model_name="insuredrosterrecord",
            constraint=models.UniqueConstraint(fields=("person", "version"), name="insured_roster_person_version_uniq"),
        ),
        migrations.AddConstraint(
            model_name="insuredrosterrecord",
            constraint=models.UniqueConstraint(fields=("batch", "source_row"), name="insured_roster_batch_row_uniq"),
        ),
        migrations.AddConstraint(
            model_name="insuredrosterrecord",
            constraint=models.CheckConstraint(
                condition=models.Q(coverage_end__isnull=True) | models.Q(coverage_start__isnull=True) | models.Q(coverage_end__gte=models.F("coverage_start")),
                name="insured_roster_coverage_dates_ordered",
            ),
        ),
        migrations.AddIndex(
            model_name="insuredrosterrecord",
            index=models.Index(fields=["person", "created_at"], name="insured_roster_person_time"),
        ),
        migrations.AddIndex(
            model_name="insuredrosterrecord",
            index=models.Index(fields=["company", "policy_number"], name="insured_roster_company_policy"),
        ),
    ]
