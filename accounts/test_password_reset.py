"""Tests for Email and SMS OTP self-service password reset flows."""

import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import PasswordResetOTP
from branches.models import Bank, Branch
from schemes.models import Scheme
from settings_app.forms import UserSetupForm

User = get_user_model()


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PasswordResetFlowsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='LGGS', bank=self.bank, code='LGGS')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='RAPH FUNERALS',
            prefix='RAPH',
            registration_no='REG-1',
            fsp_number='FSP-1',
            email='raph@example.com',
            phone='0820001111',
        )
        self.user = User.objects.create_user(
            username='raphowner',
            email='owner@raph.co.za',
            password='OldPass@2026!',
            phone='0821234567',
            first_name='Raph',
            last_name='Owner',
        )

    def test_login_page_contains_forgot_password_link(self):
        resp = self.client.get(reverse('accounts:login'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse('accounts:password_reset'))
        self.assertContains(resp, 'Forgot password?')

    def test_email_password_reset_full_flow_and_strength_check(self):
        reset_url = reverse('accounts:password_reset')
        resp = self.client.post(
            reset_url,
            {'identifier': 'owner@raph.co.za', 'method': 'email'},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('accounts:password_reset_done'), resp['Location'])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['owner@raph.co.za'])

        match = re.search(r'(/accounts/password-reset/confirm/[^"\s]+/)', mail.outbox[0].body)
        self.assertIsNotNone(match)
        confirm_path = match.group(1)

        # Follow confirm redirect to INTERNAL_RESET_SESSION_TOKEN view
        get_confirm = self.client.get(confirm_path, follow=True)
        self.assertEqual(get_confirm.status_code, 200)
        set_pw_url = get_confirm.request['PATH_INFO']

        # Weak password rejected
        weak_resp = self.client.post(
            set_pw_url,
            {'new_password1': 'weakpass', 'new_password2': 'weakpass'},
        )
        self.assertEqual(weak_resp.status_code, 200)
        self.assertContains(weak_resp, 'at least 8 characters long')

        # Strong password accepted
        ok_resp = self.client.post(
            set_pw_url,
            {'new_password1': 'Reset@2026!', 'new_password2': 'Reset@2026!'},
        )
        self.assertRedirects(ok_resp, reverse('accounts:password_reset_complete'))

        # Can now log in with new password
        self.assertTrue(self.client.login(username='raphowner', password='Reset@2026!'))

    @patch('accounts.views_password_reset.send_bulksms')
    def test_sms_otp_flow_hashing_lockout_and_success(self, mock_send_sms):
        reset_url = reverse('accounts:password_reset')
        resp = self.client.post(
            reset_url,
            {'identifier': '0821234567', 'method': 'sms'},
        )
        self.assertRedirects(resp, reverse('accounts:password_reset_sms_verify'))
        self.assertEqual(mock_send_sms.call_count, 1)

        sent_to, sent_body = mock_send_sms.call_args[0]
        self.assertEqual(sent_to, '+27821234567')
        code_match = re.search(r'\b(\d{6})\b', sent_body)
        self.assertIsNotNone(code_match)
        raw_code = code_match.group(1)

        # Raw code is hashed in DB, not stored as plaintext
        otp = PasswordResetOTP.objects.get(user=self.user, is_used=False)
        self.assertNotIn(raw_code, otp.code_hash)

        verify_url = reverse('accounts:password_reset_sms_verify')
        wrong_code = '000000' if raw_code != '000000' else '111111'

        # Wrong OTP increments attempts and locks after 5 tries
        for expected_attempts in range(1, 6):
            bad_resp = self.client.post(
                verify_url,
                {
                    'otp_code': wrong_code,
                    'new_password1': 'SmsReset@2026!',
                    'new_password2': 'SmsReset@2026!',
                },
            )
            self.assertEqual(bad_resp.status_code, 200)
            otp.refresh_from_db()
            self.assertEqual(otp.attempts, expected_attempts)

        self.assertTrue(otp.is_locked())
        # Even the right code fails once locked
        locked_resp = self.client.post(
            verify_url,
            {
                'otp_code': raw_code,
                'new_password1': 'SmsReset@2026!',
                'new_password2': 'SmsReset@2026!',
            },
        )
        self.assertContains(locked_resp, 'Too many incorrect attempts')

        # Request a fresh OTP using +27 format (rate limiter still under 5/ip here)
        resp2 = self.client.post(
            reset_url,
            {'identifier': '+27821234567', 'method': 'sms'},
        )
        self.assertRedirects(resp2, reverse('accounts:password_reset_sms_verify'))
        otp.refresh_from_db()
        self.assertTrue(otp.is_used)  # old OTP invalidated

        new_code = re.search(r'\b(\d{6})\b', mock_send_sms.call_args[0][1]).group(1)
        ok_resp = self.client.post(
            verify_url,
            {
                'otp_code': new_code,
                'new_password1': 'SmsReset@2026!',
                'new_password2': 'SmsReset@2026!',
            },
        )
        self.assertRedirects(ok_resp, reverse('accounts:password_reset_complete'))

        latest_otp = PasswordResetOTP.objects.filter(user=self.user).order_by('-created_at').first()
        self.assertTrue(latest_otp.is_used)
        self.assertTrue(self.client.login(username='raphowner', password='SmsReset@2026!'))

    @patch('accounts.views_password_reset.send_bulksms')
    def test_unknown_identifier_is_non_enumerating(self, mock_send_sms):
        reset_url = reverse('accounts:password_reset')

        resp_email = self.client.post(reset_url, {'identifier': 'nobody@example.com', 'method': 'email'})
        self.assertEqual(resp_email.status_code, 302)
        self.assertIn(reverse('accounts:password_reset_done'), resp_email['Location'])
        self.assertEqual(len(mail.outbox), 0)

        resp_sms = self.client.post(reset_url, {'identifier': '0899999999', 'method': 'sms'})
        self.assertRedirects(resp_sms, reverse('accounts:password_reset_sms_verify'))
        self.assertEqual(mock_send_sms.call_count, 0)

    def test_rate_limit_blocks_excess_requests(self):
        reset_url = reverse('accounts:password_reset')
        for i in range(5):
            r = self.client.post(reset_url, {'identifier': f'unknown{i}@example.com', 'method': 'email'})
            self.assertEqual(r.status_code, 302)

        blocked = self.client.post(reset_url, {'identifier': 'unknown6@example.com', 'method': 'email'})
        self.assertEqual(blocked.status_code, 429)
        self.assertContains(blocked, 'Too many password reset requests', status_code=429)

    def test_user_setup_form_persists_phone_to_user_model(self):
        from django.contrib.auth.models import Group

        mgr_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        form = UserSetupForm(
            data={
                'first_name': 'Thabo',
                'last_name': 'Mokoena',
                'email': 'thabo@raph.co.za',
                'cell_no': '0834445566',
                'username': 'thabom',
                'password': 'Setup@2026!',
                'confirm_password': 'Setup@2026!',
                'branch': str(self.branch.pk),
                'assigned_scheme': str(self.scheme.pk),
                'is_active': 'on',
                'security_groups': [str(mgr_group.pk)],
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        created = form.save()
        created.refresh_from_db()
        self.assertEqual(created.phone, '0834445566')
