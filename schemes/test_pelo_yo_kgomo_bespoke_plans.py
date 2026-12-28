from datetime import date
from decimal import Decimal
import io

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Member, Policy
from schemes.management.commands.import_pelo_yo_kgomo_bespoke_plans import (
    PELO_YO_KGOMO_BESPOKE_PLANS,
)
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


class PeloYoKgomoBespokePlansTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.lggs = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)
        self.tfsg = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)

        self.lggs_master_scheme = Scheme.objects.create(
            branch=self.lggs,
            name='LGGS — Master Templates',
            prefix='LGGS-MT',
            registration_no='MASTER-LGGS',
            fsp_number='MASTER-LGGS',
            email='lggs-master@example.com',
            phone='0110000000',
            debit_order_no='MASTER-L',
            account_no='1000000',
        )
        self.pelo_lggs = Scheme.objects.create(
            branch=self.lggs,
            name='Pelo yo Kgomo',
            prefix='PYK',
            registration_no='REG-PYK',
            fsp_number='FSP-PYK',
            email='pelo@example.com',
            phone='0110000001',
            debit_order_no='DO-PYK',
            account_no='1000001',
        )
        self.sibling_lggs = Scheme.objects.create(
            branch=self.lggs,
            name='Other LGGS Parlour',
            prefix='OLP',
            registration_no='REG-OLP',
            fsp_number='FSP-OLP',
            email='other@example.com',
            phone='0110000002',
            debit_order_no='DO-OLP',
            account_no='1000002',
        )
        self.pelo_tfsg = Scheme.objects.create(
            branch=self.tfsg,
            name='Pelo yo Kgomo TFSG',
            prefix='PYKT',
            registration_no='REG-PYKT',
            fsp_number='FSP-PYKT',
            email='pelotfsg@example.com',
            phone='0110000003',
            debit_order_no='DO-PYKT',
            account_no='1000003',
        )

        # Seed one LGGS master template to ensure allocate_branch_master_plans / rate sync ignore bespoke plans
        Plan.objects.create(
            scheme=self.lggs_master_scheme,
            master_branch=self.lggs,
            is_master_template=True,
            catalog_scope='branch',
            plan_type_group='CLIENTELE FAMILY',
            template_code='CNTFAM1864R10K',
            name='CNT FAMILY PLAN - (18 - 64) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('29.00'),
            binder_rate=Decimal('29.00'),
            wholesale_rate=Decimal('68.00'),
            premium=Decimal('68.00'),
            main_premium=Decimal('68.00'),
            is_active=True,
        )

    def test_lggs_dry_run_apply_idempotency_and_isolation(self):
        out = io.StringIO()
        call_command(
            'import_pelo_yo_kgomo_bespoke_plans',
            scheme=str(self.pelo_lggs.pk),
            stdout=out,
        )
        self.assertEqual(Plan.objects.filter(scheme=self.pelo_lggs).count(), 0)
        self.assertIn('DRY-RUN COMPLETE', out.getvalue())

        out_apply = io.StringIO()
        call_command(
            'import_pelo_yo_kgomo_bespoke_plans',
            scheme=str(self.pelo_lggs.pk),
            apply=True,
            stdout=out_apply,
        )
        self.assertIn('created=9, updated=0', out_apply.getvalue())

        plans = Plan.objects.filter(scheme=self.pelo_lggs, is_master_template=False)
        self.assertEqual(plans.count(), len(PELO_YO_KGOMO_BESPOKE_PLANS))
        self.assertEqual(Plan.objects.filter(scheme=self.sibling_lggs).count(), 0)
        self.assertEqual(Plan.objects.filter(is_master_template=True).count(), 1)

        # Verify exact rates, covers, ages, and tiers across all 9 plans
        expected = {
            'BRONS FAMILY CASH PLAN - (18 - 64) - R10 000': ('CNTFAM1864R10K', '10000.00', '10000.00', '29.00', '29.00', '68.00', '135.00', 18, 64, 8, 1, 6),
            'INKOMO FAMILY CASH PLAN - (18 - 64) - R14 000': ('CNTFAM1864R20K', '14000.00', '20000.00', '65.00', '65.00', '125.00', '185.00', 18, 64, 8, 1, 6),
            'INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R30 000': ('CNTSM1864R30K', '30000.00', '30000.00', '45.00', '45.00', '99.00', '350.00', 18, 64, 1, 0, 0),
            'OM BRONS SINGLE PARENT CASH PLAN - (18 - 64) - R10 000': ('CNTFAM1864R10K', '10000.00', '10000.00', '29.00', '29.00', '68.00', '85.00', 18, 64, 7, 0, 6),
            'OM INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R40 000': ('CNTSM1864R30K+CNTSM1864R10K', '40000.00', '40000.00', '60.00', '60.00', '132.00', '450.00', 18, 64, 1, 0, 0),
            'OM INKOMO SINGLE PARENT CASH PLAN - (18 - 64) - R14 000': ('CNTFAM1864R20K', '14000.00', '20000.00', '65.00', '65.00', '125.00', '186.00', 18, 64, 7, 0, 6),
            'OM SINGLE MEMBER PENSIONER F1 GROCERY - (85+) - R7 500': ('CNTSM7584R10K', '7500.00', '10000.00', '35.00', '35.00', '62.00', '200.00', 85, 99, 1, 0, 0),
            'YSTER FAMILY CASH PLAN - (18 - 64) - R8 000': ('CNTFAM1864R10K', '8000.00', '10000.00', '29.00', '29.00', '68.00', '85.00', 18, 64, 8, 1, 6),
            'YSTER SINGLE PARENT CASH PLAN - (18 - 64) - R8 000': ('CNTFAM1864R10K', '8000.00', '10000.00', '29.00', '29.00', '68.00', '75.00', 18, 64, 7, 0, 6),
        }

        for name, (code, cov, uw_cov, uw, binder, ws, ret, min_a, max_a, max_m, sp, ch) in expected.items():
            p = plans.get(name=name)
            self.assertEqual(p.template_code, code)
            self.assertEqual(p.underwriter, 'CLIENTELE')
            self.assertEqual(p.plan_type_group, 'PELO YO KGOMO BESPOKE')
            self.assertFalse(p.is_master_template)
            self.assertIsNone(p.master_plan)
            self.assertTrue(p.is_active)
            self.assertTrue(p.is_diy_visible)
            self.assertEqual(p.policy_type, 'cash')
            self.assertEqual(p.main_cover, Decimal(cov))
            self.assertEqual(p.main_uw_cover, Decimal(uw_cov))
            self.assertEqual(p.main_uw_premium, Decimal(uw))
            self.assertEqual(p.binder_rate, Decimal(binder))
            self.assertEqual(p.wholesale_rate, Decimal(ws))
            self.assertEqual(p.premium, Decimal(ret))
            self.assertEqual(p.main_premium, Decimal(ret))
            self.assertEqual(p.min_age, min_a)
            self.assertEqual(p.max_age, max_a)
            self.assertEqual(p.max_members, max_m)
            self.assertEqual(p.spouses_allowed, sp)
            self.assertEqual(p.children_allowed, ch)
            self.assertEqual(p.extended_allowed, 0)

            sp_tiers = PlanMemberTier.objects.filter(plan=p, user_type='Spouse')
            ch_tiers = PlanMemberTier.objects.filter(plan=p, user_type='Child')
            ext_tiers = PlanMemberTier.objects.filter(plan=p, user_type__in=('Extended', 'Extended Child'))
            self.assertEqual(ext_tiers.count(), 0)
            self.assertEqual(sp_tiers.count(), 1 if sp > 0 else 0)
            if ch > 0:
                self.assertEqual(ch_tiers.count(), 4)
            else:
                self.assertEqual(ch_tiers.count(), 0)

        # Idempotent re-run
        out_rerun = io.StringIO()
        call_command(
            'import_pelo_yo_kgomo_bespoke_plans',
            scheme=str(self.pelo_lggs.pk),
            apply=True,
            stdout=out_rerun,
        )
        self.assertIn('created=0, updated=9', out_rerun.getvalue())
        self.assertEqual(Plan.objects.filter(scheme=self.pelo_lggs, is_master_template=False).count(), 9)

        # Ensure allocate_branch_master_plans and update_lggs_clientele_rates do NOT overwrite bespoke plans
        call_command(
            'allocate_branch_master_plans',
            branch='LGGS',
            underwriter='CLIENTELE',
            schemes=self.pelo_lggs.name,
            apply=True,
            stdout=io.StringIO(),
        )
        call_command(
            'update_lggs_clientele_rates',
            branch='LGGS',
            apply=True,
            stdout=io.StringIO(),
        )
        brons = Plan.objects.get(scheme=self.pelo_lggs, name='BRONS FAMILY CASH PLAN - (18 - 64) - R10 000')
        self.assertIsNone(brons.master_plan)
        self.assertEqual(brons.premium, Decimal('135.00'))
        self.assertEqual(brons.wholesale_rate, Decimal('68.00'))

    def test_tfsg_branch_uses_tfsg_binder_rates(self):
        out = io.StringIO()
        call_command(
            'import_pelo_yo_kgomo_bespoke_plans',
            scheme=str(self.pelo_tfsg.pk),
            apply=True,
            stdout=out,
        )
        self.assertIn('created=9, updated=0', out.getvalue())

        brons = Plan.objects.get(scheme=self.pelo_tfsg, name='BRONS FAMILY CASH PLAN - (18 - 64) - R10 000')
        inkomo_fam = Plan.objects.get(scheme=self.pelo_tfsg, name='INKOMO FAMILY CASH PLAN - (18 - 64) - R14 000')
        combo = Plan.objects.get(scheme=self.pelo_tfsg, name='OM INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R40 000')
        pensioner = Plan.objects.get(scheme=self.pelo_tfsg, name='OM SINGLE MEMBER PENSIONER F1 GROCERY - (85+) - R7 500')

        self.assertEqual(brons.binder_rate, Decimal('32.00'))
        self.assertEqual(inkomo_fam.binder_rate, Decimal('72.00'))
        self.assertEqual(combo.binder_rate, Decimal('67.00'))
        self.assertEqual(combo.main_uw_premium, Decimal('60.00'))
        self.assertEqual(combo.wholesale_rate, Decimal('132.00'))
        self.assertEqual(pensioner.binder_rate, Decimal('39.00'))

    def test_updates_existing_plan_in_place_and_preserves_attached_policies(self):
        existing_brons = Plan.objects.create(
            scheme=self.pelo_lggs,
            name='BRONS FAMILY CASH PLAN - (18 - 64) - R10 000',
            template_code='LOAFAM1864R10K',
            underwriter='LEGACY',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            premium=Decimal('135.00'),
            main_premium=Decimal('135.00'),
            is_active=True,
        )
        PlanMemberTier.objects.create(
            plan=existing_brons,
            user_type='Extended',
            age_from=18,
            age_to=64,
            cover=Decimal('10000.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('30.00'),
            binder_rate=Decimal('30.00'),
            wholesale_rate=Decimal('50.00'),
            premium=Decimal('50.00'),
        )
        member = Member.objects.create(
            first_name='Thabo',
            last_name='Mokoena',
            id_number='8001015009087',
            date_of_birth=date(1980, 1, 1),
            phone_number='0821112222',
        )
        policy = Policy.objects.create(
            member=member,
            scheme=self.pelo_lggs,
            plan=existing_brons,
            policy_number='PYK0001',
            status='active',
            cover_amount=Decimal('10000.00'),
            premium_amount=Decimal('135.00'),
        )

        out = io.StringIO()
        call_command(
            'import_pelo_yo_kgomo_bespoke_plans',
            scheme=str(self.pelo_lggs.pk),
            apply=True,
            stdout=out,
        )
        self.assertIn('created=8, updated=1', out.getvalue())

        existing_brons.refresh_from_db()
        policy.refresh_from_db()
        self.assertEqual(policy.plan_id, existing_brons.pk)
        self.assertEqual(existing_brons.template_code, 'CNTFAM1864R10K')
        self.assertEqual(existing_brons.underwriter, 'CLIENTELE')
        self.assertEqual(existing_brons.wholesale_rate, Decimal('68.00'))
        self.assertEqual(existing_brons.premium, Decimal('135.00'))
        self.assertEqual(PlanMemberTier.objects.filter(plan=existing_brons, user_type='Extended').count(), 0)
        self.assertEqual(PlanMemberTier.objects.filter(plan=existing_brons, user_type='Spouse').count(), 1)
        self.assertEqual(PlanMemberTier.objects.filter(plan=existing_brons, user_type='Child').count(), 4)
