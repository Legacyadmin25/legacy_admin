from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from branches.models import Bank, Branch
from members.communications.models import SMSLog
from members.communications.sms_sender import send_otp_sms
from members.forms import PaymentOptionsForm
from members.models import Member, Policy
from schemes.models import Plan, Scheme

User = get_user_model()


class PaymentTogglesAndSMSTrackerTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.first() or Bank.objects.create(name='Test Bank', branch_code='250655')
        self.branch_a = Branch.objects.create(name='Branch Alpha', code='BA01', bank=self.bank)
        self.branch_b = Branch.objects.create(name='Branch Beta', code='BB02', bank=self.bank)

        self.scheme_a = Scheme.objects.create(
            name='Scheme Alpha',
            branch=self.branch_a,
            allow_eft=True,
            allow_easypay=False,
            allow_debit_order=False,
            allow_payfast=False,
        )
        self.scheme_b = Scheme.objects.create(
            name='Scheme Beta',
            branch=self.branch_b,
            allow_eft=True,
            allow_easypay=True,
            allow_debit_order=True,
            allow_payfast=True,
        )
        self.plan_a = Plan.objects.create(
            scheme=self.scheme_a,
            name='Alpha R10k',
            premium=Decimal('100.00'),
            main_cover=Decimal('10000.00'),
            is_active=True,
        )
        self.member_a = Member.objects.create(
            first_name='Sipho',
            last_name='Dlamini',
            id_number='8805125009088',
            date_of_birth=date(1988, 5, 12),
            phone_number='0821234567',
        )
        self.policy_a = Policy.objects.create(
            member=self.member_a,
            scheme=self.scheme_a,
            plan=self.plan_a,
            policy_number='ALP-0001',
            premium_amount=Decimal('100.00'),
            cover_amount=Decimal('10000.00'),
            payment_method='EFT',
        )

        self.admin = User.objects.create_superuser('admin_test', 'admin@test.local', 'Pass1234!')
        branch_group, _ = Group.objects.get_or_create(name='Branch Owner')
        self.branch_owner_a = User.objects.create_user('bo_alpha', 'bo@test.local', 'Pass1234!')
        self.branch_owner_a.branch = self.branch_a
        self.branch_owner_a.save()
        self.branch_owner_a.groups.add(branch_group)

    def test_scheme_get_allowed_payment_methods_respects_toggles(self):
        self.assertEqual(self.scheme_a.get_allowed_payment_methods(), ['EFT'])
        self.assertEqual(
            self.scheme_b.get_allowed_payment_methods(),
            ['EASYPAY', 'DEBIT_ORDER', 'EFT', 'PAYFAST'],
        )

    def test_payment_options_form_rejects_disabled_payment_method(self):
        form_bad = PaymentOptionsForm(
            data={'payment_method': 'PAYFAST', 'eft_agreed': False},
            instance=self.policy_a,
        )
        self.assertFalse(form_bad.is_valid())
        self.assertIn('payment_method', form_bad.errors)

        form_ok = PaymentOptionsForm(
            data={'payment_method': 'EFT', 'eft_agreed': True},
            instance=self.policy_a,
        )
        self.assertTrue(form_ok.is_valid())

    def test_step6_hides_disabled_payment_options_for_scheme(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse('members:step6_payment_options', args=[self.policy_a.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="pm_eft"')
        self.assertNotContains(resp, 'id="pm_payfast"')
        self.assertNotContains(resp, 'id="pm_easypay"')
        self.assertNotContains(resp, 'id="pm_debit_order"')

    def test_sms_log_auto_tracks_scheme_and_branch_and_tracker_aggregates(self):
        log_a = send_otp_sms(
            '0821234567',
            '123456',
            scheme_name=self.scheme_a.name,
            policy=self.policy_a,
            scheme=self.scheme_a,
        )
        # Force status to SENT for tracker test
        log_a.status = 'SENT'
        log_a.save(update_fields=['status'])
        self.assertEqual(log_a.scheme_id, self.scheme_a.pk)
        self.assertEqual(log_a.branch_id, self.branch_a.pk)

        SMSLog.objects.create(
            scheme=self.scheme_b,
            phone_number='+27839876543',
            message='Beta notice',
            status='FAILED',
        )

        # Admin sees both branches & schemes + CSV export
        self.client.force_login(self.admin)
        resp_admin = self.client.get(reverse('communications:sms_usage_tracker'))
        self.assertEqual(resp_admin.status_code, 200)
        self.assertContains(resp_admin, 'Branch Alpha')
        self.assertContains(resp_admin, 'Branch Beta')
        self.assertContains(resp_admin, 'Scheme Alpha')
        self.assertContains(resp_admin, 'Scheme Beta')

        resp_csv = self.client.get(reverse('communications:sms_usage_tracker'), {'export': 'csv'})
        self.assertEqual(resp_csv.status_code, 200)
        csv_body = resp_csv.content.decode('utf-8')
        self.assertIn('Branch Alpha', csv_body)
        self.assertIn('Scheme Alpha', csv_body)

        # Branch Owner A only sees Branch Alpha / Scheme Alpha
        self.client.force_login(self.branch_owner_a)
        resp_bo = self.client.get(reverse('communications:sms_usage_tracker'))
        self.assertEqual(resp_bo.status_code, 200)
        self.assertContains(resp_bo, 'Branch Alpha')
        self.assertNotContains(resp_bo, 'Branch Beta')

    def test_scheme_edit_renders_payment_method_and_settings_toggles(self):
        expected_ids = [
            'id_allow_eft',
            'id_allow_easypay',
            'id_allow_debit_order',
            'id_allow_payfast',
            'id_bypass_otp',
            'id_allow_direct_retail_pricing',
            'id_billing_paid_by_branch',
        ]
        for user in (self.admin, self.branch_owner_a):
            self.client.force_login(user)
            for url_name in ('schemes:scheme_edit', 'settings:scheme_edit'):
                resp = self.client.get(reverse(url_name, args=[self.scheme_a.pk]))
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, 'Allowed Payment Methods')
                for input_id in expected_ids:
                    self.assertContains(resp, f'id="{input_id}"')

    def test_scheme_edit_post_updates_payment_method_toggles(self):
        self.scheme_a.bypass_otp = True
        self.scheme_a.billing_paid_by_branch = True
        self.scheme_a.save(update_fields=['bypass_otp', 'billing_paid_by_branch'])

        self.client.force_login(self.admin)
        post_data = {
            'branch': self.branch_a.pk,
            'name': self.scheme_a.name,
            'prefix': 'ALP01',
            'registration_no': 'REG-12345',
            'fsp_number': 'FSP-12345',
            'email': 'alpha@test.local',
            'phone': '0821234567',
            'bank': self.bank.pk,
            'branch_code': self.bank.branch_code,
            'account_no': '1050000000',
            'account_type': 'Savings',
            'allow_eft': 'on',
            'allow_debit_order': 'on',
            'bypass_otp': 'on',
            'allow_direct_retail_pricing': 'on',
            'billing_paid_by_branch': 'on',
            'active': 'on',
        }
        resp = self.client.post(reverse('schemes:scheme_edit', args=[self.scheme_a.pk]), post_data)
        self.assertEqual(resp.status_code, 302)

        self.scheme_a.refresh_from_db()
        self.assertTrue(self.scheme_a.allow_eft)
        self.assertFalse(self.scheme_a.allow_easypay)
        self.assertTrue(self.scheme_a.allow_debit_order)
        self.assertFalse(self.scheme_a.allow_payfast)
        self.assertTrue(self.scheme_a.bypass_otp)
        self.assertTrue(self.scheme_a.allow_direct_retail_pricing)
        self.assertTrue(self.scheme_a.billing_paid_by_branch)
        self.assertEqual(self.scheme_a.get_allowed_payment_methods(), ['DEBIT_ORDER', 'EFT'])
