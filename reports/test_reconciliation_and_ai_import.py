import io
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from branches.models import Bank, Branch
from import_data.models import BranchAIImportBatch, BranchAIImportRow
from members.models import Beneficiary, Dependent, Member, Policy
from payments.models import PaidPolicyBatch, PaidPolicyEntry, Payment, PaymentAllocation
from payments.utils.policy_utils import calculate_outstanding_balance, update_policy_status
from reports.services import luhn_sa_id_valid, validate_insured_life
from schemes.models import Plan, Scheme
from settings_app.models import AISettings, PlanMemberTier
from settings_app.utils.ai_providers import BranchColumnMapping, redact_sample_rows


class PolicyReportingAndReconciliationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='admin_user',
            password='password123',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(self.user)

        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='KZN Branch', bank=self.bank, code='KZN01')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Shepstone Funeral Scheme',
            prefix='GFS',
            registration_no='REG-100',
            fsp_number='FSP-100',
            email='shepstone@example.com',
            phone='0390001111',
            debit_order_no='DO-100',
            account_no='620001111',
        )
        self.plan = Plan.objects.create(
            name='CNT FAMILY PLAN - (18 - 64) - R30 000',
            template_code='CNTFAM30K',
            scheme=self.scheme,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('180.00'),
            main_premium=Decimal('180.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('85.00'),
            admin_fee=Decimal('25.00'),
            scheme_fee=Decimal('15.00'),
            office_fee=Decimal('10.00'),
            manager_fee=Decimal('5.00'),
            agent_commission=Decimal('20.00'),
            waiting_period=6,
            lapse_period=2,
        )
        self.child_tier = PlanMemberTier.objects.create(
            plan=self.plan,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover=Decimal('15000.00'),
            premium=Decimal('25.00'),
            underwriter_cover=Decimal('15000.00'),
            underwriter_premium=Decimal('12.00'),
        )
        self.member = Member.objects.create(
            first_name='Sipho',
            last_name='Dlamini',
            id_number='9001015009087',
            gender='Male',
            date_of_birth=date(1990, 1, 1),
            phone_number='0821234567',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='GFS102',
            membership_number='GFS102',
            start_date=date(2026, 4, 1),
            cover_date=date(2026, 12, 1),
            payment_method='BANK_TRANSFER',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('180.00'),
        )
        self.sub_member = Member.objects.create(
            first_name='Thabo',
            last_name='Dlamini',
            id_number='9805055009085',
            gender='Male',
            date_of_birth=date(1998, 5, 5),
            phone_number='0827654321',
        )
        self.sub_policy = Policy.objects.create(
            member=self.sub_member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='GFS102-1',
            membership_number='GFS102-1',
            parent_policy=self.policy,
            start_date=date(2026, 4, 1),
            cover_date=date(2026, 12, 1),
            payment_method='BANK_TRANSFER',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('180.00'),
        )
        self.dependent = Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Junior',
            last_name='Dlamini',
            gender='Male',
            date_of_birth=date(2016, 6, 1),
        )

    def test_dependent_tier_rates_and_second_sheet_in_all_members_excel(self):
        response = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'export': 'excel',
        })
        self.assertEqual(response.status_code, 200)
        wb = load_workbook(io.BytesIO(response.content))
        self.assertIn('Plan Rates & Data Quality', wb.sheetnames)
        ws1 = wb['All Members Report']
        # Find Child row and confirm PlanMemberTier cover/UW rates are used
        child_rows = [
            row for row in ws1.iter_rows(min_row=6, values_only=True)
            if row[6] == 'Child' and row[7] == 'Junior'
        ]
        self.assertEqual(len(child_rows), 1)
        self.assertEqual(float(child_rows[0][23]), 15000.0)  # Cover Amount from PlanMemberTier
        self.assertEqual(float(child_rows[0][24]), 12.0)     # UW Premium from PlanMemberTier

    def test_lggs_25_column_schedule_export(self):
        response = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.id,
            'underwriter': 'Clientele',
            'export': 'lggs_excel',
        })
        self.assertEqual(response.status_code, 200)
        wb = load_workbook(io.BytesIO(response.content))
        ws = wb.active
        headers = [ws.cell(row=3, column=c).value for c in range(1, 26)]
        self.assertEqual(headers[0], 'Scheme Name')
        self.assertEqual(headers[-1], 'Notes')

    def test_paid_policies_batch_to_bordereau_and_reconciliation_flow(self):
        # Step 1: Submit pasted paid policies (1 matched base policy + 1 unmatched)
        post_resp = self.client.post(reverse('payments:paid_policies_input'), {
            'coverage_month': '2026-05',
            'payment_date': '2026-05-05',
            'payment_method': 'BANK_TRANSFER',
            'branch': self.branch.id,
            'policy_numbers': 'GFS102\nUNKNOWN999',
        })
        self.assertEqual(post_resp.status_code, 302)
        batch = PaidPolicyBatch.objects.latest('id')
        matched_entry = batch.entries.get(raw_policy_number='GFS102')
        unmatched_entry = batch.entries.get(raw_policy_number='UNKNOWN999')
        self.assertEqual(matched_entry.match_status, 'MATCHED')
        self.assertEqual(matched_entry.policies_covered_count, 2)  # GFS102 + GFS102-1
        self.assertEqual(unmatched_entry.match_status, 'UNMATCHED')

        # Apply matched entries to ledger
        apply_resp = self.client.post(reverse('payments:apply_paid_policy_batch', args=[batch.id]))
        self.assertEqual(apply_resp.status_code, 302)
        batch.refresh_from_db()
        self.assertEqual(batch.status, 'APPLIED')
        self.assertEqual(PaymentAllocation.objects.filter(policy=self.policy, coverage_month=date(2026, 5, 1)).count(), 1)

        # Step 2: Insurer Bordereau auto-expands GFS102-1 sub-policy
        bord_resp = self.client.get(reverse('reports:insurer_bordereau_report'), {
            'cover_month': '2026-05',
            'scheme': self.scheme.id,
        })
        self.assertEqual(bord_resp.status_code, 200)
        self.assertContains(bord_resp, 'GFS102')
        self.assertContains(bord_resp, 'GFS102-1')
        self.assertContains(bord_resp, 'Clientele')

        # Step 2 Excel export includes Underwriter Summary sheet
        bord_xl = self.client.get(reverse('reports:insurer_bordereau_report'), {
            'cover_month': '2026-05',
            'export': 'excel',
        })
        self.assertEqual(bord_xl.status_code, 200)
        wb = load_workbook(io.BytesIO(bord_xl.content))
        self.assertIn('Underwriter Summary', wb.sheetnames)

        # Step 3: Profit & Reconciliation Summary shows Unmatched = 1 and Margin %
        recon_resp = self.client.get(reverse('reports:reconciliation_summary_report'), {
            'cover_month': '2026-05',
            'scheme': self.scheme.id,
        })
        self.assertEqual(recon_resp.status_code, 200)
        self.assertContains(recon_resp, 'Shepstone Funeral Scheme')
        self.assertContains(recon_resp, 'Action needed in Step 1')

    def test_scheme_manager_cannot_view_bordereau_or_reconciliation(self):
        sm = get_user_model().objects.create_user(username='sm_only', password='password123')
        sm.assigned_schemes.add(self.scheme)
        grp, _ = Group.objects.get_or_create(name='Scheme Manager')
        sm.groups.add(grp)
        self.client.force_login(sm)

        self.assertEqual(self.client.get(reverse('reports:insurer_bordereau_report')).status_code, 403)
        self.assertEqual(self.client.get(reverse('reports:reconciliation_summary_report')).status_code, 403)

    def test_policy_lapse_check_and_beneficiary_save_fixes(self):
        Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount=Decimal('180.00'),
            date=date.today(),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
            created_by=self.user,
        )
        self.assertEqual(self.policy.check_lapse_risk(), 'none')
        self.assertTrue(update_policy_status(self.policy))
        self.assertEqual(calculate_outstanding_balance(self.policy), Decimal('0.00'))

        # Beneficiary save should extract DOB & gender cleanly without NameError
        ben = Beneficiary.objects.create(
            policy=self.policy,
            relationship_to_main_member='Spouse',
            first_name='Nomsa',
            last_name='Dlamini',
            id_number='9202020001081',
            share=100,
        )
        self.assertEqual(ben.date_of_birth, date(1992, 2, 2))
        self.assertEqual(ben.gender, 'F')


class AIBranchImportTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='branch_admin',
            password='password123',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(self.user)
        self.bank = Bank.objects.create(name='Standard Bank', branch_code='051001')
        self.branch = Branch.objects.create(name='Gauteng Branch', bank=self.bank, code='GP01')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Agape BS',
            prefix='ABS',
            registration_no='REG-200',
            fsp_number='FSP-200',
            email='agape@example.com',
            phone='0110002222',
            debit_order_no='DO-200',
            account_no='010002222',
        )
        self.plan = Plan.objects.create(
            name='CNT SINGLE MEMBER - (18 - 64) - R15 000 OM',
            scheme=self.scheme,
            underwriter='Old Mutual',
            premium=Decimal('65.00'),
            main_premium=Decimal('65.00'),
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('32.00'),
            admin_fee=Decimal('15.00'),
        )

    def test_popia_sample_redaction_strips_pii(self):
        samples = [{
            'Surname': 'Mokoena',
            'Full Names': 'Thandi',
            'ID Number': '8706270097086',
            'Cellphone': '0734838757',
            'Email': 'thandi@example.com',
            'Plan Name': 'CNT SINGLE MEMBER - (18 - 64) - R15 000 OM',
        }]
        redacted = redact_sample_rows(samples)
        self.assertEqual(redacted[0]['ID Number'], '<13_DIGIT_SA_ID>')
        self.assertEqual(redacted[0]['Cellphone'], '<PHONE_NUMBER>')
        self.assertEqual(redacted[0]['Email'], '<EMAIL>')
        self.assertEqual(redacted[0]['Surname'], '<REDACTED_TEXT>')
        self.assertIn('CNT SINGLE MEMBER', redacted[0]['Plan Name'])

    def test_multi_tab_excel_ai_branch_import_stage_edit_and_commit(self):
        # Build a miniature multi-tab LGGS-style Excel workbook
        wb = Workbook()
        ws_start = wb.active
        ws_start.title = 'Start Here'
        ws_start.append(['Guide'])

        ws_rates = wb.create_sheet('Old Mutual Rates')
        ws_rates.append(['Plan', 'Rate'])

        ws_scheme = wb.create_sheet('AgapeBS_LGGS')
        ws_scheme.append([
            'Scheme Name', 'Member Branch', 'Policy Number', 'Inception Date', 'Start Date',
            'Cover Date', 'Relationship Type', 'Surname', 'Full Names', 'Date Of Birth',
            'ID Number', 'Gender', 'Policy Status', 'Cellphone', 'Plan Name',
            'Underwriter Cover', 'Underwriter Premium',
        ])
        # Valid main member (8706270097086 passes SA Luhn)
        ws_scheme.append([
            'Agape BS', 'Head Office', 'ABS0001', '2026-07-01', '2026-07-01',
            '2026-10-01', 'Main member', 'Mokoena', 'Thandi', '1987-06-27',
            '8706270097086', 'Female', 'Active', '0734838757',
            'CNT SINGLE MEMBER - (18 - 64) - R15 000 OM', 15000, 32,
        ])
        # Linked sub-policy (-1)
        ws_scheme.append([
            'Agape BS', 'Head Office', 'ABS0001-1', '2026-07-01', '2026-07-01',
            '2026-10-01', 'Main member', 'Mokoena', 'Kabelo', '2001-11-25',
            '0111255172087', 'Male', 'Active', '0720899993',
            'CNT SINGLE MEMBER - (18 - 64) - R15 000 OM', 15000, 32,
        ])
        # Child dependent attached to ABS0001
        ws_scheme.append([
            'Agape BS', 'Head Office', 'ABS0001', '2026-07-01', '2026-07-01',
            '2026-10-01', 'Child', 'Mokoena', 'Lethabo', '2020-05-10',
            '', 'Male', 'Active', '', '', '', '',
        ])
        # Invalid ID row to test HTMX inline fix
        ws_scheme.append([
            'Agape BS', 'Head Office', 'ABS0002', '2026-07-01', '2026-07-01',
            '2026-10-01', 'Main member', 'Ndlovu', 'Sipho', '1985-03-15',
            '12345', 'Male', 'Active', '0821112222',
            'CNT SINGLE MEMBER - (18 - 64) - R15 000 OM', 15000, 32,
        ])

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        upload = SimpleUploadedFile(
            'master_test.xlsx',
            buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

        # Mock Gemini provider returning structured mapping
        mock_mapping = BranchColumnMapping(
            column_map={
                'scheme_name': 'Scheme Name',
                'member_branch': 'Member Branch',
                'policy_number': 'Policy Number',
                'inception_date': 'Inception Date',
                'start_date': 'Start Date',
                'cover_date': 'Cover Date',
                'relationship_type': 'Relationship Type',
                'last_name': 'Surname',
                'first_name': 'Full Names',
                'date_of_birth': 'Date Of Birth',
                'id_number': 'ID Number',
                'gender': 'Gender',
                'policy_status': 'Policy Status',
                'phone_number': 'Cellphone',
                'plan_name': 'Plan Name',
                'underwriter_cover': 'Underwriter Cover',
                'underwriter_premium': 'Underwriter Premium',
            },
            detected_scheme_name='Agape BS',
            notes='Mapped via Gemini 4 Hydrogen (Zero-PII)',
        )
        with patch('import_data.views.ai_branch_import.ai_map_branch_columns', return_value=(mock_mapping, 'gemini', 'gemini-4-hydrogen')):
            resp = self.client.post(reverse('import_data:branch_ai_import'), {
                'branch': self.branch.id,
                'ai_provider': 'gemini',
                'import_file': upload,
            })

        self.assertEqual(resp.status_code, 302)
        batch = BranchAIImportBatch.objects.latest('id')
        self.assertEqual(batch.ai_provider_used, 'gemini')
        self.assertEqual(batch.ai_model_used, 'gemini-4-hydrogen')
        self.assertTrue(batch.popia_zero_pii_mode)
        # Utility tabs skipped, only AgapeBS_LGGS imported
        self.assertEqual(batch.detected_sheets, ['AgapeBS_LGGS'])
        self.assertEqual(batch.total_rows, 4)
        self.assertEqual(batch.valid_rows, 3)
        self.assertEqual(batch.error_rows, 1)

        # Inline HTMX fix on the invalid ID row
        bad_row = batch.rows.get(policy_number='ABS0002')
        self.assertEqual(bad_row.validation_status, 'ERROR')
        htmx_resp = self.client.post(
            reverse('import_data:branch_ai_import_row_update', args=[bad_row.id]),
            {
                'include_in_import': 'on',
                'policy_number': 'ABS0002',
                'first_name': 'Sipho',
                'last_name': 'Ndlovu',
                'id_number': '8706270097086',
                'matched_plan': self.plan.id,
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(htmx_resp.status_code, 200)
        bad_row.refresh_from_db()
        self.assertEqual(bad_row.validation_status, 'OK')

        # Commit batch atomically into Branch
        commit_resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.id]), {
            'auto_create_schemes': 'on',
            'skip_errors': 'on',
        })
        self.assertEqual(commit_resp.status_code, 302)
        batch.refresh_from_db()
        self.assertEqual(batch.status, 'COMMITTED')
        self.assertEqual(batch.committed_policies, 3)
        self.assertEqual(batch.committed_dependents, 1)

        # Verify sub-policy parent_policy auto-linking
        base_pol = Policy.objects.get(membership_number='ABS0001')
        sub_pol = Policy.objects.get(membership_number='ABS0001-1')
        self.assertEqual(sub_pol.parent_policy, base_pol)
        self.assertEqual(base_pol.dependents.count(), 1)

    def test_update_ai_provider_settings_view(self):
        resp = self.client.post(reverse('settings:update_ai_provider_settings'), {
            'provider': 'gemini',
            'gemini_model': 'gemini-4-neon',
            'default_model': 'gpt-4o',
            'local_base_url': 'http://localhost:11434/v1',
            'local_model': 'llama3.1',
            'enable_ai_branch_import': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        s = AISettings.get_settings()
        self.assertEqual(s.provider, 'gemini')
        self.assertEqual(s.gemini_model, 'gemini-4-neon')
        self.assertTrue(s.enable_ai_branch_import)

    def test_branch_ai_import_page_renders_dropzone_and_scheme_filter(self):
        resp = self.client.get(reverse('import_data:branch_ai_import'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'ai-import-dropzone')
        self.assertContains(resp, 'DataTransfer')
        self.assertContains(resp, 'name="import_file"')
        self.assertContains(resp, 'data-branch-id=')
        self.assertNotContains(resp, 'Policy Bulk Registration')

    def test_legacy_bulk_policy_upload_redirects_to_ai_branch_importer(self):
        resp = self.client.get(reverse('import_data:bulk_policy_upload'))
        self.assertRedirects(resp, reverse('import_data:branch_ai_import'))
