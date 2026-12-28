"""Tests for self-service Scheme Profile & Branding workspace."""

import io
import shutil
import tempfile

from PIL import Image
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from branches.models import Bank, Branch
from schemes.models import Scheme

User = get_user_model()


def _make_test_png(name='logo.png', size=(40, 40), color=(25, 130, 80)):
    buf = io.BytesIO()
    img = Image.new('RGB', size, color=color)
    img.save(buf, format='PNG')
    buf.seek(0)
    return SimpleUploadedFile(name, buf.read(), content_type='image/png')


class SchemeProfileTests(TestCase):
    def setUp(self):
        self._media_dir = tempfile.mkdtemp(prefix='test_scheme_media_')
        self._override = override_settings(MEDIA_ROOT=self._media_dir)
        self._override.enable()

        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.absa = Bank.objects.create(name='ABSA', branch_code='632005')
        self.branch = Branch.objects.create(name='LGGS', bank=self.bank, code='LGGS')
        self.scheme_a = Scheme.objects.create(
            branch=self.branch,
            name='RAPH FUNERALS',
            prefix='RAPH',
            registration_no='REG-A',
            fsp_number='FSP-A',
            email='raph@example.com',
            phone='0821111111',
            debit_order_no='DO-A',
            bank=self.bank,
            branch_code='250655',
            account_no='123456',
            easypay_biller_code='5047',
            active=True,
        )
        self.scheme_b = Scheme.objects.create(
            branch=self.branch,
            name='OTHER SCHEME',
            prefix='OTH',
            registration_no='REG-B',
            fsp_number='FSP-B',
            email='other@example.com',
            phone='0822222222',
            debit_order_no='DO-B',
            account_no='654321',
            active=True,
        )

        mgr_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        self.mgr = User.objects.create_user(
            username='raph_mgr',
            password='Password@2026!',
            branch=self.branch,
        )
        self.mgr.groups.add(mgr_group)
        self.mgr.assigned_schemes.add(self.scheme_a)

        agent_group, _ = Group.objects.get_or_create(name='Agent')
        self.agent_user = User.objects.create_user(
            username='raph_agent',
            password='Password@2026!',
            branch=self.branch,
        )
        self.agent_user.groups.add(agent_group)
        self.agent_user.assigned_schemes.add(self.scheme_a)

        auditor_group, _ = Group.objects.get_or_create(name='Compliance Auditor')
        self.auditor = User.objects.create_user(
            username='auditor_user',
            password='Password@2026!',
            branch=self.branch,
        )
        self.auditor.groups.add(auditor_group)

    def tearDown(self):
        self._override.disable()
        shutil.rmtree(self._media_dir, ignore_errors=True)
        super().tearDown()

    def test_scheme_manager_can_update_profile_upload_and_remove_logo_and_render_on_dashboard(self):
        self.client.force_login(self.mgr)
        url = reverse('schemes:scheme_profile', args=[self.scheme_a.pk])

        get_resp = self.client.get(url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'RAPH FUNERALS')

        logo_file = _make_test_png('raph_logo.png')
        post_resp = self.client.post(url, {
            'owner_first_name': 'thabo',
            'owner_last_name': 'mokoena',
            'phone': '0829998888',
            'email': 'contact@raph.co.za',
            'extra_email': 'accounts@raph.co.za',
            'address': '45 Mandela Ave',
            'city': 'Polokwane',
            'village': 'Bendor',
            'province': 'LP',
            'postal_code': '0699',
            'country': 'South Africa',
            'bank': self.absa.pk,
            'account_no': '9876543210',
            'account_type': 'Current',
            'terms': 'Standard waiting period is 6 months.',
            'logo': logo_file,
        })
        self.assertEqual(post_resp.status_code, 302)

        self.scheme_a.refresh_from_db()
        self.assertEqual(self.scheme_a.owner_first_name, 'Thabo')
        self.assertEqual(self.scheme_a.owner_last_name, 'Mokoena')
        self.assertEqual(self.scheme_a.phone, '0829998888')
        self.assertEqual(self.scheme_a.email, 'contact@raph.co.za')
        self.assertEqual(self.scheme_a.extra_email, 'accounts@raph.co.za')
        self.assertEqual(self.scheme_a.address, '45 Mandela Ave')
        self.assertEqual(self.scheme_a.city, 'Polokwane')
        self.assertEqual(self.scheme_a.village, 'Bendor')
        self.assertEqual(self.scheme_a.province, 'LP')
        self.assertEqual(self.scheme_a.postal_code, '0699')
        self.assertEqual(self.scheme_a.bank, self.absa)
        self.assertEqual(self.scheme_a.branch_code, '632005')
        self.assertEqual(self.scheme_a.account_no, '9876543210')
        self.assertEqual(self.scheme_a.account_type, 'Current')
        self.assertEqual(self.scheme_a.terms, 'Standard waiting period is 6 months.')
        self.assertTrue(bool(self.scheme_a.logo.name))

        # Scheme dashboard shows uploaded logo and profile quick link
        dash_resp = self.client.get(reverse('dashboard:scheme_dashboard', args=[self.scheme_a.pk]))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, self.scheme_a.logo.url)
        self.assertContains(dash_resp, url)

        # Remove logo via checkbox
        rem_resp = self.client.post(url, {
            'owner_first_name': 'Thabo',
            'owner_last_name': 'Mokoena',
            'phone': '0829998888',
            'email': 'contact@raph.co.za',
            'remove_logo': '1',
        })
        self.assertEqual(rem_resp.status_code, 302)
        self.scheme_a.refresh_from_db()
        self.assertFalse(bool(self.scheme_a.logo))

    def test_locked_admin_fields_cannot_be_tampered_via_profile_post(self):
        self.scheme_a.allow_direct_retail_pricing = False
        self.scheme_a.save(update_fields=['allow_direct_retail_pricing'])
        self.client.force_login(self.mgr)
        url = reverse('schemes:scheme_profile', args=[self.scheme_a.pk])
        resp = self.client.post(url, {
            'phone': '0827776666',
            'email': 'updated@raph.co.za',
            # Attempted tampering on locked fields:
            'name': 'HACKED SCHEME NAME',
            'fsp_number': '999999',
            'registration_no': 'HACKED-REG',
            'easypay_biller_code': '9999',
            'allow_direct_retail_pricing': 'on',
            'active': '',
        })
        self.assertEqual(resp.status_code, 302)
        self.scheme_a.refresh_from_db()
        self.assertEqual(self.scheme_a.phone, '0827776666')
        self.assertEqual(self.scheme_a.name, 'RAPH FUNERALS')
        self.assertEqual(self.scheme_a.fsp_number, 'FSP-A')
        self.assertEqual(self.scheme_a.registration_no, 'REG-A')
        self.assertEqual(self.scheme_a.easypay_biller_code, '5047')
        self.assertFalse(self.scheme_a.allow_direct_retail_pricing)
        self.assertTrue(self.scheme_a.active)

    def test_cross_scheme_isolation_and_role_restrictions(self):
        # Cross-scheme access is 403 Forbidden
        self.client.force_login(self.mgr)
        other_url = reverse('schemes:scheme_profile', args=[self.scheme_b.pk])
        self.assertEqual(self.client.get(other_url).status_code, 403)
        self.assertEqual(self.client.post(other_url, {'phone': '0820000000', 'email': 'x@x.com'}).status_code, 403)

        # my_scheme_profile redirects directly to Scheme A
        my_resp = self.client.get(reverse('schemes:my_scheme_profile'))
        self.assertEqual(my_resp.status_code, 302)
        self.assertTrue(my_resp['Location'].endswith(reverse('schemes:scheme_profile', args=[self.scheme_a.pk])))

        # Agent cannot edit scheme profile
        self.client.force_login(self.agent_user)
        own_url = reverse('schemes:scheme_profile', args=[self.scheme_a.pk])
        self.assertEqual(self.client.post(own_url, {'phone': '0820000000', 'email': 'a@b.com'}).status_code, 403)

        # Compliance Auditor can view read-only but cannot POST edits
        self.client.force_login(self.auditor)
        self.assertEqual(self.client.get(own_url).status_code, 200)
        self.assertEqual(self.client.post(own_url, {'phone': '0820000000', 'email': 'a@b.com'}).status_code, 403)
