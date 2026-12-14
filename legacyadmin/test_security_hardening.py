import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from audit.models import AuditLog
from branches.models import Bank, Branch
from members.models import Member, Policy
from schemes.models import Plan, Scheme


class SecurityHardeningTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.superuser = User.objects.create_user(
            username='sec_super',
            password='StrongPassword!123',
            is_superuser=True,
            is_staff=True,
        )
        self.g_branch_owner, _ = Group.objects.get_or_create(name='Branch Owner')
        self.g_agent, _ = Group.objects.get_or_create(name='Agent')

        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='Sec Branch', bank=self.bank, code='SEC1')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Sec Scheme',
            prefix='SEC',
            registration_no='REG-SEC',
            fsp_number='FSP-SEC',
            email='sec@example.com',
            phone='0390001111',
            debit_order_no='DO-SEC',
            account_no='620001111',
        )
        self.plan = Plan.objects.create(
            name='Sec Plan',
            scheme=self.scheme,
            premium=Decimal('150.00'),
            main_premium=Decimal('150.00'),
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('70.00'),
        )

        self.staff_user = User.objects.create_user(
            username='sec_branch_owner',
            password='StrongPassword!123',
            branch=self.branch,
        )
        self.staff_user.groups.add(self.g_branch_owner)

        self.agent_user = User.objects.create_user(
            username='sec_agent',
            password='StrongPassword!123',
            branch=self.branch,
        )
        self.agent_user.groups.add(self.g_agent)

    def tearDown(self):
        cache.clear()

    def test_protected_media_blocks_private_folders_and_traversal_while_allowing_public_branding(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            media_root = Path(tmpdir)
            for rel, content in [
                ('logos/scheme.png', b'png-bytes'),
                ('plan_terms/terms.pdf', b'%PDF-terms'),
                ('policies/private_cert.pdf', b'%PDF-private-cert'),
                ('claim_docs/id_scan.pdf', b'%PDF-private-claim'),
                ('imports/client_list.xlsx', b'xlsx-bytes'),
            ]:
                target = media_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)

            with override_settings(MEDIA_ROOT=str(media_root)):
                # Public branding assets allowed without login
                r_logo = self.client.get('/media/logos/scheme.png')
                self.assertEqual(r_logo.status_code, 200)
                r_logo.close()

                r_terms = self.client.get('/media/plan_terms/terms.pdf')
                self.assertEqual(r_terms.status_code, 200)
                r_terms.close()

                # Private client folders blocked for anonymous visitors
                self.assertEqual(self.client.get('/media/policies/private_cert.pdf').status_code, 404)
                self.assertEqual(self.client.get('/media/claim_docs/id_scan.pdf').status_code, 404)
                self.assertEqual(self.client.get('/media/imports/client_list.xlsx').status_code, 404)

                # Traversal attempts out of public prefix blocked
                self.assertEqual(self.client.get('/media/logos/../policies/private_cert.pdf').status_code, 404)

                # Agent role still cannot scrape arbitrary media files
                self.client.force_login(self.agent_user)
                self.assertEqual(self.client.get('/media/policies/private_cert.pdf').status_code, 404)

                # Authorized internal staff/branch owner can access media
                self.client.force_login(self.staff_user)
                r_claim = self.client.get('/media/claim_docs/id_scan.pdf')
                self.assertEqual(r_claim.status_code, 200)
                r_claim.close()

    def test_metrics_endpoint_requires_superuser_or_staff_and_security_headers_applied(self):
        # Anonymous -> 404 + X-Robots-Tag not set on /metrics/ vs internal paths
        anon_metrics = self.client.get('/metrics/')
        self.assertEqual(anon_metrics.status_code, 404)
        self.assertIn('Permissions-Policy', anon_metrics)

        # Non-staff user -> 404
        self.client.force_login(self.staff_user)
        staff_metrics = self.client.get('/metrics/')
        self.assertEqual(staff_metrics.status_code, 404)

        # Internal path includes noindex header
        login_page = self.client.get('/accounts/login/')
        self.assertEqual(login_page.get('X-Robots-Tag'), 'noindex, nofollow')

        # Superuser -> 200
        self.client.force_login(self.superuser)
        admin_metrics = self.client.get('/metrics/')
        self.assertEqual(admin_metrics.status_code, 200)

    @override_settings(LOGIN_MAX_ATTEMPTS=3, LOGIN_IP_MAX_ATTEMPTS=10, LOGIN_LOCKOUT_SECONDS=300)
    def test_login_brute_force_lockout_and_audit_log(self):
        for _ in range(3):
            resp = self.client.post('/accounts/login/', {
                'username': 'sec_super',
                'password': 'WrongPassword!',
            })
            self.assertEqual(resp.status_code, 200)

        # 4th attempt is locked out with 429 and Retry-After
        locked_resp = self.client.post('/accounts/login/', {
            'username': 'sec_super',
            'password': 'StrongPassword!123',
        })
        self.assertEqual(locked_resp.status_code, 429)
        self.assertTrue(locked_resp.has_header('Retry-After'))
        self.assertTrue(
            AuditLog.objects.filter(action='security_alert', username='sec_super').exists()
        )

        # /admin/login/ also enforces brute-force lockout
        cache.clear()
        for _ in range(3):
            resp_adm = self.client.post('/admin/login/', {
                'username': 'sec_super',
                'password': 'WrongPassword!',
            })
            self.assertEqual(resp_adm.status_code, 200)
        locked_adm = self.client.post('/admin/login/', {
            'username': 'sec_super',
            'password': 'WrongPassword!',
        })
        self.assertEqual(locked_adm.status_code, 429)

    @override_settings(OTP_SEND_RATE_LIMIT=2, PUBLIC_SIGNUP_RATE_LIMIT=5)
    def test_public_diy_honeypot_and_otp_resend_rate_limiting(self):
        # 1. Bot filling hidden honeypot field on public Step 1 is rejected cleanly
        bot_resp = self.client.post(reverse('members:step1_personal'), {
            'website_url': 'https://spam-bot.example',
            'first_name': 'Bot',
            'last_name': 'Spammer',
            'id_number': '9001015009086',
            'gender': 'Male',
            'date_of_birth': '1990-01-01',
            'phone_number': '0821112222',
        })
        self.assertEqual(bot_resp.status_code, 400)
        self.assertFalse(Member.objects.filter(first_name='Bot').exists())

        # 2. Public OTP resend respects OTP_SEND_RATE_LIMIT without spamming BulkSMS
        member = Member.objects.create(
            first_name='Public',
            last_name='Client',
            id_number='9001015009086',
            gender='Male',
            date_of_birth=date(1990, 1, 1),
            phone_number='0823334444',
        )
        policy = Policy.objects.create(
            member=member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='SEC00001',
            membership_number='SEC00001',
            cover_amount=Decimal('20000.00'),
            premium_amount=Decimal('150.00'),
        )
        session = self.client.session
        session['policy_id'] = policy.pk
        session.save()

        resend_url = reverse('members:resend_otp', args=[policy.pk])
        with patch('members.views_multi_step._send_policy_otp', return_value=(True, None, '123456')) as mock_send:
            r1 = self.client.post(resend_url)
            r2 = self.client.post(resend_url)
            r3 = self.client.post(resend_url)

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 429)
        self.assertTrue(r3.has_header('Retry-After'))
        self.assertEqual(mock_send.call_count, 2)
