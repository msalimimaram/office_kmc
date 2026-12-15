from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.access import has_role
from accounts.models import (
    AppointmentProposal,
    OrganizationalPosition,
    OrganizationalUnit,
    PositionAssignment,
    RoleAssignment,
    User,
)
from accounts.provisioning import provision_insured_person_account
from organizations.models import Company, Person, PersonEmployment


class InsuredPersonAccountProvisioningTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            code="IDENTITY-CO",
            name="شرکت آزمون هویت",
        )
        self.admin = User.objects.create_user(
            username="0000000001",
            password="09120000001",
            national_id="0000000001",
            mobile="09120000001",
            must_change_password=True,
        )
        RoleAssignment.objects.create(
            user=self.admin,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            valid_from=timezone.localdate(),
            reason="مدیر سامانه برای آزمون ایجاد حساب",
        )
        self.person = Person.objects.create(
            company=self.company,
            national_id="1234567890",
            first_name="کارمند",
            last_name="آزمایشی",
            birth_date=date(1990, 1, 1),
            mobile="09123456789",
            is_insured=True,
            is_active=True,
        )
        PersonEmployment.objects.create(
            person=self.person,
            company=self.company,
            personnel_code="T-100",
            valid_from=timezone.localdate(),
            status=PersonEmployment.Status.ACTIVE,
            created_by=self.admin,
            approved_by=self.admin,
        )

    def test_new_account_uses_national_id_and_hashed_mobile_then_forces_reset(self):
        user = provision_insured_person_account(
            self.person,
            company=self.company,
            actor=self.admin,
            source_reference="TEST-ROSTER",
        )

        self.assertEqual(user.username, self.person.national_id)
        self.assertEqual(user.national_id, self.person.national_id)
        self.assertEqual(user.mobile, self.person.mobile)
        self.assertTrue(user.must_change_password)
        self.assertTrue(user.check_password(self.person.mobile))
        self.assertNotEqual(user.password, self.person.mobile)
        self.assertEqual(self.person.__class__.objects.get(pk=self.person.pk).user_id, user.pk)
        self.assertTrue(RoleAssignment.objects.filter(
            user=user,
            role=RoleAssignment.Role.INSURED_PERSON,
            company=self.company,
            is_active=True,
        ).exists())

    def test_updating_mobile_does_not_reset_existing_password(self):
        user = provision_insured_person_account(
            self.person,
            company=self.company,
            actor=self.admin,
        )
        original_password_hash = user.password
        self.person.mobile = "09123456780"
        self.person.save(update_fields=["mobile", "updated_at"])

        updated_user = provision_insured_person_account(
            self.person,
            company=self.company,
            actor=self.admin,
        )

        self.assertEqual(updated_user.mobile, "09123456780")
        self.assertEqual(updated_user.password, original_password_hash)
        self.assertTrue(updated_user.check_password("09123456789"))
        self.assertFalse(updated_user.check_password("09123456780"))

    def test_invalid_mobile_prevents_account_creation(self):
        self.person.mobile = "12345"
        self.person.save(update_fields=["mobile", "updated_at"])

        with self.assertRaises(ValidationError):
            provision_insured_person_account(
                self.person,
                company=self.company,
                actor=self.admin,
            )
        self.assertFalse(User.objects.filter(username=self.person.national_id).exists())


class OrganizationalPositionCapacityTests(TestCase):
    def setUp(self):
        self.unit = OrganizationalUnit.objects.get(code="insurance-department")
        self.single_position = OrganizationalPosition.objects.get(
            unit=self.unit,
            code="health-supervisor",
        )
        self.multi_position = OrganizationalPosition.objects.get(
            unit=self.unit,
            code="health-specialist",
        )
        self.user_one = User.objects.create_user(
            username="1234567001",
            password="09123456701",
            national_id="1234567001",
            mobile="09123456701",
            must_change_password=True,
        )
        self.user_two = User.objects.create_user(
            username="1234567002",
            password="09123456702",
            national_id="1234567002",
            mobile="09123456702",
            must_change_password=True,
        )

    def test_single_holder_position_rejects_overlapping_second_person(self):
        PositionAssignment.objects.create(
            user=self.user_one,
            unit=self.unit,
            position=self.single_position,
            line_code="health",
            valid_from=timezone.localdate(),
            reason="انتصاب اول برای آزمون",
        )
        with self.assertRaises(ValidationError):
            PositionAssignment.objects.create(
                user=self.user_two,
                unit=self.unit,
                position=self.single_position,
                line_code="health",
                valid_from=timezone.localdate(),
                reason="انتصاب دوم برای آزمون",
            )

    def test_specialist_position_allows_multiple_concurrent_holders(self):
        self.assertTrue(self.multi_position.allow_multiple_holders)
        first = PositionAssignment.objects.create(
            user=self.user_one,
            unit=self.unit,
            position=self.multi_position,
            line_code="health",
            valid_from=timezone.localdate(),
            reason="کارشناس اول",
        )
        second = PositionAssignment.objects.create(
            user=self.user_two,
            unit=self.unit,
            position=self.multi_position,
            line_code="health",
            valid_from=timezone.localdate(),
            reason="کارشناس دوم",
        )
        self.assertNotEqual(first.pk, second.pk)

    def test_line_head_is_a_manager_only_in_its_line_scope(self):
        from accounts.access import is_unit_manager

        line_head = OrganizationalPosition.objects.get(
            unit=self.unit,
            code="health-head",
        )
        PositionAssignment.objects.create(
            user=self.user_one,
            unit=self.unit,
            position=line_head,
            line_code="health",
            valid_from=timezone.localdate(),
            reason="رئیس رشته درمان",
        )
        self.assertTrue(is_unit_manager(self.user_one, line_code="health"))
        self.assertFalse(is_unit_manager(self.user_one, line_code="life"))

    def test_global_department_head_is_not_a_line_unit_manager(self):
        from accounts.access import is_unit_manager

        department_head = OrganizationalPosition.objects.get(
            unit=self.unit,
            code="department-head",
        )
        PositionAssignment.objects.create(
            user=self.user_one,
            unit=self.unit,
            position=department_head,
            line_code="",
            valid_from=timezone.localdate(),
            reason="رئیس اداره بیمه",
        )
        self.assertFalse(is_unit_manager(self.user_one))

    def test_global_department_head_role_cannot_be_attached_to_a_line_position(self):
        with self.assertRaises(ValidationError):
            RoleAssignment.objects.create(
                user=self.user_one,
                role=RoleAssignment.Role.DEPARTMENT_HEAD,
                organizational_unit=self.unit,
                position=self.single_position,
                line_code="health",
                valid_from=timezone.localdate(),
                reason="تطبیق نقش و سمت",
            )

    def test_role_assignment_path_cannot_bypass_existing_position_appointment(self):
        PositionAssignment.objects.create(
            user=self.user_one,
            unit=self.unit,
            position=self.single_position,
            line_code="health",
            valid_from=timezone.localdate(),
            reason="انتصاب قبلی سازمانی",
        )
        with self.assertRaises(ValidationError):
            RoleAssignment.objects.create(
                user=self.user_two,
                role=RoleAssignment.Role.INSURANCE_SPECIALIST,
                organizational_unit=self.unit,
                position=self.single_position,
                line_code="health",
                valid_from=timezone.localdate(),
                reason="دسترسی دوم به سمت تک‌نفره",
            )

    def test_position_assignment_path_cannot_bypass_existing_access_assignment(self):
        RoleAssignment.objects.create(
            user=self.user_one,
            role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            organizational_unit=self.unit,
            position=self.single_position,
            line_code="health",
            valid_from=timezone.localdate(),
            reason="دسترسی قبلی سازمانی",
        )
        with self.assertRaises(ValidationError):
            PositionAssignment.objects.create(
                user=self.user_two,
                unit=self.unit,
                position=self.single_position,
                line_code="health",
                valid_from=timezone.localdate(),
                reason="انتصاب دوم در سمت تک‌نفره",
            )

    def test_role_assignment_admin_path_also_rejects_second_single_post_holder(self):
        RoleAssignment.objects.create(
            user=self.user_one,
            role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            organizational_unit=self.unit,
            position=self.single_position,
            line_code="health",
            valid_from=timezone.localdate(),
            reason="دسترسی سرپرست اول",
        )
        with self.assertRaises(ValidationError):
            RoleAssignment.objects.create(
                user=self.user_two,
                role=RoleAssignment.Role.INSURANCE_SPECIALIST,
                organizational_unit=self.unit,
                position=self.single_position,
                line_code="health",
                valid_from=timezone.localdate(),
                reason="دسترسی سرپرست دوم",
            )


class PersonnelAssignmentViewTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(
            code="PERSONNEL-CO",
            name="شرکت آزمون انتصاب",
        )
        self.admin = User.objects.create_user(
            username="0000000002",
            password="Already-Changed-Admin-Password-2026!",
            national_id="0000000002",
            mobile="09120000002",
            must_change_password=False,
        )
        RoleAssignment.objects.create(
            user=self.admin,
            role=RoleAssignment.Role.SYSTEM_ADMIN,
            valid_from=timezone.localdate(),
            reason="مدیر سامانه برای آزمون انتصاب",
        )
        self.person = Person.objects.create(
            company=self.company,
            national_id="1234567891",
            first_name="کارشناس",
            last_name="درمان",
            birth_date=date(1991, 2, 2),
            mobile="09123456781",
            is_insured=True,
            is_active=True,
        )
        PersonEmployment.objects.create(
            person=self.person,
            company=self.company,
            personnel_code="P-101",
            valid_from=timezone.localdate(),
            status=PersonEmployment.Status.ACTIVE,
            created_by=self.admin,
            approved_by=self.admin,
        )
        self.client = Client()
        self.client.force_login(self.admin)


        self.head = User.objects.create_user(
            username="0000000088",
            password="Department-Head-Password-2026!",
            national_id="0000000088",
            must_change_password=False,
        )
        unit = OrganizationalUnit.objects.get(code="insurance-department")
        head_position = OrganizationalPosition.objects.get(unit=unit, code="department-head")
        RoleAssignment.objects.create(
            user=self.head,
            role=RoleAssignment.Role.DEPARTMENT_HEAD,
            organizational_unit=unit,
            position=head_position,
            valid_from=timezone.localdate(),
            reason="رئیس اداره بازبین پیشنهادهای آزمون",
        )

    def test_system_admin_can_designate_first_department_head_with_audited_bootstrap_exception(self):
        head_role = RoleAssignment.objects.get(
            user=self.head, role=RoleAssignment.Role.DEPARTMENT_HEAD,
        )
        head_role.is_active = False
        head_role.save(update_fields=["is_active"])
        unit = OrganizationalUnit.objects.get(code="insurance-department")
        position = OrganizationalPosition.objects.get(unit=unit, code="department-head")
        response = self.client.post(
            reverse("personnel_assignments"),
            {
                "action": "propose_assign",
                "national_id": self.person.national_id,
                "position": position.pk,
                "line_code": "",
                "valid_from": timezone.localdate().isoformat(),
                "valid_until": "",
                "reason": "تعیین نخستین رئیس اداره",
            },
        )
        self.assertEqual(response.status_code, 302)
        proposal = AppointmentProposal.objects.get(
            user__username=self.person.national_id,
            position=position,
        )
        self.assertEqual(proposal.status, AppointmentProposal.Status.APPROVED)
        self.assertTrue(proposal.bootstrap_approved_by_system_admin)
        self.assertEqual(proposal.reviewed_by_id, self.admin.pk)
        self.assertTrue(PositionAssignment.objects.filter(
            user=proposal.user, position=position, approved_by=self.admin,
            is_active=True,
        ).exists())
        self.assertTrue(RoleAssignment.objects.filter(
            user=proposal.user, role=RoleAssignment.Role.DEPARTMENT_HEAD,
            approved_by=self.admin, is_active=True,
        ).exists())

    def test_system_admin_proposes_internal_position_and_department_head_approves_before_access(self):
        unit = OrganizationalUnit.objects.get(code="insurance-department")
        position = OrganizationalPosition.objects.get(unit=unit, code="health-supervisor")
        response = self.client.post(
            reverse("personnel_assignments"),
            {
                "action": "propose_assign",
                "national_id": self.person.national_id,
                "position": position.pk,
                "line_code": "health",
                "valid_from": timezone.localdate().isoformat(),
                "valid_until": "",
                "reason": "انتصاب سرپرست درمان",
            },
        )
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username=self.person.national_id)
        proposal = AppointmentProposal.objects.get(
            user=user, operation=AppointmentProposal.Operation.ASSIGN,
        )
        self.assertEqual(proposal.status, AppointmentProposal.Status.PENDING)
        proposal.reason = "تغییر غیرمجاز پس از ثبت پیشنهاد"
        with self.assertRaises(ValidationError):
            proposal.save()
        proposal.refresh_from_db()
        self.assertFalse(PositionAssignment.objects.filter(user=user, position=position).exists())
        self.assertFalse(RoleAssignment.objects.filter(
            user=user, role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            position=position,
        ).exists())
        self.assertTrue(RoleAssignment.objects.filter(
            user=user, role=RoleAssignment.Role.INSURED_PERSON,
        ).exists())

        self.client.force_login(self.head)
        response = self.client.post(
            reverse("appointment_proposals"),
            {"proposal_id": proposal.pk, "decision": "approve", "review_note": ""},
        )
        self.assertEqual(response.status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, AppointmentProposal.Status.APPROVED)
        self.assertEqual(proposal.reviewed_by_id, self.head.pk)
        user.refresh_from_db()
        self.assertTrue(user.must_change_password)
        self.assertTrue(user.check_password(self.person.mobile))
        self.assertTrue(PositionAssignment.objects.filter(
            user=user, position=position, is_active=True, approved_by=self.head,
        ).exists())
        self.assertTrue(RoleAssignment.objects.filter(
            user=user, role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            position=position, line_code="health", is_active=True,
            approved_by=self.head,
        ).exists())
        with self.assertRaises(ValidationError):
            proposal.delete()

    def test_system_admin_account_can_keep_insured_representative_and_internal_roles_together(self):
        admin_person = Person.objects.create(
            company=self.company,
            national_id=self.admin.national_id,
            first_name="مدیر",
            last_name="سامانه",
            birth_date=date(1988, 1, 1),
            mobile=self.admin.mobile,
            is_insured=True,
            is_active=True,
        )
        provision_insured_person_account(
            admin_person, company=self.company, actor=self.admin,
            source_reference="multi-role-appointment-test",
        )
        PersonEmployment.objects.create(
            person=admin_person,
            company=self.company,
            personnel_code="ADMIN-EMP",
            valid_from=timezone.localdate(),
            status=PersonEmployment.Status.ACTIVE,
            created_by=self.admin,
            approved_by=self.admin,
        )
        self.client.post(
            reverse("role_appointment_proposals"),
            {
                "operation": RoleAssignment.Role.SUBSIDIARY_REP,
                "user": self.admin.pk,
                "company": self.company.pk,
                "insurer": "",
                "line_code": "health",
                "valid_from": timezone.localdate().isoformat(),
                "valid_until": "",
                "reason": "نمایندگی شرکت برای آزمون چندنقشی",
            },
        )
        rep_proposal = AppointmentProposal.objects.filter(
            user=self.admin, role=RoleAssignment.Role.SUBSIDIARY_REP,
        ).latest("created_at")
        self.assertEqual(rep_proposal.status, AppointmentProposal.Status.PENDING)

        self.client.force_login(self.head)
        self.client.post(
            reverse("appointment_proposals"),
            {"proposal_id": rep_proposal.pk, "decision": "approve", "review_note": ""},
        )
        admin_person.refresh_from_db()
        self.assertEqual(admin_person.user_id, self.admin.pk)
        self.assertTrue(RoleAssignment.objects.filter(
            user=self.admin, role=RoleAssignment.Role.SUBSIDIARY_REP,
            company=self.company, is_active=True,
        ).exists())

        self.client.force_login(self.admin)
        unit = OrganizationalUnit.objects.get(code="insurance-department")
        position = OrganizationalPosition.objects.get(unit=unit, code="health-supervisor")
        self.client.post(
            reverse("personnel_assignments"),
            {
                "action": "propose_assign",
                "national_id": admin_person.national_id,
                "position": position.pk,
                "line_code": "health",
                "valid_from": timezone.localdate().isoformat(),
                "valid_until": "",
                "reason": "سمت سرپرست برای حساب چندنقشی مدیر سامانه",
            },
        )
        position_proposal = AppointmentProposal.objects.filter(
            user=self.admin, position=position,
        ).latest("created_at")
        self.client.force_login(self.head)
        self.client.post(
            reverse("appointment_proposals"),
            {"proposal_id": position_proposal.pk, "decision": "approve", "review_note": ""},
        )
        self.assertTrue(has_role(self.admin, RoleAssignment.Role.SYSTEM_ADMIN))
        self.assertTrue(has_role(self.admin, RoleAssignment.Role.INSURED_PERSON))
        self.assertTrue(has_role(self.admin, RoleAssignment.Role.SUBSIDIARY_REP))
        self.assertTrue(has_role(self.admin, RoleAssignment.Role.INSURANCE_SPECIALIST))

    def test_position_change_is_pending_until_head_approval_and_keeps_history(self):
        user = provision_insured_person_account(
            self.person, company=self.company, actor=self.admin,
            source_reference="position-change-test",
        )
        unit = OrganizationalUnit.objects.get(code="insurance-department")
        old_position = OrganizationalPosition.objects.get(unit=unit, code="health-specialist")
        new_position = OrganizationalPosition.objects.get(unit=unit, code="health-supervisor")
        today = timezone.localdate()
        PositionAssignment.objects.create(
            user=user, unit=unit, position=old_position, line_code="health",
            valid_from=today, reason="سمت قبلی برای آزمون تغییر",
            granted_by=self.admin, approved_by=self.head,
        )
        RoleAssignment.objects.create(
            user=user, role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            organizational_unit=unit, position=old_position, line_code="health",
            valid_from=today, reason="دسترسی قبلی برای آزمون تغییر",
            granted_by=self.admin, approved_by=self.head,
        )
        tomorrow = today + timedelta(days=1)
        response = self.client.post(
            reverse("personnel_assignment_change", args=[PositionAssignment.objects.get(user=user, position=old_position).pk]),
            {
                "position": new_position.pk,
                "line_code": "health",
                "valid_from": tomorrow.isoformat(),
                "valid_until": "",
                "reason": "تغییر سمت پس از بررسی ساختار",
            },
        )
        self.assertEqual(response.status_code, 302)
        proposal = AppointmentProposal.objects.get(
            user=user, operation=AppointmentProposal.Operation.CHANGE,
        )
        old_position_assignment = PositionAssignment.objects.get(user=user, position=old_position)
        self.assertTrue(old_position_assignment.is_active)
        self.assertFalse(PositionAssignment.objects.filter(user=user, position=new_position).exists())

        self.client.force_login(self.head)
        self.client.post(
            reverse("appointment_proposals"),
            {"proposal_id": proposal.pk, "decision": "approve", "review_note": ""},
        )
        proposal.refresh_from_db()
        old_position_assignment.refresh_from_db()
        self.assertEqual(proposal.status, AppointmentProposal.Status.APPROVED)
        self.assertEqual(old_position_assignment.valid_until, today)
        self.assertTrue(old_position_assignment.is_active)
        self.assertTrue(PositionAssignment.objects.filter(
            user=user, position=new_position, valid_from=tomorrow, approved_by=self.head,
        ).exists())

    def test_position_end_is_only_scheduled_after_head_approval(self):
        user = provision_insured_person_account(
            self.person, company=self.company, actor=self.admin,
            source_reference="position-end-test",
        )
        unit = OrganizationalUnit.objects.get(code="insurance-department")
        position = OrganizationalPosition.objects.get(unit=unit, code="health-specialist")
        today = timezone.localdate()
        assignment = PositionAssignment.objects.create(
            user=user, unit=unit, position=position, line_code="health",
            valid_from=today, reason="سمت برای آزمون خاتمه",
            granted_by=self.admin, approved_by=self.head,
        )
        role = RoleAssignment.objects.create(
            user=user, role=RoleAssignment.Role.INSURANCE_SPECIALIST,
            organizational_unit=unit, position=position, line_code="health",
            valid_from=today, reason="دسترسی برای آزمون خاتمه",
            granted_by=self.admin, approved_by=self.head,
        )
        tomorrow = today + timedelta(days=1)
        response = self.client.post(
            reverse("personnel_assignment_end", args=[assignment.pk]),
            {"effective_date": tomorrow.isoformat(), "reason": "پایان مأموریت سازمانی"},
        )
        self.assertEqual(response.status_code, 302)
        proposal = AppointmentProposal.objects.get(
            user=user, operation=AppointmentProposal.Operation.END,
            target_position_assignment=assignment,
        )
        assignment.refresh_from_db()
        role.refresh_from_db()
        self.assertTrue(assignment.is_active)
        self.assertIsNone(assignment.valid_until)
        self.assertTrue(role.is_active)
        self.client.force_login(self.head)
        self.client.post(
            reverse("appointment_proposals"),
            {"proposal_id": proposal.pk, "decision": "approve", "review_note": ""},
        )
        assignment.refresh_from_db()
        role.refresh_from_db()
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, AppointmentProposal.Status.APPROVED)
        self.assertEqual(assignment.valid_until, today)
        self.assertTrue(assignment.is_active)
        self.assertEqual(role.valid_until, today)
        self.assertTrue(role.is_active)

    def test_non_system_admin_cannot_open_personnel_assignment_page(self):
        ordinary = User.objects.create_user(
            username="1234567003",
            password="Already-Changed-User-Password-2026!",
            national_id="1234567003",
            mobile="09123456703",
            must_change_password=False,
        )
        client = Client(raise_request_exception=False)
        client.force_login(ordinary)
        response = client.get(reverse("personnel_assignments"))
        self.assertEqual(response.status_code, 403)
