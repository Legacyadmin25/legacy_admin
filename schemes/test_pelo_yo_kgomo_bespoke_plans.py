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
from schemes.management.commands.import_rma3_catalog import RMA3_UNDERWRITER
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

    def test_spec_names_are_unique_and_fit_model_field_limits(self):
        self.assertEqual(len(PELO_YO_KGOMO_BESPOKE_PLANS), 54)
        names_lower = [s.name.strip().lower() for s in PELO_YO_KGOMO_BESPOKE_PLANS]
        self.assertEqual(len(names_lower), len(set(names_lower)))
        for spec in PELO_YO_KGOMO_BESPOKE_PLANS:
            self.assertLessEqual(len(spec.name), 100, f'Plan name too long: {spec.name}')
            self.assertLessEqual(len(spec.template_code), 50, f'Plan code too long: {spec.template_code}')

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
        output_text = out_apply.getvalue()
        self.assertIn('created=54, updated=0, total=54 (Clientele=26, RMA3=28)', output_text)
        # Verify the 2 below-wholesale Combo RMA3 plans import cleanly with warnings
        self.assertIn('[BELOW WS] COMBO PLAN 2026 - EXTENDED (75-84)', output_text)
        self.assertIn('[BELOW WS] COMBO PLAN 2026 - MAIN MEMBER (65-74)', output_text)

        plans = Plan.objects.filter(scheme=self.pelo_lggs, is_master_template=False)
        self.assertEqual(plans.count(), 54)
        self.assertEqual(plans.filter(underwriter='CLIENTELE').count(), 26)
        self.assertEqual(plans.filter(underwriter=RMA3_UNDERWRITER).count(), 28)
        self.assertEqual(Plan.objects.filter(scheme=self.sibling_lggs).count(), 0)
        self.assertEqual(Plan.objects.filter(is_master_template=True).count(), 1)

        # Original 9 Clientele spot-checks
        combo_cnt = plans.get(name='OM INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R40 000')
        self.assertEqual(combo_cnt.template_code, 'CNTSM1864R30K+CNTSM1864R10K')
        self.assertEqual(combo_cnt.main_uw_premium, Decimal('60.00'))
        self.assertEqual(combo_cnt.binder_rate, Decimal('60.00'))
        self.assertEqual(combo_cnt.wholesale_rate, Decimal('132.00'))
        self.assertEqual(combo_cnt.premium, Decimal('450.00'))

        # Clientele M+ plans with included R0 Extended + Spouse + statutory Child tiers
        m9_gold = plans.get(name='LOA GOLD PLAN FUNERAL M+9 PLAN - (18-64)')
        self.assertEqual(m9_gold.template_code, 'CNTM91864R15K')
        self.assertEqual(m9_gold.main_uw_premium, Decimal('180.00'))
        self.assertEqual(m9_gold.wholesale_rate, Decimal('260.00'))
        self.assertEqual(m9_gold.premium, Decimal('280.00'))
        self.assertEqual(m9_gold.main_cover, Decimal('0.00'))
        self.assertEqual(m9_gold.main_uw_cover, Decimal('15000.00'))
        self.assertEqual(m9_gold.extended_allowed, 9)
        self.assertEqual(m9_gold.total_extended_and_spouse_allowed, 9)
        self.assertTrue(m9_gold.spouse_counts_as_extended)
        self.assertEqual(PlanMemberTier.objects.filter(plan=m9_gold, user_type='Spouse').count(), 1)
        self.assertEqual(PlanMemberTier.objects.filter(plan=m9_gold, user_type='Child').count(), 4)
        ext_m9 = PlanMemberTier.objects.get(plan=m9_gold, user_type='Extended')
        self.assertEqual(ext_m9.premium, Decimal('0.00'))

        m13_inkomo = plans.get(name='LOA INKOMO M+13 PLAN - (18-64)')
        self.assertEqual(m13_inkomo.template_code, 'CNTM131864R10K')
        self.assertEqual(m13_inkomo.wholesale_rate, Decimal('251.00'))
        self.assertEqual(m13_inkomo.premium, Decimal('310.00'))
        self.assertEqual(m13_inkomo.extended_allowed, 13)

        m9_tomb = plans.get(name='LOA TOMBSTONE SCHEME M+9 PLAN - (18-64)')
        self.assertEqual(m9_tomb.template_code, 'CNTM91864R20K')
        self.assertEqual(m9_tomb.wholesale_rate, Decimal('341.00'))
        self.assertEqual(m9_tomb.premium, Decimal('370.00'))

        sm_pen_75 = plans.get(name='LOA SINGLE MEMBER PENSIONER CASH PLAN - (75 - 84) - R5000.00')
        self.assertEqual(sm_pen_75.template_code, 'CNTSM7584R10K')
        self.assertEqual(sm_pen_75.main_cover, Decimal('5000.00'))
        self.assertEqual(sm_pen_75.main_uw_cover, Decimal('10000.00'))
        self.assertEqual(sm_pen_75.wholesale_rate, Decimal('62.00'))
        self.assertEqual(sm_pen_75.premium, Decimal('110.00'))

        # RMA3 Combo + Bespoke Family + 3-Month spot-checks
        combo_ext = plans.get(name='COMBO PLAN 2026 - EXTENDED (75-84)')
        self.assertEqual(combo_ext.underwriter, RMA3_UNDERWRITER)
        self.assertEqual(combo_ext.template_code, 'RMA3EXT7580R20K')
        self.assertEqual(combo_ext.main_uw_premium, Decimal('398.79'))
        self.assertEqual(combo_ext.binder_rate, Decimal('398.79'))
        self.assertEqual(combo_ext.wholesale_rate, Decimal('518.00'))
        self.assertEqual(combo_ext.premium, Decimal('260.00'))
        self.assertEqual(combo_ext.waiting_period, 6)
        self.assertEqual(combo_ext.extended_allowed, 20)
        # Paid RMA3 extended add-on tiers up to UW cover R20,000 (5 age bands x 3 covers = 15)
        ext_tiers = PlanMemberTier.objects.filter(plan=combo_ext, user_type__in=('Extended', 'Extended Child'))
        self.assertEqual(ext_tiers.count(), 15)
        self.assertTrue(all(t.premium > 0 for t in ext_tiers))
        self.assertTrue(all(t.cover <= Decimal('20000.00') for t in ext_tiers))

        groc_3m = plans.get(name='3 MONTHS CASH KGOMO GROCERIES - (65 - 74) - R30 000')
        self.assertEqual(groc_3m.template_code, 'RMA3SM6574R30K')
        self.assertEqual(groc_3m.joining_fee, Decimal('40.00'))
        self.assertEqual(groc_3m.waiting_period, 3)
        self.assertEqual(groc_3m.wholesale_rate, Decimal('284.00'))
        self.assertEqual(groc_3m.premium, Decimal('320.00'))
        self.assertEqual(PlanMemberTier.objects.filter(plan=groc_3m, user_type__in=('Extended', 'Extended Child')).count(), 25)

        brown_no_ext = plans.get(name='3 MONTHS CASH KGOMO PLAN BROWN - (18 - 64) - R25 000')
        self.assertEqual(brown_no_ext.extended_allowed, 0)
        self.assertEqual(brown_no_ext.joining_fee, Decimal('40.00'))
        self.assertEqual(PlanMemberTier.objects.filter(plan=brown_no_ext, user_type__in=('Extended', 'Extended Child')).count(), 0)

        fam_tomb = plans.get(name='Family Members 3 Months Cash Tomb - (18 - 64) - R35 000')
        self.assertEqual(fam_tomb.template_code, 'RMA3FAM1864R25K')
        self.assertEqual(fam_tomb.waiting_period, 6)
        self.assertEqual(fam_tomb.wholesale_rate, Decimal('207.00'))
        self.assertEqual(fam_tomb.premium, Decimal('240.00'))
        self.assertEqual(PlanMemberTier.objects.filter(plan=fam_tomb, user_type='Spouse').count(), 1)
        self.assertEqual(PlanMemberTier.objects.filter(plan=fam_tomb, user_type='Child').count(), 4)
        self.assertEqual(PlanMemberTier.objects.filter(plan=fam_tomb, user_type__in=('Extended', 'Extended Child')).count(), 20)

        # Idempotent re-run
        out_rerun = io.StringIO()
        call_command(
            'import_pelo_yo_kgomo_bespoke_plans',
            scheme=str(self.pelo_lggs.pk),
            apply=True,
            stdout=out_rerun,
        )
        self.assertIn('created=0, updated=54', out_rerun.getvalue())
        self.assertEqual(Plan.objects.filter(scheme=self.pelo_lggs, is_master_template=False).count(), 54)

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

    def test_tfsg_branch_uses_tfsg_clientele_binder_and_rma3_uw_binder(self):
        out = io.StringIO()
        call_command(
            'import_pelo_yo_kgomo_bespoke_plans',
            scheme=str(self.pelo_tfsg.pk),
            apply=True,
            stdout=out,
        )
        self.assertIn('created=54, updated=0', out.getvalue())

        brons = Plan.objects.get(scheme=self.pelo_tfsg, name='BRONS FAMILY CASH PLAN - (18 - 64) - R10 000')
        inkomo_fam = Plan.objects.get(scheme=self.pelo_tfsg, name='INKOMO FAMILY CASH PLAN - (18 - 64) - R14 000')
        combo = Plan.objects.get(scheme=self.pelo_tfsg, name='OM INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R40 000')
        pensioner = Plan.objects.get(scheme=self.pelo_tfsg, name='OM SINGLE MEMBER PENSIONER F1 GROCERY - (85+) - R7 500')
        rma_combo = Plan.objects.get(scheme=self.pelo_tfsg, name='COMBO PLAN 2026 - MAIN MEMBER (18-64)')

        self.assertEqual(brons.binder_rate, Decimal('32.00'))
        self.assertEqual(inkomo_fam.binder_rate, Decimal('72.00'))
        self.assertEqual(combo.binder_rate, Decimal('67.00'))
        self.assertEqual(combo.main_uw_premium, Decimal('60.00'))
        self.assertEqual(combo.wholesale_rate, Decimal('132.00'))
        self.assertEqual(pensioner.binder_rate, Decimal('39.00'))
        # RMA3 keeps binder == UW and +30% wholesale on TFSG
        self.assertEqual(rma_combo.main_uw_premium, Decimal('52.99'))
        self.assertEqual(rma_combo.binder_rate, Decimal('52.99'))
        self.assertEqual(rma_combo.wholesale_rate, Decimal('69.00'))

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
        self.assertIn('created=53, updated=1', out.getvalue())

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
