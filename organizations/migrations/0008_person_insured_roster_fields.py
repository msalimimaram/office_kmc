from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("organizations", "0007_person_relationship")]
    operations = [
        migrations.AddField(model_name="person", name="father_name", field=models.CharField(blank=True, max_length=100, verbose_name="نام پدر")),
        migrations.AddField(model_name="person", name="gender", field=models.CharField(blank=True, choices=[("male", "مرد"), ("female", "زن"), ("unknown", "نامشخص")], max_length=10, verbose_name="جنسیت")),
        migrations.AddField(model_name="person", name="identity_number", field=models.CharField(blank=True, max_length=30, verbose_name="شماره شناسنامه")),
        migrations.AddField(model_name="person", name="place_of_issue", field=models.CharField(blank=True, max_length=100, verbose_name="محل صدور شناسنامه")),
        migrations.AddField(model_name="person", name="email", field=models.EmailField(blank=True, max_length=254, verbose_name="رایانامه")),
        migrations.AddField(model_name="person", name="bank_name", field=models.CharField(blank=True, max_length=100, verbose_name="نام بانک")),
        migrations.AddField(model_name="person", name="bank_account_number", field=models.CharField(blank=True, max_length=34, verbose_name="شماره حساب بانکی")),
        migrations.AddField(model_name="person", name="bank_card_number", field=models.CharField(blank=True, max_length=32, verbose_name="شماره کارت")),
        migrations.AddField(model_name="person", name="insurance_member_code", field=models.CharField(blank=True, db_index=True, max_length=50, verbose_name="کد بیمه‌شده در بیمه‌گر")),
        migrations.AddField(model_name="person", name="insurance_computer_code", field=models.CharField(blank=True, max_length=50, verbose_name="کد رایانه بیمه‌شده")),
        migrations.AddField(model_name="person", name="family_size", field=models.PositiveSmallIntegerField(blank=True, null=True, verbose_name="تعداد اعضای خانواده")),
    ]
