from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("imports", "0006_importbatch_error_rows"),
    ]

    operations = [
        migrations.AlterField(
            model_name="importbatch",
            name="status",
            field=models.CharField(
                choices=[
                    ("uploaded", "بارگذاری‌شده"),
                    ("validated", "اعتبارسنجی‌شده و در انتظار تأیید"),
                    ("processing", "در حال ثبت گروهی"),
                    ("processed", "تأیید و پردازش‌شده"),
                    ("failed", "ناموفق"),
                ],
                default="uploaded",
                max_length=16,
                verbose_name="وضعیت",
            ),
        ),
        migrations.AddField(
            model_name="importbatch",
            name="processing_phase",
            field=models.CharField(blank=True, max_length=20, verbose_name="مرحله ثبت"),
        ),
        migrations.AddField(
            model_name="importbatch",
            name="processing_cursor",
            field=models.PositiveIntegerField(default=0, verbose_name="موقعیت پردازش"),
        ),
        migrations.AddField(
            model_name="importbatch",
            name="processing_completed_rows",
            field=models.PositiveIntegerField(default=0, verbose_name="ردیف‌های پردازش‌شده"),
        ),
    ]
