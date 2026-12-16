import io
import zlib
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from dateutil.relativedelta import relativedelta
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook

from audit.models import AuditLog
from branches.models import Bank, Branch
from members.communications.models import EmailLog, SMSLog, WhatsAppLog
from members.models import Beneficiary, Dependent, Member, Policy, PolicyNote
from settings_app.models import Agent, PlanMemberTier
from utils.pdf_fonts import pdf_has_embedded_fonts
from members.models_public_enrollment import EnrollmentLink, PublicApplication
from members.utils_public_enrollment import convert_application_to_policy
from payments.models import Payment, PaymentAllocation
from payments.views_paid_policies import _match_policy
from schemes.models import Plan, Scheme


class Stage2PolicyServicingAndEnrollmentTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.superuser = User.objects.create_user(
            username='admin_s2', password='password123', is_superuser=True, is_staff=True
        )
        self.g_branch_owner, _ = Group.objects.get_or_create(name='Branch Owner')
        self.g_auditor, _ = Group.objects.get_or_create(name='Compliance Auditor')

        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch_a = Branch.objects.create(name='KZN Branch', bank=self.bank, code='KZN01')
        self.branch_b = Branch.objects.create(name='Cape Branch', bank=self.bank, code='WC01')

        self.scheme_a = Scheme.objects.create(
            branch=self.branch_a,
            name='Shepstone Funeral Scheme',
            prefix='SFS',
            registration_no='REG-SFS',
            fsp_number='FSP-SFS',
            email='sfs@example.com',
            phone='0390001111',
            debit_order_no='DO-SFS',
            account_no='620001111',
        )
        self.plan_a = Plan.objects.create(
            name='SFS Family R30k',
            template_code='SFS30K',
            scheme=self.scheme_a,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('195.00'),
            main_premium=Decimal('195.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('85.00'),
            admin_fee=Decimal('25.00'),
            scheme_fee=Decimal('15.00'),
            office_fee=Decimal('10.00'),
            waiting_period=6,
            lapse_period=2,
        )
        self.member = Member.objects.create(
            first_name='Sipho',
            last_name='Dlamini',
            id_number='9001015009087',
            gender='Male',
            date_of_birth=date(1990, 1, 1),
            phone_number='0821234567',
            email='sipho@example.com',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='SFS00001',
            membership_number='SFS00001',
            underwriter_policy_number='CL-2026-99881',
            status='active',
            start_date=date(2026, 1, 1),
            inception_date=date(2026, 2, 1),
            cover_date=date(2026, 8, 1),
            payment_method='EFT',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('195.00'),
        )

        self.other_branch_owner = User.objects.create_user(
            username='wc_owner', password='password123', branch=self.branch_b
        )
        self.other_branch_owner.groups.add(self.g_branch_owner)

        self.auditor = User.objects.create_user(username='auditor_s2', password='password123')
        self.auditor.groups.add(self.g_auditor)

    # ── 1. Hyphen & Underscore URL Aliases ────────────────────────────────────
    def test_hyphenated_url_aliases_do_not_404(self):
        self.client.force_login(self.superuser)

        # /import-data/ai-branch-import/ redirects cleanly to /import_data/ai-branch-import/
        resp_imp = self.client.get('/import-data/ai-branch-import/', follow=True)
        self.assertEqual(resp_imp.status_code, 200)

        # /reports/insurer-bordereau/ and /reports/reconciliation-summary/ resolve directly (200)
        resp_b = self.client.get('/reports/insurer-bordereau/')
        self.assertEqual(resp_b.status_code, 200)

        resp_r = self.client.get('/reports/reconciliation-summary/')
        self.assertEqual(resp_r.status_code, 200)

    # ── 2. Underwriter Policy Number: Search, Detail Edit, Paid Match & Bordereau
    def test_underwriter_policy_number_find_edit_match_and_bordereau(self):
        self.client.force_login(self.superuser)

        # Exact-match search on underwriter_policy_number redirects straight to policy_detail
        resp_jump = self.client.get(f"{reverse('members:find_policy')}?q=CL-2026-99881")
        self.assertRedirects(resp_jump, reverse('members:policy_detail', args=[self.policy.id]))

        # Partial search on underwriter_policy_number displays policy in results table
        resp_list = self.client.get(f"{reverse('members:find_policy')}?q=9988")
        self.assertEqual(resp_list.status_code, 200)
        self.assertContains(resp_list, 'CL-2026-99881')
        self.assertContains(resp_list, 'Sipho Dlamini')

        # Edit underwriter_policy_number on Policy & Servicing tab -> persists + creates PolicyNote & AuditLog
        resp_edit = self.client.post(
            f"{reverse('members:policy_detail', args=[self.policy.id])}?tab=policy",
            {
                'save_policy': '1',
                'tab': 'policy',
                'policy-scheme': self.scheme_a.pk,
                'policy-plan': self.plan_a.pk,
                'policy-membership_number': 'SFS00001',
                'policy-uw_membership_number': self.policy.uw_membership_number or '',
                'policy-underwriter_policy_number': 'CL-2026-NEW777',
                'policy-member_branch': 'Port Shepstone',
                'policy-start_date': '2026-01-01',
                'policy-inception_date': '2026-02-01',
                'policy-cover_date': '2026-08-01',
                'policy-status': 'active',
                'policy-servicing_notes': 'Updated UW ref from Clientele schedule.',
            },
        )
        self.assertEqual(resp_edit.status_code, 302)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.underwriter_policy_number, 'CL-2026-NEW777')
        self.assertTrue(PolicyNote.objects.filter(policy=self.policy, category='underwriting').exists())
        self.assertTrue(AuditLog.objects.filter(object_id=str(self.policy.pk), action='update').exists())

        # Paid Policies matching accepts underwriter_policy_number!
        matched, _ = _match_policy('CL-2026-NEW777', Policy.objects.all())
        self.assertEqual(matched.pk, self.policy.pk)

        # Insurer Bordereau renders UW Policy No
        pay = Payment.objects.create(
            policy=self.policy, member=self.member, amount=Decimal('195.00'),
            date=date(2026, 6, 5), payment_method='EFT', status='COMPLETED',
        )
        PaymentAllocation.objects.create(
            payment=pay, policy=self.policy, member=self.member,
            scheme=self.scheme_a, branch=self.branch_a, plan=self.plan_a,
            coverage_month=date(2026, 6, 1), allocated_amount=Decimal('195.00'),
            retail_premium=Decimal('195.00'), underwriter_premium=Decimal('85.00'),
            underwriter_name='Clientele', admin_fee=Decimal('25.00'),
            allocation_status='ALLOCATED',
        )
        resp_bord = self.client.get(f"{reverse('reports:insurer_bordereau_report')}?cover_month=2026-06")
        self.assertEqual(resp_bord.status_code, 200)
        self.assertContains(resp_bord, 'CL-2026-NEW777')

    # ── 3. Cancel & Reinstate Policy Lifecycle + Permissions ──────────────────
    def test_cancel_and_reinstate_policy_lifecycle_and_permissions(self):
        # Cross-branch owner & read-only auditor are blocked (403)
        self.client.force_login(self.other_branch_owner)
        resp_403 = self.client.post(
            reverse('members:cancel_policy', args=[self.policy.id]),
            {'cancellation_reason': 'Unauthorized'},
        )
        self.assertEqual(resp_403.status_code, 403)

        self.client.force_login(self.auditor)
        resp_aud = self.client.post(
            reverse('members:cancel_policy', args=[self.policy.id]),
            {'cancellation_reason': 'Read only'},
        )
        self.assertEqual(resp_aud.status_code, 403)

        # Superuser cancels policy
        self.client.force_login(self.superuser)
        resp_cancel = self.client.post(
            reverse('members:cancel_policy', args=[self.policy.id]),
            {'cancellation_reason': 'Member requested cancellation'},
        )
        self.assertEqual(resp_cancel.status_code, 302, msg=resp_cancel.content.decode('utf-8', 'ignore')[:400])
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.status, 'cancelled')
        self.assertEqual(self.policy.cancelled_by, self.superuser)
        self.assertEqual(self.policy.cancellation_reason, 'Member requested cancellation')
        self.assertTrue(PolicyNote.objects.filter(policy=self.policy, category='cancellation').exists())

        # Superuser reinstates policy
        resp_reinstate = self.client.post(
            reverse('members:reinstate_policy', args=[self.policy.id]),
            {'reinstatement_notes': 'Arrears paid in full', 'new_status': 'active'},
        )
        self.assertEqual(resp_reinstate.status_code, 302)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.status, 'active')
        self.assertEqual(self.policy.lapse_warning, 'none')
        self.assertEqual(self.policy.reinstated_by, self.superuser)
        self.assertTrue(PolicyNote.objects.filter(policy=self.policy, category='reinstatement').exists())

    # ── 4. Policy Notes & Communications (BulkSMS / Email / WhatsApp) ─────────
    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_policy_notes_and_communications_dispatch(self):
        self.client.force_login(self.superuser)

        # Add note
        resp_add = self.client.post(
            reverse('members:add_policy_note', args=[self.policy.id]),
            {
                'content': 'Confirmed banking details over phone.',
                'category': 'billing',
                'priority': 'high',
                'tags': 'debit-order,verified',
                'important': '1',
                'follow_up': '1',
            },
        )
        self.assertEqual(resp_add.status_code, 302)
        note = PolicyNote.objects.get(policy=self.policy, category='billing')
        self.assertTrue(note.is_important)
        self.assertTrue(note.needs_follow_up)
        self.assertEqual(note.tag_list, ['debit-order', 'verified'])

        # Notes tab renders the saved note
        resp_notes_tab = self.client.get(f"{reverse('members:policy_detail', args=[self.policy.id])}?tab=notes")
        self.assertEqual(resp_notes_tab.status_code, 200)
        self.assertContains(resp_notes_tab, 'Confirmed banking details over phone.')

        # Delete note
        resp_del = self.client.post(reverse('members:delete_policy_note', args=[self.policy.id, note.id]))
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(PolicyNote.objects.filter(pk=note.id).exists())

        # Send SMS (mocked in test mode via env patch)
        with patch.dict('os.environ', {'OTP_TEST_MODE': 'True'}):
            resp_sms = self.client.post(
                reverse('members:send_sms', args=[self.policy.id]),
                {'to': '0821234567', 'message': 'Reminder: Your June premium is due.'},
            )
        self.assertEqual(resp_sms.status_code, 302)
        sms = SMSLog.objects.get(policy=self.policy)
        self.assertEqual(sms.phone_number, '+27821234567')
        self.assertEqual(sms.status, 'TEST')
        self.assertEqual(sms.sent_by, self.superuser)

        # Send Email
        resp_email = self.client.post(
            reverse('members:send_email', args=[self.policy.id]),
            {'to': 'sipho@example.com', 'subject': 'Policy Schedule', 'body': 'Please find your policy details.'},
        )
        self.assertEqual(resp_email.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        email_log = EmailLog.objects.get(policy=self.policy)
        self.assertEqual(email_log.status, 'SENT')

        # Send WhatsApp (logged fallback when Twilio isn't configured)
        resp_wa = self.client.post(
            reverse('members:send_whatsapp', args=[self.policy.id]),
            {'to': '0821234567', 'message': 'Hello Sipho, welcome to Legacy Guard.'},
        )
        self.assertEqual(resp_wa.status_code, 302)
        self.assertTrue(WhatsAppLog.objects.filter(policy=self.policy, phone_number='+27821234567').exists())

        # Communications tab renders all 3 logs without NoReverseMatch
        resp_comm = self.client.get(f"{reverse('members:policy_detail', args=[self.policy.id])}?tab=communications")
        self.assertEqual(resp_comm.status_code, 200)
        self.assertContains(resp_comm, 'Reminder: Your June premium is due.')
        self.assertContains(resp_comm, 'Policy Schedule')
        self.assertContains(resp_comm, 'Hello Sipho, welcome to Legacy Guard.')

    # ── 5. convert_application_to_policy Dates, Sequential Membership No & UW No
    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_convert_application_sets_dates_sequential_membership_no_and_uw_policy_no(self):
        link = EnrollmentLink.objects.create(scheme=self.scheme_a, branch=self.branch_a, created_by=self.superuser)
        app = PublicApplication.objects.create(
            enrollment_link=link,
            scheme=self.scheme_a,
            plan=self.plan_a,
            first_name='Thandi',
            last_name='Mkhize',
            email='thandi@example.com',
            phone_number='0839876543',
            id_number='9404040009082',
            date_of_birth=date(1994, 4, 4),
            gender='Female',
            marital_status='Single',
            payment_method='EFT',
            status='approved',
            submitted_at=timezone.now(),
        )

        ok, converted = convert_application_to_policy(
            app,
            reviewed_by=self.superuser,
            underwriter_policy_number='CL-2026-55001',
        )
        self.assertTrue(ok, msg=str(converted))

        # Sequential numbering after existing SFS00001 -> SFS00002
        self.assertEqual(converted.membership_number, 'SFS00002')
        self.assertEqual(converted.policy_number, 'SFS00002')
        self.assertEqual(converted.underwriter_policy_number, 'CL-2026-55001')

        # Lifecycle dates & waiting-period status (plan_a has 6-month waiting period)
        self.assertIsNotNone(converted.start_date)
        self.assertEqual(converted.inception_date.day, 1)
        self.assertEqual(converted.cover_date, converted.inception_date + relativedelta(months=6))
        self.assertEqual(converted.status, 'waiting')
        self.assertEqual(converted.cover_amount, Decimal('30000.00'))
        self.assertEqual(converted.premium_amount, Decimal('195.00'))
        self.assertTrue(PolicyNote.objects.filter(policy=converted, category='servicing').exists())

    # ── 6. AI Branch Importer Captures & Commits Underwriter Policy Number ────
    def test_ai_branch_importer_commits_underwriter_policy_number(self):
        self.client.force_login(self.superuser)
        wb = Workbook()
        ws = wb.active
        ws.title = 'Shepstone'
        ws.append([
            'Policy Number', 'Underwriter Policy Number', 'Relationship Type',
            'Full Names', 'Surname', 'ID Number', 'Plan Name', 'Cellphone',
        ])
        ws.append([
            'SFS00999', 'CL-IMPORT-8841', 'Main member',
            'Bongani', 'Ndlovu', '9001015009086', 'SFS Family R30k', '0825551234',
        ])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        upload = SimpleUploadedFile(
            'schedule_uw.xlsx',
            buf.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp_stage = self.client.post(
            reverse('import_data:branch_ai_import'),
            {
                'branch': self.branch_a.pk,
                'default_scheme': self.scheme_a.pk,
                'ai_provider': 'heuristic',
                'import_file': upload,
            },
        )
        self.assertEqual(resp_stage.status_code, 302)

        from import_data.models import BranchAIImportBatch
        batch = BranchAIImportBatch.objects.latest('id')
        row = batch.rows.first()
        self.assertEqual(row.underwriter_policy_number, 'CL-IMPORT-8841')

        resp_commit = self.client.post(
            reverse('import_data:branch_ai_import_commit', args=[batch.pk]),
            {'auto_create_schemes': 'on', 'skip_errors': 'on'},
        )
        self.assertEqual(resp_commit.status_code, 302)
        batch.refresh_from_db()
        self.assertEqual(
            batch.committed_policies,
            1,
            msg=f"status={batch.status} row_val={row.validation_status}:{row.validation_notes} rel={row.relationship_type}",
        )
        imported_policy = Policy.objects.get(membership_number='SFS00999')
        self.assertEqual(imported_policy.underwriter_policy_number, 'CL-IMPORT-8841')

    # ── 7. Policy Detail Certificate Download & Tenant Scoping ────────────────
    def test_certificate_download_returns_real_pdf_and_enforces_scope(self):
        cert_url = reverse('members:download_policy_certificate', args=[self.policy.pk])

        self.client.force_login(self.other_branch_owner)
        resp_forbidden = self.client.get(cert_url)
        self.assertEqual(resp_forbidden.status_code, 403)

        self.client.force_login(self.superuser)
        resp_ok = self.client.get(cert_url)
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok['Content-Type'], 'application/pdf')
        pdf_bytes = b''.join(resp_ok.streaming_content)
        self.assertTrue(pdf_bytes.startswith(b'%PDF'))
        self.assertTrue(pdf_has_embedded_fonts(pdf_bytes))

    # ── 8. Personal & Address Tabs Display & Persist Safely ───────────────────
    def test_personal_and_address_tabs_display_and_save_independently(self):
        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.pk])

        # Personal tab displays real member data
        resp_personal = self.client.get(f"{detail_url}?tab=personal")
        self.assertEqual(resp_personal.status_code, 200)
        self.assertContains(resp_personal, 'Sipho Dlamini')
        self.assertContains(resp_personal, '9001015009087')
        self.assertContains(resp_personal, 'sipho@example.com')

        # Save address first
        resp_addr_post = self.client.post(
            f"{detail_url}?tab=address",
            {
                'tab': 'address',
                'save_address': '1',
                'address-physical_address_line_1': '45 Marine Parade',
                'address-physical_address_line_2': 'Unit 3',
                'address-physical_address_city': 'Durban',
                'address-physical_address_postal_code': '4001',
            },
        )
        self.assertEqual(resp_addr_post.status_code, 302)
        self.member.refresh_from_db()
        self.assertEqual(self.member.physical_address_line_1, '45 Marine Parade')
        self.assertEqual(self.member.physical_address_city, 'Durban')

        resp_addr_get = self.client.get(f"{detail_url}?tab=address")
        self.assertEqual(resp_addr_get.status_code, 200)
        self.assertContains(resp_addr_get, '45 Marine Parade')
        self.assertContains(resp_addr_get, 'physical_address_line_1')

        # Edit personal details without wiping physical address
        resp_pers_post = self.client.post(
            f"{detail_url}?tab=personal",
            {
                'tab': 'personal',
                'save_personal': '1',
                'personal-first_name': 'Sipho',
                'personal-last_name': 'Dlamini',
                'personal-id_number': '9001015009086',
                'personal-gender': 'Male',
                'personal-date_of_birth': '1990-01-01',
                'personal-phone_number': '0829998888',
                'personal-whatsapp_number': '0829998888',
                'personal-email': 'sipho.updated@example.com',
            },
        )
        self.assertEqual(resp_pers_post.status_code, 302)
        self.member.refresh_from_db()
        self.assertEqual(self.member.email, 'sipho.updated@example.com')
        self.assertEqual(self.member.physical_address_line_1, '45 Marine Parade')

    # ── 9. Dependents & Beneficiaries Display, Add & Delete ───────────────────
    def test_dependents_and_beneficiaries_tabs_display_and_crud(self):
        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.pk])

        PlanMemberTier.objects.create(
            plan=self.plan_a,
            user_type='Extended',
            age_from=18,
            age_to=64,
            cover=Decimal('10000.00'),
            premium=Decimal('55.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('25.00'),
        )

        # Add Extended dependent via tab POST -> recalculates policy premium
        resp_dep = self.client.post(
            f"{detail_url}?tab=dependents",
            {
                'tab': 'dependents',
                'save_dependent': '1',
                'dep-relationship': 'Extended Family',
                'dep-first_name': 'Nomsa',
                'dep-last_name': 'Dlamini',
                'dep-date_of_birth': '1980-05-10',
                'dep-gender': 'Female',
            },
        )
        self.assertEqual(resp_dep.status_code, 302)
        dep = Dependent.objects.get(policy=self.policy, first_name='Nomsa')
        self.assertEqual(dep.premium_amount, Decimal('55.00'))
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.premium_amount, Decimal('250.00'))

        resp_dep_get = self.client.get(f"{detail_url}?tab=dependents")
        self.assertContains(resp_dep_get, 'Nomsa Dlamini')
        self.assertContains(resp_dep_get, 'Extended Family')
        self.assertContains(resp_dep_get, '+R55.00/mo')

        # Delete dependent -> premium returns to base 195.00
        resp_dep_del = self.client.post(
            f"{detail_url}?tab=dependents",
            {'tab': 'dependents', 'delete_dep_id': str(dep.pk)},
        )
        self.assertEqual(resp_dep_del.status_code, 302)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.premium_amount, Decimal('195.00'))

        # Add beneficiary and verify real fields render
        resp_ben = self.client.post(
            f"{detail_url}?tab=beneficiaries",
            {
                'tab': 'beneficiaries',
                'save_beneficiary': '1',
                'ben-first_name': 'Thandi',
                'ben-last_name': 'Mkhize',
                'ben-id_number': '9404040009081',
                'ben-relationship_to_main_member': 'Sister',
                'ben-share': '100',
            },
        )
        self.assertEqual(resp_ben.status_code, 302)
        ben = Beneficiary.objects.get(policy=self.policy, first_name='Thandi')
        resp_ben_get = self.client.get(f"{detail_url}?tab=beneficiaries")
        self.assertContains(resp_ben_get, 'Thandi Mkhize')
        self.assertContains(resp_ben_get, '9404040009081')
        self.assertContains(resp_ben_get, 'Sister')
        self.assertContains(resp_ben_get, '100%')

        # Delete beneficiary
        resp_ben_del = self.client.post(
            f"{detail_url}?tab=beneficiaries",
            {'tab': 'beneficiaries', 'delete_ben_id': str(ben.pk)},
        )
        self.assertEqual(resp_ben_del.status_code, 302)
        self.assertFalse(Beneficiary.objects.filter(pk=ben.pk).exists())

    # ── 10. Brand-New Policy Lapse Risk, Payment Method, Comms & AI Summary ───
    def test_payment_tab_no_false_lapse_warning_comms_and_ai_summary(self):
        self.client.force_login(self.superuser)
        today = timezone.now().date()
        fresh_policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='SFS00099',
            membership_number='SFS00099',
            status='waiting',
            start_date=today,
            inception_date=today + relativedelta(days=20),
            cover_date=today + relativedelta(months=6),
            payment_method='EFT',
            eft_agreed=True,
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('195.00'),
        )

        # Fresh policy must NOT trigger lapse risk warning
        self.assertEqual(fresh_policy.check_lapse_risk(), 'none')
        detail_url = reverse('members:policy_detail', args=[fresh_policy.pk])
        resp_pay = self.client.get(f"{detail_url}?tab=payment")
        self.assertEqual(resp_pay.status_code, 200)
        self.assertContains(resp_pay, 'Configured Payment Method')
        self.assertContains(resp_pay, 'EFT')
        self.assertNotContains(resp_pay, 'Lapse Risk Warning')

        # Updating configured payment method via payment_form persists cleanly
        resp_pay_post = self.client.post(
            f"{detail_url}?tab=payment",
            {'tab': 'payment', 'save_payment': '1', 'payment-payment_method': 'EASYPAY'},
        )
        self.assertEqual(resp_pay_post.status_code, 302)
        fresh_policy.refresh_from_db()
        self.assertEqual(fresh_policy.payment_method, 'EASYPAY')

        # Overdue unpaid policy (> 35 days after inception) DOES trigger warning
        overdue_policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='SFS00100',
            membership_number='SFS00100',
            status='active',
            start_date=today - relativedelta(days=45),
            inception_date=today - relativedelta(days=45),
            cover_date=today + relativedelta(months=5),
            payment_method='EFT',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('195.00'),
        )
        self.assertEqual(overdue_policy.check_lapse_risk(), 'warning')
        resp_overdue = self.client.get(f"{reverse('members:policy_detail', args=[overdue_policy.pk])}?tab=payment")
        self.assertContains(resp_overdue, 'Lapse Risk Warning')

        # Communications tab shows sender address & free WhatsApp launch
        resp_comm = self.client.get(f"{detail_url}?tab=communications")
        self.assertContains(resp_comm, 'Sending from:')
        self.assertContains(resp_comm, 'Open in WhatsApp (Free Click-to-Chat)')

        # AI Summary tab & endpoint work for admin
        resp_ai_tab = self.client.get(f"{detail_url}?tab=ai_summary")
        self.assertContains(resp_ai_tab, 'Generate Summary')
        resp_ai_api = self.client.post(reverse('members:generate_policy_summary', args=[fresh_policy.pk]))
        self.assertEqual(resp_ai_api.status_code, 200)
        ai_payload = resp_ai_api.json()
        self.assertTrue(ai_payload['success'])
        self.assertIn('Policy Overview', ai_payload['summary'])

    # ── 11. Blank/Fontless PDF Detection & Auto-Heal Replacement ──────────────
    def test_fontless_pdf_is_rejected_and_auto_healed_on_certificate_download(self):
        from django.core.files.base import ContentFile
        from members.services_policy_pricing import recalculate_policy_pricing
        from members.utils.pdf_generator import _fallback_pdf_bytes

        # 1. Compressed /BaseFont without /FontFile2 or /FontFile3 must return False
        broken_stream = zlib.compress(b'1 0 obj << /Type /Font /BaseFont /NimbusSans-Regular >> endobj')
        padding = b'%' + (b'x' * 520) + b'\n'
        broken_pdf = b'%PDF-1.4\n' + padding + b'stream\n' + broken_stream + b'\nendstream\n%%EOF'
        self.assertFalse(pdf_has_embedded_fonts(broken_pdf))

        # 2. Compressed /FontFile2 and _fallback_pdf_bytes must return True
        tt_stream = zlib.compress(b'1 0 obj << /FontName /DejaVuSans /FontFile2 5 0 R >> endobj')
        valid_tt_pdf = b'%PDF-1.4\n' + padding + b'stream\n' + tt_stream + b'\nendstream\n%%EOF'
        self.assertTrue(pdf_has_embedded_fonts(valid_tt_pdf))

        fallback_pdf = _fallback_pdf_bytes(self.policy, recalculate_policy_pricing(self.policy, save=False))
        self.assertTrue(pdf_has_embedded_fonts(fallback_pdf))

        # 3. Stored broken PDF on Policy.document triggers auto-regeneration + no-store header
        self.policy.document.save(f'LegacyPolicy_{self.policy.policy_number}.pdf', ContentFile(broken_pdf), save=True)
        self.client.force_login(self.superuser)
        cert_url = reverse('members:download_policy_certificate', args=[self.policy.pk])
        resp = self.client.get(cert_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertIn('no-store', resp.get('Cache-Control', ''))
        healed_bytes = b''.join(resp.streaming_content)
        self.assertNotEqual(healed_bytes, broken_pdf)
        self.assertTrue(pdf_has_embedded_fonts(healed_bytes))

    # ── 12. Agent Management Layout, Referrals & Commission Tracking ──────────
    def test_agent_management_layout_and_referrals_commission_report(self):
        agent_a = Agent.objects.create(
            scheme=self.scheme_a,
            full_name='Edwin',
            surname='Surendorff',
            contact_number='0821112222',
            email='edwin@example.com',
            commission_percentage=10.0,
            address1='1 Main',
            address2='Suburb',
            address3='Durban',
            code='4001',
        )
        self.policy.underwritten_by = agent_a
        self.policy.save(update_fields=['underwritten_by'])

        pay = Payment.objects.create(
            policy=self.policy, member=self.member, amount=Decimal('195.00'),
            date=date(2026, 6, 5), payment_method='EFT', status='COMPLETED',
        )
        PaymentAllocation.objects.create(
            payment=pay, policy=self.policy, member=self.member,
            scheme=self.scheme_a, branch=self.branch_a, plan=self.plan_a,
            coverage_month=date(2026, 6, 1), allocated_amount=Decimal('195.00'),
            retail_premium=Decimal('195.00'), agent_commission=Decimal('19.50'),
            allocation_status='ALLOCATED',
        )

        # Cross-branch owner cannot view another scheme's agent referrals
        self.client.force_login(self.other_branch_owner)
        resp_forbidden = self.client.get(reverse('settings:agent_referrals_detail', args=[agent_a.pk]))
        self.assertEqual(resp_forbidden.status_code, 403)

        self.client.force_login(self.superuser)
        resp_mgmt = self.client.get(reverse('settings:agent'))
        self.assertEqual(resp_mgmt.status_code, 200)
        html_mgmt = resp_mgmt.content.decode('utf-8')
        # Single unified Existing Agents table (no duplicate mini table)
        self.assertEqual(html_mgmt.count('Existing Agents ('), 1)
        self.assertContains(resp_mgmt, '10%')
        self.assertContains(resp_mgmt, '1 referred (1 active)')
        self.assertContains(resp_mgmt, 'Est. R19.50/mo')
        self.assertContains(resp_mgmt, 'Paid: R19.50')

        resp_ref = self.client.get(reverse('settings:agent_referrals'))
        self.assertEqual(resp_ref.status_code, 200)
        self.assertContains(resp_ref, 'Edwin Surendorff')
        self.assertContains(resp_ref, 'Sipho Dlamini')
        self.assertContains(resp_ref, '10% of retail')
        self.assertContains(resp_ref, 'R19.50')

        resp_csv = self.client.get(f"{reverse('settings:agent_referrals_detail', args=[agent_a.pk])}?export=csv")
        self.assertEqual(resp_csv.status_code, 200)
        self.assertIn('Sipho Dlamini', resp_csv.content.decode('utf-8'))
        self.assertIn('19.50', resp_csv.content.decode('utf-8'))

    # ── 13. Policy Upgrade & Insurer Amendment Logging ────────────────────────
    def test_policy_upgrade_spouse_and_dependent_amendments_appear_for_insurer(self):
        family_plan = Plan.objects.create(
            name='SFS Family R30k Plus',
            template_code='SFSFAM30K',
            scheme=self.scheme_a,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('290.00'),
            main_premium=Decimal('290.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('130.00'),
            spouses_allowed=1,
            children_allowed=6,
            waiting_period=6,
            lapse_period=2,
        )
        PlanMemberTier.objects.create(
            plan=family_plan,
            user_type='Spouse',
            age_from=18,
            age_to=64,
            cover=Decimal('30000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('30000.00'),
            underwriter_premium=Decimal('0.00'),
        )
        PlanMemberTier.objects.create(
            plan=family_plan,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover=Decimal('10000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('10000.00'),
            underwriter_premium=Decimal('0.00'),
        )

        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.pk])

        # 1. Upgrade Member Only -> Family plan on Policy & Servicing tab
        resp_upgrade = self.client.post(
            f"{detail_url}?tab=policy",
            {
                'save_policy': '1',
                'tab': 'policy',
                'policy-scheme': self.scheme_a.pk,
                'policy-plan': family_plan.pk,
                'policy-membership_number': 'SFS00001',
                'policy-underwriter_policy_number': 'CL-2026-99881',
                'policy-start_date': '2026-01-01',
                'policy-inception_date': '2026-02-01',
                'policy-cover_date': '2026-08-01',
                'policy-status': 'active',
                'amendment_reason': 'Upgraded from Member Only to Family',
            },
        )
        self.assertEqual(resp_upgrade.status_code, 302)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.plan_id, family_plan.pk)
        self.assertEqual(self.policy.premium_amount, Decimal('290.00'))

        # 2. Add Spouse on Dependents tab
        resp_spouse = self.client.post(
            f"{detail_url}?tab=dependents",
            {
                'save_spouse': '1',
                'tab': 'dependents',
                'spouse-spouse_first_name': 'Zanele',
                'spouse-spouse_last_name': 'Dlamini',
                'spouse-spouse_id_number': '9404040009081',
                'spouse-spouse_gender': 'Female',
                'spouse-spouse_date_of_birth': '1994-04-04',
            },
        )
        self.assertEqual(resp_spouse.status_code, 302)
        self.member.refresh_from_db()
        self.assertEqual(self.member.spouse_first_name, 'Zanele')

        # 3. Add Child on Dependents tab
        resp_child = self.client.post(
            f"{detail_url}?tab=dependents",
            {
                'save_dependent': '1',
                'tab': 'dependents',
                'dep-relationship': 'Child',
                'dep-first_name': 'Lundi',
                'dep-last_name': 'Dlamini',
                'dep-date_of_birth': '2018-03-10',
                'dep-gender': 'Male',
            },
        )
        self.assertEqual(resp_child.status_code, 302)
        self.assertEqual(Dependent.objects.filter(policy=self.policy, first_name='Lundi').count(), 1)

        # 4. Amendments Report exposes all 3 changes clearly for the insurer
        resp_amend = self.client.get(reverse('reports:amendments_report'))
        self.assertEqual(resp_amend.status_code, 200)
        self.assertContains(resp_amend, 'Plan Upgraded / Amended')
        self.assertContains(resp_amend, 'Upgraded from Member Only to Family')
        self.assertContains(resp_amend, 'Spouse Added')
        self.assertContains(resp_amend, 'Zanele Dlamini')
        self.assertContains(resp_amend, 'Dependent Added')
        self.assertContains(resp_amend, 'Lundi Dlamini')

    def test_weasyprint_pdf_generator_passes_full_fonts_flag(self):
        with patch('weasyprint.HTML.write_pdf', return_value=None) as mock_write:
            self.client.force_login(self.superuser)
            resp = self.client.get(reverse('members:download_policy_certificate', args=[self.policy.pk]))
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(mock_write.called)
            self.assertTrue(mock_write.call_args.kwargs.get('full_fonts'))

    # ── 14. Executive Policy Certificate Content & 1st-of-Next-Month Inception
    def test_executive_certificate_uses_main_member_scheme_branding_and_next_month_inception(self):
        from unittest.mock import MagicMock
        from members.utils.pdf_generator import _compute_certificate_dates, generate_policy_document

        # Policy applied on the 1st of a month still incepts on the 1st of the NEXT month
        may1_policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='SFS00888',
            membership_number='SFS00888',
            status='waiting',
            start_date=date(2026, 5, 1),
            payment_method='EFT',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('195.00'),
        )
        dates = _compute_certificate_dates(may1_policy)
        self.assertEqual(dates['issue_date'], date(2026, 5, 1))
        self.assertEqual(dates['inception_date'], date(2026, 6, 1))
        self.assertEqual(dates['cover_date'], date(2026, 12, 1))

        # convert_application_to_policy also strictly sets inception to 1st of next month
        link = EnrollmentLink.objects.create(scheme=self.scheme_a, branch=self.branch_a, created_by=self.superuser)
        app_may1 = PublicApplication.objects.create(
            enrollment_link=link,
            scheme=self.scheme_a,
            plan=self.plan_a,
            first_name='Nolwazi',
            last_name='Zulu',
            email='nolwazi@example.com',
            phone_number='0831112233',
            id_number='9404040009081',
            date_of_birth=date(1994, 4, 4),
            gender='Female',
            marital_status='Single',
            payment_method='EFT',
            status='approved',
            submitted_at=timezone.make_aware(timezone.datetime(2026, 5, 1, 9, 0)),
        )
        ok, converted = convert_application_to_policy(app_may1, reviewed_by=self.superuser)
        self.assertTrue(ok, msg=str(converted))
        self.assertEqual(converted.start_date, date(2026, 5, 1))
        self.assertEqual(converted.inception_date, date(2026, 6, 1))

        # Rendered PDF HTML says "Main Member" (never "Policyholder"), shows scheme FSP + monogram + EFT bank info
        captured_html = {}
        fake_html = MagicMock()
        def _capture_html(*args, **kwargs):
            captured_html['html'] = kwargs.get('string', '')
            return fake_html
        fake_html.write_pdf.side_effect = lambda buf, **kw: buf.write(b'%PDF-1.4\n/FontFile2\n%%EOF')

        with patch('members.utils.pdf_generator._get_weasyprint', return_value=(_capture_html, MagicMock())):
            generate_policy_document(may1_policy)

        rendered = captured_html.get('html', '')
        self.assertIn('Main Member Information', rendered)
        self.assertNotIn('Policyholder', rendered)
        self.assertIn('Shepstone Funeral Scheme', rendered)
        self.assertIn('FSP No: FSP-SFS', rendered)
        self.assertIn('Issue / Application Date', rendered)
        self.assertIn('01 May 2026', rendered)
        self.assertIn('01 June 2026', rendered)
        self.assertIn('01 December 2026', rendered)
        self.assertIn('620001111', rendered)

    # ── 15. EasyPay Luhn Generation, Auto-Repair, Certificate & Reconciliation
    def test_easypay_luhn_generation_repair_certificate_and_reconciliation(self):
        from unittest.mock import MagicMock
        from django.core.files.uploadedfile import SimpleUploadedFile
        from members.utils.pdf_generator import generate_policy_document
        from payments.models import Payment, PaymentAllocation
        from payments.views_paid_policies import _match_policy
        from utils.easypay import (
            ensure_valid_easypay_number,
            format_easypay_display,
            generate_easypay_number,
            verify_easypay_luhn,
        )

        # 1. Standard Luhn verification & receiver resolution
        ep_default = generate_easypay_number('6730', receiver_id='5047')
        self.assertEqual(len(ep_default), 18)
        self.assertTrue(ep_default.startswith('95047'))
        self.assertTrue(verify_easypay_luhn(ep_default))
        # The old buggy Luhn digit ('2') is rejected by verify_easypay_luhn
        self.assertFalse(verify_easypay_luhn('950470000000067302'))

        # Per-scheme easypay_biller_code takes precedence over default settings
        self.scheme_a.easypay_biller_code = '6123'
        self.scheme_a.save(update_fields=['easypay_biller_code'])

        # 2. Existing policy with broken Luhn EasyPay number is auto-repaired on certificate generation
        Policy.objects.filter(pk=self.policy.pk).update(
            payment_method='EFT',
            easypay_number='950470000000067302',  # invalid Luhn + old receiver
        )
        self.policy.refresh_from_db()
        self.assertFalse(verify_easypay_luhn(self.policy.easypay_number))

        captured_html = {}
        fake_html = MagicMock()
        def _capture_html(*args, **kwargs):
            captured_html['html'] = kwargs.get('string', '')
            return fake_html
        fake_html.write_pdf.side_effect = lambda buf, **kw: buf.write(b'%PDF-1.4\n/FontFile2\n%%EOF')

        with patch('members.utils.pdf_generator._get_weasyprint', return_value=(_capture_html, MagicMock())):
            generate_policy_document(self.policy)

        self.policy.refresh_from_db()
        self.assertTrue(self.policy.easypay_number.startswith('96123'))
        self.assertTrue(verify_easypay_luhn(self.policy.easypay_number))

        # 3. EFT Certificate displays BOTH full EFT Banking Details AND EasyPay Reference
        rendered = captured_html.get('html', '')
        self.assertIn('EFT Banking Details', rendered)
        self.assertIn('Shepstone Funeral Scheme', rendered)
        self.assertIn('620001111', rendered)
        self.assertIn('EasyPay Pay-Point Reference', rendered)
        self.assertIn(format_easypay_display(self.policy.easypay_number), rendered)

        # 4. Find Policy exact match & Paid Policies Input match by EasyPay number
        self.client.force_login(self.superuser)
        resp_find = self.client.get(reverse('members:find_policy'), {'q': self.policy.easypay_number})
        self.assertEqual(resp_find.status_code, 302)
        self.assertIn(reverse('members:policy_detail', args=[self.policy.pk]), resp_find['Location'])

        matched, _ = _match_policy(self.policy.easypay_number, Policy.objects.all())
        self.assertIsNotNone(matched)
        self.assertEqual(matched.pk, self.policy.pk)

        # Payment tab always displays the EasyPay Pay-Point Reference even for EFT policies
        resp_pay_tab = self.client.get(f"{reverse('members:policy_detail', args=[self.policy.pk])}?tab=payment")
        self.assertEqual(resp_pay_tab.status_code, 200)
        self.assertContains(resp_pay_tab, format_easypay_display(self.policy.easypay_number))
        self.assertContains(resp_pay_tab, '620001111')

        # 5. Unified EasyPay CSV Import reconciles by EasyPay number into Payment + PaymentAllocation (deduped)
        csv_body = (
            'reference,amount,date\n'
            f'{self.policy.easypay_number},195.00,2026-06-02\n'
        ).encode('utf-8')
        upload = SimpleUploadedFile('easypay_june.csv', csv_body, content_type='text/csv')
        resp_import = self.client.post(
            reverse('payments:import_payments'),
            {'import_type': 'EASYPAY', 'file': upload},
            follow=True,
        )
        self.assertEqual(resp_import.status_code, 200)
        ep_payments = Payment.objects.filter(policy=self.policy, payment_method='EASYPAY', status='COMPLETED')
        self.assertEqual(ep_payments.count(), 1)
        self.assertEqual(ep_payments.first().amount, Decimal('195.00'))
        self.assertTrue(PaymentAllocation.objects.filter(payment=ep_payments.first(), policy=self.policy).exists())

        # Re-uploading the exact same EasyPay file skips duplicates
        upload2 = SimpleUploadedFile('easypay_june.csv', csv_body, content_type='text/csv')
        self.client.post(
            reverse('payments:import_payments'),
            {'import_type': 'EASYPAY', 'file': upload2},
            follow=True,
        )
        self.assertEqual(
            Payment.objects.filter(policy=self.policy, payment_method='EASYPAY', status='COMPLETED').count(),
            1,
        )

    # ── 16. Universal Find Policy Lookup (Encrypted IDs, Names, Phones, Linked Lives, Suggestions & Export)
    def test_find_policy_all_lookup_ways_including_encrypted_ids_and_suggestions(self):
        from utils.easypay import ensure_valid_easypay_number, format_easypay_display

        self.member.passport_number = 'ZA99887766'
        self.member.whatsapp_number = '+27712223344'
        self.member.spouse_first_name = 'Nomvula'
        self.member.spouse_last_name = 'Dlamini'
        self.member.spouse_id_number = '9202020008084'
        self.member.save()

        agent = Agent.objects.create(
            full_name='Edwin',
            surname='Surendorff',
            scheme=self.scheme_a,
        )
        self.policy.underwritten_by = agent
        self.policy.save(update_fields=['underwritten_by'])
        self.scheme_a.easypay_biller_code = '5047'
        self.scheme_a.save(update_fields=['easypay_biller_code'])
        ep = ensure_valid_easypay_number(self.policy, save=True)

        Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Thabo',
            last_name='Dlamini',
            id_number='1503035001082',
            gender='Male',
            date_of_birth=date(2015, 3, 3),
        )
        Beneficiary.objects.create(
            policy=self.policy,
            relationship_to_main_member='Spouse',
            first_name='Gugu',
            last_name='Ndlovu',
            id_number='8805050004089',
            share=100,
        )

        self.client.force_login(self.superuser)
        find_url = reverse('members:find_policy')

        # A. Search queries that should list SFS00001 cleanly (including encrypted IDs & phones)
        queries_expected_reason = [
            ('9001015009087', 'Main Member ID'),
            ('900101 5009 087', 'Main Member ID'),
            ('900101', 'Main Member ID'),
            ('ZA99887766', 'Main Member Passport'),
            ('Sipho Dlamini', 'Main Member'),
            ('+27821234567', 'Phone / WhatsApp'),
            ('0712223344', 'Phone / WhatsApp'),
            ('1990-01-01', 'Date of Birth'),
            ('01/01/1990', 'Date of Birth'),
            ('Nomvula Dlamini', 'Spouse'),
            ('9202020008084', 'Spouse ID'),
            ('Thabo Dlamini', 'Dependent (Thabo Dlamini)'),
            ('1503035001082', 'Dependent ID (Thabo Dlamini)'),
            ('Gugu Ndlovu', 'Beneficiary (Gugu Ndlovu)'),
            ('8805050004089', 'Beneficiary ID (Gugu Ndlovu)'),
            ('Edwin Surendorff', 'Referring Agent'),
            ('Clientele', 'Plan / Underwriter'),
        ]
        for query_val, expected_reason in queries_expected_reason:
            resp = self.client.get(find_url, {'q': query_val})
            self.assertEqual(resp.status_code, 200, msg=f"Failed HTTP 200 for query={query_val!r}")
            self.assertContains(resp, 'SFS00001', msg_prefix=f"Expected SFS00001 for query={query_val!r}")
            self.assertContains(
                resp,
                f"Matched: {expected_reason}",
                msg_prefix=f"Expected match reason badge for query={query_val!r}",
            )

        # B. Exact EasyPay (formatted with spaces) and UW Policy Number jump directly to Policy Detail
        for direct_q in (format_easypay_display(ep), ep, 'CL-2026-99881', 'SFS00001'):
            resp_direct = self.client.get(find_url, {'q': direct_q})
            self.assertEqual(resp_direct.status_code, 302, msg=f"Expected direct redirect for {direct_q!r}")
            self.assertIn(reverse('members:policy_detail', args=[self.policy.pk]), resp_direct['Location'])

        # C. Live autocomplete suggestions API supports encrypted ID numbers & is tenant-scoped
        sugg_url = reverse('members:search_suggestions')
        resp_sugg = self.client.get(sugg_url, {'q': '9001015009087'})
        self.assertEqual(resp_sugg.status_code, 200)
        sugg_data = resp_sugg.json()
        self.assertEqual(len(sugg_data['suggestions']), 1)
        self.assertEqual(sugg_data['suggestions'][0]['text'], 'Sipho Dlamini')
        self.assertIn('Main Member ID', sugg_data['suggestions'][0]['extra'])

        # Cross-tenant isolation: Cape branch owner gets 0 results & 0 suggestions for KZN member ID
        self.client.force_login(self.other_branch_owner)
        resp_cross = self.client.get(find_url, {'q': '9001015009087'})
        self.assertEqual(resp_cross.status_code, 200)
        self.assertNotContains(resp_cross, 'SFS00001')

        resp_cross_sugg = self.client.get(sugg_url, {'q': '9001015009087'})
        self.assertEqual(resp_cross_sugg.status_code, 200)
        self.assertEqual(resp_cross_sugg.json()['suggestions'], [])

        # D. CSV export respects universal search (including encrypted ID number)
        self.client.force_login(self.superuser)
        resp_csv = self.client.get(reverse('members:export_search_results'), {'q': '9001015009087', 'format': 'csv'})
        self.assertEqual(resp_csv.status_code, 200)
        csv_text = resp_csv.content.decode('utf-8')
        self.assertIn('SFS00001', csv_text)
        self.assertIn('9001015009087', csv_text)

    # ── 17. AI Search Assistant (Permissions, Direct ID & NL Filter Translation)
    def test_ai_search_assistant_permissions_direct_id_and_natural_language_filters(self):
        ai_url = reverse('members:ai_search_assistant')
        find_url = reverse('members:find_policy')

        Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Thabo',
            last_name='Dlamini',
            gender='Male',
            date_of_birth=date(2015, 3, 3),
        )

        # 1. Compliance Auditor does NOT have permission (403)
        self.client.force_login(self.auditor)
        resp_denied = self.client.post(ai_url, {'query': '9001015009087'})
        self.assertEqual(resp_denied.status_code, 403)
        self.assertFalse(resp_denied.json()['success'])

        # 2. Superuser can run direct ID lookup via AI Search even without OpenAI key or AIUserConsent row
        self.client.force_login(self.superuser)
        resp_id = self.client.post(ai_url, {'query': '9001015009087'})
        self.assertEqual(resp_id.status_code, 200)
        payload_id = resp_id.json()
        self.assertTrue(payload_id['success'])
        self.assertEqual(payload_id['filters'], {'q': '9001015009087'})
        resp_find_id = self.client.get(find_url, payload_id['filters'])
        self.assertContains(resp_find_id, 'SFS00001')

        # 3. Natural-language query maps to real find_policy query params & returns matching policy
        nl_query = 'Find all active EFT policies under Shepstone with dependents and no spouse joined in 2026'
        with patch('members.views_ai_search._maybe_enhance_with_llm', return_value=None):
            resp_nl = self.client.post(ai_url, {'query': nl_query})
        self.assertEqual(resp_nl.status_code, 200)
        payload_nl = resp_nl.json()
        self.assertTrue(payload_nl['success'])
        filters = payload_nl['filters']
        self.assertEqual(filters.get('status'), 'active')
        self.assertEqual(filters.get('payment_method'), 'EFT')
        self.assertEqual(filters.get('scheme'), str(self.scheme_a.id))
        self.assertEqual(filters.get('has_dependents'), 'yes')
        self.assertEqual(filters.get('has_spouse'), 'no')
        self.assertEqual(filters.get('date_from'), '2026-01-01')

        resp_find_nl = self.client.get(find_url, filters)
        self.assertEqual(resp_find_nl.status_code, 200)
        self.assertContains(resp_find_nl, 'SFS00001')
        self.assertContains(resp_find_nl, 'Dependents: Yes')
        self.assertContains(resp_find_nl, 'Spouse: No')

        # 4. Branch Owner is allowed, and tenant-scoping prevents resolving another branch's scheme
        self.client.force_login(self.other_branch_owner)
        with patch('members.views_ai_search._maybe_enhance_with_llm', return_value=None):
            resp_branch_nl = self.client.post(ai_url, {'query': 'Find active policies under Shepstone'})
        self.assertEqual(resp_branch_nl.status_code, 200)
        branch_filters = resp_branch_nl.json()['filters']
        self.assertNotIn('scheme', branch_filters)

    # ── 18. Incomplete Applications Queue (Scoping, Resume, Discard, Sidebar)
    def test_incomplete_applications_scoping_resume_delete_and_hidden_public_menu(self):
        inc_url = reverse('members:incomplete_applications')

        # 1. Anonymous user is redirected to login
        anon_res = self.client.get(inc_url)
        self.assertEqual(anon_res.status_code, 302)

        draft_member = Member.objects.create(
            first_name='Lindiwe',
            last_name='Mkhize',
            id_number='9105050007083',
            gender='Female',
            date_of_birth=date(1991, 5, 5),
            phone_number='0835554444',
        )
        agent = Agent.objects.create(full_name='Edwin', surname='Agent', scheme=self.scheme_a)
        draft_policy = Policy.objects.create(
            member=draft_member,
            scheme=self.scheme_a,
            plan=self.plan_a,
            underwritten_by=agent,
            is_complete=False,
        )
        Beneficiary.objects.create(
            policy=draft_policy,
            relationship_to_main_member='Spouse',
            first_name='Bongani',
            last_name='Mkhize',
            share=100,
        )

        # 2. Superuser sees member full name, scheme, agent, Step 6 resume link, search by ID, & NO Public Applications sidebar item
        self.client.force_login(self.superuser)
        res = self.client.get(inc_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Lindiwe Mkhize')
        self.assertContains(res, 'Shepstone Funeral Scheme')
        self.assertContains(res, 'Edwin Agent')
        self.assertContains(res, 'Step 6: Payment')
        self.assertContains(res, reverse('members:step6_payment_options', args=[draft_policy.pk]))
        self.assertNotContains(res, 'No member assigned')
        self.assertNotContains(res, 'aria-label="Public Applications"')

        # Search by encrypted ID works
        res_search = self.client.get(inc_url, {'q': '9105050007083'})
        self.assertEqual(res_search.status_code, 200)
        self.assertContains(res_search, 'Lindiwe Mkhize')

        # 3. Cross-tenant isolation: Cape branch owner cannot see or delete KZN branch's draft
        self.client.force_login(self.other_branch_owner)
        res_other = self.client.get(inc_url)
        self.assertEqual(res_other.status_code, 200)
        self.assertNotContains(res_other, 'Lindiwe Mkhize')

        del_other = self.client.post(reverse('members:delete_incomplete_application', args=[draft_policy.pk]))
        self.assertEqual(del_other.status_code, 404)
        self.assertTrue(Policy.objects.filter(pk=draft_policy.pk).exists())

        # 4. Authorized delete removes draft, while completed policy (is_complete=True) returns 404
        self.policy.is_complete = True
        self.policy.save(update_fields=['is_complete'])
        self.client.force_login(self.superuser)

        del_completed = self.client.post(reverse('members:delete_incomplete_application', args=[self.policy.pk]))
        self.assertEqual(del_completed.status_code, 404)
        self.assertTrue(Policy.objects.filter(pk=self.policy.pk).exists())

        del_draft = self.client.post(reverse('members:delete_incomplete_application', args=[draft_policy.pk]))
        self.assertRedirects(del_draft, inc_url)
        self.assertFalse(Policy.objects.filter(pk=draft_policy.pk).exists())

    # ── 18. Complete 1-by-1 Policy Detail Audit Logging ──────────────────────
    def test_all_policy_detail_edits_appear_on_amendments_report(self):
        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.pk])
        agent = Agent.objects.create(full_name='Nomvula', surname='Khumalo', scheme=self.scheme_a)

        # 1. Personal Details edit
        resp_personal = self.client.post(
            f"{detail_url}?tab=personal",
            {
                'save_personal': '1',
                'personal-title': 'Mr',
                'personal-first_name': 'Sipho',
                'personal-last_name': 'Mthembu',
                'personal-id_number': '9001015009086',
                'personal-gender': 'Male',
                'personal-date_of_birth': '1990-01-01',
                'personal-phone_number': '0829991111',
                'personal-email': 'mthembu@example.com',
            },
        )
        self.assertEqual(resp_personal.status_code, 302)

        # 2. Address edit
        resp_address = self.client.post(
            f"{detail_url}?tab=address",
            {
                'save_address': '1',
                'address-physical_address_line_1': '12 Voortrekker Road',
                'address-physical_address_line_2': 'Unit 4',
                'address-physical_address_city': 'Greytown',
                'address-physical_address_postal_code': '3250',
            },
        )
        self.assertEqual(resp_address.status_code, 302)

        # 3. Beneficiary add, edit, remove
        resp_ben_add = self.client.post(
            f"{detail_url}?tab=beneficiaries",
            {
                'save_beneficiary': '1',
                'ben-id_number': '8706270097086',
                'ben-first_name': 'Thandi',
                'ben-last_name': 'Mthembu',
                'ben-relationship_to_main_member': 'Spouse',
                'ben-share': '100',
            },
        )
        self.assertEqual(resp_ben_add.status_code, 302)
        ben = Beneficiary.objects.get(policy=self.policy, first_name='Thandi')

        resp_ben_edit = self.client.post(
            f"{detail_url}?tab=beneficiaries&edit_ben_id={ben.pk}",
            {
                'update_beneficiary': '1',
                'edit_ben_id': str(ben.pk),
                'edit_ben-id_number': '8706270097086',
                'edit_ben-first_name': 'Thandiwe',
                'edit_ben-last_name': 'Mthembu',
                'edit_ben-relationship_to_main_member': 'Spouse',
                'edit_ben-share': '80',
            },
        )
        self.assertEqual(resp_ben_edit.status_code, 302)

        resp_ben_del = self.client.post(
            f"{detail_url}?tab=beneficiaries",
            {'delete_ben_id': str(ben.pk)},
        )
        self.assertEqual(resp_ben_del.status_code, 302)

        # 4. Payment method + bank details edit (account number masked)
        resp_payment = self.client.post(
            f"{detail_url}?tab=payment",
            {
                'save_payment': '1',
                'payment-payment_method': 'DEBIT_ORDER',
                'payment-bank': str(self.bank.pk),
                'payment-branch_code': '250655',
                'payment-account_holder_name': 'S Mthembu',
                'payment-account_number': '62000123456',
                'payment-debit_instruction_day': '25',
            },
        )
        self.assertEqual(resp_payment.status_code, 302)

        # 5. Referring agent update on Policy tab
        resp_policy = self.client.post(
            f"{detail_url}?tab=policy",
            {
                'save_policy': '1',
                'policy-scheme': self.scheme_a.pk,
                'policy-plan': self.plan_a.pk,
                'policy-membership_number': self.policy.membership_number,
                'policy-underwriter_policy_number': self.policy.underwriter_policy_number,
                'policy-underwritten_by': str(agent.pk),
                'policy-status': 'active',
                'amendment_reason': 'Assigned field agent',
            },
        )
        self.assertEqual(resp_policy.status_code, 302)

        # Verify all 5 change categories appear on Amendments Report without leaking full account number
        resp_report = self.client.get(reverse('reports:amendments_report'), {'search': self.policy.membership_number})
        self.assertEqual(resp_report.status_code, 200)
        self.assertContains(resp_report, 'Member Surname')
        self.assertContains(resp_report, 'Mthembu')
        self.assertContains(resp_report, 'Member Physical Address')
        self.assertContains(resp_report, '12 Voortrekker Road, Unit 4, Greytown, 3250')
        self.assertContains(resp_report, 'Beneficiary Added')
        self.assertContains(resp_report, 'Beneficiary Updated')
        self.assertContains(resp_report, 'Beneficiary Removed')
        self.assertContains(resp_report, 'Payment Method')
        self.assertContains(resp_report, 'DEBIT_ORDER')
        self.assertContains(resp_report, 'Bank Account Number')
        self.assertContains(resp_report, '****3456')
        self.assertNotContains(resp_report, '62000123456')
        self.assertContains(resp_report, 'Referring Agent')
        self.assertContains(resp_report, 'Nomvula Khumalo')

    # ── 19. Superuser / Administrator Permanent Policy Deletion ───────────────
    def test_permanent_policy_deletion_permissions_guards_payfast_and_audit(self):
        from claims.models import Claim

        User = get_user_model()
        g_admin, _ = Group.objects.get_or_create(name='Administrator')
        g_scheme_mgr, _ = Group.objects.get_or_create(name='Scheme Manager')
        g_internal, _ = Group.objects.get_or_create(name='Internal Admin')

        admin_user = User.objects.create_user(username='admin_del', password='password123', is_staff=True)
        admin_user.groups.add(g_admin)

        branch_owner_a = User.objects.create_user(
            username='kzn_owner_del', password='password123', branch=self.branch_a
        )
        branch_owner_a.groups.add(self.g_branch_owner)

        scheme_mgr_a = User.objects.create_user(username='kzn_sm_del', password='password123')
        scheme_mgr_a.groups.add(g_scheme_mgr)
        scheme_mgr_a.assigned_schemes.add(self.scheme_a)

        internal_a = User.objects.create_user(username='kzn_int_del', password='password123')
        internal_a.groups.add(g_internal)
        internal_a.assigned_schemes.add(self.scheme_a)

        Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Lindiwe',
            last_name='Dlamini',
            gender='Female',
            date_of_birth=date(2015, 5, 10),
        )
        Beneficiary.objects.create(
            policy=self.policy,
            id_number='8706270097086',
            first_name='Thandi',
            last_name='Dlamini',
            relationship_to_main_member='Spouse',
            share=100,
        )
        Payment.objects.create(
            policy=self.policy,
            member=self.member,
            amount=Decimal('195.00'),
            date=date(2026, 6, 1),
            payment_method='EFT',
            status='COMPLETED',
        )
        PolicyNote.objects.create(policy=self.policy, created_by=self.superuser, content='Test note')

        delete_url = reverse('members:delete_policy', args=[self.policy.pk])
        detail_policy_url = f"{reverse('members:policy_detail', args=[self.policy.pk])}?tab=policy"

        # 1. Branch Owner, Scheme Manager, Internal Admin, and Compliance Auditor get 403 and do not see Danger Zone
        for restricted_user in (branch_owner_a, scheme_mgr_a, internal_a, self.auditor):
            self.client.force_login(restricted_user)
            tab_resp = self.client.get(detail_policy_url)
            self.assertEqual(tab_resp.status_code, 200)
            self.assertNotContains(tab_resp, 'Danger Zone')
            post_resp = self.client.post(
                delete_url,
                {
                    'delete_reason': 'Unauthorized attempt',
                    'confirm_policy_number': self.policy.membership_number,
                },
            )
            self.assertEqual(post_resp.status_code, 403)
            self.assertTrue(Policy.objects.filter(pk=self.policy.pk).exists())

        # 2. Superuser sees Danger Zone, but blank reason or wrong confirmation is rejected
        self.client.force_login(self.superuser)
        su_tab_resp = self.client.get(detail_policy_url)
        self.assertEqual(su_tab_resp.status_code, 200)
        self.assertContains(su_tab_resp, 'Danger Zone')

        bad_reason_resp = self.client.post(
            delete_url,
            {'delete_reason': '   ', 'confirm_policy_number': self.policy.membership_number},
        )
        self.assertRedirects(bad_reason_resp, detail_policy_url)
        self.assertTrue(Policy.objects.filter(pk=self.policy.pk).exists())

        bad_confirm_resp = self.client.post(
            delete_url,
            {'delete_reason': 'Test cleanup', 'confirm_policy_number': 'WRONG-CODE'},
        )
        self.assertRedirects(bad_confirm_resp, detail_policy_url)
        self.assertTrue(Policy.objects.filter(pk=self.policy.pk).exists())

        # 3. Approved or paid claim blocks permanent deletion
        settled_claim = Claim.objects.create(
            policy=self.policy,
            member=self.member,
            amount=Decimal('10000.00'),
            approved_amount=Decimal('10000.00'),
            status=Claim.APPROVED,
        )
        blocked_resp = self.client.post(
            delete_url,
            {'delete_reason': 'Test cleanup', 'confirm_policy_number': self.policy.membership_number},
        )
        self.assertRedirects(blocked_resp, detail_policy_url)
        self.assertTrue(Policy.objects.filter(pk=self.policy.pk).exists())
        settled_claim.delete()

        # 4. Superuser deletes policy with active PayFast subscription + orphan test member -> cascades & logs AuditLog
        self.policy.payfast_token = 'pf-tok-12345'
        self.policy.payfast_status = 'ACTIVE'
        self.policy.save(update_fields=['payfast_token', 'payfast_status'])

        member_pk = self.member.pk
        policy_pk = self.policy.pk
        with patch('payments.services_payfast.cancel_payfast_subscription', return_value=(True, 'Cancelled')) as mock_pf:
            ok_resp = self.client.post(
                delete_url,
                {
                    'delete_reason': 'Remove test policy',
                    'confirm_policy_number': self.policy.membership_number,
                    'delete_orphan_member': '1',
                },
            )
            mock_pf.assert_called_once()

        self.assertRedirects(ok_resp, reverse('members:find_policy'))
        self.assertFalse(Policy.objects.filter(pk=policy_pk).exists())
        self.assertFalse(Member.objects.filter(pk=member_pk).exists())
        self.assertFalse(Dependent.objects.filter(policy_id=policy_pk).exists())
        self.assertFalse(Beneficiary.objects.filter(policy_id=policy_pk).exists())
        self.assertFalse(Payment.objects.filter(policy_id=policy_pk).exists())

        audit_entry = AuditLog.objects.filter(action=AuditLog.ACTION_DELETE, object_id=str(policy_pk)).first()
        self.assertIsNotNone(audit_entry)
        self.assertEqual(audit_entry.data['reason'], 'Remove test policy')
        self.assertTrue(audit_entry.data['deleted_member'])
        self.assertEqual(audit_entry.data['payments_deleted'], 1)
        self.assertEqual(audit_entry.data['dependents_deleted'], 1)
        self.assertEqual(audit_entry.data['beneficiaries_deleted'], 1)

        # 5. Administrator can delete one policy while preserving a member who has another policy
        shared_member = Member.objects.create(
            first_name='Nomsa',
            last_name='Zulu',
            id_number='9202025009083',
            gender='Female',
            date_of_birth=date(1992, 2, 2),
            phone_number='0831112222',
        )
        p_keep = Policy.objects.create(
            member=shared_member,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='SFS00002',
            membership_number='SFS00002',
            status='active',
            payment_method='EFT',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('195.00'),
        )
        p_remove = Policy.objects.create(
            member=shared_member,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='SFS00003',
            membership_number='SFS00003',
            status='active',
            payment_method='EFT',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('195.00'),
        )

        self.client.force_login(admin_user)
        admin_del_resp = self.client.post(
            reverse('members:delete_policy', args=[p_remove.pk]),
            {
                'delete_reason': 'Duplicate policy test',
                'confirm_policy_number': 'SFS00003',
                'delete_orphan_member': '1',
            },
        )
        self.assertRedirects(admin_del_resp, reverse('members:find_policy'))
        self.assertFalse(Policy.objects.filter(pk=p_remove.pk).exists())
        self.assertTrue(Policy.objects.filter(pk=p_keep.pk).exists())
        self.assertTrue(Member.objects.filter(pk=shared_member.pk).exists())

    def test_payment_tab_chart_includes_current_month_and_distinguishes_payfast_onceoff(self):
        import json
        import re
        from members.views_ai import calculate_payment_statistics as calc_ai_stats
        from members.views_policy_detail import calculate_payment_statistics as calc_detail_stats

        today = timezone.localdate()
        current_month_label = today.strftime('%b %Y')

        Payment.objects.create(
            policy=self.policy,
            member=self.member,
            amount=Decimal('168.00'),
            date=today,
            payment_method='PAYFAST',
            status='COMPLETED',
            reference_number='PF-REC-001',
            notes='PayFast recurring payment',
        )
        Payment.objects.create(
            policy=self.policy,
            member=self.member,
            amount=Decimal('5.00'),
            date=today,
            payment_method='PAYFAST',
            status='COMPLETED',
            reference_number='PF-ONCE-001',
            notes='PayFast once-off payment (Arrears)',
        )

        detail_stats = calc_detail_stats(self.policy)
        ai_stats = calc_ai_stats(self.policy)

        for stats in (detail_stats, ai_stats):
            self.assertEqual(len(stats['monthly_payments']), 12)
            self.assertEqual(stats['monthly_payments'][-1]['month'], current_month_label)
            self.assertAlmostEqual(stats['monthly_payments'][-1]['amount'], 173.0)

        self.client.force_login(self.superuser)
        resp = self.client.get(f"{reverse('members:policy_detail', args=[self.policy.pk])}?tab=payment")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        match = re.search(
            r'<script id="monthly-payments-data" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        chart_data = json.loads(match.group(1))
        self.assertEqual(len(chart_data), 12)
        self.assertEqual(chart_data[-1]['month'], current_month_label)
        self.assertAlmostEqual(chart_data[-1]['amount'], 173.0)

        self.assertIn('PayFast Once-Off', html)
        self.assertIn('PayFast Recurring Card', html)

    def test_policy_detail_sa_id_autofills_dob_and_gender(self):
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

        female_id = make_sa_id('850714', 2000)   # 1985-07-14, Female
        spouse_male_id = make_sa_id('820319', 6000)  # 1982-03-19, Male
        dep_female_id = make_sa_id('041105', 1200)  # 2004-11-05, Female

        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.id])

        resp_personal = self.client.get(f"{detail_url}?tab=personal")
        self.assertEqual(resp_personal.status_code, 200)
        self.assertContains(resp_personal, 'id="personal-id-status"')
        self.assertContains(resp_personal, 'function parseSaId')

        resp_deps = self.client.get(f"{detail_url}?tab=dependents")
        self.assertEqual(resp_deps.status_code, 200)
        self.assertContains(resp_deps, 'wireSaIdAutofill')
        self.assertContains(resp_deps, 'id_spouse-spouse_id_number')
        self.assertContains(resp_deps, 'id_dep-id_number')

        # 1. Edit Main Member with a new SA ID while old DOB/gender are posted
        resp_post_personal = self.client.post(
            f"{detail_url}?tab=personal",
            {
                'save_personal': '1',
                'tab': 'personal',
                'personal-title': 'Mrs',
                'personal-first_name': 'Sipho',
                'personal-last_name': 'Dlamini',
                'personal-id_number': female_id,
                'personal-passport_number': '',
                'personal-date_of_birth': '1990-01-01',
                'personal-gender': 'Male',
                'personal-phone_number': '0821234567',
                'personal-whatsapp_number': '',
                'personal-email': 'sipho@example.com',
                'personal-marital_status': '',
                'personal-nationality': '',
                'personal-country_of_birth': '',
                'personal-country_of_residence': '',
            },
        )
        self.assertEqual(resp_post_personal.status_code, 302)
        self.member.refresh_from_db()
        self.assertEqual(self.member.id_number, female_id)
        self.assertEqual(self.member.date_of_birth, date(1985, 7, 14))
        self.assertEqual(self.member.gender, 'Female')

        # 2. Save Spouse with blank DOB & gender -> derived from Spouse SA ID
        resp_post_spouse = self.client.post(
            f"{detail_url}?tab=dependents",
            {
                'save_spouse': '1',
                'tab': 'dependents',
                'spouse-spouse_first_name': 'Thabo',
                'spouse-spouse_last_name': 'Dlamini',
                'spouse-spouse_id_number': spouse_male_id,
                'spouse-spouse_passport_number': '',
                'spouse-spouse_date_of_birth': '',
                'spouse-spouse_gender': '',
                'spouse-spouse_phone_number': '0829998888',
                'spouse-spouse_email': '',
            },
        )
        self.assertEqual(resp_post_spouse.status_code, 302)
        self.member.refresh_from_db()
        self.assertEqual(self.member.spouse_id_number, spouse_male_id)
        self.assertEqual(self.member.spouse_date_of_birth, date(1982, 3, 19))
        self.assertEqual(self.member.spouse_gender, 'Male')

        # 3. Edit an existing Dependent with a new SA ID while old DOB & gender are posted
        dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Lindiwe',
            last_name='Dlamini',
            gender='Male',
            date_of_birth=date(2015, 1, 1),
            id_number=make_sa_id('150101', 6000),
        )
        resp_edit_dep_get = self.client.get(f"{detail_url}?tab=dependents&edit_dep_id={dep.id}")
        self.assertEqual(resp_edit_dep_get.status_code, 200)
        self.assertContains(resp_edit_dep_get, 'id_edit_dep-id_number')

        resp_update_dep = self.client.post(
            f"{detail_url}?tab=dependents&edit_dep_id={dep.id}",
            {
                'update_dependent': '1',
                'tab': 'dependents',
                'edit_dep_id': str(dep.id),
                'edit_dep-relationship': 'Child',
                'edit_dep-id_number': dep_female_id,
                'edit_dep-first_name': 'Lindiwe',
                'edit_dep-last_name': 'Dlamini',
                'edit_dep-gender': 'Male',
                'edit_dep-date_of_birth': '2015-01-01',
            },
        )
        self.assertEqual(resp_update_dep.status_code, 302)
        dep.refresh_from_db()
        self.assertEqual(dep.id_number, dep_female_id)
        self.assertEqual(dep.date_of_birth, date(2004, 11, 5))
        self.assertEqual(dep.gender, 'Female')

    def test_edit_imported_pre_1951_and_blank_gender_dependent_relationship(self):
        from django.contrib.messages import get_messages
        from members.utils import validate_sa_id

        self.assertEqual(validate_sa_id('4612020129084'), (True, date(1946, 12, 2), 'Female'))
        self.assertEqual(validate_sa_id('4001150100083'), (True, date(1940, 1, 15), 'Female'))

        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.id])

        # 1. Pre-1951 imported dependent with blank gender -> change relationship to Extended Family
        dep_pre51 = Dependent.objects.create(
            policy=self.policy,
            relationship='Dependent',
            first_name='Chendramah',
            last_name='Munusamy',
            gender='',
            date_of_birth=date(1946, 12, 2),
            id_number='4612020129084',
        )
        resp_pre51 = self.client.post(
            f"{detail_url}?tab=dependents&edit_dep_id={dep_pre51.id}#edit-dependent-form",
            {
                'update_dependent': '1',
                'tab': 'dependents',
                'edit_dep_id': str(dep_pre51.id),
                'edit_dep-relationship': 'Extended Family',
                'edit_dep-id_number': '4612020129084',
                'edit_dep-first_name': 'Chendramah',
                'edit_dep-last_name': 'Munusamy',
                'edit_dep-gender': '',
                'edit_dep-date_of_birth': '1946-12-02',
            },
        )
        self.assertEqual(resp_pre51.status_code, 302)
        dep_pre51.refresh_from_db()
        self.assertEqual(dep_pre51.relationship, 'Extended Family')
        self.assertEqual(dep_pre51.date_of_birth, date(1946, 12, 2))
        self.assertEqual(dep_pre51.gender, 'Female')

        # 2. Imported dependent without SA ID and blank gender -> change relationship to Extended Family
        dep_no_id = Dependent.objects.create(
            policy=self.policy,
            relationship='Dependent',
            first_name='Fana',
            last_name='Gabela',
            gender='',
            date_of_birth=date(1959, 12, 31),
            id_number='',
        )
        resp_no_id = self.client.post(
            f"{detail_url}?tab=dependents&edit_dep_id={dep_no_id.id}#edit-dependent-form",
            {
                'update_dependent': '1',
                'tab': 'dependents',
                'edit_dep_id': str(dep_no_id.id),
                'edit_dep-relationship': 'Extended Family',
                'edit_dep-id_number': '',
                'edit_dep-first_name': 'Fana',
                'edit_dep-last_name': 'Gabela',
                'edit_dep-gender': '',
                'edit_dep-date_of_birth': '1959-12-31',
            },
        )
        self.assertEqual(resp_no_id.status_code, 302)
        dep_no_id.refresh_from_db()
        self.assertEqual(dep_no_id.relationship, 'Extended Family')

        # 3. Invalid edit surfaces an error alert in messages & rendered HTML
        resp_invalid = self.client.post(
            f"{detail_url}?tab=dependents&edit_dep_id={dep_no_id.id}#edit-dependent-form",
            {
                'update_dependent': '1',
                'tab': 'dependents',
                'edit_dep_id': str(dep_no_id.id),
                'edit_dep-relationship': 'Extended Family',
                'edit_dep-id_number': '1234567890123',
                'edit_dep-first_name': 'Fana',
                'edit_dep-last_name': 'Gabela',
                'edit_dep-gender': '',
                'edit_dep-date_of_birth': '1959-12-31',
            },
        )
        self.assertEqual(resp_invalid.status_code, 200)
        msg_texts = [str(m) for m in get_messages(resp_invalid.wsgi_request)]
        self.assertTrue(any('Could not update dependent' in m for m in msg_texts))
        self.assertContains(resp_invalid, 'Invalid South African ID number')
        self.assertContains(resp_invalid, 'Please fix the highlighted dependent errors below before saving.')

    def test_child_statutory_age_limits_override_flat_child_tiers_and_preview(self):
        import json
        import re
        from members.services_policy_pricing import resolve_dependent_tier

        # 1. Plan with a flat 0-21 R30,000 Child tier still resolves statutory age percentages
        PlanMemberTier.objects.create(
            plan=self.plan_a,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover=Decimal('30000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('30000.00'),
            underwriter_premium=Decimal('0.00'),
        )
        self.assertEqual(resolve_dependent_tier(self.plan_a, 'Child', 0)['cover_amount'], Decimal('3750.00'))
        self.assertEqual(resolve_dependent_tier(self.plan_a, 'Child', 4)['cover_amount'], Decimal('7500.00'))
        self.assertEqual(resolve_dependent_tier(self.plan_a, 'Child', 10)['cover_amount'], Decimal('15000.00'))
        self.assertEqual(resolve_dependent_tier(self.plan_a, 'Child', 16)['cover_amount'], Decimal('30000.00'))

        # 2. Stricter explicit child cap (R5,000 for 1-5) is preserved (never inflated to R7,500)
        stricter_plan = Plan.objects.create(
            name='Strict Child Plan',
            template_code='STRICT30K',
            scheme=self.scheme_a,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('195.00'),
            main_premium=Decimal('195.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('85.00'),
        )
        PlanMemberTier.objects.create(
            plan=stricter_plan,
            user_type='Child',
            age_from=1,
            age_to=5,
            cover=Decimal('5000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('5000.00'),
            underwriter_premium=Decimal('0.00'),
        )
        self.assertEqual(resolve_dependent_tier(stricter_plan, 'Child', 3)['cover_amount'], Decimal('5000.00'))

        # 3. Editing an imported Dependent (stale R30,000 cover) to Child resolves age-limited cover
        today = timezone.localdate()
        dob_age_8 = date(today.year - 8, 1, 1)
        dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Dependent',
            first_name='Amahle',
            last_name='Dlamini',
            gender='Female',
            date_of_birth=dob_age_8,
            id_number='',
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('0.00'),
        )
        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.id])

        resp_get = self.client.get(f"{detail_url}?tab=dependents&edit_dep_id={dep.id}")
        self.assertEqual(resp_get.status_code, 200)
        html = resp_get.content.decode('utf-8')
        match = re.search(r'const depTiers = (\[.*?\]);', html)
        self.assertIsNotNone(match)
        dep_tiers = json.loads(match.group(1))
        child_bands = [(t['age_from'], t['age_to'], t['cover']) for t in dep_tiers if t['canonical_role'] == 'Child']
        self.assertEqual(
            child_bands,
            [(0, 0, 3750.0), (1, 5, 7500.0), (6, 13, 15000.0), (14, 21, 30000.0)],
        )

        resp_post = self.client.post(
            f"{detail_url}?tab=dependents&edit_dep_id={dep.id}",
            {
                'update_dependent': '1',
                'tab': 'dependents',
                'edit_dep_id': str(dep.id),
                'edit_dep-relationship': 'Child',
                'edit_dep-id_number': '',
                'edit_dep-first_name': 'Amahle',
                'edit_dep-last_name': 'Dlamini',
                'edit_dep-gender': 'Female',
                'edit_dep-date_of_birth': dob_age_8.isoformat(),
            },
        )
        self.assertEqual(resp_post.status_code, 302)
        dep.refresh_from_db()
        self.assertEqual(dep.relationship, 'Child')
        self.assertEqual(dep.cover_amount, Decimal('15000.00'))

    def test_policy_detail_flash_messages_consumed_before_branch_ai_import(self):
        dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Sibusiso',
            last_name='Dlamini',
            gender='Male',
            date_of_birth=date(2016, 4, 10),
        )
        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.id])

        resp_update = self.client.post(
            f"{detail_url}?tab=dependents&edit_dep_id={dep.id}",
            {
                'update_dependent': '1',
                'tab': 'dependents',
                'edit_dep_id': str(dep.id),
                'edit_dep-relationship': 'Child',
                'edit_dep-id_number': '',
                'edit_dep-first_name': 'Sibusiso',
                'edit_dep-last_name': 'Dlamini',
                'edit_dep-gender': 'Male',
                'edit_dep-date_of_birth': '2016-04-10',
            },
            follow=True,
        )
        self.assertEqual(resp_update.status_code, 200)
        self.assertContains(resp_update, 'Dependent Sibusiso Dlamini updated')
        self.assertContains(resp_update, 'id="django-flash-messages"')

        resp_import = self.client.get(reverse('import_data:branch_ai_import'))
        self.assertEqual(resp_import.status_code, 200)
        self.assertNotContains(resp_import, 'Dependent Sibusiso Dlamini updated')
        self.assertNotContains(resp_import, 'id="django-flash-messages"')

    def test_included_extended_plan_syncs_extended_cover_and_keeps_child_age_limits(self):
        import json
        import re

        included_plan = Plan.objects.create(
            name='CNT MEMBER + 9 PLAN - (18 - 64) - R30 000',
            template_code='CNT_M9_30K',
            scheme=self.scheme_a,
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
        )
        self.policy.plan = included_plan
        self.policy.cover_amount = Decimal('30000.00')
        self.policy.premium_amount = Decimal('495.00')
        self.policy.save()

        today = timezone.localdate()
        ext_dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Extended Family',
            first_name='Shumani',
            last_name='Raphunga',
            gender='Female',
            date_of_birth=date(1979, 7, 23),
            cover_amount=Decimal('0.00'),
            premium_amount=Decimal('0.00'),
        )
        infant_dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Ondwela',
            last_name='Raphunga',
            gender='Female',
            date_of_birth=today,
            cover_amount=Decimal('0.00'),
            premium_amount=Decimal('0.00'),
        )

        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.id])
        resp = self.client.get(f"{detail_url}?tab=dependents")
        self.assertEqual(resp.status_code, 200)

        ext_dep.refresh_from_db()
        infant_dep.refresh_from_db()
        self.assertEqual(ext_dep.cover_amount, Decimal('30000.00'))
        self.assertEqual(ext_dep.premium_amount, Decimal('0.00'))
        self.assertEqual(infant_dep.cover_amount, Decimal('3750.00'))
        self.assertEqual(infant_dep.premium_amount, Decimal('0.00'))
        html = resp.content.decode('utf-8')
        self.assertIn('R30000.00', html)
        self.assertIn('R3750.00', html)
        match = re.search(r'const depTiers = (\[.*?\]);', html)
        self.assertIsNotNone(match)
        dep_tiers = json.loads(match.group(1))
        self.assertTrue(
            any(t['canonical_role'] == 'Extended Family' and t['cover'] == 30000.0 and t['premium'] == 0.0 for t in dep_tiers)
        )

    def test_member_plus_n_plan_with_zero_db_allowances_syncs_included_extended_cover(self):
        from schemes.services_plan_excel import _infer_rules_from_plan_row

        inferred = _infer_rules_from_plan_row('', 'CNT MEMBER + 9 PLAN - (18 - 64) - R30 000', 16, False)
        self.assertEqual(inferred['extended_allowed'], 9)
        self.assertEqual(inferred['spouses_allowed'], 1)
        self.assertEqual(inferred['children_allowed'], 6)
        self.assertTrue(inferred['spouse_counts_as_extended'])
        self.assertEqual(inferred['total_extended_and_spouse_allowed'], 9)

        # Simulate live DB plan where allowances were saved as 0/0/0 on import
        plan_zero_allow = Plan.objects.create(
            name='CNT MEMBER + 9 PLAN - (18 - 64) - R30 000',
            template_code='CNT_M9_ZERO',
            scheme=self.scheme_a,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('495.00'),
            main_premium=Decimal('495.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('300.00'),
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=0,
            total_extended_and_spouse_allowed=0,
            dependent_min_age=0,
            dependent_max_age=99,
        )
        self.policy.plan = plan_zero_allow
        self.policy.cover_amount = Decimal('30000.00')
        self.policy.premium_amount = Decimal('495.00')
        self.policy.save()

        today = timezone.localdate()
        ext_dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Extended Family',
            first_name='Shumani',
            last_name='Raphunga',
            gender='Female',
            date_of_birth=date(1979, 7, 23),
            cover_amount=Decimal('0.00'),
            premium_amount=Decimal('0.00'),
        )
        infant_dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='Ondwela',
            last_name='Raphunga',
            gender='Female',
            date_of_birth=today,
            cover_amount=Decimal('0.00'),
            premium_amount=Decimal('0.00'),
        )

        self.client.force_login(self.superuser)
        resp = self.client.get(f"{reverse('members:policy_detail', args=[self.policy.id])}?tab=dependents")
        self.assertEqual(resp.status_code, 200)

        ext_dep.refresh_from_db()
        infant_dep.refresh_from_db()
        self.assertEqual(ext_dep.cover_amount, Decimal('30000.00'))
        self.assertEqual(ext_dep.premium_amount, Decimal('0.00'))
        self.assertEqual(infant_dep.cover_amount, Decimal('3750.00'))
        self.assertEqual(infant_dep.premium_amount, Decimal('0.00'))

    def test_policy_detail_spouse_passport_and_no_id_override(self):
        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.id])
        base = {
            'save_spouse': '1',
            'tab': 'dependents',
            'spouse-spouse_first_name': 'Maria',
            'spouse-spouse_last_name': 'Santos',
            'spouse-spouse_id_number': '',
            'spouse-spouse_passport_number': '',
            'spouse-spouse_date_of_birth': '1988-02-03',
            'spouse-spouse_gender': 'Female',
            'spouse-spouse_phone_number': '',
            'spouse-spouse_email': '',
        }

        # 1. Nothing supplied (no ID, passport or override) -> rejected
        res_none = self.client.post(f"{detail_url}?tab=dependents", base)
        self.assertEqual(res_none.status_code, 200)
        self.member.refresh_from_db()
        self.assertFalse((self.member.spouse_first_name or '').strip())

        # 2. Passport without DOB -> rejected
        res_no_dob = self.client.post(
            f"{detail_url}?tab=dependents",
            {**base, 'spouse-spouse_passport_number': 'P7654321', 'spouse-spouse_date_of_birth': ''},
        )
        self.assertEqual(res_no_dob.status_code, 200)

        # 3. Passport spouse saved (DOB + gender provided)
        res_pass = self.client.post(
            f"{detail_url}?tab=dependents",
            {**base, 'spouse-spouse_passport_number': 'P7654321'},
        )
        self.assertEqual(res_pass.status_code, 302)
        self.member.refresh_from_db()
        self.assertEqual(self.member.spouse_passport_number, 'P7654321')

        # 4. No-ID override with reason saved and logged to the amendments note
        res_override = self.client.post(
            f"{detail_url}?tab=dependents",
            {
                **base,
                'spouse-spouse_no_id_override': 'on',
                'spouse-spouse_override_reason': 'Awaiting Home Affairs ID',
            },
        )
        self.assertEqual(res_override.status_code, 302)
        note = PolicyNote.objects.filter(
            policy=self.policy,
            content__icontains='Awaiting Home Affairs ID',
        ).first()
        self.assertIsNotNone(note)
        self.assertTrue(note.needs_follow_up)
        self.assertIn('spouse-no-id-override', note.tags)

        # 5. Override takes precedence over invalid/overlong legacy ID or passport and clears them
        res_override_dirty = self.client.post(
            f"{detail_url}?tab=dependents",
            {
                **base,
                'spouse-spouse_id_number': 'BAD-OLD-ID-99999',
                'spouse-spouse_passport_number': 'OLD-PASS',
                'spouse-spouse_no_id_override': 'on',
                'spouse-spouse_override_reason': 'N/A',
            },
        )
        self.assertEqual(res_override_dirty.status_code, 302)
        self.member.refresh_from_db()
        self.assertFalse(self.member.spouse_id_number)
        self.assertFalse(self.member.spouse_passport_number)

        # 6. Override missing Gender surfaces clear error feedback in response
        res_no_gender = self.client.post(
            f"{detail_url}?tab=dependents",
            {
                **base,
                'spouse-spouse_gender': '',
                'spouse-spouse_no_id_override': 'on',
                'spouse-spouse_override_reason': 'Lost ID document',
            },
        )
        self.assertEqual(res_no_gender.status_code, 200)
        self.assertContains(res_no_gender, 'Could not save spouse details')
        self.assertContains(res_no_gender, 'Gender is required')

    def test_easypay_shows_currently_not_available_when_unconfigured(self):
        from unittest.mock import MagicMock
        from django.test import override_settings
        from members.utils.pdf_generator import generate_policy_document
        from utils.easypay import ensure_valid_easypay_number

        self.scheme_a.easypay_biller_code = ''
        self.scheme_a.save(update_fields=['easypay_biller_code'])

        with override_settings(EASY_PAY_RECEIVER_ID='', EASYPAY_RECEIVER_ID=''):
            fresh_policy = Policy.objects.create(
                member=self.member,
                scheme=self.scheme_a,
                plan=self.plan_a,
                status='active',
                payment_method='EFT',
                eft_agreed=True,
                is_complete=True,
            )
            self.assertEqual(fresh_policy.easypay_number or '', '')

            # Legacy placeholder 95047... is cleared when unconfigured
            Policy.objects.filter(pk=fresh_policy.pk).update(easypay_number='950470000000000123')
            fresh_policy.refresh_from_db()
            self.assertEqual(ensure_valid_easypay_number(fresh_policy, save=True), '')
            fresh_policy.refresh_from_db()
            self.assertEqual(fresh_policy.easypay_number or '', '')

            self.client.force_login(self.superuser)
            resp_pay = self.client.get(f"{reverse('members:policy_detail', args=[fresh_policy.pk])}?tab=payment")
            self.assertEqual(resp_pay.status_code, 200)
            self.assertContains(resp_pay, 'Currently not available')
            self.assertNotContains(resp_pay, '95047')

            captured_html = {}
            fake_html = MagicMock()
            def _capture_html(*args, **kwargs):
                captured_html['html'] = kwargs.get('string', '')
                return fake_html
            fake_html.write_pdf.side_effect = lambda buf, **kw: buf.write(b'%PDF-1.4\n/FontFile2\n%%EOF')
            with patch('members.utils.pdf_generator._get_weasyprint', return_value=(_capture_html, MagicMock())):
                generate_policy_document(fresh_policy)
            rendered = captured_html.get('html', '')
            self.assertIn('Currently not available', rendered)
            self.assertNotIn('Pick n Pay', rendered)

            fresh_policy.is_complete = False
            fresh_policy.save(update_fields=['is_complete'])
            resp_step6 = self.client.get(reverse('members:step6_payment_options', args=[fresh_policy.pk]))
            self.assertEqual(resp_step6.status_code, 200)
            self.assertContains(resp_step6, 'Currently not available')

    def test_spouse_appears_in_current_dependents_table_and_dependent_promotion_without_id(self):
        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.id])

        # 1. Add spouse via no-ID override -> appears in both Dependents tab count and Current Dependents table
        res_override = self.client.post(
            f"{detail_url}?tab=dependents",
            {
                'save_spouse': '1',
                'tab': 'dependents',
                'spouse-spouse_first_name': 'Gidion',
                'spouse-spouse_last_name': 'Raphunga',
                'spouse-spouse_id_number': '',
                'spouse-spouse_passport_number': '',
                'spouse-spouse_date_of_birth': '1970-02-13',
                'spouse-spouse_gender': 'Male',
                'spouse-spouse_phone_number': '',
                'spouse-spouse_email': '',
                'spouse-spouse_no_id_override': 'on',
                'spouse-spouse_override_reason': 'Awaiting replacement ID',
            },
        )
        self.assertEqual(res_override.status_code, 302)
        resp = self.client.get(f"{detail_url}?tab=dependents")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Dependents (1)')
        self.assertContains(resp, 'Current Dependents (1)')
        self.assertContains(resp, 'Gidion Raphunga')
        self.assertContains(resp, 'No ID (Override)')
        self.assertContains(resp, f"R{self.plan_a.main_cover:.2f}")

        # 2. Clear spouse and test promoting an existing Dependent without an ID to Spouse
        Member.objects.filter(pk=self.member.pk).update(
            spouse_first_name='',
            spouse_last_name='',
            spouse_id_number=None,
            spouse_passport_number=None,
            spouse_date_of_birth=None,
            spouse_gender='',
        )
        dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Extended Family',
            first_name='Gidion',
            last_name='Raphunga',
            gender='Male',
            date_of_birth=date(1970, 2, 13),
        )
        promo_resp = self.client.post(
            f"{detail_url}?tab=dependents&edit_dep_id={dep.pk}",
            {
                'update_dependent': '1',
                'tab': 'dependents',
                'edit_dep_id': str(dep.pk),
                'edit_dep-relationship': 'Spouse',
                'edit_dep-id_number': '',
                'edit_dep-first_name': 'Gidion',
                'edit_dep-last_name': 'Raphunga',
                'edit_dep-gender': 'Male',
                'edit_dep-date_of_birth': '1970-02-13',
            },
        )
        self.assertEqual(promo_resp.status_code, 302)
        self.member.refresh_from_db()
        self.assertEqual(self.member.spouse_first_name, 'Gidion')
        self.assertEqual(self.member.spouse_last_name, 'Raphunga')
        self.assertEqual(self.member.spouse_date_of_birth, date(1970, 2, 13))
        self.assertFalse(Dependent.objects.filter(pk=dep.pk).exists())

    def test_person_names_auto_formatted_to_title_case(self):
        from members.models import format_person_name

        self.assertEqual(format_person_name('TSHILIDZI'), 'Tshilidzi')
        self.assertEqual(format_person_name('MANDISWA   MAVIS'), 'Mandiswa Mavis')
        self.assertEqual(format_person_name('sipho'), 'Sipho')
        self.assertEqual(format_person_name('MARY-ANN'), 'Mary-Ann')
        self.assertEqual(format_person_name("O'CONNOR"), "O'Connor")

        m = Member.objects.create(
            first_name='MANDISWA   MAVIS',
            last_name='TSHILILO',
            gender='Female',
            date_of_birth=date(1985, 5, 10),
            phone_number='0820001111',
            spouse_first_name='gidion',
            spouse_last_name='RAPHUNGA-SMITH',
            spouse_gender='Male',
            spouse_date_of_birth=date(1970, 2, 13),
        )
        self.assertEqual(m.first_name, 'Mandiswa Mavis')
        self.assertEqual(m.last_name, 'Tshililo')
        self.assertEqual(m.spouse_first_name, 'Gidion')
        self.assertEqual(m.spouse_last_name, 'Raphunga-Smith')

        dep = Dependent.objects.create(
            policy=self.policy,
            relationship='Child',
            first_name='angel',
            last_name="O'CONNOR",
            gender='Female',
            date_of_birth=date(2015, 1, 1),
        )
        self.assertEqual(dep.first_name, 'Angel')
        self.assertEqual(dep.last_name, "O'Connor")

        ben = Beneficiary.objects.create(
            policy=self.policy,
            relationship_to_main_member='Spouse',
            first_name='THANDI   JOYCE',
            last_name='DLAMINI',
            share=100,
        )
        self.assertEqual(ben.first_name, 'Thandi Joyce')
        self.assertEqual(ben.last_name, 'Dlamini')

    def test_member_detail_shows_data_quality_warnings_until_fixed(self):
        # Set invalid ID, placeholder cell, and blank address on self.member
        self.member.id_number = '9001015009081'
        self.member.phone_number = '0000000000'
        self.member.physical_address_line_1 = ''
        self.member.physical_address_city = ''
        self.member.save()

        self.client.force_login(self.superuser)
        detail_url = reverse('members:policy_detail', args=[self.policy.id])

        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Action Required')
        self.assertContains(resp, 'Invalid Main Member ID Number')
        self.assertContains(resp, 'Missing or Invalid Cell Number')
        self.assertContains(resp, 'Missing Physical Address')

        # Fix ID and cell via Personal tab (and clear any missing address step next)
        self.member.id_number = '8706270097086'  # valid SA ID
        self.member.phone_number = '0821234567'
        self.member.save()

        resp_mid = self.client.get(detail_url)
        self.assertContains(resp_mid, 'Missing Physical Address')
        self.assertNotContains(resp_mid, 'Invalid Main Member ID Number')
        self.assertNotContains(resp_mid, 'Missing or Invalid Cell Number')

        # Fix address -> warning banner disappears completely
        self.member.physical_address_line_1 = '15 Church Street'
        self.member.physical_address_city = 'Polokwane'
        self.member.save()

        resp_clean = self.client.get(detail_url)
        self.assertEqual(resp_clean.status_code, 200)
        self.assertNotContains(resp_clean, 'Action Required &mdash; Please Fix Member Details')
        self.assertEqual(resp_clean.context['policy_data_issues'], [])