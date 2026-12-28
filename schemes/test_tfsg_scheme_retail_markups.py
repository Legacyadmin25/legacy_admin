from datetime import date
from decimal import Decimal
import io

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Dependent, Member, Policy
from schemes.management.commands.apply_tfsg_scheme_retail_markups import (
    TFSG_SCHEME_MARKUPS,
    calc_scheme_retail_rate,
)
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


class TfsgSchemeRetailMarkupsTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.tfsg = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)
        self.lggs = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)

        def _make_scheme(branch, name, prefix):
            return Scheme.objects.create(
                branch=branch,
                name=name,
                prefix=prefix,
                registration_no=f'REG-{prefix}',
                fsp_number=f'FSP-{prefix}',
                email=f'{prefix.lower()}@example.com',
                phone='0110000000',
                debit_order_no=f'DO-{prefix}',
                account_no=f'100{prefix}',
            )

        self.bolokang = _make_scheme(self.tfsg, 'Bolokang Bahlakoana Funeral Home', 'BOL')
        self.rhoda = _make_scheme(self.tfsg, 'CJ Rhoda Funeral Services', 'CJR')
        self.ecclesa = _make_scheme(self.tfsg, 'Ecclesa Funeral Services', 'ECC')
        self.kwamohale = _make_scheme(self.tfsg, 'Kwamohale Funeral Undertakers', 'KWM')
        self.lesiding = _make_scheme(self.tfsg, 'Lesiding Granite & tombstone', 'LES')
        self.dandelion = _make_scheme(self.tfsg, 'Dandelion', 'DAN')
        self.sammys = _make_scheme(self.tfsg, "Sammy's Funerals", 'SAM')
        self.saralee = _make_scheme(self.tfsg, 'Saraliee', 'SAR')
        self.umndeni = _make_scheme(self.tfsg, 'Umndeni', 'UMD')
        self.bmn = _make_scheme(self.tfsg, 'BMN Funerals', 'BMN')
        self.debt_removal = _make_scheme(self.tfsg, 'Debt Removal', 'DBT')

        # Untouched TFSG scheme & untouched LGGS scheme with matching name
        self.amabinda = _make_scheme(self.tfsg, 'Amabinda', 'AMA')
        self.lggs_bolokang = _make_scheme(self.lggs, 'Bolokang', 'LBOL')

    def test_rounding_formula_matches_spec(self):
        self.assertEqual(len(TFSG_SCHEME_MARKUPS), 28)
        self.assertEqual(calc_scheme_retail_rate(Decimal('33.00'), 40), Decimal('56.00'))
        self.assertEqual(calc_scheme_retail_rate(Decimal('79.00'), 40), Decimal('121.00'))
        self.assertEqual(calc_scheme_retail_rate(Decimal('143.00'), 50), Decimal('225.00'))
        self.assertEqual(calc_scheme_retail_rate(Decimal('68.00'), 30), Decimal('98.00'))
        # Paid extended tier markup without +R10
        self.assertEqual(calc_scheme_retail_rate(Decimal('42.00'), 40, Decimal('0.00')), Decimal('59.00'))

    def test_dry_run_apply_idempotency_and_scope_isolation(self):
        # Bolokang (40% + R10): Clientele plan + RMA3 plan with paid extended tier + zero-WS plan
        bol_cnt = Plan.objects.create(
            scheme=self.bolokang,
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            template_code='CNTSM1864R10K',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('15.00'),
            binder_rate=Decimal('17.00'),
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            is_active=True,
        )
        bol_rma = Plan.objects.create(
            scheme=self.bolokang,
            name='RMA3 SINGLE MEMBER - (18 - 64) - R15 000',
            template_code='RMA3SM1864R15K',
            underwriter='RAND MUTUAL ASSURANCE',
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('39.75'),
            binder_rate=Decimal('39.75'),
            wholesale_rate=Decimal('52.00'),
            premium=Decimal('52.00'),
            main_premium=Decimal('52.00'),
            is_active=True,
        )
        paid_ext_tier = PlanMemberTier.objects.create(
            plan=bol_rma,
            user_type='Extended',
            age_from=18,
            age_to=64,
            cover=Decimal('10000.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('32.06'),
            binder_rate=Decimal('32.06'),
            wholesale_rate=Decimal('42.00'),
            premium=Decimal('42.00'),
        )
        included_ext_tier = PlanMemberTier.objects.create(
            plan=bol_cnt,
            user_type='Extended',
            age_from=0,
            age_to=99,
            cover=Decimal('10000.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('0.00'),
            binder_rate=Decimal('0.00'),
            wholesale_rate=Decimal('0.00'),
            premium=Decimal('0.00'),
        )
        zero_ws_plan = Plan.objects.create(
            scheme=self.bolokang,
            name='OLD LEGACY ZERO WS PLAN',
            underwriter='OTHER',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            wholesale_rate=Decimal('0.00'),
            premium=Decimal('99.00'),
            main_premium=Decimal('99.00'),
            is_active=False,
        )

        # Rhoda (50% + R10): WS 143 -> 215 + 10 = 225
        rhoda_plan = Plan.objects.create(
            scheme=self.rhoda,
            name='CNT MEMBER + 6 PLAN - (18 - 64) - R10 000',
            template_code='CNTM61864R10K',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('89.00'),
            binder_rate=Decimal('98.00'),
            wholesale_rate=Decimal('143.00'),
            premium=Decimal('143.00'),
            main_premium=Decimal('143.00'),
            is_active=True,
        )
        # Ecclesa (30% + R10): WS 68 -> 88 + 10 = 98
        ecc_plan = Plan.objects.create(
            scheme=self.ecclesa,
            name='CNT FAMILY PLAN - (18 - 64) - R10 000',
            template_code='CNTFAM1864R10K',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('29.00'),
            binder_rate=Decimal('32.00'),
            wholesale_rate=Decimal('68.00'),
            premium=Decimal('68.00'),
            main_premium=Decimal('68.00'),
            is_active=True,
        )
        # BMN Funerals (40% + R10), Debt Removal (50% + R10), Saraliee (30% + R10), Umndeni (40% + R10)
        bmn_plan = Plan.objects.create(
            scheme=self.bmn,
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            is_active=True,
        )
        debt_plan = Plan.objects.create(
            scheme=self.debt_removal,
            name='CNT MEMBER + 6 PLAN - (18 - 64) - R10 000',
            wholesale_rate=Decimal('143.00'),
            premium=Decimal('143.00'),
            main_premium=Decimal('143.00'),
            is_active=True,
        )
        sar_plan = Plan.objects.create(
            scheme=self.saralee,
            name='CNT FAMILY PLAN - (18 - 64) - R10 000',
            wholesale_rate=Decimal('68.00'),
            premium=Decimal('68.00'),
            main_premium=Decimal('68.00'),
            is_active=True,
        )
        umd_plan = Plan.objects.create(
            scheme=self.umndeni,
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            is_active=True,
        )
        # Untouched TFSG scheme (Amabinda) & LGGS scheme (Bolokang)
        ama_plan = Plan.objects.create(
            scheme=self.amabinda,
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            is_active=True,
        )
        lggs_plan = Plan.objects.create(
            scheme=self.lggs_bolokang,
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            is_active=True,
        )

        # Active policy with no paid dependents + active policy with paid dependent + cancelled policy
        m1 = Member.objects.create(first_name='A', last_name='One', id_number='8001015009087', date_of_birth=date(1980, 1, 1), phone_number='0821111111')
        pol_simple = Policy.objects.create(member=m1, scheme=self.bolokang, plan=bol_cnt, policy_number='BOL001', status='active', cover_amount=Decimal('10000.00'), premium_amount=Decimal('33.00'))

        m2 = Member.objects.create(first_name='B', last_name='Two', id_number='8501015009086', date_of_birth=date(1985, 1, 1), phone_number='0822222222')
        pol_with_dep = Policy.objects.create(member=m2, scheme=self.bolokang, plan=bol_rma, policy_number='BOL002', status='active', cover_amount=Decimal('15000.00'), premium_amount=Decimal('94.00'))
        Dependent.objects.create(policy=pol_with_dep, relationship='Extended Family', first_name='Ext', last_name='Two', date_of_birth=date(1975, 5, 5), cover_amount=Decimal('10000.00'), premium_amount=Decimal('42.00'))

        m3 = Member.objects.create(first_name='C', last_name='Three', id_number='9001015009087', date_of_birth=date(1990, 1, 1), phone_number='0823333333')
        pol_cancelled = Policy.objects.create(member=m3, scheme=self.bolokang, plan=bol_cnt, policy_number='BOL003', status='cancelled', cover_amount=Decimal('10000.00'), premium_amount=Decimal('33.00'))

        # Dry-run MUST roll back all changes
        out_dry = io.StringIO()
        call_command('apply_tfsg_scheme_retail_markups', stdout=out_dry)
        self.assertIn('DRY-RUN COMPLETE', out_dry.getvalue())
        self.assertIn('matched_schemes=11/28', out_dry.getvalue())
        self.assertIn('Amabinda', out_dry.getvalue())
        bol_cnt.refresh_from_db()
        pol_simple.refresh_from_db()
        self.assertEqual(bol_cnt.premium, Decimal('33.00'))
        self.assertEqual(pol_simple.premium_amount, Decimal('33.00'))

        # Apply persists exact retail rates and syncs active policies only
        out_apply = io.StringIO()
        call_command('apply_tfsg_scheme_retail_markups', apply=True, stdout=out_apply)
        self.assertIn('APPLIED: TFSG scheme retail markups updated.', out_apply.getvalue())

        for obj in (bol_cnt, bol_rma, paid_ext_tier, included_ext_tier, zero_ws_plan, rhoda_plan, ecc_plan, bmn_plan, debt_plan, sar_plan, umd_plan, ama_plan, lggs_plan, pol_simple, pol_with_dep, pol_cancelled):
            obj.refresh_from_db()

        # Bolokang: 33 -> 46 + 10 = 56; 52 -> 73 + 10 = 83; ext tier 42 -> 59 (no +10)
        self.assertEqual(bol_cnt.premium, Decimal('56.00'))
        self.assertEqual(bol_cnt.main_premium, Decimal('56.00'))
        self.assertEqual(bol_cnt.main_uw_premium, Decimal('15.00'))
        self.assertEqual(bol_cnt.binder_rate, Decimal('17.00'))
        self.assertEqual(bol_cnt.wholesale_rate, Decimal('33.00'))
        self.assertEqual(bol_rma.premium, Decimal('83.00'))
        self.assertEqual(bol_rma.wholesale_rate, Decimal('52.00'))
        self.assertEqual(paid_ext_tier.premium, Decimal('59.00'))
        self.assertEqual(paid_ext_tier.wholesale_rate, Decimal('42.00'))
        self.assertEqual(included_ext_tier.premium, Decimal('0.00'))
        self.assertEqual(zero_ws_plan.premium, Decimal('99.00'))

        # Rhoda, Ecclesa, BMN, Debt Removal, Saraliee, Umndeni
        self.assertEqual(rhoda_plan.premium, Decimal('225.00'))
        self.assertEqual(ecc_plan.premium, Decimal('98.00'))
        self.assertEqual(bmn_plan.premium, Decimal('56.00'))
        self.assertEqual(debt_plan.premium, Decimal('225.00'))
        self.assertEqual(sar_plan.premium, Decimal('98.00'))
        self.assertEqual(umd_plan.premium, Decimal('56.00'))

        # Active policies synced (bol_rma 83 + dependent 42 = 125); cancelled policy untouched
        self.assertEqual(pol_simple.premium_amount, Decimal('56.00'))
        self.assertEqual(pol_with_dep.premium_amount, Decimal('125.00'))
        self.assertEqual(pol_cancelled.premium_amount, Decimal('33.00'))

        # Untouched schemes remain untouched
        self.assertEqual(ama_plan.premium, Decimal('33.00'))
        self.assertEqual(lggs_plan.premium, Decimal('33.00'))

        # Idempotent re-run
        out_rerun = io.StringIO()
        call_command('apply_tfsg_scheme_retail_markups', apply=True, stdout=out_rerun)
        self.assertIn('plans_updated=0', out_rerun.getvalue())
        self.assertIn('ext_tiers_updated=0', out_rerun.getvalue())
        self.assertIn('policies_updated=0', out_rerun.getvalue())
