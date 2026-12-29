from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Dependent, Member, Policy, PolicyNote
from schemes.models import Plan, Scheme


class UpdateMaakeDeceasedAndLapsedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB', branch_code='250655')
        cls.tfsg = Branch.objects.create(
            name='TFSG',
            bank=cls.bank,
            code='TFSG',
            phone='0110000000',
            physical_address='1 Main St',
        )
        cls.scheme = Scheme.objects.create(
            branch=cls.tfsg,
            name='Maake',
            registration_no='REG-MK',
            fsp_number='0',
            email='maake@example.com',
            phone='0110000001',
            debit_order_no='DO-MK',
            account_no='100001',
        )
        cls.other_scheme = Scheme.objects.create(
            branch=cls.tfsg,
            name='Other TFSG Scheme',
            registration_no='REG-OT',
            fsp_number='0',
            email='other@example.com',
            phone='0110000002',
            debit_order_no='DO-OT',
            account_no='100002',
        )
        cls.plan = Plan.objects.create(
            scheme=cls.scheme,
            name='CNT FAMILY PLAN - (18 - 64) - R15 000',
            template_code='CNTFAM1864R15K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('46.00'),
            binder_rate=Decimal('46.00'),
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

    def _make_policy(self, pol_no, fn, ln, id_no, dob, scheme=None, base_no=''):
        m = Member.objects.create(
            first_name=fn,
            last_name=ln,
            id_number=id_no,
            gender='Female',
            date_of_birth=dob,
            phone_number='0820000000',
        )
        return Policy.objects.create(
            member=m,
            scheme=scheme or self.scheme,
            plan=self.plan,
            policy_number=pol_no,
            membership_number=pol_no,
            base_policy_number=base_no or pol_no,
            status='active',
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('150.00'),
        )

    def test_dry_run_rolls_back(self):
        pol = self._make_policy('MSFC-2025-002', 'Living', 'Cele', '7001010009087', date(1970, 1, 1))
        Dependent.objects.create(
            policy=pol,
            relationship='Extended Family',
            first_name='Nhlanhla',
            last_name='Cele',
            id_number='9507035440085',
            gender='Male',
            date_of_birth=date(1995, 7, 3),
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('50.00'),
        )
        lapsed_pol = self._make_policy('MSFC-2025-007', 'Kgagudi Kagiso', 'Mphahlele', '9011135741088', date(1990, 11, 13))

        out = StringIO()
        call_command('update_maake_deceased_and_lapsed', stdout=out)
        self.assertIn('DRY-RUN COMPLETE', out.getvalue())
        self.assertEqual(pol.dependents.count(), 1)
        lapsed_pol.refresh_from_db()
        self.assertEqual(lapsed_pol.status, 'active')
        self.assertEqual(PolicyNote.objects.count(), 0)

    def test_apply_removes_deceased_promotes_adult_and_lapses_policies(self):
        # 1. Deceased dependent Nhlanhla Cele removed & policy repriced (150 + 50 -> 150)
        pol_dep = self._make_policy('MSFC-2025-002', 'Living', 'Cele', '7001010009087', date(1970, 1, 1))
        Dependent.objects.create(
            policy=pol_dep,
            relationship='Extended Family',
            first_name='Nhlanhla',
            last_name='Cele',
            id_number='9507035440085',
            gender='Male',
            date_of_birth=date(1995, 7, 3),
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('50.00'),
        )
        pol_dep.premium_amount = Decimal('200.00')
        pol_dep.save(update_fields=['premium_amount'])

        # 2. Deceased Main Member Christina Cele with minor child (age 10) + adult extended (age 30) -> promote adult!
        pol_main = self._make_policy(
            'MSFC-2025-002-1', 'Christina', 'Cele', '6910101818088', date(1969, 10, 10),
            base_no='MSFC-2025-002',
        )
        Dependent.objects.create(
            policy=pol_main,
            relationship='Child',
            first_name='Minor',
            last_name='Cele',
            id_number='1601010009088',
            gender='Female',
            date_of_birth=date(2016, 1, 1),
            cover_amount=Decimal('7500.00'),
            premium_amount=Decimal('0.00'),
        )
        Dependent.objects.create(
            policy=pol_main,
            relationship='Extended Family',
            first_name='Thandi',
            last_name='Cele',
            id_number='9605050009088',
            gender='Female',
            date_of_birth=date(1996, 5, 5),
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('0.00'),
        )

        # 3. Lapsed policy + linked sub-policy
        lapsed_base = self._make_policy('MSFC-2025-007', 'Kgagudi Kagiso', 'Mphahlele', '9011135741088', date(1990, 11, 13))
        lapsed_sub = self._make_policy(
            'MSFC-2025-007-1', 'Sub', 'Mphahlele', '9201010009088', date(1992, 1, 1),
            base_no='MSFC-2025-007',
        )
        untouched_maake = self._make_policy('MSFC-2025-999', 'Active', 'Person', '8501010009088', date(1985, 1, 1))
        untouched_other = self._make_policy(
            'MSFC-2025-008', 'Other', 'Scheme', '7912160395082', date(1979, 12, 16),
            scheme=self.other_scheme,
        )

        out1 = StringIO()
        call_command('update_maake_deceased_and_lapsed', apply=True, stdout=out1)
        text1 = out1.getvalue()
        self.assertIn('[REMOVED DEPENDENT]', text1)
        self.assertIn('[REPLACED MAIN]', text1)
        self.assertIn('updated=2, already_lapsed=0', text1)

        # Verify dependent removed & repriced
        pol_dep.refresh_from_db()
        self.assertEqual(pol_dep.dependents.count(), 0)
        self.assertEqual(pol_dep.premium_amount, Decimal('150.00'))

        # Verify adult Thandi promoted to Main Member; Minor remains as Child
        pol_main.refresh_from_db()
        self.assertEqual(pol_main.member.first_name, 'Thandi')
        self.assertEqual(pol_main.member.last_name, 'Cele')
        self.assertEqual(pol_main.member.id_number, '9605050009088')
        self.assertEqual(pol_main.dependents.count(), 1)
        self.assertEqual(pol_main.dependents.first().first_name, 'Minor')
        self.assertEqual(pol_main.status, 'active')

        # Verify lapsed + sub-policy marked lapsed; unrelated active & other scheme untouched
        lapsed_base.refresh_from_db()
        lapsed_sub.refresh_from_db()
        untouched_maake.refresh_from_db()
        untouched_other.refresh_from_db()
        self.assertEqual(lapsed_base.status, 'lapsed')
        self.assertEqual(lapsed_base.lapse_warning, 'lapsed')
        self.assertEqual(lapsed_sub.status, 'lapsed')
        self.assertEqual(lapsed_sub.lapse_warning, 'lapsed')
        self.assertEqual(untouched_maake.status, 'active')
        self.assertEqual(untouched_other.status, 'active')

        # Idempotent re-run
        note_count_after_first = PolicyNote.objects.filter(policy=lapsed_base).count()
        out2 = StringIO()
        call_command('update_maake_deceased_and_lapsed', apply=True, stdout=out2)
        self.assertIn('updated=0, already_lapsed=2', out2.getvalue())
        self.assertEqual(PolicyNote.objects.filter(policy=lapsed_base).count(), note_count_after_first)
