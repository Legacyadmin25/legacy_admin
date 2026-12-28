from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Dependent, Policy
from schemes.models import Scheme


class DelaVidaRma3ImportTests(TestCase):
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
            name='HOA-RMA Dela Vida Enterprise',
            branch=cls.branch,
            registration_no='REG-DV',
            fsp_number='0',
            email='delavida@example.com',
            phone='0110000002',
            debit_order_no='DO-DV',
            account_no='100003',
        )
        call_command(
            'import_rma3_catalog',
            branches='LGGS',
            apply=True,
            stdout=StringIO(),
        )

    def test_dry_run_rolls_back_and_reports_expected_counts(self):
        out = StringIO()
        call_command('import_dela_vida_rma3_policies', stdout=out)
        text = out.getvalue()
        self.assertEqual(Policy.objects.filter(scheme=self.scheme).count(), 0)
        self.assertEqual(Dependent.objects.filter(policy__scheme=self.scheme).count(), 0)
        self.assertIn('Policies: created=127, updated=0, total=127', text)
        self.assertIn(
            'Insured lives: 145 (127 Main, 2 Spouses, 2 Children, 14 Extended)',
            text,
        )
        self.assertIn('DRY-RUN COMPLETE', text)

    def test_apply_idempotency_and_user_rules(self):
        out1 = StringIO()
        call_command('import_dela_vida_rma3_policies', apply=True, stdout=out1)
        self.assertIn('Policies: created=127, updated=0, total=127', out1.getvalue())
        self.assertEqual(Policy.objects.filter(scheme=self.scheme, status='active').count(), 127)
        self.assertEqual(Dependent.objects.filter(policy__scheme=self.scheme).count(), 16)
        self.assertEqual(
            Dependent.objects.filter(policy__scheme=self.scheme, relationship='Child').count(),
            2,
        )
        self.assertEqual(
            Dependent.objects.filter(policy__scheme=self.scheme, relationship='Extended Family').count(),
            14,
        )
        self.assertFalse(
            Policy.objects.filter(scheme=self.scheme, policy_number='DVDEC012').exists()
        )

        # DVDEC009: Christina Esterhuizen R30k + Dina Smit (age 79, R15k, WS R389)
        p_009 = Policy.objects.select_related('member', 'plan').get(
            scheme=self.scheme, policy_number='DVDEC009'
        )
        self.assertEqual(p_009.plan.template_code, 'RMA3SM1864R30K')
        self.assertEqual(p_009.cover_amount, Decimal('30000.00'))
        self.assertEqual(p_009.start_date, date(2027, 1, 1))
        self.assertEqual(p_009.inception_date, date(2027, 1, 1))
        self.assertEqual(p_009.cover_date, date(2027, 1, 1))
        self.assertEqual(p_009.member.phone_number, '')
        dina = p_009.dependents.get()
        self.assertEqual(dina.relationship, 'Extended Family')
        self.assertEqual(dina.first_name, 'Dina')
        self.assertEqual(dina.last_name, 'Smit')
        self.assertEqual(dina.date_of_birth, date(1947, 6, 30))
        self.assertEqual(dina.cover_amount, Decimal('15000.00'))
        self.assertEqual(dina.premium_amount, Decimal('389.00'))
        self.assertEqual(p_009.premium_amount, Decimal('492.00'))  # 103 + 389

        # DV000109: Bosman Bosman on RMA3SM6574R20K as Main Member
        p_109 = Policy.objects.select_related('plan').get(
            scheme=self.scheme, policy_number='DV000109'
        )
        self.assertEqual(p_109.plan.template_code, 'RMA3SM6574R20K')
        self.assertEqual(p_109.cover_amount, Decimal('20000.00'))
        self.assertEqual(p_109.premium_amount, Decimal('189.00'))
        self.assertEqual(p_109.start_date, date(2026, 8, 1))
        self.assertEqual(p_109.cover_date, date(2027, 1, 1))

        # DVDEC016: Christo Keet + Spouse Mariska Kordom on RMA3MS1864R20K
        p_016 = Policy.objects.select_related('member', 'plan').get(
            scheme=self.scheme, policy_number='DVDEC016'
        )
        self.assertEqual(p_016.plan.template_code, 'RMA3MS1864R20K')
        self.assertEqual(p_016.member.spouse_first_name, 'Mariska')
        self.assertEqual(p_016.member.spouse_last_name, 'Kordom')
        self.assertEqual(p_016.dependents.count(), 0)
        self.assertEqual(p_016.premium_amount, Decimal('110.00'))
        self.assertEqual(p_016.member.phone_number, '0663494437')
        self.assertEqual(p_016.member.physical_address_city, 'Louisvaleweg')
        self.assertEqual(p_016.member.physical_address_line_2, 'Northern Cape')

        # DV000193: Family + Spouse + 2 Statutory Children + 2 Extendeds
        p_193 = Policy.objects.select_related('member', 'plan').get(
            scheme=self.scheme, policy_number='DV000193'
        )
        self.assertEqual(p_193.plan.template_code, 'RMA3FAM6574R30K')
        self.assertEqual(p_193.member.spouse_first_name, 'Anna')
        self.assertEqual(p_193.member.spouse_last_name, 'Magrietha')
        self.assertEqual(p_193.start_date, date(2026, 9, 1))
        self.assertEqual(p_193.cover_date, date(2027, 1, 1))
        children = {d.first_name: d for d in p_193.dependents.filter(relationship='Child')}
        self.assertEqual(children['Shelby'].cover_amount, Decimal('15000.00'))
        self.assertEqual(children['Shelby'].premium_amount, Decimal('0.00'))
        self.assertEqual(children['Enzo'].cover_amount, Decimal('7500.00'))
        self.assertEqual(children['Enzo'].premium_amount, Decimal('0.00'))
        exts = {d.first_name: d for d in p_193.dependents.filter(relationship='Extended Family')}
        self.assertEqual(exts['Elrico'].cover_amount, Decimal('30000.00'))
        self.assertEqual(exts['Elrico'].premium_amount, Decimal('125.00'))
        self.assertEqual(exts['Sushmita'].cover_amount, Decimal('30000.00'))
        self.assertEqual(exts['Sushmita'].premium_amount, Decimal('125.00'))
        self.assertEqual(p_193.premium_amount, Decimal('931.00'))  # 681 + 125 + 125

        # DVDEC022: Main R40k, Extended Abraham Titus capped at R30k (WS R778)
        p_022 = Policy.objects.select_related('plan').get(
            scheme=self.scheme, policy_number='DVDEC022'
        )
        self.assertEqual(p_022.plan.template_code, 'RMA3SM1864R40K')
        abraham = p_022.dependents.get()
        self.assertEqual(abraham.cover_amount, Decimal('30000.00'))
        self.assertEqual(abraham.premium_amount, Decimal('778.00'))
        self.assertEqual(p_022.premium_amount, Decimal('916.00'))  # 138 + 778

        # DVDEC032: Main R20k + 6 Extendeds = 69 + 227 + 518 + 227 + 83 + 518 + 227 = 1869
        p_032 = Policy.objects.select_related('plan').get(
            scheme=self.scheme, policy_number='DVDEC032'
        )
        self.assertEqual(p_032.plan.template_code, 'RMA3SM1864R20K')
        self.assertEqual(p_032.dependents.filter(relationship='Extended Family').count(), 6)
        self.assertEqual(p_032.premium_amount, Decimal('1869.00'))

        # DOB hygiene checks
        expected_dobs = {
            'DV000073': date(1972, 12, 15),
            'DV000087': date(1983, 11, 15),
            'DV000061': date(1975, 10, 5),
            'DV000066': date(1988, 4, 9),
            'DV000011': date(1978, 8, 16),
            'DV000132': date(2002, 8, 2),
        }
        for pol_no, exp_dob in expected_dobs.items():
            pol = Policy.objects.select_related('member').get(
                scheme=self.scheme, policy_number=pol_no
            )
            self.assertEqual(pol.member.date_of_birth, exp_dob, f'DOB mismatch on {pol_no}')

        # DVDEC018: corrected ID number for Joseph Beukes
        p_018 = Policy.objects.select_related('member').get(
            scheme=self.scheme, policy_number='DVDEC018'
        )
        self.assertEqual(p_018.member.id_number, '8102046345084')

        # Idempotent re-run
        out2 = StringIO()
        call_command('import_dela_vida_rma3_policies', apply=True, stdout=out2)
        self.assertIn('Policies: created=0, updated=127, total=127', out2.getvalue())
        self.assertIn('Dependents: created=0, updated=16', out2.getvalue())
        self.assertEqual(Policy.objects.filter(scheme=self.scheme).count(), 127)
        self.assertEqual(Dependent.objects.filter(policy__scheme=self.scheme).count(), 16)
