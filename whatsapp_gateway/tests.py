import hashlib
import hmac
import io
import json
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from branches.models import Bank, Branch
from members.models import Member, OtpVerification, Policy
from payments.models import Payment, PaymentAllocation
from schemes.models import Plan, Scheme
from whatsapp_gateway.models import WhatsAppMessageLog, WhatsAppOptInLog
from whatsapp_gateway.services import (
    TEMPLATE_ARREAR_REMINDER,
    TEMPLATE_LAPSE_WARNING,
    TEMPLATE_OTP_VERIFY,
    TEMPLATE_PAYMENT_RECEIVED,
    TEMPLATE_POLICY_ISSUED_PDF,
    _extract_meta_error,
    mark_phone_opted_out,
    maybe_send_payment_receipt_whatsapp,
    maybe_send_policy_issued_whatsapp,
    normalize_sa_phone,
    record_whatsapp_opt_in,
    send_arrear_reminder,
    send_lapse_warning,
    send_otp,
    send_payment_received,
    send_policy_document,
    send_template_message,
    upload_media,
)

WA_TEST_SETTINGS = {
    'META_WA_ENABLED': True,
    'META_WA_PHONE_NUMBER_ID': '111222333444',
    'META_WA_WABA_ID': '999888777666',
    'META_WA_ACCESS_TOKEN': 'test-system-user-token',
    'META_WA_APP_SECRET': 'super-secret-meta-app-key',
    'META_WA_VERIFY_TOKEN': 'verify-token-legacycore',
    'META_WA_API_VERSION': 'v21.0',
    'META_WA_DEFAULT_COUNTRY_CODE': '27',
    'META_WA_TIMEOUT_SECONDS': 10,
    'LEGACYCORE_BILLING_START_DATE': '2026-01-01',
}


def _mock_response(ok=True, status_code=200, json_data=None, text=''):
    resp = MagicMock()
    resp.ok = ok
    resp.status_code = status_code
    resp.json.return_value = json_data if json_data is not None else {}
    resp.text = text or json.dumps(resp.json.return_value)
    return resp


def _sign_body(raw_body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return f'sha256={digest}'


@override_settings(**WA_TEST_SETTINGS)
class WhatsAppGatewayTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.first() or Bank.objects.create(name='Test Bank', branch_code='123456')
        self.branch = Branch.objects.create(name='Test Branch', code='TB01', bank=self.bank)
        self.scheme = Scheme.objects.create(name='Ubuntu Funeral Parlour', branch=self.branch)
        self.plan = Plan.objects.create(
            scheme=self.scheme,
            name='Ubuntu Family R20k',
            premium=Decimal('150.00'),
            main_cover=Decimal('20000.00'),
            is_active=True,
        )
        self.member = Member.objects.create(
            first_name='Thabo',
            last_name='Mokoena',
            id_number='8805125009088',
            date_of_birth=date(1988, 5, 12),
            phone_number='082 123 4567',
            whatsapp_number='+27 82 123 4567',
            email='thabo@example.co.za',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='UBU-0001',
            premium_amount=Decimal('150.00'),
            cover_amount=Decimal('20000.00'),
            status='active',
            is_complete=True,
            start_date=date(2026, 1, 1),
            cover_date=date(2026, 4, 1),
        )

    # ─── Phone normalization ─────────────────────────────────────────────────

    def test_normalize_sa_phone_variants(self):
        self.assertEqual(normalize_sa_phone('0821234567'), '27821234567')
        self.assertEqual(normalize_sa_phone('082 123-4567'), '27821234567')
        self.assertEqual(normalize_sa_phone('+27 82 123 4567'), '27821234567')
        self.assertEqual(normalize_sa_phone('27821234567'), '27821234567')
        self.assertEqual(normalize_sa_phone('0027821234567'), '27821234567')
        self.assertEqual(normalize_sa_phone('+27 082 123 4567'), '27821234567')
        self.assertEqual(normalize_sa_phone('821234567'), '27821234567')
        with self.assertRaises(ValueError):
            normalize_sa_phone('')
        with self.assertRaises(ValueError):
            normalize_sa_phone('12345')

    # ─── Core template & helper sends ────────────────────────────────────────

    @patch('whatsapp_gateway.services.requests.post')
    def test_send_otp_persists_wamid_and_bypasses_opt_out(self, mock_post):
        mark_phone_opted_out('0821234567')
        mock_post.return_value = _mock_response(
            ok=True,
            json_data={'messages': [{'id': 'wamid.OTP_001'}]},
        )

        log = send_otp('082 123 4567', '654321', policy=self.policy, scheme_name=self.scheme.name)

        self.assertEqual(log.status, 'sent')
        self.assertEqual(log.wamid, 'wamid.OTP_001')
        self.assertEqual(log.category, 'authentication')
        self.assertEqual(log.template_name, TEMPLATE_OTP_VERIFY)
        self.assertEqual(log.client_phone, '27821234567')
        called_url = mock_post.call_args.args[0]
        self.assertEqual(called_url, 'https://graph.facebook.com/v21.0/111222333444/messages')

    @patch('whatsapp_gateway.services.requests.post')
    def test_utility_template_skipped_when_opted_out(self, mock_post):
        mark_phone_opted_out('+27 82 123 4567')

        log = send_payment_received(
            self.policy,
            amount=Decimal('150.00'),
            reference='EFT-2026-05',
            scheme_name=self.scheme.name,
        )

        self.assertEqual(log.status, 'skipped_opt_out')
        self.assertEqual(log.template_name, TEMPLATE_PAYMENT_RECEIVED)
        mock_post.assert_not_called()

    @patch('whatsapp_gateway.services.requests.post')
    def test_upload_media_and_send_policy_document(self, mock_post):
        mock_post.side_effect = [
            _mock_response(ok=True, json_data={'id': 'MEDIA_PDF_999'}),
            _mock_response(ok=True, json_data={'messages': [{'id': 'wamid.PDF_001'}]}),
        ]

        log = send_policy_document(self.policy, b'%PDF-1.4 test bytes', scheme_name=self.scheme.name)

        self.assertEqual(log.status, 'sent')
        self.assertEqual(log.wamid, 'wamid.PDF_001')
        self.assertEqual(log.template_name, TEMPLATE_POLICY_ISSUED_PDF)
        self.assertEqual(mock_post.call_count, 2)
        self.assertTrue(mock_post.call_args_list[0].args[0].endswith('/media'))
        sent_payload = mock_post.call_args_list[1].kwargs['json']
        header_doc = sent_payload['template']['components'][0]['parameters'][0]['document']
        self.assertEqual(header_doc['id'], 'MEDIA_PDF_999')
        self.assertTrue(header_doc['filename'].endswith('.pdf'))

    @patch('whatsapp_gateway.services.requests.post')
    def test_send_template_logs_meta_api_error(self, mock_post):
        mock_post.return_value = _mock_response(
            ok=False,
            status_code=400,
            json_data={'error': {'code': 132001, 'message': 'Template name does not exist'}},
        )

        log = send_arrear_reminder(
            self.policy,
            amount_due=Decimal('150.00'),
            due_date=date(2026, 5, 7),
            scheme_name=self.scheme.name,
            billing_cycle='2026-05',
        )

        self.assertEqual(log.status, 'failed')
        self.assertEqual(log.error_code, '132001')
        self.assertIn('Template name does not exist', log.error_message)
        self.assertEqual(log.billing_cycle, '2026-05')

    # ─── Webhook GET & POST ──────────────────────────────────────────────────

    def test_webhook_get_verification(self):
        url = reverse('whatsapp_gateway:webhook')
        resp_ok = self.client.get(url, {
            'hub.mode': 'subscribe',
            'hub.verify_token': 'verify-token-legacycore',
            'hub.challenge': 'CHALLENGE_987',
        })
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.content.decode(), 'CHALLENGE_987')

        resp_bad = self.client.get(url, {
            'hub.mode': 'subscribe',
            'hub.verify_token': 'wrong-token',
            'hub.challenge': 'CHALLENGE_987',
        })
        self.assertEqual(resp_bad.status_code, 403)

    @override_settings(META_WA_ENABLED=False)
    def test_webhook_hidden_when_disabled(self):
        url = reverse('whatsapp_gateway:webhook')
        resp_get = self.client.get(url, {
            'hub.mode': 'subscribe',
            'hub.verify_token': 'verify-token-legacycore',
            'hub.challenge': 'CHALLENGE_987',
        })
        self.assertEqual(resp_get.status_code, 404)
        resp_post = self.client.post(url, data='{}', content_type='application/json')
        self.assertEqual(resp_post.status_code, 404)

    def test_webhook_post_rejects_invalid_signature(self):
        url = reverse('whatsapp_gateway:webhook')
        resp = self.client.post(
            url,
            data=json.dumps({'entry': []}),
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256='sha256=deadbeef',
        )
        self.assertEqual(resp.status_code, 403)

    def test_webhook_post_updates_message_status(self):
        log = WhatsAppMessageLog.objects.create(
            wamid='wamid.STATUS_123',
            policy=self.policy,
            client_phone='27821234567',
            scheme_name=self.scheme.name,
            template_name=TEMPLATE_PAYMENT_RECEIVED,
            status='sent',
        )
        payload = {
            'object': 'whatsapp_business_account',
            'entry': [{
                'changes': [{
                    'field': 'messages',
                    'value': {
                        'statuses': [{
                            'id': 'wamid.STATUS_123',
                            'status': 'failed',
                            'errors': [{'code': 131026, 'title': 'Message undeliverable'}],
                        }]
                    },
                }]
            }],
        }
        raw = json.dumps(payload).encode('utf-8')
        resp = self.client.post(
            reverse('whatsapp_gateway:webhook'),
            data=raw,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=_sign_body(raw, WA_TEST_SETTINGS['META_WA_APP_SECRET']),
        )
        self.assertEqual(resp.status_code, 200)
        log.refresh_from_db()
        self.assertEqual(log.status, 'failed')
        self.assertEqual(log.error_code, '131026')
        self.assertIn('Message undeliverable', log.error_message)

    @patch('whatsapp_gateway.services.requests.post')
    def test_webhook_post_stop_opts_out_and_replies(self, mock_post):
        record_whatsapp_opt_in(
            member=self.member,
            phone='0821234567',
            scheme=self.scheme,
            source='otp_application',
            otp_verified=True,
        )
        mock_post.return_value = _mock_response(ok=True, json_data={'messages': [{'id': 'wamid.REPLY_1'}]})

        payload = {
            'object': 'whatsapp_business_account',
            'entry': [{
                'changes': [{
                    'field': 'messages',
                    'value': {
                        'messages': [{
                            'from': '27821234567',
                            'type': 'text',
                            'text': {'body': '  STOP  '},
                        }]
                    },
                }]
            }],
        }
        raw = json.dumps(payload).encode('utf-8')
        resp = self.client.post(
            reverse('whatsapp_gateway:webhook'),
            data=raw,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=_sign_body(raw, WA_TEST_SETTINGS['META_WA_APP_SECRET']),
        )
        self.assertEqual(resp.status_code, 200)
        opt_in = WhatsAppOptInLog.objects.get(phone_e164='27821234567')
        self.assertTrue(opt_in.opted_out)
        self.assertIsNotNone(opt_in.opted_out_at)
        self.assertEqual(mock_post.call_count, 1)

    @patch('whatsapp_gateway.services.requests.post')
    def test_webhook_post_general_message_sends_desk_reply(self, mock_post):
        mock_post.return_value = _mock_response(ok=True, json_data={'messages': [{'id': 'wamid.DESK_1'}]})
        payload = {
            'object': 'whatsapp_business_account',
            'entry': [{
                'changes': [{
                    'field': 'messages',
                    'value': {
                        'messages': [{
                            'from': '27821234567',
                            'type': 'text',
                            'text': {'body': 'Hi, can I add a child?'},
                        }]
                    },
                }]
            }],
        }
        raw = json.dumps(payload).encode('utf-8')
        resp = self.client.post(
            reverse('whatsapp_gateway:webhook'),
            data=raw,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=_sign_body(raw, WA_TEST_SETTINGS['META_WA_APP_SECRET']),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_post.call_count, 1)
        sent_body = mock_post.call_args.kwargs['json']['text']['body']
        self.assertIn('automated LegacyCore policy administration desk', sent_body)

    # ─── Management command: send_whatsapp_reminders ─────────────────────────

    @patch('whatsapp_gateway.services.requests.post')
    def test_send_whatsapp_reminders_dedup_and_dry_run(self, mock_post):
        mock_post.return_value = _mock_response(ok=True, json_data={'messages': [{'id': 'wamid.REM_1'}]})

        # Policy 1 (self.policy): unpaid in 2026-05, start_date 2026-05-01 -> arrear_reminder
        self.policy.start_date = date(2026, 5, 1)
        self.policy.save(update_fields=['start_date'])

        # Policy 2: in grace period -> lapse_warning
        member2 = Member.objects.create(
            first_name='Nomsa',
            last_name='Dlamini',
            id_number='9007180009082',
            date_of_birth=date(1990, 7, 18),
            phone_number='0839876543',
        )
        grace_policy = Policy.objects.create(
            member=member2,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='UBU-0002',
            premium_amount=Decimal('150.00'),
            status='grace',
            lapse_warning='warning',
            is_complete=True,
            start_date=date(2026, 1, 1),
        )

        # Policy 3: already paid for 2026-05 -> skipped
        member3 = Member.objects.create(
            first_name='Sipho',
            last_name='Ndlovu',
            id_number='8501015009087',
            date_of_birth=date(1985, 1, 1),
            phone_number='0845551234',
        )
        paid_policy = Policy.objects.create(
            member=member3,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='UBU-0003',
            premium_amount=Decimal('150.00'),
            status='active',
            is_complete=True,
            start_date=date(2026, 1, 1),
        )
        pmt = Payment.objects.create(
            member=member3,
            policy=paid_policy,
            amount=Decimal('150.00'),
            date=date(2026, 5, 2),
            payment_method='EFT',
            status='COMPLETED',
        )
        PaymentAllocation.objects.create(
            payment=pmt,
            member=member3,
            policy=paid_policy,
            scheme=self.scheme,
            coverage_month=date(2026, 5, 1),
            allocated_amount=Decimal('150.00'),
            allocation_status='ALLOCATED',
        )

        # Dry-run sends nothing and creates no logs
        out_dry = io.StringIO()
        call_command('send_whatsapp_reminders', '--dry-run', '--as-of', '2026-05-05', stdout=out_dry)
        self.assertEqual(mock_post.call_count, 0)
        self.assertEqual(WhatsAppMessageLog.objects.count(), 0)
        self.assertIn('arrear_sent=1', out_dry.getvalue())
        self.assertIn('lapse_sent=1', out_dry.getvalue())
        self.assertIn('paid_skipped=1', out_dry.getvalue())

        # Safety lock: live send aborts when META_WA_REMINDERS_ENABLED=False (default OTP-only mode)
        out_locked = io.StringIO()
        with override_settings(META_WA_REMINDERS_ENABLED=False):
            call_command('send_whatsapp_reminders', '--as-of', '2026-05-05', stdout=out_locked)
        self.assertIn('META_WA_REMINDERS_ENABLED=False', out_locked.getvalue())
        mock_post.assert_not_called()

        # Live run sends 2 messages (1 arrear + 1 lapse) when explicitly enabled
        out_live1 = io.StringIO()
        with override_settings(META_WA_REMINDERS_ENABLED=True):
            call_command('send_whatsapp_reminders', '--as-of', '2026-05-05', stdout=out_live1)
            self.assertEqual(mock_post.call_count, 2)
            self.assertTrue(
                WhatsAppMessageLog.objects.filter(
                    policy=self.policy, template_name=TEMPLATE_ARREAR_REMINDER, billing_cycle='2026-05', status='sent'
                ).exists()
            )
            self.assertTrue(
                WhatsAppMessageLog.objects.filter(
                    policy=grace_policy, template_name=TEMPLATE_LAPSE_WARNING, billing_cycle='2026-05', status='sent'
                ).exists()
            )

            # Second run in the same billing cycle deduplicates both
            out_live2 = io.StringIO()
            call_command('send_whatsapp_reminders', '--as-of', '2026-05-06', stdout=out_live2)
            self.assertEqual(mock_post.call_count, 2)
            self.assertIn('dedup_skipped=2', out_live2.getvalue())

    @patch('whatsapp_gateway.services.requests.post')
    @override_settings(LEGACYCORE_BILLING_START_DATE='2027-01-01', META_WA_REMINDERS_ENABLED=True)
    def test_send_whatsapp_reminders_respects_jan_2027_billing_floor(self, mock_post):
        self.policy.start_date = date(2024, 6, 1)
        self.policy.inception_date = date(2024, 6, 1)
        self.policy.lapse_warning = 'warning'
        self.policy.save(update_fields=['start_date', 'inception_date', 'lapse_warning'])

        # Pre-launch date: skips cleanly with zero sends
        out_pre = io.StringIO()
        call_command('send_whatsapp_reminders', '--as-of', '2026-12-26', '--dry-run', stdout=out_pre)
        self.assertIn('skipping reminders for pre-launch cycle 2026-12', out_pre.getvalue())
        mock_post.assert_not_called()

        # Launch month 2027-01-08: historical 2024 inception + stale warning is arrear_reminder, NOT lapse_warning
        out_jan = io.StringIO()
        call_command('send_whatsapp_reminders', '--as-of', '2027-01-08', '--dry-run', stdout=out_jan)
        self.assertIn('arrear_sent=1', out_jan.getvalue())
        self.assertIn('lapse_sent=0', out_jan.getvalue())
        mock_post.assert_not_called()

    def test_extract_meta_error_includes_subcode_and_user_msg(self):
        fake_resp = MagicMock()
        fake_resp.status_code = 400
        fake_resp.json.return_value = {
            'error': {
                'code': 200,
                'error_subcode': 2388001,
                'message': 'API access blocked.',
                'error_user_msg': 'Your app is temporarily restricted.',
                'error_data': {'details': 'Payment method required'},
            }
        }
        code, msg = _extract_meta_error(fake_resp)
        self.assertEqual(code, '200')
        self.assertIn('subcode=2388001', msg)
        self.assertIn('Your app is temporarily restricted.', msg)
        self.assertIn('details=Payment method required', msg)

    # ─── Gated automated triggers (OFF by default) ───────────────────────────

    @patch('whatsapp_gateway.services.requests.post')
    def test_auto_send_policy_pdf_gated_and_deduplicated(self, mock_post):
        self.policy.document.save('pol.pdf', ContentFile(b'%PDF-1.4 test'), save=True)
        self.addCleanup(lambda: self.policy.document.delete(save=False))

        # Off by default -> no network call
        with override_settings(META_WA_AUTO_SEND_POLICY_PDF=False):
            self.assertIsNone(maybe_send_policy_issued_whatsapp(self.policy))
            mock_post.assert_not_called()

        # Enabled -> uploads PDF and sends once; second call is deduplicated
        mock_post.side_effect = [
            _mock_response(ok=True, json_data={'id': 'MEDIA_AUTO_1'}),
            _mock_response(ok=True, json_data={'messages': [{'id': 'wamid.AUTO_PDF_1'}]}),
        ]
        with override_settings(META_WA_AUTO_SEND_POLICY_PDF=True):
            log = maybe_send_policy_issued_whatsapp(self.policy)
            self.assertIsNotNone(log)
            self.assertEqual(log.status, 'sent')
            self.assertEqual(log.template_name, TEMPLATE_POLICY_ISSUED_PDF)
            self.assertEqual(mock_post.call_count, 2)

            self.assertIsNone(maybe_send_policy_issued_whatsapp(self.policy))
            self.assertEqual(mock_post.call_count, 2)

    @patch('whatsapp_gateway.services.requests.post')
    def test_auto_send_payment_receipt_gated_by_flag_and_status(self, mock_post):
        pmt_pending = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount=Decimal('150.00'),
            date=date(2026, 5, 2),
            payment_method='EFT',
            status='PENDING',
            reference_number='REF-PEND-1',
        )
        pmt_completed = Payment.objects.create(
            member=self.member,
            policy=self.policy,
            amount=Decimal('150.00'),
            date=date(2026, 5, 2),
            payment_method='EFT',
            status='COMPLETED',
            reference_number='REF-COMP-1',
        )

        # Off by default -> no network call
        with override_settings(META_WA_AUTO_SEND_PAYMENT_RECEIPT=False):
            self.assertIsNone(maybe_send_payment_receipt_whatsapp(pmt_completed, billing_cycle='2026-05'))
            mock_post.assert_not_called()

        # Enabled -> PENDING skipped; COMPLETED sends payment_received
        mock_post.return_value = _mock_response(
            ok=True,
            json_data={'messages': [{'id': 'wamid.AUTO_PMT_1'}]},
        )
        with override_settings(META_WA_AUTO_SEND_PAYMENT_RECEIPT=True):
            self.assertIsNone(maybe_send_payment_receipt_whatsapp(pmt_pending, billing_cycle='2026-05'))
            mock_post.assert_not_called()

            log = maybe_send_payment_receipt_whatsapp(pmt_completed, billing_cycle='2026-05')
            self.assertIsNotNone(log)
            self.assertEqual(log.status, 'sent')
            self.assertEqual(log.template_name, TEMPLATE_PAYMENT_RECEIVED)
            self.assertEqual(log.billing_cycle, '2026-05')
            self.assertEqual(mock_post.call_count, 1)

    def test_whatsapp_usage_tracker_aggregates_and_scopes_by_branch_and_scheme(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Group

        User = get_user_model()
        branch_b = Branch.objects.create(name='Branch Beta', code='TB02', bank=self.bank)
        scheme_b = Scheme.objects.create(name='Scheme Beta', branch=branch_b)

        # Log A auto-populates scheme & branch from policy
        log_a = WhatsAppMessageLog.objects.create(
            wamid='wamid.TRK_A',
            policy=self.policy,
            client_phone='27821234567',
            template_name=TEMPLATE_OTP_VERIFY,
            category='authentication',
            status='sent',
        )
        self.assertEqual(log_a.scheme_id, self.scheme.pk)
        self.assertEqual(log_a.branch_id, self.branch.pk)

        WhatsAppMessageLog.objects.create(
            wamid='wamid.TRK_B',
            scheme=scheme_b,
            client_phone='27839876543',
            template_name=TEMPLATE_PAYMENT_RECEIVED,
            category='utility',
            status='delivered',
        )

        admin_user = User.objects.create_superuser('wa_admin', 'wa_admin@test.local', 'Pass1234!')
        bo_group, _ = Group.objects.get_or_create(name='Branch Owner')
        bo_user = User.objects.create_user('wa_bo_a', 'wa_bo_a@test.local', 'Pass1234!')
        bo_user.branch = self.branch
        bo_user.save()
        bo_user.groups.add(bo_group)

        tracker_url = reverse('communications:whatsapp_usage_tracker')

        # Superuser sees both branches & schemes + CSV export
        self.client.force_login(admin_user)
        resp_admin = self.client.get(tracker_url)
        self.assertEqual(resp_admin.status_code, 200)
        self.assertContains(resp_admin, 'Test Branch')
        self.assertContains(resp_admin, 'Branch Beta')
        self.assertContains(resp_admin, 'Ubuntu Funeral Parlour')
        self.assertContains(resp_admin, 'Scheme Beta')

        resp_csv = self.client.get(tracker_url, {'export': 'csv'})
        self.assertEqual(resp_csv.status_code, 200)
        csv_text = resp_csv.content.decode('utf-8')
        self.assertIn('Auth (OTP)', csv_text)
        self.assertIn('Test Branch', csv_text)
        self.assertIn('Branch Beta', csv_text)

        # Branch Owner A only sees Test Branch / Ubuntu Funeral Parlour
        self.client.force_login(bo_user)
        resp_bo = self.client.get(tracker_url)
        self.assertEqual(resp_bo.status_code, 200)
        self.assertContains(resp_bo, 'Test Branch')
        self.assertNotContains(resp_bo, 'Branch Beta')
