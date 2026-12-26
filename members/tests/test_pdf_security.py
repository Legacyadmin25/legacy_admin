import io
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core import mail
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from pypdf import PdfReader, PdfWriter

from branches.models import Bank, Branch
from members.models import Member, Policy
from members.utils.email_sender import send_policy_document_email
from members.utils.pdf_security import (
    POPIA_PASSWORD_NOTICE,
    encrypt_pdf_bytes,
    resolve_policy_pdf_password,
)
from members.views_multi_step import send_policy_confirmation_email
from schemes.models import Plan, Scheme
from whatsapp_gateway.services import send_policy_document


def _make_sample_pdf_bytes() -> bytes:
    """Create a valid minimal 1-page PDF for encryption/decryption round-trip tests."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class PolicyPdfSecurityTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='POPIA Branch', code='POP', bank=self.bank)
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='POPIA Test Scheme',
            prefix='POP',
            registration_no='REG-POP',
            fsp_number='FSP-POP',
            email='popia@example.com',
            phone='0110000000',
            debit_order_no='DO-POP',
            account_no='1234567',
        )
        self.plan = Plan.objects.create(
            scheme=self.scheme,
            name='Family Cover R15 000',
            premium=Decimal('150.00'),
            main_premium=Decimal('150.00'),
            main_cover=Decimal('15000.00'),
            is_active=True,
        )
        self.member = Member.objects.create(
            first_name='Thandi',
            last_name='Nkosi',
            id_number='8501015009087',
            passport_number='A12345678',
            date_of_birth=date(1985, 1, 1),
            gender='Female',
            phone_number='0821234567',
            email='thandi@example.com',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='POP-0001',
            membership_number='POP-0001',
            status='active',
            is_complete=True,
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('150.00'),
        )
        self.sample_pdf = _make_sample_pdf_bytes()
        self.policy.document.save('policy_pop_0001.pdf', ContentFile(self.sample_pdf), save=True)
        self.addCleanup(lambda: self.policy.document.delete(save=False))

    def test_encrypt_pdf_bytes_roundtrip_and_wrong_password(self):
        encrypted, was_encrypted = encrypt_pdf_bytes(self.sample_pdf, '8501015009087')
        self.assertTrue(was_encrypted)
        self.assertNotEqual(encrypted, self.sample_pdf)

        reader = PdfReader(io.BytesIO(encrypted))
        self.assertTrue(reader.is_encrypted)
        self.assertEqual(reader.decrypt('0000000000000'), 0)
        self.assertGreater(reader.decrypt('8501015009087'), 0)
        self.assertEqual(len(reader.pages), 1)

    def test_password_resolution_priority(self):
        # 1. SA ID wins over Passport & DOB
        self.assertEqual(resolve_policy_pdf_password(self.policy), '8501015009087')

        # 2. Passport fallback when SA ID absent
        self.member.id_number = ''
        self.assertEqual(resolve_policy_pdf_password(self.policy), 'A12345678')

        # 3. DOB YYYYMMDD fallback when ID & Passport absent
        self.member.passport_number = ''
        self.assertEqual(resolve_policy_pdf_password(self.policy), '19850101')

        # 4. Empty string when none available
        self.assertEqual(
            resolve_policy_pdf_password(id_number='', passport_number='', date_of_birth=None),
            '',
        )

    def test_confirmation_email_attaches_encrypted_pdf_without_leaking_id(self):
        mail.outbox.clear()
        self.assertTrue(send_policy_confirmation_email(self.policy))
        self.assertEqual(len(mail.outbox), 1)

        msg = mail.outbox[0]
        self.assertIn(POPIA_PASSWORD_NOTICE, msg.body)
        self.assertNotIn(self.member.id_number, msg.subject)
        self.assertNotIn(self.member.id_number, msg.body)
        html_body = msg.alternatives[0][0]
        self.assertIn(POPIA_PASSWORD_NOTICE, html_body)
        self.assertNotIn(self.member.id_number, html_body)

        self.assertEqual(len(msg.attachments), 1)
        fname, content, mimetype = msg.attachments[0]
        self.assertEqual(mimetype, 'application/pdf')
        self.assertTrue(fname.endswith('.pdf'))
        reader = PdfReader(io.BytesIO(content))
        self.assertTrue(reader.is_encrypted)
        self.assertGreater(reader.decrypt(self.member.id_number), 0)

    def test_legacy_policy_email_sender_attaches_encrypted_pdf_without_leaking_id(self):
        mail.outbox.clear()
        self.assertTrue(send_policy_document_email(self.policy))
        self.assertEqual(len(mail.outbox), 1)

        msg = mail.outbox[0]
        self.assertIn(POPIA_PASSWORD_NOTICE, msg.body)
        self.assertNotIn(self.member.id_number, msg.subject)
        self.assertNotIn(self.member.id_number, msg.body)

        self.assertEqual(len(msg.attachments), 1)
        _, content, mimetype = msg.attachments[0]
        self.assertEqual(mimetype, 'application/pdf')
        reader = PdfReader(io.BytesIO(content))
        self.assertTrue(reader.is_encrypted)
        self.assertGreater(reader.decrypt(self.member.id_number), 0)

    @override_settings(
        META_WA_ENABLED=True,
        META_WA_PHONE_NUMBER_ID='111222333444',
        META_WA_ACCESS_TOKEN='test-token',
        META_WA_API_VERSION='v21.0',
    )
    @patch('whatsapp_gateway.services.requests.post')
    def test_whatsapp_send_policy_document_uploads_encrypted_pdf(self, mock_post):
        media_resp = MagicMock()
        media_resp.status_code = 200
        media_resp.json.return_value = {'id': 'media-123'}

        send_resp = MagicMock()
        send_resp.status_code = 200
        send_resp.json.return_value = {'messages': [{'id': 'wamid.SEC1'}]}
        mock_post.side_effect = [media_resp, send_resp]

        log = send_policy_document(self.policy, self.sample_pdf, scheme_name=self.scheme.name)
        self.assertEqual(log.status, 'sent')

        # First POST is /media upload
        media_call_kwargs = mock_post.call_args_list[0].kwargs
        uploaded_tuple = media_call_kwargs['files']['file']
        uploaded_bytes = uploaded_tuple[1]
        reader = PdfReader(io.BytesIO(uploaded_bytes))
        self.assertTrue(reader.is_encrypted)
        self.assertGreater(reader.decrypt(self.member.id_number), 0)

        # Second POST template payload must NOT contain the member's ID number
        msg_payload = str(mock_post.call_args_list[1].kwargs['json'])
        self.assertNotIn(self.member.id_number, msg_payload)
