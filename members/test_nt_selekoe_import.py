from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Beneficiary, Dependent, Member, Policy
from schemes.models import Plan, Scheme

CLIENTELE_MASTERS = [
    ('CNTFAM1864R15K', 'CNT FAMILY PLAN - (18 - 64) - R15 000', 15000, 18, 64, 1, 6, 0, '97.00'),
    ('CNTFAM1864R30K', 'CNT FAMILY PLAN - (18 - 64) - R30 000', 30000, 18, 64, 1, 6, 0, '183.00'),
    ('CNTM61864R15K', 'CNT MEMBER + 6 PLAN - (18 - 64) - R15 000', 15000, 18, 64, 1, 6, 6, '209.00'),
    ('CNTM61864R20K', 'CNT MEMBER + 6 PLAN - (18 - 64) - R20 000', 20000, 18, 64, 1, 6, 6, '274.00'),
    ('CNTM61864R30K', 'CNT MEMBER + 6 PLAN - (18 - 64) - R30 000', 30000, 18, 64, 1, 6, 6, '405.00'),
    ('CNTM91864R15K', 'CNT MEMBER + 9 PLAN - (18 - 64) - R15 000', 15000, 18, 64, 1, 6, 9, '260.00'),
    ('CNTM91864R20K', 'CNT MEMBER + 9 PLAN - (18 - 64) - R20 000', 20000, 18, 64, 1, 6, 9, '341.00'),
    ('CNTM96574R15K', 'CNT MEMBER + 9 PLAN - (65 - 74) - R15 000', 15000, 65, 74, 1, 6, 9, '305.00'),
    ('CNTMC1864R10K', 'CNT MEMBER + CHILDREN PLAN - (18 - 64) - R10 000', 10000, 18, 64, 0, 6, 0, '46.00'),
    ('CNTMC1864R15K', 'CNT MEMBER + CHILDREN PLAN - (18 - 64) - R15 000', 15000, 18, 64, 0, 6, 0, '62.00'),
    ('CNTMC1864R20K', 'CNT MEMBER + CHILDREN PLAN - (18 - 64) - R20 000', 20000, 18, 64, 0, 6, 0, '92.00'),
    ('CNTMC1864R30K', 'CNT MEMBER + CHILDREN PLAN - (18 - 64) - R30 000', 30000, 18, 64, 0, 6, 0, '136.00'),
    ('CNTMS1864R30K', 'CNT MEMBER + SPOUSE PLAN - (18 - 64) - R30 000', 30000, 18, 64, 1, 0, 0, '173.00'),
    ('CNTSM1864R15K', 'CNT SINGLE MEMBER - (18 - 64) - R15 000', 15000, 18, 64, 0, 0, 0, '49.00'),
    ('CNTSM1864R20K', 'CNT SINGLE MEMBER - (18 - 64) - R20 000', 20000, 18, 64, 0, 0, 0, '67.00'),
    ('CNTSM1864R30K', 'CNT SINGLE MEMBER - (18 - 64) - R30 000', 30000, 18, 64, 0, 0, 0, '99.00'),
    ('CNTSM6574R10K', 'CNT SINGLE MEMBER - (65 - 74) - R10 000', 10000, 65, 74, 0, 0, 0, '58.00'),
    ('CNTSM6574R15K', 'CNT SINGLE MEMBER - (65 - 74) - R15 000', 15000, 65, 74, 0, 0, 0, '80.00'),
    ('CNTSM6574R20K', 'CNT SINGLE MEMBER - (65 - 74) - R20 000', 20000, 65, 74, 0, 0, 0, '106.00'),
    ('CNTSM6574R30K', 'CNT SINGLE MEMBER - (65 - 74) - R30 000', 30000, 65, 74, 0, 0, 0, '151.00'),
    ('CNTSM7584R15K', 'CNT SINGLE MEMBER - (75 - 89) - R15 000', 15000, 75, 99, 0, 0, 0, '87.00'),
    ('CNTSM7584R20K', 'CNT SINGLE MEMBER - (75 - 89) - R20 000', 20000, 75, 99, 0, 0, 0, '115.00'),
    ('CNTSM7584R30K', 'CNT SINGLE MEMBER - (75 - 89) - R30 000', 30000, 75, 99, 0, 0, 0, '164.00'),
    # Extra unused master plan to verify ALL TFSG Clientele master plans are pulled
    ('CNTSM1864R10K', 'CNT SINGLE MEMBER - (18 - 64) - R10 000', 10000, 18, 64, 0, 0, 0, '33.00'),
]


class NTSelekoeImportTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='Capitec Bank', branch_code='470010')
        self.tfsg = Branch.objects.create(name='TFSG', bank=self.bank, code='TFSG')
        self.master_scheme = Scheme.objects.create(
            name='TFSG Master Templates',
            branch=self.tfsg,
            bank=self.bank,
            branch_code='470010',
            account_no='0000000000',
            active=True,
        )
        for code, name, cov, a_from, a_to, sp, ch, ext, ws in CLIENTELE_MASTERS:
            ws_dec = Decimal(ws)
            Plan.objects.create(
                name=name,
                template_code=code,
                underwriter='CLIENTELE',
                scheme=self.master_scheme,
                master_branch=self.tfsg,
                catalog_scope='branch',
                is_master_template=True,
                is_active=True,
                policy_type='cash',
                main_age_from=a_from,
                main_age_to=a_to,
                main_cover=Decimal(cov),
                main_uw_cover=Decimal(cov),
                main_uw_premium=ws_dec * Decimal('0.5'),
                binder_rate=ws_dec * Decimal('0.7'),
                wholesale_rate=ws_dec,
                premium=ws_dec,
                main_premium=ws_dec,
                spouses_allowed=sp,
                children_allowed=ch,
                extended_allowed=ext,
                waiting_period=6,
                lapse_period=2,
            )

    def test_dry_run_rolls_back_and_reports_exact_quote_totals(self):
        out = StringIO()
        call_command('import_nt_selekoe_policies', stdout=out)
        text = out.getvalue()
        self.assertIn('DRY-RUN', text)
        self.assertIn('Policies: created=110, updated=0, total=110', text)
        self.assertIn('total_available=24', text)
        self.assertIn('Insured lives: 249 (110 Main, 8 Spouses, 44 Children, 87 Extended)', text)
        self.assertIn('phones=101, addresses=102, beneficiaries=103', text)
        self.assertIn('Wholesale=R12,164.00', text)
        self.assertEqual(Policy.objects.count(), 0)
        self.assertFalse(Scheme.objects.filter(name='NT Selekoe Group').exists())

    def test_apply_imports_plans_policies_contacts_addresses_and_is_idempotent(self):
        out1 = StringIO()
        call_command('import_nt_selekoe_policies', '--apply', stdout=out1)

        scheme = Scheme.objects.get(name='NT Selekoe Group', branch=self.tfsg)
        self.assertEqual(Plan.objects.filter(scheme=scheme, is_master_template=False).count(), 24)
        self.assertEqual(Policy.objects.filter(scheme=scheme).count(), 110)
        self.assertEqual(Dependent.objects.filter(policy__scheme=scheme, relationship='Child').count(), 44)
        self.assertEqual(Dependent.objects.filter(policy__scheme=scheme, relationship='Extended Family').count(), 87)
        self.assertEqual(Dependent.objects.filter(policy__scheme=scheme, relationship='Spouse').count(), 0)
        self.assertEqual(Beneficiary.objects.filter(policy__scheme=scheme).count(), 103)

        spouses_count = Member.objects.filter(policies__scheme=scheme).exclude(spouse_first_name='').distinct().count()
        self.assertEqual(spouses_count, 8)

        total_ws = sum(
            (p.plan.effective_wholesale_rate for p in Policy.objects.select_related('plan').filter(scheme=scheme)),
            Decimal('0.00'),
        )
        self.assertEqual(total_ws, Decimal('12164.00'))

        # Verify phone normalization (no trailing .0), blank fields left empty, passport handling
        p1 = Policy.objects.select_related('member').get(scheme=scheme, policy_number='NTSG000001')
        self.assertEqual(p1.member.phone_number, '0748589658')
        self.assertEqual(p1.member.physical_address_line_1, '121 Ladybrand Manyatseng 9745')
        self.assertEqual(p1.member.physical_address_postal_code, '9745')

        p2 = Policy.objects.select_related('member').get(scheme=scheme, policy_number='NTSG000002')
        self.assertEqual(p2.member.phone_number, '0730921958')

        p3 = Policy.objects.select_related('member').get(scheme=scheme, policy_number='NTSG000003')
        self.assertEqual(p3.member.passport_number, 'RC955368')
        self.assertFalse(p3.member.id_number)

        p14 = Policy.objects.select_related('member').get(scheme=scheme, policy_number='NTSG000014')
        self.assertEqual(p14.member.phone_number, '')
        self.assertEqual(p14.member.physical_address_line_1, '')

        # Verify corrected future DOB on child of NTSG000092
        p92 = Policy.objects.get(scheme=scheme, policy_number='NTSG000092')
        child_keat = Dependent.objects.get(policy=p92, first_name='Keatlegile')
        self.assertEqual(child_keat.date_of_birth, date(2026, 7, 18))

        # Idempotent second run
        out2 = StringIO()
        call_command('import_nt_selekoe_policies', '--apply', stdout=out2)
        self.assertIn('Policies: created=0, updated=110, total=110', out2.getvalue())
        self.assertEqual(Dependent.objects.filter(policy__scheme=scheme).count(), 131)
        self.assertEqual(Beneficiary.objects.filter(policy__scheme=scheme).count(), 103)
