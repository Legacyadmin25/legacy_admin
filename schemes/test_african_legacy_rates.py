from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Member, Policy
from schemes.models import Plan, Scheme


class UpdateAfricanLegacyRatesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB', branch_code='250655')
        cls.branch = Branch.objects.create(
            name='LGGS',
            bank=cls.bank,
            code='LGGS',
            phone='0110000000',
            physical_address='1 Main St',
        )
        cls.scheme = Scheme.objects.create(
            branch=cls.branch,
            name='African Legacy Burial Society',
            registration_no='REG-AL',
            fsp_number='0',
            email='al@example.com',
            phone='0110000001',
            debit_order_no='DO-AL',
            account_no='100001',
        )
        cls.other_scheme = Scheme.objects.create(
            branch=cls.branch,
            name='Koena',
            registration_no='REG-K',
            fsp_number='0',
            email='koena@example.com',
            phone='0110000002',
            debit_order_no='DO-K',
            account_no='100002',
        )

        # Pre-existing 75-89 Single Member plan & Family plan
        cls.sm_7589 = Plan.objects.create(
            scheme=cls.scheme,
            name='CNT SINGLE MEMBER - (75 - 89) - R10 000',
            template_code='CNTSM7584R10K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('35.00'),
            binder_rate=Decimal('35.00'),
            wholesale_rate=Decimal('62.00'),
            premium=Decimal('160.00'),
            main_premium=Decimal('160.00'),
            main_age_from=75,
            main_age_to=99,
            max_members=1,
            is_active=True,
        )
        cls.fam_6574 = Plan.objects.create(
            scheme=cls.scheme,
            name='CNT FAMILY PLAN - (65 - 74) - R10 000',
            template_code='CNTFAM6574R10K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('54.00'),
            binder_rate=Decimal('54.00'),
            wholesale_rate=Decimal('80.00'),
            premium=Decimal('170.00'),
            main_premium=Decimal('170.00'),
            main_age_from=65,
            main_age_to=74,
            max_members=8,
            spouses_allowed=1,
            children_allowed=6,
            is_active=True,
        )
        # Cremation plan that must NOT be altered
        cls.cremation = Plan.objects.create(
            scheme=cls.scheme,
            name='CNT SINGLE MEMBER PLAN - (75 - 89) - R20 000 (Cremation)',
            template_code='CNTSM7584R30K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('106.00'),
            binder_rate=Decimal('106.00'),
            wholesale_rate=Decimal('164.00'),
            premium=Decimal('260.00'),
            main_premium=Decimal('260.00'),
            main_age_from=75,
            main_age_to=99,
            max_members=1,
            is_active=True,
        )
        # RMA3 plans on African Legacy (must be deactivated/hidden) and Koena (must stay active)
        cls.al_rma = Plan.objects.create(
            scheme=cls.scheme,
            name='RMA3 SINGLE MEMBER - (18 - 64) - R10 000',
            template_code='RMA3SM1864R10K',
            underwriter='RAND MUTUAL ASSURANCE',
            policy_type='cash',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('26.50'),
            binder_rate=Decimal('26.50'),
            wholesale_rate=Decimal('34.00'),
            premium=Decimal('34.00'),
            main_premium=Decimal('34.00'),
            main_age_from=18,
            main_age_to=64,
            max_members=1,
            is_active=True,
            is_diy_visible=True,
        )
        cls.koena_rma = Plan.objects.create(
            scheme=cls.other_scheme,
            name='RMA3 SINGLE MEMBER - (18 - 64) - R10 000',
            template_code='RMA3SM1864R10K',
            underwriter='RAND MUTUAL ASSURANCE',
            policy_type='cash',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('26.50'),
            binder_rate=Decimal('26.50'),
            wholesale_rate=Decimal('34.00'),
            premium=Decimal('34.00'),
            main_premium=Decimal('34.00'),
            main_age_from=18,
            main_age_to=64,
            max_members=1,
            is_active=True,
            is_diy_visible=True,
        )
        # Other scheme plan that must NOT be altered
        cls.other_plan = Plan.objects.create(
            scheme=cls.other_scheme,
            name='CNT SINGLE MEMBER - (75 - 89) - R10 000',
            template_code='CNTSM7584R10K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('35.00'),
            binder_rate=Decimal('35.00'),
            wholesale_rate=Decimal('62.00'),
            premium=Decimal('62.00'),
            main_premium=Decimal('62.00'),
            main_age_from=75,
            main_age_to=99,
            max_members=1,
            is_active=True,
        )
        member = Member.objects.create(
            first_name='Test',
            last_name='Member',
            id_number='5801015009087',
            gender='Male',
            date_of_birth=date(1958, 1, 1),
            phone_number='0820000000',
        )
        cls.policy = Policy.objects.create(
            member=member,
            scheme=cls.scheme,
            plan=cls.fam_6574,
            policy_number='AL001',
            membership_number='AL001',
            status='active',
            cover_amount=Decimal('10000.00'),
            premium_amount=Decimal('170.00'),
        )

    def test_dry_run_rolls_back(self):
        out = StringIO()
        call_command('update_african_legacy_rates', stdout=out)
        self.assertIn('DRY-RUN COMPLETE', out.getvalue())
        self.sm_7589.refresh_from_db()
        self.assertEqual(self.sm_7589.name, 'CNT SINGLE MEMBER - (75 - 89) - R10 000')
        self.assertEqual(self.sm_7589.main_age_to, 99)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme, name__icontains='85+').count(), 0)
        self.al_rma.refresh_from_db()
        self.assertTrue(self.al_rma.is_active)
        self.assertTrue(self.al_rma.is_diy_visible)

    def test_apply_updates_rates_creates_85_plus_single_only_and_is_idempotent(self):
        out1 = StringIO()
        call_command('update_african_legacy_rates', apply=True, stdout=out1)
        self.assertIn('APPLIED: 36 plans synced', out1.getvalue())

        # Single Member 75-84 capped and renamed
        self.sm_7589.refresh_from_db()
        self.assertEqual(self.sm_7589.name, 'CNT SINGLE MEMBER - (75 - 84) - R10 000')
        self.assertEqual(self.sm_7589.main_age_from, 75)
        self.assertEqual(self.sm_7589.main_age_to, 84)
        self.assertEqual(self.sm_7589.main_premium, Decimal('165.00'))

        # Exactly 4 Single Member 85+ plans reusing CNTSM7584R* codes
        plans_85 = Plan.objects.filter(scheme=self.scheme, name__icontains='85+').order_by('main_cover')
        self.assertEqual(plans_85.count(), 4)
        expected_85 = [
            ('CNTSM7584R10K', 'CNT SINGLE MEMBER - (85+) - R10 000', Decimal('480.00')),
            ('CNTSM7584R15K', 'CNT SINGLE MEMBER - (85+) - R15 000', Decimal('715.00')),
            ('CNTSM7584R20K', 'CNT SINGLE MEMBER - (85+) - R20 000', Decimal('949.00')),
            ('CNTSM7584R30K', 'CNT SINGLE MEMBER - (85+) - R30 000', Decimal('1419.00')),
        ]
        for pl, (exp_code, exp_name, exp_ret) in zip(plans_85, expected_85):
            self.assertEqual(pl.template_code, exp_code)
            self.assertEqual(pl.name, exp_name)
            self.assertEqual(pl.main_age_from, 85)
            self.assertEqual(pl.main_age_to, 99)
            self.assertEqual(pl.main_premium, exp_ret)

        # NO Family or M+9 85+ plans
        self.assertFalse(
            Plan.objects.filter(scheme=self.scheme, template_code__startswith='CNTFAM', name__icontains='85+').exists()
        )
        self.assertFalse(
            Plan.objects.filter(scheme=self.scheme, template_code__startswith='CNTM9', name__icontains='85+').exists()
        )

        # Family 75-84 capped at 84 & M+9 retail rates updated
        fam_7584 = Plan.objects.get(scheme=self.scheme, template_code='CNTFAM7584R30K')
        self.assertEqual(fam_7584.main_age_to, 84)
        self.assertEqual(fam_7584.main_premium, Decimal('618.00'))
        m9_6574 = Plan.objects.get(scheme=self.scheme, template_code='CNTM96574R30K')
        self.assertEqual(m9_6574.main_premium, Decimal('1208.00'))

        # Active policy repriced (CNTFAM6574R10K: R170 -> R179)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.premium_amount, Decimal('179.00'))

        # Cremation & Koena untouched
        self.cremation.refresh_from_db()
        self.assertEqual(self.cremation.main_premium, Decimal('260.00'))
        self.assertEqual(self.cremation.main_age_to, 99)
        self.other_plan.refresh_from_db()
        self.assertEqual(self.other_plan.main_premium, Decimal('62.00'))
        self.assertEqual(self.other_plan.main_age_to, 99)

        # African Legacy RMA3 plan deactivated & hidden; Koena RMA3 untouched
        self.al_rma.refresh_from_db()
        self.assertFalse(self.al_rma.is_active)
        self.assertFalse(self.al_rma.is_diy_visible)
        self.koena_rma.refresh_from_db()
        self.assertTrue(self.koena_rma.is_active)
        self.assertTrue(self.koena_rma.is_diy_visible)

        # Idempotent re-run
        out2 = StringIO()
        call_command('update_african_legacy_rates', apply=True, stdout=out2)
        self.assertIn('created=0, updated=0', out2.getvalue())
        self.assertIn('rma_deactivated=0', out2.getvalue())
        self.assertEqual(Plan.objects.filter(scheme=self.scheme, name__icontains='85+').count(), 4)
