from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from schemes.models import Plan, PlanTier, Scheme
from settings_app.models import PlanMemberTier


class AllocateBranchMasterPlansTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.tfsg = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)
        self.lggs = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)

        self.tfsg_master_scheme = self._make_scheme(self.tfsg, 'TFSG — Master Templates', 'TMST')
        self.lggs_master_scheme = self._make_scheme(self.lggs, 'LGGS — Master Templates', 'LMST')
        self.scheme_a = self._make_scheme(self.tfsg, 'Amabinda', 'AMA')
        self.scheme_b = self._make_scheme(self.tfsg, 'Maake', 'MAA')
        self.lggs_scheme = self._make_scheme(self.lggs, 'Shepstone', 'SFS')

        # 2 TFSG CLIENTELE master plans
        self.m1 = Plan.objects.create(
            scheme=self.tfsg_master_scheme,
            master_branch=self.tfsg,
            is_master_template=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            template_code='CNTSM1864R10K',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('20.00'),
            binder_rate=Decimal('25.00'),
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            is_active=True,
        )
        self.m2 = Plan.objects.create(
            scheme=self.tfsg_master_scheme,
            master_branch=self.tfsg,
            is_master_template=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            name='CNT FAMILY PLAN - (18 - 64) - R20 000',
            template_code='CNTFAM1864R20K',
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('65.00'),
            binder_rate=Decimal('80.00'),
            wholesale_rate=Decimal('125.00'),
            premium=Decimal('125.00'),
            main_premium=Decimal('125.00'),
            spouses_allowed=1,
            children_allowed=6,
            is_active=True,
        )
        PlanMemberTier.objects.create(
            plan=self.m2,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover=Decimal('10000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('0.00'),
        )
        PlanTier.objects.create(
            plan=self.m2,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover_amount=Decimal('10000.00'),
            premium_amount=Decimal('0.00'),
        )

        # Non-Clientele master (RMA) and LGGS master — must NOT be allocated to TFSG CLIENTELE run
        Plan.objects.create(
            scheme=self.tfsg_master_scheme,
            master_branch=self.tfsg,
            is_master_template=True,
            catalog_scope='branch',
            underwriter='RMA',
            name='RMA FAMILY - R20 000',
            template_code='RMAFAM20K',
            main_cover=Decimal('20000.00'),
            premium=Decimal('150.00'),
            is_active=True,
        )
        Plan.objects.create(
            scheme=self.lggs_master_scheme,
            master_branch=self.lggs,
            is_master_template=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            name='CNT LGGS ONLY - R30 000',
            template_code='CNTLGGS30K',
            main_cover=Decimal('30000.00'),
            premium=Decimal('99.00'),
            is_active=True,
        )

        # Pre-existing UNLINKED plan on Amabinda matching m1 by code
        self.unlinked_a = Plan.objects.create(
            scheme=self.scheme_a,
            master_plan=None,
            is_master_template=False,
            underwriter='CLIENTELE',
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            template_code='CNTSM1864R10K',
            main_cover=Decimal('10000.00'),
            premium=Decimal('33.00'),
            is_active=True,
        )

    def _make_scheme(self, branch, name, prefix):
        return Scheme.objects.create(
            branch=branch,
            name=name,
            prefix=prefix,
            registration_no='PENDING',
            fsp_number='PENDING',
            email=f'{prefix.lower()}@test.local',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )

    def test_dry_run_makes_no_writes(self):
        call_command('allocate_branch_master_plans', branch='TFSG', underwriter='CLIENTELE')
        self.unlinked_a.refresh_from_db()
        self.assertIsNone(self.unlinked_a.master_plan)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme_a).count(), 1)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme_b).count(), 0)

    def test_apply_links_existing_clones_missing_and_is_idempotent(self):
        call_command('allocate_branch_master_plans', branch='TFSG', underwriter='CLIENTELE', apply=True)

        # Existing plan on Amabinda linked (no duplicate created)
        self.unlinked_a.refresh_from_db()
        self.assertEqual(self.unlinked_a.master_plan, self.m1)
        self.assertEqual(self.unlinked_a.master_branch, self.tfsg)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme_a).count(), 2)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme_b).count(), 2)

        # Tiers cloned onto both schemes for m2
        for sch in (self.scheme_a, self.scheme_b):
            fam = Plan.objects.get(scheme=sch, template_code='CNTFAM1864R20K')
            self.assertEqual(fam.master_plan, self.m2)
            self.assertEqual(fam.binder_rate, Decimal('80.00'))
            self.assertEqual(fam.wholesale_rate, Decimal('125.00'))
            self.assertEqual(fam.premium, Decimal('125.00'))
            self.assertEqual(PlanMemberTier.objects.filter(plan=fam).count(), 1)
            self.assertEqual(PlanTier.objects.filter(plan=fam).count(), 1)

        # Master container, RMA, and LGGS untouched
        self.assertEqual(Plan.objects.filter(scheme=self.tfsg_master_scheme).count(), 3)
        self.assertEqual(Plan.objects.filter(scheme=self.lggs_scheme).count(), 0)
        self.assertFalse(Plan.objects.filter(scheme=self.scheme_b, template_code='RMAFAM20K').exists())
        self.assertFalse(Plan.objects.filter(scheme=self.scheme_b, template_code='CNTLGGS30K').exists())

        # Second run is strictly idempotent
        call_command('allocate_branch_master_plans', branch='TFSG', underwriter='CLIENTELE', apply=True)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme_a).count(), 2)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme_b).count(), 2)
        self.assertEqual(PlanMemberTier.objects.filter(plan__scheme=self.scheme_b).count(), 1)

    def test_schemes_filter_limits_target_schemes(self):
        call_command(
            'allocate_branch_master_plans',
            branch='TFSG',
            underwriter='CLIENTELE',
            schemes='Maake',
            apply=True,
        )
        self.assertEqual(Plan.objects.filter(scheme=self.scheme_b).count(), 2)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme_a).count(), 1)
        self.unlinked_a.refresh_from_db()
        self.assertIsNone(self.unlinked_a.master_plan)
