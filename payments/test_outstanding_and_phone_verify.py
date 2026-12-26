from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from branches.models import Bank, Branch
from members.models import Member, Policy
from payments.models import PaymentAllocation
from schemes.models import Plan, Scheme

User = get_user_model()


class OutstandingPoliciesAndPhoneVerifyTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='Test Branch', code='TST', bank=self.bank)
        self.scheme_a = Scheme.objects.create(
            branch=self.branch,
            name='Scheme Alpha',
            prefix='ALP',
            registration_no='REG-A',
            fsp_number='FSP-A',
            email='alpha@example.com',
            phone='0115550100',
            debit_order_no='DO-A',
            account_no='1000001',
        )
        self.scheme_b = Scheme.objects.create(
            branch=self.branch,
            name='Scheme Beta',
            prefix='BET',
            registration_no='REG-B',
            fsp_number='FSP-B',
            email='beta@example.com',
            phone='0115550200',
            debit_order_no='DO-B',
            account_no='1000002',
        )
        self.plan_a = Plan.objects.create(
            scheme=self.scheme_a,
            name='Alpha Plan R15k',
            premium=Decimal('120.00'),
            main_premium=Decimal('120.00'),
            main_cover=Decimal('15000.00'),
            is_active=True,
        )
        self.plan_b = Plan.objects.create(
            scheme=self.scheme_b,
            name='Beta Plan R15k',
            premium=Decimal('150.00'),
            main_premium=Decimal('150.00'),
            main_cover=Decimal('15000.00'),
            is_active=True,
        )

        self.scheme_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        self.mgr_a = User.objects.create_user(username='alpha_mgr', password='Password123!')
        self.mgr_a.groups.add(self.scheme_group)
        self.mgr_a.assigned_schemes.add(self.scheme_a)

        def _make_pol(scheme, plan, num, fn, phone, start_dt, status='active'):
            mem = Member.objects.create(
                first_name=fn,
                last_name='Tester',
                id_number='8501015009087',
                date_of_birth=date(1985, 1, 1),
                gender='Female',
                phone_number=phone,
            )
            return Policy.objects.create(
                member=mem,
                scheme=scheme,
                plan=plan,
                policy_number=num,
                membership_number=num,
                status=status,
                is_complete=True,
                inception_date=start_dt,
                start_date=start_dt,
                cover_amount=Decimal('15000.00'),
                premium_amount=plan.premium,
            )

        # Billing cycle tested: 2027-03 (with LEGACYCORE_BILLING_START_DATE=2027-01-01)
        self.pol_paid = _make_pol(self.scheme_a, self.plan_a, 'ALP-PAID', 'Paid', '0821110001', date(2024, 6, 1))
        self.pol_due = _make_pol(self.scheme_a, self.plan_a, 'ALP-DUE', 'Due', '0821110002', date(2024, 6, 1))
        self.pol_grace = _make_pol(self.scheme_a, self.plan_a, 'ALP-GRACE', 'Grace', '0821110003', date(2024, 6, 1))
        # Unpaid since historical 2024 inception -> 3 months from Jan 2027 -> lapsed in 2027-03
        self.pol_lapsed = _make_pol(self.scheme_a, self.plan_a, 'ALP-LAPSE', 'Lapse', '0821110004', date(2024, 6, 1))
        self.pol_scheme_phone = _make_pol(self.scheme_a, self.plan_a, 'ALP-SCHNO', 'BadPhone', '0115550100', date(2027, 3, 1))
        self.pol_future = _make_pol(self.scheme_a, self.plan_a, 'ALP-FUT', 'Future', '0821110005', date(2027, 4, 1))
        self.pol_cancelled = _make_pol(self.scheme_a, self.plan_a, 'ALP-CAN', 'Cancel', '0821110006', date(2024, 6, 1), status='cancelled')
        self.pol_other = _make_pol(self.scheme_b, self.plan_b, 'BET-001', 'Other', '0822220001', date(2024, 6, 1))

        # Allocations (requires Payment rows)
        from payments.models import Payment
        for pol, cov_month in [
            (self.pol_paid, date(2027, 3, 1)),
            (self.pol_due, date(2027, 2, 1)),     # 1 month unpaid -> outstanding
            (self.pol_grace, date(2027, 1, 1)),   # 2 months unpaid -> grace
            (self.pol_other, date(2027, 2, 1)),   # Scheme Beta (must stay isolated)
        ]:
            pay = Payment.objects.create(
                member=pol.member,
                policy=pol,
                amount=pol.premium_amount,
                date=cov_month,
                payment_method='EFT',
                status='COMPLETED',
            )
            PaymentAllocation.objects.create(
                payment=pay,
                policy=pol,
                member=pol.member,
                scheme=pol.scheme,
                plan=pol.plan,
                coverage_month=cov_month,
                allocated_amount=pol.premium_amount,
                allocation_status='ALLOCATED',
            )

    def test_outstanding_tabs_classification_and_scheme_isolation(self):
        self.client.force_login(self.mgr_a)
        url = reverse('payments:outstanding_policies')

        # Outstanding tab (1 month unpaid: ALP-DUE + ALP-SCHNO)
        r_out = self.client.get(url, {'month': '2027-03', 'tab': 'outstanding'})
        self.assertEqual(r_out.status_code, 200)
        self.assertContains(r_out, 'ALP-DUE')
        self.assertContains(r_out, 'ALP-SCHNO')
        self.assertNotContains(r_out, 'ALP-PAID')
        self.assertNotContains(r_out, 'ALP-FUT')
        self.assertNotContains(r_out, 'ALP-CAN')
        self.assertNotContains(r_out, 'BET-001')

        # Grace tab (2 months unpaid: ALP-GRACE)
        r_grace = self.client.get(url, {'month': '2027-03', 'tab': 'grace'})
        self.assertEqual(r_grace.status_code, 200)
        self.assertContains(r_grace, 'ALP-GRACE')
        self.assertNotContains(r_grace, 'ALP-DUE')

        # Lapsed tab (3+ months unpaid from Jan 2027 floor: ALP-LAPSE)
        r_lap = self.client.get(url, {'month': '2027-03', 'tab': 'lapsed'})
        self.assertEqual(r_lap.status_code, 200)
        self.assertContains(r_lap, 'ALP-LAPSE')

    @patch('payments.views_outstanding.send_bulksms')
    @override_settings(LEGACYCORE_BILLING_START_DATE='2027-01-01')
    def test_billing_start_floor_jan_2027(self, mock_sms):
        from datetime import datetime, timezone as dt_timezone
        from payments.models import Payment
        from payments.utils.policy_utils import calculate_outstanding_balance

        # Mark historical unpaid policy with stale pre-launch warning
        self.pol_lapsed.lapse_warning = 'warning'
        self.pol_lapsed.save(update_fields=['lapse_warning'])

        # Advance payment made in Dec 2026 allocated to coverage_month=2027-01-01
        adv_mem = Member.objects.create(
            first_name='Advance',
            last_name='Payer',
            id_number='8505245145081',
            date_of_birth=date(1985, 5, 24),
            gender='Male',
            phone_number='0827770001',
        )
        adv_pol = Policy.objects.create(
            member=adv_mem,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='ALP-ADV',
            membership_number='ALP-ADV',
            status='active',
            is_complete=True,
            inception_date=date(2024, 6, 1),
            start_date=date(2024, 6, 1),
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('120.00'),
        )
        adv_pmt = Payment.objects.create(
            member=adv_mem,
            policy=adv_pol,
            amount=Decimal('120.00'),
            date=date(2026, 12, 20),
            payment_method='EFT',
            status='COMPLETED',
        )
        PaymentAllocation.objects.create(
            payment=adv_pmt,
            policy=adv_pol,
            member=adv_mem,
            scheme=self.scheme_a,
            plan=self.plan_a,
            coverage_month=date(2027, 1, 1),
            allocated_amount=Decimal('120.00'),
            allocation_status='ALLOCATED',
        )

        self.client.force_login(self.mgr_a)
        url = reverse('payments:outstanding_policies')

        # 1. Pre-launch month 2026-12: empty buckets + Jan 1, 2027 banner
        r_pre = self.client.get(url, {'month': '2026-12', 'tab': 'outstanding'})
        self.assertEqual(r_pre.status_code, 200)
        self.assertTrue(r_pre.context['summary']['before_billing_start'])
        self.assertEqual(r_pre.context['summary']['outstanding_count'], 0)
        self.assertEqual(r_pre.context['summary']['grace_count'], 0)
        self.assertEqual(r_pre.context['summary']['lapsed_count'], 0)
        self.assertContains(r_pre, '01 January 2027')

        # Sending reminders for pre-launch month 2026-12 is blocked
        r_send_pre = self.client.post(reverse('payments:send_outstanding_reminder'), {
            'channel': 'sms',
            'bucket': 'outstanding',
            'month': '2026-12',
            'policy_ids': [self.pol_lapsed.pk],
        })
        self.assertEqual(r_send_pre.status_code, 302)
        mock_sms.assert_not_called()

        # 2. Launch month 2027-01: historical unpaid policy lands in outstanding (1m), NOT grace/lapsed; advance-paid excluded
        r_jan = self.client.get(url, {'month': '2027-01', 'tab': 'outstanding'})
        self.assertEqual(r_jan.status_code, 200)
        jan_row = next(r for r in r_jan.context['rows'] if r['policy'].pk == self.pol_lapsed.pk)
        self.assertEqual(jan_row['months_unpaid'], 1)
        self.assertEqual(jan_row['total_arrears'], Decimal('120.00'))
        self.assertNotContains(r_jan, 'ALP-ADV')
        self.assertEqual(r_jan.context['summary']['grace_count'], 0)
        self.assertEqual(r_jan.context['summary']['lapsed_count'], 0)

        # 3. Feb 2027: unpaid policy moves to grace (2m, R240.00)
        r_feb = self.client.get(url, {'month': '2027-02', 'tab': 'grace'})
        self.assertEqual(r_feb.status_code, 200)
        feb_row = next(r for r in r_feb.context['rows'] if r['policy'].pk == self.pol_lapsed.pk)
        self.assertEqual(feb_row['months_unpaid'], 2)
        self.assertEqual(feb_row['total_arrears'], Decimal('240.00'))

        # 4. Mar 2027: unpaid policy moves to lapsed (3m, R360.00)
        r_mar = self.client.get(url, {'month': '2027-03', 'tab': 'lapsed'})
        self.assertEqual(r_mar.status_code, 200)
        mar_row = next(r for r in r_mar.context['rows'] if r['policy'].pk == self.pol_lapsed.pk)
        self.assertEqual(mar_row['months_unpaid'], 3)
        self.assertEqual(mar_row['total_arrears'], Decimal('360.00'))

        # 5. calculate_outstanding_balance returns R0.00 before 2027-01-01
        with patch('payments.utils.policy_utils.timezone.now', return_value=datetime(2026, 12, 26, 12, 0, tzinfo=dt_timezone.utc)):
            self.assertEqual(calculate_outstanding_balance(self.pol_lapsed), Decimal('0.00'))

    @patch('payments.views_outstanding.send_bulksms')
    @patch('payments.views_outstanding.send_arrear_reminder')
    @override_settings(META_WA_ENABLED=True, META_WA_PHONE_NUMBER_ID='123', META_WA_ACCESS_TOKEN='tok')
    def test_send_outstanding_sms_and_whatsapp_skips_scheme_phone_and_other_scheme(self, mock_wa, mock_sms):
        mock_sms.return_value = SimpleNamespace(status='SENT')
        mock_wa.return_value = SimpleNamespace(status='sent', error_code='')

        self.client.force_login(self.mgr_a)
        send_url = reverse('payments:send_outstanding_reminder')

        # SMS: ALP-DUE sends, ALP-SCHNO (matches scheme phone) skipped, BET-001 (other scheme) ignored
        resp_sms = self.client.post(send_url, {
            'channel': 'sms',
            'bucket': 'outstanding',
            'month': '2027-03',
            'policy_ids': [self.pol_due.pk, self.pol_scheme_phone.pk, self.pol_other.pk],
        })
        self.assertEqual(resp_sms.status_code, 302)
        self.assertEqual(mock_sms.call_count, 1)
        self.assertEqual(mock_sms.call_args.args[0], '0821110002')

        # WhatsApp: ALP-DUE sends via arrear_reminder
        resp_wa = self.client.post(send_url, {
            'channel': 'whatsapp',
            'bucket': 'outstanding',
            'month': '2027-03',
            'policy_ids': [self.pol_due.pk, self.pol_scheme_phone.pk],
        })
        self.assertEqual(resp_wa.status_code, 302)
        self.assertEqual(mock_wa.call_count, 1)
        self.assertEqual(mock_wa.call_args.args[0].pk, self.pol_due.pk)

    def test_mark_policies_lapsed_is_scheme_scoped(self):
        self.client.force_login(self.mgr_a)
        resp = self.client.post(reverse('payments:mark_policies_lapsed'), {
            'month': '2027-03',
            'policy_ids': [self.pol_lapsed.pk, self.pol_other.pk],
        })
        self.assertEqual(resp.status_code, 302)
        self.pol_lapsed.refresh_from_db()
        self.pol_other.refresh_from_db()
        self.assertEqual(self.pol_lapsed.status, 'lapsed')
        self.assertEqual(self.pol_lapsed.lapse_warning, 'lapsed')
        self.assertEqual(self.pol_other.status, 'active')

    @patch('members.communications.sms_sender.send_bulksms')
    @patch('whatsapp_gateway.services.send_otp')
    def test_policy_detail_phone_verification_reminder_and_scheme_phone_block(self, mock_wa_otp, mock_sms):
        self.client.force_login(self.mgr_a)
        detail_url = reverse('members:policy_detail', args=[self.pol_scheme_phone.pk])
        verify_url = reverse('members:verify_member_phone', args=[self.pol_scheme_phone.pk])

        # Banner warns that scheme number is used and hides "Confirm Correct"
        r1 = self.client.get(detail_url)
        self.assertEqual(r1.status_code, 200)
        self.assertContains(r1, "Replace Scheme Phone Number")
        self.assertNotContains(r1, "Confirm Correct")

        # Trying to save the scheme's own phone number is rejected
        self.client.post(verify_url, {
            'action': 'update',
            'phone_number': '+27 11 555 0100',
            'whatsapp_number': '',
        })
        self.pol_scheme_phone.member.refresh_from_db()
        self.assertIsNone(self.pol_scheme_phone.member.phone_verified_at)

        # Updating to real client number verifies WITHOUT sending any SMS or WhatsApp OTP
        self.client.post(verify_url, {
            'action': 'update',
            'phone_number': '0829998888',
            'whatsapp_number': '0829998888',
        })
        self.pol_scheme_phone.member.refresh_from_db()
        self.assertEqual(self.pol_scheme_phone.member.phone_number, '0829998888')
        self.assertIsNotNone(self.pol_scheme_phone.member.phone_verified_at)
        mock_sms.assert_not_called()
        mock_wa_otp.assert_not_called()

        # Banner is dismissed and green Phone Verified badge is shown
        r2 = self.client.get(detail_url)
        self.assertContains(r2, 'Phone Verified')
        self.assertNotContains(r2, 'Reminder: Please Verify')
        self.assertNotContains(r2, 'Replace Scheme Phone Number')

    def test_step1_policy_capture_blocks_scheme_phone_number(self):
        self.client.force_login(self.mgr_a)
        step1_url = reverse('members:step1_personal')
        payload = {
            'first_name': 'Sipho',
            'last_name': 'Dlamini',
            'id_number': '8505245145081',
            'gender': 'Male',
            'date_of_birth': '1985-05-24',
            'phone_number': '0115550100',  # Matches scheme_a.phone
            'whatsapp_number': '0821112222',
            'email': 'sipho@example.com',
            'physical_address_line_1': '10 Main Road',
            'physical_address_city': 'Johannesburg',
            'physical_address_postal_code': '2000',
        }
        r_bad = self.client.post(step1_url, payload)
        self.assertEqual(r_bad.status_code, 200)
        self.assertContains(r_bad, "do not use the scheme&#x27;s office number")

        payload['phone_number'] = '0821112222'
        r_ok = self.client.post(step1_url, payload)
        self.assertEqual(r_ok.status_code, 302)
        self.assertIn('/policy/create/step2/', r_ok['Location'])
