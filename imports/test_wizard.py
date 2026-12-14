from datetime import date
from io import BytesIO

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from assets.models import AssetPolicyPeriod, AssetValuation, InsuredAsset, Vehicle
from claims.models import Claim, ClaimPayment
from insurance.models import Contract, Insurer, InsuranceLine
from accounts.models import RoleAssignment, User
from imports.models import ImportBatch, InsuredRosterRecord
from imports.wizard import _claims_national_id, _mapped_rows, _parse_date
from organizations.models import Company, Person, PersonEmployment, PersonDataIssue
from workflow.models import WorkflowDefinition
from unittest.mock import patch
from auditlog.models import AuditEvent


@override_settings(DEBUG=True, CLAMD_HOST="")
class FlexiblePeopleRosterImportTests(TestCase):
    def setUp(self):
        self.company_a = Company.objects.create(code="XLS-A", name="شرکت نمونه Excel الف")
        self.company_b = Company.objects.create(code="XLS-B", name="شرکت نمونه Excel ب")
        self.representative = User.objects.create_user(
            username="0000000014", password="Already-Changed-Rep-Password-2026!",
            national_id="0000000014", mobile="09120000014",
            must_change_password=False, company=self.company_a
        )
        RoleAssignment.objects.create(
            user=self.representative,
            role=RoleAssignment.Role.SUBSIDIARY_REP,
            company=self.company_a,
            line_code="*",
            reason="نماینده شرکت برای آزمون ورود گروهی",
        )
        self.reviewer = User.objects.create_user(
            username="0000000013", password="Already-Changed-Head-Password-2026!",
            national_id="0000000013", mobile="09120000013",
            must_change_password=False
        )
        RoleAssignment.objects.create(
            user=self.reviewer,
            role=RoleAssignment.Role.DEPARTMENT_HEAD,
            reason="رئیس اداره برای تأیید مستقل فایل",
        )

        self.system_admin = User.objects.create_user(
            username="0000000012",
            password="Already-Changed-Admin-Password-2026!",
            national_id="0000000012",
            mobile="09120000012",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.system_admin,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            reason="مدیر سامانه مجاز به بارگذاری فهرست بیمه‌شدگان",
        )

    def _workbook_upload(self, rows, name="roster.xlsx"):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append([f"source_{index}" for index in range(1, 26)])
        for row in rows:
            sheet.append(row)
        buffer = BytesIO()
        workbook.save(buffer)
        workbook.close()
        return SimpleUploadedFile(
            name,
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_generic_excel_reader_accepts_more_than_ten_thousand_rows(self):
        upload = self._workbook_upload([[f"source-{index}"] for index in range(10_001)])
        rows = list(_mapped_rows(upload, {"action": "A"}, 1))
        self.assertEqual(len(rows), 10_001)
        self.assertEqual(rows[-1], (10_002, {"action": "source-10000"}))

    def _mapping(self):
        return {
            "column_action": "A",
            "column_national_id": "D",
            "column_first_name": "Y",
            "column_last_name": "X",
            "column_birth_date": "W",
            "column_personnel_code": "V",
            "column_mobile": "U",
            "column_iban": "T",
            "column_relationship": "S",
            "column_employee_national_id": "R",
            "column_company_code": "Q",
        }

    def _row(self, *, company_code="XLS-A", national_id="0012345678"):
        row = [None] * 25
        row[0] = "add_employee"
        row[3] = national_id
        row[22] = company_code
        row[20] = "09120000001"
        row[21] = "XLS-1001"
        row[23] = "کارمند"
        row[24] = "آزمایشی"
        row[22] = company_code
        row[21] = "XLS-1001"
        row[20] = "09120000001"
        row[19] = ""
        row[18] = ""
        row[17] = ""
        row[16] = company_code
        row[24] = "علی"
        row[23] = "نمونه"
        row[22] = "1988-05-12"
        row[21] = "XLS-1001"
        row[20] = "09120000001"
        row[19] = ""
        row[18] = ""
        row[17] = ""
        row[16] = company_code
        return row

    def _dependent_row(self, *, national_id="0012345691", employee_national_id="0012345690"):
        row = [None] * 25
        row[0] = "add_dependent"
        row[3] = national_id
        row[24] = "سارا"
        row[23] = "نمونه"
        row[22] = "1990-08-04"
        row[21] = "XLS-1001-01"
        row[20] = None
        row[18] = "spouse"
        row[17] = employee_national_id
        row[16] = "XLS-A"
        return row

    def test_custom_column_mapping_supports_d_and_y_and_requires_independent_approval(self):
        client = self.client
        client.force_login(self.system_admin)
        response = client.post(
            reverse("people_import"),
            {"header_row": 1, **self._mapping(), "file": self._workbook_upload([self._row()])},
        )
        self.assertEqual(response.status_code, 302)
        response = client.get(response.url)
        self.assertEqual(response.status_code, 200)
        batch = ImportBatch.objects.get(source_type="people_roster")
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 0)
        self.assertEqual(batch.column_mapping["national_id"], "D")
        self.assertEqual(batch.column_mapping["first_name"], "Y")
        self.assertEqual(Person.objects.filter(national_id="0012345678").count(), 0)

        # The uploader cannot approve their own import.
        self.assertEqual(
            client.post(reverse("profile_import_confirm", args=[batch.pk])).status_code,
            403,
        )
        client.force_login(self.reviewer)
        response = client.post(reverse("profile_import_confirm", args=[batch.pk]))
        self.assertEqual(response.status_code, 302)
        person = Person.objects.get(national_id="0012345678")
        self.assertEqual(person.company_id, self.company_a.pk)
        self.assertEqual(person.first_name, "علی")
        self.assertEqual(person.last_name, "نمونه")
        person_user = User.objects.get(username=person.national_id)
        self.assertEqual(person_user.national_id, person.national_id)
        self.assertEqual(person_user.mobile, person.mobile)
        self.assertTrue(person_user.check_password(person.mobile))
        self.assertNotEqual(person_user.password, person.mobile)
        self.assertTrue(person_user.must_change_password)
        self.assertTrue(RoleAssignment.objects.filter(
            user=person_user,
            role=RoleAssignment.Role.INSURED_PERSON,
            company=self.company_a,
            is_active=True,
        ).exists())
        employment = PersonEmployment.objects.get(person=person, company=self.company_a)
        self.assertEqual(employment.status, PersonEmployment.Status.ACTIVE)
        batch.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.PROCESSED)
        self.assertEqual(batch.preview_data, [])

    def test_reimport_of_existing_employee_never_reactivates_or_overwrites_person(self):
        from django.core.exceptions import ValidationError
        from imports.wizard import _process_people_batch

        person = Person.objects.create(
            company=self.company_a,
            national_id="0012345688",
            first_name="نام قبلی",
            last_name="نام خانوادگی قبلی",
            birth_date=date(1988, 5, 12),
            relationship=Person.Relationship.EMPLOYEE,
            mobile="09120000088",
            iban="IR000000000000000000000000",
            is_insured=False,
            is_active=True,
        )
        PersonEmployment.objects.create(
            person=person,
            company=self.company_a,
            valid_from=date(2020, 1, 1),
            valid_until=date(2024, 12, 29),
            status=PersonEmployment.Status.TERMINATED,
            source_reference="prior-import",
        )
        batch = ImportBatch.objects.create(
            batch_number="IMP-EXISTING-EMPLOYEE-01",
            source_type="people_roster",
            file=SimpleUploadedFile("empty.xlsx", b"placeholder"),
            uploaded_by=self.system_admin,
            status=ImportBatch.Status.VALIDATED,
            valid_rows=1,
            preview_data=[{
                "action": "add_employee",
                "national_id": person.national_id,
                "company_id": self.company_a.pk,
                "company_code": self.company_a.code,
                "first_name": "نام جدید",
                "last_name": "نام جدید خانوادگی",
                "birth_date": date(1990, 1, 1).isoformat(),
                "personnel_code": "NEW-CODE",
                "mobile": "09120000099",
                "iban": "",
            }],
        )

        with self.assertRaises(ValidationError):
            _process_people_batch(batch, self.system_admin)

        person.refresh_from_db()
        self.assertEqual(person.first_name, "نام قبلی")
        self.assertEqual(person.last_name, "نام خانوادگی قبلی")
        self.assertEqual(person.mobile, "09120000088")
        self.assertFalse(person.is_insured)
        self.assertEqual(PersonEmployment.objects.filter(person=person).count(), 1)
        self.assertFalse(User.objects.filter(username=person.national_id).exists())

    def test_company_representative_cannot_upload_the_central_people_roster(self):
        row = self._row(company_code="XLS-B", national_id="0012345679")
        self.client.force_login(self.representative)
        response = self.client.post(
            reverse("people_import"),
            {"header_row": 1, **self._mapping(), "file": self._workbook_upload([row])},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ImportBatch.objects.filter(source_type="people_roster").exists())
        self.assertFalse(Person.objects.filter(national_id="0012345679").exists())

    def test_visible_sample_page_shows_accepted_fields_and_rows(self):
        self.client.force_login(self.system_admin)
        response = self.client.get(reverse("import_sample", args=["people_roster"]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "کد ملی شخص")
        self.assertContains(response, "0012345690")
        self.assertContains(response, "ستون نمونه")

    def test_template_is_available_to_system_admin(self):
        self.client.force_login(self.system_admin)
        response = self.client.get(reverse("import_template", args=["people_roster"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_uploader_role_is_rechecked_before_confirmation(self):
        row = self._row(national_id="0012345681")
        self.client.force_login(self.system_admin)
        self.client.post(
            reverse("people_import"),
            {"header_row": 1, **self._mapping(), "file": self._workbook_upload([row])},
        )
        batch = ImportBatch.objects.get(source_type="people_roster")
        assignment = self.system_admin.role_assignments.get(role=RoleAssignment.Role.SYSTEM_ADMIN)
        assignment.is_active = False
        assignment.save(update_fields=["is_active"])
        self.client.force_login(self.reviewer)
        response = self.client.post(reverse("profile_import_confirm", args=[batch.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Person.objects.filter(national_id="0012345681").exists())
        batch.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.VALIDATED)

    def test_primary_employee_and_dependent_can_be_imported_from_one_workbook(self):
        self.client.force_login(self.system_admin)
        response = self.client.post(
            reverse("people_import"),
            {
                "header_row": 1,
                **self._mapping(),
                "file": self._workbook_upload([
                    self._row(national_id="0012345690"),
                    self._dependent_row(),
                ]),
            },
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.get(response.url)
        self.assertEqual(response.status_code, 200)
        batch = ImportBatch.objects.get(source_type="people_roster")
        self.assertEqual(batch.valid_rows, 2)
        self.assertEqual(batch.invalid_rows, 0)

        self.client.force_login(self.reviewer)
        response = self.client.post(reverse("profile_import_confirm", args=[batch.pk]))
        self.assertEqual(response.status_code, 302)
        primary = Person.objects.get(national_id="0012345690")
        dependent = Person.objects.get(national_id="0012345691")
        self.assertEqual(dependent.employee_id, primary.pk)
        self.assertEqual(dependent.company_id, self.company_a.pk)
        primary_user = User.objects.get(username=primary.national_id)
        self.assertTrue(primary_user.check_password(primary.mobile))
        self.assertTrue(primary_user.must_change_password)
        self.assertFalse(User.objects.filter(username=dependent.national_id).exists())
        self.assertTrue(RoleAssignment.objects.filter(
            user=primary_user,
            role=RoleAssignment.Role.INSURED_PERSON,
            company=self.company_a,
            is_active=True,
        ).exists())
        self.assertFalse(RoleAssignment.objects.filter(
            user__username=dependent.national_id,
            role=RoleAssignment.Role.INSURED_PERSON,
            company=self.company_a,
            is_active=True,
        ).exists())
        self.assertTrue(PersonEmployment.objects.filter(
            person=primary, company=self.company_a, status=PersonEmployment.Status.ACTIVE
        ).exists())


@override_settings(DEBUG=True, CLAMD_HOST="")
class SpecialistAssetImportTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(code="AST-XLS-A", name="شرکت نمونه دارایی")
        self.insurer = Insurer.objects.create(name="بیمه‌گر نمونه دارایی")
        self.contract = Contract.objects.create(
            code="AST-XLS-BODY-01",
            title="قرارداد بدنه نمونه",
            insurer=self.insurer,
            line=InsuranceLine.BODY,
            start_date=date(2026, 1, 1),
            end_date=date(2028, 12, 29),
            status=Contract.Status.ACTIVE,
            is_active=True,
        )
        self.contract.companies.set([self.company])

        self.specialist = User.objects.create_user(
            username="asset-body-specialist",
            password="StrongPass!2026",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.specialist,
            role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            line_code=InsuranceLine.BODY,
            reason="کارشناس بدنه برای آزمون ورود دارایی",
        )
        self.reviewer = User.objects.create_user(
            username="asset-import-reviewer",
            password="StrongPass!2026",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.reviewer,
            role=RoleAssignment.Role.DEPARTMENT_HEAD,
            reason="رئیس اداره برای تأیید مستقل ورود دارایی",
        )
        self.workflow_admin = User.objects.create_user(
            username="asset-import-workflow-admin",
            password="StrongPass!2026",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.workflow_admin,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            reason="مدیر سامانه پیشنهاددهنده ورود دارایی",
        )

    def _asset_row(self, *, asset_code="AST-XLS-VEH-001", contract_number=None):
        return [
            asset_code,
            "خودروی سازمانی نمونه",
            "vehicle",
            "company",
            self.company.code,
            "",
            "AST-REG-001",
            "پارکینگ شرکت",
            7500000000,
            contract_number or self.contract.code,
            "AST-POL-001",
            "2026-11-15",
            "2027-11-14",
            "2026-11-10",
            7600000000,
            "formal",
            "ایران 11-123 الف",
            "AST-VIN-001",
            "AST-ENG-001",
            "سازنده نمونه",
            "مدل آزمایشی",
            2024,
        ]

    def _asset_upload(self, row):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append([f"source_{index}" for index in range(1, 23)])
        sheet.append(row)
        buffer = BytesIO()
        workbook.save(buffer)
        workbook.close()
        return SimpleUploadedFile(
            "assets.xlsx",
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def _asset_post_data(self, row):
        from openpyxl.utils import get_column_letter
        from imports.profiles import PROFILES

        data = {"header_row": 1, "file": self._asset_upload(row)}
        for index, (key, _label, _default, _required) in enumerate(PROFILES["assets"]["fields"], start=1):
            data[f"column_{key}"] = get_column_letter(index)
        return data

    def test_asset_import_creates_vehicle_and_pending_approval_workflows(self):
        from workflow.models import WorkflowCase
        from workflow.test_support import seed_and_approve_workflows

        seed_and_approve_workflows(
            admin=self.workflow_admin,
            head=self.reviewer,
            codes=("asset_valuation_approval", "asset_policy_approval"),
        )
        self.client.force_login(self.specialist)
        response = self.client.post(
            reverse("asset_import"),
            self._asset_post_data(self._asset_row()),
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.get(response.url)
        self.assertEqual(response.status_code, 200)
        batch = ImportBatch.objects.get(source_type="assets")
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 0)
        self.assertEqual(InsuredAsset.objects.filter(asset_code="AST-XLS-VEH-001").count(), 0)

        self.client.force_login(self.reviewer)
        response = self.client.post(reverse("profile_import_confirm", args=[batch.pk]))
        self.assertEqual(response.status_code, 302)

        asset = InsuredAsset.objects.get(asset_code="AST-XLS-VEH-001")
        vehicle = Vehicle.objects.get(asset=asset)
        self.assertEqual(vehicle.plate_number, "ایران 11-123 الف")
        valuation = AssetValuation.objects.get(asset=asset)
        policy_period = AssetPolicyPeriod.objects.get(asset=asset)
        self.assertEqual(valuation.status, AssetValuation.Status.PENDING_APPROVAL)
        self.assertEqual(policy_period.status, AssetPolicyPeriod.Status.PENDING_APPROVAL)
        self.assertTrue(WorkflowCase.objects.filter(
            definition__code="asset_valuation_approval",
            object_id=str(valuation.pk),
        ).exists())
        self.assertTrue(WorkflowCase.objects.filter(
            definition__code="asset_policy_approval",
            object_id=str(policy_period.pk),
        ).exists())
        batch.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.PROCESSED)

    def test_asset_specialist_cannot_import_outside_assigned_insurance_line(self):
        health_user = User.objects.create_user(
            username="asset-health-only",
            password="StrongPass!2026",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=health_user,
            role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            line_code="health",
            reason="کارشناس درمان بدون اختیار رشته اموال",
        )
        self.client.force_login(health_user)
        response = self.client.post(
            reverse("asset_import"),
            self._asset_post_data(self._asset_row(asset_code="AST-XLS-OUT-001")),
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.get(response.url)
        self.assertEqual(response.status_code, 200)
        batch = ImportBatch.objects.get(source_type="assets")
        self.assertEqual(batch.valid_rows, 0)
        self.assertEqual(batch.invalid_rows, 1)
        self.assertFalse(InsuredAsset.objects.filter(asset_code="AST-XLS-OUT-001").exists())


@override_settings(DEBUG=True, CLAMD_HOST="")
class InsurerFormatRosterImportTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            code="ROSTER-ORG-01",
            name="شرکت آزمون فهرست",
        )
        self.admin = User.objects.create_user(
            username="0000000091",
            password="Already-Changed-Admin-Password-2026!",
            national_id="0000000091",
            mobile="09120000091",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.admin,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            reason="مدیر سامانه برای آزمون ورود فهرست بیمه‌گر",
        )
        self.client.force_login(self.admin)

    def _headers(self):
        return [
            "ردیف", "شماره بیمه نامه", "تاریخ صدور بیمه نامه", "بیمه گذار",
            "کد بیمه شده", "کد رایانه بیمه شده", "شماره موبایل",
            "كد بیمه شده اصلی", "كد پرسنلی", "واحد سازمانی", "طرح",
            "شماره حساب", "نام بیمه شده", "نام خانوادگی بیمه شده", "نام پدر",
            "نسبت با بیمه شده", "تاریخ تولد", "جنسیت", "ماه تولد", "روز تولد",
            "شماره شناسنامه", "تعداد اعضای خانواده", "كد ملی بیمه شده",
            "محل صدور شناسنامه", "تاریخ شروع پوشش", "تاریخ پایان پوشش",
            "شماره کارت", "شماره شبا", "نام بانک",
            "حق بیمه بیمه شده", "نوع بیمه شده", "شماره الحاقیه",
        ]

    def _row(
        self, *, member_code="10001", primary_code="10001",
        national_id="0012345678", insured_type="اصلی", relationship="سرپرست",
        first_name="علی", last_name="نمونه", mobile="09120000001",
        iban="IR000000000000000000000000", policy="DEMO-POLICY-01",
    ):
        return [
            1, policy, "1405/01/01", "شرکت آزمون فهرست کد 1234567",
            member_code, "20001", mobile, primary_code, "EMP-01",
            "واحد نمونه", "طرح درمان نمونه", "123456789",
            first_name, last_name, "رضا", relationship, 1375, "مرد",
            2, 15, "1234", 3, national_id, "تهران",
            "1405/01/01", "1405/12/29", "", iban, "بانک نمونه",
            1000000, insured_type, "1",
        ]

    def _upload(self, rows, name="insurer-roster.xlsx"):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Sheet1"
        sheet.append(self._headers())
        for row in rows:
            sheet.append(row)
        buffer = BytesIO()
        workbook.save(buffer)
        workbook.close()
        return SimpleUploadedFile(
            name, buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def _upload_rows(self, rows):
        response = self.client.post(
            reverse("profile_import", args=["insured_roster"]),
            {"file": self._upload(rows)},
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.get(response.url)
        batches = ImportBatch.objects.filter(source_type="insured_roster")
        if not batches.exists():
            form = response.context.get("form")
            form_errors = form.errors.as_text() if form else "فرم در context پاسخ موجود نیست."
            preview_errors = response.context.get("errors", [])
            self.fail(
                "پیش‌نمایش فهرست بیمه‌شدگان هیچ ImportBatch ایجاد نکرد. "
                f"خطاهای فرم: {form_errors or 'ندارد'}؛ "
                f"خطاهای پیش‌نمایش: {preview_errors or 'ندارد'}"
            )
        return batches.latest("created_at")

    def _confirm(self, batch, **approved_fields):
        response = None
        for _ in range(500):
            response = self.client.post(
                reverse("profile_import_confirm", args=[batch.pk]),
                approved_fields,
            )
            self.assertEqual(response.status_code, 302)
            batch.refresh_from_db()
            if batch.status != ImportBatch.Status.PROCESSING:
                break
        if batch.status != ImportBatch.Status.PROCESSED:
            storage = getattr(response.wsgi_request, "_messages", None)
            messages = [str(message) for message in storage] if storage else []
            self.fail(
                "تأیید فهرست بیمه‌شدگان انجام نشد؛ "
                f"وضعیت دسته: {batch.status}؛ پیام‌های ثبت‌شده: "
                f"{messages or 'هیچ پیامی در پاسخ ذخیره نشده است.'}"
            )

    def test_pending_roster_batch_can_be_discarded_and_audited(self):
        batch = ImportBatch.objects.create(
            batch_number="IMP-DISCARD-ROSTER-01",
            source_type="insured_roster",
            file=self._upload([self._row(national_id="0012345696")]),
            uploaded_by=self.admin,
            status=ImportBatch.Status.VALIDATED,
            total_rows=1,
            valid_rows=1,
            invalid_rows=0,
            preview_data=[{"national_id": "0012345696"}],
        )
        self.assertTrue(batch.file.storage.exists(batch.file.name))

        file_name = batch.file.name
        storage = batch.file.storage
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("discard_insured_roster_batch", args=[batch.pk])
            )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ImportBatch.objects.filter(pk=batch.pk).exists())
        self.assertFalse(storage.exists(file_name))
        self.assertTrue(AuditEvent.objects.filter(
            action="insured_roster_import_batch_discarded",
            object_id=str(batch.pk),
        ).exists())

    def test_roster_confirmation_resumes_from_committed_chunk_cursor(self):
        rows = [
            self._row(
                member_code="10101", primary_code="10101",
                national_id="0012345693",
            ),
            self._row(
                member_code="10102", primary_code="10102",
                national_id="0012345694",
            ),
        ]
        batch = self._upload_rows(rows)

        with patch("imports.wizard.ROSTER_IMPORT_CHUNK_SIZE", 1):
            response = self.client.post(
                reverse("profile_import_confirm", args=[batch.pk])
            )
            self.assertEqual(response.status_code, 302)
            batch.refresh_from_db()
            self.assertEqual(batch.status, ImportBatch.Status.PROCESSING)
            self.assertEqual(batch.processing_phase, "primary")
            self.assertEqual(batch.processing_cursor, 1)
            self.assertTrue(Person.objects.filter(national_id="0012345693").exists())
            self.assertFalse(Person.objects.filter(national_id="0012345694").exists())

            self._confirm(batch)

        batch.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.PROCESSED)
        self.assertTrue(Person.objects.filter(national_id="0012345694").exists())
        self.assertEqual(InsuredRosterRecord.objects.filter(batch=batch).count(), 2)

    def test_runtime_error_on_one_valid_preview_row_does_not_rollback_other_valid_rows(self):
        existing = Person.objects.create(
            company=self.company,
            national_id="0012345692",
            first_name="نام اولیه",
            last_name="خانوادگی اولیه",
            birth_date=date(1990, 1, 1),
            relationship=Person.Relationship.EMPLOYEE,
            mobile="09120000092",
            is_insured=True,
            is_active=True,
        )
        batch = self._upload_rows([
            self._row(
                member_code="10201", primary_code="10201",
                national_id=existing.national_id,
                first_name="نام اولیه",
                last_name="خانوادگی اولیه",
                mobile=existing.mobile,
            ),
            self._row(
                member_code="10202", primary_code="10202",
                national_id="0012345691",
            ),
        ])
        self.assertEqual(batch.valid_rows, 2)
        self.assertEqual(batch.invalid_rows, 0)

        existing.first_name = "تغییر هم‌زمان خارج از فایل"
        existing.save(update_fields=["first_name", "updated_at"])

        self._confirm(batch)

        batch.refresh_from_db()
        existing.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.PROCESSED)
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 1)
        self.assertEqual(existing.first_name, "تغییر هم‌زمان خارج از فایل")
        self.assertTrue(Person.objects.filter(national_id="0012345691").exists())
        self.assertEqual(InsuredRosterRecord.objects.filter(batch=batch).count(), 1)
        self.assertTrue(any(
            item["row_number"] == 2 for item in batch.error_rows
        ))

    def test_processed_roster_batch_cannot_be_discarded(self):
        batch = ImportBatch.objects.create(
            batch_number="IMP-PROCESSED-ROSTER-01",
            source_type="insured_roster",
            file=self._upload([self._row(national_id="0012345695")]),
            uploaded_by=self.admin,
            status=ImportBatch.Status.PROCESSED,
            total_rows=1,
            valid_rows=1,
        )
        response = self.client.post(
            reverse("discard_insured_roster_batch", args=[batch.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ImportBatch.objects.filter(pk=batch.pk).exists())

    def test_real_insurer_layout_links_dependents_by_primary_member_code_and_keeps_source_versions(self):
        primary = self._row()
        dependent = self._row(
            member_code="10002",
            primary_code="10001",
            national_id="0012345679",
            insured_type="فرعی",
            relationship="دختر",
            first_name="سارا",
            last_name="نمونه",
            mobile="",
            iban="",
        )
        batch = self._upload_rows([primary, dependent])
        self.assertEqual(batch.valid_rows, 2)
        self.assertEqual(batch.invalid_rows, 0)
        self._confirm(batch)

        main_person = Person.objects.get(national_id="0012345678")
        dependent_person = Person.objects.get(national_id="0012345679")
        self.assertEqual(dependent_person.employee_id, main_person.pk)
        self.assertEqual(main_person.insurance_member_code, "10001")
        self.assertEqual(dependent_person.insurance_member_code, "10002")
        self.company.refresh_from_db()
        self.assertEqual(self.company.policyholder_code, "1234567")
        self.assertTrue(self.company.is_active)
        self.assertFalse(self.company.is_import_pending)
        self.assertTrue(User.objects.filter(username=main_person.national_id).exists())
        self.assertFalse(User.objects.filter(username=dependent_person.national_id).exists())
        primary_user = User.objects.get(username=main_person.national_id)
        self.assertTrue(primary_user.check_password(main_person.mobile))
        self.assertTrue(primary_user.must_change_password)
        self.assertEqual(InsuredRosterRecord.objects.filter(batch=batch).count(), 2)
        record = InsuredRosterRecord.objects.get(batch=batch, person=main_person)
        # openpyxl reads an empty Excel cell as None; the raw snapshot preserves that blank.
        self.assertEqual(record.source_data["cells"]["AF"], "1")
        self.assertNotIn("AI", record.source_data["cells"])
        self.assertEqual(record.source_data["fields"]["policy_number"], "DEMO-POLICY-01")
        with self.assertRaises(ValidationError):
            record.delete()
        with self.assertRaises(ValidationError):
            InsuredRosterRecord.objects.filter(pk=record.pk).update(policy_number="TAMPERED")

    def test_reimport_requires_field_by_field_approval_and_preserves_unapproved_values(self):
        first = self._row()
        batch_one = self._upload_rows([first])
        self.assertEqual(batch_one.valid_rows, 1)
        self._confirm(batch_one)
        person = Person.objects.get(national_id="0012345678")
        old_iban = person.iban
        old_user = User.objects.get(username=person.national_id)

        changed = self._row(
            first_name="نام اصلاح‌شده",
            iban="IR111111111111111111111111",
        )
        batch_two = self._upload_rows([changed])
        self.assertEqual(batch_two.valid_rows, 1)
        proposed = batch_two.preview_data[0]["changes"]
        self.assertEqual(proposed["first_name"]["old"], "علی")
        self.assertEqual(proposed["first_name"]["new"], "نام اصلاح‌شده")
        self.assertEqual(proposed["iban"]["old"], old_iban)

        self._confirm(batch_two, approve_2_first_name="1")
        person.refresh_from_db()
        old_user.refresh_from_db()
        self.assertEqual(person.first_name, "نام اصلاح‌شده")
        self.assertEqual(person.iban, old_iban)
        self.assertEqual(old_user.first_name, "نام اصلاح‌شده")
        self.assertTrue(old_user.check_password("09120000001"))
        version = InsuredRosterRecord.objects.get(batch=batch_two, person=person)
        self.assertIn("first_name", version.approved_fields)
        self.assertIn("iban", version.rejected_fields)
        self.assertEqual(version.person_before["first_name"], "علی")
        self.assertEqual(version.person_after["first_name"], "نام اصلاح‌شده")

    def test_missing_company_is_staged_inactive_then_created_on_roster_confirmation(self):
        source_row = self._row(national_id="0012345698")
        source_row[3] = "شرکت جدید نمونه کد 7654321"
        batch = self._upload_rows([source_row])

        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 0)
        company = Company.objects.get(policyholder_code="7654321")
        self.assertEqual(company.name, "شرکت جدید نمونه")
        self.assertNotEqual(company.code, "7654321")
        self.assertFalse(company.is_active)
        self.assertTrue(company.is_import_pending)
        self.assertFalse(Person.objects.filter(national_id="0012345698").exists())

        self._confirm(batch)
        company.refresh_from_db()
        self.assertTrue(company.is_active)
        self.assertFalse(company.is_import_pending)
        self.assertEqual(company.policyholder_code, "7654321")
        person = Person.objects.get(national_id="0012345698")
        self.assertEqual(person.company_id, company.pk)

    def test_policyholder_code_cannot_be_reassigned_to_a_different_company(self):
        other = Company.objects.create(
            code="ROSTER-ORG-OTHER", name="شرکت دیگر",
            policyholder_code="1234567",
        )
        row = self._row(national_id="0012345697")
        batch = self._upload_rows([row])
        self.assertEqual(batch.valid_rows, 0)
        self.assertEqual(batch.invalid_rows, 1)
        self.assertIn("کد بیمه‌گذار", batch.result_report)
        self.assertFalse(Person.objects.filter(national_id="0012345697").exists())
        self.assertEqual(other.policyholder_code, "1234567")

    def test_existing_person_is_never_reactivated_by_a_roster_import(self):
        person = Person.objects.create(
            company=self.company,
            national_id="0012345688",
            first_name="نام قبلی",
            last_name="خانوادگی قبلی",
            birth_date=date(1996, 5, 4),
            relationship=Person.Relationship.EMPLOYEE,
            mobile="09120000088",
            is_insured=False,
            is_active=True,
        )
        PersonEmployment.objects.create(
            person=person,
            company=self.company,
            valid_from=date(2020, 1, 1),
            valid_until=date(2024, 12, 29),
            status=PersonEmployment.Status.TERMINATED,
            source_reference="historical",
        )
        batch = self._upload_rows([
            self._row(national_id=person.national_id, first_name="نام جدید")
        ])
        self.assertEqual(batch.valid_rows, 1)
        self._confirm(batch, approve_2_first_name="1")
        person.refresh_from_db()
        self.assertFalse(person.is_insured)
        self.assertEqual(person.first_name, "نام جدید")
        self.assertFalse(User.objects.filter(username=person.national_id).exists())



    def test_fixed_roster_upload_result_is_one_time_but_pending_batch_remains_retrievable(self):
        response = self.client.get(reverse("profile_import", args=["insured_roster"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.context["form"].fields), {"file"})
        self.assertContains(response, "ردیف‌های معتبر پس از تأیید ثبت می‌شوند")


        response = self.client.post(
            reverse("profile_import", args=["insured_roster"]),
            {"file": self._upload([self._row(national_id="0012345687")])},
        )
        self.assertEqual(response.status_code, 302)
        batch = ImportBatch.objects.get(source_type="insured_roster")
        self.assertEqual(batch.status, ImportBatch.Status.VALIDATED)
        self.assertEqual(batch.column_mapping.get("layout"), "insurer_roster_A_AF")
        self.assertEqual(batch.column_mapping.get("_header_row"), 1)
        self.assertEqual(batch.preview_data[0]["source_file_row"], "1")

        response = self.client.get(response.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ثبت نهایی")
        self.assertNotContains(response, "نمونه داده‌های تبدیل‌شده")
        self.assertNotContains(response, "ردیف‌های نیازمند اصلاح")
        self.assertNotContains(response, "پیش‌نمایش و نتیجه اعتبارسنجی")

        refreshed = self.client.get(reverse("profile_import", args=["insured_roster"]))
        self.assertEqual(refreshed.status_code, 200)
        self.assertContains(refreshed, batch.batch_number)
        self.assertContains(refreshed, "تأیید و ثبت این فایل")
        self.assertNotContains(refreshed, "دانلود اکسل ردیف‌های خطادار")

    def test_error_export_streams_large_roster_and_keeps_only_rejected_rows(self):
        workbook = Workbook()
        source_sheet = workbook.active
        source_sheet.title = "Sheet1"
        source_sheet.append(self._headers())
        source_row_count = 12_000
        for index in range(1, source_row_count + 1):
            row = [None] * 32
            row[0] = index
            source_sheet.append(row)
        buffer = BytesIO()
        workbook.save(buffer)
        workbook.close()

        batch = ImportBatch.objects.create(
            batch_number="IMP-LARGE-ERROR-EXPORT",
            source_type="insured_roster",
            file=SimpleUploadedFile(
                "large-insurer-roster.xlsx",
                buffer.getvalue(),
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
            uploaded_by=self.admin,
            status=ImportBatch.Status.VALIDATED,
            total_rows=source_row_count,
            valid_rows=source_row_count - 2,
            invalid_rows=2,
            error_rows=[
                {"row_number": 3001, "columns": [23], "message": "خطای نمونه اول"},
                {"row_number": 12001, "columns": [24, 28], "message": "خطای نمونه دوم"},
            ],
            column_mapping={"layout": "insurer_roster_A_AF", "_header_row": 1},
        )

        response = self.client.get(
            reverse("import_batch_errors_export", args=[batch.pk])
        )
        self.assertEqual(response.status_code, 200)
        rejected = load_workbook(BytesIO(response.content), read_only=True, data_only=True)
        source = rejected.active
        self.assertEqual(source.max_row, 3)
        self.assertEqual(source.max_column, 34)
        self.assertEqual(source.cell(2, 33).value, 3001)
        self.assertEqual(source.cell(3, 33).value, 12001)
        self.assertEqual(source.cell(2, 34).value, "خطای نمونه اول")
        self.assertEqual(rejected["گزارش خطاها"].max_row, 3)
        rejected.close()

    def test_valid_rows_are_imported_and_rejected_rows_remain_downloadable(self):
        primary = self._row()
        invalid_dependent = self._row(
            member_code="10002",
            primary_code="99999",
            national_id="0012345679",
            insured_type="فرعی",
            relationship="دختر",
            first_name="سارا",
            mobile="",
            iban="",
        )
        batch = self._upload_rows([primary, invalid_dependent])
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 1)
        self.assertEqual(batch.status, ImportBatch.Status.VALIDATED)
        self.assertEqual(len(batch.preview_data), 1)
        self.assertEqual(len(batch.error_rows), 1)
        self.assertFalse(Person.objects.filter(national_id="0012345678").exists())

        # After the one-time result view is consumed, the uploader must still
        # be able to retrieve the pending batch and its rejected-row workbook.
        pending_response = self.client.get(reverse("profile_import", args=["insured_roster"]))
        self.assertEqual(pending_response.status_code, 200)
        self.assertContains(pending_response, batch.batch_number)
        self.assertContains(pending_response, "دانلود اکسل ردیف‌های خطادار")
        self.assertContains(pending_response, "تأیید و ثبت این فایل")

        self._confirm(batch)
        primary_person = Person.objects.get(national_id="0012345678")
        self.assertEqual(primary_person.first_name, "علی")
        self.assertFalse(Person.objects.filter(national_id="0012345679").exists())

        batch.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.PROCESSED)
        self.assertEqual(batch.preview_data, [])
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 1)
        self.assertEqual(len(batch.error_rows), 1)
        self.assertIn("بیمه‌شده اصلی", batch.result_report)

        response = self.client.get(
            reverse("import_batch_errors_export", args=[batch.pk])
        )
        self.assertEqual(response.status_code, 200)
        rejected_workbook = load_workbook(BytesIO(response.content), data_only=True)
        rejected_sheet = rejected_workbook.active
        self.assertEqual(rejected_sheet.max_row, 2)
        self.assertEqual(rejected_sheet.cell(2, 23).value, "0012345679")
        self.assertEqual(rejected_sheet.cell(2, 33).value, 3)
        self.assertIn("گزارش خطاها", rejected_workbook.sheetnames)
        rejected_workbook.close()

        history_response = self.client.get(
            reverse("profile_import", args=["insured_roster"])
        )
        self.assertEqual(history_response.status_code, 200)
        self.assertContains(history_response, batch.batch_number)
        self.assertContains(history_response, "دانلود ردیف‌های ثبت‌نشده این عملیات")

    def test_insurer_roster_does_not_stop_after_two_thousand_rows(self):
        invalid_row = [None] * 32
        invalid_row[3] = "نام شرکت بدون کد بیمه‌گذار"
        batch = self._upload_rows([invalid_row for _ in range(2_001)])

        self.assertEqual(batch.total_rows, 2_001)
        self.assertEqual(batch.valid_rows, 0)
        self.assertEqual(batch.invalid_rows, 2_001)
        self.assertNotIn("حداکثر ۲۰۰۰ ردیف", batch.result_report)

    def test_jalali_dates_with_day_31_are_parsed_before_gregorian_dates(self):
        import jdatetime

        self.assertEqual(
            _parse_date("1405/04/31", 152, "service_date"),
            jdatetime.date(1405, 4, 31).togregorian(),
        )
        self.assertEqual(
            _parse_date("1405/06/31", 579, "registered_date"),
            jdatetime.date(1405, 6, 31).togregorian(),
        )

    def test_import_center_shows_only_the_two_primary_insurance_imports(self):
        response = self.client.get(reverse("import_center"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["code"] for item in response.context["primary_profiles"]],
            ["insured_roster", "claims"],
        )
        self.assertContains(response, "فهرست بیمه‌شدگان و پوشش‌های بیمه‌نامه")
        self.assertContains(response, "فهرست خسارت‌های بیمه‌شدگان")
        self.assertNotContains(response, "سایر مسیرهای تخصصی ورود اطلاعات")

    def test_claims_with_missing_expense_type_keep_other_valid_rows_previewable(self):
        primary, _ = self._create_claim_people()
        valid_row = self._claims_row(
            patient_id=primary.national_id,
            primary_id=primary.national_id,
            service_type="انواع ویزیت",
            source_status="در دست پرداخت",
            payment_date="",
        )
        missing_type = self._claims_row(
            patient_id=primary.national_id,
            primary_id=primary.national_id,
            service_type="",
            source_status="در دست پرداخت",
            payment_date="",
        )
        batch, response = self._upload_claims_rows([valid_row, missing_type])
        self.assertEqual(batch.status, ImportBatch.Status.VALIDATED)
        self.assertEqual(batch.total_rows, 2)
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 1)
        self.assertIn("گروه هزینه", batch.result_report)
        notices = [str(message) for message in response.wsgi_request._messages]
        self.assertTrue(any("1 قلم هزینه معتبر" in notice for notice in notices), notices)
        self.assertTrue(any(message.tags == "warning" for message in response.wsgi_request._messages))

    def _claims_headers(self):
        return [
            "ردیف", "شماره پرونده ", "کد ملی بیمار", "نام بیمار",
            "نام بیمه شده اصلی", "کد ملی بیمه شده اصلی", "گروه هزینه",
            "تاریخ ثبت هزینه", "تاریخ هزینه", "نام بیمه گذار/ مرکز درمانی",
            "تاریخ پرداخت", "مبلغ اظهار شده", "مبلغ تائید شده",
            "مبلغ پرداختی", "وضعیت",
        ]

    def _claims_row(
        self, *, patient_id="0012345678", primary_id="0012345678",
        claim_number="8347496", service_type="انواع ویزیت",
        source_status="پرداخت", payment_date="1405/05/31",
        requested="12880000", assessed="9660000", payable="9660000",
        source_org="کارگزاری کارآمد کد 4593675",
    ):
        return [
            1, claim_number, patient_id, "نام بیمار نمونه",
            "نام بیمه‌شده اصلی نمونه", primary_id, service_type,
            "1405/06/31", "1405/04/31", source_org, payment_date,
            requested, assessed, payable, source_status,
        ]

    def _claims_upload(self, rows, name="insurer-claims.xlsx"):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "کارگزاری کارآمد"
        sheet.append(self._claims_headers())
        for source_row, row in enumerate(rows, start=1):
            row[0] = source_row
            sheet.append(row)
        buffer = BytesIO()
        workbook.save(buffer)
        workbook.close()
        return SimpleUploadedFile(
            name,
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def _upload_claims_rows(self, rows):
        response = self.client.post(
            reverse("profile_import", args=["claims"]),
            {"file": self._claims_upload(rows)},
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.get(response.url)
        batches = ImportBatch.objects.filter(source_type="claims")
        if not batches.exists():
            form = response.context.get("form")
            form_errors = form.errors.as_text() if form else "فرم در context پاسخ موجود نیست."
            self.fail(
                "پیش‌نمایش فایل خسارت هیچ ImportBatch ایجاد نکرد. "
                f"خطاهای فرم: {form_errors or 'ندارد'}؛ "
                f"خطاهای پیش‌نمایش: {response.context.get('errors', [])}"
            )
        return batches.latest("created_at"), response

    def _create_claim_people(self):
        primary = Person.objects.create(
            company=self.company,
            national_id="0012345701",
            first_name="علی",
            last_name="نمونه",
            birth_date=date(1988, 5, 12),
            relationship=Person.Relationship.EMPLOYEE,
        )
        dependent = Person.objects.create(
            company=self.company,
            national_id="0012345702",
            first_name="سارا",
            last_name="نمونه",
            birth_date=date(2010, 7, 4),
            relationship=Person.Relationship.CHILD,
            employee=primary,
        )
        return primary, dependent

    def test_claims_upload_uses_fixed_fifteen_columns_and_accepts_repeated_case_number(self):
        primary, dependent = self._create_claim_people()
        response = self.client.get(reverse("profile_import", args=["claims"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.context["form"].fields), {"file"})

        rows = [
            self._claims_row(
                patient_id=primary.national_id,
                primary_id=primary.national_id,
                service_type="انواع ویزیت",
                source_status="پرداخت",
            ),
            self._claims_row(
                patient_id=dependent.national_id,
                primary_id=primary.national_id,
                service_type="انواع دارو",
                source_status="در دست پرداخت",
                payment_date="1405/05/31",
            ),
        ]
        batch, response = self._upload_claims_rows(rows)
        self.assertEqual(batch.status, ImportBatch.Status.VALIDATED)
        self.assertEqual(batch.total_rows, 2)
        self.assertEqual(batch.valid_rows, 2)
        self.assertEqual(batch.invalid_rows, 0)
        self.assertEqual(batch.column_mapping.get("layout"), "insurer_claims_A_O")
        self.assertEqual(batch.column_mapping.get("_header_row"), 1)
        self.assertEqual(batch.preview_data[0]["status"], Claim.Status.PAID)
        self.assertEqual(batch.preview_data[0]["paid_amount"], "9660000")
        self.assertEqual(batch.preview_data[1]["status"], Claim.Status.APPROVED)
        self.assertEqual(batch.preview_data[1]["paid_amount"], "0")
        self.assertIsNone(batch.preview_data[1]["payment_date"])
        self.assertTrue(batch.preview_data[1]["source_payment_date"])
        self.assertIsNone(batch.preview_data[0]["contract_id"])
        self.assertIsNone(batch.preview_data[0]["insurer_id"])
        self.assertEqual(batch.preview_data[0]["source_organization"], "کارگزاری کارآمد کد 4593675")
        self.assertEqual(batch.preview_data[0]["source_file_row"], "1")
        self.assertEqual(batch.preview_data[1]["source_file_row"], "2")
        notices = [str(message) for message in response.wsgi_request._messages]
        self.assertTrue(
            any(
                "2 قلم هزینه معتبر و 0 ردیف نیازمند اصلاح" in notice
                for notice in notices
            ),
            notices,
        )

    def test_claims_confirmation_records_only_paid_rows_in_the_payment_ledger(self):
        primary, dependent = self._create_claim_people()
        rows = [
            self._claims_row(
                patient_id=primary.national_id,
                primary_id=primary.national_id,
                service_type="انواع ویزیت",
                source_status="پرداخت",
            ),
            self._claims_row(
                patient_id=dependent.national_id,
                primary_id=primary.national_id,
                service_type="انواع دارو",
                source_status="در دست پرداخت",
                payment_date="1405/05/31",
            ),
        ]
        batch, _ = self._upload_claims_rows(rows)
        self.assertEqual(batch.valid_rows, 2)

        reviewer = User.objects.create_user(
            username="0000000092",
            password="Already-Changed-Reviewer-Password-2026!",
            national_id="0000000092",
            mobile="09120000092",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=reviewer,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            reason="تأیید مستقل ورود فایل خسارت در آزمون",
        )
        self.client.force_login(reviewer)
        response = self.client.post(
            reverse("profile_import_confirm", args=[batch.pk]),
            {"review_note": "تأیید آزمون ورود فایل ثابت خسارت"},
        )
        self.assertEqual(response.status_code, 302)
        batch.refresh_from_db()
        self.assertEqual(batch.status, ImportBatch.Status.PROCESSED)

        claims = list(Claim.objects.filter(source_claim_number="8347496").order_by("service_type"))
        self.assertEqual(len(claims), 2)
        paid_claim = next(claim for claim in claims if claim.service_type == "انواع ویزیت")
        pending_claim = next(claim for claim in claims if claim.service_type == "انواع دارو")
        self.assertEqual(paid_claim.status, Claim.Status.PAID)
        self.assertEqual(paid_claim.paid_amount, paid_claim.payable_amount)
        self.assertIsNotNone(paid_claim.payment_date)
        self.assertEqual(pending_claim.status, Claim.Status.APPROVED)
        self.assertEqual(pending_claim.paid_amount, 0)
        self.assertIsNone(pending_claim.payment_date)
        self.assertEqual(ClaimPayment.objects.filter(claim=paid_claim).count(), 1)
        self.assertEqual(ClaimPayment.objects.filter(claim=pending_claim).count(), 0)
        self.assertTrue(paid_claim.source_reference.startswith("ExcelClaims:v1:"))
        self.assertIn(batch.batch_number, paid_claim.source_reference)
        self.assertIn("|sourceA=1|", paid_claim.source_reference)

    def test_claims_import_rejects_exact_duplicate_expense_rows_but_not_repeated_case_numbers(self):
        primary, _ = self._create_claim_people()
        row = self._claims_row(
            patient_id=primary.national_id,
            primary_id=primary.national_id,
            source_status="در دست پرداخت",
            payment_date="",
        )
        distinct_line = self._claims_row(
            patient_id=primary.national_id,
            primary_id=primary.national_id,
            service_type="انواع دارو",
            source_status="در دست پرداخت",
            payment_date="",
        )
        batch, _ = self._upload_claims_rows([row, distinct_line, row])
        self.assertEqual(batch.total_rows, 3)
        self.assertEqual(batch.valid_rows, 2)
        self.assertEqual(batch.invalid_rows, 1)
        self.assertIn("عیناً", batch.result_report)


    def test_missing_birth_date_mobile_and_iban_are_imported_as_separate_completion_issues(self):
        row = self._row(
            national_id="0012345686",
            mobile="",
            iban="",
        )
        row[16] = None
        row[18] = None
        row[19] = None
        batch = self._upload_rows([row])
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 0)
        self._confirm(batch)

        person = Person.objects.get(national_id="0012345686")
        self.assertIsNone(person.birth_date)
        self.assertEqual(person.mobile, "")
        self.assertEqual(person.iban, "")
        self.assertFalse(User.objects.filter(username=person.national_id).exists())
        self.assertEqual(
            set(PersonDataIssue.objects.filter(person=person).values_list("field_name", flat=True)),
            {"birth_date", "mobile", "iban"},
        )

    def test_blank_reimport_values_do_not_erase_previously_verified_person_fields(self):
        person = Person.objects.create(
            company=self.company,
            national_id="0012345685",
            first_name="نام قبلی",
            last_name="نام خانوادگی قبلی",
            birth_date=date(1988, 2, 3),
            relationship=Person.Relationship.EMPLOYEE,
            mobile="09120000085",
            iban="",
            insurance_member_code="10001",
        )
        row = self._row(
            national_id=person.national_id,
            mobile="",
            iban="",
        )
        row[16] = None
        row[18] = None
        row[19] = None
        batch = self._upload_rows([row])
        self.assertEqual(batch.valid_rows, 1)
        self.assertNotIn("birth_date", batch.preview_data[0]["changes"])
        self.assertNotIn("mobile", batch.preview_data[0]["changes"])
        self._confirm(batch)
        person.refresh_from_db()
        self.assertEqual(person.birth_date, date(1988, 2, 3))
        self.assertEqual(person.mobile, "09120000085")

    def test_confirmed_roster_can_be_exported_by_company_person_type_and_batch(self):
        primary_row = self._row(national_id="0012345781")
        dependent_row = self._row(
            member_code="10002",
            primary_code="10001",
            national_id="0012345782",
            insured_type="تحت تکفل",
            relationship="فرزند",
            first_name="سارا",
        )
        batch = self._upload_rows([primary_row, dependent_row])
        self.assertEqual(batch.valid_rows, 2)
        self._confirm(batch)

        response = self.client.get(reverse("insured_roster_export"), {
            "company": str(self.company.pk),
            "person_type": "primary",
            "batch_id": str(batch.pk),
            "batch_scope": "new",
        })
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        sheet = workbook.active
        self.assertEqual(sheet.max_row, 2)
        self.assertEqual(sheet["A2"].value, "0012345781")
        workbook.close()

        dependent_response = self.client.get(reverse("insured_roster_export"), {
            "company": str(self.company.pk),
            "person_type": "dependent",
            "batch_id": str(batch.pk),
        })
        self.assertEqual(dependent_response.status_code, 200)
        dependent_book = load_workbook(BytesIO(dependent_response.content), data_only=True)
        self.assertEqual(dependent_book.active.max_row, 2)
        self.assertEqual(dependent_book.active["A2"].value, "0012345782")
        dependent_book.close()

    def test_error_export_contains_only_rejected_roster_rows(self):
        valid_row = self._row(national_id="0012345791")
        invalid_row = self._row(
            member_code="10002",
            primary_code="99999",
            national_id="0012345792",
            insured_type="فرعی",
            relationship="دختر",
            first_name="سارا",
            mobile="",
            iban="",
        )
        batch = self._upload_rows([valid_row, invalid_row])
        self.assertEqual(batch.valid_rows, 1)
        self.assertEqual(batch.invalid_rows, 1)
        self.assertEqual(batch.status, ImportBatch.Status.VALIDATED)

        response = self.client.get(reverse("import_batch_errors_export", args=[batch.pk]))
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        source = workbook.active
        self.assertEqual(source.max_row, 2, "خروجی باید فقط سرستون و ردیف خطادار را داشته باشد.")
        self.assertEqual(source["W2"].value, "0012345792")
        self.assertEqual(source["AG2"].value, 3)
        self.assertIn("بیمه‌شده اصلی", source["AH2"].value)
        self.assertEqual(workbook["گزارش خطاها"].max_row, 2)
        workbook.close()

    def test_rejected_claims_export_marks_the_invalid_cells_red(self):
        primary, _ = self._create_claim_people()
        missing_group = self._claims_row(
            patient_id=primary.national_id,
            primary_id=primary.national_id,
            service_type="",
            source_status="در دست پرداخت",
            payment_date="",
        )
        unknown_patient = self._claims_row(
            patient_id="0099999999",
            primary_id=primary.national_id,
            service_type="انواع ویزیت",
            source_status="در دست پرداخت",
            payment_date="",
        )
        batch, _response = self._upload_claims_rows([missing_group, unknown_patient])
        self.assertEqual(batch.invalid_rows, 2)
        self.assertEqual(batch.error_rows[0]["columns"], [7])
        self.assertEqual(batch.error_rows[1]["columns"], [3])

        response = self.client.get(reverse("import_batch_errors_export", args=[batch.pk]))
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content))
        source = workbook["کارگزاری کارآمد"]
        self.assertEqual(source["G2"].fill.fgColor.rgb[-6:], "F4CCCC")
        self.assertEqual(source["C3"].fill.fgColor.rgb[-6:], "F4CCCC")
        self.assertEqual(workbook["گزارش خطاها"].max_row, 3)
        workbook.close()
        batch.refresh_from_db()
        self.assertEqual(len(batch.error_rows), 2)
        second_download = self.client.get(reverse("import_batch_errors_export", args=[batch.pk]))
        self.assertEqual(second_download.status_code, 200)

    def test_claims_import_restores_leading_zeroes_lost_by_numeric_excel_cells(self):
        self.assertEqual(_claims_national_id(12345701), "0012345701")
        self.assertEqual(_claims_national_id(123456789), "0123456789")
        self.assertEqual(_claims_national_id("0012345701"), "0012345701")

