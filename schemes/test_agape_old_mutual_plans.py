from decimal import Decimal
import io

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from schemes.management.commands.import_agape_old_mutual_plans import AGAPE_OLD_MUTUAL_PLANS
from schemes.models import Plan, Scheme


class AgapeOldMutualPlansTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.lggs = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)

        self.master_scheme = Scheme.objects.create(
            branch=self.lggs,
            name='LGGS — Master Templates',
            prefix='LGGS-MT',
            registration_no='MASTER-CATALOG',
            fsp_number='MASTER-CATALOG',
            email='master@example.com',
            phone='0110000000',
            debit_order_no='MASTER',
            account_no='1000000',
        )
        self.agape = Scheme.objects.create(
            branch=self.lggs,
            name='Agape Funeral Services',
            prefix='AGP',
            registration_no='REG-AGP',
            fsp_number='FSP-AGP',
            email='agape@example.com',
            phone='0110000001',
            debit_order_no='DO-AGP',
            account_no='1000001',
        )
        self.other = Scheme.objects.create(
            branch=self.lggs,
            name='Other Parlour',
            prefix='OTH',
            registration_no='REG-OTH',
            fsp_number='FSP-OTH',
            email='other@example.com',
            phone='0110000002',
            debit_order_no='DO-OTH',
            account_no='1000002',
        )

        # Standard Clientele Master plan + regular linked Agape CNT plan
        self.lggs_master = Plan.objects.create(
            scheme=self.master_scheme,
            master_branch=self.lggs,
            is_master_template=True,
            catalog_scope='branch',
            plan_type_group='CLIENTELE SINGLE MEMBERS',
            template_code='CNTSM1864R10K',
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('20.00'),
            binder_rate=Decimal('20.00'),
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            is_active=True,
        )
        self.agape_regular_cnt = Plan.objects.create(
            scheme=self.agape,
            master_plan=self.lggs_master,
            master_branch=self.lggs,
            is_master_template=False,
            catalog_scope='branch',
            plan_type_group='CLIENTELE SINGLE MEMBERS',
            template_code='CNTSM1864R10K',
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('20.00'),
            binder_rate=Decimal('20.00'),
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('50.00'),
            main_premium=Decimal('50.00'),
            is_active=True,
        )

    def test_direct_to_scheme_2tab_does_not_overwrite_regular_clientele_plans(self):
        self.assertEqual(len(AGAPE_OLD_MUTUAL_PLANS), 20)

        # Dry-run writes nothing
        out_dry = io.StringIO()
        call_command('import_agape_old_mutual_plans', stdout=out_dry)
        self.assertIn('DRY-RUN COMPLETE', out_dry.getvalue())
        self.assertEqual(Plan.objects.filter(scheme=self.agape, name__startswith='OMCNT').count(), 0)

        # Apply imports 20 standalone OMCNT plans ONLY onto Agape
        call_command('import_agape_old_mutual_plans', apply=True, stdout=io.StringIO())

        omcnt_agape = Plan.objects.filter(scheme=self.agape, name__startswith='OMCNT')
        self.assertEqual(omcnt_agape.count(), 20)
        self.assertEqual(Plan.objects.filter(scheme=self.other, name__startswith='OMCNT').count(), 0)
        self.assertEqual(Plan.objects.filter(is_master_template=True, name__startswith='OMCNT').count(), 0)
        self.assertTrue(all(p.master_plan_id is None and not p.is_master_template and p.underwriter == 'CLIENTELE' for p in omcnt_agape))

        # Regular Clientele CNT plan on Agape is completely untouched
        self.agape_regular_cnt.refresh_from_db()
        self.assertEqual(self.agape_regular_cnt.name, 'CNT SINGLE MEMBER - (18 - 64) - R10 000')
        self.assertEqual(self.agape_regular_cnt.master_plan_id, self.lggs_master.pk)
        self.assertEqual(self.agape_regular_cnt.main_uw_premium, Decimal('20.00'))
        self.assertEqual(self.agape_regular_cnt.wholesale_rate, Decimal('33.00'))
        self.assertEqual(self.agape_regular_cnt.premium, Decimal('50.00'))

        # Row 15 (Member + Spouse) intentionally stays on CNTFAM6574R15K with Spouse-only rules
        ms_plan = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT MEMBER + SPOUSE PLAN - (65 - 74) - R15 000',
        )
        self.assertEqual(ms_plan.template_code, 'CNTFAM6574R15K')
        self.assertEqual(ms_plan.spouses_allowed, 1)
        self.assertEqual(ms_plan.children_allowed, 0)
        self.assertEqual(ms_plan.main_uw_premium, Decimal('98.00'))
        self.assertEqual(ms_plan.wholesale_rate, Decimal('214.00'))

        # Row 20 (Family) keeps CNTFAM6574R15K and Family rules
        fam_plan = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT FAMILY PLAN - (65 - 74) - R15 000',
        )
        self.assertEqual(fam_plan.template_code, 'CNTFAM6574R15K')
        self.assertEqual(fam_plan.spouses_allowed, 1)
        self.assertEqual(fam_plan.children_allowed, 6)
        self.assertEqual(fam_plan.main_uw_premium, Decimal('83.00'))
        self.assertEqual(fam_plan.wholesale_rate, Decimal('227.00'))

        # Set custom retail price on one OMCNT plan, then re-run -> idempotent & retail preserved
        sm10 = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT SINGLE MEMBER - (18 - 64) - R10 000',
        )
        sm10.premium = Decimal('49.00')
        sm10.main_premium = Decimal('49.00')
        sm10.save(update_fields=['premium', 'main_premium'])

        out_re = io.StringIO()
        call_command('import_agape_old_mutual_plans', apply=True, stdout=out_re)
        self.assertIn('created=0, updated=20', out_re.getvalue())
        self.assertEqual(Plan.objects.filter(scheme=self.agape, name__startswith='OMCNT').count(), 20)
        sm10.refresh_from_db()
        self.assertEqual(sm10.premium, Decimal('49.00'))
        self.assertEqual(sm10.main_premium, Decimal('49.00'))

    def test_master_clientele_sync_and_allocation_do_not_overwrite_agape_omcnt_plans(self):
        call_command('import_agape_old_mutual_plans', apply=True, stdout=io.StringIO())

        # Standard LGGS Clientele master update updates regular CNT plan, NOT Agape OMCNT plan
        call_command('update_lggs_clientele_rates', apply=True, stdout=io.StringIO())

        omcnt_sm10 = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT SINGLE MEMBER - (18 - 64) - R10 000',
        )
        self.assertIsNone(omcnt_sm10.master_plan_id)
        self.assertEqual(omcnt_sm10.main_uw_premium, Decimal('15.00'))
        self.assertEqual(omcnt_sm10.wholesale_rate, Decimal('25.00'))

        self.agape_regular_cnt.refresh_from_db()
        self.assertEqual(self.agape_regular_cnt.main_uw_premium, Decimal('15.00'))
        self.assertEqual(self.agape_regular_cnt.wholesale_rate, Decimal('33.00'))

        # Master allocation must NOT link Agape OMCNT plan to LGGS CNT master plan
        call_command(
            'allocate_branch_master_plans',
            branch='LGGS',
            underwriter='CLIENTELE',
            apply=True,
            stdout=io.StringIO(),
        )
        omcnt_sm10.refresh_from_db()
        self.assertIsNone(omcnt_sm10.master_plan_id)
        self.assertEqual(omcnt_sm10.main_uw_premium, Decimal('15.00'))
        self.assertEqual(omcnt_sm10.wholesale_rate, Decimal('25.00'))
