import io
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import Group
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from audit.models import AuditLog
from import_data.models import PolicyAmendmentImport, PolicyAmendmentRowLog
from members.models import Member, Policy
from payments.models import Payment
from schemes.models import Plan, Scheme
from branches.models import Bank, Branch
from settings_app.models import Agent
from django.core.files.uploadedfile import SimpleUploadedFile


class PaymentAllocationReportTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='reporter',
            password='pass1234',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(self.user)

        self.bank = Bank.objects.create(name='Bank', branch_code='123456')
        self.branch = Branch.objects.create(name='Main Branch', bank=self.bank, code='MB01')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Test Scheme',
            prefix='TS',
            registration_no='REG1',
            fsp_number='FSP1',
            email='scheme@example.com',
            phone='0123456789',
            debit_order_no='DEB1',
            account_no='12345',
        )
        self.plan = Plan.objects.create(
            name='Gold Plan',
            scheme=self.scheme,
            premium='150.00',
            policy_type='cash',
            main_cover='10000.00',
            main_uw_cover='9000.00',
            main_uw_premium='80.00',
            admin_fee='20.00',
            scheme_fee='10.00',
            office_fee='5.00',
            manager_fee='3.00',
            agent_commission='12.00',
        )
        self.member = Member.objects.create(
            first_name='Jane',
            last_name='Doe',
            gender='Female',
            date_of_birth=date(1990, 1, 1),
            phone_number='0820000000',
        )
        self.agent = Agent.objects.create(
            full_name='Agent Smith',
            surname='Smith',
            contact_number='0821111111',
            email='agent@example.com',
            address1='1 Main',
            address2='Town',
            address3='Province',
            code='AG01',
            scheme=self.scheme,
            commission_rand_value='15.00',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            membership_number='M123',
            start_date=date(2026, 4, 1),
            cover_date=date(2026, 5, 1),
            inception_date=date(2026, 4, 1),
            payment_method='EASYPAY',
            underwritten_by=self.agent,
            cover_amount='10000.00',
            premium_amount='150.00',
        )

    def test_payment_capture_creates_default_allocation(self):
        payment = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount='150.00',
            date=date(2026, 4, 15),
            payment_method='EASYPAY',
            status='COMPLETED',
            created_by=self.user,
        )

        allocation = payment.create_default_allocation(date(2026, 5, 9), created_by=self.user)

        self.assertIsNotNone(allocation)
        self.assertEqual(allocation.coverage_month, date(2026, 5, 1))
        self.assertEqual(allocation.agent_name, 'Agent Smith')
        self.assertEqual(allocation.agent_code, 'AG01')
        self.assertEqual(allocation.retail_premium, Decimal('150.00'))
        self.assertEqual(allocation.agent_commission, Decimal('15.00'))

    def test_payment_allocation_report_uses_allocated_payments(self):
        payment = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount='150.00',
            date=date(2026, 4, 15),
            payment_method='EASYPAY',
            status='COMPLETED',
            created_by=self.user,
        )
        payment.create_default_allocation(date(2026, 5, 1), created_by=self.user)

        response = self.client.get(reverse('reports:payment_allocation_report'), {
            'scheme': self.scheme.id,
            'cover_month': '2026-05',
            'version': 'scheme',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Jane Doe')
        self.assertContains(response, 'Agent Smith')
        self.assertContains(response, '2026-05')

    def test_payment_allocation_report_admin_and_scheme_versions_show_different_columns(self):
        payment = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount='150.00',
            date=date(2026, 4, 15),
            payment_method='EASYPAY',
            status='COMPLETED',
            created_by=self.user,
        )
        payment.create_default_allocation(date(2026, 5, 1), created_by=self.user)

        admin_response = self.client.get(reverse('reports:payment_allocation_report'), {
            'scheme': self.scheme.id,
            'cover_month': '2026-05',
            'version': 'admin',
        })
        scheme_response = self.client.get(reverse('reports:payment_allocation_report'), {
            'scheme': self.scheme.id,
            'cover_month': '2026-05',
            'version': 'scheme',
        })

        self.assertContains(admin_response, 'UW Premium')
        self.assertContains(admin_response, 'Admin Fee')
        self.assertNotContains(admin_response, 'Wholesale Amount')
        self.assertContains(scheme_response, 'Wholesale Amount')
        self.assertNotContains(scheme_response, 'UW Premium')

    def test_payment_allocation_report_exports_excel(self):
        payment = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount='150.00',
            date=date(2026, 4, 15),
            payment_method='EASYPAY',
            status='COMPLETED',
            created_by=self.user,
        )
        payment.create_default_allocation(date(2026, 5, 1), created_by=self.user)

        response = self.client.get(reverse('reports:payment_allocation_report'), {
            'scheme': self.scheme.id,
            'cover_month': '2026-05',
            'version': 'admin',
            'export': 'excel',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        workbook = load_workbook(io.BytesIO(response.content))
        worksheet = workbook.active
        self.assertEqual(worksheet['A1'].value, 'Payment Allocation Report May 2026 (Admin)')
        self.assertEqual(worksheet['A4'].value, '2026-04-15')

    def test_all_members_report_exports_excel(self):
        from members.models import Dependent

        Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Jimmy',
            last_name='Doe',
            gender='Male',
            date_of_birth=date(2015, 6, 15),
        )

        response = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'export': 'excel',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        workbook = load_workbook(io.BytesIO(response.content))
        worksheet = workbook.active

        merged_ranges = {str(cell_range) for cell_range in worksheet.merged_cells.ranges}
        self.assertTrue({'A1:F1', 'G1:H1', 'A3:AG3'}.issubset(merged_ranges))

        self.assertEqual(worksheet['A3'].value, 'All Members Report')

        expected_headers = [
            'Scheme', 'Branch', 'Start/Inception Date', 'Cover Date', 'Policy Number',
            'Underwriter Membership Number', 'Policy Status', 'Relationship Type', 'Client Name', 'Client Surname',
            'ID Number', 'Date Of Birth', 'Passport No', 'Gender', 'Phone', 'Email Address',
            'Street Address', 'City', 'Province', 'Postal Code', 'Plan', 'Plan Code',
            'Product Type', 'Retail Rate', 'Cover Amount', 'Gross Underwriter Premium',
            'Underwriter Cover', 'Payment Method', 'Beneficiary Names', 'Beneficiary Surname',
            'Agent Name', 'Agent Code', 'Agent Commission',
        ]
        actual_headers = [worksheet.cell(row=5, column=col).value for col in range(1, 34)]
        self.assertEqual(len(actual_headers), 33)
        self.assertEqual(actual_headers, expected_headers)

        self.assertEqual(worksheet['A6'].value, 'Test Scheme')
        self.assertEqual(worksheet['E6'].value, self.policy.policy_number)
        self.assertEqual(worksheet['G6'].value, 'Active')
        self.assertEqual(worksheet['H6'].value, 'A Main member')
        self.assertEqual(worksheet['I6'].value, 'Jane')
        self.assertEqual(worksheet['J6'].value, 'Doe')

        self.assertEqual(worksheet['A7'].value, 'Test Scheme')
        self.assertEqual(worksheet['E7'].value, self.policy.policy_number)
        self.assertEqual(worksheet['G7'].value, 'Active')
        self.assertEqual(worksheet['H7'].value, 'Child')
        self.assertEqual(worksheet['I7'].value, 'Jimmy')
        self.assertEqual(worksheet['J7'].value, 'Doe')

    def test_all_members_and_lggs_exports_include_member_spouse_without_duplicates(self):
        from members.models import Dependent

        self.member.spouse_first_name = 'John'
        self.member.spouse_last_name = 'Doe'
        self.member.spouse_id_number = '8501015009087'
        self.member.spouse_date_of_birth = date(1985, 1, 1)
        self.member.spouse_gender = 'Male'
        self.member.save()

        # 1. Standard Excel export includes Spouse on Sheet 1 & Sheet 2
        resp_excel = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'export': 'excel',
        })
        self.assertEqual(resp_excel.status_code, 200)
        wb = load_workbook(io.BytesIO(resp_excel.content))
        ws1 = wb['All Members Report']
        s1_rels = [ws1.cell(r, 8).value for r in range(6, ws1.max_row + 1)]
        self.assertEqual(s1_rels.count('Spouse'), 1)
        spouse_row_idx = 6 + s1_rels.index('Spouse')
        self.assertEqual(ws1.cell(spouse_row_idx, 7).value, 'Active')
        self.assertEqual(ws1.cell(spouse_row_idx, 9).value, 'John')
        self.assertEqual(ws1.cell(spouse_row_idx, 10).value, 'Doe')
        self.assertEqual(ws1.cell(spouse_row_idx, 11).value, '8501015009087')
        # Included Spouse must NOT be billed full Main Member premium on Sheet 1
        self.assertEqual(ws1.cell(spouse_row_idx, 24).value, 0.0)
        self.assertEqual(ws1.cell(spouse_row_idx, 26).value, 0.0)

        # Scheme-facing Sheet 1 also shows R0.00 Retail & Wholesale on Spouse row with full Cover
        resp_scheme = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'export': 'excel',
            'version': 'scheme',
        })
        wb_scheme = load_workbook(io.BytesIO(resp_scheme.content))
        ws1_s = wb_scheme['All Members Report']
        s_rels = [ws1_s.cell(r, 8).value for r in range(6, ws1_s.max_row + 1)]
        s_sp_idx = 6 + s_rels.index('Spouse')
        self.assertEqual(ws1_s.cell(s_sp_idx, 7).value, 'Active')
        self.assertEqual(ws1_s.cell(s_sp_idx, 24).value, 0.0)
        self.assertEqual(ws1_s.cell(s_sp_idx, 25).value, 0.0)
        self.assertGreater(float(ws1_s.cell(s_sp_idx, 26).value or 0), 0.0)

        ws2 = wb['Plan Rates & Data Quality']
        s2_rels = [ws2.cell(r, 5).value for r in range(2, ws2.max_row + 1)]
        self.assertEqual(s2_rels.count('Spouse'), 1)
        s2_spouse_idx = 2 + s2_rels.index('Spouse')
        self.assertEqual(ws2.cell(s2_spouse_idx, 6).value, 'John')
        self.assertEqual(ws2.cell(s2_spouse_idx, 7).value, 'Doe')

        # 2. LGGS Master Policy Schedule export includes Spouse
        resp_lggs = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'export': 'lggs_excel',
        })
        self.assertEqual(resp_lggs.status_code, 200)
        wb_lggs = load_workbook(io.BytesIO(resp_lggs.content))
        ws_lggs = wb_lggs.active
        lggs_spouse_rows = [
            row for row in ws_lggs.iter_rows(min_row=4, values_only=True)
            if row and len(row) >= 9 and row[6] == 'Spouse'
        ]
        self.assertEqual(len(lggs_spouse_rows), 1)
        self.assertEqual(lggs_spouse_rows[0][7], 'Doe')
        self.assertEqual(lggs_spouse_rows[0][8], 'John')

        # 3. HTML summary total_lives counts Member.spouse_*
        resp_html = self.client.get(reverse('reports:all_members_report'), {'scheme': self.scheme.id})
        self.assertEqual(resp_html.status_code, 200)
        self.assertGreaterEqual(resp_html.context['book_summary']['total_lives'], 2)

        # 4. If a Dependent(relationship='Spouse') also exists, do not duplicate Spouse rows
        Dependent.objects.create(
            policy=self.policy,
            relationship='Spouse',
            first_name='John',
            last_name='Doe',
            id_number='8501015009087',
            gender='Male',
            date_of_birth=date(1985, 1, 1),
        )
        resp_dedup = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'export': 'excel',
        })
        wb_dedup = load_workbook(io.BytesIO(resp_dedup.content))
        ws_dedup = wb_dedup['All Members Report']
        dedup_rels = [ws_dedup.cell(r, 8).value for r in range(6, ws_dedup.max_row + 1)]
        self.assertEqual(dedup_rels.count('Spouse'), 1)

    def test_all_members_report_lists_policy_and_member_details(self):
        response = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.policy.policy_number)
        self.assertContains(response, 'Jane Doe')
        self.assertContains(response, 'Agent Smith')

    def test_all_members_report_filters_by_agent_and_search(self):
        response = self.client.get(reverse('reports:all_members_report'), {
            'branch': self.branch.id,
            'scheme': self.scheme.id,
            'agent': self.agent.id,
            'search': 'Jane',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Jane Doe')
        self.assertContains(response, 'Agent Smith')

    def test_all_members_report_exports_csv(self):
        response = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'export': 'csv',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/csv', response['Content-Type'])
        csv_text = response.content.decode()
        self.assertIn('Test Scheme', csv_text)
        self.assertIn('Policy Status', csv_text)
        self.assertIn('Active', csv_text)

    def test_all_members_scheme_excel_hides_uw_and_branch_profit(self):
        from members.models import Dependent
        from settings_app.models import PlanMemberTier

        secret_plan = Plan.objects.create(
            name='Secret Tier Plan',
            scheme=self.scheme,
            underwriter='Confidential UW',
            premium=Decimal('140.00'),
            policy_type='cash',
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('45.00'),
            binder_rate=Decimal('60.00'),
            wholesale_rate=Decimal('99.00'),
            admin_fee=Decimal('10.00'),
            office_fee=Decimal('5.00'),
            scheme_fee=Decimal('3.00'),
            manager_fee=Decimal('2.00'),
            agent_commission=Decimal('15.00'),
        )
        PlanMemberTier.objects.create(
            plan=secret_plan,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover=Decimal('15000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('30000.00'),
            underwriter_premium=Decimal('12.00'),
            binder_rate=Decimal('18.00'),
            wholesale_rate=Decimal('0.00'),
        )
        self.member.spouse_first_name = 'SpouseOne'
        self.member.spouse_last_name = 'Doe'
        self.member.spouse_date_of_birth = date(1988, 2, 2)
        self.member.save()
        self.policy.plan = secret_plan
        self.policy.cover_amount = Decimal('20000.00')
        self.policy.premium_amount = Decimal('140.00')
        self.policy.uw_membership_number = 'UW-SECRET-999'
        self.policy.save()
        Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='KidOne',
            last_name='Doe',
            gender='Male',
            date_of_birth=date(2016, 6, 1),
        )

        # Scheme-facing Excel export
        resp_scheme = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'version': 'scheme',
            'export': 'excel',
        })
        self.assertEqual(resp_scheme.status_code, 200)
        self.assertIn('all-members-report-scheme.xlsx', resp_scheme['Content-Disposition'])
        wb_scheme = load_workbook(io.BytesIO(resp_scheme.content))

        ws1 = wb_scheme['All Members Report']
        self.assertEqual(ws1['A3'].value, 'All Members Report (Scheme)')
        self.assertIn('A3:AG3', {str(r) for r in ws1.merged_cells.ranges})
        s1_headers = [ws1.cell(row=5, column=c).value for c in range(1, ws1.max_column + 1)]
        self.assertEqual(len(s1_headers), 33)
        self.assertIn('Membership Number', s1_headers)
        self.assertIn('Policy Status', s1_headers)
        self.assertIn('Retail Rate', s1_headers)
        self.assertIn('Wholesale Rate', s1_headers)
        self.assertIn('Cover Amount', s1_headers)
        self.assertIn('Underwriter Cover', s1_headers)
        self.assertIn('Agent Commission', s1_headers)
        self.assertNotIn('Underwriter Membership Number', s1_headers)
        self.assertNotIn('Gross Underwriter Premium', s1_headers)

        s1_main = [ws1.cell(row=6, column=c).value for c in range(1, 34)]
        self.assertEqual(s1_main[s1_headers.index('Membership Number')], self.policy.membership_number)
        self.assertEqual(s1_main[s1_headers.index('Policy Status')], 'Active')
        self.assertEqual(float(s1_main[s1_headers.index('Retail Rate')]), 140.0)
        self.assertEqual(float(s1_main[s1_headers.index('Wholesale Rate')]), 99.0)
        self.assertEqual(float(s1_main[s1_headers.index('Cover Amount')]), 20000.0)
        self.assertEqual(float(s1_main[s1_headers.index('Underwriter Cover')]), 30000.0)
        for r in range(6, ws1.max_row + 1):
            row_vals = [ws1.cell(row=r, column=c).value for c in range(1, ws1.max_column + 1)]
            for secret in (45.0, 60.0, 12.0, 18.0, 'Confidential UW', 'UW-SECRET-999'):
                self.assertNotIn(secret, row_vals)

        ws2 = wb_scheme['Plan Rates & Data Quality']
        expected_s2_headers = [
            'Scheme', 'Policy Number', 'Base Policy', 'Policy Status', 'Relationship',
            'Full Names', 'Surname', 'Age', 'Plan', 'Waiting (m)', 'Lapse (m)',
            'Retail Rate', 'Wholesale Rate', 'Agent Comm.', 'Validation Status', 'Notes',
        ]
        s2_headers = [ws2.cell(row=1, column=c).value for c in range(1, ws2.max_column + 1)]
        self.assertEqual(s2_headers, expected_s2_headers)
        for forbidden in (
            'Underwriter', 'UW Premium', 'Legacy Guard Portion', 'Net Margin %',
            'Admin Fee', 'Scheme Fee', 'Branch Fee', 'Manager Fee',
        ):
            self.assertNotIn(forbidden, s2_headers)

        # Row 2 = Main member, Row 3 = Spouse, Row 4 = Child
        self.assertEqual(float(ws2.cell(2, s2_headers.index('Retail Rate') + 1).value), 140.0)
        self.assertEqual(float(ws2.cell(2, s2_headers.index('Wholesale Rate') + 1).value), 99.0)
        self.assertEqual(ws2.cell(3, 5).value, 'Spouse')
        self.assertEqual(float(ws2.cell(3, s2_headers.index('Retail Rate') + 1).value), 0.0)
        self.assertEqual(float(ws2.cell(3, s2_headers.index('Wholesale Rate') + 1).value), 0.0)
        self.assertEqual(ws2.cell(4, 5).value, 'Child')
        self.assertEqual(float(ws2.cell(4, s2_headers.index('Retail Rate') + 1).value), 0.0)
        self.assertEqual(float(ws2.cell(4, s2_headers.index('Wholesale Rate') + 1).value), 0.0)
        for r in range(2, ws2.max_row + 1):
            row_vals = [ws2.cell(row=r, column=c).value for c in range(1, ws2.max_column + 1)]
            for secret in (45.0, 60.0, 12.0, 18.0, 54.0, 'Confidential UW'):
                self.assertNotIn(secret, row_vals)

        # Branch-facing Excel export keeps full 31-col Sheet 1 and 24-col Sheet 2
        resp_branch = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'version': 'branch',
            'export': 'excel',
        })
        self.assertEqual(resp_branch.status_code, 200)
        wb_branch = load_workbook(io.BytesIO(resp_branch.content))
        ws1_b = wb_branch['All Members Report']
        ws2_b = wb_branch['Plan Rates & Data Quality']
        self.assertEqual(ws1_b['A3'].value, 'All Members Report')
        self.assertEqual(ws1_b.max_column, 33)
        self.assertEqual(ws2_b.max_column, 24)
        s2_b_headers = [ws2_b.cell(row=1, column=c).value for c in range(1, 25)]
        for col_name in ('UW Premium', 'Legacy Guard Portion', 'Net Margin %', 'Admin Fee', 'Branch Fee'):
            self.assertIn(col_name, s2_b_headers)

    def test_all_members_scheme_csv_and_html_hide_uw_and_margins(self):
        self.plan.underwriter = 'Confidential UW'
        self.plan.main_uw_premium = Decimal('45.00')
        self.plan.binder_rate = Decimal('60.00')
        self.plan.wholesale_rate = Decimal('99.00')
        self.plan.premium = Decimal('140.00')
        self.plan.save()

        resp_csv = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'version': 'scheme',
            'export': 'csv',
        })
        self.assertEqual(resp_csv.status_code, 200)
        self.assertIn('all-members-report-scheme.csv', resp_csv['Content-Disposition'])
        csv_text = resp_csv.content.decode('utf-8')
        self.assertIn('Policy Status', csv_text)
        self.assertIn('Wholesale Rate', csv_text)
        self.assertIn('Underwriter Cover', csv_text)
        self.assertIn('Agent Commission', csv_text)
        self.assertNotIn('Underwriter Premium', csv_text)
        self.assertNotIn('45.0', csv_text)

        resp_html = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'version': 'scheme',
            'show_policies': '1',
        })
        self.assertEqual(resp_html.status_code, 200)
        self.assertContains(resp_html, 'Potential Retail')
        self.assertContains(resp_html, 'Potential Wholesale')
        self.assertContains(resp_html, 'Wholesale: R99.00')
        self.assertNotContains(resp_html, 'UW Payable')
        self.assertNotContains(resp_html, 'Retained Fees / Margin')
        self.assertNotContains(resp_html, 'UW Premium')
        self.assertNotContains(resp_html, 'Excel (25-Col LGGS Schedule)')
        self.assertNotContains(resp_html, 'Plan Underwriter')
        self.assertNotContains(resp_html, 'Confidential UW')
        self.assertNotContains(resp_html, 'R45.00')

    def test_payment_allocation_report_exports_pdf(self):
        payment = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount='150.00',
            date=date(2026, 4, 15),
            payment_method='EASYPAY',
            status='COMPLETED',
            created_by=self.user,
        )
        payment.create_default_allocation(date(2026, 5, 1), created_by=self.user)

        response = self.client.get(reverse('reports:payment_allocation_report'), {
            'scheme': self.scheme.id,
            'cover_month': '2026-05',
            'version': 'scheme',
            'export': 'pdf',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')

    def test_payment_allocation_report_filters_by_branch_agent_and_search(self):
        payment = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount='150.00',
            date=date(2026, 4, 15),
            payment_method='EASYPAY',
            status='COMPLETED',
            created_by=self.user,
        )
        payment.create_default_allocation(date(2026, 5, 1), created_by=self.user)

        response = self.client.get(reverse('reports:payment_allocation_report'), {
            'branch': self.branch.id,
            'scheme': self.scheme.id,
            'agent': self.agent.id,
            'search': 'Jane',
            'cover_month': '2026-05',
            'version': 'admin',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Jane Doe')
        self.assertContains(response, 'Agent Smith')

    def test_amendments_report_includes_import_changes(self):
        batch = PolicyAmendmentImport.objects.create(
            uploaded_by=self.user,
            file=SimpleUploadedFile('amendments.csv', b'membership_number,premium_amount\n'),
            status='completed',
        )
        PolicyAmendmentRowLog.objects.create(
            import_batch=batch,
            row_number=1,
            membership_number=self.policy.membership_number,
            status='success',
            changes={'premium_amount': ['150.00', '175.00']},
        )

        response = self.client.get(reverse('reports:amendments_report'), {
            'scheme': self.scheme.id,
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'premium_amount')
        self.assertContains(response, '175.00')

    def test_amendments_report_includes_audit_changes(self):
        AuditLog.objects.create(
            user=self.user,
            username=self.user.username,
            action='update',
            content_type_id=1,
            object_id=str(self.policy.id),
            object_repr=str(self.policy),
            data={'field': 'policy_type', 'old_value': 'cash', 'new_value': 'service'},
        )
        from django.contrib.contenttypes.models import ContentType
        log = AuditLog.objects.latest('id')
        log.content_type = ContentType.objects.get_for_model(Policy)
        log.save(update_fields=['content_type'])

        response = self.client.get(reverse('reports:amendments_report'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'policy_type')
        self.assertContains(response, 'service')

    def test_amendments_report_exports_csv(self):
        batch = PolicyAmendmentImport.objects.create(
            uploaded_by=self.user,
            file=SimpleUploadedFile('amendments.csv', b'membership_number,premium_amount\n'),
            status='completed',
        )
        PolicyAmendmentRowLog.objects.create(
            import_batch=batch,
            row_number=1,
            membership_number=self.policy.membership_number,
            status='success',
            changes={'premium_amount': ['150.00', '175.00']},
        )

        response = self.client.get(reverse('reports:amendments_report'), {
            'scheme': self.scheme.id,
            'export': 'csv',
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn('text/csv', response['Content-Type'])
        self.assertIn('premium_amount', response.content.decode())

    def test_amendments_report_filters_by_branch_and_search(self):
        batch = PolicyAmendmentImport.objects.create(
            uploaded_by=self.user,
            file=SimpleUploadedFile('amendments.csv', b'membership_number,premium_amount\n'),
            status='completed',
        )
        PolicyAmendmentRowLog.objects.create(
            import_batch=batch,
            row_number=1,
            membership_number=self.policy.membership_number,
            status='success',
            changes={'premium_amount': ['150.00', '175.00']},
        )

        response = self.client.get(reverse('reports:amendments_report'), {
            'branch': self.branch.id,
            'scheme': self.scheme.id,
            'search': 'Jane',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'premium_amount')
        self.assertContains(response, 'Jane Doe')

    def test_ai_reports_route_is_not_available(self):
        response = self.client.get('/reports/ai/')
        self.assertEqual(response.status_code, 404)

    def test_report_hub_loads_for_superuser(self):
        response = self.client.get(reverse('reports:report_hub'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Generate Report')
        self.assertContains(response, 'Filter Report')
        self.assertContains(response, 'All Members Report')
        self.assertContains(response, 'Payment Report: Admin')
        self.assertContains(response, 'Payment Report: Scheme')
        self.assertContains(response, 'Amendments Report')

    def test_report_hub_redirects_selected_report_with_filters(self):
        response = self.client.get(reverse('reports:report_hub'), {
            'report': 'payment_admin',
            'scheme': self.scheme.id,
            'agent': self.agent.id,
            'search': 'Jane',
            'cover_month': '2026-05',
            'generate': '1',
        })

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('reports:payment_allocation_report'), response['Location'])
        self.assertIn('version=admin', response['Location'])
        self.assertIn(f'scheme={self.scheme.id}', response['Location'])
        self.assertIn(f'agent={self.agent.id}', response['Location'])

    def test_legacy_report_routes_are_removed(self):
        self.assertEqual(self.client.get('/reports/full_policy_report/').status_code, 404)
        self.assertEqual(self.client.get('/reports/plan_fee_report/').status_code, 404)

    def test_report_hub_direct_export_downloads_excel_for_all_members(self):
        response = self.client.get(reverse('reports:report_hub'), {
            'report': 'all_members',
            'scheme': self.scheme.id,
            'export': 'excel',
            'generate': '1',
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def test_report_hub_lggs_excel_falls_back_to_excel_for_non_all_members(self):
        response = self.client.get(reverse('reports:report_hub'), {
            'report': 'payment_admin',
            'scheme': self.scheme.id,
            'cover_month': '2026-05',
            'export': 'lggs_excel',
            'generate': '1',
        })

        self.assertEqual(response.status_code, 302)
        self.assertIn('export=excel', response['Location'])
        self.assertNotIn('lggs_excel', response['Location'])

    def test_report_hub_all_members_scheme_lggs_falls_back_to_excel(self):
        response = self.client.get(reverse('reports:report_hub'), {
            'report': 'all_members_scheme',
            'scheme': self.scheme.id,
            'export': 'lggs_excel',
            'generate': '1',
        })

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('reports:all_members_report'), response['Location'])
        self.assertIn('version=scheme', response['Location'])
        self.assertIn('export=excel', response['Location'])
        self.assertNotIn('lggs_excel', response['Location'])

    def test_report_screens_render_export_above_collapsed_policy_details(self):
        for url in (
            reverse('reports:all_members_report'),
            reverse('reports:payment_allocation_report') + '?version=admin&cover_month=2026-05',
            reverse('reports:amendments_report'),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode('utf-8')
            self.assertIn('Export Report', html)
            self.assertIn('<details ', html)
            self.assertNotIn('<details open', html)
            self.assertLess(html.index('Export Report'), html.index('<details '))


class ReportPermissionTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='Bank', branch_code='123456')
        self.branch = Branch.objects.create(name='Main Branch', bank=self.bank, code='MB01')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Test Scheme',
            prefix='TS',
            registration_no='REG1',
            fsp_number='FSP1',
            email='scheme@example.com',
            phone='0123456789',
            debit_order_no='DEB1',
            account_no='12345',
        )
        self.scheme_manager = get_user_model().objects.create_user(username='scheme_manager', password='pass1234')
        self.branch_owner = get_user_model().objects.create_user(username='branch_owner', password='pass1234', branch=self.branch)
        self.administrator = get_user_model().objects.create_user(username='administrator', password='pass1234')
        self.scheme_manager.assigned_schemes.add(self.scheme)
        scheme_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        branch_group, _ = Group.objects.get_or_create(name='Branch Owner')
        admin_group, _ = Group.objects.get_or_create(name='Administrator')
        self.scheme_manager.groups.add(scheme_group)
        self.branch_owner.groups.add(branch_group)
        self.administrator.groups.add(admin_group)

    def test_scheme_manager_can_view_scheme_payment_report_only(self):
        self.client.force_login(self.scheme_manager)

        scheme_response = self.client.get(reverse('reports:payment_allocation_report'), {'version': 'scheme'})
        admin_response = self.client.get(reverse('reports:payment_allocation_report'), {'version': 'admin'})
        amendments_response = self.client.get(reverse('reports:amendments_report'))

        self.assertEqual(scheme_response.status_code, 200)
        self.assertEqual(admin_response.status_code, 403)
        self.assertEqual(amendments_response.status_code, 403)

        hub_response = self.client.get(reverse('reports:report_hub'))
        all_members_response = self.client.get(reverse('reports:all_members_report'))
        all_members_scheme_response = self.client.get(reverse('reports:all_members_report'), {'version': 'scheme'})
        all_members_branch_response = self.client.get(reverse('reports:all_members_report'), {'version': 'branch'})
        all_members_lggs_response = self.client.get(reverse('reports:all_members_report'), {'export': 'lggs_excel'})

        self.assertEqual(all_members_response.status_code, 200)
        self.assertEqual(all_members_response.context['report_version'], 'scheme')
        self.assertEqual(all_members_scheme_response.status_code, 200)
        self.assertEqual(all_members_branch_response.status_code, 403)
        self.assertEqual(all_members_lggs_response.status_code, 403)

        self.assertContains(all_members_response, reverse('reports:report_hub'))
        self.assertNotContains(all_members_response, 'UW Payable')
        self.assertNotContains(all_members_response, 'Retained Fees / Margin')
        self.assertNotContains(all_members_response, 'LGGS')
        self.assertNotContains(all_members_response, 'Payment Report: Admin')
        self.assertNotContains(all_members_response, 'Payment Report: Scheme')
        self.assertNotContains(all_members_response, 'Amendments Report')
        self.assertContains(hub_response, 'Payment Report: Scheme')
        self.assertContains(hub_response, 'All Members Report: Scheme')
        self.assertNotContains(hub_response, 'All Members Report: Branch')
        self.assertNotContains(hub_response, 'Payment Report: Admin')
        self.assertNotContains(hub_response, 'Amendments Report')

    def test_branch_owner_can_view_admin_and_amendments_reports(self):
        self.client.force_login(self.branch_owner)

        hub_response = self.client.get(reverse('reports:report_hub'))
        all_members_response = self.client.get(reverse('reports:all_members_report'))
        all_members_branch_response = self.client.get(reverse('reports:all_members_report'), {'version': 'branch'})
        all_members_scheme_response = self.client.get(reverse('reports:all_members_report'), {'version': 'scheme'})
        all_members_lggs_response = self.client.get(reverse('reports:all_members_report'), {'export': 'lggs_excel'})
        admin_response = self.client.get(reverse('reports:payment_allocation_report'), {'version': 'admin'})
        scheme_response = self.client.get(reverse('reports:payment_allocation_report'), {'version': 'scheme'})
        amendments_response = self.client.get(reverse('reports:amendments_report'))

        self.assertEqual(all_members_response.status_code, 200)
        self.assertEqual(all_members_branch_response.status_code, 200)
        self.assertEqual(all_members_scheme_response.status_code, 200)
        self.assertEqual(all_members_lggs_response.status_code, 200)
        self.assertEqual(admin_response.status_code, 200)
        self.assertEqual(scheme_response.status_code, 200)
        self.assertEqual(amendments_response.status_code, 200)
        self.assertContains(all_members_response, reverse('reports:report_hub'))
        self.assertNotContains(all_members_response, 'Payment Report: Admin')
        self.assertNotContains(all_members_response, 'Payment Report: Scheme')
        self.assertNotContains(all_members_response, 'Amendments Report')
        self.assertContains(hub_response, 'All Members Report: Branch')
        self.assertContains(hub_response, 'All Members Report: Scheme')
        self.assertContains(hub_response, 'Payment Report: Admin')
        self.assertContains(hub_response, 'Payment Report: Scheme')
        self.assertContains(hub_response, 'Amendments Report')


class ReportSubBranchFilteringTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='sub_reporter',
            password='Password@2026!',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(self.user)
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='LGGS', bank=self.bank, code='LGGS')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='RAPH FUNERALS',
            prefix='RAPH',
            registration_no='REG-SB',
            fsp_number='FSP-SB',
            email='sb@example.com',
            phone='0820000001',
        )
        from schemes.models import SchemeSubBranch
        SchemeSubBranch.objects.create(scheme=self.scheme, name='Polokwane')
        SchemeSubBranch.objects.create(scheme=self.scheme, name='Thohoyandou')

        self.plan = Plan.objects.create(
            name='Family R15k',
            scheme=self.scheme,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('162.00'),
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('97.00'),
        )
        m1 = Member.objects.create(
            first_name='Alpha',
            last_name='Ndou',
            gender='Male',
            date_of_birth=date(1990, 1, 1),
            phone_number='0821112222',
        )
        m2 = Member.objects.create(
            first_name='Beta',
            last_name='Baloyi',
            gender='Female',
            date_of_birth=date(1992, 2, 2),
            phone_number='0823334444',
        )
        self.p_pol = Policy.objects.create(
            member=m1,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='RAPH-POL1',
            membership_number='RAPH-POL1',
            member_branch='Polokwane',
            status='active',
            start_date=date(2026, 4, 1),
            cover_date=date(2026, 12, 31),
        )
        self.p_tho = Policy.objects.create(
            member=m2,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='RAPH-THO1',
            membership_number='RAPH-THO1',
            member_branch='Thohoyandou',
            status='active',
            start_date=date(2026, 4, 1),
            cover_date=date(2026, 12, 31),
        )
        pay1 = Payment.objects.create(
            member=m1, policy=self.p_pol, amount=Decimal('162.00'),
            date=date(2026, 5, 5), payment_method='EFT', status='COMPLETED', created_by=self.user,
        )
        pay1.create_default_allocation(date(2026, 5, 1), created_by=self.user)
        pay2 = Payment.objects.create(
            member=m2, policy=self.p_tho, amount=Decimal('162.00'),
            date=date(2026, 5, 6), payment_method='EFT', status='COMPLETED', created_by=self.user,
        )
        pay2.create_default_allocation(date(2026, 5, 1), created_by=self.user)

        from django.contrib.contenttypes.models import ContentType
        ct = ContentType.objects.get_for_model(Policy)
        AuditLog.objects.create(
            user=self.user, username=self.user.username, action='update',
            content_type=ct, object_id=self.p_pol.pk, object_repr=self.p_pol.policy_number,
            data={'field': 'status', 'old_value': 'waiting', 'new_value': 'active'},
        )
        AuditLog.objects.create(
            user=self.user, username=self.user.username, action='update',
            content_type=ct, object_id=self.p_tho.pk, object_repr=self.p_tho.policy_number,
            data={'field': 'status', 'old_value': 'waiting', 'new_value': 'active'},
        )

    def test_all_reports_filter_and_export_by_sub_branch(self):
        # 1. All Members HTML & Excel
        all_resp = self.client.get(reverse('reports:all_members_report'), {'sub_branch': 'Polokwane'})
        self.assertEqual(all_resp.status_code, 200)
        self.assertContains(all_resp, 'RAPH-POL1')
        self.assertNotContains(all_resp, 'RAPH-THO1')

        xl_resp = self.client.get(reverse('reports:all_members_report'), {'sub_branch': 'Polokwane', 'export': 'excel'})
        wb = load_workbook(io.BytesIO(xl_resp.content))
        ws = wb.active
        self.assertEqual(ws['B6'].value, 'Polokwane')

        # 2. Payment Allocation HTML & Excel
        pa_resp = self.client.get(
            reverse('reports:payment_allocation_report'),
            {'version': 'scheme', 'cover_month': '2026-05', 'sub_branch': 'Polokwane'},
        )
        self.assertEqual(pa_resp.status_code, 200)
        self.assertContains(pa_resp, 'RAPH-POL1')
        self.assertNotContains(pa_resp, 'RAPH-THO1')

        pa_xl = self.client.get(
            reverse('reports:payment_allocation_report'),
            {'version': 'scheme', 'cover_month': '2026-05', 'sub_branch': 'Polokwane', 'export': 'excel'},
        )
        wb_pa = load_workbook(io.BytesIO(pa_xl.content))
        ws_pa = wb_pa.active
        headers_pa = [ws_pa.cell(row=3, column=c).value for c in range(1, ws_pa.max_column + 1)]
        self.assertIn('Sub-Branch', headers_pa)
        self.assertEqual(ws_pa.cell(row=4, column=headers_pa.index('Sub-Branch') + 1).value, 'Polokwane')

        # 3. Insurer Bordereau HTML & Excel
        bord_resp = self.client.get(
            reverse('reports:insurer_bordereau_report'),
            {'cover_month': '2026-05', 'sub_branch': 'Polokwane'},
        )
        self.assertEqual(bord_resp.status_code, 200)
        self.assertContains(bord_resp, 'RAPH-POL1')
        self.assertNotContains(bord_resp, 'RAPH-THO1')

        bord_xl = self.client.get(
            reverse('reports:insurer_bordereau_report'),
            {'cover_month': '2026-05', 'sub_branch': 'Polokwane', 'export': 'excel'},
        )
        wb_b = load_workbook(io.BytesIO(bord_xl.content))
        ws_b = wb_b.active
        headers_b = [ws_b.cell(row=3, column=c).value for c in range(1, ws_b.max_column + 1)]
        self.assertIn('Sub-Branch', headers_b)
        self.assertEqual(ws_b.cell(row=4, column=headers_b.index('Sub-Branch') + 1).value, 'Polokwane')

        # 4. Amendments Report HTML
        amd_resp = self.client.get(reverse('reports:amendments_report'), {'sub_branch': 'Polokwane'})
        self.assertEqual(amd_resp.status_code, 200)
        self.assertContains(amd_resp, 'RAPH-POL1')
        self.assertNotContains(amd_resp, 'RAPH-THO1')


class UnderwriterFilterRegressionTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(
            name='LGGS',
            bank=self.bank,
            code='LGGS',
            phone='0110000000',
            physical_address='1 Main St',
        )
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Mixed UW Scheme',
            registration_no='REG-MIX',
            fsp_number='12345',
            email='mix@example.com',
            phone='0110000001',
            debit_order_no='DO-MIX',
            account_no='200001',
        )
        User = get_user_model()
        self.admin_user = User.objects.create_superuser(
            username='uw_admin',
            email='uwadmin@example.com',
            password='password123',
        )
        self.scheme_manager = User.objects.create_user(
            username='uw_scheme_mgr',
            email='uwmgr@example.com',
            password='password123',
        )
        scheme_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        self.scheme_manager.groups.add(scheme_group)
        self.scheme_manager.assigned_schemes.add(self.scheme)

        # Master RMA3 plan -> derived plan with blank own underwriter (must match via master_plan)
        self.rma_master = Plan.objects.create(
            scheme=self.scheme,
            name='RMA3 Master SM',
            template_code='RMA3SM1864R20K',
            is_master_template=True,
            underwriter='RAND MUTUAL ASSURANCE',
            policy_type='cash',
            premium=Decimal('69.00'),
            main_premium=Decimal('69.00'),
            main_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('52.99'),
            main_uw_cover=Decimal('20000.00'),
            wholesale_rate=Decimal('69.00'),
            max_members=1,
            main_age_from=18,
            main_age_to=64,
            waiting_period=3,
            lapse_period=2,
            is_active=True,
        )
        self.rma_plan = Plan.objects.create(
            scheme=self.scheme,
            master_plan=self.rma_master,
            name='RMA3 SINGLE MEMBER - (18 - 64) - R20 000',
            template_code='RMA3SM1864R20K',
            underwriter='',
            policy_type='cash',
            premium=Decimal('69.00'),
            main_premium=Decimal('69.00'),
            main_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('52.99'),
            main_uw_cover=Decimal('20000.00'),
            wholesale_rate=Decimal('69.00'),
            max_members=1,
            main_age_from=18,
            main_age_to=64,
            waiting_period=3,
            lapse_period=2,
            is_active=True,
        )
        self.cnt_plan = Plan.objects.create(
            scheme=self.scheme,
            name='CNT SINGLE MEMBER - (18 - 64) - R20 000',
            template_code='CNTSM1864R20K',
            underwriter='CLIENTELE',
            policy_type='cash',
            premium=Decimal('67.00'),
            main_premium=Decimal('67.00'),
            main_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('30.00'),
            main_uw_cover=Decimal('20000.00'),
            wholesale_rate=Decimal('67.00'),
            max_members=1,
            main_age_from=18,
            main_age_to=64,
            waiting_period=3,
            lapse_period=2,
            is_active=True,
        )

        self.rma_member = Member.objects.create(
            first_name='Rma', last_name='Holder', id_number='8001015009087',
            gender='Male', date_of_birth=date(1980, 1, 1), phone_number='0820000001',
        )
        self.cnt_member = Member.objects.create(
            first_name='Cnt', last_name='Sub', id_number='8502020009088',
            gender='Female', date_of_birth=date(1985, 2, 2), phone_number='0820000002',
        )
        self.rma_policy = Policy.objects.create(
            member=self.rma_member, scheme=self.scheme, plan=self.rma_plan,
            policy_number='MIX001', membership_number='MIX001',
            base_policy_number='MIX001',
            start_date=date(2026, 1, 1), cover_date=date(2027, 1, 1),
            status='active', cover_amount=Decimal('20000.00'), premium_amount=Decimal('69.00'),
        )
        # Linked sub-policy MIX001-1 under CLIENTELE to test bordereau sub-policy leak protection
        self.cnt_policy = Policy.objects.create(
            member=self.cnt_member, scheme=self.scheme, plan=self.cnt_plan,
            parent_policy=self.rma_policy,
            policy_number='MIX001-1', membership_number='MIX001-1',
            base_policy_number='MIX001',
            start_date=date(2026, 1, 1), cover_date=date(2027, 1, 1),
            status='active', cover_amount=Decimal('20000.00'), premium_amount=Decimal('67.00'),
        )

        p1 = Payment.objects.create(
            member=self.rma_member, policy=self.rma_policy, amount=Decimal('69.00'),
            date=date(2026, 5, 1), payment_method='EFT', status='COMPLETED',
            created_by=self.admin_user,
        )
        p1.create_default_allocation(date(2026, 5, 1), created_by=self.admin_user)
        p2 = Payment.objects.create(
            member=self.cnt_member, policy=self.cnt_policy, amount=Decimal('67.00'),
            date=date(2026, 5, 1), payment_method='EFT', status='COMPLETED',
            created_by=self.admin_user,
        )
        p2.create_default_allocation(date(2026, 5, 1), created_by=self.admin_user)

    def test_all_members_underwriter_filter_preserved_across_exports_and_master_fallback(self):
        self.client.force_login(self.admin_user)

        # Report hub redirect preserves underwriter for both branch & scheme versions
        redir = self.client.get(reverse('reports:report_hub'), {
            'generate': '1',
            'report': 'all_members_scheme',
            'scheme': self.scheme.id,
            'underwriter': 'RAND MUTUAL ASSURANCE',
            'export': 'excel',
        })
        self.assertEqual(redir.status_code, 302)
        self.assertIn('underwriter=RAND+MUTUAL+ASSURANCE', redir['Location'])

        # Scheme-facing Excel export keeps ONLY RMA3 (derived via master_plan)
        for params in (
            {'scheme': self.scheme.id, 'underwriter': 'RAND MUTUAL ASSURANCE', 'version': 'branch', 'export': 'excel'},
            {'scheme': self.scheme.id, 'underwriter': 'RAND MUTUAL ASSURANCE', 'version': 'scheme', 'export': 'excel'},
            {'scheme': self.scheme.id, 'underwriter': 'RAND MUTUAL ASSURANCE', 'version': 'branch', 'export': 'lggs_excel'},
        ):
            resp = self.client.get(reverse('reports:all_members_report'), params)
            self.assertEqual(resp.status_code, 200)
            wb = load_workbook(io.BytesIO(resp.content))
            ws = wb.active
            sheet_text = '\n'.join(
                str(ws.cell(row=r, column=c).value or '')
                for r in range(1, ws.max_row + 1)
                for c in range(1, ws.max_column + 1)
            )
            self.assertIn('MIX001', sheet_text)
            self.assertNotIn('MIX001-1', sheet_text)
            self.assertNotIn('CNT SINGLE MEMBER', sheet_text)

        # Branch view HTML preserves underwriter on Scheme-Facing Excel export link
        html_resp = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'underwriter': 'RAND MUTUAL ASSURANCE',
            'version': 'branch',
        })
        self.assertContains(html_resp, 'underwriter=RAND%20MUTUAL%20ASSURANCE')

    def test_payment_allocation_and_bordereau_filter_out_clientele_and_sub_policy_leaks(self):
        self.client.force_login(self.admin_user)

        pa_html = self.client.get(reverse('reports:payment_allocation_report'), {
            'scheme': self.scheme.id,
            'underwriter': 'RAND MUTUAL ASSURANCE',
            'cover_month': '2026-05',
            'version': 'admin',
        })
        self.assertEqual(pa_html.status_code, 200)
        self.assertContains(pa_html, 'Underwriter: RAND MUTUAL ASSURANCE')
        self.assertContains(pa_html, 'underwriter=RAND%20MUTUAL%20ASSURANCE')
        self.assertContains(pa_html, 'MIX001')
        self.assertNotContains(pa_html, 'MIX001-1')

        pa_xl = self.client.get(reverse('reports:payment_allocation_report'), {
            'scheme': self.scheme.id,
            'underwriter': 'RAND MUTUAL ASSURANCE',
            'cover_month': '2026-05',
            'version': 'admin',
            'export': 'excel',
        })
        wb_pa = load_workbook(io.BytesIO(pa_xl.content))
        ws_pa = wb_pa.active
        pa_text = '\n'.join(
            str(ws_pa.cell(row=r, column=c).value or '')
            for r in range(1, ws_pa.max_row + 1)
            for c in range(1, ws_pa.max_column + 1)
        )
        self.assertIn('MIX001', pa_text)
        self.assertNotIn('MIX001-1', pa_text)

        # Insurer Bordereau with expand_sub=1 must NOT pull in Clientele sub-policy MIX001-1
        bord_xl = self.client.get(reverse('reports:insurer_bordereau_report'), {
            'scheme': self.scheme.id,
            'underwriter': 'RAND MUTUAL ASSURANCE',
            'cover_month': '2026-05',
            'expand_sub': '1',
            'export': 'excel',
        })
        wb_b = load_workbook(io.BytesIO(bord_xl.content))
        ws_b = wb_b.active
        bord_text = '\n'.join(
            str(ws_b.cell(row=r, column=c).value or '')
            for r in range(1, ws_b.max_row + 1)
            for c in range(1, ws_b.max_column + 1)
        )
        self.assertIn('MIX001', bord_text)
        self.assertNotIn('MIX001-1', bord_text)
        self.assertNotIn('CLIENTELE', bord_text.upper())

    def test_scheme_manager_cannot_filter_by_underwriter_or_see_underwriter_labels(self):
        self.client.force_login(self.scheme_manager)
        resp = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'underwriter': 'RAND MUTUAL ASSURANCE',
            'version': 'scheme',
            'show_policies': '1',
        })
        self.assertEqual(resp.status_code, 200)
        # Ignored for scheme manager -> both policies remain visible & no UW text leaks
        self.assertContains(resp, 'MIX001')
        self.assertContains(resp, 'MIX001-1')
        self.assertNotContains(resp, 'RAND MUTUAL ASSURANCE')
        self.assertNotContains(resp, 'CLIENTELE')