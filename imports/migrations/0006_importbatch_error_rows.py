from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("imports", "0005_allow_empty_roster_audit_payloads"),
    ]

    operations = [
        migrations.AddField(
            model_name="importbatch",
            name="error_rows",
            field=models.JSONField(blank=True, default=list, verbose_name="ردیف‌های دارای خطا"),
        ),
    ]
