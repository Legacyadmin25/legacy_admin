from decimal import Decimal
import io

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from schemes.management.commands.update_lggs_clientele_rates import LGGS_CLIENTELE_RATES
from schemes.management.commands.update_tfsg_clientele_rates import TFSG_CLIENTELE_RATES
from schemes.models import Plan, Scheme


class UpdateLGGSClienteleRatesTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.lggs = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)
        self.tfsg = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)

        self.lggs_master_scheme = Scheme.objects.create(
            branch=self.lggs,
            name='LGGS — Master Templates',
            prefix='LGGS-MT',
            registration_no='MASTER-CATALOG',
            fsp_number='MASTER-CATALOG',
            email='master-lggs@example.com',
            phone='0110000000',
            debit_order_no='MASTER',
            account_no='1000000',
        )
        self.lggs_parlour = Scheme.objects.create(
            branch=self.lggs,
            name='African Legacy Burial Society',
            prefix='ALB',
            registration_no='REG-ALB',
            fsp_number='FSP-ALB',
            email='alb@example.com',
            phone='0110000001',
            debit_order_no='DO-ALB',
            account_no='1000001',
        )
        self.tfsg_master_scheme = Scheme.objects.create(
            branch=self.tfsg,
            name='TFSG — Master Templates',
            prefix='TFSG-MT',
            registration_no='MASTER-CATALOG',
            fsp_number='MASTER-CATALOG',
            email='master-tfsg@example.com',
            phone='0110000002',
            debit_order_no='MASTER',
            account_no='1000002',
        )

        # Old LGGS master plan (old UW=124, old WS=124)
        self.lggs_master = Plan.objects.create(
            scheme=self.lggs_master_scheme,
            master_branch=self.lggs,
            is_master_template=True,
            catalog_scope='branch',
            template_code='CNTMC6574R10K',
            name='CNT MEMBER + CHILDREN PLAN - (65 - 74) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('124.00'),
            binder_rate=Decimal('124.00'),
            wholesale_rate=Decimal('124.00'),
            premium=Decimal('124.00'),
            main_premium=Decimal('124.00'),
        )
        # Derived LGGS scheme plan with custom retail price R180.00
        self.lggs_derived = Plan.objects.create(
            scheme=self.lggs_parlour,
            master_plan=self.lggs_master,
            is_master_template=False,
            catalog_scope='branch',
            template_code='CNTMC6574R10K',
            name='CNT MEMBER + CHILDREN PLAN - (65 - 74) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('124.00'),
            binder_rate=Decimal('124.00'),
            wholesale_rate=Decimal('124.00'),
            premium=Decimal('180.00'),
            main_premium=Decimal('180.00'),
        )
        # TFSG master plan (must remain untouched!)
        self.tfsg_master = Plan.objects.create(
            scheme=self.tfsg_master_scheme,
            master_branch=self.tfsg,
            is_master_template=True,
            catalog_scope='branch',
            template_code='CNTMC6574R10K',
            name='CNT MEMBER + CHILDREN PLAN - (65 - 74) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('124.00'),
            binder_rate=Decimal('124.00'),
            wholesale_rate=Decimal('124.00'),
            premium=Decimal('124.00'),
            main_premium=Decimal('124.00'),
        )

    def test_144_codes_defined_and_updates_only_lggs_preserving_retail(self):
        self.assertEqual(len(LGGS_CLIENTELE_RATES), 144)

        # Dry-run rolls back cleanly
        out_dry = io.StringIO()
        call_command('update_lggs_clientele_rates', stdout=out_dry)
        self.lggs_master.refresh_from_db()
        self.assertEqual(self.lggs_master.main_uw_premium, Decimal('124.00'))
        self.assertIn('DRY-RUN COMPLETE', out_dry.getvalue())

        # Apply updates LGGS master + derived cost rates, preserves derived retail R180, leaves TFSG untouched
        out_apply = io.StringIO()
        call_command('update_lggs_clientele_rates', apply=True, stdout=out_apply)

        self.lggs_master.refresh_from_db()
        self.assertEqual(self.lggs_master.main_uw_premium, Decimal('62.00'))
        self.assertEqual(self.lggs_master.wholesale_rate, Decimal('112.00'))
        self.assertEqual(self.lggs_master.premium, Decimal('112.00'))

        self.lggs_derived.refresh_from_db()
        self.assertEqual(self.lggs_derived.main_uw_premium, Decimal('62.00'))
        self.assertEqual(self.lggs_derived.wholesale_rate, Decimal('112.00'))
        self.assertEqual(self.lggs_derived.premium, Decimal('180.00'))
        self.assertEqual(self.lggs_derived.main_premium, Decimal('180.00'))

        self.tfsg_master.refresh_from_db()
        self.assertEqual(self.tfsg_master.main_uw_premium, Decimal('124.00'))
        self.assertEqual(self.tfsg_master.wholesale_rate, Decimal('124.00'))

    def test_tfsg_144_codes_updates_only_tfsg_with_binder_and_preserves_retail(self):
        self.assertEqual(len(TFSG_CLIENTELE_RATES), 144)

        tfsg_parlour = Scheme.objects.create(
            branch=self.tfsg,
            name='Amabinda',
            prefix='AMB',
            registration_no='REG-AMB',
            fsp_number='FSP-AMB',
            email='amb@example.com',
            phone='0110000003',
            debit_order_no='DO-AMB',
            account_no='1000003',
        )
        tfsg_derived = Plan.objects.create(
            scheme=tfsg_parlour,
            master_plan=self.tfsg_master,
            is_master_template=False,
            catalog_scope='branch',
            template_code='CNTMC6574R10K',
            name='CNT MEMBER + CHILDREN PLAN - (65 - 74) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('124.00'),
            binder_rate=Decimal('124.00'),
            wholesale_rate=Decimal('124.00'),
            premium=Decimal('195.00'),
            main_premium=Decimal('195.00'),
        )

        # Dry-run rolls back cleanly
        call_command('update_tfsg_clientele_rates', stdout=io.StringIO())
        self.tfsg_master.refresh_from_db()
        self.assertEqual(self.tfsg_master.binder_rate, Decimal('124.00'))

        # Apply updates TFSG master + derived (UW=62, Binder=68, WS=112), preserves retail=195, leaves LGGS untouched
        call_command('update_tfsg_clientele_rates', apply=True, stdout=io.StringIO())
        self.tfsg_master.refresh_from_db()
        self.assertEqual(self.tfsg_master.main_uw_premium, Decimal('62.00'))
        self.assertEqual(self.tfsg_master.binder_rate, Decimal('68.00'))
        self.assertEqual(self.tfsg_master.wholesale_rate, Decimal('112.00'))
        self.assertEqual(self.tfsg_master.executive_spread, Decimal('6.00'))
        self.assertEqual(self.tfsg_master.branch_markup, Decimal('44.00'))

        tfsg_derived.refresh_from_db()
        self.assertEqual(tfsg_derived.main_uw_premium, Decimal('62.00'))
        self.assertEqual(tfsg_derived.binder_rate, Decimal('68.00'))
        self.assertEqual(tfsg_derived.wholesale_rate, Decimal('112.00'))
        self.assertEqual(tfsg_derived.premium, Decimal('195.00'))

        self.lggs_master.refresh_from_db()
        self.assertEqual(self.lggs_master.main_uw_premium, Decimal('124.00'))
