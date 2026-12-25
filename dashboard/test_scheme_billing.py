from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from branches.models import Bank, Branch
from dashboard.services_billing import (
    generate_monthly_invoices_for_all_schemes,
    generate_or_refresh_scheme_invoice,
)
from members.communications.models import SMSLog
from schemes.models import Scheme
from settings_app.models import SchemeBillingInvoice, SystemBillingSettings
from whatsapp_gateway.models import WhatsAppMessageLog

User = get_user_model()


class SchemeSystemBillingTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.first() or Bank.objects.create(name='Test Bank', branch_code='250655')
        self.branch = Branch.objects.create(name='Main Branch', code='MB01', bank=self.bank)
        self.demo_branch = Branch.objects.create(name='Training Demo', code='DEMO', bank=self.bank)

        self.scheme_a = Scheme.objects.create(name='Alpha Funerals', branch=self.branch, email='alpha@test.local', active=True)
        self.scheme_b = Scheme.objects.create(name='Beta Funerals', branch=self.branch, email='beta@test.local', active=True)
        self.demo_scheme = Scheme.objects.create(name='Demo Parlour', branch=self.demo_branch, active=True)

        self.billing_month = timezone.localdate().replace(day=1)

        self.cfg = SystemBillingSettings.get_solo()
        self.cfg.monthly_system_fee = Decimal('250.00')
        self.cfg.sms_unit_rate = Decimal('0.50')
        self.cfg.whatsapp_auth_unit_rate = Decimal('0.35')
        self.cfg.whatsapp_utility_unit_rate = Decimal('0.15')
        self.cfg.due_day_of_month = 7
        self.cfg.bank_name = 'FNB'
        self.cfg.account_number = '62001234567'
        self.cfg.branch_code = '250655'
        self.cfg.save()

        self.admin = User.objects.create_superuser('bill_admin', 'admin@test.local', 'Pass1234!')
        sm_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        self.sm_a = User.objects.create_user('sm_alpha', 'sma@test.local', 'Pass1234!')
        self.sm_a.groups.add(sm_group)
        self.sm_a.assigned_schemes.add(self.scheme_a)

    def test_invoice_calculation_skips_demo_and_freezes_paid(self):
        # 4 SENT SMS + 1 FAILED SMS (not billed)
        for _ in range(4):
            SMSLog.objects.create(scheme=self.scheme_a, phone_number='+27820000001', message='OTP', status='SENT')
        SMSLog.objects.create(scheme=self.scheme_a, phone_number='+27820000001', message='Fail', status='FAILED')

        # 2 WhatsApp Auth OTP + 3 WhatsApp Utility (1 read, 2 delivered) + 1 failed (not billed)
        for i in range(2):
            WhatsAppMessageLog.objects.create(
                wamid=f'wamid.A{i}', scheme=self.scheme_a, client_phone='27820000001',
                template_name='otp_verify', category='authentication', status='sent',
            )
        for i, st in enumerate(('read', 'delivered', 'delivered')):
            WhatsAppMessageLog.objects.create(
                wamid=f'wamid.U{i}', scheme=self.scheme_a, client_phone='27820000001',
                template_name='payment_received', category='utility', status=st,
            )
        WhatsAppMessageLog.objects.create(
            wamid='wamid.F1', scheme=self.scheme_a, client_phone='27820000001',
            template_name='payment_received', category='utility', status='failed',
        )

        stats = generate_monthly_invoices_for_all_schemes(self.billing_month)
        self.assertEqual(stats['created'], 2)
        self.assertFalse(SchemeBillingInvoice.objects.filter(scheme=self.demo_scheme).exists())

        inv = SchemeBillingInvoice.objects.get(scheme=self.scheme_a, billing_month=self.billing_month)
        # 250.00 + (4 * 0.50 = 2.00) + (2 * 0.35 = 0.70) + (3 * 0.15 = 0.45) = 253.15
        self.assertEqual(inv.sms_count, 4)
        self.assertEqual(inv.sms_total, Decimal('2.00'))
        self.assertEqual(inv.whatsapp_auth_count, 2)
        self.assertEqual(inv.whatsapp_auth_total, Decimal('0.70'))
        self.assertEqual(inv.whatsapp_utility_count, 3)
        self.assertEqual(inv.whatsapp_utility_total, Decimal('0.45'))
        self.assertEqual(inv.total_amount, Decimal('253.15'))

        # Mark PAID -> refresh leaves invoice frozen even if more SMS arrive
        inv.status = 'PAID'
        inv.save(update_fields=['status'])
        SMSLog.objects.create(scheme=self.scheme_a, phone_number='+27820000001', message='Later', status='SENT')

        inv_after, created = generate_or_refresh_scheme_invoice(self.scheme_a, self.billing_month)
        self.assertFalse(created)
        self.assertEqual(inv_after.status, 'PAID')
        self.assertEqual(inv_after.sms_count, 4)
        self.assertEqual(inv_after.total_amount, Decimal('253.15'))

    def test_billing_hub_banner_and_pdf_permissions(self):
        inv_a, _ = generate_or_refresh_scheme_invoice(self.scheme_a, self.billing_month)
        inv_b, _ = generate_or_refresh_scheme_invoice(self.scheme_b, self.billing_month)

        # Admin can view hub, save settings, and download PDF
        self.client.force_login(self.admin)
        hub_url = reverse('dashboard:scheme_billing_hub')
        resp = self.client.get(hub_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, inv_a.invoice_number)

        pdf_resp = self.client.get(reverse('dashboard:scheme_invoice_pdf', args=[inv_a.pk]))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_resp.content.startswith(b'%PDF'))

        # Scheme Manager sees Payment Due banner + bank details while UNPAID
        self.client.force_login(self.sm_a)
        dash_url = reverse('dashboard:scheme_dashboard', args=[self.scheme_a.pk])
        dash_resp = self.client.get(dash_url)
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, 'System Payment')
        self.assertContains(dash_resp, '62001234567')
        self.assertContains(dash_resp, inv_a.invoice_number)

        # Scheme Manager can download own PDF, blocked from other scheme & admin hub
        self.assertEqual(self.client.get(reverse('dashboard:scheme_invoice_pdf', args=[inv_a.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard:scheme_invoice_pdf', args=[inv_b.pk])).status_code, 403)
        self.assertEqual(self.client.get(hub_url).status_code, 403)

        # Admin marks PAID -> banner disappears from Scheme Dashboard
        self.client.force_login(self.admin)
        self.client.post(hub_url, {
            'action': 'mark_paid',
            'invoice_id': inv_a.pk,
            'billing_month': self.billing_month.strftime('%Y-%m'),
        })
        inv_a.refresh_from_db()
        self.assertEqual(inv_a.status, 'PAID')

        self.client.force_login(self.sm_a)
        dash_paid = self.client.get(dash_url)
        self.assertNotContains(dash_paid, '62001234567')
