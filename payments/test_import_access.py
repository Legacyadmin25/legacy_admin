"""Tests for /payments/import/ and /payments/imports/ RBAC access & branch scoping."""

import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from branches.models import Bank, Branch
from payments.models import PaymentImport

User = get_user_model()


class PaymentImportAccessTests(TestCase):
    def setUp(self):
        self._media_dir = tempfile.mkdtemp(prefix='test_payment_import_media_')
        self._override = override_settings(MEDIA_ROOT=self._media_dir)
        self._override.enable()

        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.lggs = Branch.objects.create(name='LGGS', bank=self.bank, code='LGGS')
        self.tfsg = Branch.objects.create(name='TFSG', bank=self.bank, code='TFSG')

        bo_group, _ = Group.objects.get_or_create(name='Branch Owner')
        agent_group, _ = Group.objects.get_or_create(name='Agent')

        self.lggs_owner = User.objects.create_user(
            username='lggs_owner',
            password='Password@2026!',
            branch=self.lggs,
            is_staff=False,
            is_superuser=False,
        )
        self.lggs_owner.groups.add(bo_group)

        self.tfsg_owner = User.objects.create_user(
            username='tfsg_owner',
            password='Password@2026!',
            branch=self.tfsg,
            is_staff=False,
            is_superuser=False,
        )
        self.tfsg_owner.groups.add(bo_group)

        self.agent_user = User.objects.create_user(
            username='tfsg_agent',
            password='Password@2026!',
            branch=self.tfsg,
            is_staff=False,
            is_superuser=False,
        )
        self.agent_user.groups.add(agent_group)

        self.lggs_import = PaymentImport.objects.create(
            import_type='EASYPAY',
            file=SimpleUploadedFile('lggs_ep.csv', b'ref,amount\n9001,100\n'),
            notes='LGGS-ONLY-BATCH',
            imported_by=self.lggs_owner,
        )
        self.tfsg_import = PaymentImport.objects.create(
            import_type='EASYPAY',
            file=SimpleUploadedFile('tfsg_ep.csv', b'ref,amount\n9002,200\n'),
            notes='TFSG-ONLY-BATCH',
            imported_by=self.tfsg_owner,
        )

    def tearDown(self):
        self._override.disable()
        shutil.rmtree(self._media_dir, ignore_errors=True)
        super().tearDown()

    def test_tfsg_branch_owner_can_load_payment_import_and_logs_without_redirect_loop(self):
        self.client.force_login(self.tfsg_owner)

        resp_import = self.client.get(reverse('payments:import_payments'))
        self.assertEqual(resp_import.status_code, 200)
        recent = list(resp_import.context['recent_imports'])
        self.assertEqual([p.pk for p in recent], [self.tfsg_import.pk])
        self.assertContains(resp_import, reverse('payments:import_detail', args=[self.tfsg_import.pk]))
        self.assertNotContains(resp_import, reverse('payments:import_detail', args=[self.lggs_import.pk]))

        resp_logs = self.client.get(reverse('payments:import_log_list'))
        self.assertEqual(resp_logs.status_code, 200)
        self.assertContains(resp_logs, 'tfsg_owner')
        self.assertNotContains(resp_logs, 'lggs_owner')

    def test_unauthorized_role_gets_403_not_login_redirect_loop(self):
        self.client.force_login(self.agent_user)

        resp_import = self.client.get(reverse('payments:import_payments'))
        self.assertEqual(resp_import.status_code, 403)

        resp_logs = self.client.get(reverse('payments:import_log_list'))
        self.assertEqual(resp_logs.status_code, 403)
