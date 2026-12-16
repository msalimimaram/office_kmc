import re
from unittest.mock import patch

from django.contrib import admin
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, RoleAssignment
from auditlog.models import AuditEvent


class AccountRecoveryFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="1234567890",
            national_id="1234567890",
            mobile="09123456789",
            password="Old-Password!2026",
            first_name="کاربر",
            last_name="آزمایشی",
            must_change_password=False,
        )

    def _code(self, call):
        return re.search(r"(?<!\d)(\d{6})(?!\d)", call.args[1]).group(1)

    @patch("accounts.recovery.send_sms")
    def test_user_verifies_old_and_new_mobile_then_resets_password(self, send_sms_mock):
        response = self.client.post(
            reverse("account_recovery"),
            {"national_id": self.user.national_id},
        )
        self.assertRedirects(response, reverse("account_recovery_verify"))
        old_code = self._code(send_sms_mock.call_args)
        self.assertEqual(send_sms_mock.call_args.args[0], self.user.mobile)

        challenge = self.client.session["account_recovery_national_id"]
        from accounts.recovery import _challenge_cache_key
        from django.core.cache import cache as recovery_cache
        stored = recovery_cache.get(_challenge_cache_key(challenge))
        self.assertNotEqual(stored["code_digest"], old_code)

        response = self.client.post(reverse("account_recovery_verify"), {"code": old_code})
        self.assertRedirects(response, reverse("account_recovery_mobile"))

        response = self.client.post(
            reverse("account_recovery_mobile"),
            {"mobile": "09129998877"},
        )
        self.assertRedirects(response, reverse("account_recovery_complete"))
        new_code = self._code(send_sms_mock.call_args)
        self.assertEqual(send_sms_mock.call_args.args[0], "09129998877")

        response = self.client.post(reverse("account_recovery_complete"), {
            "code": new_code,
            "new_password": "New-Strong-Password!2026",
            "confirm_password": "New-Strong-Password!2026",
        })
        self.assertRedirects(response, reverse("login"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.mobile, "09129998877")
        self.assertTrue(self.user.check_password("New-Strong-Password!2026"))
        self.assertFalse(self.user.must_change_password)

    @patch("accounts.recovery.send_sms")
    def test_unknown_national_id_uses_same_verification_response_without_sending_sms(self, send_sms_mock):
        response = self.client.post(
            reverse("account_recovery"),
            {"national_id": "9999999999"},
        )
        self.assertRedirects(response, reverse("account_recovery_verify"))
        self.assertEqual(send_sms_mock.call_count, 0)

    @patch("accounts.recovery.send_sms")
    def test_invalid_old_mobile_code_cannot_start_mobile_change(self, send_sms_mock):
        self.client.post(reverse("account_recovery"), {"national_id": self.user.national_id})
        response = self.client.post(reverse("account_recovery_verify"), {"code": "000000"})
        self.assertRedirects(response, reverse("account_recovery_verify"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.mobile, "09123456789")
        self.assertTrue(self.user.check_password("Old-Password!2026"))
        self.assertEqual(send_sms_mock.call_count, 1)

    @patch("accounts.recovery.send_sms")
    def test_new_mobile_already_owned_by_another_user_is_rejected(self, send_sms_mock):
        other = User.objects.create_user(
            username="0987654321", national_id="0987654321",
            mobile="09121112222", password="Other-Password!2026",
            must_change_password=False,
        )
        self.client.post(reverse("account_recovery"), {"national_id": self.user.national_id})
        old_code = self._code(send_sms_mock.call_args)
        self.client.post(reverse("account_recovery_verify"), {"code": old_code})
        response = self.client.post(
            reverse("account_recovery_mobile"),
            {"mobile": other.mobile},
        )
        self.assertRedirects(response, reverse("account_recovery_mobile"))
        self.assertEqual(send_sms_mock.call_count, 1)
        self.user.refresh_from_db()
        self.assertEqual(self.user.mobile, "09123456789")


class TechnicalSuperuserAdminAccessTests(TestCase):
    def setUp(self):
        self.technical_admin = User.objects.create_superuser(
            username="technical-root",
            password="Technical-Root!2026",
        )
        self.technical_admin.must_change_password = False
        self.technical_admin.save(update_fields=["must_change_password"])
        self.operational_admin = User.objects.create_user(
            username="operational-admin",
            password="Operational!2026",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.operational_admin,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            valid_from=timezone.localdate(),
            reason="حساب مدیر سامانه برای آزمون دسترسی فنی",
        )
        self.client.force_login(self.technical_admin)

    def test_technical_superuser_can_open_admin_after_operational_admin_bootstrap(self):
        response = self.client.get("/admin/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "accounts")

    def test_technical_superuser_can_view_users_and_technical_permissions(self):
        response = self.client.get("/admin/accounts/user/")
        self.assertEqual(response.status_code, 200)
        model_admin = admin.site._registry[User]
        request = type("Request", (), {"user": self.technical_admin})()
        self.assertTrue(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))
        self.assertEqual(self.client.get("/admin/accounts/user/add/").status_code, 200)
        fieldsets = model_admin.get_fieldsets(request)
        technical_fields = {
            field
            for _title, options in fieldsets
            for field in options.get("fields", ())
        }
        self.assertIn("is_superuser", technical_fields)

    def test_audit_events_are_visible_but_not_editable(self):
        model_admin = admin.site._registry[AuditEvent]
        request = type("Request", (), {"user": self.technical_admin})()
        self.assertTrue(model_admin.has_view_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))
