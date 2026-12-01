from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("organizations", "0008_person_insured_roster_fields")]

    operations = [
        migrations.AddField(
            model_name="company",
            name="policyholder_code",
            field=models.CharField(
                blank=True, db_index=True, max_length=50, null=True,
                unique=True, verbose_name="کد بیمه‌گذار در فایل بیمه‌گر",
            ),
        ),
        migrations.AddField(
            model_name="company",
            name="is_import_pending",
            field=models.BooleanField(
                default=False,
                verbose_name="در انتظار تأیید ایجاد از فهرست بیمه‌گر",
            ),
        ),
        migrations.AlterField(
            model_name="company",
            name="code",
            field=models.CharField(max_length=30, unique=True, verbose_name="کد داخلی شرکت"),
        ),
    ]
