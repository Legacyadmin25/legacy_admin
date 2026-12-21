import io
from datetime import date
from decimal import Decimal
from unittest.mock import PropertyMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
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

    def test_policy_amendments_template_download_and_upload_page(self):
        page = self.client.get(reverse('import_data:policy_amendments_import'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'amendments-dropzone')
        self.assertContains(page, 'DataTransfer')
        self.assertContains(page, 'Download Excel Template')

        dl = self.client.get(reverse('import_data:download_policy_amendments_template'))
        self.assertEqual(dl.status_code, 200)
        self.assertIn('spreadsheetml', dl['Content-Type'])
        wb = load_workbook(io.BytesIO(dl.content))
        self.assertIn('Amendments', wb.sheetnames)
        self.assertIn('Action Guide', wb.sheetnames)

    def test_bulk_policy_amendments_xlsx_actions_reprice_scope_and_log_without_duplicates(self):
        # Set up second plan (Family R40k) with Spouse & Child/Extended tiers, plus another scheme for isolation
        family_plan = Plan.objects.create(
            name='CNT FAMILY PLAN - (18 - 64) - R40 000',
            template_code='CNTFAM40K',
            scheme=self.scheme,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('240.00'),
            main_premium=Decimal('240.00'),
            main_cover=Decimal('40000.00'),
            main_uw_cover=Decimal('40000.00'),
            main_uw_premium=Decimal('110.00'),
            waiting_period=6,
            lapse_period=2,
        )
        PlanMemberTier.objects.create(
            plan=family_plan, user_type='Spouse', age_from=18, age_to=74,
            cover=Decimal('40000.00'), premium=Decimal('35.00'),
            underwriter_cover=Decimal('40000.00'), underwriter_premium=Decimal('15.00'),
        )
        PlanMemberTier.objects.create(
            plan=family_plan, user_type='Child', age_from=0, age_to=21,
            cover=Decimal('20000.00'), premium=Decimal('0.00'),
            underwriter_cover=Decimal('20000.00'), underwriter_premium=Decimal('0.00'),
        )
        PlanMemberTier.objects.create(
            plan=family_plan, user_type='Extended', age_from=21, age_to=74,
            cover=Decimal('15000.00'), premium=Decimal('45.00'),
            underwriter_cover=Decimal('15000.00'), underwriter_premium=Decimal('20.00'),
        )

        # Second branch/scheme policy to verify tenant scoping blocks cross-branch edits
        other_branch = Branch.objects.create(name='Cape Branch', bank=self.bank, code='WC99')
        other_scheme = Scheme.objects.create(
            branch=other_branch, name='Cape Scheme', prefix='CPS',
            registration_no='REG-CP', fsp_number='FSP-CP',
            email='cp@example.com', phone='0210001111', debit_order_no='DO-CP', account_no='62000999',
        )
        other_member = Member.objects.create(
            first_name='Cross', last_name='Tenant', id_number='8706270097086',
            gender='Female', date_of_birth=date(1987, 6, 27), phone_number='0830001111',
        )
        other_policy = Policy.objects.create(
            member=other_member, scheme=other_scheme, plan=self.plan,
            policy_number='CPS999', membership_number='CPS999',
            start_date=date(2026, 4, 1), cover_date=date(2026, 12, 1),
            payment_method='EFT', cover_amount=Decimal('30000.00'), premium_amount=Decimal('180.00'),
        )
        branch_owner_group, _ = Group.objects.get_or_create(name='Branch Owner')
        kzn_owner = get_user_model().objects.create_user(
            username='kzn_amend_owner', password='password123', branch=self.branch,
        )
        kzn_owner.groups.add(branch_owner_group)
        self.client.force_login(kzn_owner)

        # Build multi-action .xlsx workbook targeting self.policy (GFS102) + cross-tenant CPS999
        wb = Workbook()
        ws = wb.active
        ws.title = 'Amendments'
        headers = [
            'policy_number', 'action', 'effective_date', 'reason',
            'plan_code_or_name', 'underwriter_policy_number',
            'relationship', 'first_name', 'last_name', 'id_number', 'passport_number',
            'date_of_birth', 'gender', 'phone_number', 'email',
            'address_line_1', 'address_line_2', 'city', 'postal_code',
            'share_percent', 'payment_method', 'bank_name',
            'account_holder_name', 'account_number', 'branch_code', 'debit_day', 'status',
        ]
        ws.append(headers)
        # 1. CHANGE_PLAN (blank effective_date -> defaults to 1st of next month)
        ws.append(['GFS102', 'CHANGE_PLAN', '', 'Upgraded to R40k family', 'CNTFAM40K'] + [''] * 22)
        # 2. ADD_SPOUSE
        ws.append(['GFS102', 'ADD_SPOUSE', '', 'Added spouse', '', '', 'Spouse', 'Nomsa', 'Dlamini', '8706270097086'] + [''] * 17)
        # 3. ADD_DEPENDENT (Extended age ~25 -> +R45/mo)
        ws.append(['GFS102', 'ADD_DEPENDENT', '', 'Added extended brother', '', '', 'Extended Family', 'Bheki', 'Dlamini', '0111255172087'] + [''] * 17)
        # 4. REMOVE_DEPENDENT (Junior Dlamini existing Child from setUp)
        ws.append(['GFS102', 'REMOVE_DEPENDENT', '2026-12-01', 'Child removed', '', '', 'Child', 'Junior', 'Dlamini'] + [''] * 18)
        # 5. UPDATE_UW_POLICY_NO
        ws.append(['GFS102', 'UPDATE_UW_POLICY_NO', '2026-12-01', 'Insurer ref stamped', '', 'CL-2026-554433'] + [''] * 21)
        # 6. UPDATE_MEMBER
        ws.append(['GFS102', 'UPDATE_MEMBER', '2026-12-01', 'Updated cell and address', '', '', '', '', '', '', '', '', '', '0828887777', '', '99 Main Rd', '', 'Greytown', '3250'] + [''] * 8)
        # 7. REPLACE_BENEFICIARY
        ws.append(['GFS102', 'REPLACE_BENEFICIARY', '2026-12-01', 'Replaced beneficiary', '', '', 'Spouse', 'Nomsa', 'Dlamini', '', '', '', '', '', '', '', '', '', '', 100] + [''] * 7)
        # 8. UPDATE_PAYMENT
        ws.append(['GFS102', 'UPDATE_PAYMENT', '2027-01-01', 'Switched to FNB debit order', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', 'DEBIT_ORDER', 'FNB', 'S Dlamini', '62000123456', '250655', 25, ''])
        # 9. CANCEL then REINSTATE
        ws.append(['GFS102', 'CANCEL', '2026-12-15', 'Temp cancel'] + [''] * 23)
        ws.append(['GFS102', 'REINSTATE', '2026-12-20', 'Member paid arrears'] + [''] * 22 + ['active'])
        # 10. Cross-tenant policy must be rejected as Not Found in scope
        ws.append(['CPS999', 'UPDATE_UW_POLICY_NO', '', 'Should fail scope', '', 'CL-HACK'] + [''] * 21)

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        xlsx_upload = SimpleUploadedFile(
            'bulk_amendments.xlsx',
            buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

        resp_up = self.client.post(reverse('import_data:policy_amendments_import'), {'file': xlsx_upload})
        self.assertEqual(resp_up.status_code, 302)
        preview_url = resp_up['Location']

        # Preview shows Ready actions and Not Found for CPS999
        resp_prev = self.client.get(preview_url)
        self.assertEqual(resp_prev.status_code, 200)
        self.assertContains(resp_prev, 'CHANGE_PLAN')
        self.assertContains(resp_prev, 'CL-2026-554433')
        self.assertContains(resp_prev, '****3456')
        self.assertContains(resp_prev, 'Not Found')

        # Apply batch
        resp_apply = self.client.post(preview_url)
        self.assertRedirects(resp_apply, preview_url)

        self.policy.refresh_from_db()
        self.member.refresh_from_db()
        other_policy.refresh_from_db()

        self.assertEqual(self.policy.plan_id, family_plan.pk)
        # Base R240 + Spouse R35 + Extended R45 = R320.00
        self.assertEqual(self.policy.premium_amount, Decimal('320.00'))
        self.assertEqual(self.policy.underwriter_policy_number, 'CL-2026-554433')
        self.assertEqual(self.policy.payment_method, 'DEBIT_ORDER')
        self.assertEqual(self.policy.account_number, '62000123456')
        self.assertEqual(self.policy.status, 'active')
        self.assertEqual(self.member.spouse_first_name, 'Nomsa')
        self.assertEqual(self.member.phone_number, '0828887777')
        self.assertEqual(self.member.physical_address_city, 'Greytown')
        self.assertFalse(Dependent.objects.filter(policy=self.policy, first_name='Junior').exists())
        self.assertTrue(Dependent.objects.filter(policy=self.policy, first_name='Bheki', relationship='Extended Family').exists())
        self.assertEqual(Beneficiary.objects.filter(policy=self.policy, first_name='Nomsa').count(), 1)
        # Cross-tenant policy untouched
        self.assertEqual(other_policy.underwriter_policy_number, '')

        # Double POST on already-completed batch is a safe no-op
        from import_data.models import PolicyAmendmentRowLog
        log_count_before = PolicyAmendmentRowLog.objects.count()
        resp_repost = self.client.post(preview_url)
        self.assertRedirects(resp_repost, preview_url)
        self.assertEqual(PolicyAmendmentRowLog.objects.count(), log_count_before)

        # Amendments Report contains single non-duplicated entries + notes + masked bank account
        resp_rep = self.client.get(reverse('reports:amendments_report'), {'search': self.policy.membership_number})
        self.assertEqual(resp_rep.status_code, 200)
        self.assertContains(resp_rep, 'Plan Upgraded / Amended')
        self.assertContains(resp_rep, 'CL-2026-554433')
        self.assertContains(resp_rep, 'Member paid arrears')
        self.assertContains(resp_rep, '****3456')
        self.assertNotContains(resp_rep, '62000123456')
        self.assertNotContains(resp_rep, '__meta__')
        # Verify CANCEL/REINSTATE produced only Import Amendment entries (no duplicate Audit Update status rows)
        self.assertEqual(resp_rep.content.decode().count('Policy Status'), 2)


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

    def test_ai_branch_import_autocleans_apostrophes_smart_matches_plans_and_bulk_maps(self):
        # Create a live RMA3 Family R20k plan on self.scheme, plus a Master Template that should be ignored
        master_plan = Plan.objects.create(
            name='RMA3 FAMILY PLAN - (18 - 64) - R20 000',
            scheme=self.scheme,
            template_code='RMA3FAM1864R20K',
            plan_type_group='RMA3 FAMILY',
            underwriter='RAND MUTUAL ASSURANCE',
            is_master_template=True,
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('165.00'),
            premium=Decimal('241.00'),
            main_premium=Decimal('241.00'),
            main_age_from=18,
            main_age_to=64,
            is_active=True,
        )
        live_rma = Plan.objects.create(
            name='RMA3 FAMILY PLAN - (18 - 64) - R20 000',
            scheme=self.scheme,
            template_code='RMA3FAM1864R20K',
            plan_type_group='RMA3 FAMILY',
            underwriter='RAND MUTUAL ASSURANCE',
            is_master_template=False,
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('165.00'),
            premium=Decimal('241.00'),
            main_premium=Decimal('241.00'),
            main_age_from=18,
            main_age_to=64,
            is_active=True,
        )

        wb = Workbook()
        ws = wb.active
        ws.title = 'AgapeBS_LGGS'
        ws.append([
            'Scheme Name', 'Policy Number', 'Relationship Type', 'Surname',
            'Full Names', 'ID Number', 'Date Of Birth', 'Gender',
            'Cellphone', 'Plan Name',
        ])
        # Row 2: leading apostrophe on ID, Phone, Policy No + abbreviated RMA legacy plan name
        ws.append([
            'Agape BS', "'ABS1001", 'Main member', 'Mokoena',
            'Thandi', "'8706270097086", '', '',
            "'0821234567", 'RMA3 Family 20k',
        ])
        # Row 3: Dependent row with Excel-stripped leading '0' SA ID (504125100082 -> 0504125100082) & blank plan
        ws.append([
            'Agape BS', "'ABS1001", 'Child', 'Mokoena',
            'Lethabo', 504125100082, '', '',
            '', '',
        ])
        # Row 4 & 5: Custom legacy plan name requiring 1-click Bulk Plan Mapping
        ws.append([
            'Agape BS', 'ABS1002', 'Main member', 'Ndlovu',
            'Sipho', "'8706270097086", '', '',
            '825551234', 'Legacy Custom Gold',
        ])
        ws.append([
            'Agape BS', 'ABS1003', 'Main member', 'Zulu',
            'Nomsa', "'8706270097086", '', '',
            '0831112222', 'Legacy Custom Gold',
        ])

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        upload = SimpleUploadedFile(
            'legacy_dirty.xlsx',
            buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

        resp = self.client.post(reverse('import_data:branch_ai_import'), {
            'branch': self.branch.id,
            'default_scheme': self.scheme.id,
            'ai_provider': 'heuristic',
            'import_file': upload,
        })
        self.assertEqual(resp.status_code, 302)
        batch = BranchAIImportBatch.objects.latest('id')
        self.assertEqual(batch.total_rows, 4)
        self.assertEqual(batch.valid_rows, 4)
        self.assertEqual(batch.error_rows, 0)

        r_main = batch.rows.get(policy_number='ABS1001', relationship_type='Main member')
        self.assertEqual(r_main.id_number, '8706270097086')
        self.assertEqual(r_main.phone_number, '0821234567')
        self.assertEqual(r_main.date_of_birth, '1987-06-27')
        # Smart-matched live scheme plan (not the master template!)
        self.assertEqual(r_main.matched_plan_id, live_rma.pk)
        self.assertNotEqual(r_main.matched_plan_id, master_plan.pk)

        r_child = batch.rows.get(policy_number='ABS1001', relationship_type='Child')
        self.assertEqual(r_child.id_number, '0504125100082')
        self.assertEqual(r_child.date_of_birth, '2005-04-12')
        self.assertEqual(r_child.gender, 'Male')
        # Dependent automatically inherited main member's matched plan
        self.assertEqual(r_child.matched_plan_id, live_rma.pk)

        # Phone missing leading zero restored
        r_custom1 = batch.rows.get(policy_number='ABS1002')
        self.assertEqual(r_custom1.phone_number, '0825551234')
        self.assertIsNone(r_custom1.matched_plan)

        # Preview page groups both 'Legacy Custom Gold' rows together for 1-click Bulk Plan Mapping
        prev_resp = self.client.get(reverse('import_data:branch_ai_import_preview', args=[batch.id]))
        self.assertEqual(prev_resp.status_code, 200)
        self.assertContains(prev_resp, 'Legacy Custom Gold')
        self.assertContains(prev_resp, 'Apply Bulk Plan Mapping')

        bulk_resp = self.client.post(
            reverse('import_data:branch_ai_import_bulk_map_plans', args=[batch.id]),
            {
                'raw_plan_key_0': 'Legacy Custom Gold',
                'target_plan_0': str(self.plan.pk),
            },
            follow=True,
        )
        self.assertEqual(bulk_resp.status_code, 200)
        self.assertContains(bulk_resp, 'Bulk-mapped 2 row(s)')
        self.assertEqual(batch.rows.filter(matched_plan__isnull=True).count(), 0)
        self.assertEqual(batch.rows.get(policy_number='ABS1002').matched_plan_id, self.plan.pk)
        self.assertEqual(batch.rows.get(policy_number='ABS1003').matched_plan_id, self.plan.pk)

        # Test Auto-Clean button on a pre-existing dirty batch
        dirty_batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            source_type='xlsx',
            source_filename='preexisting_dirty.xlsx',
            created_by=self.user,
        )
        dirty_row = BranchAIImportRow.objects.create(
            batch=dirty_batch,
            sheet_name='Members',
            row_number=2,
            scheme_name='Agape BS',
            policy_number="'ABS2001",
            relationship_type='Main member',
            first_name='Bongani',
            last_name='Khumalo',
            id_number="'8706270097086",
            phone_number='821113333',
            plan_name='RMA3 Family 20k',
            validation_status='ERROR',
            validation_notes='Invalid SA ID',
            include_in_import=False,
        )
        clean_resp = self.client.post(
            reverse('import_data:branch_ai_import_autoclean', args=[dirty_batch.id]),
            follow=True,
        )
        self.assertEqual(clean_resp.status_code, 200)
        dirty_row.refresh_from_db()
        dirty_batch.refresh_from_db()
        self.assertEqual(dirty_row.policy_number, 'ABS2001')
        self.assertEqual(dirty_row.id_number, '8706270097086')
        self.assertEqual(dirty_row.phone_number, '0821113333')
        self.assertEqual(dirty_row.matched_plan_id, live_rma.pk)
        self.assertEqual(dirty_row.validation_status, 'OK')
        self.assertTrue(dirty_row.include_in_import)
        self.assertEqual(dirty_batch.valid_rows, 1)
        self.assertEqual(dirty_batch.error_rows, 0)

    def test_digipol_duplicate_exclusion_dob_fallback_scheme_scoping_and_rma_pricing(self):
        from settings_app.models import PlanMemberTier

        # Second scheme in the same branch whose plan must NEVER appear when targeting self.scheme
        other_scheme = Scheme.objects.create(
            branch=self.branch,
            name='Other Parlour Society',
            prefix='OPS',
            registration_no='REG-OPS',
            fsp_number='FSP-OPS',
            email='ops@example.com',
            phone='0110009999',
            debit_order_no='DO-OPS',
            account_no='010009999',
        )
        Plan.objects.create(
            name='OTHER SCHEME SECRET PLAN',
            scheme=other_scheme,
            premium=Decimal('99.00'),
            main_premium=Decimal('99.00'),
            main_cover=Decimal('10000.00'),
            is_master_template=False,
            is_active=True,
        )

        # Live RMA3 Single Member R20k plan with Extended Member age-band/cover options
        rma_single_20 = Plan.objects.create(
            name='RMA3 SINGLE MEMBER - (18 - 64) - R20 000',
            scheme=self.scheme,
            template_code='RMA3SM1864R20K',
            plan_type_group='RMA3 SINGLE MEMBERS',
            underwriter='RAND MUTUAL ASSURANCE',
            is_master_template=False,
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('69.00'),
            premium=Decimal('107.00'),
            main_premium=Decimal('107.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=8,
            dependent_min_age=0,
            dependent_max_age=85,
            is_active=True,
        )
        PlanMemberTier.objects.create(
            plan=rma_single_20, user_type='Extended', age_from=18, age_to=64,
            cover=Decimal('10000.00'), underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('42.00'), premium=Decimal('59.00'),
        )
        PlanMemberTier.objects.create(
            plan=rma_single_20, user_type='Extended', age_from=18, age_to=64,
            cover=Decimal('20000.00'), underwriter_cover=Decimal('20000.00'),
            underwriter_premium=Decimal('83.00'), premium=Decimal('116.00'),
        )

        wb = Workbook()
        ws = wb.active
        ws.title = 'Worksheet'
        ws.append([
            'Scheme Name', 'Policy Number', 'Relationship Type', 'Surname',
            'Full Names', 'ID Number', 'Date Of Birth', 'Gender',
            'Cellphone', 'Plan Name',
        ])
        # Policy 1: Main + duplicate Dependent + Spouse + Child (<=21) + Extended (>21, no ID, text DOB)
        ws.append([
            'Agape BS', 'ALBS000040', 'Main member', 'Chetty',
            'Moonsamy', '6002165198086', '', 'Male',
            '0821112222', 'CNT SINGLE MEMBER - (18 - 64) - R15 000 OM',
        ])
        ws.append([
            'Agape BS', 'ALBS000040', 'Dependent', 'Chetty',
            'Moonsamy', "'6002165198086", '', '',
            '', '',
        ])
        ws.append([
            'Agape BS', 'ALBS000040', 'Spouse', 'Chetty',
            'Nalini', '6205121100084', '12 May 1962', 'Female',
            '', '',
        ])
        ws.append([
            'Agape BS', 'ALBS000040', 'Dependent', 'Chetty',
            'Lethabo', '', '12 Aug 2015', 'Male',
            '', '',
        ])
        ws.append([
            'Agape BS', 'ALBS000040', 'Dependent', 'Chetty',
            'Minatchi', '', '12 Aug 1955', 'Female',
            '', '',
        ])
        # Policy 2: RMA3 Single Member R20k + Extended dependent aged 40 + bad ID row to test auto-check on fix
        ws.append([
            'Agape BS', 'ALBS000050', 'Main member', 'Tshabalala',
            'Thabo', '8706270097086', '', 'Male',
            '0834445555', 'RMA3 SINGLE MEMBER - (18 - 64) - R20 000',
        ])
        ws.append([
            'Agape BS', 'ALBS000050', 'Dependent', 'Tshabalala',
            'Gogo', '', '1986-06-15', 'Female',
            '', '',
        ])
        ws.append([
            'Agape BS', 'ALBS000051', 'Main member', 'Dlamini',
            'Sbusiso', '12345', '1990-01-01', 'Male',
            '0841112222', 'CNT SINGLE MEMBER - (18 - 64) - R15 000 OM',
        ])

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        upload = SimpleUploadedFile(
            'albs_digipol_test.xlsx',
            buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

        resp = self.client.post(reverse('import_data:branch_ai_import'), {
            'branch': self.branch.id,
            'default_scheme': self.scheme.id,
            'ai_provider': 'heuristic',
            'import_file': upload,
        })
        self.assertEqual(resp.status_code, 302)
        batch = BranchAIImportBatch.objects.latest('id')

        # 1. Duplicate Main Member row is auto-excluded
        dupe_row = batch.rows.get(policy_number='ALBS000040', first_name='Moonsamy', validation_status='WARNING')
        self.assertFalse(dupe_row.include_in_import)
        self.assertIn('Auto-excluded', dupe_row.validation_notes)

        # 2. Age-based classification & text DOB pull-through for dependents without IDs
        spouse_row = batch.rows.get(policy_number='ALBS000040', first_name='Nalini')
        self.assertEqual(spouse_row.relationship_type, 'Spouse')
        self.assertEqual(spouse_row.date_of_birth, '1962-05-12')

        child_row = batch.rows.get(policy_number='ALBS000040', first_name='Lethabo')
        self.assertEqual(child_row.relationship_type, 'Child')
        self.assertEqual(child_row.date_of_birth, '2015-08-12')
        self.assertEqual(child_row.validation_status, 'OK')

        ext_no_id_row = batch.rows.get(policy_number='ALBS000040', first_name='Minatchi')
        self.assertEqual(ext_no_id_row.relationship_type, 'Extended Family')
        self.assertEqual(ext_no_id_row.date_of_birth, '1955-08-12')
        self.assertEqual(ext_no_id_row.validation_status, 'OK')

        # 3. Preview strictly shows scheme-specific plans (never other schemes) and exposes RMA cover options
        prev_resp = self.client.get(reverse('import_data:branch_ai_import_preview', args=[batch.id]))
        self.assertEqual(prev_resp.status_code, 200)
        prev_html = prev_resp.content.decode('utf-8')
        self.assertNotIn('OTHER SCHEME SECRET PLAN', prev_html)
        self.assertIn('1 duplicate Main Member row(s) auto-excluded', prev_html)
        self.assertIn('R20000 (+R116.00/mo)', prev_html)

        # 4. Choose R20,000 cover option for RMA Extended Family dependent via inline update
        gogo_row = batch.rows.get(policy_number='ALBS000050', first_name='Gogo')
        self.assertEqual(gogo_row.relationship_type, 'Extended Family')
        upd_gogo = self.client.post(
            reverse('import_data:branch_ai_import_row_update', args=[gogo_row.pk]),
            {
                'include_in_import': 'on',
                'policy_number': 'ALBS000050',
                'relationship_type': 'Extended Family',
                'first_name': 'Gogo',
                'last_name': 'Tshabalala',
                'id_number': '',
                'date_of_birth': '1986-06-15',
                'matched_plan': rma_single_20.pk,
                'underwriter_cover': '20000.00',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(upd_gogo.status_code, 200)
        gogo_row.refresh_from_db()
        self.assertEqual(gogo_row.underwriter_cover, Decimal('20000.00'))
        self.assertEqual(gogo_row.retail_premium, Decimal('116.00'))

        # 5. Fixing an ERROR row inline auto-checks include_in_import=True even if checkbox wasn't ticked before
        bad_row = batch.rows.get(policy_number='ALBS000051')
        self.assertFalse(bad_row.include_in_import)
        upd_bad = self.client.post(
            reverse('import_data:branch_ai_import_row_update', args=[bad_row.pk]),
            {
                'policy_number': 'ALBS000051',
                'relationship_type': 'Main member',
                'first_name': 'Sbusiso',
                'last_name': 'Dlamini',
                'id_number': '9001015009086',
                'date_of_birth': '1990-01-01',
                'matched_plan': self.plan.pk,
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(upd_bad.status_code, 200)
        bad_row.refresh_from_db()
        self.assertEqual(bad_row.validation_status, 'OK')
        self.assertTrue(bad_row.include_in_import)

        # 6. Commit batch: verify no duplicate Main Member dependent, Spouse saved on Member, Child & Extended DOBs, and RMA total premium
        commit_resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.id]), {
            'skip_errors': 'on',
        })
        self.assertEqual(commit_resp.status_code, 302)

        pol1 = Policy.objects.get(membership_number='ALBS000040')
        self.assertEqual(pol1.member.first_name, 'Moonsamy')
        self.assertEqual(pol1.member.spouse_first_name, 'Nalini')
        self.assertEqual(pol1.member.spouse_date_of_birth, date(1962, 5, 12))
        self.assertFalse(pol1.dependents.filter(first_name='Moonsamy').exists())
        self.assertEqual(pol1.dependents.count(), 2)
        self.assertEqual(pol1.dependents.get(first_name='Lethabo').relationship, 'Child')
        self.assertEqual(pol1.dependents.get(first_name='Lethabo').date_of_birth, date(2015, 8, 12))
        self.assertEqual(pol1.dependents.get(first_name='Minatchi').relationship, 'Extended Family')
        self.assertEqual(pol1.dependents.get(first_name='Minatchi').date_of_birth, date(1955, 8, 12))

        pol2 = Policy.objects.get(membership_number='ALBS000050')
        gogo_dep = pol2.dependents.get(first_name='Gogo')
        self.assertEqual(gogo_dep.relationship, 'Extended Family')
        self.assertEqual(gogo_dep.cover_amount, Decimal('20000.00'))
        self.assertEqual(gogo_dep.premium_amount, Decimal('116.00'))
        self.assertEqual(pol2.premium_amount, Decimal('223.00'))

    def test_branch_ai_import_staging_inline_edit_uncheck_and_row_delete(self):
        from django.utils import timezone
        from import_data.models import BranchAIImportBatch, BranchAIImportRow

        self.client.force_login(self.user)
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='staging_edit_test.xlsx',
            status='STAGED',
            total_rows=3,
            valid_rows=3,
        )
        r_main = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='STG001',
            relationship_type='Main member',
            first_name='John',
            last_name='Ndlovu',
            id_number='9001015009086',
            date_of_birth='1990-01-01',
            gender='Male',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
        )
        r_dep = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='STG001',
            relationship_type='Dependent',
            first_name='Mary',
            last_name='Ndlovu',
            id_number='',
            date_of_birth='2012-03-04',
            gender='Female',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
        )
        r_remove = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=4,
            scheme_name=self.scheme.name,
            policy_number='STG002',
            relationship_type='Main member',
            first_name='Temp',
            last_name='Row',
            id_number='8505055009086',
            date_of_birth='1985-05-05',
            gender='Male',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
        )

        # 1. Preview renders hx-include on row Save form and delete action
        prev_resp = self.client.get(reverse('import_data:branch_ai_import_preview', args=[batch.pk]))
        self.assertEqual(prev_resp.status_code, 200)
        prev_html = prev_resp.content.decode('utf-8')
        self.assertIn(f'hx-include="#ai-row-{r_dep.pk} input, #ai-row-{r_dep.pk} select"', prev_html)
        self.assertIn(reverse('import_data:branch_ai_import_row_delete', args=[r_dep.pk]), prev_html)

        # 2. HTMX edit updates fields, syncs DOB/gender from new valid SA ID, and honors unchecked Inc box
        def make_sa_id(yymmdd, gender_seq):
            prefix12 = f"{yymmdd}{gender_seq:04d}08"
            total = 0
            for idx, ch in enumerate(prefix12):
                d = int(ch)
                if idx % 2 == 1:
                    d *= 2
                    if d > 9:
                        d -= 9
                total += d
            check = (10 - (total % 10)) % 10
            return f"{prefix12}{check}"

        new_sa_id = make_sa_id('880910', 1500)  # 1988-09-10 Female
        upd_resp = self.client.post(
            reverse('import_data:branch_ai_import_row_update', args=[r_dep.pk]),
            {
                'row_edit_submitted': '1',
                'scheme_name': 'Updated Scheme Label',
                'policy_number': 'STG001',
                'relationship_type': 'Extended Family',
                'first_name': 'Mary-Ann',
                'last_name': 'Zulu',
                'id_number': new_sa_id,
                'date_of_birth': '2012-03-04',
                'matched_plan': str(self.plan.pk),
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(upd_resp.status_code, 200)
        upd_html = upd_resp.content.decode('utf-8')
        self.assertIn('id="kpi-total" hx-swap-oob="true"', upd_html)
        self.assertIn('id="excluded-rows-count" hx-swap-oob="true">1</span>', upd_html)

        r_dep.refresh_from_db()
        self.assertEqual(r_dep.scheme_name, 'Updated Scheme Label')
        self.assertEqual(r_dep.relationship_type, 'Extended Family')
        self.assertEqual(r_dep.first_name, 'Mary-Ann')
        self.assertEqual(r_dep.last_name, 'Zulu')
        self.assertEqual(r_dep.id_number, new_sa_id)
        self.assertEqual(r_dep.date_of_birth, '1988-09-10')
        self.assertEqual(r_dep.gender, 'Female')
        self.assertFalse(r_dep.include_in_import)

        # 3. HTMX delete single staged row removes it and updates counters
        del_resp = self.client.post(
            reverse('import_data:branch_ai_import_row_delete', args=[r_remove.pk]),
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(BranchAIImportRow.objects.filter(pk=r_remove.pk).exists())
        batch.refresh_from_db()
        self.assertEqual(batch.total_rows, 2)
        del_html = del_resp.content.decode('utf-8')
        self.assertIn('id="kpi-total" hx-swap-oob="true">2</span>', del_html)

        # 4. Bulk remove excluded rows deletes only include_in_import=False rows
        bulk_del_resp = self.client.post(
            reverse('import_data:branch_ai_import_delete_excluded', args=[batch.pk]),
        )
        self.assertEqual(bulk_del_resp.status_code, 302)
        self.assertFalse(BranchAIImportRow.objects.filter(pk=r_dep.pk).exists())
        self.assertTrue(BranchAIImportRow.objects.filter(pk=r_main.pk).exists())
        batch.refresh_from_db()
        self.assertEqual(batch.total_rows, 1)

    def test_branch_ai_import_row_update_refreshes_cover_when_plan_changes(self):
        from import_data.models import BranchAIImportBatch, BranchAIImportRow
        from schemes.models import PlanTier

        self.client.force_login(self.user)
        plan_r10k = Plan.objects.create(
            name='Plan R10k',
            scheme=self.scheme,
            premium=Decimal('150.00'),
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('90.00'),
            is_active=True,
        )
        plan_r30k = Plan.objects.create(
            name='Plan R30k',
            scheme=self.scheme,
            premium=Decimal('420.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('260.00'),
            is_active=True,
        )
        PlanTier.objects.create(
            plan=plan_r30k,
            user_type='child',
            age_from=0,
            age_to=21,
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('0.00'),
        )

        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='plan_cover_refresh.xlsx',
            status='STAGED',
        )
        r_main = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='COV001',
            relationship_type='Main member',
            first_name='Alice',
            last_name='Naidoo',
            id_number='8001015009087',
            date_of_birth='1980-01-01',
            gender='Female',
            plan_name=plan_r10k.name,
            matched_plan=plan_r10k,
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('90.00'),
            retail_premium=Decimal('150.00'),
            validation_status='OK',
            include_in_import=True,
        )
        r_child = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='COV001',
            relationship_type='Child',
            first_name='Liam',
            last_name='Naidoo',
            id_number='1501015009087',
            date_of_birth='2015-01-01',
            gender='Male',
            plan_name=plan_r10k.name,
            matched_plan=plan_r10k,
            underwriter_cover=Decimal('5000.00'),
            underwriter_premium=Decimal('0.00'),
            retail_premium=Decimal('0.00'),
            validation_status='OK',
            include_in_import=True,
        )
        r_unmatched = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=4,
            scheme_name=self.scheme.name,
            policy_number='COV002',
            relationship_type='Main member',
            first_name='Bob',
            last_name='Govender',
            id_number='7901015009087',
            date_of_birth='1979-01-01',
            gender='Male',
            plan_name='Legacy Plan',
            matched_plan=None,
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('90.00'),
            retail_premium=Decimal('150.00'),
            validation_status='WARNING',
            include_in_import=True,
        )

        # 1. Inline HTMX save switching Main member plan to Plan R30k (even with stale cover in POST)
        resp_main = self.client.post(
            reverse('import_data:branch_ai_import_row_update', args=[r_main.pk]),
            {
                'row_edit_submitted': '1',
                'include_in_import': 'on',
                'policy_number': 'COV001',
                'relationship_type': 'Main member',
                'first_name': 'Alice',
                'last_name': 'Naidoo',
                'id_number': '8001015009087',
                'date_of_birth': '1980-01-01',
                'matched_plan': str(plan_r30k.pk),
                'underwriter_cover': '10000.00',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp_main.status_code, 200)
        self.assertContains(resp_main, 'R30000')
        r_main.refresh_from_db()
        self.assertEqual(r_main.underwriter_cover, Decimal('30000.00'))
        self.assertEqual(r_main.underwriter_premium, Decimal('260.00'))
        self.assertEqual(r_main.retail_premium, Decimal('420.00'))

        # 2. Inline HTMX save switching Child row plan to Plan R30k updates child cover tier
        resp_child = self.client.post(
            reverse('import_data:branch_ai_import_row_update', args=[r_child.pk]),
            {
                'row_edit_submitted': '1',
                'include_in_import': 'on',
                'policy_number': 'COV001',
                'relationship_type': 'Child',
                'first_name': 'Liam',
                'last_name': 'Naidoo',
                'id_number': '1501015009087',
                'date_of_birth': '2015-01-01',
                'matched_plan': str(plan_r30k.pk),
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp_child.status_code, 200)
        r_child.refresh_from_db()
        self.assertEqual(r_child.underwriter_cover, Decimal('15000.00'))

        # 3. Bulk Map Plans switching unmatched row with stale 10000 cover refreshes to Plan R30k
        resp_bulk = self.client.post(
            reverse('import_data:branch_ai_import_bulk_map_plans', args=[batch.pk]),
            {
                'raw_plan_key_0': 'Legacy Plan',
                'target_plan_0': str(plan_r30k.pk),
            },
            follow=True,
        )
        self.assertEqual(resp_bulk.status_code, 200)
        r_unmatched.refresh_from_db()
        self.assertEqual(r_unmatched.matched_plan_id, plan_r30k.pk)
        self.assertEqual(r_unmatched.underwriter_cover, Decimal('30000.00'))
        self.assertEqual(r_unmatched.retail_premium, Decimal('420.00'))

    def test_branch_ai_import_commit_assigns_main_cover_for_included_extended_and_statutory_child(self):
        from django.utils import timezone
        from import_data.models import BranchAIImportBatch, BranchAIImportRow

        member9_plan = Plan.objects.create(
            name='CNT MEMBER + 9 PLAN - (18 - 64) - R30 000',
            template_code='CNT_M9_IMP',
            scheme=self.scheme,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('495.00'),
            main_premium=Decimal('495.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('300.00'),
            spouses_allowed=0,
            children_allowed=6,
            extended_allowed=9,
            dependent_min_age=0,
            dependent_max_age=99,
            is_active=True,
        )

        self.client.force_login(self.user)
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='member9_included_ext.xlsx',
            status='STAGED',
            total_rows=3,
            valid_rows=3,
        )
        BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='RAPH181',
            relationship_type='Main member',
            first_name='Tshumisano',
            last_name='Raphunga',
            id_number='8501015009086',
            date_of_birth='1985-01-01',
            gender='Male',
            plan_name=member9_plan.name,
            matched_plan=member9_plan,
            underwriter_cover=Decimal('30000.00'),
            retail_premium=Decimal('495.00'),
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
        )
        BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='RAPH181',
            relationship_type='Extended Family',
            first_name='Shumani',
            last_name='Raphunga',
            id_number='7907230000081',
            date_of_birth='1979-07-23',
            gender='Female',
            plan_name=member9_plan.name,
            matched_plan=member9_plan,
            underwriter_cover=None,
            retail_premium=None,
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
        )
        today_str = timezone.now().date().isoformat()
        BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=4,
            scheme_name=self.scheme.name,
            policy_number='RAPH181',
            relationship_type='Child',
            first_name='Ondwela',
            last_name='Raphunga',
            id_number='',
            date_of_birth=today_str,
            gender='Female',
            plan_name=member9_plan.name,
            matched_plan=member9_plan,
            underwriter_cover=None,
            retail_premium=None,
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
        )

        commit_resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.pk]), {
            'skip_errors': 'on',
        })
        self.assertEqual(commit_resp.status_code, 302)

        pol = Policy.objects.get(membership_number='RAPH181')
        ext_dep = pol.dependents.get(first_name='Shumani')
        child_dep = pol.dependents.get(first_name='Ondwela')
        self.assertEqual(ext_dep.relationship, 'Extended Family')
        self.assertEqual(ext_dep.cover_amount, Decimal('30000.00'))
        self.assertEqual(ext_dep.premium_amount, Decimal('0.00'))
        self.assertEqual(child_dep.relationship, 'Child')
        self.assertEqual(child_dep.cover_amount, Decimal('3750.00'))
        self.assertEqual(child_dep.premium_amount, Decimal('0.00'))

    def test_ai_branch_import_commit_saves_spouse_passport_number(self):
        self.client.force_login(self.user)
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='spouse_passport.xlsx',
            status='STAGED',
            total_rows=2,
            valid_rows=2,
        )
        BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='SPPASS001',
            relationship_type='Main member',
            first_name='Sipho',
            last_name='Ndlovu',
            id_number='8501015009086',
            date_of_birth='1985-01-01',
            gender='Male',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            underwriter_cover=Decimal('15000.00'),
            retail_premium=Decimal('150.00'),
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
        )
        BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='SPPASS001',
            relationship_type='Spouse',
            first_name='Elena',
            last_name='Ndlovu',
            id_number='',
            passport_number='P9988776',
            date_of_birth='1989-04-12',
            gender='Female',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            underwriter_cover=Decimal('15000.00'),
            retail_premium=Decimal('0.00'),
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
        )

        commit_resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.pk]), {
            'skip_errors': 'on',
        })
        self.assertEqual(commit_resp.status_code, 302)

        pol = Policy.objects.get(membership_number='SPPASS001')
        self.assertEqual(pol.payment_method, 'EFT')
        self.assertTrue(pol.eft_agreed)
        self.assertEqual(pol.member.spouse_first_name, 'Elena')
        self.assertEqual(pol.member.spouse_last_name, 'Ndlovu')
        self.assertEqual(pol.member.spouse_passport_number, 'P9988776')
        self.assertEqual(pol.member.spouse_date_of_birth, date(1989, 4, 12))
        self.assertEqual(pol.member.spouse_gender, 'Female')

    def test_ai_branch_import_uses_selected_default_scheme_and_avoids_duplicate_scheme(self):
        from openpyxl import Workbook
        from schemes.models import Scheme

        self.client.force_login(self.user)
        initial_scheme_count = Scheme.objects.count()

        wb = Workbook()
        ws = wb.active
        ws.title = 'Different Sheet Name'
        ws.append(['Scheme', 'Policy No', 'Relationship', 'Name', 'Surname', 'ID No', 'Plan'])
        ws.append(['Raph Funeral Services', 'NOSDUP001', 'Main member', 'Dineo', 'Mokoena', '8501015009086', self.plan.name])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        upload = SimpleUploadedFile(
            'selected_scheme.xlsx',
            buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp = self.client.post(reverse('import_data:branch_ai_import'), {
            'branch': self.branch.id,
            'default_scheme': self.scheme.id,
            'ai_provider': 'heuristic',
            'import_file': upload,
        })
        self.assertEqual(resp.status_code, 302)
        batch = BranchAIImportBatch.objects.latest('id')
        row = batch.rows.get(policy_number='NOSDUP001')
        # Selected default_scheme overrides differing spreadsheet Scheme column
        self.assertEqual(row.scheme_name, self.scheme.name)

        # Even if auto_create_schemes is accidentally posted 'on', committing into selected scheme creates 0 new schemes
        commit_resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.pk]), {
            'commit_scheme_id': str(self.scheme.id),
            'auto_create_schemes': 'on',
            'skip_errors': 'on',
        })
        self.assertEqual(commit_resp.status_code, 302)
        self.assertEqual(Scheme.objects.count(), initial_scheme_count)
        self.assertFalse(Scheme.objects.filter(name='Raph Funeral Services').exists())
        pol = Policy.objects.get(membership_number='NOSDUP001')
        self.assertEqual(pol.scheme_id, self.scheme.id)

    def test_gemini_structured_call_sets_low_minimal_thinking_and_fails_over_on_timeout(self):
        from types import SimpleNamespace
        from settings_app.utils.ai_providers import BranchColumnMapping, _call_gemini_structured

        calls = []

        class FakeInteractions:
            def create(self, **kwargs):
                calls.append(kwargs)
                if kwargs['model'] == 'gemini-4-hydrogen':
                    raise TimeoutError('Request timed out. This is a client-side timeout.')
                return SimpleNamespace(
                    output_text='{"column_map": {"policy_number": "Policy No"}, "detected_scheme_name": "Test", "notes": "ok"}'
                )

        class FakeClient:
            def __init__(self, **kwargs):
                self.http_options = kwargs.get('http_options')
                self.interactions = FakeInteractions()

        fake_genai = SimpleNamespace(Client=FakeClient)
        cfg = {'gemini_api_key': 'fake-key', 'gemini_model': 'gemini-4-hydrogen'}
        with patch.dict('sys.modules', {'google': SimpleNamespace(genai=fake_genai), 'google.genai': fake_genai}):
            # Non-fast mode tries gemini-4-hydrogen (low thinking) first, times out, fails over to gemini-3.5-flash-lite (minimal)
            res = _call_gemini_structured('prompt', BranchColumnMapping, cfg, 'sys', timeout_seconds=45.0, fast_mode=False)

        self.assertEqual(res.column_map, {'policy_number': 'Policy No'})
        self.assertEqual(cfg['_resolved_gemini_model'], 'gemini-3.5-flash-lite')
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['model'], 'gemini-4-hydrogen')
        self.assertEqual(calls[0]['generation_config'], {'thinking_level': 'low'})
        self.assertEqual(calls[0]['timeout'], 45.0)
        self.assertEqual(calls[1]['model'], 'gemini-3.5-flash-lite')
        self.assertEqual(calls[1]['generation_config'], {'thinking_level': 'minimal'})

    def test_gemini_structured_call_fails_over_from_free_tier_429_to_free_tier_flash(self):
        from types import SimpleNamespace
        from settings_app.models import AISettings
        from settings_app.utils.ai_providers import BranchColumnMapping, _call_gemini_structured, ai_map_branch_columns

        # 1. With primary=gemini-4-hydrogen, gemini-4-neon is skipped and 429s fail over to gemini-3.8-flash
        calls_a = []

        class FakeInteractionsA:
            def create(self, **kwargs):
                calls_a.append(kwargs)
                if kwargs['model'] in ('gemini-3.5-flash-lite', 'gemini-4-hydrogen'):
                    raise RuntimeError("Error code: 429 - {'error': {'message': 'Rate limit exceeded', 'code': 'too_many_requests'}}")
                return SimpleNamespace(
                    output_text='{"column_map": {"policy_number": "Policy No"}, "detected_scheme_name": "Test", "notes": "ok"}'
                )

        class FakeClientA:
            def __init__(self, **kwargs):
                self.interactions = FakeInteractionsA()

        cfg_a = {'gemini_api_key': 'fake-key', 'gemini_model': 'gemini-4-hydrogen'}
        with patch.dict('sys.modules', {'google': SimpleNamespace(genai=SimpleNamespace(Client=FakeClientA)), 'google.genai': SimpleNamespace(Client=FakeClientA)}):
            res_a = _call_gemini_structured('prompt', BranchColumnMapping, cfg_a, 'sys', fast_mode=True)

        attempted_a = [c['model'] for c in calls_a]
        self.assertNotIn('gemini-4-neon', attempted_a)
        self.assertEqual(attempted_a, ['gemini-3.5-flash-lite', 'gemini-4-hydrogen', 'gemini-3.8-flash'])
        self.assertEqual(cfg_a['_resolved_gemini_model'], 'gemini-3.8-flash')
        self.assertEqual(calls_a[2]['generation_config'], {'thinking_level': 'low'})
        self.assertEqual(res_a.column_map, {'policy_number': 'Policy No'})

        # 2. If primary=gemini-4-neon hits Free Tier limit 0, fail over to gemini-3.5-flash-lite
        calls_b = []

        class FakeInteractionsB:
            def create(self, **kwargs):
                calls_b.append(kwargs)
                if kwargs['model'] == 'gemini-4-neon':
                    raise RuntimeError(
                        "Error code: 429 - {'error': {'message': 'Rate limit exceeded for model gemini-4-neon (limit: 0 input tokens per minute on Free Tier).', 'code': 'too_many_requests'}}"
                    )
                return SimpleNamespace(
                    output_text='{"column_map": {"policy_number": "Policy No"}, "detected_scheme_name": "Test", "notes": "ok"}'
                )

        class FakeClientB:
            def __init__(self, **kwargs):
                self.interactions = FakeInteractionsB()

        cfg_b = {'gemini_api_key': 'fake-key', 'gemini_model': 'gemini-4-neon'}
        with patch.dict('sys.modules', {'google': SimpleNamespace(genai=SimpleNamespace(Client=FakeClientB)), 'google.genai': SimpleNamespace(Client=FakeClientB)}):
            res_b = _call_gemini_structured('prompt', BranchColumnMapping, cfg_b, 'sys', fast_mode=False)

        self.assertEqual([c['model'] for c in calls_b], ['gemini-4-neon', 'gemini-3.5-flash-lite'])
        self.assertEqual(cfg_b['_resolved_gemini_model'], 'gemini-3.5-flash-lite')
        self.assertEqual(res_b.column_map, {'policy_number': 'Policy No'})

        # 3. If all models return 429, ai_map_branch_columns returns heuristic mapping with clean rate-limit note
        class FakeInteractionsAll429:
            def create(self, **kwargs):
                raise RuntimeError("Error code: 429 - {'error': {'message': 'Rate limit exceeded', 'code': 'too_many_requests'}}")

        class FakeClientAll429:
            def __init__(self, **kwargs):
                self.interactions = FakeInteractionsAll429()

        ai_cfg = AISettings.get_settings()
        ai_cfg.provider = 'gemini'
        ai_cfg.gemini_model = 'gemini-4-hydrogen'
        ai_cfg.save()
        with patch.dict('os.environ', {'GEMINI_API_KEY': 'fake-key'}), \
             patch.dict('sys.modules', {'google': SimpleNamespace(genai=SimpleNamespace(Client=FakeClientAll429)), 'google.genai': SimpleNamespace(Client=FakeClientAll429)}):
            mapping, prov, model_used = ai_map_branch_columns(['Policy Number', 'Surname'], [], [], sheet_name='Test')

        self.assertEqual(prov, 'heuristic')
        self.assertEqual(model_used, 'rule-based-fallback')
        self.assertIn('rate limit reached on your API key', mapping.notes)
        self.assertNotIn('too_many_requests', mapping.notes)

    def test_ai_branch_import_bypass_id_errors_button_and_unchecked_skip_errors(self):
        self.client.force_login(self.user)

        # Batch A: Using 1-click "Bypass ID Errors" button
        batch_a = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='bad_ids_bypass_btn.xlsx',
            status='STAGED',
            total_rows=3,
            valid_rows=0,
            error_rows=3,
        )
        r_bad_main = BranchAIImportRow.objects.create(
            batch=batch_a,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='BYPASS001',
            relationship_type='Main member',
            first_name='Pule',
            last_name='Ndlovu',
            id_number='9001015009081',  # bad Luhn checksum
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='ERROR',
            validation_notes='Invalid SA ID checksum',
            include_in_import=False,
        )
        r_bad_dep = BranchAIImportRow.objects.create(
            batch=batch_a,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='BYPASS001',
            relationship_type='Child',
            first_name='Lethabo',
            last_name='Ndlovu',
            id_number='1501015009081',  # bad checksum
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='ERROR',
            validation_notes='Invalid SA ID checksum',
            include_in_import=False,
        )
        r_no_pol = BranchAIImportRow.objects.create(
            batch=batch_a,
            sheet_name='Sheet1',
            row_number=4,
            scheme_name=self.scheme.name,
            policy_number='',
            relationship_type='Main member',
            first_name='Missing',
            last_name='Policy',
            id_number='9001015009081',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='ERROR',
            validation_notes='Missing Policy Number',
            include_in_import=False,
        )

        # Preview shows Bypass ID Errors button
        prev = self.client.get(reverse('import_data:branch_ai_import_preview', args=[batch_a.pk]))
        self.assertContains(prev, 'Bypass ID Errors (3)')

        bypass_resp = self.client.post(reverse('import_data:branch_ai_import_bypass_id_errors', args=[batch_a.pk]))
        self.assertEqual(bypass_resp.status_code, 302)
        r_bad_main.refresh_from_db()
        r_bad_dep.refresh_from_db()
        r_no_pol.refresh_from_db()
        self.assertEqual(r_bad_main.validation_status, 'WARNING')
        self.assertTrue(r_bad_main.include_in_import)
        self.assertTrue(r_bad_main.validation_notes.startswith('ID Bypassed:'))
        self.assertTrue(r_bad_dep.include_in_import)
        self.assertFalse(r_no_pol.include_in_import)

        commit_a = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch_a.pk]), {
            'commit_options_submitted': '1',
            'commit_scheme_id': str(self.scheme.pk),
            'skip_errors': 'on',
        })
        self.assertEqual(commit_a.status_code, 302)
        pol_a = Policy.objects.get(membership_number='BYPASS001')
        self.assertIn('ID bypass', pol_a.servicing_notes)
        self.assertEqual(pol_a.dependents.count(), 1)

        # Batch B: Unchecking "Skip rows with Errors" at commit time directly imports ERROR rows
        batch_b = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='bad_ids_uncheck_skip.xlsx',
            status='STAGED',
            total_rows=2,
            valid_rows=0,
            error_rows=2,
        )
        r_row1 = BranchAIImportRow.objects.create(
            batch=batch_b,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='UNCHECK01',
            relationship_type='Main member',
            first_name='Tshepo',
            last_name='Mahlangu',
            id_number='8802025009081',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='ERROR',
            validation_notes='Invalid SA ID checksum',
            include_in_import=False,
        )
        r_row2 = BranchAIImportRow.objects.create(
            batch=batch_b,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='UNCHECK02',
            relationship_type='Main member',
            first_name='Kabelo',
            last_name='Mahlangu',
            id_number='8902025009081',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='ERROR',
            validation_notes='Invalid SA ID checksum',
            include_in_import=False,
        )

        # Manual row edit include toggle on r_row1 unlocks it individually
        upd = self.client.post(
            reverse('import_data:branch_ai_import_row_update', args=[r_row1.pk]),
            {
                'row_edit_submitted': '1',
                'include_in_import': 'on',
                'policy_number': 'UNCHECK01',
                'first_name': 'Tshepo',
                'last_name': 'Mahlangu',
                'id_number': '8802025009081',
                'matched_plan': self.plan.pk,
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(upd.status_code, 200)
        r_row1.refresh_from_db()
        self.assertTrue(r_row1.include_in_import)
        self.assertEqual(r_row1.validation_status, 'WARNING')

        # Unchecking skip_errors (omitting 'skip_errors' when commit_options_submitted='1') also imports r_row2
        commit_b = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch_b.pk]), {
            'commit_options_submitted': '1',
            'commit_scheme_id': str(self.scheme.pk),
        })
        self.assertEqual(commit_b.status_code, 302)
        self.assertTrue(Policy.objects.filter(membership_number='UNCHECK01').exists())
        self.assertTrue(Policy.objects.filter(membership_number='UNCHECK02').exists())

    def test_ai_branch_import_reimport_updates_existing_policy_instead_of_duplicating(self):
        self.client.force_login(self.user)

        batch1 = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='nbi_import_1.xlsx',
            status='STAGED',
            total_rows=3,
            valid_rows=3,
            error_rows=0,
        )
        BranchAIImportRow.objects.create(
            batch=batch1,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='NBI0006',
            relationship_type='Main member',
            first_name='Thabo',
            last_name='Mokoena',
            id_number='8001015009087',
            phone_number='0821112222',
            address='12 Main Rd',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            retail_premium=Decimal('150.00'),
            validation_status='OK',
            include_in_import=True,
        )
        BranchAIImportRow.objects.create(
            batch=batch1,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='NBI0006',
            relationship_type='Spouse',
            first_name='Nomsa',
            last_name='Mokoena',
            id_number='8203030009081',
            validation_status='OK',
            include_in_import=True,
        )
        BranchAIImportRow.objects.create(
            batch=batch1,
            sheet_name='Sheet1',
            row_number=4,
            scheme_name=self.scheme.name,
            policy_number='NBI0006',
            relationship_type='Child',
            first_name='Lethabo',
            last_name='Mokoena',
            id_number='1205055009083',
            validation_status='OK',
            include_in_import=True,
        )
        resp1 = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch1.pk]), {
            'commit_options_submitted': '1',
            'commit_scheme_id': str(self.scheme.pk),
        })
        self.assertEqual(resp1.status_code, 302)
        self.assertEqual(Policy.objects.filter(scheme=self.scheme, membership_number='NBI0006').count(), 1)
        orig_policy = Policy.objects.get(scheme=self.scheme, membership_number='NBI0006')
        self.assertEqual(orig_policy.dependents.count(), 1)

        # Second import of the same policy number under the same scheme:
        # blank phone/address must NOT overwrite saved details, existing child must update,
        # and new child must be added without creating a duplicate policy.
        batch2 = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='nbi_import_2.xlsx',
            status='STAGED',
            total_rows=4,
            valid_rows=4,
            error_rows=0,
        )
        BranchAIImportRow.objects.create(
            batch=batch2,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='NBI0006',
            relationship_type='Main member',
            first_name='Thabo Updated',
            last_name='Mokoena',
            id_number='8001015009087',
            phone_number='',
            address='',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            retail_premium=Decimal('175.00'),
            validation_status='OK',
            include_in_import=True,
        )
        BranchAIImportRow.objects.create(
            batch=batch2,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='NBI0006',
            relationship_type='Spouse',
            first_name='Nomsa Updated',
            last_name='Mokoena',
            id_number='8203030009081',
            validation_status='OK',
            include_in_import=True,
        )
        BranchAIImportRow.objects.create(
            batch=batch2,
            sheet_name='Sheet1',
            row_number=4,
            scheme_name=self.scheme.name,
            policy_number='NBI0006',
            relationship_type='Child',
            first_name='Lethabo',
            last_name='Mokoena',
            id_number='1205055009083',
            validation_status='OK',
            include_in_import=True,
        )
        BranchAIImportRow.objects.create(
            batch=batch2,
            sheet_name='Sheet1',
            row_number=5,
            scheme_name=self.scheme.name,
            policy_number='NBI0006',
            relationship_type='Child',
            first_name='Kagiso',
            last_name='Mokoena',
            id_number='1608085009081',
            validation_status='OK',
            include_in_import=True,
        )
        resp2 = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch2.pk]), {
            'commit_options_submitted': '1',
            'commit_scheme_id': str(self.scheme.pk),
        })
        self.assertEqual(resp2.status_code, 302)

        matching = Policy.objects.filter(scheme=self.scheme, membership_number='NBI0006')
        self.assertEqual(matching.count(), 1)
        updated_policy = matching.first()
        self.assertEqual(updated_policy.pk, orig_policy.pk)
        # Matched plan retail rate is authoritative and overrides wrong spreadsheet premiums.
        self.assertEqual(updated_policy.premium_amount, self.plan.effective_retail_rate)
        self.assertEqual(updated_policy.member.first_name, 'Thabo Updated')
        self.assertEqual(updated_policy.member.phone_number, '0821112222')
        self.assertEqual(updated_policy.member.physical_address_line_1, '12 Main Rd')
        self.assertEqual(updated_policy.member.spouse_first_name, 'Nomsa Updated')
        self.assertEqual(updated_policy.dependents.count(), 2)
        self.assertEqual(updated_policy.dependents.filter(first_name='Lethabo').count(), 1)
        self.assertEqual(updated_policy.dependents.filter(first_name='Kagiso').count(), 1)

    def test_ai_branch_import_large_batch_900_rows_and_long_fields_commit_fast(self):
        self.client.force_login(self.user)
        agape = Scheme.objects.create(
            branch=self.branch,
            name='Agape',
            prefix='AGP',
            registration_no='REG-AGP',
            fsp_number='FSP-AGP',
            email='agape@example.com',
            phone='0110001111',
            debit_order_no='DO-AGP',
            account_no='ACC-AGP',
            active=True,
        )
        agape_plan = Plan.objects.create(
            scheme=agape,
            name='Agape Family R20 000',
            premium=Decimal('190.00'),
            main_premium=Decimal('190.00'),
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('130.00'),
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=4,
            is_active=True,
        )
        PlanMemberTier.objects.create(
            plan=agape_plan,
            user_type='Extended Family',
            age_from=18,
            age_to=64,
            cover=Decimal('10000.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('35.00'),
            premium=Decimal('45.00'),
        )

        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=agape,
            created_by=self.user,
            source_filename='agape_900.xlsx',
            status='STAGED',
            total_rows=900,
            valid_rows=900,
            error_rows=0,
        )
        rows = []
        row_num = 2
        for idx in range(1, 301):
            pol_no = '' if idx == 300 else f'AGP{idx:04d}'
            rows.append(
                BranchAIImportRow(
                    batch=batch,
                    sheet_name='Agape',
                    row_number=row_num,
                    scheme_name='Agape',
                    member_branch='Agape North',
                    policy_number=pol_no,
                    relationship_type='Main member',
                    first_name=f'Main{idx}',
                    last_name='Mokoena',
                    id_number='8001015009087',
                    passport_number='P' * 35 if idx == 1 else '',
                    phone_number='08212345678901234567890123' if idx == 1 else '0821234567',
                    postal_code='123456789012345' if idx == 1 else '2000',
                    email='m@example.com',
                    address='10 Kerk St',
                    plan_name=agape_plan.name,
                    matched_plan=agape_plan,
                    retail_premium=Decimal('190.00'),
                    validation_status='OK',
                    include_in_import=True,
                )
            )
            row_num += 1
            child_pol = f'AGP{idx:04d}' if pol_no else ''
            rows.append(
                BranchAIImportRow(
                    batch=batch,
                    sheet_name='Agape',
                    row_number=row_num,
                    scheme_name='Agape',
                    policy_number=child_pol,
                    relationship_type='Child',
                    first_name=f'Child{idx}',
                    last_name='Mokoena',
                    id_number='12050550090830000012345' if idx == 1 else '1205055009083',
                    plan_name=agape_plan.name,
                    matched_plan=agape_plan,
                    validation_status='OK',
                    include_in_import=True,
                )
            )
            row_num += 1
            rows.append(
                BranchAIImportRow(
                    batch=batch,
                    sheet_name='Agape',
                    row_number=row_num,
                    scheme_name='Agape',
                    policy_number=child_pol,
                    relationship_type='Extended Family',
                    first_name=f'Ext{idx}',
                    last_name='Mokoena',
                    id_number='7505055009081',
                    plan_name=agape_plan.name,
                    matched_plan=agape_plan,
                    validation_status='OK',
                    include_in_import=True,
                )
            )
            row_num += 1
        BranchAIImportRow.objects.bulk_create(rows, batch_size=500)

        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.pk]), {
                'commit_options_submitted': '1',
                'commit_scheme_id': str(agape.pk),
            })
        self.assertEqual(resp.status_code, 302)
        self.assertLess(len(ctx), 80, f'Expected < 80 queries for 900 rows, got {len(ctx)}')

        pols = Policy.objects.filter(scheme=agape).select_related('member')
        self.assertEqual(pols.count(), 300)
        self.assertEqual(Dependent.objects.filter(policy__scheme=agape).count(), 598)
        first_pol = Policy.objects.get(scheme=agape, membership_number='AGP0001')
        self.assertLessEqual(len(first_pol.member.phone_number), 20)
        self.assertLessEqual(len(first_pol.member.passport_number), 20)
        self.assertLessEqual(len(first_pol.member.physical_address_postal_code), 10)
        for p in pols:
            self.assertTrue(p.uw_membership_number)
        first_child = first_pol.dependents.get(first_name='Child1')
        self.assertLessEqual(len(first_child.id_number), 13)

        # Re-commit a second batch updating AGP0001 + encrypted Child ID + oversized >100-char Spouse name
        batch2 = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=agape,
            created_by=self.user,
            source_filename='agape_reimport.xlsx',
            status='STAGED',
            total_rows=3,
            valid_rows=3,
            error_rows=0,
        )
        BranchAIImportRow.objects.bulk_create([
            BranchAIImportRow(
                batch=batch2,
                sheet_name='Agape',
                row_number=2,
                scheme_name='Agape',
                policy_number='AGP0001',
                relationship_type='Main member',
                first_name='Main1 Updated',
                last_name='Mokoena',
                id_number='8001015009087',
                plan_name=agape_plan.name,
                matched_plan=agape_plan,
                retail_premium=Decimal('210.00'),
                validation_status='OK',
                include_in_import=True,
            ),
            BranchAIImportRow(
                batch=batch2,
                sheet_name='Agape',
                row_number=3,
                scheme_name='Agape',
                policy_number='AGP0001',
                relationship_type='Child',
                first_name='Child1 Updated',
                last_name='Mokoena',
                id_number='1205055009083',
                plan_name=agape_plan.name,
                matched_plan=agape_plan,
                validation_status='OK',
                include_in_import=True,
            ),
            BranchAIImportRow(
                batch=batch2,
                sheet_name='Agape',
                row_number=4,
                scheme_name='Agape',
                policy_number='AGP0001',
                relationship_type='Spouse',
                first_name='Spouse' + ('x' * 110),
                last_name='Mokoena',
                id_number='8203030009081',
                plan_name=agape_plan.name,
                matched_plan=agape_plan,
                validation_status='OK',
                include_in_import=True,
            ),
        ])
        resp2 = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch2.pk]), {
            'commit_options_submitted': '1',
            'commit_scheme_id': str(agape.pk),
        })
        self.assertEqual(resp2.status_code, 302)
        self.assertEqual(Policy.objects.filter(scheme=agape).count(), 300)
        self.assertEqual(Policy.objects.filter(scheme=agape, membership_number='AGP0001').count(), 1)
        first_pol.refresh_from_db()
        self.assertEqual(first_pol.member.first_name, 'Main1 Updated')
        self.assertEqual(len(first_pol.member.spouse_first_name), 100)
        self.assertEqual(first_pol.dependents.filter(relationship='Child').count(), 1)
        self.assertEqual(first_pol.dependents.get(relationship='Child').first_name, 'Child1 Updated')

    def test_read_excel_sheets_reads_over_2500_rows_and_mariadb_bulk_member_fallback(self):
        from import_data.views.ai_branch_import import _read_excel_sheets

        # 1. Verify _read_excel_sheets reads 2,700 rows without truncating at 2,500
        wb = Workbook(write_only=True)
        ws = wb.create_sheet('BigSheet')
        ws.append(['Policy Number', 'Surname', 'Full Names', 'ID Number', 'Plan Name'])
        for i in range(1, 2701):
            ws.append([f'BIG{i:05d}', 'Mokoena', f'Member{i}', '8001015009087', self.plan.name])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        sheets = _read_excel_sheets(buf)
        self.assertEqual(len(sheets), 1)
        self.assertEqual(len(sheets[0]['records']), 2700)

        # 2. Verify commit with can_return_rows_from_bulk_insert=False (MariaDB/MySQL mode)
        self.client.force_login(self.user)
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='mariadb_bulk.xlsx',
            status='STAGED',
            total_rows=10,
            valid_rows=10,
            error_rows=0,
        )
        rows = [
            BranchAIImportRow(
                batch=batch,
                sheet_name='BigSheet',
                row_number=i + 1,
                scheme_name=self.scheme.name,
                policy_number=f'MDB{i:04d}',
                relationship_type='Main member',
                first_name=f'Maria{i}',
                last_name='Mokoena',
                id_number='8001015009087',
                plan_name=self.plan.name,
                matched_plan=self.plan,
                retail_premium=Decimal('150.00'),
                validation_status='OK',
                include_in_import=True,
            )
            for i in range(1, 11)
        ]
        BranchAIImportRow.objects.bulk_create(rows)

        with patch.object(
            type(connection.features),
            'can_return_rows_from_bulk_insert',
            new_callable=PropertyMock,
            return_value=False,
        ):
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.pk]), {
                    'commit_options_submitted': '1',
                    'commit_scheme_id': str(self.scheme.pk),
                })

        self.assertEqual(resp.status_code, 302)
        self.assertLess(len(ctx), 30)
        created = list(Policy.objects.filter(scheme=self.scheme, membership_number__startswith='MDB').select_related('member'))
        self.assertEqual(len(created), 10)
        for p in created:
            self.assertIsNotNone(p.member_id)
            self.assertTrue(p.uw_membership_number)
            self.assertEqual(p.member.whatsapp_number, '')

    def test_same_name_different_id_dependent_is_not_excluded_as_main_member_duplicate(self):
        from import_data.views.ai_branch_import import _deduplicate_main_member_rows

        self.client.force_login(self.user)
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='same_name_family.xlsx',
            status='STAGED',
            total_rows=5,
            valid_rows=5,
            error_rows=0,
        )
        r_main = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='SAMENAME01',
            relationship_type='Main member',
            first_name='Thabo',
            last_name='Mokoena',
            id_number='6501015009087',
            date_of_birth='1965-01-01',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            retail_premium=Decimal('150.00'),
            validation_status='OK',
            include_in_import=True,
        )
        r_dup = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='SAMENAME01',
            relationship_type='Extended Family',
            first_name='Thabo',
            last_name='Mokoena',
            id_number='6501015009087',
            date_of_birth='1965-01-01',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='OK',
            include_in_import=True,
        )
        r_son = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=4,
            scheme_name=self.scheme.name,
            policy_number='SAMENAME01',
            relationship_type='Child',
            first_name='Thabo',
            last_name='Mokoena',
            id_number='0505055009082',
            date_of_birth='2005-05-05',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='OK',
            include_in_import=True,
        )
        r_rel = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=5,
            scheme_name=self.scheme.name,
            policy_number='SAMENAME01',
            relationship_type='Extended Family',
            first_name='Thabo',
            last_name='Mokoena',
            id_number='9003035009089',
            date_of_birth='1990-03-03',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='OK',
            include_in_import=True,
        )
        r_noid_diffdob = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=6,
            scheme_name=self.scheme.name,
            policy_number='SAMENAME01',
            relationship_type='Child',
            first_name='Thabo',
            last_name='Mokoena',
            id_number='',
            date_of_birth='2018-04-01',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='OK',
            include_in_import=True,
        )

        staged = [r_main, r_dup, r_son, r_rel, r_noid_diffdob]
        excluded = _deduplicate_main_member_rows(staged)
        self.assertEqual(excluded, 1)
        self.assertFalse(r_dup.include_in_import)
        self.assertTrue(r_son.include_in_import)
        self.assertTrue(r_rel.include_in_import)
        self.assertTrue(r_noid_diffdob.include_in_import)
        BranchAIImportRow.objects.bulk_update(staged, ['include_in_import', 'validation_status', 'validation_notes'])

        resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.pk]), {
            'commit_options_submitted': '1',
            'commit_scheme_id': str(self.scheme.pk),
        })
        self.assertEqual(resp.status_code, 302)

        pol = Policy.objects.get(scheme=self.scheme, membership_number='SAMENAME01')
        self.assertEqual(pol.dependents.count(), 3)
        dep_ids = {d.id_number for d in pol.dependents.all()}
        self.assertEqual(dep_ids, {'0505055009082', '9003035009089', ''})

        # Re-importing the two same-named dependents updates each by ID without overwriting
        batch2 = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='same_name_family_reimport.xlsx',
            status='STAGED',
            total_rows=2,
            valid_rows=2,
            error_rows=0,
        )
        BranchAIImportRow.objects.bulk_create([
            BranchAIImportRow(
                batch=batch2,
                sheet_name='Sheet1',
                row_number=2,
                scheme_name=self.scheme.name,
                policy_number='SAMENAME01',
                relationship_type='Child',
                first_name='Thabo',
                last_name='Mokoena',
                id_number='0505055009082',
                date_of_birth='2005-05-05',
                plan_name=self.plan.name,
                matched_plan=self.plan,
                validation_status='OK',
                include_in_import=True,
            ),
            BranchAIImportRow(
                batch=batch2,
                sheet_name='Sheet1',
                row_number=3,
                scheme_name=self.scheme.name,
                policy_number='SAMENAME01',
                relationship_type='Extended Family',
                first_name='Thabo',
                last_name='Mokoena',
                id_number='9003035009089',
                date_of_birth='1990-03-03',
                plan_name=self.plan.name,
                matched_plan=self.plan,
                validation_status='OK',
                include_in_import=True,
            ),
        ])
        resp2 = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch2.pk]), {
            'commit_options_submitted': '1',
            'commit_scheme_id': str(self.scheme.pk),
        })
        self.assertEqual(resp2.status_code, 302)
        self.assertEqual(pol.dependents.count(), 3)

    def test_child_and_extended_with_incomplete_id_and_dob_import_without_errors(self):
        from members.services_data_quality import get_policy_data_issues

        # 1. Unit checks on validate_insured_life
        st_child, notes_child = validate_insured_life(
            relationship='Child',
            first_name='Lethabo',
            last_name='Mokoena',
            id_number='150812',
            dob=date(2015, 8, 12),
        )
        self.assertEqual(st_child, 'WARNING')
        self.assertIn('Date of Birth', notes_child)

        st_ext, notes_ext = validate_insured_life(
            relationship='Extended Family',
            first_name='Gogo',
            last_name='Mokoena',
            id_number='7804120000000',
            dob=date(1978, 4, 12),
        )
        self.assertEqual(st_ext, 'WARNING')
        self.assertIn('Date of Birth', notes_ext)

        st_child_nodob, _ = validate_insured_life(
            relationship='Child',
            first_name='NoDob',
            last_name='Mokoena',
            id_number='ABC',
            dob=None,
        )
        self.assertEqual(st_child_nodob, 'ERROR')

        st_main, _ = validate_insured_life(
            relationship='Main member',
            first_name='Thabo',
            last_name='Mokoena',
            id_number='800101',
            dob=date(1980, 1, 1),
            plan_name=self.plan.name,
        )
        self.assertEqual(st_main, 'ERROR')

        # 2. Full upload -> stage -> commit via Excel workbook
        self.client.force_login(self.user)
        wb = Workbook()
        ws = wb.active
        ws.title = 'Sheet1'
        ws.append([
            'Scheme Name', 'Policy Number', 'Relationship Type', 'Surname',
            'Full Names', 'ID Number', 'Date Of Birth', 'Gender',
            'Cellphone', 'Address', 'City', 'Plan Name',
        ])
        ws.append([
            self.scheme.name, 'PARTIAL01', 'Main member', 'Mokoena',
            'Thabo', '8001015009087', '1980-01-01', 'Male',
            '0821112222', '10 Kerk St', 'Johannesburg', self.plan.name,
        ])
        ws.append([
            self.scheme.name, 'PARTIAL01', 'Child', 'Mokoena',
            'Lethabo', "'150812", '', 'Male',
            '', '', '', '',
        ])
        ws.append([
            self.scheme.name, 'PARTIAL01', 'Extended Family', 'Mokoena',
            'Gogo', '7804120000000', '1978-04-12', 'Female',
            '', '', '', '',
        ])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        upload = SimpleUploadedFile(
            'partial_dep_id.xlsx',
            buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

        up_resp = self.client.post(reverse('import_data:branch_ai_import'), {
            'branch': self.branch.id,
            'default_scheme': self.scheme.id,
            'ai_provider': 'heuristic',
            'import_file': upload,
        })
        self.assertEqual(up_resp.status_code, 302)
        batch = BranchAIImportBatch.objects.latest('id')
        self.assertEqual(batch.error_rows, 0)

        for dep_row in batch.rows.exclude(relationship_type__istartswith='main'):
            self.assertTrue(dep_row.include_in_import)
            self.assertNotEqual(dep_row.validation_status, 'ERROR')

        commit_resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.pk]), {
            'commit_options_submitted': '1',
            'commit_scheme_id': str(self.scheme.pk),
            'skip_errors': 'on',
        })
        self.assertEqual(commit_resp.status_code, 302)

        pol = Policy.objects.get(scheme=self.scheme, membership_number='PARTIAL01')
        self.assertEqual(pol.dependents.count(), 2)
        child_dep = pol.dependents.get(first_name='Lethabo')
        self.assertEqual(child_dep.date_of_birth, date(2015, 8, 12))
        ext_dep = pol.dependents.get(first_name='Gogo')
        self.assertEqual(ext_dep.date_of_birth, date(1978, 4, 12))

        issues = get_policy_data_issues(pol)
        dep_issue_codes = {i['code'] for i in issues}
        self.assertNotIn('invalid_dep_id', dep_issue_codes)
        self.assertNotIn('missing_dep_id_dob', dep_issue_codes)

    def test_ai_branch_import_export_issues_excel_workbook(self):
        self.client.force_login(self.user)
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='issues_export_test.xlsx',
            status='STAGED',
            total_rows=4,
            valid_rows=1,
            warning_rows=2,
            error_rows=1,
        )
        BranchAIImportRow.objects.bulk_create([
            BranchAIImportRow(
                batch=batch,
                sheet_name='Sheet1',
                row_number=2,
                scheme_name=self.scheme.name,
                policy_number='EXP001',
                relationship_type='Main member',
                first_name='Valid',
                last_name='Member',
                id_number='8001015009087',
                date_of_birth='1980-01-01',
                plan_name=self.plan.name,
                matched_plan=self.plan,
                validation_status='OK',
                validation_notes='OK',
                include_in_import=True,
            ),
            BranchAIImportRow(
                batch=batch,
                sheet_name='Sheet1',
                row_number=3,
                scheme_name=self.scheme.name,
                policy_number='EXP002',
                relationship_type='Main member',
                first_name='BadId',
                last_name='Member',
                id_number='9001015009081',
                date_of_birth='1990-01-01',
                plan_name=self.plan.name,
                matched_plan=self.plan,
                validation_status='ERROR',
                validation_notes='Invalid ID Number (failed Luhn checksum)',
                include_in_import=False,
            ),
            BranchAIImportRow(
                batch=batch,
                sheet_name='Sheet1',
                row_number=4,
                scheme_name=self.scheme.name,
                policy_number='EXP001',
                relationship_type='Child',
                first_name='Partial',
                last_name='Child',
                id_number='150812',
                date_of_birth='2015-08-12',
                plan_name=self.plan.name,
                matched_plan=self.plan,
                validation_status='WARNING',
                validation_notes='Incomplete/unverified ID (using Date of Birth)',
                include_in_import=True,
            ),
            BranchAIImportRow(
                batch=batch,
                sheet_name='Sheet1',
                row_number=5,
                scheme_name=self.scheme.name,
                policy_number='MISSINGPOL99',
                relationship_type='Child',
                first_name='Orphan',
                last_name='Dependent',
                id_number='',
                date_of_birth='2016-01-01',
                validation_status='WARNING',
                validation_notes='No ID/DOB warning',
                include_in_import=True,
            ),
        ])

        export_url = reverse('import_data:branch_ai_import_export_issues', args=[batch.pk])
        resp = self.client.get(export_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp['Content-Type'],
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertIn(f'ai_import_batch_{batch.pk}_issues.xlsx', resp['Content-Disposition'])

        wb = load_workbook(io.BytesIO(resp.content))
        self.assertEqual(wb.sheetnames, ['Not Loaded & Errors', 'Warnings', 'Summary'])

        ws_err = wb['Not Loaded & Errors']
        err_rows = list(ws_err.iter_rows(values_only=True))
        err_pols = [r[2] for r in err_rows[1:]]
        self.assertIn('EXP002', err_pols)
        self.assertIn('MISSINGPOL99', err_pols)
        self.assertNotIn('EXP001', err_pols)

        ws_warn = wb['Warnings']
        warn_rows = list(ws_warn.iter_rows(values_only=True))
        self.assertEqual(len(warn_rows), 2)
        self.assertEqual(warn_rows[1][2], 'EXP001')
        self.assertEqual(warn_rows[1][5], 'Partial')

        preview_resp = self.client.get(reverse('import_data:branch_ai_import_preview', args=[batch.pk]))
        self.assertContains(preview_resp, export_url)
        upload_resp = self.client.get(reverse('import_data:branch_ai_import'))
        self.assertContains(upload_resp, export_url)

    def test_branch_ai_import_commit_scrubs_loaded_staging_pii_and_keeps_error_rows(self):
        from django.core.management import call_command

        self.client.force_login(self.user)
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='popia_scrub_test.xlsx',
            status='STAGED',
            total_rows=2,
            valid_rows=1,
            error_rows=1,
        )
        r_loaded = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='SCRUB001',
            relationship_type='Main member',
            first_name='Clean',
            last_name='Member',
            id_number='8001015009087',
            passport_number='AB123456',
            date_of_birth='1980-01-01',
            phone_number='0821112222',
            email='clean@example.com',
            address='10 Main Road',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='OK',
            validation_notes='OK',
            include_in_import=True,
            raw_payload={'ID Number': '8001015009087', 'Email': 'clean@example.com'},
        )
        r_error = BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='SCRUBERR',
            relationship_type='Main member',
            first_name='Broken',
            last_name='Member',
            id_number='9001015009081',
            date_of_birth='1990-01-01',
            phone_number='0823334444',
            email='broken@example.com',
            address='20 Error Street',
            plan_name=self.plan.name,
            matched_plan=self.plan,
            validation_status='ERROR',
            validation_notes='Invalid ID Number (failed Luhn checksum)',
            include_in_import=False,
            raw_payload={'ID Number': '9001015009081'},
        )

        resp = self.client.post(reverse('import_data:branch_ai_import_commit', args=[batch.pk]), {
            'commit_options_submitted': '1',
            'skip_errors': 'on',
        })
        self.assertEqual(resp.status_code, 302)

        r_loaded.refresh_from_db()
        r_error.refresh_from_db()

        # Loaded row staging PII is masked/cleared, while Member keeps real encrypted data
        self.assertEqual(r_loaded.id_number, '*********9087')
        self.assertEqual(r_loaded.passport_number, '****3456')
        self.assertEqual(r_loaded.date_of_birth, '')
        self.assertEqual(r_loaded.phone_number, '')
        self.assertEqual(r_loaded.email, '')
        self.assertEqual(r_loaded.address, '')
        self.assertEqual(r_loaded.raw_payload, {})

        committed_pol = Policy.objects.get(membership_number='SCRUB001')
        self.assertEqual(committed_pol.member.id_number, '8001015009087')
        self.assertEqual(committed_pol.member.phone_number, '0821112222')

        # Unloaded error row keeps structured fixable fields, only raw_payload is cleared
        self.assertEqual(r_error.id_number, '9001015009081')
        self.assertEqual(r_error.phone_number, '0823334444')
        self.assertEqual(r_error.raw_payload, {})

        # Management command dry-run preserves error row, --all-rows scrubs it too
        out_dry = io.StringIO()
        call_command('scrub_ai_import_pii', '--dry-run', '--all-rows', stdout=out_dry)
        self.assertIn('DRY_RUN', out_dry.getvalue())
        r_error.refresh_from_db()
        self.assertEqual(r_error.id_number, '9001015009081')

        out_apply = io.StringIO()
        call_command('scrub_ai_import_pii', '--all-rows', stdout=out_apply)
        self.assertIn('APPLIED', out_apply.getvalue())
        r_error.refresh_from_db()
        self.assertEqual(r_error.id_number, '*********9081')
        self.assertEqual(r_error.phone_number, '')
        self.assertEqual(r_error.email, '')
        self.assertEqual(r_error.address, '')

    def test_bespoke_plan_exports_original_master_name_code_and_uw_cover_to_insurer(self):
        self.client.force_login(self.user)
        hq_scheme = Scheme.objects.create(
            branch=self.branch,
            name='HQ Master Registry',
            prefix='HQM',
            registration_no='REG-HQM',
            fsp_number='FSP-HQM',
            email='hqm@example.com',
            phone='0390009999',
            debit_order_no='DO-HQM',
            account_no='620009999',
        )
        master_plan = Plan.objects.create(
            name='CNT FAMILY PLAN - (18 - 64) - R30 000',
            template_code='CNTFAM1864R30K',
            is_master_template=True,
            master_branch=self.branch,
            scheme=hq_scheme,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('180.00'),
            main_premium=Decimal('180.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('95.00'),
            binder_rate=Decimal('110.00'),
        )
        bespoke_plan = Plan.objects.create(
            name='Thusho Gold Service Plan',
            template_code='CNTFAM1864R30K',
            master_plan=master_plan,
            master_branch=self.branch,
            scheme=self.scheme,
            underwriter='Clientele',
            policy_type='service',
            premium=Decimal('220.00'),
            main_premium=Decimal('220.00'),
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('95.00'),
            binder_rate=Decimal('110.00'),
            wholesale_rate=Decimal('140.00'),
        )
        member = Member.objects.create(
            first_name='Bongani',
            last_name='Mkhize',
            id_number='8501015009087',
            gender='Male',
            date_of_birth=date(1985, 1, 1),
            phone_number='0821234567',
        )
        policy = Policy.objects.create(
            member=member,
            scheme=self.scheme,
            plan=bespoke_plan,
            policy_number='BSP001',
            membership_number='BSP001',
            start_date=date(2026, 5, 1),
            cover_date=date(2026, 11, 1),
            payment_method='BANK_TRANSFER',
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('220.00'),
        )
        payment = Payment.objects.create(
            member=member,
            policy=policy,
            amount=Decimal('220.00'),
            date=date(2026, 5, 5),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
            created_by=self.user,
        )
        PaymentAllocation.objects.create(
            payment=payment,
            policy=policy,
            member=member,
            scheme=self.scheme,
            branch=self.branch,
            plan=bespoke_plan,
            coverage_month=date(2026, 5, 1),
            allocated_amount=Decimal('220.00'),
            retail_premium=Decimal('220.00'),
            retail_cover=Decimal('15000.00'),
            wholesale_rate_snapshot=Decimal('140.00'),
            binder_rate=Decimal('110.00'),
            underwriter_premium=Decimal('95.00'),
            underwriter_cover=Decimal('30000.00'),
            underwriter_name='Clientele',
            product_name='Thusho Gold Service Plan',
            allocation_status='ALLOCATED',
        )

        # 1. LGGS Master Policy Schedule exports ORIGINAL Master Plan Name + full UW Cover
        lggs_resp = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.pk,
            'search': 'BSP001',
            'export': 'lggs_excel',
        })
        self.assertEqual(lggs_resp.status_code, 200)
        wb_lggs = load_workbook(io.BytesIO(lggs_resp.content))
        ws_lggs = wb_lggs.active
        lggs_headers = [ws_lggs.cell(row=3, column=c).value for c in range(1, ws_lggs.max_column + 1)]
        lggs_row = [ws_lggs.cell(row=4, column=c).value for c in range(1, ws_lggs.max_column + 1)]
        self.assertEqual(lggs_row[lggs_headers.index('Plan Name')], 'CNT FAMILY PLAN - (18 - 64) - R30 000')
        self.assertEqual(float(lggs_row[lggs_headers.index('Underwriter Cover')]), 30000.0)

        # 2. All Members Report keeps client-facing bespoke name & lesser cover, plus Plan Code & full UW Cover
        all_resp = self.client.get(reverse('reports:all_members_report'), {
            'scheme': self.scheme.pk,
            'search': 'BSP001',
            'export': 'excel',
        })
        self.assertEqual(all_resp.status_code, 200)
        wb_all = load_workbook(io.BytesIO(all_resp.content))
        ws_all = wb_all['All Members Report']
        all_headers = [ws_all.cell(row=5, column=c).value for c in range(1, ws_all.max_column + 1)]
        all_row = [ws_all.cell(row=6, column=c).value for c in range(1, ws_all.max_column + 1)]
        self.assertEqual(all_row[all_headers.index('Plan')], 'Thusho Gold Service Plan')
        self.assertEqual(all_row[all_headers.index('Plan Code')], 'CNTFAM1864R30K')
        self.assertEqual(float(all_row[all_headers.index('Cover Amount')]), 15000.0)
        self.assertEqual(float(all_row[all_headers.index('Underwriter Cover')]), 30000.0)

        # 3. Insurer Bordereau (HTML & Excel) exports Original Master Plan Name, Code, and UW Cover
        bord_html = self.client.get(reverse('reports:insurer_bordereau_report'), {
            'scheme': self.scheme.pk,
            'cover_month': '2026-05',
            'search': 'BSP001',
        })
        self.assertEqual(bord_html.status_code, 200)
        html_text = bord_html.content.decode('utf-8')
        self.assertIn('CNT FAMILY PLAN - (18 - 64) - R30 000', html_text)
        self.assertIn('CNTFAM1864R30K', html_text)
        self.assertIn('Client: Thusho Gold Service Plan', html_text)

        bord_xl = self.client.get(reverse('reports:insurer_bordereau_report'), {
            'scheme': self.scheme.pk,
            'cover_month': '2026-05',
            'search': 'BSP001',
            'export': 'excel',
        })
        self.assertEqual(bord_xl.status_code, 200)
        wb_b = load_workbook(io.BytesIO(bord_xl.content))
        ws_b = wb_b.active
        b_headers = [ws_b.cell(row=3, column=c).value for c in range(1, ws_b.max_column + 1)]
        b_row = [ws_b.cell(row=4, column=c).value for c in range(1, ws_b.max_column + 1)]
        self.assertEqual(b_row[b_headers.index('Plan Type')], 'CNT FAMILY PLAN - (18 - 64) - R30 000')
        self.assertEqual(b_row[b_headers.index('Plan Code')], 'CNTFAM1864R30K')
        self.assertEqual(float(b_row[b_headers.index('Underwriter Cover')]), 30000.0)

    def test_large_2500_row_upload_preview_commit_and_reimport_encryption(self):
        from import_data.views.ai_branch_import import _parse_decimal_opt

        self.assertIsNone(_parse_decimal_opt('999999999999', max_digits=10))
        self.assertIsNone(_parse_decimal_opt('NaN', max_digits=10))
        self.assertEqual(_parse_decimal_opt('R 15,000.00', max_digits=12), Decimal('15000.00'))

        self.client.force_login(self.user)
        trailing_blanks = [''] * 30

        def build_2500_row_xlsx(main_prefix='Member', spouse_prefix='Spouse', child_prefix='Child'):
            wb = Workbook(write_only=True)
            ws = wb.create_sheet('Members')
            ws.append(
                [
                    'Policy Number',
                    'Relationship Type',
                    'Full Names',
                    'Surname',
                    'ID Number',
                    'Date Of Birth',
                    'Plan Name',
                ]
                + trailing_blanks
            )
            for p_idx in range(1, 501):
                pol_no = f'BULK{p_idx:04d}'
                ws.append(
                    [pol_no, 'Main member', f'{main_prefix}{p_idx}', 'Nkosi', '8001015009087', '1980-01-01', self.plan.name]
                    + trailing_blanks
                )
                ws.append(
                    [pol_no, 'Spouse', f'{spouse_prefix}{p_idx}', 'Nkosi', '8202020009084', '1982-02-02', self.plan.name]
                    + trailing_blanks
                )
                for c_idx in range(1, 4):
                    child_id = '1605100009088' if c_idx == 1 else ''
                    ws.append(
                        [pol_no, 'Child', f'{child_prefix}{p_idx}C{c_idx}', 'Nkosi', child_id, '2016-05-10', self.plan.name]
                        + trailing_blanks
                    )
            buf = io.BytesIO()
            wb.save(buf)
            return buf.getvalue()

        upload_1 = SimpleUploadedFile(
            'bulk_2500_rows.xlsx',
            build_2500_row_xlsx(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        up_resp = self.client.post(
            reverse('import_data:branch_ai_import'),
            {
                'branch': str(self.branch.pk),
                'default_scheme': str(self.scheme.pk),
                'ai_provider': 'heuristic',
                'import_file': upload_1,
            },
        )
        self.assertEqual(up_resp.status_code, 302)
        batch_1 = BranchAIImportBatch.objects.order_by('-id').first()
        self.assertEqual(batch_1.total_rows, 2500)
        self.assertEqual(batch_1.rows.count(), 2500)

        sample_row = batch_1.rows.first()
        self.assertNotIn('first_name', sample_row.raw_payload)
        self.assertNotIn('id_number', sample_row.raw_payload)
        self.assertEqual(sample_row.raw_payload.get('__raw_plan_name__'), self.plan.name)

        # Preview paginates at 100 rows and uses shared lazy <template> for plan dropdowns
        prev_p1 = self.client.get(reverse('import_data:branch_ai_import_preview', args=[batch_1.pk]))
        self.assertEqual(prev_p1.status_code, 200)
        html_p1 = prev_p1.content.decode('utf-8')
        self.assertIn('Page 1 of 25', html_p1)
        self.assertIn('data-plan-lazy="plain"', html_p1)
        self.assertIn('<template id="branch-plan-options-tpl">', html_p1)
        self.assertEqual(html_p1.count('name="matched_plan"'), 100)

        prev_p2 = self.client.get(reverse('import_data:branch_ai_import_preview', args=[batch_1.pk]) + '?page=2')
        self.assertEqual(prev_p2.status_code, 200)
        self.assertIn('Page 2 of 25', prev_p2.content.decode('utf-8'))

        # Commit 2,500 rows with MariaDB/MySQL bulk_insert RETURNING disabled
        with patch.object(
            type(connection.features),
            'can_return_rows_from_bulk_insert',
            new_callable=PropertyMock,
            return_value=False,
        ):
            c1 = self.client.post(
                reverse('import_data:branch_ai_import_commit', args=[batch_1.pk]),
                {
                    'commit_options_submitted': '1',
                    'commit_scheme_id': str(self.scheme.pk),
                    'skip_errors': 'on',
                },
                follow=True,
            )
        self.assertEqual(c1.status_code, 200)
        batch_1.refresh_from_db()
        self.assertEqual(batch_1.status, 'COMMITTED')
        self.assertEqual(batch_1.committed_policies, 500)
        self.assertEqual(batch_1.committed_dependents, 2000)
        self.assertEqual(Policy.objects.filter(scheme=self.scheme, membership_number__startswith='BULK').count(), 500)
        self.assertEqual(Dependent.objects.filter(policy__scheme=self.scheme, policy__membership_number__startswith='BULK').count(), 1500)

        # Re-upload & re-commit updates to existing members, spouses, and dependents via bulk_update
        upload_2 = SimpleUploadedFile(
            'bulk_2500_update.xlsx',
            build_2500_row_xlsx(main_prefix='UpdatedMain', spouse_prefix='UpdatedSpouse', child_prefix='UpdatedChild'),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        up_resp_2 = self.client.post(
            reverse('import_data:branch_ai_import'),
            {
                'branch': str(self.branch.pk),
                'default_scheme': str(self.scheme.pk),
                'ai_provider': 'heuristic',
                'import_file': upload_2,
            },
        )
        self.assertEqual(up_resp_2.status_code, 302)
        batch_2 = BranchAIImportBatch.objects.order_by('-id').first()
        self.assertEqual(batch_2.total_rows, 2500)

        c2 = self.client.post(
            reverse('import_data:branch_ai_import_commit', args=[batch_2.pk]),
            {
                'commit_options_submitted': '1',
                'commit_scheme_id': str(self.scheme.pk),
                'skip_errors': 'on',
            },
            follow=True,
        )
        self.assertEqual(c2.status_code, 200)
        self.assertIn('0 policy(s) created, 500 updated', c2.content.decode('utf-8'))

        pol_sample = Policy.objects.select_related('member').get(scheme=self.scheme, membership_number='BULK0001')
        self.assertEqual(pol_sample.member.first_name, 'Updatedmain1')
        self.assertEqual(pol_sample.member.id_number, '8001015009087')
        self.assertEqual(pol_sample.member.spouse_id_number, '8202020009084')

        # Verify raw DB storage remains Fernet-encrypted after _safe_bulk_update on Member and Dependent
        child1 = pol_sample.dependents.get(first_name='Updatedchild1C1')
        self.assertEqual(child1.id_number, '1605100009088')
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT id_number, spouse_id_number FROM members_member WHERE id = %s',
                [pol_sample.member_id],
            )
            raw_id, raw_spouse_id = cursor.fetchone()
            cursor.execute(
                'SELECT id_number FROM members_dependent WHERE id = %s',
                [child1.pk],
            )
            (raw_dep_id,) = cursor.fetchone()
        self.assertTrue(str(raw_id).startswith('gAAAA'))
        self.assertTrue(str(raw_spouse_id).startswith('gAAAA'))
        self.assertTrue(str(raw_dep_id).startswith('gAAAA'))

    def test_clean_sa_id_leading_zero_recovery_and_in_place_reimport(self):
        from import_data.views.ai_branch_import import _clean_sa_id

        # 12-digit, 11-digit, and 10-digit Luhn-valid SA IDs restore 1, 2, or 3 leading zeros
        self.assertEqual(_clean_sa_id('806061029088'), '0806061029088')
        self.assertEqual(_clean_sa_id('12175562086'), '0012175562086')
        self.assertEqual(_clean_sa_id('3250306085'), '0003250306085')

        # 11-digit Lesotho National IDs must remain unaltered
        self.assertEqual(_clean_sa_id('55266134626'), '55266134626')
        self.assertEqual(_clean_sa_id('38255218721'), '38255218721')
        self.assertEqual(_clean_sa_id('12259249925'), '12259249925')

        # Existing dependent saved with 10-digit stripped SA ID updates IN PLACE when re-imported cleanly
        member = Member.objects.create(
            first_name='Sipho',
            last_name='Dlamini',
            id_number='9001015009087',
            gender='Male',
            date_of_birth=date(1990, 1, 1),
            phone_number='0821234567',
        )
        policy = Policy.objects.create(
            member=member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='ABS902',
            membership_number='ABS902',
            start_date=date(2026, 4, 1),
            cover_date=date(2026, 12, 1),
            payment_method='EFT',
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('65.00'),
        )
        dep_stripped = Dependent.objects.create(
            policy=policy,
            relationship='Child',
            first_name='Karabo',
            last_name='Dlamini',
            id_number='3250306085',
            gender='Female',
            date_of_birth=date(2000, 3, 25),
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('0.00'),
        )
        initial_dep_count = policy.dependents.count()

        wb = Workbook()
        ws = wb.active
        ws.title = 'Agape_LGGS'
        ws.append([
            'Scheme Name', 'Policy Number', 'Relationship Type', 'Full Names',
            'Surname', 'ID Number', 'Date Of Birth', 'Gender', 'Plan Name',
        ])
        ws.append([
            self.scheme.name, 'ABS902', 'Main member', member.first_name,
            member.last_name, member.id_number, '1990-01-01', 'Male', self.plan.name,
        ])
        ws.append([
            self.scheme.name, 'ABS902', 'Child', 'Karabo',
            'Dlamini', '0003250306085', '2000-03-25', 'Female', self.plan.name,
        ])
        buf = io.BytesIO()
        wb.save(buf)

        upload = SimpleUploadedFile(
            'reimport_leading_zero.xlsx',
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp = self.client.post(
            reverse('import_data:branch_ai_import'),
            {
                'branch': str(self.branch.pk),
                'default_scheme': str(self.scheme.pk),
                'ai_provider': 'heuristic',
                'import_file': upload,
            },
        )
        self.assertEqual(resp.status_code, 302)
        batch = BranchAIImportBatch.objects.order_by('-id').first()
        commit_resp = self.client.post(
            reverse('import_data:branch_ai_import_commit', args=[batch.pk]),
            {
                'commit_options_submitted': '1',
                'commit_scheme_id': str(self.scheme.pk),
                'skip_errors': 'on',
            },
            follow=True,
        )
        self.assertEqual(commit_resp.status_code, 200)
        dep_stripped.refresh_from_db()
        self.assertEqual(dep_stripped.id_number, '0003250306085')
        self.assertEqual(policy.dependents.count(), initial_dep_count)
