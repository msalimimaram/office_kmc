from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch

from django.db import models
from django.core.management import call_command, CommandError

from django.core.exceptions import ValidationError
from django.contrib import admin
from django.test import RequestFactory
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import (
    User, UserNotification, RoleAssignment,
    OrganizationalUnit, OrganizationalPosition, PositionAssignment,
)
from organizations.models import Company, Person
from claims.models import Claim
from auditlog.models import AuditEvent


class SubsidiaryRepresentativeAssignmentIntegrityTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.company_a = Company.objects.create(
            code="REP-LIMIT-A",
            name="شرکت سقف نمایندگی",
        )
        self.company_b = Company.objects.create(
            code="REP-LIMIT-B",
            name="شرکت دوم نمایندگی",
        )

    def _user(self, username):
        return User.objects.create_user(
            username=username,
            password="StrongPass!2026",
            must_change_password=False,
        )

    def _assignment(self, user, company, **kwargs):
        # Test identities use the legacy company link where a full HR person
        # record is intentionally outside this focused scope test.
        if not user.company_id and not RoleAssignment.objects.filter(
            user=user, role=RoleAssignment.Role.SUBSIDIARY_REP, is_active=True
        ).exists():
            user.company = company
            user.save(update_fields=["company"])
        elif not RoleAssignment.objects.filter(
            user=user, role=RoleAssignment.Role.SUBSIDIARY_REP, is_active=True,
            valid_from__lte=kwargs.get("valid_until") or date.max,
        ).filter(
            models.Q(valid_until__isnull=True)
            | models.Q(valid_until__gte=kwargs.get("valid_from") or self.today)
        ).exists():
            user.company = company
            user.save(update_fields=["company"])
        defaults = {
            "user": user,
            "role": RoleAssignment.Role.SUBSIDIARY_REP,
            "company": company,
            "line_code": "health",
            "valid_from": self.today,
            "reason": "انتصاب نماینده برای آزمون محدودیت دامنه",
        }
        defaults.update(kwargs)
        return RoleAssignment.objects.create(**defaults)

    def test_company_representative_must_be_linked_to_the_same_company(self):
        user = self._user("rep-wrong-company")
        user.company = self.company_a
        user.save(update_fields=["company"])
        with self.assertRaises(ValidationError) as raised:
            RoleAssignment.objects.create(
                user=user, role=RoleAssignment.Role.SUBSIDIARY_REP,
                company=self.company_b, line_code="health",
                valid_from=self.today,
                reason="تلاش برای انتصاب در شرکت نامرتبط",
            )
        self.assertIn("company", raised.exception.message_dict)

    def test_company_representative_requires_company_identity_when_no_person_record_exists(self):
        user = self._user("rep-without-company-identity")
        with self.assertRaises(ValidationError) as raised:
            RoleAssignment.objects.create(
                user=user, role=RoleAssignment.Role.SUBSIDIARY_REP,
                company=self.company_a, line_code="health",
                valid_from=self.today,
                reason="تلاش برای انتصاب بدون هویت شرکتی",
            )
        self.assertIn("company", raised.exception.message_dict)

    def test_dependent_representative_must_be_covered_by_primary_employee_employment(self):
        from organizations.models import Person, PersonEmployment
        employee = Person.objects.create(
            company=self.company_a, national_id="1111111111",
            first_name="کارمند", last_name="اصلی",
            birth_date=self.today - timedelta(days=12000),
        )
        PersonEmployment.objects.create(
            person=employee, company=self.company_a,
            valid_from=self.today - timedelta(days=30),
            valid_until=self.today + timedelta(days=10),
            status=PersonEmployment.Status.ACTIVE,
        )
        dependent_user = self._user("rep-dependent")
        Person.objects.create(
            company=self.company_a, user=dependent_user, employee=employee,
            relationship=Person.Relationship.SPOUSE,
            national_id="2222222222", first_name="همسر", last_name="کارمند",
            birth_date=self.today - timedelta(days=11000),
        )
        with self.assertRaises(ValidationError) as raised:
            RoleAssignment.objects.create(
                user=dependent_user, role=RoleAssignment.Role.SUBSIDIARY_REP,
                company=self.company_a, line_code="health",
                valid_from=self.today,
                valid_until=self.today + timedelta(days=20),
                reason="انتصاب خارج از بازه اشتغال کارمند اصلی",
            )
        self.assertIn("company", raised.exception.message_dict)

    def test_inactive_person_or_primary_employee_cannot_hold_company_representative_assignment(self):
        from organizations.models import PersonEmployment

        inactive_employee_user = self._user("rep-inactive-employee")
        inactive_employee = Person.objects.create(
            company=self.company_a,
            user=inactive_employee_user,
            national_id="7777777777",
            first_name="کارمند",
            last_name="غیرفعال",
            birth_date=self.today - timedelta(days=12000),
            is_active=False,
        )
        PersonEmployment.objects.create(
            person=inactive_employee,
            company=self.company_a,
            valid_from=self.today - timedelta(days=30),
            status=PersonEmployment.Status.ACTIVE,
        )
        with self.assertRaises(ValidationError) as inactive_person_error:
            RoleAssignment.objects.create(
                user=inactive_employee_user,
                role=RoleAssignment.Role.SUBSIDIARY_REP,
                company=self.company_a,
                line_code="health",
                valid_from=self.today,
                reason="تلاش برای انتصاب شخص غیرفعال",
            )
        self.assertIn("user", inactive_person_error.exception.message_dict)

        primary_employee = Person.objects.create(
            company=self.company_a,
            national_id="8888888888",
            first_name="کارمند",
            last_name="اصلی غیرفعال‌شده",
            birth_date=self.today - timedelta(days=12000),
        )
        PersonEmployment.objects.create(
            person=primary_employee,
            company=self.company_a,
            valid_from=self.today - timedelta(days=30),
            status=PersonEmployment.Status.ACTIVE,
        )
        dependent_user = self._user("rep-inactive-primary")
        Person.objects.create(
            company=self.company_a,
            user=dependent_user,
            employee=primary_employee,
            relationship=Person.Relationship.SPOUSE,
            national_id="9999999999",
            first_name="همسر",
            last_name="کارمند",
            birth_date=self.today - timedelta(days=11000),
        )
        primary_employee.is_active = False
        primary_employee.save(update_fields=["is_active"])

        with self.assertRaises(ValidationError) as inactive_primary_error:
            RoleAssignment.objects.create(
                user=dependent_user,
                role=RoleAssignment.Role.SUBSIDIARY_REP,
                company=self.company_a,
                line_code="health",
                valid_from=self.today,
                reason="تلاش برای انتصاب بر پایه کارمند اصلی غیرفعال",
            )
        self.assertIn("company", inactive_primary_error.exception.message_dict)


    def test_dependent_representative_requires_active_employment_status(self):
        from organizations.models import PersonEmployment

        employee = Person.objects.create(
            company=self.company_a,
            national_id="3333333333",
            first_name="کارمند",
            last_name="دارای سابقه غیر فعال",
            birth_date=self.today - timedelta(days=12000),
        )
        dependent_user = self._user("rep-dependent-transferred")
        Person.objects.create(
            company=self.company_a,
            user=dependent_user,
            employee=employee,
            relationship=Person.Relationship.SPOUSE,
            national_id="4444444444",
            first_name="همسر",
            last_name="کارمند",
            birth_date=self.today - timedelta(days=11000),
        )
        PersonEmployment.objects.create(
            person=employee,
            company=self.company_a,
            valid_from=self.today - timedelta(days=30),
            valid_until=self.today + timedelta(days=30),
            status=PersonEmployment.Status.TRANSFERRED,
        )

        with self.assertRaises(ValidationError) as raised:
            RoleAssignment.objects.create(
                user=dependent_user,
                role=RoleAssignment.Role.SUBSIDIARY_REP,
                company=self.company_a,
                line_code="health",
                valid_from=self.today,
                valid_until=self.today + timedelta(days=10),
                reason="تلاش برای انتصاب بر اساس سابقه منتقل‌شده",
            )
        self.assertIn("company", raised.exception.message_dict)

    def test_dependent_representative_requires_relationship_valid_for_full_appointment(self):
        from organizations.models import PersonEmployment, PersonRelationship

        employee = Person.objects.create(
            company=self.company_a,
            national_id="5555555555",
            first_name="کارمند",
            last_name="اصلی",
            birth_date=self.today - timedelta(days=12000),
        )
        PersonEmployment.objects.create(
            person=employee,
            company=self.company_a,
            valid_from=self.today - timedelta(days=30),
            status=PersonEmployment.Status.ACTIVE,
        )
        dependent_user = self._user("rep-dependent-ended")
        dependent = Person.objects.create(
            company=self.company_a,
            user=dependent_user,
            employee=employee,
            relationship=Person.Relationship.CHILD,
            national_id="6666666666",
            first_name="فرزند",
            last_name="کارمند",
            birth_date=self.today - timedelta(days=5000),
        )
        relationship = PersonRelationship.objects.get(dependent_person=dependent)
        relationship.status = PersonRelationship.Status.ENDED
        relationship.valid_until = self.today - timedelta(days=1)
        relationship.save()

        with self.assertRaises(ValidationError) as raised:
            RoleAssignment.objects.create(
                user=dependent_user,
                role=RoleAssignment.Role.SUBSIDIARY_REP,
                company=self.company_a,
                line_code="health",
                valid_from=self.today,
                valid_until=self.today + timedelta(days=10),
                reason="تلاش برای انتصاب پس از پایان رابطه تحت تکفل",
            )
        self.assertIn("user", raised.exception.message_dict)

    def test_company_limit_counts_distinct_users_not_line_assignments(self):
        first = self._user("rep-limit-first")
        second = self._user("rep-limit-second")
        third = self._user("rep-limit-third")
        fourth = self._user("rep-limit-fourth")

        self._assignment(first, self.company_a, line_code="health")
        self._assignment(first, self.company_a, line_code="motor")
        self._assignment(second, self.company_a)
        self._assignment(third, self.company_a)

        with self.assertRaises(ValidationError) as raised:
            self._assignment(fourth, self.company_a)

        self.assertIn("company", raised.exception.message_dict)

    def test_overlapping_multi_company_assignment_requires_system_admin_approval(self):
        representative = self._user("rep-multi-company")
        self._assignment(
            representative,
            self.company_a,
            valid_from=self.today,
            valid_until=self.today + timedelta(days=10),
        )

        with self.assertRaises(ValidationError) as missing_approval:
            self._assignment(
                representative,
                self.company_b,
                line_code="motor",
                valid_from=self.today + timedelta(days=5),
                valid_until=self.today + timedelta(days=20),
            )
        self.assertIn("exception_approved_by", missing_approval.exception.message_dict)

        non_admin = self._user("rep-multi-company-non-admin")
        with self.assertRaises(ValidationError) as invalid_approval:
            self._assignment(
                representative,
                self.company_b,
                line_code="motor",
                valid_from=self.today + timedelta(days=5),
                valid_until=self.today + timedelta(days=20),
                exception_approved_by=non_admin,
            )
        self.assertIn("exception_approved_by", invalid_approval.exception.message_dict)

        administrator = self._user("rep-multi-company-admin")
        RoleAssignment.objects.create(
            user=administrator,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            valid_from=self.today,
            reason="مدیر سامانه برای تأیید استثنای چندشرکتی",
        )
        approved = self._assignment(
            representative,
            self.company_b,
            line_code="motor",
            valid_from=self.today + timedelta(days=5),
            valid_until=self.today + timedelta(days=20),
            exception_approved_by=administrator,
            reason="استثنای موردی با تأیید مدیر سامانه؛ شرکت و رشته محدود و زمان‌دار",
        )
        self.assertEqual(approved.exception_approved_by_id, administrator.pk)

    def test_sequential_company_appointments_do_not_require_multi_company_exception(self):
        representative = self._user("rep-sequential-company")
        self._assignment(
            representative,
            self.company_a,
            valid_from=self.today - timedelta(days=10),
            valid_until=self.today,
        )
        next_assignment = self._assignment(
            representative,
            self.company_b,
            valid_from=self.today + timedelta(days=1),
            valid_until=self.today + timedelta(days=30),
        )
        self.assertEqual(next_assignment.company_id, self.company_b.pk)


class InitialPasswordChangeTests(TestCase):
    def test_user_with_initial_password_flag_is_redirected_to_password_change(self):
        company = Company.objects.create(code="PWD-A", name="شرکت الف")
        user = User.objects.create_user(
            username="pwd-user", password="StrongPass!2026", role="employee", company=company,
            must_change_password=True,
        )
        client = Client()
        client.force_login(user)
        response = client.get(reverse("dashboard"))
        self.assertRedirects(response, reverse("password_change"))

    def test_user_can_open_password_change_form_while_flag_is_set(self):
        company = Company.objects.create(code="PWD-B", name="شرکت ب")
        user = User.objects.create_user(
            username="pwd-user-2", password="StrongPass!2026", role="employee", company=company,
            must_change_password=True,
        )
        client = Client()
        client.force_login(user)
        response = client.get(reverse("password_change"))
        self.assertEqual(response.status_code, 200)


class AdminAccessIsolationTests(TestCase):
    def test_staff_employee_cannot_open_django_admin(self):
        company = Company.objects.create(code="ADM-A", name="شرکت الف")
        user = User.objects.create_user(
            username="employee-staff", password="StrongPass!2026",
            role="employee", company=company, is_staff=True,
            must_change_password=False,
        )
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 403)

    def test_system_admin_can_open_django_admin(self):
        user = User.objects.create_user(
            username="system-admin", password="StrongPass!2026",
            role="system_admin", is_staff=True, must_change_password=False,
        )
        client = Client()
        client.force_login(user)
        response = client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)


from django.core.cache import cache


class LoginEligibilityTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(code="LOGIN-ELIGIBLE", name="شرکت ورود آزمایشی")

    def _insured_user(self, username, *, is_insured=True):
        user = User.objects.create_user(
            username=username, password="StrongPass!2026",
            role="employee", company=self.company,
            must_change_password=False,
        )
        person = Person.objects.create(
            company=self.company, user=user, national_id=f"{user.pk:010d}",
            first_name="بیمه‌شده", last_name="آزمایشی",
            birth_date=timezone.localdate() - timedelta(days=12000),
            is_insured=is_insured,
        )
        RoleAssignment.objects.create(
            user=user, role=RoleAssignment.Role.INSURED_PERSON,
            company=self.company, line_code="*",
            reason="انتصاب بیمه‌شده برای آزمون احراز صلاحیت ورود",
        )
        return user, person

    def test_person_record_without_active_or_historical_insurance_is_not_login_eligible(self):
        user, _person = self._insured_user("login-no-policy", is_insured=False)
        client = Client()
        response = client.post(reverse("login"), {
            "username": user.username, "password": "StrongPass!2026",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "سابقه بیمه‌ای مجاز")
        self.assertNotIn("_auth_user_id", client.session)

    def test_currently_insured_person_can_login(self):
        user, _person = self._insured_user("login-current-insured", is_insured=True)
        client = Client()
        response = client.post(reverse("login"), {
            "username": user.username, "password": "StrongPass!2026",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)

    def test_former_insured_person_with_claim_history_can_login(self):
        user, person = self._insured_user("login-former-insured", is_insured=False)
        Claim.objects.create(
            claim_number="LOGIN-HISTORY-001", person=person,
            service_type="سابقه خسارت درمان",
        )
        client = Client()
        response = client.post(reverse("login"), {
            "username": user.username, "password": "StrongPass!2026",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)


class LoginThrottlingTests(TestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_repeated_invalid_password_attempts_are_throttled(self):
        client = Client()
        login_url = reverse("login")
        for _ in range(5):
            response = client.post(login_url, {
                "username": "unknown-account",
                "password": "incorrect-password",
            }, REMOTE_ADDR="192.0.2.10")
            self.assertEqual(response.status_code, 200)

        response = client.post(login_url, {
            "username": "unknown-account",
            "password": "incorrect-password",
        }, REMOTE_ADDR="192.0.2.10")
        self.assertEqual(response.status_code, 200)
        self.assertIn("login_throttled", response.context["form"].errors.as_data().get("__all__", [])[0].code)

    def test_throttle_is_scoped_to_username_and_client_ip(self):
        client = Client()
        login_url = reverse("login")
        for _ in range(5):
            client.post(login_url, {
                "username": "unknown-account",
                "password": "incorrect-password",
            }, REMOTE_ADDR="192.0.2.11")

        response = client.post(login_url, {
            "username": "unknown-account",
            "password": "incorrect-password",
        }, REMOTE_ADDR="192.0.2.12")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("login_throttled", [
            error.code for error in response.context["form"].errors.as_data().get("__all__", [])
        ])



class UserNotificationTests(TestCase):
    def setUp(self):
        self.recipient = User.objects.create_user(
            username="notification-recipient",
            password="StrongPass!2026", role="employee",
            must_change_password=False,
        )
        self.other = User.objects.create_user(
            username="notification-other",
            password="StrongPass!2026", role="employee",
            must_change_password=False,
        )
        self.notification = UserNotification.objects.create(
            recipient=self.recipient,
            actor=self.other,
            title="درخواست اصلاح اطلاعات تأیید شد",
            body="درخواست شما با موفقیت بررسی شد.",
            target_url="/organizations/person-changes/42/",
        )

    def test_notification_inbox_is_private_and_exposes_unread_count(self):
        client = Client()
        client.force_login(self.recipient)
        response = client.get(reverse("notification_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.notification.title)
        self.assertEqual(response.context["unread_notification_count"], 1)

        client.force_login(self.other)
        other_response = client.get(reverse("notification_list"))
        self.assertEqual(other_response.status_code, 200)
        self.assertNotContains(other_response, self.notification.title)



    def test_unread_count_counts_multiple_notifications_with_duplicate_content(self):
        for _ in range(2):
            UserNotification.objects.create(
                recipient=self.recipient,
                actor=self.other,
                title=self.notification.title,
                body=self.notification.body,
                target_url=self.notification.target_url,
            )
        self.notification.mark_read(user=self.recipient)

        client = Client()
        client.force_login(self.recipient)
        response = client.get(reverse("notification_list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["unread_notification_count"], 2)
        self.assertEqual(len(response.context["notifications"]), 3)
        self.assertEqual(
            sum(notification.read_at is None for notification in response.context["notifications"]),
            2,
        )

    def test_active_position_holder_can_access_notifications_for_assigned_tasks(self):
        user = User.objects.create_user(
            username="notification-position-holder",
            password="StrongPass!2026",
            must_change_password=False,
        )
        unit = OrganizationalUnit.objects.create(
            code="NOTICE-UNIT",
            name="واحد دریافت‌کننده اعلان",
        )
        position = OrganizationalPosition.objects.create(
            unit=unit,
            code="NOTICE-SPECIALIST",
            title="کارشناس",
            level=OrganizationalPosition.Level.SPECIALIST,
        )
        PositionAssignment.objects.create(
            user=user,
            unit=unit,
            position=position,
            valid_from=timezone.localdate(),
            is_active=True,
            reason="انتصاب برای دریافت وظایف داخلی",
        )
        UserNotification.objects.create(
            recipient=user,
            actor=self.other,
            title="وظیفه جدید",
            body="یک وظیفه برای اقدام به شما تخصیص داده شده است.",
            target_url="/tasks/1/",
        )
        client = Client()
        client.force_login(user)
        response = client.get(reverse("notification_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "وظیفه جدید")
        self.assertEqual(response.context["unread_notification_count"], 1)

    def test_inactive_position_does_not_grant_notification_access_or_menu_link(self):
        for disabled_target in ("position", "unit"):
            with self.subTest(disabled_target=disabled_target):
                user = User.objects.create_user(
                    username=f"notification-inactive-{disabled_target}",
                    password="StrongPass!2026",
                    must_change_password=False,
                )
                unit = OrganizationalUnit.objects.create(
                    code=f"NOTICE-INACTIVE-{disabled_target.upper()}",
                    name="واحد غیرفعال",
                )
                position = OrganizationalPosition.objects.create(
                    unit=unit,
                    code=f"NOTICE-INACTIVE-POS-{disabled_target.upper()}",
                    title="سمت غیرفعال",
                    level=OrganizationalPosition.Level.SPECIALIST,
                )
                PositionAssignment.objects.create(
                    user=user,
                    unit=unit,
                    position=position,
                    valid_from=timezone.localdate(),
                    is_active=True,
                    reason="آزمون رد دسترسی سمت غیرفعال",
                )
                if disabled_target == "position":
                    position.is_active = False
                    position.save(update_fields=["is_active"])
                else:
                    unit.is_active = False
                    unit.save(update_fields=["is_active"])

                client = Client()
                client.force_login(user)
                response = client.get(reverse("notification_list"))
                self.assertEqual(response.status_code, 403)
                dashboard = client.get(reverse("dashboard"))
                self.assertNotContains(dashboard, reverse("notification_list"))

    def test_user_without_operational_role_cannot_access_notification_inbox_or_see_menu_link(self):
        unauthorized = User.objects.create_user(
            username="notification-no-role", password="StrongPass!2026", role="",
            must_change_password=False,
        )
        client = Client()
        client.force_login(unauthorized)
        response = client.get(reverse("notification_list"))
        self.assertEqual(response.status_code, 403)
        dashboard = client.get(reverse("dashboard"))
        self.assertNotContains(dashboard, reverse("notification_list"))

    def test_recipient_can_mark_notification_read_and_is_redirected_to_internal_target(self):
        client = Client()
        client.force_login(self.recipient)
        response = client.post(
            reverse("notification_mark_read", args=[self.notification.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], self.notification.target_url)
        self.notification.refresh_from_db()
        self.assertIsNotNone(self.notification.read_at)

    def test_notification_rejects_backslash_based_external_target(self):
        notification = UserNotification(
            recipient=self.recipient,
            actor=self.other,
            title="مقصد نامعتبر",
            body="آزمون جلوگیری از open redirect",
            target_url="/\\\\evil.example/path",
        )
        with self.assertRaises(ValidationError):
            notification.full_clean()

    def test_legacy_notification_with_unsafe_target_falls_back_to_inbox(self):
        # Simulate a pre-validation or out-of-band row. The view must still
        # reject it even when the notification is already marked as read.
        models.QuerySet.update(
            UserNotification.objects.filter(pk=self.notification.pk),
            target_url="/\\\\evil.example/path",
            read_at=timezone.now(),
        )
        client = Client()
        client.force_login(self.recipient)
        response = client.post(
            reverse("notification_mark_read", args=[self.notification.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("notification_list"))

    def test_other_user_cannot_read_or_mutate_another_users_notification(self):
        client = Client()
        client.force_login(self.other)
        response = client.post(
            reverse("notification_mark_read", args=[self.notification.pk])
        )
        self.assertEqual(response.status_code, 404)
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            UserNotification.objects.filter(pk=self.notification.pk).update(read_at=None)


class AdminAuditTrailTests(TestCase):
    def test_role_assignment_admin_rejects_direct_write_outside_approval_flow(self):
        from django.core.exceptions import PermissionDenied
        from accounts.models import RoleAssignment
        sysadmin = User.objects.create_user(
            username="audit-admin-actor", password="StrongPass!2026",
            is_staff=True, must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=sysadmin, role=RoleAssignment.Role.SYSTEM_ADMIN,
            reason="مدیر سامانه برای آزمون مسدودسازی مسیر مستقیم",
        )
        company = Company.objects.create(code="AUDIT-REP-COMP", name="شرکت ممیزی")
        representative = User.objects.create_user(
            username="audit-representative", password="StrongPass!2026",
            must_change_password=False, company=company,
        )
        model_admin = admin.site._registry[RoleAssignment]
        request = RequestFactory().post("/admin/accounts/roleassignment/add/")
        request.user = sysadmin
        assignment = RoleAssignment(
            user=representative,
            role=RoleAssignment.Role.SUBSIDIARY_REP,
            company=company,
            line_code="health",
            reason="انتصاب آزمایشی برای ممیزی",
        )
        with self.assertRaises(PermissionDenied):
            model_admin.save_model(request, assignment, form=None, change=False)
        self.assertFalse(RoleAssignment.objects.filter(user=representative).exists())
        self.assertFalse(AuditEvent.objects.filter(action="role_assignment_created").exists())

    def test_system_admin_cannot_bypass_head_approval_through_assignment_admin(self):
        from accounts.models import PositionAssignment, RoleAssignment
        administrator = User.objects.create_user(
            username="proposal-only-admin", password="StrongPass!2026",
            is_staff=True, must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=administrator, role=RoleAssignment.Role.SYSTEM_ADMIN,
            reason="مدیر سامانه برای آزمون مسدودسازی مسیر مستقیم",
        )
        request = RequestFactory().get("/admin/accounts/roleassignment/add/")
        request.user = administrator
        role_admin = admin.site._registry[RoleAssignment]
        position_admin = admin.site._registry[PositionAssignment]
        self.assertFalse(role_admin.has_add_permission(request))
        self.assertFalse(role_admin.has_change_permission(request))
        self.assertFalse(position_admin.has_add_permission(request))
        self.assertFalse(position_admin.has_change_permission(request))

    def test_user_admin_does_not_expose_technical_or_legacy_role_switches(self):
        model_admin = admin.site._registry[User]
        request = RequestFactory().get("/admin/accounts/user/add/")
        sysadmin = User.objects.create_user(
            username="user-admin-schema-actor", password="StrongPass!2026",
            is_staff=True, must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=sysadmin, role=RoleAssignment.Role.SYSTEM_ADMIN,
            reason="مدیر سامانه برای آزمون فرم حساب",
        )
        request.user = sysadmin
        form = model_admin.get_form(request)
        self.assertNotIn("is_superuser", form.base_fields)
        self.assertNotIn("is_staff", form.base_fields)
        self.assertNotIn("role", form.base_fields)
        self.assertNotIn("company", form.base_fields)


class RoleNavigationBoundaryTests(TestCase):
    def test_insured_person_does_not_receive_internal_workflow_inbox_navigation(self):
        company = Company.objects.create(code="INSURED-NAV", name="شرکت بیمه‌شده")
        user = User.objects.create_user(
            username="insured-navigation-only", password="StrongPass!2026",
            role="employee", company=company, must_change_password=False,
        )
        client = Client()
        client.force_login(user)
        response = client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "درخواست‌های من")
        self.assertNotContains(response, "صندوق گردش‌کار")


class AdminBusinessRoleBoundaryTests(TestCase):
    def test_superuser_without_active_business_role_cannot_open_admin(self):
        user = User.objects.create_superuser(
            username="technical-superuser-only", email="technical-superuser@example.invalid",
            password="StrongPass!2026",
        )
        # Close the one-time bootstrap window; this test covers an ordinary
        # technical superuser after the first System Admin designation.
        RoleAssignment.objects.create(
            user=user,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            is_active=False,
            reason="سابقه تاریخی برای بستن مسیر راه‌اندازی اولیه",
        )
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get("/admin/").status_code, 403)

    def test_active_department_head_can_open_admin_without_superuser_flag(self):
        user = User.objects.create_user(
            username="business-head-admin", password="StrongPass!2026",
            is_staff=True, must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=user, role=RoleAssignment.Role.DEPARTMENT_HEAD,
            reason="دسترسی مدیریتی بر اساس انتصاب معتبر",
        )
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get("/admin/").status_code, 200)

    def test_staff_flag_without_global_role_cannot_open_admin(self):
        user = User.objects.create_user(
            username="staff-no-business-role", password="StrongPass!2026",
            is_staff=True, must_change_password=False,
        )
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get("/admin/").status_code, 403)

    def test_future_global_appointment_sets_technical_staff_flag_but_not_early_access(self):
        user = User.objects.create_user(
            username="future-head-admin", password="StrongPass!2026",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=user, role=RoleAssignment.Role.DEPARTMENT_HEAD,
            valid_from=timezone.localdate() + timedelta(days=1),
            reason="انتصاب آتی رئیس اداره",
        )
        user.refresh_from_db()
        self.assertTrue(user.is_staff)
        client = Client()
        client.force_login(user)
        self.assertEqual(client.get("/admin/").status_code, 403)

class LegacyRoleAssignmentMigrationCommandTests(TestCase):
    def test_command_is_dry_run_by_default(self):
        from io import StringIO
        from django.core.management import call_command

        user = User.objects.create_user(
            username="legacy-admin-dry-run",
            password="StrongPass!2026",
            role="system_admin",
            must_change_password=False,
        )
        output = StringIO()

        call_command("migrate_legacy_role_assignments", stdout=output)

        self.assertFalse(RoleAssignment.objects.filter(user=user).exists())
        user.refresh_from_db()
        self.assertFalse(user.is_staff)
        self.assertIn("DRY RUN", output.getvalue())

    def test_apply_creates_global_assignment_and_is_idempotent(self):
        from io import StringIO
        from django.core.management import call_command

        user = User.objects.create_user(
            username="legacy-admin-apply",
            password="StrongPass!2026",
            role="system_admin",
            must_change_password=False,
        )

        call_command(
            "migrate_legacy_role_assignments",
            apply=True,
            stdout=StringIO(),
        )
        call_command(
            "migrate_legacy_role_assignments",
            apply=True,
            stdout=StringIO(),
        )

        self.assertEqual(
            RoleAssignment.objects.filter(
                user=user,
                role=RoleAssignment.Role.SYSTEM_ADMIN,
            ).count(),
            1,
        )
        user.refresh_from_db()
        self.assertTrue(user.is_staff)

    def test_company_representative_migration_requires_proven_employment_scope(self):
        from io import StringIO
        from django.core.management import call_command
        from datetime import timedelta
        from organizations.models import PersonEmployment

        today = timezone.localdate()
        company = Company.objects.create(
            code="LEGACY-REP-COMP",
            name="شرکت نماینده قدیمی",
        )
        user = User.objects.create_user(
            username="legacy-company-rep",
            password="StrongPass!2026",
            role="subsidiary_rep",
            company=company,
            must_change_password=False,
        )
        person = Person.objects.create(
            company=company,
            user=user,
            national_id="7777777777",
            first_name="نماینده",
            last_name="قدیمی",
            birth_date=date(1988, 1, 1),
        )
        employment = PersonEmployment.objects.create(
            person=person,
            company=company,
            valid_from=today - timedelta(days=365),
            valid_until=today + timedelta(days=30),
            status=PersonEmployment.Status.ACTIVE,
        )

        call_command(
            "migrate_legacy_role_assignments",
            apply=True,
            user_id=user.pk,
            stdout=StringIO(),
        )

        assignment = RoleAssignment.objects.get(user=user)
        self.assertEqual(assignment.role, RoleAssignment.Role.SUBSIDIARY_REP)
        self.assertEqual(assignment.company_id, company.pk)
        self.assertEqual(assignment.line_code, "*")
        self.assertEqual(assignment.valid_until, employment.valid_until)

    def test_specialist_without_line_scope_is_not_granted_broad_access(self):
        from io import StringIO
        from django.core.management import call_command

        user = User.objects.create_user(
            username="legacy-specialist-ambiguous",
            password="StrongPass!2026",
            role="insurance_specialist",
            must_change_password=False,
        )
        output = StringIO()

        call_command(
            "migrate_legacy_role_assignments",
            apply=True,
            user_id=user.pk,
            stdout=output,
        )

        self.assertFalse(RoleAssignment.objects.filter(user=user).exists())
        self.assertIn("line_code", output.getvalue())

    def test_removed_legacy_roles_are_never_mapped_to_a_new_business_role(self):
        from io import StringIO
        from django.core.management import call_command

        for legacy_role in ("finance", "legal", "auditor"):
            with self.subTest(legacy_role=legacy_role):
                user = User.objects.create_user(
                    username=f"legacy-{legacy_role}",
                    password="StrongPass!2026",
                    role=legacy_role,
                    must_change_password=False,
                )
                output = StringIO()
                call_command(
                    "migrate_legacy_role_assignments",
                    apply=True,
                    user_id=user.pk,
                    stdout=output,
                )
                self.assertFalse(RoleAssignment.objects.filter(user=user).exists())
                self.assertIn("حذف شده", output.getvalue())




class AssignmentAuthorizationHardeningTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = User.objects.create_user(
            username="position-hardening-user",
            password="StrongPass!2026",
            must_change_password=False,
        )
        self.unit = OrganizationalUnit.objects.create(
            code="AUTH-HARDENING-UNIT",
            name="واحد آزمون کنترل دسترسی",
        )
        self.position = OrganizationalPosition.objects.create(
            unit=self.unit,
            code="AUTH-HARDENING-POS",
            title="سمت آزمون",
            level=OrganizationalPosition.Level.SPECIALIST,
        )

    def test_inactive_unit_never_produces_an_active_position_assignment(self):
        assignment = PositionAssignment.objects.create(
            user=self.user, unit=self.unit, position=self.position,
            line_code="health", valid_from=self.today,
            reason="آزمون فیلتر واحد غیرفعال",
        )
        self.unit.is_active = False
        self.unit.save(update_fields=["is_active"])
        from accounts.access import active_position_assignments
        self.assertFalse(active_position_assignments(self.user).filter(pk=assignment.pk).exists())

    def test_inactive_position_never_produces_an_active_position_assignment(self):
        assignment = PositionAssignment.objects.create(
            user=self.user, unit=self.unit, position=self.position,
            line_code="health", valid_from=self.today,
            reason="آزمون فیلتر سمت غیرفعال",
        )
        self.position.is_active = False
        self.position.save(update_fields=["is_active"])
        from accounts.access import active_position_assignments
        self.assertFalse(active_position_assignments(self.user).filter(pk=assignment.pk).exists())

    def test_new_active_assignment_cannot_target_inactive_unit_or_position(self):
        self.unit.is_active = False
        self.unit.save(update_fields=["is_active"])
        with self.assertRaises(ValidationError):
            PositionAssignment.objects.create(
                user=self.user, unit=self.unit, position=self.position,
                line_code="health", valid_from=self.today,
                reason="نباید به واحد غیرفعال منتسب شود",
            )

    def test_cross_company_exception_cannot_be_self_approved(self):
        company_a = Company.objects.create(code="AUTH-APPROVAL-A", name="شرکت الف")
        company_b = Company.objects.create(code="AUTH-APPROVAL-B", name="شرکت ب")
        representative = User.objects.create_user(
            username="auth-approval-representative", password="StrongPass!2026",
            company=company_a, must_change_password=False,
        )
        administrator = User.objects.create_user(
            username="auth-approval-admin", password="StrongPass!2026",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=administrator, role=RoleAssignment.Role.SYSTEM_ADMIN,
            valid_from=self.today, reason="مدیر سامانه برای آزمون تأیید مستقل",
        )
        RoleAssignment.objects.create(
            user=representative, role=RoleAssignment.Role.SUBSIDIARY_REP,
            company=company_a, line_code="health", valid_from=self.today,
            valid_until=self.today + timedelta(days=10),
            reason="انتصاب اولیه در شرکت الف",
        )
        with self.assertRaises(ValidationError) as raised:
            RoleAssignment.objects.create(
                user=representative, role=RoleAssignment.Role.SUBSIDIARY_REP,
                company=company_b, line_code="motor",
                valid_from=self.today + timedelta(days=1),
                valid_until=self.today + timedelta(days=20),
                reason="استثنای چندشرکتی با محدوده و تاریخ مشخص",
                granted_by=administrator, exception_approved_by=representative,
            )
        self.assertIn("exception_approved_by", raised.exception.message_dict)


class AuditLogAuthorizationHardeningTests(TestCase):
    def test_staff_flag_without_global_business_role_cannot_view_audit_log(self):
        from auditlog.admin import AuditEventAdmin
        user = User.objects.create_user(
            username="audit-staff-without-role", password="StrongPass!2026",
            is_staff=True, must_change_password=False,
        )
        request = RequestFactory().get("/admin/auditlog/auditevent/")
        request.user = user
        model_admin = AuditEventAdmin(AuditEvent, admin.site)
        self.assertFalse(model_admin.has_view_permission(request))

    def test_active_global_business_role_can_view_audit_log(self):
        from auditlog.admin import AuditEventAdmin
        user = User.objects.create_user(
            username="audit-global-role", password="StrongPass!2026",
            is_staff=True, must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=user, role=RoleAssignment.Role.DEPARTMENT_HEAD,
            valid_from=timezone.localdate(),
            reason="رئیس اداره برای آزمون مشاهده گزارش رویدادها",
        )
        request = RequestFactory().get("/admin/auditlog/auditevent/")
        request.user = user
        model_admin = AuditEventAdmin(AuditEvent, admin.site)
        self.assertTrue(model_admin.has_view_permission(request))

class AuthorizationAssignmentBulkWriteGuardTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = User.objects.create_user(
            username="assignment-write-guard",
            password="StrongPass!2026",
            must_change_password=False,
        )
        self.role_assignment = RoleAssignment.objects.create(
            user=self.user,
            role=RoleAssignment.Role.DEPARTMENT_HEAD,
            valid_from=self.today,
            reason="انتصاب برای آزمون محافظت از نوشتن گروهی",
        )
        self.unit = OrganizationalUnit.objects.create(
            code="WRITE-GUARD-UNIT",
            name="واحد آزمون محافظت نوشتن",
        )
        self.position = OrganizationalPosition.objects.create(
            unit=self.unit,
            code="WRITE-GUARD-POS",
            title="سمت آزمون",
            level=OrganizationalPosition.Level.SPECIALIST,
        )
        self.position_assignment = PositionAssignment.objects.create(
            user=self.user,
            unit=self.unit,
            position=self.position,
            line_code="health",
            valid_from=self.today,
            reason="انتصاب سمت برای آزمون محافظت از نوشتن گروهی",
        )

    def test_role_assignment_rejects_bulk_mutation_and_deletion(self):
        with self.assertRaises(ValidationError):
            RoleAssignment.objects.filter(pk=self.role_assignment.pk).update(
                is_active=False,
            )
        with self.assertRaises(ValidationError):
            RoleAssignment.objects.bulk_update(
                [self.role_assignment],
                ["is_active"],
            )
        with self.assertRaises(ValidationError):
            RoleAssignment.objects.bulk_create([
                RoleAssignment(
                    user=self.user,
                    role=RoleAssignment.Role.INSURANCE_SPECIALIST,
                    line_code="health",
                    valid_from=self.today,
                    reason="نباید از مسیر bulk ساخته شود",
                )
            ])
        with self.assertRaises(ValidationError):
            RoleAssignment.objects.filter(pk=self.role_assignment.pk).delete()
        with self.assertRaises(ValidationError):
            self.role_assignment.delete()

        self.role_assignment.refresh_from_db()
        self.assertTrue(self.role_assignment.is_active)

    def test_position_assignment_rejects_bulk_mutation_and_deletion(self):
        with self.assertRaises(ValidationError):
            PositionAssignment.objects.filter(pk=self.position_assignment.pk).update(
                is_active=False,
            )
        with self.assertRaises(ValidationError):
            PositionAssignment.objects.bulk_update(
                [self.position_assignment],
                ["is_active"],
            )
        with self.assertRaises(ValidationError):
            PositionAssignment.objects.bulk_create([
                PositionAssignment(
                    user=self.user,
                    unit=self.unit,
                    position=self.position,
                    line_code="health",
                    valid_from=self.today,
                    reason="نباید از مسیر bulk ساخته شود",
                )
            ])
        with self.assertRaises(ValidationError):
            PositionAssignment.objects.filter(pk=self.position_assignment.pk).delete()
        with self.assertRaises(ValidationError):
            self.position_assignment.delete()

        self.position_assignment.refresh_from_db()
        self.assertTrue(self.position_assignment.is_active)

class InitialSystemAdminBootstrapCommandTests(TestCase):
    def test_retired_command_fails_closed_without_creating_accounts_or_assignments(self):
        from django.core.management import call_command, CommandError

        technical_admin = User.objects.create_superuser(
            username="bootstrap-root",
            password="StrongBootstrap!2026",
        )
        with patch("builtins.input") as prompt:
            with self.assertRaises(CommandError):
                call_command("bootstrap_first_system_admin", stdout=StringIO())
        prompt.assert_not_called()
        self.assertEqual(User.objects.count(), 1)
        self.assertTrue(User.objects.get(pk=technical_admin.pk).is_superuser)
        self.assertFalse(RoleAssignment.objects.exists())


class InitialSystemAdminDesignationAdminTests(TestCase):
    def setUp(self):
        from django.test import RequestFactory

        self.today = timezone.localdate()
        self.technical_admin = User.objects.create_superuser(
            username="bootstrap-root",
            password="StrongBootstrap!2026",
        )
        self.technical_admin.must_change_password = False
        self.technical_admin.save(update_fields=["must_change_password"])
        self.candidate = User.objects.create_user(
            username="1234567890",
            password="StrongCandidate!2026",
            national_id="1234567890",
            first_name="مدیر",
            last_name="عملیاتی",
            is_active=True,
            is_staff=False,
            must_change_password=False,
        )
        self.factory = RequestFactory()
        self.model_admin = admin.site._registry[RoleAssignment]
        self.request = self.factory.get("/admin/accounts/roleassignment/add/")
        self.request.user = self.technical_admin

    def test_bootstrap_superuser_sees_only_the_one_time_system_admin_designation(self):
        from accounts.admin import InitialSystemAdminAssignmentForm

        self.assertTrue(self.model_admin.has_module_permission(self.request))
        self.assertTrue(self.model_admin.has_add_permission(self.request))
        self.assertTrue(self.model_admin.has_view_permission(self.request))
        self.assertFalse(self.model_admin.has_change_permission(self.request))
        self.assertFalse(self.model_admin.has_delete_permission(self.request))
        self.assertEqual(
            set(self.model_admin.get_queryset(self.request).values_list("pk", flat=True)),
            set(),
        )
        form_class = self.model_admin.get_form(self.request)
        # ModelAdmin.get_form() returns a generated ModelForm subclass;\n        # verify the restricted bootstrap form is its base, not exact identity.\n        self.assertTrue(issubclass(form_class, InitialSystemAdminAssignmentForm))
        form = form_class()
        self.assertEqual(
            list(form.fields["role"].choices),
            [(RoleAssignment.Role.SYSTEM_ADMIN, RoleAssignment.Role.SYSTEM_ADMIN.label)],
        )
        self.assertEqual(
            list(form.fields["user"].queryset.values_list("pk", flat=True)),
            [self.candidate.pk],
        )
        from django.test import Client
        client = Client()
        client.force_login(self.technical_admin)
        index_response = client.get("/admin/")
        self.assertEqual(index_response.status_code, 302)
        self.assertEqual(index_response["Location"], "/admin/accounts/roleassignment/add/")
        response = client.get("/admin/accounts/roleassignment/add/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "مدیر سامانه")
        self.assertEqual(client.get("/admin/accounts/user/").status_code, 403)
        self.assertEqual(client.get("/admin/auth/group/").status_code, 403)

    def test_admin_post_finishes_setup_and_redirects_bootstrap_superuser_out_of_admin(self):
        from django.test import Client

        client = Client()
        client.force_login(self.technical_admin)
        response = client.post("/admin/accounts/roleassignment/add/", data={
            "user": str(self.candidate.pk),
            "role": RoleAssignment.Role.SYSTEM_ADMIN,
            "valid_from": self.today.isoformat(),
            "valid_until": "",
            "is_active": "on",
            "reason": "انتخاب مدیر سامانه با مجوز مدیریت سازمان",
            "_save": "ذخیره",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        assignment = RoleAssignment.objects.get(
            user=self.candidate,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
        )
        self.assertEqual(assignment.granted_by_id, self.technical_admin.pk)
        self.assertTrue(User.objects.get(pk=self.candidate.pk).is_staff)

    def test_superuser_can_designate_one_active_non_superuser_and_is_audited(self):
        from accounts.admin import InitialSystemAdminAssignmentForm

        form = InitialSystemAdminAssignmentForm(data={
            "user": str(self.candidate.pk),
            "role": RoleAssignment.Role.SYSTEM_ADMIN,
            "valid_from": self.today.isoformat(),
            "valid_until": "",
            "is_active": "on",
            "reason": "انتخاب مدیر سامانه با مجوز مدیریت سازمان",
        })
        self.assertTrue(form.is_valid(), form.errors)
        assignment = form.save(commit=False)
        self.model_admin.save_model(
            self.request, assignment, form, change=False
        )

        assignment.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(assignment.role, RoleAssignment.Role.SYSTEM_ADMIN)
        self.assertEqual(assignment.granted_by_id, self.technical_admin.pk)
        self.assertIsNone(assignment.approved_by_id)
        self.assertTrue(self.candidate.is_staff)
        self.assertFalse(self.candidate.is_superuser)
        event = AuditEvent.objects.get(
            action="accounts.initial_system_admin_designated",
            object_id=str(assignment.pk),
        )
        self.assertEqual(event.actor_id, self.technical_admin.pk)
        self.assertEqual(event.after_data["role"], RoleAssignment.Role.SYSTEM_ADMIN)

    def test_initial_form_rejects_superuser_as_operational_admin(self):
        from accounts.admin import InitialSystemAdminAssignmentForm

        form = InitialSystemAdminAssignmentForm(data={
            "user": str(self.technical_admin.pk),
            "role": RoleAssignment.Role.SYSTEM_ADMIN,
            "valid_from": self.today.isoformat(),
            "valid_until": "",
            "is_active": "on",
            "reason": "تلاش برای انتصاب حساب فنی به‌عنوان حساب عملیاتی",
        })
        self.assertFalse(form.is_valid())
        self.assertIn("user", form.errors)

    def test_superuser_bootstrap_access_closes_after_first_system_admin_history(self):
        from django.test import Client

        RoleAssignment.objects.create(
            user=self.candidate,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            valid_from=self.today,
            reason="انتصاب موجود برای آزمون قفل‌شدن راه‌اندازی",
        )
        client = Client()
        client.force_login(self.technical_admin)
        self.assertEqual(client.get("/admin/").status_code, 403)
        self.assertFalse(self.model_admin.has_module_permission(self.request))

    def test_non_admin_staff_user_cannot_open_assignment_admin(self):
        from django.test import Client

        ordinary_staff = User.objects.create_user(
            username="ordinary-staff",
            password="OrdinaryStaff!2026",
            is_staff=True,
            is_superuser=False,
            must_change_password=False,
        )
        client = Client()
        client.force_login(ordinary_staff)
        self.assertEqual(client.get("/admin/").status_code, 403)


class SystemAdminUserProvisioningFormTests(TestCase):
    def test_admin_add_form_collects_national_identity_and_forces_safe_defaults(self):
        from accounts.admin import SystemAdminUserCreationForm

        form = SystemAdminUserCreationForm(data={
            "username": "1234567890",
            "first_name": "کاربر",
            "last_name": "آزمایشی",
            "national_id": "1234567890",
            "mobile": "09123456789",
            "password1": "Another-Strong-Password-2026!",
            "password2": "Another-Strong-Password-2026!",
        })
        self.assertTrue(form.is_valid(), form.errors)
        user = form.save()

        self.assertEqual(user.username, "1234567890")
        self.assertEqual(user.national_id, "1234567890")
        self.assertEqual(user.mobile, "09123456789")
        self.assertTrue(user.check_password("09123456789"))
        self.assertFalse(user.check_password("Another-Strong-Password-2026!"))
        self.assertTrue(user.is_active)
        self.assertTrue(user.must_change_password)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertFalse(RoleAssignment.objects.filter(user=user).exists())

    def test_admin_add_form_rejects_username_national_id_mismatch(self):
        from accounts.admin import SystemAdminUserCreationForm

        form = SystemAdminUserCreationForm(data={
            "username": "1234567890",
            "first_name": "کاربر",
            "last_name": "آزمایشی",
            "national_id": "0987654321",
            "mobile": "09123456789",
            "password1": "Another-Strong-Password-2026!",
            "password2": "Another-Strong-Password-2026!",
        })
        self.assertFalse(form.is_valid())
        self.assertIn("national_id", form.errors)

    def test_admin_add_form_rejects_blank_names_and_duplicate_username(self):
        from accounts.admin import SystemAdminUserCreationForm

        base = {
            "username": "1234567890",
            "first_name": "   ",
            "last_name": "آزمایشی",
            "national_id": "1234567890",
            "mobile": "09123456789",
            "password1": "Another-Strong-Password-2026!",
            "password2": "Another-Strong-Password-2026!",
        }
        form = SystemAdminUserCreationForm(data=base)
        self.assertFalse(form.is_valid())
        self.assertIn("first_name", form.errors)

        User.objects.create_user(
            username="1234567890",
            password="Already-Changed-Test-Password-2026!",
            national_id="1234567890",
            mobile="09123456789",
            must_change_password=False,
        )
        base["first_name"] = "کاربر"
        duplicate = SystemAdminUserCreationForm(data=base)
        self.assertFalse(duplicate.is_valid())
        self.assertIn("national_id", duplicate.errors)

    def test_admin_add_form_rejects_national_id_already_used_by_legacy_username(self):
        from accounts.admin import SystemAdminUserCreationForm

        User.objects.create_user(
            username="legacy-account",
            password="StrongPass!2026",
            national_id="1234567890",
            must_change_password=False,
        )
        form = SystemAdminUserCreationForm(data={
            "username": "1234567890",
            "first_name": "کاربر",
            "last_name": "آزمایشی",
            "national_id": "1234567890",
            "mobile": "09123456789",
            "password1": "Another-Strong-Password-2026!",
            "password2": "Another-Strong-Password-2026!",
        })
        self.assertFalse(form.is_valid())
        self.assertIn("national_id", form.errors)

    def test_user_admin_add_form_exposes_identity_fields_but_no_technical_privileges(self):
        model_admin = admin.site._registry[User]
        request = RequestFactory().get("/admin/accounts/user/add/")
        administrator = User.objects.create_user(
            username="0000000011",
            password="Already-Changed-Admin-Password-2026!",
            national_id="0000000011",
            mobile="09120000011",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=administrator,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            valid_from=timezone.localdate(),
            reason="مدیر سامانه برای آزمون فرم ایجاد حساب",
        )
        request.user = administrator
        form = model_admin.get_form(request)
        self.assertTrue({"username", "first_name", "last_name", "national_id", "mobile"} <= set(form.base_fields))
        self.assertNotIn("password1", form.base_fields)
        self.assertNotIn("password2", form.base_fields)
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertNotIn("is_staff", form.base_fields)
        self.assertNotIn("is_superuser", form.base_fields)
        self.assertNotIn("role", form.base_fields)
