from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from audit.models import AuditLog
from branches.models import Bank, Branch
from claims.models import Claim
from members.models import Dependent, Member, Policy, PolicyNote
from members.services_main_member_replacement import promote_to_main_member
from payments.models import Payment
from schemes.models import Plan, Scheme

User = get_user_model()


class PromoteMainMemberTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB Promote Test', branch_code='250655')
        cls.branch = Branch.objects.create(
            name='TFSG',
            bank=cls.bank,
            code='TFSG',
            phone='0110000000',
            physical_address='1 Main St',
        )
        cls.scheme = Scheme.objects.create(
            branch=cls.branch,
            name='Test Promote Scheme',
            registration_no='REG-PROMO',
            fsp_number='0',
            email='promo@example.com',
            phone='0110000001',
            debit_order_no='DO-PR',
            account_no='100055',
        )
        cls.other_scheme = Scheme.objects.create(
            branch=cls.branch,
            name='Other Scheme',
            registration_no='REG-OTH',
            fsp_number='0',
            email='other@example.com',
            phone='0110000002',
            debit_order_no='DO-OT',
            account_no='100056',
        )
        cls.plan_fam = Plan.objects.create(
            scheme=cls.scheme,
            name='Family Plan 18-64 R15 000',
            template_code='FAM1864R15K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('46.00'),
            binder_rate=Decimal('51.00'),
            wholesale_rate=Decimal('97.00'),
            premium=Decimal('150.00'),
            main_premium=Decimal('150.00'),
            main_age_from=18,
            main_age_to=64,
            max_members=8,
            spouses_allowed=1,
            children_allowed=6,
            is_active=True,
        )
        cls.plan_senior = Plan.objects.create(
            scheme=cls.scheme,
            name='Single Member 65-74 R15 000',
            template_code='SM6574R15K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('53.00'),
            binder_rate=Decimal('58.00'),
            wholesale_rate=Decimal('80.00'),
            premium=Decimal('120.00'),
            main_premium=Decimal('120.00'),
            main_age_from=65,
            main_age_to=74,
            max_members=1,
            is_active=True,
        )
        cls.admin = User.objects.create_superuser(
            username='admin_promo',
            email='admin_promo@example.com',
            password='pw',
        )
        cls.other_user = User.objects.create_user(
            username='other_scheme_mgr',
            email='other_mgr@example.com',
            password='pw',
            branch=cls.branch,
        )
        mgr_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        cls.other_user.groups.add(mgr_group)
        cls.other_user.assigned_schemes.add(cls.other_scheme)

    def _create_household(self):
        main = Member.objects.create(
            first_name='John',
            last_name='Mokoena',
            id_number='7001015000081',
            gender='Male',
            date_of_birth=date(1970, 1, 1),
            phone_number='0821111111',
            email='john@example.com',
            physical_address_line_1='10 Church St',
            physical_address_city='Pretoria',
            physical_address_postal_code='0001',
            spouse_first_name='Mary',
            spouse_last_name='Mokoena',
            spouse_id_number='7205100000082',
            spouse_date_of_birth=date(1972, 5, 10),
            spouse_gender='Female',
            spouse_phone_number='0822222222',
            spouse_email='mary@example.com',
        )
        policy = Policy.objects.create(
            member=main,
            scheme=self.scheme,
            plan=self.plan_fam,
            policy_number='PR-001',
            membership_number='PR-001',
            status='active',
            is_complete=True,
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('150.00'),
            start_date=date(2025, 1, 1),
        )
        second_policy = Policy.objects.create(
            member=main,
            scheme=self.scheme,
            plan=self.plan_fam,
            policy_number='PR-002',
            membership_number='PR-002',
            status='active',
            is_complete=True,
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('150.00'),
            start_date=date(2025, 1, 1),
        )
        claim = Claim.objects.create(
            policy=policy,
            member=main,
            deceased_name='John Mokoena',
            date_of_death=date(2026, 12, 1),
            amount=Decimal('15000.00'),
            description='Main member funeral claim',
            status='pending',
        )
        payment = Payment.objects.create(
            policy=policy,
            member=main,
            amount=Decimal('150.00'),
            date=date(2026, 12, 5),
            status='COMPLETED',
            payment_method='BANK_TRANSFER',
        )
        adult_ext = Dependent.objects.create(
            policy=policy,
            relationship='Extended Family',
            first_name='Thabo',
            last_name='Mokoena',
            id_number='5803035000083',
            gender='Male',
            date_of_birth=date(1958, 3, 3),
        )
        minor_child = Dependent.objects.create(
            policy=policy,
            relationship='Child',
            first_name='Lindi',
            last_name='Mokoena',
            id_number='1504040000084',
            gender='Female',
            date_of_birth=date(2015, 4, 4),
        )
        return main, policy, second_policy, claim, payment, adult_ext, minor_child

    def test_promote_spouse_preserves_old_member_claims_and_logs(self):
        old_main, policy, second_policy, claim, payment, adult_ext, _minor = self._create_household()
        result = promote_to_main_member(
            policy,
            candidate_key='spouse',
            user=self.admin,
            reason='Death Certificate #DC-123',
        )
        policy.refresh_from_db()
        old_main.refresh_from_db()
        second_policy.refresh_from_db()
        claim.refresh_from_db()
        payment.refresh_from_db()

        # New Member created and attached
        self.assertNotEqual(policy.member_id, old_main.pk)
        new_main = policy.member
        self.assertEqual(new_main.full_name, 'Mary Mokoena')
        self.assertEqual(new_main.id_number, '7205100000082')
        self.assertEqual(new_main.phone_number, '0822222222')
        self.assertEqual(new_main.email, 'mary@example.com')
        self.assertEqual(new_main.marital_status, 'Widowed')
        self.assertEqual(new_main.spouse_first_name, '')
        self.assertEqual(new_main.physical_address_line_1, '10 Church St')

        # Old member record, second policy, historical claim, and payment stay intact
        self.assertEqual(old_main.full_name, 'John Mokoena')
        self.assertEqual(old_main.spouse_first_name, 'Mary')
        self.assertEqual(second_policy.member_id, old_main.pk)
        self.assertEqual(claim.member_id, old_main.pk)
        self.assertEqual(payment.policy_id, policy.pk)
        self.assertTrue(Dependent.objects.filter(pk=adult_ext.pk).exists())

        # Audit + PolicyNote created
        self.assertEqual(result['source_role'], 'Spouse')
        note = PolicyNote.objects.filter(policy=policy, tags__contains='main-member-replaced').first()
        self.assertIsNotNone(note)
        self.assertIn('Death Certificate #DC-123', note.content)
        self.assertTrue(AuditLog.objects.filter(object_id=str(policy.pk)).exists())

    def test_promote_extended_retains_surviving_spouse_and_updates_plan(self):
        _old_main, policy, _sp, _cl, _pay, adult_ext, _minor = self._create_household()

        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('members:promote_to_main_member', args=[policy.pk]),
            {
                'candidate_key': f'dependent:{adult_ext.pk}',
                'new_phone_number': '0839999999',
                'new_plan_id': str(self.plan_senior.pk),
                'keep_surviving_spouse': '1',
                'replacement_reason': 'Main member passed away',
            },
        )
        self.assertEqual(resp.status_code, 302)

        policy.refresh_from_db()
        self.assertEqual(policy.member.full_name, 'Thabo Mokoena')
        self.assertEqual(policy.member.phone_number, '0839999999')
        self.assertEqual(policy.plan_id, self.plan_senior.pk)
        self.assertEqual(policy.premium_amount, Decimal('120.00'))

        # Promoted dependent removed; surviving spouse added as Extended Family
        self.assertFalse(Dependent.objects.filter(pk=adult_ext.pk).exists())
        self.assertTrue(
            Dependent.objects.filter(
                policy=policy,
                relationship='Extended Family',
                first_name='Mary',
                last_name='Mokoena',
            ).exists()
        )

    def test_promote_extended_without_retaining_spouse_skips_spouse(self):
        _old_main, policy, _sp, _cl, _pay, adult_ext, _minor = self._create_household()
        result = promote_to_main_member(
            policy,
            candidate_key=f'dependent:{adult_ext.pk}',
            user=self.admin,
            reason='Deceased main member',
            keep_surviving_spouse_as_dependent=False,
        )
        self.assertFalse(result['surviving_spouse_retained'])
        self.assertFalse(
            Dependent.objects.filter(policy=policy, first_name='Mary', last_name='Mokoena').exists()
        )
        # Age 68 is outside Family 18-64 -> age band warning produced
        self.assertIn('outside the current plan', result['age_band_warning'])

    def test_validation_and_permissions(self):
        old_main, policy, _sp, _cl, _pay, adult_ext, minor_child = self._create_household()
        other_pol = Policy.objects.create(
            member=old_main,
            scheme=self.scheme,
            plan=self.plan_fam,
            policy_number='PR-OTHER',
            status='active',
            is_complete=True,
        )
        foreign_dep = Dependent.objects.create(
            policy=other_pol,
            relationship='Extended Family',
            first_name='Stranger',
            last_name='Test',
            gender='Male',
            date_of_birth=date(1980, 1, 1),
        )

        # Minor rejected
        with self.assertRaises(ValidationError):
            promote_to_main_member(policy, candidate_key=f'dependent:{minor_child.pk}', reason='Test')

        # Foreign dependent rejected
        with self.assertRaises(ValidationError):
            promote_to_main_member(policy, candidate_key=f'dependent:{foreign_dep.pk}', reason='Test')

        # Cancelled policy rejected
        policy.status = 'cancelled'
        policy.save(update_fields=['status'])
        with self.assertRaises(ValidationError):
            promote_to_main_member(policy, candidate_key='spouse', reason='Test')

        # Unauthorized user -> 403
        policy.status = 'active'
        policy.save(update_fields=['status'])
        self.client.force_login(self.other_user)
        resp = self.client.post(
            reverse('members:promote_to_main_member', args=[policy.pk]),
            {'candidate_key': f'dependent:{adult_ext.pk}', 'replacement_reason': 'Test'},
        )
        self.assertEqual(resp.status_code, 403)

    def test_ui_renders_promotion_form_and_quick_links(self):
        _old_main, policy, _sp, _cl, _pay, adult_ext, minor_child = self._create_household()
        self.client.force_login(self.admin)

        resp_pol = self.client.get(reverse('members:policy_detail', args=[policy.pk]) + '?tab=policy')
        self.assertEqual(resp_pol.status_code, 200)
        self.assertContains(resp_pol, 'Replace Deceased Main Member')
        self.assertContains(resp_pol, 'value="spouse"')
        self.assertContains(resp_pol, f'value="dependent:{adult_ext.pk}"')
        self.assertContains(resp_pol, 'Under 18')

        resp_dep = self.client.get(reverse('members:policy_detail', args=[policy.pk]) + '?tab=dependents')
        self.assertEqual(resp_dep.status_code, 200)
        self.assertContains(resp_dep, 'promote=spouse#replace-main-member')
        self.assertContains(resp_dep, f'promote=dependent:{adult_ext.pk}#replace-main-member')
        self.assertNotContains(resp_dep, f'promote=dependent:{minor_child.pk}#replace-main-member')
