from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from branches.models import Bank, Branch
from members.models import Member, Policy, PolicyNote
from payments.models import Payment, PaymentAllocation
from payments.services_payfast import (
    build_payfast_onceoff_payload,
    build_payfast_subscription_payload,
    generate_api_signature,
    generate_checkout_signature,
    make_payfast_checkout_token,
    make_payfast_onceoff_token,
)
from schemes.models import Plan, Scheme


@override_settings(
    PAYFAST_MERCHANT_ID='10000100',
    PAYFAST_MERCHANT_KEY='46f0cd694581a',
    PAYFAST_PASSPHRASE='TestPassphrase123',
    PAYFAST_SANDBOX=True,
    PAYFAST_VALIDATE_REMOTE=False,
)
class PayFastRecurringTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.superuser = User.objects.create_user(
            username='pf_admin', password='Password!123', is_superuser=True, is_staff=True
        )
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='PF Branch', bank=self.bank, code='PF01')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='PF Burial Society',
            prefix='PFB',
            registration_no='REG-PF',
            fsp_number='FSP-PF',
            email='pf@example.com',
            phone='0390001111',
            debit_order_no='DO-PF',
            account_no='620001111',
        )
        self.plan = Plan.objects.create(
            name='PF Gold Plan',
            scheme=self.scheme,
            premium=Decimal('195.00'),
            main_premium=Decimal('195.00'),
            main_cover=Decimal('25000.00'),
            main_uw_cover=Decimal('25000.00'),
            main_uw_premium=Decimal('85.00'),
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
            policy_number='PFB00001',
            membership_number='PFB00001',
            payment_method='PAYFAST',
            debit_instruction_day='25',
            cover_amount=Decimal('25000.00'),
            premium_amount=Decimal('195.00'),
            is_complete=True,
            otp_confirmed=True,
        )

    def test_checkout_payload_preserves_order_and_valid_signature(self):
        payload = build_payfast_subscription_payload(self.policy)
        self.assertEqual(payload['process_url'], 'https://sandbox.payfast.co.za/eng/process')
        fields_dict = dict(payload['fields'])
        self.assertEqual(fields_dict['subscription_type'], '1')
        self.assertEqual(fields_dict['frequency'], '3')
        self.assertEqual(fields_dict['cycles'], '0')
        self.assertEqual(fields_dict['amount'], '195.00')
        self.assertEqual(fields_dict['recurring_amount'], '195.00')
        self.assertEqual(fields_dict['custom_str1'], str(self.policy.pk))

        expected_sig = generate_checkout_signature(payload['fields'][:-1], passphrase='TestPassphrase123')
        self.assertEqual(fields_dict['signature'], expected_sig)

        token = make_payfast_checkout_token(self.policy)
        resp = self.client.get(reverse('payments:payfast_checkout', args=[token]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'https://sandbox.payfast.co.za/eng/process')
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.payfast_status, 'PENDING')

    def _signed_itn_body(self, pairs):
        sig = generate_checkout_signature(pairs, passphrase='TestPassphrase123')
        full_pairs = list(pairs) + [('signature', sig)]
        return urlencode(full_pairs)

    def test_itn_webhook_validates_signature_creates_payment_and_is_idempotent(self):
        itn_url = reverse('payments:payfast_itn')
        base_pairs = [
            ('m_payment_id', f'PFB00001-{self.policy.pk}'),
            ('pf_payment_id', '987654321'),
            ('payment_status', 'COMPLETE'),
            ('item_name', 'PF Burial Society - PFB00001'),
            ('amount_gross', '195.00'),
            ('amount_fee', '-4.50'),
            ('amount_net', '190.50'),
            ('custom_str1', str(self.policy.pk)),
            ('custom_str2', 'PFB00001'),
            ('token', 'pf-sub-tok-abc123'),
            ('billing_date', '2027-01-25'),
            ('merchant_id', '10000100'),
        ]

        # 1. Invalid signature -> 400
        bad_body = urlencode(base_pairs + [('signature', 'deadbeef')])
        bad_resp = self.client.post(itn_url, data=bad_body, content_type='application/x-www-form-urlencoded')
        self.assertEqual(bad_resp.status_code, 400)
        self.assertEqual(Payment.objects.filter(policy=self.policy).count(), 0)

        # 2. Wrong merchant_id -> 400
        wrong_mid_pairs = [(k, '99999999' if k == 'merchant_id' else v) for k, v in base_pairs]
        mid_resp = self.client.post(
            itn_url, data=self._signed_itn_body(wrong_mid_pairs), content_type='application/x-www-form-urlencoded'
        )
        self.assertEqual(mid_resp.status_code, 400)

        # 3. Valid COMPLETE ITN -> creates Payment + Allocation + activates subscription
        good_body = self._signed_itn_body(base_pairs)
        ok_resp = self.client.post(itn_url, data=good_body, content_type='application/x-www-form-urlencoded')
        self.assertEqual(ok_resp.status_code, 200)

        self.policy.refresh_from_db()
        self.assertEqual(self.policy.payfast_token, 'pf-sub-tok-abc123')
        self.assertEqual(self.policy.payfast_status, 'ACTIVE')
        self.assertEqual(self.policy.payfast_last_payment_id, '987654321')
        self.assertEqual(Payment.objects.filter(policy=self.policy, status='COMPLETED').count(), 1)
        payment = Payment.objects.get(policy=self.policy, reference_number='PF-987654321')
        self.assertEqual(payment.payment_method, 'PAYFAST')
        self.assertEqual(payment.amount, Decimal('195.00'))
        self.assertEqual(PaymentAllocation.objects.filter(payment=payment).count(), 1)

        # 4. Duplicate ITN with same pf_payment_id is idempotent (no duplicate payment)
        dup_resp = self.client.post(itn_url, data=good_body, content_type='application/x-www-form-urlencoded')
        self.assertEqual(dup_resp.status_code, 200)
        self.assertEqual(Payment.objects.filter(policy=self.policy, status='COMPLETED').count(), 1)

        # 5. FAILED ITN marks payfast_status=FAILED and records FAILED payment without allocation
        fail_pairs = [
            ('pf_payment_id', '987654999'),
            ('payment_status', 'FAILED'),
            ('amount_gross', '195.00'),
            ('custom_str1', str(self.policy.pk)),
            ('token', 'pf-sub-tok-abc123'),
            ('merchant_id', '10000100'),
        ]
        fail_resp = self.client.post(
            itn_url, data=self._signed_itn_body(fail_pairs), content_type='application/x-www-form-urlencoded'
        )
        self.assertEqual(fail_resp.status_code, 200)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.payfast_status, 'FAILED')
        self.assertEqual(Payment.objects.filter(policy=self.policy, status='FAILED').count(), 1)

    def test_subscription_api_management_and_auto_cancel_on_policy_cancel(self):
        self.policy.payfast_token = 'pf-sub-tok-xyz789'
        self.policy.payfast_status = 'ACTIVE'
        self.policy.save(update_fields=['payfast_token', 'payfast_status'])

        self.client.force_login(self.superuser)
        mock_ok = MagicMock(status_code=200, text='{"status": "success"}')
        mock_ok.json.return_value = {'status': 'success'}

        # 1. Sync premium amount (PATCH /update with amount=19500 cents + sandbox ?testing=true)
        with patch('payments.services_payfast.requests.request', return_value=mock_ok) as mock_req:
            r_sync = self.client.post(
                reverse('payments:payfast_manage_subscription', args=[self.policy.pk, 'sync_amount'])
            )
            self.assertEqual(r_sync.status_code, 302)
            self.assertEqual(mock_req.call_args.args[0], 'PATCH')
            self.assertIn('/subscriptions/pf-sub-tok-xyz789/update?testing=true', mock_req.call_args.args[1])
            self.assertEqual(mock_req.call_args.kwargs['data']['amount'], '19500')
            headers = mock_req.call_args.kwargs['headers']
            expected_api_sig = generate_api_signature(
                {
                    'merchant-id': headers['merchant-id'],
                    'version': headers['version'],
                    'timestamp': headers['timestamp'],
                    'amount': '19500',
                },
                passphrase='TestPassphrase123',
            )
            self.assertEqual(headers['signature'], expected_api_sig)

        # 2. Pause & Unpause
        with patch('payments.services_payfast.requests.request', return_value=mock_ok):
            self.client.post(reverse('payments:payfast_manage_subscription', args=[self.policy.pk, 'pause']))
            self.policy.refresh_from_db()
            self.assertEqual(self.policy.payfast_status, 'PAUSED')

            self.client.post(reverse('payments:payfast_manage_subscription', args=[self.policy.pk, 'unpause']))
            self.policy.refresh_from_db()
            self.assertEqual(self.policy.payfast_status, 'ACTIVE')

        # 3. Cancelling policy automatically cancels active PayFast subscription
        with patch('payments.services_payfast.requests.request', return_value=mock_ok) as mock_cancel:
            self.policy.cancel(user=self.superuser, reason='Member cancelled')
            self.assertTrue(mock_cancel.called)
            self.assertIn('/subscriptions/pf-sub-tok-xyz789/cancel', mock_cancel.call_args.args[1])
            self.policy.refresh_from_db()
            self.assertEqual(self.policy.status, 'cancelled')
            self.assertEqual(self.policy.payfast_status, 'CANCELLED')

    def test_step6_step9_and_policy_detail_expose_payfast(self):
        self.client.force_login(self.superuser)

        # Draft policy (not yet OTP-confirmed/complete) advances from Step 6 -> Step 7
        draft_policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='PFB00002',
            membership_number='PFB00002',
            payment_method='EASYPAY',
            cover_amount=Decimal('25000.00'),
            premium_amount=Decimal('195.00'),
            is_complete=False,
            otp_confirmed=False,
        )
        r_step6 = self.client.post(
            reverse('members:step6_payment_options', args=[draft_policy.pk]),
            {'payment_method': 'PAYFAST', 'debit_instruction_day': '15'},
        )
        self.assertRedirects(r_step6, reverse('members:step7_otp_verification', args=[draft_policy.pk]))
        draft_policy.refresh_from_db()
        self.assertEqual(draft_policy.payment_method, 'PAYFAST')
        self.assertEqual(draft_policy.debit_instruction_day, '15')

        # Step 9 shows Authorize Card on PayFast button for completed PAYFAST policy
        r_step9 = self.client.get(reverse('members:step9_policy_confirmation', args=[self.policy.pk]))
        self.assertEqual(r_step9.status_code, 200)
        self.assertContains(r_step9, 'Authorize Card on PayFast')

        # Policy Detail Payment tab shows PayFast card & management links
        r_tab = self.client.get(f"{reverse('members:policy_detail', args=[self.policy.pk])}?tab=payment")
        self.assertEqual(r_tab.status_code, 200)
        self.assertContains(r_tab, 'PayFast Recurring Card')
        self.assertContains(r_tab, 'Copy Client Card Link')
        self.assertContains(r_tab, 'PayFast Once-Off Payment Link')

    def test_onceoff_payload_link_creation_checkout_and_itn_preserve_policy_method(self):
        # EFT policy with an existing PAUSED recurring PayFast token must NOT have its method/status altered
        eft_policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='PFB00003',
            membership_number='PFB00003',
            payment_method='EFT',
            payfast_token='pf-existing-tok',
            payfast_status='PAUSED',
            cover_amount=Decimal('25000.00'),
            premium_amount=Decimal('195.00'),
            is_complete=True,
            otp_confirmed=True,
        )

        # 1. Payload omits subscription fields, sets ONCEOFF markers, and signs accurately
        payload = build_payfast_onceoff_payload(eft_policy, amount=Decimal('390.00'), note='2 months arrears')
        fields_dict = dict(payload['fields'])
        self.assertNotIn('subscription_type', fields_dict)
        self.assertNotIn('frequency', fields_dict)
        self.assertNotIn('cycles', fields_dict)
        self.assertNotIn('recurring_amount', fields_dict)
        self.assertEqual(fields_dict['amount'], '390.00')
        self.assertEqual(fields_dict['custom_str1'], str(eft_policy.pk))
        self.assertEqual(fields_dict['custom_str4'], 'ONCEOFF')
        self.assertEqual(fields_dict['custom_str5'], '2 months arrears')
        expected_sig = generate_checkout_signature(payload['fields'][:-1], passphrase='TestPassphrase123')
        self.assertEqual(fields_dict['signature'], expected_sig)

        # 2. Read-only Compliance Auditor receives 403 on link generation endpoint
        User = get_user_model()
        g_auditor, _ = Group.objects.get_or_create(name='Compliance Auditor')
        auditor = User.objects.create_user(username='pf_auditor', password='Password!123')
        auditor.groups.add(g_auditor)
        create_url = reverse('payments:payfast_create_onceoff_link', args=[eft_policy.pk])

        self.client.force_login(auditor)
        r_denied = self.client.post(create_url, {'amount': '390.00', 'note': 'Arrears'})
        self.assertEqual(r_denied.status_code, 403)

        # 3. Superuser validates invalid < R5 amount (400) and generates valid custom arrears link + WhatsApp URL
        self.client.force_login(self.superuser)
        r_low = self.client.post(create_url, {'amount': '4.00', 'note': 'Too small'})
        self.assertEqual(r_low.status_code, 400)

        r_ok = self.client.post(create_url, {'amount': '390.00', 'note': '2 months arrears'})
        self.assertEqual(r_ok.status_code, 200)
        data = r_ok.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['amount'], '390.00')
        self.assertIn('/payments/payfast/once-off/', data['checkout_url'])
        self.assertIn('https://wa.me/27821234567?text=', data['whatsapp_url'])

        # 4. Public checkout renders 200 with once-off copy and leaves payfast_status='PAUSED' untouched
        token = make_payfast_onceoff_token(eft_policy, amount=Decimal('390.00'), note='2 months arrears')
        r_checkout = self.client.get(reverse('payments:payfast_onceoff_checkout', args=[token]))
        self.assertEqual(r_checkout.status_code, 200)
        self.assertContains(r_checkout, 'Once-Off Policy Payment')
        self.assertContains(r_checkout, 'Pay R390.00 on PayFast')
        self.assertContains(r_checkout, '2 months arrears')
        eft_policy.refresh_from_db()
        self.assertEqual(eft_policy.payfast_status, 'PAUSED')

        # 5. Policy Detail ?tab=payment displays Once-Off PayFast card even for EFT policies
        r_eft_tab = self.client.get(f"{reverse('members:policy_detail', args=[eft_policy.pk])}?tab=payment")
        self.assertEqual(r_eft_tab.status_code, 200)
        self.assertContains(r_eft_tab, 'PayFast Once-Off Payment Link')
        self.assertContains(r_eft_tab, 'Send via WhatsApp')

        # 6. Once-off ITN accepts custom arrears amount (390.00 != 195.00), creates Payment + Allocation + Note,
        # is idempotent, and preserves payment_method='EFT' and payfast_status='PAUSED'
        itn_url = reverse('payments:payfast_itn')
        onceoff_pairs = [
            ('m_payment_id', f'ONCE-PFB00003-{eft_policy.pk}'),
            ('pf_payment_id', '555444333'),
            ('payment_status', 'COMPLETE'),
            ('item_name', 'PF Burial Society - PFB00003'),
            ('amount_gross', '390.00'),
            ('amount_fee', '-9.00'),
            ('amount_net', '381.00'),
            ('custom_str1', str(eft_policy.pk)),
            ('custom_str2', 'PFB00003'),
            ('custom_str3', 'PF Burial Society'),
            ('custom_str4', 'ONCEOFF'),
            ('custom_str5', '2 months arrears'),
            ('merchant_id', '10000100'),
        ]
        body = self._signed_itn_body(onceoff_pairs)
        r_itn = self.client.post(itn_url, data=body, content_type='application/x-www-form-urlencoded')
        self.assertEqual(r_itn.status_code, 200)

        r_itn_dup = self.client.post(itn_url, data=body, content_type='application/x-www-form-urlencoded')
        self.assertEqual(r_itn_dup.status_code, 200)

        eft_policy.refresh_from_db()
        self.assertEqual(eft_policy.payment_method, 'EFT')
        self.assertEqual(eft_policy.payfast_token, 'pf-existing-tok')
        self.assertEqual(eft_policy.payfast_status, 'PAUSED')

        payments = Payment.objects.filter(policy=eft_policy, status='COMPLETED')
        self.assertEqual(payments.count(), 1)
        p = payments.first()
        self.assertEqual(p.amount, Decimal('390.00'))
        self.assertEqual(p.reference_number, 'PF-555444333')
        self.assertEqual(PaymentAllocation.objects.filter(payment=p).count(), 1)
        self.assertTrue(
            PolicyNote.objects.filter(policy=eft_policy, tags='payfast,once-off,payment-received').exists()
        )

    def test_anonymous_payfast_return_restores_session_and_scheme_on_step9(self):
        from django.test import Client
        from settings_app.models import Agent

        agent = Agent.objects.create(
            scheme=self.scheme,
            full_name='Edwin',
            surname='Surendorff',
            commission_percentage=Decimal('10.00'),
        )
        self.policy.underwritten_by = agent
        self.policy.save(update_fields=['underwritten_by'])

        token = make_payfast_checkout_token(self.policy)
        anon_client = Client()

        # 1. Anonymous client returns from PayFast -> session restored & Back link carries ?pf_token=...
        ret_resp = anon_client.get(reverse('payments:payfast_return', args=[token]))
        self.assertEqual(ret_resp.status_code, 200)
        self.assertContains(ret_resp, 'PF Burial Society')
        self.assertContains(ret_resp, f'?pf_token=')
        self.assertEqual(anon_client.session.get('completed_policy_id'), self.policy.pk)
        self.assertEqual(anon_client.session.get('enrollment_scheme_id'), self.scheme.pk)
        self.assertEqual(anon_client.session.get('enrollment_agent_id'), agent.pk)

        # 2. Even a brand-new anonymous client with zero session cookies succeeds on Step 9 via ?pf_token=...
        fresh_anon = Client()
        step9_url = f"{reverse('members:step9_policy_confirmation', args=[self.policy.pk])}?pf_token={token}"
        s9_resp = fresh_anon.get(step9_url)
        self.assertEqual(s9_resp.status_code, 200)
        self.assertContains(s9_resp, 'Policy Confirmed!')
        self.assertContains(s9_resp, 'PF Burial Society')
        self.assertContains(s9_resp, reverse('diy_join', args=[agent.get_join_slug()]))
        self.assertNotContains(s9_resp, 'Please start or resume your own policy application')

        # 3. Restored session also permits downloading the policy PDF
        pdf_resp = fresh_anon.get(reverse('members:download_policy_document', args=[self.policy.pk]))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
        pdf_resp.close()

        # 4. Token for a DIFFERENT policy is rejected on this policy's Step 9
        other_policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='PFB99999',
            membership_number='PFB99999',
            payment_method='EFT',
            cover_amount=Decimal('25000.00'),
            premium_amount=Decimal('195.00'),
            is_complete=True,
            otp_confirmed=True,
        )
        other_token = make_payfast_checkout_token(other_policy)
        evil_anon = Client()
        denied_resp = evil_anon.get(
            f"{reverse('members:step9_policy_confirmation', args=[self.policy.pk])}?pf_token={other_token}"
        )
        self.assertRedirects(denied_resp, reverse('members:step1_personal'))

    def test_live_payfast_itn_with_blank_fields_and_remote_validate_signature_strip(self):
        import hashlib
        from urllib.parse import quote_plus

        # Official PayFast live ITNs include blank custom fields in exact incoming order
        live_pairs = [
            ('m_payment_id', f'PFB00001-{self.policy.pk}'),
            ('pf_payment_id', '20261214168001'),
            ('payment_status', 'COMPLETE'),
            ('item_name', 'PF Burial Society - PFB00001'),
            ('item_description', 'Monthly funeral cover (PF Gold Plan)'),
            ('amount_gross', '195.00'),
            ('amount_fee', '-4.49'),
            ('amount_net', '190.51'),
            ('custom_str1', str(self.policy.pk)),
            ('custom_str2', 'PFB00001'),
            ('custom_str3', 'PF Burial Society'),
            ('custom_str4', ''),
            ('custom_str5', ''),
            ('custom_int1', ''),
            ('custom_int2', ''),
            ('custom_int3', ''),
            ('custom_int4', ''),
            ('custom_int5', ''),
            ('name_first', 'Sipho'),
            ('name_last', ''),
            ('email_address', 'sipho@example.com'),
            ('merchant_id', '10000100'),
            ('token', 'pf-live-tok-999'),
            ('billing_date', '2027-01-01'),
        ]
        param_parts = [f'{k}={quote_plus(v)}' for k, v in live_pairs]
        param_parts.append(f'passphrase={quote_plus("TestPassphrase123")}')
        live_sig = hashlib.md5('&'.join(param_parts).encode('utf-8')).hexdigest().lower()
        live_body = urlencode(live_pairs + [('signature', live_sig)])

        mock_valid = MagicMock(status_code=200, text='VALID')
        with override_settings(PAYFAST_VALIDATE_REMOTE=True), patch(
            'payments.services_payfast.requests.post', return_value=mock_valid
        ) as mock_post:
            resp = self.client.post(
                reverse('payments:payfast_itn'),
                data=live_body,
                content_type='application/x-www-form-urlencoded',
            )

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(mock_post.called)
        sent_validate_body = mock_post.call_args.kwargs['data'].decode('utf-8')
        self.assertNotIn('signature=', sent_validate_body)

        self.policy.refresh_from_db()
        self.assertEqual(self.policy.payfast_status, 'ACTIVE')
        self.assertEqual(self.policy.payfast_token, 'pf-live-tok-999')
        self.assertTrue(
            Payment.objects.filter(
                policy=self.policy, reference_number='PF-20261214168001', status='COMPLETED'
            ).exists()
        )
