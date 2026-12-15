"""Tests for SchemeSubBranch management, policy capture/edit integration, and sync."""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from branches.models import Bank, Branch
from members.models import Member, Policy
from schemes.models import Plan, Scheme, SchemeSubBranch

User = get_user_model()


class SchemeSubBranchTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='LGGS', bank=self.bank, code='LGGS')
        self.scheme_a = Scheme.objects.create(
            branch=self.branch,
            name='RAPH FUNERALS',
            prefix='RAPH',
            registration_no='REG-A',
            fsp_number='FSP-A',
            email='raph@example.com',
            phone='0821111111',
        )
        self.scheme_b = Scheme.objects.create(
            branch=self.branch,
            name='OTHER SCHEME',
            prefix='OTH',
            registration_no='REG-B',
            fsp_number='FSP-B',
            email='other@example.com',
            phone='0822222222',
        )
        self.plan = Plan.objects.create(
            name='Single Plan R10k',
            scheme=self.scheme_a,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('100.00'),
            main_premium=Decimal('100.00'),
            main_cover=Decimal('10000.00'),
            main_age_from=18,
            main_age_to=64,
        )
        mgr_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        self.mgr = User.objects.create_user(
            username='raph_mgr',
            password='Password@2026!',
            branch=self.branch,
        )
        self.mgr.groups.add(mgr_group)
        self.mgr.assigned_schemes.add(self.scheme_a)

        self.member = Member.objects.create(
            first_name='Mpho',
            last_name='Mabena',
            id_number='9001015009087',
            gender='Male',
            date_of_birth=date(1990, 1, 1),
            phone_number='0823334444',
        )
        self.policy = Policy.objects.create(
            member=self.member,
            scheme=self.scheme_a,
            plan=self.plan,
            policy_number='RAPH001',
            membership_number='RAPH001',
            member_branch='Polokwane',
            status='active',
        )

    def test_create_rename_propagate_toggle_and_sync_sub_branches(self):
        self.client.force_login(self.mgr)
        url = reverse('schemes:sub_branches', args=[self.scheme_a.pk])

        # Unauthorized scheme is blocked
        denied = self.client.get(reverse('schemes:sub_branches', args=[self.scheme_b.pk]))
        self.assertEqual(denied.status_code, 403)

        # GET shows unlisted imported label 'Polokwane'
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Polokwane')
        self.assertContains(resp, 'Sync from Imported Policies')

        # Sync from imported policies creates SchemeSubBranch('Polokwane')
        sync_resp = self.client.post(url, {'action': 'sync_from_policies'}, follow=True)
        self.assertEqual(sync_resp.status_code, 200)
        sb_pol = SchemeSubBranch.objects.get(scheme=self.scheme_a, name='Polokwane')

        # Create a new sub-branch
        self.client.post(url, {'action': 'create', 'name': 'Thohoyandou', 'code': 'THO', 'city': 'Thohoyandou'})
        sb_tho = SchemeSubBranch.objects.get(scheme=self.scheme_a, name='Thohoyandou')
        self.assertEqual(sb_tho.code, 'THO')

        # Rename Polokwane -> Polokwane CBD propagates to existing Policy.member_branch
        self.client.post(url, {
            'action': 'update',
            'sb_id': sb_pol.pk,
            'name': 'Polokwane CBD',
            'code': 'PLK',
            'city': 'Polokwane',
            'phone': '0151112222',
        })
        sb_pol.refresh_from_db()
        self.policy.refresh_from_db()
        self.assertEqual(sb_pol.name, 'Polokwane CBD')
        self.assertEqual(self.policy.member_branch, 'Polokwane CBD')

        # Toggle inactive
        self.client.post(url, {'action': 'toggle', 'sb_id': sb_tho.pk})
        sb_tho.refresh_from_db()
        self.assertFalse(sb_tho.is_active)

    def test_policy_edit_tab_renders_sub_branch_dropdown(self):
        SchemeSubBranch.objects.create(scheme=self.scheme_a, name='Polokwane')
        SchemeSubBranch.objects.create(scheme=self.scheme_a, name='Thohoyandou')

        self.client.force_login(self.mgr)
        detail_url = reverse('members:policy_detail', args=[self.policy.pk])
        resp = self.client.get(f'{detail_url}?tab=policy')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '<option value="Polokwane" selected>Polokwane</option>', html=False)
        self.assertContains(resp, '<option value="Thohoyandou" >Thohoyandou</option>', html=False)

    def test_scheme_owner_name_and_surname_saved_and_displayed(self):
        admin_user = User.objects.create_superuser(
            username='scheme_owner_tester',
            email='admin@example.com',
            password='Password@2026!',
        )
        self.client.force_login(admin_user)

        resp = self.client.post(
            reverse('schemes:scheme_create'),
            {
                'branch': self.branch.pk,
                'name': 'MABENA BURIAL',
                'prefix': 'MAB',
                'registration_no': 'REG-MAB',
                'fsp_number': 'FSP-MAB',
                'owner_first_name': 'TSHUMISANO',
                'owner_last_name': 'RAPHUNGA',
                'email': 'mabena@example.com',
                'phone': '0825550000',
                'account_no': '620001234',
                'account_type': 'Savings',
                'active': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        created = Scheme.objects.get(name='MABENA BURIAL')
        self.assertEqual(created.owner_first_name, 'Tshumisano')
        self.assertEqual(created.owner_last_name, 'Raphunga')
        self.assertEqual(created.owner_full_name, 'Tshumisano Raphunga')

        list_resp = self.client.get(reverse('schemes:scheme_list'))
        self.assertContains(list_resp, 'Tshumisano Raphunga')

        dash_resp = self.client.get(reverse('dashboard:scheme_dashboard', args=[created.pk]))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, 'Tshumisano Raphunga')
