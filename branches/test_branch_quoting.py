from datetime import timedelta
from decimal import Decimal
import io
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from branches.models import Bank, Branch, BranchBookQuote, BranchBookQuoteRow
from branches.services_quoting import mask_sa_id, parse_quote_input, purge_expired_quotes, run_book_quote
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier

User = get_user_model()


class BranchBookQuotingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB Quote Test', branch_code='250655')
        cls.tfsg = Branch.objects.create(
            name='TFSG', bank=cls.bank, code='TFSG', phone='0110000000', physical_address='1 Main St',
        )
        cls.other_branch = Branch.objects.create(
            name='LGGS', bank=cls.bank, code='LGGS', phone='0110000009', physical_address='2 Main St',
        )
        cls.master_scheme = Scheme.objects.create(
            branch=cls.tfsg,
            name='TFSG - Master Templates',
            registration_no='MASTER-Q',
            fsp_number='0',
            email='mq@tfsg.test',
            phone='0110000001',
            debit_order_no='DO-MQ',
            account_no='100001',
        )

        # CLIENTELE 6-month masters: Single Member & Family & M+6 (bundled)
        cls.cnt_sm_15 = Plan.objects.create(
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
            main_uw_premium=Decimal('22.00'),
            binder_rate=Decimal('24.00'),
            wholesale_rate=Decimal('49.00'),
            premium=Decimal('49.00'),
            main_premium=Decimal('49.00'),
            main_age_from=18,
            main_age_to=64,
            waiting_period=6,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=0,
        )
        cls.cnt_m6_15 = Plan.objects.create(
            scheme=cls.master_scheme,
            master_branch=cls.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            template_code='CNTM61864R15K',
            name='CNT MEMBER + 6 PLAN - (18 - 64) - R15 000',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('121.00'),
            binder_rate=Decimal('133.00'),
            wholesale_rate=Decimal('209.00'),
            premium=Decimal('209.00'),
            main_premium=Decimal('209.00'),
            main_age_from=18,
            main_age_to=64,
            waiting_period=6,
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=6,
        )

        # RMA3 3-month masters: Single Member & Family (with paid extended add-on tier)
        cls.rma_sm_15 = Plan.objects.create(
            scheme=cls.master_scheme,
            master_branch=cls.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='RAND MUTUAL ASSURANCE',
            template_code='RMA3SM1864R15K',
            name='RMA3 SINGLE MEMBER - (18 - 64) - R15 000',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('39.75'),
            binder_rate=Decimal('44.00'),
            wholesale_rate=Decimal('52.00'),
            premium=Decimal('52.00'),
            main_premium=Decimal('52.00'),
            main_age_from=18,
            main_age_to=64,
            waiting_period=3,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=20,
        )
        cls.rma_fam_15 = Plan.objects.create(
            scheme=cls.master_scheme,
            master_branch=cls.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='RAND MUTUAL ASSURANCE',
            template_code='RMA3FAM1864R15K',
            name='RMA3 FAMILY PLAN - (18 - 64) - R15 000',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('75.00'),
            binder_rate=Decimal('83.00'),
            wholesale_rate=Decimal('98.00'),
            premium=Decimal('98.00'),
            main_premium=Decimal('98.00'),
            main_age_from=18,
            main_age_to=64,
            waiting_period=3,
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=20,
        )
        PlanMemberTier.objects.create(
            plan=cls.rma_fam_15,
            user_type='Extended',
            age_from=18,
            age_to=64,
            cover=Decimal('15000.00'),
            premium=Decimal('63.00'),
            underwriter_cover=Decimal('15000.00'),
            underwriter_premium=Decimal('48.09'),
            binder_rate=Decimal('53.00'),
            wholesale_rate=Decimal('63.00'),
        )

        bo_group, _ = Group.objects.get_or_create(name='Branch Owner')
        sm_group, _ = Group.objects.get_or_create(name='Scheme Manager')

        cls.bo_tfsg = User.objects.create_user(
            username='bo_tfsg', email='bo_tfsg@test.com', password='pw', branch=cls.tfsg,
        )
        cls.bo_tfsg.groups.add(bo_group)

        cls.bo_lggs = User.objects.create_user(
            username='bo_lggs', email='bo_lggs@test.com', password='pw', branch=cls.other_branch,
        )
        cls.bo_lggs.groups.add(bo_group)

        cls.scheme_mgr = User.objects.create_user(
            username='sm_user', email='sm@test.com', password='pw', branch=cls.tfsg,
        )
        cls.scheme_mgr.groups.add(sm_group)

    def _sample_tsv(self) -> str:
        return '\n'.join([
            'Policy Number\tMember Type\tFull Name\tID Number or DOB\tCover Amount',
            'POL-1\tMain Member\tJohn Mokoena\t8005145000081\t15000',
            'POL-2\tMain Member\tMary Dlamini\t8502100000082\t15000',
            'POL-2\tSpouse\tPeter Dlamini\t8303155000083\t15000',
            'POL-2\tChild\tAdult Child\t2002-01-01\t15000',  # age 24 -> reclassified as Extended
        ])

    def test_permissions_and_branch_isolation(self):
        self.client.force_login(self.scheme_mgr)
        self.assertEqual(self.client.get(reverse('branches:quote_list')).status_code, 403)

        self.client.force_login(self.bo_tfsg)
        resp = self.client.post(
            reverse('branches:quote_create'),
            {
                'branch_id': str(self.tfsg.pk),
                'prospect_name': 'TFSG Prospect',
                'underwriter_mode': 'auto_cheapest',
                'waiting_period_preference': 'any',
                'markup_pct': '0',
                'raw_text': self._sample_tsv(),
            },
        )
        self.assertEqual(resp.status_code, 302)
        quote = BranchBookQuote.objects.get(prospect_name='TFSG Prospect')

        # Other branch owner cannot access TFSG quote
        self.client.force_login(self.bo_lggs)
        self.assertEqual(
            self.client.get(reverse('branches:quote_detail', args=[quote.pk])).status_code,
            404,
        )

    def test_template_download(self):
        self.client.force_login(self.bo_tfsg)
        resp = self.client.get(reverse('branches:quote_template'))
        self.assertEqual(resp.status_code, 200)
        wb = load_workbook(io.BytesIO(resp.content))
        self.assertEqual(wb.sheetnames, ['Quote Data', 'Instructions'])
        ws = wb['Quote Data']
        headers = [ws.cell(row=1, column=c).value for c in range(1, 8)]
        self.assertEqual(
            headers,
            ['Policy Number', 'Member Type', 'Name', 'Surname', 'ID Number', 'Date of Birth', 'Cover Amount'],
        )
        # Round-trip the downloaded template directly through parse_quote_input
        upload = SimpleUploadedFile(
            'template.xlsx',
            resp.content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        parsed = parse_quote_input(uploaded_file=upload)
        self.assertEqual(len(parsed), 3)
        by_ref = {p['policy_ref']: p for p in parsed}
        self.assertEqual(by_ref['POL-001']['main_member_name'], 'John Mokoena')
        self.assertEqual(by_ref['POL-001']['main_id_masked'], mask_sa_id('8005145000081'))
        self.assertEqual(str(by_ref['POL-001']['main_dob']), '1980-05-14')
        self.assertEqual(by_ref['POL-001']['requested_cover'], Decimal('15000.00'))
        self.assertEqual(by_ref['POL-001']['spouse_count'], 1)
        self.assertEqual(by_ref['POL-001']['children_count'], 1)
        self.assertEqual(len(by_ref['POL-001']['extended_members']), 1)
        self.assertEqual(by_ref['POL-002']['main_member_name'], 'David Ndlovu')
        self.assertEqual(by_ref['POL-002']['main_id_masked'], mask_sa_id('6002195000085'))
        self.assertEqual(str(by_ref['POL-002']['main_dob']), '1960-02-19')
        self.assertEqual(by_ref['POL-002']['requested_cover'], Decimal('20000.00'))
        self.assertEqual(by_ref['POL-003']['main_member_name'], 'Sarah Dlamini')
        self.assertEqual(by_ref['POL-003']['main_id_masked'], mask_sa_id('9107040000086'))
        self.assertEqual(str(by_ref['POL-003']['main_dob']), '1991-07-04')
        self.assertEqual(by_ref['POL-003']['requested_cover'], Decimal('10000.00'))

    def test_seven_column_separate_name_surname_id_and_dob_parsing(self):
        tsv_with_header = '\n'.join([
            'Policy Number\tMember Type\tName\tSurname\tID Number\tDate of Birth\tCover Amount',
            'P-BOTH\tMain Member\tThabo\tNkosi\t8005145000081\t1980-05-14\t15000',
            'P-IDONLY\tMain Member\tLindiwe\tZulu\t8502100000082\t\t20000',
            'P-DOBONLY\tMain Member\tKagiso\tMotaung\t\t1992-11-23\t10000',
        ])
        parsed_hdr = {p['policy_ref']: p for p in parse_quote_input(raw_text=tsv_with_header)}
        self.assertEqual(parsed_hdr['P-BOTH']['main_member_name'], 'Thabo Nkosi')
        self.assertEqual(parsed_hdr['P-BOTH']['main_id_masked'], mask_sa_id('8005145000081'))
        self.assertEqual(str(parsed_hdr['P-BOTH']['main_dob']), '1980-05-14')
        self.assertEqual(parsed_hdr['P-BOTH']['requested_cover'], Decimal('15000.00'))

        self.assertEqual(parsed_hdr['P-IDONLY']['main_member_name'], 'Lindiwe Zulu')
        self.assertEqual(parsed_hdr['P-IDONLY']['main_id_masked'], mask_sa_id('8502100000082'))
        self.assertEqual(str(parsed_hdr['P-IDONLY']['main_dob']), '1985-02-10')
        self.assertIsNotNone(parsed_hdr['P-IDONLY']['main_age'])
        self.assertEqual(parsed_hdr['P-IDONLY']['requested_cover'], Decimal('20000.00'))

        self.assertEqual(parsed_hdr['P-DOBONLY']['main_member_name'], 'Kagiso Motaung')
        self.assertEqual(parsed_hdr['P-DOBONLY']['main_id_masked'], '')
        self.assertEqual(str(parsed_hdr['P-DOBONLY']['main_dob']), '1992-11-23')
        self.assertIsNotNone(parsed_hdr['P-DOBONLY']['main_age'])
        self.assertEqual(parsed_hdr['P-DOBONLY']['requested_cover'], Decimal('10000.00'))

        # Headerless 7-column paste works identically
        tsv_no_header = '\n'.join(tsv_with_header.splitlines()[1:])
        parsed_no_hdr = {p['policy_ref']: p for p in parse_quote_input(raw_text=tsv_no_header)}
        self.assertEqual(parsed_no_hdr['P-BOTH']['main_member_name'], 'Thabo Nkosi')
        self.assertEqual(parsed_no_hdr['P-BOTH']['main_id_masked'], mask_sa_id('8005145000081'))
        self.assertEqual(str(parsed_no_hdr['P-BOTH']['main_dob']), '1980-05-14')
        self.assertEqual(parsed_no_hdr['P-IDONLY']['main_member_name'], 'Lindiwe Zulu')
        self.assertEqual(str(parsed_no_hdr['P-IDONLY']['main_dob']), '1985-02-10')
        self.assertEqual(parsed_no_hdr['P-DOBONLY']['main_member_name'], 'Kagiso Motaung')
        self.assertEqual(str(parsed_no_hdr['P-DOBONLY']['main_dob']), '1992-11-23')

    def test_blank_member_type_auto_classifies_children_and_explicit_main_wins(self):
        # Local plans so existing test assertions in setUpTestData stay untouched
        Plan.objects.create(
            scheme=self.master_scheme,
            master_branch=self.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            template_code='CNTMCH1864R15K',
            name='CNT MEMBER + CHILDREN - (18 - 64) - R15 000',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('28.00'),
            binder_rate=Decimal('31.00'),
            wholesale_rate=Decimal('62.00'),
            premium=Decimal('62.00'),
            main_premium=Decimal('62.00'),
            main_age_from=18,
            main_age_to=64,
            waiting_period=6,
            spouses_allowed=0,
            children_allowed=6,
            extended_allowed=0,
        )
        Plan.objects.create(
            scheme=self.master_scheme,
            master_branch=self.tfsg,
            is_master_template=True,
            is_active=True,
            catalog_scope='branch',
            underwriter='CLIENTELE',
            template_code='CNTFAM1864R15K',
            name='CNT FAMILY PLAN - (18 - 64) - R15 000',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('46.00'),
            binder_rate=Decimal('51.00'),
            wholesale_rate=Decimal('97.00'),
            premium=Decimal('97.00'),
            main_premium=Decimal('97.00'),
            main_age_from=18,
            main_age_to=64,
            waiting_period=6,
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=0,
        )

        tsv = '\n'.join([
            'Policy Number\tMember Type\tName\tSurname\tID Number\tDate of Birth\tCover Amount',
            # Case 1: Main + Spouse + 3 blank-type kids (ages ~18, 10, 20) -> CNT FAMILY PLAN (R97)
            'FAM-1\tA Main member\tMemme\tMoremi\t8108200543083\t1981-08-20\t15000',
            'FAM-1\t\tKidOne\tMoremi\t0803285285083\t2008-03-28\t15000',
            'FAM-1\t\tKidTwo\tMoremi\t1601173772085\t2016-01-17\t7500',
            'FAM-1\t\tKidThree\tMoremi\t0605105619080\t2006-05-10\t15000',
            'FAM-1\tSpouse\tPapi\tMoremi\t7706165550083\t1977-06-16\t15000',
            # Case 2: Main + 2 blank-type kids (ages ~6, 14) -> CNT MEMBER + CHILDREN (R62)
            'SP-1\tA Main member\tMatshidiso\tMokoatsi\t9302200624089\t1993-02-20\t15000',
            'SP-1\t\tChildA\tMokoatsi\t\t2020-05-10\t7500',
            'SP-1\t\tChildB\tMokoatsi\t\t2012-10-15\t7500',
            # Case 3: Blank older row (age 70) ABOVE explicit A Main member (age 41) + Spouse + 2 kids
            'ORD-1\t\tElder\tJacobs\t5608200151087\t8/20/1956\t15000',
            'ORD-1\tA Main member\tMotladile\tKurrama\t8504111208081\t4/11/1985\t15000',
            'ORD-1\tSpouse\tCharl\tKurrama\t8010165202087\t10/16/1980\t15000',
            'ORD-1\t\tTeen\tKurrama\t0807176225082\t7/17/2008\t15000',
            'ORD-1\t\tJunior\tKurrama\t1503035552084\t3/3/2015\t15000',
            # Case 4: Future DOB typo (2027/07/18) with valid SA ID 2607185770088 -> corrected to 2026-07-18 (Child)
            'FUT-1\tA Main member\tLebogang\tNomvolo\t9210215613080\t1992/10/21\t15000',
            'FUT-1\t\tKeatlegile\tMosiamole\t2607185770088\t2027/07/18\t15000',
            # Case 5: Exact age-21 cutoff regardless of Member Type (<21 Child, 21+ Extended)
            'AGE-1\tA Main member\tThuli\tDube\t8001010000081\t1980-01-01\t15000',
            'AGE-1\tExtended Family\tTwentyYearOld\tDube\t0605105619080\t2006-05-10\t15000',
            'AGE-1\tChild\tTwentyOneChild\tDube\t\t2005-09-05\t15000',
            'AGE-1\t\tTwentyOneBlank\tDube\t\t2005-01-01\t15000',
        ])

        parsed = parse_quote_input(raw_text=tsv)
        by_ref = {p['policy_ref']: p for p in parsed}

        # Case 1 assertions
        self.assertEqual(by_ref['FAM-1']['spouse_count'], 1)
        self.assertEqual(by_ref['FAM-1']['children_count'], 3)
        self.assertEqual(len(by_ref['FAM-1']['extended_members']), 0)

        # Case 2 assertions
        self.assertEqual(by_ref['SP-1']['spouse_count'], 0)
        self.assertEqual(by_ref['SP-1']['children_count'], 2)
        self.assertEqual(len(by_ref['SP-1']['extended_members']), 0)

        # Case 3 assertions: explicit A Main member (age 41) wins over row 0 (age 70)
        self.assertEqual(by_ref['ORD-1']['main_member_name'], 'Motladile Kurrama')
        self.assertEqual(str(by_ref['ORD-1']['main_dob']), '1985-04-11')
        self.assertEqual(by_ref['ORD-1']['spouse_count'], 1)
        self.assertEqual(by_ref['ORD-1']['children_count'], 2)
        self.assertEqual(len(by_ref['ORD-1']['extended_members']), 1)

        # Case 4 assertions: future DOB typo corrected from SA ID -> age 0 -> Child
        self.assertEqual(by_ref['FUT-1']['children_count'], 1)
        self.assertEqual(len(by_ref['FUT-1']['extended_members']), 0)
        self.assertTrue(any('Future Date of Birth corrected' in n for n in by_ref['FUT-1']['parse_notes']))

        # Case 5 assertions: strict <21 cutoff regardless of Member Type label
        self.assertEqual(by_ref['AGE-1']['children_count'], 1)
        self.assertEqual(len(by_ref['AGE-1']['extended_members']), 2)
        self.assertTrue(any('classified as Child' in n for n in by_ref['AGE-1']['parse_notes']))
        self.assertTrue(any('21+' in n and 'Extended Family' in n for n in by_ref['AGE-1']['parse_notes']))

        # Quote against CLIENTELE 6m and verify FAM-1 -> CNTFAM (R97) and SP-1 -> CNTMCH (R62)
        quote = BranchBookQuote.objects.create(
            branch=self.tfsg,
            created_by=self.bo_tfsg,
            prospect_name='Blank Role Kids Test',
            underwriter_mode='specific',
            selected_underwriter='CLIENTELE',
            waiting_period_preference='6',
            markup_pct=Decimal('0'),
        )
        run_book_quote(quote, parsed_policies=parsed)

        r_fam = quote.rows.get(policy_ref='FAM-1')
        r_sp = quote.rows.get(policy_ref='SP-1')
        r_ord = quote.rows.get(policy_ref='ORD-1')
        r_fut = quote.rows.get(policy_ref='FUT-1')

        self.assertEqual(r_fam.matched_plan_code, 'CNTFAM1864R15K')
        self.assertEqual(r_fam.total_wholesale_rate, Decimal('97.00'))
        self.assertEqual(r_fam.children_count, 3)
        self.assertEqual(r_fam.extended_count, 0)

        self.assertEqual(r_sp.matched_plan_code, 'CNTMCH1864R15K')
        self.assertEqual(r_sp.total_wholesale_rate, Decimal('62.00'))
        self.assertEqual(r_sp.children_count, 2)
        self.assertEqual(r_sp.extended_count, 0)

        self.assertEqual(r_ord.matched_plan_code, 'CNTM61864R15K')
        self.assertEqual(r_ord.children_count, 2)
        self.assertEqual(r_ord.extended_count, 1)

        self.assertEqual(r_fut.matched_plan_code, 'CNTMCH1864R15K')
        self.assertEqual(r_fut.children_count, 1)
        self.assertEqual(r_fut.extended_count, 0)

    def test_auto_cheapest_waiting_period_markup_and_id_masking(self):
        self.client.force_login(self.bo_tfsg)
        resp = self.client.post(
            reverse('branches:quote_create'),
            {
                'branch_id': str(self.tfsg.pk),
                'prospect_name': 'Auto Compare Book',
                'underwriter_mode': 'auto_cheapest',
                'waiting_period_preference': 'any',
                'markup_pct': '0',
                'raw_text': self._sample_tsv(),
            },
        )
        self.assertEqual(resp.status_code, 302)
        quote = BranchBookQuote.objects.get(prospect_name='Auto Compare Book')

        r1 = quote.rows.get(policy_ref='POL-1')
        r2 = quote.rows.get(policy_ref='POL-2')

        # Raw 13-digit SA ID never persisted
        self.assertEqual(r1.main_id_masked, mask_sa_id('8005145000081'))
        self.assertNotIn('8005145000081', r1.main_id_masked)

        # POL-1 cheapest: CLIENTELE 6m R49 vs RMA3 3m R52 -> CLIENTELE
        self.assertEqual(r1.matched_underwriter, 'CLIENTELE')
        self.assertEqual(r1.total_wholesale_rate, Decimal('49.00'))

        # POL-2 cheapest: RMA3 FAM R98 + ext R63 = R161 vs CLIENTELE M+6 bundled R209 -> RMA3
        self.assertEqual(r2.matched_underwriter, 'RAND MUTUAL ASSURANCE')
        self.assertEqual(r2.extended_count, 1)
        self.assertEqual(r2.extended_wholesale_total, Decimal('63.00'))
        self.assertEqual(r2.total_wholesale_rate, Decimal('161.00'))
        self.assertIn('reclassified as Extended Family', r2.notes)

        self.assertEqual(quote.total_monthly_wholesale, Decimal('210.00'))

        # Recalculate with 6-month waiting period only + 20% extra markup
        self.client.post(
            reverse('branches:quote_recalculate', args=[quote.pk]),
            {
                'underwriter_mode': 'auto_cheapest',
                'waiting_period_preference': '6',
                'markup_pct': '20',
            },
        )
        quote.refresh_from_db()
        # CLIENTELE 6m: POL-1 49*1.2=59, POL-2 209*1.2=251 -> total 310
        self.assertEqual(quote.total_monthly_wholesale, Decimal('310.00'))
        # Binder untouched: 24 + 133 = 157
        self.assertEqual(quote.total_monthly_binder, Decimal('157.00'))

    def test_upload_xlsx_and_exports_hide_internal_costs(self):
        wb_in = Workbook()
        ws = wb_in.active
        ws.append(['Policy Number', 'Member Type', 'Full Name', 'ID Number or DOB', 'Cover Amount'])
        ws.append(['UP-1', 'Main Member', 'Alice Test', '1990-01-01', 15000])
        buf = io.BytesIO()
        wb_in.save(buf)
        buf.seek(0)
        upload = SimpleUploadedFile(
            'prospect.xlsx',
            buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

        self.client.force_login(self.bo_tfsg)
        resp = self.client.post(
            reverse('branches:quote_create'),
            {
                'branch_id': str(self.tfsg.pk),
                'prospect_name': 'Upload Book',
                'underwriter_mode': 'auto_cheapest',
                'waiting_period_preference': '3',
                'markup_pct': '0',
                'upload_file': upload,
            },
        )
        self.assertEqual(resp.status_code, 302)
        quote = BranchBookQuote.objects.get(prospect_name='Upload Book')
        self.assertEqual(quote.quoted_policies, 1)
        self.assertEqual(quote.total_monthly_wholesale, Decimal('52.00'))

        # Proposal export must hide binder / margin / net risk
        resp_prop = self.client.get(reverse('branches:quote_export_excel', args=[quote.pk]) + '?mode=proposal')
        wb_prop = load_workbook(io.BytesIO(resp_prop.content))
        prop_text = ' '.join(str(c.value or '') for w in wb_prop.worksheets for row in w.iter_rows() for c in row).lower()
        for forbidden in ('branch buy', 'branch margin', 'binder', 'net risk'):
            self.assertNotIn(forbidden, prop_text)

        # Internal export includes branch buy & margin, still no net risk
        resp_int = self.client.get(reverse('branches:quote_export_excel', args=[quote.pk]) + '?mode=internal')
        wb_int = load_workbook(io.BytesIO(resp_int.content))
        int_text = ' '.join(str(c.value or '') for w in wb_int.worksheets for row in w.iter_rows() for c in row).lower()
        self.assertIn('branch buy', int_text)
        self.assertIn('branch margin', int_text)
        self.assertNotIn('net risk', int_text)

    def test_three_month_retention_and_taken_up_protection(self):
        old_dt = timezone.now() - timedelta(days=5)
        expired_q = BranchBookQuote.objects.create(
            branch=self.tfsg,
            created_by=self.bo_tfsg,
            prospect_name='Expired Quote',
            status='quoted',
            expires_at=old_dt,
        )
        BranchBookQuoteRow.objects.create(quote=expired_q, policy_ref='EXP-1', status='quoted')

        taken_q = BranchBookQuote.objects.create(
            branch=self.tfsg,
            created_by=self.bo_tfsg,
            prospect_name='Taken Up Quote',
            status='taken_up',
            taken_up_at=old_dt,
            expires_at=old_dt,
        )

        # Dry-run command leaves expired quote untouched
        out_dry = StringIO()
        call_command('purge_expired_branch_quotes', '--dry-run', stdout=out_dry)
        self.assertTrue(BranchBookQuote.objects.filter(pk=expired_q.pk).exists())
        self.assertIn('DRY-RUN', out_dry.getvalue())

        # Real purge deletes expired quote, preserves taken_up quote
        out_run = StringIO()
        call_command('purge_expired_branch_quotes', stdout=out_run)
        self.assertFalse(BranchBookQuote.objects.filter(pk=expired_q.pk).exists())
        self.assertTrue(BranchBookQuote.objects.filter(pk=taken_q.pk).exists())

        # Also verify quote_list auto-purges expired quotes
        expired_q2 = BranchBookQuote.objects.create(
            branch=self.tfsg,
            created_by=self.bo_tfsg,
            prospect_name='Expired Quote 2',
            status='quoted',
            expires_at=old_dt,
        )
        self.client.force_login(self.bo_tfsg)
        self.client.get(reverse('branches:quote_list'))
        self.assertFalse(BranchBookQuote.objects.filter(pk=expired_q2.pk).exists())
        self.assertTrue(BranchBookQuote.objects.filter(pk=taken_q.pk).exists())
