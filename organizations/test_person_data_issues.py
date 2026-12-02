from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import RoleAssignment, User
from organizations.models import Company, Person, PersonDataIssue
from organizations.services import synchronize_person_data_issues


class PersonDataIssueWorkflowTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(code="DATA-ISSUE-A", name="شرکت آزمون نواقص")
        self.admin = User.objects.create_user(
            username="data-issue-admin", password="StrongPass!2026",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.admin, role=RoleAssignment.Role.SYSTEM_ADMIN,
            valid_from=timezone.localdate(), reason="مدیر سامانه برای آزمون مدیریت نواقص",
        )
        self.representative = User.objects.create_user(
            username="data-issue-rep", password="StrongPass!2026",
            company=self.company, must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.representative, role=RoleAssignment.Role.SUBSIDIARY_REP,
            company=self.company, line_code="*", valid_from=timezone.localdate(),
            reason="نماینده شرکت برای تکمیل اطلاعات",
        )
        self.person = Person.objects.create(
            company=self.company, national_id="1234567890",
            first_name="آزمون", last_name="بیمه‌شده",
            birth_date=None, mobile="", iban="",
        )
        synchronize_person_data_issues(
            self.person, source_reference="test-data-issue",
        )

    def test_incomplete_person_can_be_saved_and_creates_one_issue_per_missing_field(self):
        self.assertEqual(
            set(PersonDataIssue.objects.filter(person=self.person).values_list("field_name", flat=True)),
            {"birth_date", "mobile", "iban"},
        )

    def test_system_admin_can_assign_issue_and_password_change_precedes_completion_gate(self):
        issue = PersonDataIssue.objects.get(person=self.person, field_name="mobile")
        admin_client = Client()
        admin_client.force_login(self.admin)
        response = admin_client.post(
            reverse("person_data_issue_assign", args=[issue.pk]),
            {"assigned_to": self.representative.pk},
        )
        self.assertEqual(response.status_code, 302)
        issue.refresh_from_db()
        self.assertEqual(issue.status, PersonDataIssue.Status.ASSIGNED)
        self.assertEqual(issue.assigned_to_id, self.representative.pk)
        self.assertEqual(issue.assigned_by_id, self.admin.pk)

        self.representative.must_change_password = True
        self.representative.save(update_fields=["must_change_password"])
        representative_client = Client()
        representative_client.force_login(self.representative)
        password_response = representative_client.get(reverse("dashboard"))
        self.assertEqual(password_response.status_code, 302)
        self.assertEqual(password_response["Location"], reverse("password_change"))

        self.representative.must_change_password = False
        self.representative.save(update_fields=["must_change_password"])
        completion_response = representative_client.get(reverse("dashboard"))
        self.assertEqual(completion_response.status_code, 302)
        self.assertEqual(
            completion_response["Location"],
            reverse("person_data_issue_complete", args=[issue.pk]),
        )

    def test_only_assigned_user_can_complete_issue_and_mobile_completion_provisions_account(self):
        issue = PersonDataIssue.objects.get(person=self.person, field_name="mobile")
        issue.assigned_to = self.representative
        issue.assigned_by = self.admin
        issue.assigned_at = timezone.now()
        issue.status = PersonDataIssue.Status.ASSIGNED
        issue.save()

        other = User.objects.create_user(
            username="data-issue-other", password="StrongPass!2026",
            must_change_password=False,
        )
        other_client = Client()
        other_client.force_login(other)
        self.assertEqual(
            other_client.get(reverse("person_data_issue_complete", args=[issue.pk])).status_code,
            404,
        )

        client = Client()
        client.force_login(self.representative)
        response = client.post(
            reverse("person_data_issue_complete", args=[issue.pk]),
            {"value": "09123456789"},
        )
        self.assertEqual(response.status_code, 302)
        self.person.refresh_from_db()
        issue.refresh_from_db()
        self.assertEqual(self.person.mobile, "09123456789")
        self.assertEqual(issue.status, PersonDataIssue.Status.RESOLVED)
        self.assertIsNotNone(self.person.user_id)
        self.assertTrue(self.person.user.must_change_password)
        self.assertTrue(self.person.user.check_password("09123456789"))

    def test_system_admin_is_not_blocked_by_assigned_issue_middleware(self):
        issue = PersonDataIssue.objects.get(person=self.person, field_name="mobile")
        issue.assigned_to = self.admin
        issue.assigned_by = self.admin
        issue.assigned_at = timezone.now()
        issue.status = PersonDataIssue.Status.ASSIGNED
        issue.save()
        client = Client()
        client.force_login(self.admin)
        response = client.get(reverse("dashboard"))
        self.assertNotEqual(
            response.get("Location"),
            reverse("person_data_issue_complete", args=[issue.pk]),
        )
