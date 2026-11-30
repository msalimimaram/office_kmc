from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("imports", "0004_insured_roster_version_records"),
    ]

    operations = [
        migrations.AlterField(
            model_name="insuredrosterrecord",
            name="person_before",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AlterField(
            model_name="insuredrosterrecord",
            name="changes",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AlterField(
            model_name="insuredrosterrecord",
            name="approved_fields",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AlterField(
            model_name="insuredrosterrecord",
            name="rejected_fields",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
