from decimal import Decimal
from io import StringIO
from pathlib import Path
import re
import tempfile

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from openpyxl import load_workbook

from branches.models import Bank, Branch
from schemes.management.commands.setup_maloy_funeral_scheme import (
    MANAGER_EMAIL,
    MANAGER_FIRST_NAME,
    MANAGER_LAST_NAME,
    MANAGER_PHONE,
    SCHEME_NAME,
    calc_wholesale_with_markup,
)
from schemes.models import Plan, Scheme
from settings_app.models import Branch as LegacyBranch, PlanMemberTier, UserProfile


User = get_user_model()


class SetupMaloyFuneralSchemeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB Maloy Test', branch_code='250655')
        cls.tfsg = Branch.objects.create(
            name='TFSG',
            bank=cls.bank,
            code='TFSG',
            phone='0110000000',
            physical_address='1 Main St',
        )
        cls.legacy_tfsg = LegacyBranch.objects.create(name='TFSG', code='TFSG')
        cls.master_scheme = Scheme.objects.create(
            branch=cls.tfsg,
            name='TFSG - Master Templates',
            registration_no='MASTER-TFSG',
            fsp_number='0',
            email='masters@tfsg.test',
            phone='0110000001',
            debit_order_no='DO-M',
            account_no='100001',
        )

        # 3 active CLIENTELE master templates
        cls.m_r10 = Plan.objects.create(
            scheme=cls.master_scheme,
            master_branch=cls.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            template_code='CNTSM1864R10K',
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            policy_type='cash',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('15.00'),
            binder_rate=Decimal('17.00'),
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            main_age_from=18,
            main_age_to=64,
            max_members=1,
        )
        cls.m_r15 = Plan.objects.create(
            scheme=cls.master_scheme,
            master_branch=cls.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            template_code='CNTSM1864R15K',
            name='CNT SINGLE MEMBER - (18 - 64) - R15 000',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('22.00'),
            binder_rate=Decimal('24.00'),
            wholesale_rate=Decimal('49.00'),
            premium=Decimal('49.00'),
            main_premium=Decimal('49.00'),
            main_age_from=18,
            main_age_to=64,
            max_members=1,
        )
        cls.m_r20 = Plan.objects.create(
            scheme=cls.master_scheme,
            master_branch=cls.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            template_code='CNTSM1864R20K',
            name='CNT SINGLE MEMBER - (18 - 64) - R20 000',
            policy_type='cash',
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('30.00'),
            binder_rate=Decimal('33.00'),
            wholesale_rate=Decimal('67.00'),
            premium=Decimal('67.00'),
            main_premium=Decimal('67.00'),
            main_age_from=18,
            main_age_to=64,
            max_members=1,
        )
        # Paid + included PlanMemberTier rows on m_r10
        PlanMemberTier.objects.create(
            plan=cls.m_r10,
            user_type='child',
            age_from=0,
            age_to=21,
            cover=Decimal('5000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('5000.00'),
            underwriter_premium=Decimal('0.00'),
            binder_rate=Decimal('0.00'),
            wholesale_rate=Decimal('0.00'),
        )
        PlanMemberTier.objects.create(
            plan=cls.m_r10,
            user_type='extended',
            age_from=18,
            age_to=64,
            cover=Decimal('10000.00'),
            premium=Decimal('33.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('15.00'),
            binder_rate=Decimal('17.00'),
            wholesale_rate=Decimal('33.00'),
        )

        # Should be ignored: non-CLIENTELE master
        Plan.objects.create(
            scheme=cls.master_scheme,
            master_branch=cls.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='RAND MUTUAL ASSURANCE',
            template_code='RMA3SM1864R10K',
            name='RMA3 SINGLE MEMBER - (18 - 64) - R10 000',
            policy_type='cash',
            main_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('26.50'),
            binder_rate=Decimal('29.00'),
            wholesale_rate=Decimal('34.00'),
            premium=Decimal('34.00'),
            main_premium=Decimal('34.00'),
        )
        # Should be ignored: inactive CLIENTELE master
        Plan.objects.create(
            scheme=cls.master_scheme,
            master_branch=cls.tfsg,
            is_master_template=True,
            is_active=False,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            template_code='CNTSM1864R99K',
            name='INACTIVE CLIENTELE PLAN',
            policy_type='cash',
            main_cover=Decimal('99000.00'),
            wholesale_rate=Decimal('100.00'),
            premium=Decimal('100.00'),
            main_premium=Decimal('100.00'),
        )

    def test_calc_wholesale_with_markup(self):
        self.assertEqual(calc_wholesale_with_markup(Decimal('33.00')), Decimal('40.00'))
        self.assertEqual(calc_wholesale_with_markup(Decimal('49.00')), Decimal('59.00'))
        self.assertEqual(calc_wholesale_with_markup(Decimal('67.00')), Decimal('80.00'))
        self.assertEqual(calc_wholesale_with_markup(Decimal('0.00')), Decimal('0.00'))

    def test_dry_run_creates_nothing(self):
        out = StringIO()
        call_command('setup_maloy_funeral_scheme', stdout=out)
        output = out.getvalue()
        self.assertIn('DRY-RUN COMPLETE', output)
        self.assertIn('<GENERATED ON --apply>', output)
        self.assertFalse(Scheme.objects.filter(name__iexact=SCHEME_NAME).exists())
        self.assertFalse(User.objects.filter(email__iexact=MANAGER_EMAIL).exists())

    def test_apply_creates_scheme_user_and_marked_up_clientele_plans(self):
        out = StringIO()
        call_command('setup_maloy_funeral_scheme', '--apply', stdout=out)
        output = out.getvalue()

        scheme = Scheme.objects.get(name=SCHEME_NAME)
        self.assertEqual(scheme.branch, self.tfsg)
        self.assertTrue(scheme.active)
        self.assertTrue(scheme.allow_direct_retail_pricing)
        self.assertEqual(scheme.owner_first_name, MANAGER_FIRST_NAME)
        self.assertEqual(scheme.owner_last_name, MANAGER_LAST_NAME)
        self.assertEqual(scheme.email, MANAGER_EMAIL)
        self.assertEqual(scheme.phone, MANAGER_PHONE)

        user = User.objects.get(username=MANAGER_EMAIL)
        self.assertEqual(user.email, MANAGER_EMAIL)
        self.assertEqual(user.first_name, MANAGER_FIRST_NAME)
        self.assertEqual(user.last_name, MANAGER_LAST_NAME)
        self.assertEqual(user.phone, MANAGER_PHONE)
        self.assertEqual(user.branch, self.tfsg)
        self.assertTrue(user.groups.filter(name='Scheme Manager').exists())
        self.assertTrue(user.assigned_schemes.filter(pk=scheme.pk).exists())
        profile = UserProfile.objects.get(user=user)
        self.assertEqual(profile.branch, self.legacy_tfsg)

        pw_match = re.search(r'Temporary Password:\s*(\S+)', output)
        self.assertIsNotNone(pw_match)
        temp_pw = pw_match.group(1)
        self.assertTrue(user.check_password(temp_pw))

        # Only the 3 active CLIENTELE masters were pulled
        plans = {p.template_code: p for p in Plan.objects.filter(scheme=scheme, is_master_template=False)}
        self.assertEqual(set(plans.keys()), {'CNTSM1864R10K', 'CNTSM1864R15K', 'CNTSM1864R20K'})

        self.assertEqual(plans['CNTSM1864R10K'].main_uw_premium, Decimal('15.00'))
        self.assertEqual(plans['CNTSM1864R10K'].binder_rate, Decimal('17.00'))
        self.assertEqual(plans['CNTSM1864R10K'].wholesale_rate, Decimal('40.00'))
        self.assertEqual(plans['CNTSM1864R10K'].premium, Decimal('60.00'))
        self.assertEqual(plans['CNTSM1864R10K'].main_premium, Decimal('60.00'))

        self.assertEqual(plans['CNTSM1864R15K'].wholesale_rate, Decimal('59.00'))
        self.assertEqual(plans['CNTSM1864R15K'].premium, Decimal('89.00'))
        self.assertEqual(plans['CNTSM1864R20K'].wholesale_rate, Decimal('80.00'))
        self.assertEqual(plans['CNTSM1864R20K'].premium, Decimal('120.00'))

        tiers = {t.user_type: t for t in PlanMemberTier.objects.filter(plan=plans['CNTSM1864R10K'])}
        self.assertEqual(tiers['child'].wholesale_rate, Decimal('0.00'))
        self.assertEqual(tiers['child'].premium, Decimal('0.00'))
        self.assertEqual(tiers['extended'].wholesale_rate, Decimal('40.00'))
        self.assertEqual(tiers['extended'].premium, Decimal('60.00'))

        # Simulate manager setting higher custom retail price and re-running idempotently
        p10 = plans['CNTSM1864R10K']
        p10.premium = Decimal('95.00')
        p10.main_premium = Decimal('95.00')
        p10.save(update_fields=['premium', 'main_premium'])

        ext_tier = tiers['extended']
        ext_tier.premium = Decimal('75.00')
        ext_tier.save(update_fields=['premium'])

        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_out = Path(tmpdir) / 'maloy_rates.xlsx'
            out2 = StringIO()
            call_command(
                'setup_maloy_funeral_scheme',
                '--apply',
                '--output-xlsx',
                str(xlsx_out),
                stdout=out2,
            )
            output2 = out2.getvalue()
            self.assertIn('<UNCHANGED - EXISTING USER>', output2)
            self.assertTrue(xlsx_out.exists())
            wb = load_workbook(xlsx_out)
            self.assertEqual(wb.sheetnames, ['Retail Rate Card', 'Full Plan Schedule'])
            all_text = ' '.join(
                str(cell.value or '')
                for ws in wb.worksheets
                for row in ws.iter_rows()
                for cell in row
            ).lower()
            for forbidden in ('underwriter', 'binder', 'wholesale', 'markup'):
                self.assertNotIn(forbidden, all_text)

        user.refresh_from_db()
        self.assertTrue(user.check_password(temp_pw))
        p10.refresh_from_db()
        self.assertEqual(p10.wholesale_rate, Decimal('40.00'))
        self.assertEqual(p10.premium, Decimal('95.00'))
        self.assertEqual(p10.main_premium, Decimal('95.00'))
        ext_tier.refresh_from_db()
        self.assertEqual(ext_tier.wholesale_rate, Decimal('40.00'))
        self.assertEqual(ext_tier.premium, Decimal('75.00'))
        self.assertEqual(Plan.objects.filter(scheme=scheme, is_master_template=False).count(), 3)

    def test_upgrades_existing_wholesale_only_retail_to_50pct_markup(self):
        # First simulate the previous run where retail equaled Maloy wholesale (+0% retail)
        call_command('setup_maloy_funeral_scheme', '--retail-markup-pct', '0', '--apply', stdout=StringIO())
        scheme = Scheme.objects.get(name=SCHEME_NAME)
        p10 = Plan.objects.get(scheme=scheme, template_code='CNTSM1864R10K')
        p15 = Plan.objects.get(scheme=scheme, template_code='CNTSM1864R15K')
        self.assertEqual(p10.premium, Decimal('40.00'))
        self.assertEqual(p15.premium, Decimal('59.00'))

        # Re-run with default +50% retail markup
        call_command('setup_maloy_funeral_scheme', '--apply', stdout=StringIO())
        p10.refresh_from_db()
        p15.refresh_from_db()
        self.assertEqual(p10.wholesale_rate, Decimal('40.00'))
        self.assertEqual(p10.premium, Decimal('60.00'))
        self.assertEqual(p10.main_premium, Decimal('60.00'))
        self.assertEqual(p15.wholesale_rate, Decimal('59.00'))
        self.assertEqual(p15.premium, Decimal('89.00'))
        ext_tier = PlanMemberTier.objects.get(plan=p10, user_type='extended')
        self.assertEqual(ext_tier.wholesale_rate, Decimal('40.00'))
        self.assertEqual(ext_tier.premium, Decimal('60.00'))
