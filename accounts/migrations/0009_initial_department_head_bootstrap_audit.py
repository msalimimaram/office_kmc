from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0008_appointment_proposals_and_exception_approval"),
    ]

    operations = [
        migrations.AddField(
            model_name="appointmentproposal",
            name="bootstrap_approved_by_system_admin",
            field=models.BooleanField(
                default=False,
                help_text="فقط برای تعیین نخستین رئیس اداره در نبود رئیس فعال؛ با ثبت ممیزی مدیر سامانه.",
            ),
        ),
    ]
