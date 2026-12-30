from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path
import tempfile

from django.core.management import call_command
from django.test import TestCase
from openpyxl import load_workbook

from branches.models import Bank, Branch
from members.models import Dependent, Member, Policy, PolicyNote
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


class OptimizeAllSchemesPlansTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB Opt Test', branch_code='250655')
        cls.branch = Branch.objects.create(
            name='LGGS', bank=cls.bank, code='LGGS', phone='0110000000', physical_address='1 Main St',
        )
        cls.scheme = Scheme.objects.create(
            branch=cls.branch,
            name='Test Opt Scheme',
            registration_no='REG-OPT',
            fsp_number='0',
            email='opt@example.com',
            phone='0110000001',
            debit_order_no='DO-OPT',
            account_no='100088',
        )
        cls.master_scheme = Scheme.objects.create(
            branch=cls.branch,
            name='LGGS - Master Templates',
            registration_no='REG-OPT-M',
            fsp_number='0',
            email='optm@example.com',
            phone='0110000002',
            debit_order_no='DO-OPTM',
            account_no='100089',
        )

        # CLIENTELE plans
        cls.cnt_sm_15 = Plan.objects.create(
            scheme=cls.scheme, name='CNT SINGLE MEMBER - (18 - 64) - R15 000',
            template_code='CNTSM1864R15K', underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('15000.00'), main_uw_premium=Decimal('22.00'),
            binder_rate=Decimal('22.00'), wholesale_rate=Decimal('49.00'),
            premium=Decimal('49.00'), main_premium=Decimal('49.00'),
            main_age_from=18, main_age_to=64, spouses_allowed=0, children_allowed=0, extended_allowed=0,
        )
        cls.cnt_fam_15 = Plan.objects.create(
            scheme=cls.scheme, name='CNT FAMILY PLAN - (18 - 64) - R15 000',
            template_code='CNTFAM1864R15K', underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('15000.00'), main_uw_premium=Decimal('46.00'),
            binder_rate=Decimal('46.00'), wholesale_rate=Decimal('97.00'),
            premium=Decimal('97.00'), main_premium=Decimal('97.00'),
            main_age_from=18, main_age_to=64, spouses_allowed=1, children_allowed=6, extended_allowed=0,
        )
        cls.cnt_m6_15 = Plan.objects.create(
            scheme=cls.scheme, name='CNT MEMBER + 6 PLAN - (18 - 64) - R15 000',
            template_code='CNTM61864R15K', underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('15000.00'), main_uw_premium=Decimal('121.00'),
            binder_rate=Decimal('121.00'), wholesale_rate=Decimal('209.00'),
            premium=Decimal('209.00'), main_premium=Decimal('209.00'),
            main_age_from=18, main_age_to=64, spouses_allowed=1, children_allowed=6, extended_allowed=6,
        )
        cls.cnt_m9_15 = Plan.objects.create(
            scheme=cls.scheme, name='CNT MEMBER + 9 PLAN - (18 - 64) - R15 000',
            template_code='CNTM91864R15K', underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('15000.00'), main_uw_premium=Decimal('180.00'),
            binder_rate=Decimal('180.00'), wholesale_rate=Decimal('260.00'),
            premium=Decimal('260.00'), main_premium=Decimal('260.00'),
            main_age_from=18, main_age_to=64, spouses_allowed=1, children_allowed=6, extended_allowed=9,
        )

        # RMA3 plans (must NEVER switch to CLIENTELE)
        cls.rma_sm_15 = Plan.objects.create(
            scheme=cls.scheme, name='RMA3 SINGLE MEMBER - (18 - 64) - R15 000',
            template_code='RMA3SM1864R15K', underwriter='RAND MUTUAL ASSURANCE', policy_type='cash',
            main_cover=Decimal('15000.00'), main_uw_premium=Decimal('39.75'),
            binder_rate=Decimal('44.00'), wholesale_rate=Decimal('52.00'),
            premium=Decimal('52.00'), main_premium=Decimal('52.00'),
            main_age_from=18, main_age_to=64, spouses_allowed=0, children_allowed=0, extended_allowed=20,
        )
        PlanMemberTier.objects.create(
            plan=cls.rma_sm_15, user_type='Extended', age_from=18, age_to=64,
            cover=Decimal('15000.00'), underwriter_cover=Decimal('15000.00'), premium=Decimal('63.00'),
            underwriter_premium=Decimal('48.09'), binder_rate=Decimal('53.00'), wholesale_rate=Decimal('63.00'),
        )

        # Bespoke-linked plan (must be skipped)
        cls.master_cnt = Plan.objects.create(
            scheme=cls.master_scheme, is_master_template=True, is_active=True,
            name='CNT FAMILY PLAN - (18 - 64) - R15 000', template_code='CNTFAM1864R15K',
            underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('15000.00'), main_uw_cover=Decimal('15000.00'),
            wholesale_rate=Decimal('97.00'), premium=Decimal('97.00'),
        )
        cls.bespoke_plan = Plan.objects.create(
            scheme=cls.scheme, master_plan=cls.master_cnt,
            name='BESPOKE INKOMO FAMILY R10 000', template_code='CNTFAM1864R15K',
            underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('10000.00'), main_uw_cover=Decimal('15000.00'),
            wholesale_rate=Decimal('97.00'), premium=Decimal('185.00'), main_premium=Decimal('185.00'),
            main_age_from=18, main_age_to=64, spouses_allowed=1, children_allowed=6,
        )

    def _pol(self, pol_no, plan, dob=date(1985, 1, 1)):
        m = Member.objects.create(
            first_name='Main', last_name=pol_no, id_number='8501015000081',
            gender='Male', date_of_birth=dob, phone_number='0820000000',
        )
        return Policy.objects.create(
            member=m, scheme=self.scheme, plan=plan,
            policy_number=pol_no, membership_number=pol_no, base_policy_number=pol_no,
            status='active', is_complete=True,
            cover_amount=plan.main_cover, premium_amount=plan.premium,
        )

    def test_downgrade_split_underwriter_lock_bespoke_and_idempotency(self):
        # 1. Family plan with no spouse/children -> Single Member
        p_fam = self._pol('FAM-1', self.cnt_fam_15)

        # 2. M+9 with 5 adult extendeds -> M+6 (NOT split since 5 > max_split 2)
        p_m9 = self._pol('M9-1', self.cnt_m9_15)
        for i in range(5):
            Dependent.objects.create(
                policy=p_m9, relationship='Extended Family', first_name=f'Ext{i}', last_name='Test',
                gender='Female', date_of_birth=date(1988, 1, 1), cover_amount=Decimal('15000.00'),
            )

        # 3. M+6 with 2 adult extendeds -> split into Single Member + 2 sub-policies (R147 vs R209)
        p_split = self._pol('SPL-1', self.cnt_m6_15)
        for i in range(2):
            Dependent.objects.create(
                policy=p_split, relationship='Extended Family', first_name=f'Spl{i}', last_name='Test',
                gender='Female', date_of_birth=date(1990, 2, 2), cover_amount=Decimal('15000.00'),
            )

        # 4. M+6 with 1 minor (<18) extended -> NOT split
        p_minor = self._pol('MIN-1', self.cnt_m6_15)
        Dependent.objects.create(
            policy=p_minor, relationship='Extended Family', first_name='Kid', last_name='Ext',
            gender='Female', date_of_birth=date(2015, 5, 5), cover_amount=Decimal('15000.00'),
        )

        # 5. RMA3 Single Member stays RMA3 even though Clientele SM is cheaper (R49 vs R52)
        p_rma = self._pol('RMA-1', self.rma_sm_15)

        # 6. Bespoke plan untouched
        p_bespoke = self._pol('BSP-1', self.bespoke_plan)

        # Dry-run writes Excel report and leaves DB completely untouched
        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_path = Path(tmpdir) / 'opt.xlsx'
            out_dry = StringIO()
            call_command('optimize_all_schemes_plans', '--output-xlsx', str(xlsx_path), stdout=out_dry)
            self.assertIn('DRY-RUN COMPLETE', out_dry.getvalue())
            self.assertTrue(xlsx_path.exists())
            wb = load_workbook(xlsx_path)
            self.assertEqual(wb.sheetnames[0], 'Scheme Summary')

        p_fam.refresh_from_db()
        self.assertEqual(p_fam.plan_id, self.cnt_fam_15.pk)
        self.assertEqual(Policy.objects.filter(scheme=self.scheme).count(), 6)

        # Apply persists all changes
        out_apply = StringIO()
        call_command('optimize_all_schemes_plans', '--apply', stdout=out_apply)

        p_fam.refresh_from_db()
        p_m9.refresh_from_db()
        p_split.refresh_from_db()
        p_minor.refresh_from_db()
        p_rma.refresh_from_db()
        p_bespoke.refresh_from_db()

        self.assertEqual(p_fam.plan_id, self.cnt_sm_15.pk)
        self.assertEqual(p_m9.plan_id, self.cnt_m6_15.pk)
        self.assertEqual(p_split.plan_id, self.cnt_sm_15.pk)
        self.assertEqual(p_split.dependents.count(), 0)
        subs = Policy.objects.filter(parent_policy=p_split)
        self.assertEqual(subs.count(), 2)
        for sub in subs:
            self.assertEqual(sub.plan_id, self.cnt_sm_15.pk)
            self.assertEqual(sub.premium_amount, Decimal('49.00'))

        self.assertEqual(p_minor.plan_id, self.cnt_m6_15.pk)
        self.assertEqual(p_rma.plan_id, self.rma_sm_15.pk)
        self.assertEqual(p_bespoke.plan_id, self.bespoke_plan.pk)
        self.assertTrue(PolicyNote.objects.filter(policy=p_split, tags__contains='split-parent').exists())

        # Re-running --apply is idempotent (0 further changes)
        out_rerun = StringIO()
        call_command('optimize_all_schemes_plans', '--apply', stdout=out_rerun)
        self.assertIn('DirectChanges=0, Splits=0 (+0 sub-policies)', out_rerun.getvalue())

    def test_wholesale_first_ranking_and_unlinked_cremation_protection(self):
        # Single Member with high custom retail (R310) but LOWER wholesale (R49)
        # must NEVER move to Family Plan (un-marked-up retail R97, higher wholesale R97)!
        sm_custom = Plan.objects.create(
            scheme=self.scheme, name='CNT SINGLE MEMBER - (65 - 74) - R20 000',
            template_code='CNTSM6574R20K', underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('20000.00'), main_uw_premium=Decimal('72.00'),
            binder_rate=Decimal('72.00'), wholesale_rate=Decimal('106.00'),
            premium=Decimal('310.00'), main_premium=Decimal('310.00'),
            main_age_from=65, main_age_to=74, spouses_allowed=0, children_allowed=0, extended_allowed=0,
        )
        Plan.objects.create(
            scheme=self.scheme, name='CNT FAMILY PLAN - (65 - 74) - R20 000',
            template_code='CNTFAM6574R20K', underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('20000.00'), main_uw_premium=Decimal('108.00'),
            binder_rate=Decimal('108.00'), wholesale_rate=Decimal('152.00'),
            premium=Decimal('152.00'), main_premium=Decimal('152.00'),
            main_age_from=65, main_age_to=74, spouses_allowed=1, children_allowed=6, extended_allowed=0,
        )
        cremation = Plan.objects.create(
            scheme=self.scheme, name='CNT FAMILY PLAN - (65 - 74) - R20 000 (Cremation)',
            template_code='CNTFAM6574R30K', underwriter='CLIENTELE', policy_type='cash',
            main_cover=Decimal('20000.00'), main_uw_premium=Decimal('162.00'),
            binder_rate=Decimal('162.00'), wholesale_rate=Decimal('223.00'),
            premium=Decimal('340.00'), main_premium=Decimal('340.00'),
            main_age_from=65, main_age_to=74, spouses_allowed=1, children_allowed=6, extended_allowed=0,
        )

        p_sm = self._pol('SM-CUST-1', sm_custom, dob=date(1958, 1, 1))
        p_crem = self._pol('CREM-1', cremation, dob=date(1958, 1, 1))

        call_command('optimize_all_schemes_plans', '--apply', stdout=StringIO())
        p_sm.refresh_from_db()
        p_crem.refresh_from_db()

        self.assertEqual(p_sm.plan_id, sm_custom.pk)
        self.assertEqual(p_crem.plan_id, cremation.pk)
