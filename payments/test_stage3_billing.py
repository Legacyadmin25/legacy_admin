from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from audit.models import AuditLog
from branches.models import Bank, Branch
from dashboard.services import build_financial_snapshot
from import_data.models import BankReconciliationImport, BankReconciliationRowLog
from members.communications.models import EmailLog
from members.models import Member, Policy, PolicyNote
from payments.models import Payment, PaymentAllocation, PaymentReceipt
from schemes.models import Plan, Scheme


class Stage3BillingReversalsReceiptsAndBankReconTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.superuser = User.objects.create_user(
            username='exec_s3', password='password123', is_superuser=True, is_staff=True
        )
        self.g_scheme_mgr, _ = Group.objects.get_or_create(name='Scheme Manager')
        self.g_finance, _ = Group.objects.get_or_create(name='Finance Officer')

        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='KZN Branch', bank=self.bank, code='KZN01')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Shepstone Funeral Scheme',
            prefix='SFS',
            registration_no='REG-S3',
            fsp_number='FSP-S3',
            email='sfs@example.com',
            phone='0390001111',
            debit_order_no='DO-S3',
            account_no='620001111',
        )
        # 4-tier plan: Net Risk R65, Binder R85, Wholesale R120, Retail R200
        self.plan = Plan.objects.create(
            name='SFS Platinum R30k',
            template_code='SFSP30K',
            scheme=self.scheme,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('200.00'),
            main_premium=Decimal('200.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('65.00'),
            binder_rate=Decimal('85.00'),
            wholesale_rate=Decimal('120.00'),
            waiting_period=6,
            lapse_period=2,
        )
        self.member = Member.objects.create(
            first_name='Sipho',
            last_name='Dlamini',
            id_number='9001015009086',
            gender='Male',
            date_of_birth=date(1990, 1, 1),
            phone_number='0821234567',
            email='sipho@example.com',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='SFS00100',
            membership_number='SFS00100',
            underwriter_policy_number='CL-2026-88100',
            status='active',
            start_date=date(2026, 1, 1),
            inception_date=date(2026, 2, 1),
            cover_date=date(2026, 8, 1),
            payment_method='BANK_TRANSFER',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('200.00'),
        )
        self.payment = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount=Decimal('200.00'),
            date=date(2026, 6, 5),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
            reference_number='EFT-JUNE-100',
            created_by=self.superuser,
        )
        self.allocation = PaymentAllocation.objects.create(
            payment=self.payment,
            policy=self.policy,
            member=self.member,
            coverage_month=date(2026, 6, 1),
            allocated_amount=Decimal('200.00'),
            allocation_status='ALLOCATED',
        )

        self.scheme_manager = User.objects.create_user(
            username='sfs_mgr_s3', password='password123', branch=self.branch
        )
        self.scheme_manager.groups.add(self.g_scheme_mgr)
        self.scheme_manager.assigned_schemes.add(self.scheme)

        self.finance_officer = User.objects.create_user(
            username='fin_s3', password='password123'
        )
        self.finance_officer.groups.add(self.g_finance)

    # ── 1. Payment Detail, Reversal, Ledger Sync & Permissions ────────────────
    def test_payment_reversal_updates_allocations_dashboard_notes_and_enforces_rbac(self):
        # Verify 4-tier snapshot populated automatically on allocation save
        self.assertEqual(self.allocation.underwriter_premium, Decimal('65.00'))
        self.assertEqual(self.allocation.binder_rate, Decimal('85.00'))
        self.assertEqual(self.allocation.wholesale_amount, Decimal('120.00'))
        self.assertEqual(self.allocation.executive_spread, Decimal('20.00'))
        self.assertEqual(self.allocation.branch_markup, Decimal('35.00'))
        self.assertEqual(self.allocation.scheme_markup, Decimal('80.00'))

        # Scheme Manager cannot reverse a payment (403)
        self.client.force_login(self.scheme_manager)
        resp_403 = self.client.post(
            reverse('payments:reverse_payment', args=[self.payment.pk]),
            {'reversal_reason': 'Unauthorized reversal'},
        )
        self.assertEqual(resp_403.status_code, 403)

        # Finance Officer can view payment detail & reverse payment
        self.client.force_login(self.finance_officer)
        resp_detail = self.client.get(reverse('payments:detail', args=[self.payment.pk]))
        self.assertEqual(resp_detail.status_code, 200)
        self.assertContains(resp_detail, 'R200.00')
        self.assertContains(resp_detail, 'Download Receipt PDF')

        resp_rev = self.client.post(
            reverse('payments:reverse_payment', args=[self.payment.pk]),
            {'reversal_reason': 'Debit order returned unpaid (R/D)'},
        )
        self.assertEqual(resp_rev.status_code, 302)

        self.payment.refresh_from_db()
        self.allocation.refresh_from_db()
        self.assertEqual(self.payment.status, 'REVERSED')
        self.assertEqual(self.payment.reversed_by, self.finance_officer)
        self.assertEqual(self.payment.reversal_reason, 'Debit order returned unpaid (R/D)')
        self.assertEqual(self.allocation.allocation_status, 'REVERSED')

        # Reversed payment is immediately excluded from Dashboard financial snapshot
        snap = build_financial_snapshot(
            cover_month=date(2026, 6, 1),
            branches_qs=Branch.objects.all(),
            schemes_qs=Scheme.objects.all(),
            policies_qs=Policy.objects.all(),
            allocations_qs=PaymentAllocation.objects.all(),
        )
        self.assertEqual(snap['kpis']['actual_allocated'], Decimal('0.00'))
        self.assertEqual(snap['kpis']['paid_policies'], 0)

        # PolicyNote and AuditLog recorded
        self.assertTrue(PolicyNote.objects.filter(policy=self.policy, category='billing').exists())
        self.assertTrue(AuditLog.objects.filter(object_id=str(self.payment.pk), action='update').exists())

    # ── 2. PaymentReceipt PDF Download & Email Dispatch ───────────────────────
    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_payment_receipt_pdf_download_and_email_dispatch(self):
        self.client.force_login(self.finance_officer)

        # Download PDF receipt
        resp_pdf = self.client.get(reverse('payments:receipt_pdf', args=[self.payment.pk]))
        self.assertEqual(resp_pdf.status_code, 200)
        self.assertEqual(resp_pdf['Content-Type'], 'application/pdf')
        self.assertTrue(resp_pdf.content.startswith(b'%PDF'))

        # Verify scheme-only branding & zero legacy/branch leakage in generated PDF
        from io import BytesIO
        from pypdf import PdfReader
        pdf_text = '\n'.join((page.extract_text() or '') for page in PdfReader(BytesIO(resp_pdf.content)).pages)
        self.assertIn('Shepstone Funeral Scheme', pdf_text)
        self.assertIn('sfs@example.com', pdf_text)
        self.assertIn('0390001111', pdf_text)
        self.assertIn('REG-S3', pdf_text)
        self.assertIn('FSP-S3', pdf_text)
        self.assertNotIn('info@legacyguard.co.za', pdf_text)
        self.assertNotIn('Legacy Guard', pdf_text)
        self.assertNotIn('KZN Branch', pdf_text)

        receipt = PaymentReceipt.objects.get(payment=self.payment)
        self.assertEqual(receipt.status, 'DOWNLOADED')

        # Email PDF receipt
        resp_email = self.client.post(
            reverse('payments:receipt_email', args=[self.payment.pk]),
            {'email': 'sipho@example.com'},
        )
        self.assertEqual(resp_email.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        sent_msg = mail.outbox[0]
        self.assertIn('Shepstone Funeral Scheme', sent_msg.subject)
        self.assertIn('Shepstone Funeral Scheme', sent_msg.body)
        self.assertNotIn('Legacy Guard', sent_msg.body)
        self.assertNotIn('info@legacyguard.co.za', sent_msg.body)
        self.assertEqual(sent_msg.reply_to, ['sfs@example.com'])
        self.assertEqual(len(sent_msg.attachments), 1)
        self.assertIn('.pdf', sent_msg.attachments[0][0])

        receipt.refresh_from_db()
        self.assertEqual(receipt.status, 'EMAILED')
        self.assertEqual(receipt.sent_to, 'sipho@example.com')
        self.assertTrue(EmailLog.objects.filter(policy=self.policy, to='sipho@example.com', status='SENT').exists())

    # ── 3. Bank Statement Reconciliation -> Live Payment + PaymentAllocation ──
    def test_bank_statement_reconciliation_posts_payments_allocations_and_skips_duplicates(self):
        self.client.force_login(self.superuser)

        csv_body = (
            "transaction_date,amount,reference,description\n"
            "2026-07-03,200.00,SFS00100,EFT JULY PREMIUM\n"
            "2026-07-03,200.00,SFS00100,EFT JULY PREMIUM\n"
            "2026-07-04,200.00,,DEPOSIT CL-2026-88100 CLIENTELE REF\n"
            "2026-07-05,150.00,UNKNOWN999,UNMATCHED DEPOSIT\n"
        ).encode('utf-8')

        batch = BankReconciliationImport.objects.create(
            file=SimpleUploadedFile('july_bank.csv', csv_body, content_type='text/csv')
        )

        resp = self.client.post(
            reverse('import_data:bank_reconciliation_preview'),
            {'batch_id': batch.pk},
        )
        self.assertEqual(resp.status_code, 200)

        # Row 1 (SFS00100) posted, Row 2 (duplicate) skipped, Row 3 (UW policy CL-2026-88100 in narrative) posted, Row 4 unmatched
        july_payments = Payment.objects.filter(policy=self.policy, date__month=7, status='COMPLETED')
        self.assertEqual(july_payments.count(), 2)

        # Both created live PaymentAllocations with 4-tier snapshot
        july_allocs = PaymentAllocation.objects.filter(payment__in=july_payments, allocation_status='ALLOCATED')
        self.assertEqual(july_allocs.count(), 2)
        first_alloc = july_allocs.first()
        self.assertEqual(first_alloc.underwriter_premium, Decimal('65.00'))
        self.assertEqual(first_alloc.binder_rate, Decimal('85.00'))
        self.assertEqual(first_alloc.wholesale_amount, Decimal('120.00'))

        # Row logs reflect 2 success + 2 errors (1 duplicate + 1 unmatched)
        self.assertEqual(BankReconciliationRowLog.objects.filter(import_batch=batch, status='success').count(), 2)
        self.assertEqual(BankReconciliationRowLog.objects.filter(import_batch=batch, status='error').count(), 2)

    # ── 4. Policy Payment & Payment List Encrypted ID Search + User Setup UI ─
    def test_policy_payment_and_lists_find_by_encrypted_id_and_user_setup_is_compact(self):
        from utils.easypay import ensure_valid_easypay_number

        self.scheme.easypay_biller_code = '5047'
        self.scheme.save(update_fields=['easypay_biller_code'])
        ep = ensure_valid_easypay_number(self.policy, save=True)
        User = get_user_model()
        g_bo, _ = Group.objects.get_or_create(name='Branch Owner')
        other_branch = Branch.objects.create(name='Limpopo Branch', bank=self.bank, code='LP01')
        other_owner = User.objects.create_user(username='lp_owner_s3', password='password123', branch=other_branch)
        other_owner.groups.add(g_bo)

        self.client.force_login(self.superuser)
        pay_url = reverse('payments:policy_payment')

        # 1. Policy Payment finds member & policy by full encrypted ID, partial ID, full name, DOB formats & EasyPay
        for q_val in ('9001015009086', '900101', 'Sipho Dlamini', '1990-01-01', '01/01/1990', '01 Jan 1990', '01011990', ep):
            resp = self.client.get(pay_url, {'q': q_val})
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'Sipho', msg_prefix=f'Expected Sipho for {q_val!r}')
            self.assertContains(resp, 'SFS00100', msg_prefix=f'Expected SFS00100 for {q_val!r}')
            self.assertContains(resp, '01 Jan 1990', msg_prefix=f'Expected Date of Birth display for {q_val!r}')

        # 2. Cross-tenant isolation on Policy Payment (both ID and DOB)
        self.client.force_login(other_owner)
        for q_cross in ('9001015009086', '1990-01-01'):
            resp_cross = self.client.get(pay_url, {'q': q_cross})
            self.assertEqual(resp_cross.status_code, 200)
            self.assertContains(resp_cross, 'No policy or member found')

        # 3. Payment List & Payment History find Sipho Dlamini / SFS00100 by encrypted SA ID AND Date of Birth
        self.client.force_login(self.superuser)
        for search_val in ('9001015009086', '01/01/1990'):
            resp_list = self.client.get(reverse('payments:payment_list'), {'search': search_val})
            self.assertEqual(resp_list.status_code, 200)
            self.assertContains(resp_list, 'Sipho Dlamini')
            self.assertContains(resp_list, 'SFS00100')

            resp_hist = self.client.get(reverse('payments:payment_history'), {'search': search_val})
            self.assertEqual(resp_hist.status_code, 200)
            self.assertContains(resp_hist, 'Sipho Dlamini')
            self.assertContains(resp_hist, 'SFS00100')

        # 4. New User Setup renders compact dark cards without washed-out bg-blue-50/40 or bg-green-50/40
        resp_user = self.client.get(reverse('settings:user_create'))
        self.assertEqual(resp_user.status_code, 200)
        self.assertNotContains(resp_user, 'bg-blue-50/40')
        self.assertNotContains(resp_user, 'bg-green-50/40')
        self.assertContains(resp_user, 'Agent Profile (Optional)')
        self.assertContains(resp_user, 'Client Signup Link (Optional)')

    def test_alphanumeric_policy_search_no_false_id_matches_and_cover_month_dropdown(self):
        from django.utils import timezone
        from members.services_policy_search import search_policies

        # Create ALBS00101 and an unrelated policy whose member ID contains '00101'
        mem_albs = Member.objects.create(
            first_name='Sue',
            last_name='Strydom',
            id_number='5401060072084',
            date_of_birth=date(1954, 1, 6),
            gender='Female',
            phone_number='0820001111',
        )
        pol_albs = Policy.objects.create(
            member=mem_albs,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='ALBS00101',
            membership_number='ALBS00101',
            status='active',
            is_complete=True,
            inception_date=date(2026, 12, 1),
            start_date=date(2027, 1, 1),
            cover_amount=Decimal('20000.00'),
            premium_amount=Decimal('314.00'),
        )
        mem_decoy = Member.objects.create(
            first_name='Decoy',
            last_name='Member',
            id_number='0001015009081',
            date_of_birth=date(2000, 1, 1),
            gender='Male',
            phone_number='0820002222',
        )
        Policy.objects.create(
            member=mem_decoy,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='TFIB50000918',
            membership_number='TFIB50000918',
            status='active',
            is_complete=True,
            inception_date=date(2026, 12, 1),
            start_date=date(2027, 1, 1),
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('150.00'),
        )

        # Alphanumeric query must NOT match decoy via stripped digits '00101'
        qs, _ = search_policies(Policy.objects.all(), 'ALBS00101')
        self.assertEqual(list(qs.values_list('policy_number', flat=True)), ['ALBS00101'])

        # Numeric SA ID searches still work
        qs_id, _ = search_policies(Policy.objects.all(), '0001015009081')
        self.assertEqual(list(qs_id.values_list('policy_number', flat=True)), ['TFIB50000918'])
        qs_part, _ = search_policies(Policy.objects.all(), '000101')
        self.assertEqual(list(qs_part.values_list('policy_number', flat=True)), ['TFIB50000918'])

        # Allocate January 2027 as already paid on ALBS00101
        jan_pay = Payment.objects.create(
            member=mem_albs,
            policy=pol_albs,
            amount=Decimal('314.00'),
            date=date(2026, 12, 11),
            payment_method='EFT',
            status='COMPLETED',
        )
        PaymentAllocation.objects.create(
            payment=jan_pay,
            policy=pol_albs,
            member=mem_albs,
            scheme=self.scheme,
            plan=self.plan,
            coverage_month=date(2027, 1, 1),
            allocated_amount=Decimal('314.00'),
            allocation_status='ALLOCATED',
        )

        self.client.force_login(self.superuser)
        pay_url = reverse('payments:policy_payment')
        resp = self.client.get(pay_url, {'q': 'ALBS00101'})
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'Multiple matching policies')
        self.assertNotContains(resp, 'TFIB50000918')
        self.assertContains(resp, 'select name="payment-coverage_month"')
        self.assertNotContains(resp, 'type="month"')
        self.assertContains(resp, 'January 2027 (Paid)')
        self.assertContains(resp, 'value="2027-02-01" selected')

        # Posting with dropdown value creates allocation for February 2027
        post_resp = self.client.post(f'{pay_url}?q=ALBS00101', {
            'submit_payment': '1',
            'payment-amount': '314.00',
            'payment-payment_method': 'BANK_TRANSFER',
            'payment-date': timezone.now().date().isoformat(),
            'payment-coverage_month': '2027-02-01',
            'payment-status': 'COMPLETED',
            'payment-reference_number': 'REF-FEB-27',
            'payment-notes': '',
        })
        self.assertEqual(post_resp.status_code, 200)
        feb_alloc = PaymentAllocation.objects.filter(
            policy=pol_albs,
            coverage_month=date(2027, 2, 1),
            allocation_status='ALLOCATED',
        ).select_related('payment').first()
        self.assertIsNotNone(feb_alloc)
        self.assertContains(post_resp, 'February 2027 (Paid)')
        self.assertContains(post_resp, 'value="2027-03-01" selected')

        # Instant receipt card rendered right on Make Payment screen
        feb_pmt = feb_alloc.payment
        receipt_pdf_url = reverse('payments:receipt_pdf', kwargs={'pk': feb_pmt.pk})
        receipt_email_url = reverse('payments:receipt_email', kwargs={'pk': feb_pmt.pk})
        self.assertContains(post_resp, 'Payment Recorded — Receipt Ready')
        self.assertContains(post_resp, receipt_pdf_url)
        self.assertContains(post_resp, f'{receipt_pdf_url}?inline=1')
        self.assertContains(post_resp, receipt_email_url)
        self.assertContains(post_resp, f'name="next" value="{pay_url}?q=ALBS00101"')

        # Inline receipt preview returns PDF with Content-Disposition: inline
        r_inline = self.client.get(receipt_pdf_url, {'inline': '1'})
        self.assertEqual(r_inline.status_code, 200)
        self.assertEqual(r_inline['Content-Type'], 'application/pdf')
        self.assertIn('inline;', r_inline['Content-Disposition'])

        # Default download remains attachment
        r_att = self.client.get(receipt_pdf_url)
        self.assertEqual(r_att.status_code, 200)
        self.assertIn('attachment;', r_att['Content-Disposition'])

        # Email receipt redirects back to Make Payment when `next` is supplied
        r_email = self.client.post(receipt_email_url, {
            'email': 'sue@example.com',
            'next': f'{pay_url}?q=ALBS00101',
        })
        self.assertEqual(r_email.status_code, 302)
        self.assertEqual(r_email['Location'], f'{pay_url}?q=ALBS00101')
