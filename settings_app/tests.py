from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from branches.models import Bank, Branch
from members.models import Member, Policy
from payments.models import Payment
from schemes.models import Plan, Scheme
from settings_app.models import Agent
from settings_app.views.agent_dashboard import AgentDashboardView


class AgentDashboardViewTests(TestCase):
	def setUp(self):
		self.factory = RequestFactory()
		self.user = get_user_model().objects.create_user(
			username='agentuser',
			password='pass1234',
			is_staff=True,
		)
		self.bank = Bank.objects.create(name='Bank', branch_code='123456')
		self.branch = Branch.objects.create(name='Main Branch', bank=self.bank, code='MB01')
		self.scheme = Scheme.objects.create(
			branch=self.branch,
			name='Test Scheme',
			prefix='TS',
			registration_no='REG1',
			fsp_number='FSP1',
			email='scheme@example.com',
			phone='0123456789',
			debit_order_no='DEB1',
			account_no='12345',
		)
		self.plan = Plan.objects.create(
			name='Gold Plan',
			scheme=self.scheme,
			premium='150.00',
			policy_type='cash',
			main_cover='10000.00',
			main_uw_cover='9000.00',
			main_uw_premium='80.00',
			admin_fee='20.00',
			scheme_fee='10.00',
			office_fee='5.00',
			manager_fee='3.00',
			agent_commission='12.00',
		)
		self.agent = Agent.objects.create(
			user=self.user,
			full_name='Agent Smith',
			surname='Smith',
			contact_number='0821111111',
			email='agent@example.com',
			address1='1 Main',
			address2='Town',
			address3='Province',
			code='AG01',
			scheme=self.scheme,
			commission_rand_value='15.00',
		)
		self.member = Member.objects.create(
			first_name='Jane',
			last_name='Doe',
			gender='Female',
			date_of_birth=date(1990, 1, 1),
			phone_number='0820000000',
		)
		self.policy = Policy.objects.create(
			member=self.member,
			scheme=self.scheme,
			plan=self.plan,
			start_date=date.today().replace(day=1),
			cover_date=date.today().replace(day=28),
			inception_date=date.today().replace(day=1),
			payment_method='EASYPAY',
			underwritten_by=self.agent,
			cover_amount='10000.00',
			premium_amount='150.00',
		)

	def test_agent_dashboard_uses_payment_allocations(self):
		payment = Payment.objects.create(
			member=self.member,
			policy=self.policy,
			amount='150.00',
			date=date.today(),
			payment_method='EASYPAY',
			status='COMPLETED',
			created_by=self.user,
		)
		payment.create_default_allocation(date.today().replace(day=1), created_by=self.user)

		request = self.factory.get('/settings/agent-dashboard/')
		request.user = self.user
		view = AgentDashboardView()
		view.setup(request)
		context = view.get_context_data()

		self.assertEqual(context['agent'].active_policies, 1)
		self.assertEqual(context['agent'].referral_count, 1)
		self.assertEqual(Decimal(str(context['agent'].commission_earned)), Decimal('15.00'))
		self.assertTrue(context['diy_share_url'].endswith(f'/members/s/{self.agent.pk}/'))


class UserSetupViewTests(TestCase):
	def setUp(self):
		from django.contrib.auth.models import Group
		self.bank = Bank.objects.create(name='FNB', branch_code='250655')
		self.branch = Branch.objects.create(name='LGGS', bank=self.bank, code='LGGS')
		self.scheme = Scheme.objects.create(
			branch=self.branch,
			name='Raph Funerals',
			prefix='RAPH',
			registration_no='REG-RAPH',
			fsp_number='FSP-RAPH',
			email='raph@example.com',
			phone='0123456789',
			debit_order_no='DEB-RAPH',
			account_no='620001234',
		)
		self.scheme_mgr_group, _ = Group.objects.get_or_create(name='Scheme Manager')
		self.superuser = get_user_model().objects.create_superuser(
			username='admin_u',
			email='admin@example.com',
			password='Admin@2026!',
		)

	def test_user_create_shows_validation_errors_and_creates_scheme_user(self):
		from django.urls import reverse

		self.client.force_login(self.superuser)
		create_url = reverse('settings:user_create')

		# 1. Weak password fails visibly instead of failing silently
		bad_resp = self.client.post(
			create_url,
			{
				'first_name': 'Raph',
				'last_name': 'Manager',
				'email': 'mgr@raph.co.za',
				'cell_no': '0821110001',
				'username': 'raphmgr',
				'password': 'Raph1234',
				'confirm_password': 'Raph1234',
				'branch': str(self.branch.pk),
				'assigned_scheme': str(self.scheme.pk),
				'is_active': 'on',
				'security_groups': [str(self.scheme_mgr_group.pk)],
			},
		)
		self.assertEqual(bad_resp.status_code, 200)
		self.assertFalse(get_user_model().objects.filter(username='raphmgr').exists())
		self.assertContains(bad_resp, 'Could not save user')
		self.assertContains(bad_resp, 'Password must be at least 8 characters long')

		# 2. Strong password creates scheme user and assigns branch, scheme, email & group
		ok_resp = self.client.post(
			create_url,
			{
				'first_name': 'Raph',
				'last_name': 'Manager',
				'email': 'mgr@raph.co.za',
				'cell_no': '0821110001',
				'username': 'raphmgr',
				'password': 'Raph@2026!',
				'confirm_password': 'Raph@2026!',
				'branch': str(self.branch.pk),
				'assigned_scheme': str(self.scheme.pk),
				'is_active': 'on',
				'security_groups': [str(self.scheme_mgr_group.pk)],
			},
		)
		self.assertEqual(ok_resp.status_code, 302)
		created = get_user_model().objects.get(username='raphmgr')
		self.assertEqual(created.email, 'mgr@raph.co.za')
		self.assertEqual(created.branch_id, self.branch.pk)
		self.assertEqual(list(created.assigned_schemes.values_list('pk', flat=True)), [self.scheme.pk])
		self.assertTrue(created.groups.filter(name='Scheme Manager').exists())

	def test_agent_postal_code_separated_from_agent_code_and_join_fallback(self):
		from django.urls import reverse
		from members.views_short_links import _resolve_agent_for_join

		# 1. Creating an Agent with postal_code and blank code auto-generates Scheme prefix code
		agent = Agent.objects.create(
			full_name='Thabo',
			surname='Mokoena',
			contact_number='0825551234',
			email='thabo@raph.co.za',
			address1='10 Main St',
			address2='Centurion',
			address3='Gauteng',
			postal_code='0157',
			scheme=self.scheme,
		)
		self.assertEqual(agent.postal_code, '0157')
		self.assertTrue(agent.code.startswith('RAPH-'))
		self.assertNotEqual(agent.code, '0157')
		self.assertNotEqual(agent.code, '250655')
		# Legacy /join/<old_postal_code>/ still resolves if unique
		self.assertEqual(_resolve_agent_for_join('0157').pk, agent.pk)
		self.assertEqual(_resolve_agent_for_join(agent.code).pk, agent.pk)

		# 2. Creating a User with Agent Profile stores postal code separately and auto-generates Agent Code
		self.client.force_login(self.superuser)
		resp = self.client.post(
			reverse('settings:user_create'),
			{
				'first_name': 'Nomsa',
				'last_name': 'Nkosi',
				'email': 'nomsa@raph.co.za',
				'cell_no': '0821110002',
				'username': 'nomsa_ag',
				'password': 'Raph@2026!',
				'confirm_password': 'Raph@2026!',
				'code': '4001',
				'branch': str(self.branch.pk),
				'assigned_scheme': str(self.scheme.pk),
				'is_active': 'on',
				'is_agent_profile': 'on',
				'agent_scheme': str(self.scheme.pk),
				'agent_code': '',
			},
		)
		self.assertEqual(resp.status_code, 302)
		created_user = get_user_model().objects.get(username='nomsa_ag')
		linked_agent = created_user.agent
		self.assertEqual(linked_agent.postal_code, '4001')
		self.assertTrue(linked_agent.code.startswith('RAPH-'))
		self.assertNotEqual(linked_agent.code, '4001')

		# 3. Creating a user with generate_enrollment_link returns to a fresh blank New User form
		link_resp = self.client.post(
			reverse('settings:user_create'),
			{
				'first_name': 'Siyabonga',
				'last_name': 'Zulu',
				'email': 'siya@raph.co.za',
				'cell_no': '+27821110003',
				'username': 'siya_zulu',
				'password': 'Raph@2026!',
				'confirm_password': 'Raph@2026!',
				'branch': str(self.branch.pk),
				'assigned_scheme': str(self.scheme.pk),
				'is_active': 'on',
				'generate_enrollment_link': 'on',
				'enrollment_scheme': str(self.scheme.pk),
			},
			follow=True,
		)
		self.assertEqual(link_resp.status_code, 200)
		redirect_url = link_resp.redirect_chain[-1][0]
		self.assertIn(reverse('settings:user_setup'), redirect_url)
		self.assertIn('generated_link=', redirect_url)
		self.assertNotIn('/edit/', redirect_url)
		self.assertContains(link_resp, 'New User')
		self.assertContains(link_resp, 'Client Signup Link')
		self.assertEqual(link_resp.context['form'].initial, {})

		# Client Signup Link card renders above the New User heading and appears in Existing Users table
		html = link_resp.content.decode('utf-8')
		self.assertLess(html.index('Client Signup Link'), html.index('New User'))
		siya = get_user_model().objects.get(username='siya_zulu')
		self.assertIsNotNone(siya.userprofile.latest_enrollment_link)
		expected_share_url = siya.userprofile.latest_enrollment_link.get_share_url(link_resp.wsgi_request)
		self.assertIn(f'data-copy-url="{expected_share_url}"', html)
		self.assertEqual(siya.phone, '0821110003')

	def test_user_setup_requires_unique_email_and_valid_cell_no(self):
		from django.urls import reverse

		self.client.force_login(self.superuser)
		create_url = reverse('settings:user_create')

		# 1. Missing email and cell_no rejected
		missing = self.client.post(
			create_url,
			{
				'first_name': 'NoContact',
				'last_name': 'User',
				'username': 'nocontact',
				'password': 'Raph@2026!',
				'confirm_password': 'Raph@2026!',
				'branch': str(self.branch.pk),
				'is_active': 'on',
			},
		)
		self.assertEqual(missing.status_code, 200)
		self.assertFalse(get_user_model().objects.filter(username='nocontact').exists())
		self.assertContains(missing, 'This field is required')

		# 2. Invalid cell number rejected
		bad_cell = self.client.post(
			create_url,
			{
				'first_name': 'BadCell',
				'last_name': 'User',
				'email': 'badcell@raph.co.za',
				'cell_no': '12345',
				'username': 'badcell',
				'password': 'Raph@2026!',
				'confirm_password': 'Raph@2026!',
				'branch': str(self.branch.pk),
				'is_active': 'on',
			},
		)
		self.assertEqual(bad_cell.status_code, 200)
		self.assertContains(bad_cell, 'Enter a valid 10-digit South African cell number')

		# 3. Create valid user with 082 number, then block duplicate email and +27 duplicate phone
		ok = self.client.post(
			create_url,
			{
				'first_name': 'Kagiso',
				'last_name': 'Motaung',
				'email': 'kagiso@raph.co.za',
				'cell_no': '0829998888',
				'username': 'kagiso_m',
				'password': 'Raph@2026!',
				'confirm_password': 'Raph@2026!',
				'branch': str(self.branch.pk),
				'is_active': 'on',
			},
		)
		self.assertEqual(ok.status_code, 302)
		kagiso = get_user_model().objects.get(username='kagiso_m')

		dup_resp = self.client.post(
			create_url,
			{
				'first_name': 'Copy',
				'last_name': 'Cat',
				'email': 'KAGISO@raph.co.za',
				'cell_no': '+27829998888',
				'username': 'copycat',
				'password': 'Raph@2026!',
				'confirm_password': 'Raph@2026!',
				'branch': str(self.branch.pk),
				'is_active': 'on',
			},
		)
		self.assertEqual(dup_resp.status_code, 200)
		self.assertContains(dup_resp, 'A user with this email address already exists.')
		self.assertContains(dup_resp, 'A user with this cell number already exists.')

		# 4. Editing existing user keeping own email & cell succeeds
		edit_resp = self.client.post(
			reverse('settings:user_edit', args=[kagiso.pk]),
			{
				'first_name': 'Kagiso',
				'last_name': 'Motaung-Updated',
				'email': 'kagiso@raph.co.za',
				'cell_no': '0829998888',
				'username': 'kagiso_m',
				'branch': str(self.branch.pk),
				'is_active': 'on',
			},
		)
		self.assertEqual(edit_resp.status_code, 302)
		kagiso.refresh_from_db()
		self.assertEqual(kagiso.last_name, 'Motaung-Updated')

	def test_branch_owner_can_use_user_setup_for_own_branch_scheme_managers_only(self):
		from django.contrib.auth.models import Group
		from django.urls import reverse
		from branches.models import Branch
		from schemes.models import Scheme

		tfsg_branch = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)
		tfsg_scheme = Scheme.objects.create(
			name='TFSG Funeral',
			prefix='TFSG',
			registration_no='REG-TFSG',
			fsp_number='FSP-TFSG',
			email='tfsg@example.com',
			phone='0111112222',
			debit_order_no='DO-TFSG',
			account_no='222333',
			branch=tfsg_branch,
		)
		bo_group, _ = Group.objects.get_or_create(name='Branch Owner')
		sm_group, _ = Group.objects.get_or_create(name='Scheme Manager')
		admin_group, _ = Group.objects.get_or_create(name='Administrator')

		tfsg_owner = get_user_model().objects.create_user(
			username='tfsg_owner',
			password='Password@2026!',
			email='tfsgowner@example.com',
			phone='0820001111',
			branch=tfsg_branch,
		)
		tfsg_owner.groups.add(bo_group)

		lggs_user = get_user_model().objects.create_user(
			username='lggs_only_user',
			password='Password@2026!',
			email='lggsuser@example.com',
			phone='0820002222',
			branch=self.branch,
		)
		lggs_user.groups.add(sm_group)

		self.client.force_login(tfsg_owner)

		# 1. Sidebar and User Setup page load for Branch Owner with only own branch, own schemes, and assignable roles
		setup_resp = self.client.get(reverse('settings:user_setup'))
		self.assertEqual(setup_resp.status_code, 200)
		self.assertTrue(setup_resp.context['can_manage_users'])
		self.assertContains(setup_resp, reverse('settings:user_setup'))
		form = setup_resp.context['form']
		self.assertEqual(list(form.fields['branch'].queryset), [tfsg_branch])
		self.assertEqual(list(form.fields['assigned_scheme'].queryset), [tfsg_scheme])
		allowed_roles = set(form.fields['security_groups'].queryset.values_list('name', flat=True))
		self.assertEqual(allowed_roles, {'Scheme Manager', 'Internal Admin', 'Agent'})
		self.assertNotContains(setup_resp, 'lggs_only_user')
		self.assertNotContains(setup_resp, self.superuser.username)

		# 2. Create a Scheme Manager assigned to a TFSG scheme
		create_resp = self.client.post(
			reverse('settings:user_create'),
			{
				'first_name': 'Naledi',
				'last_name': 'Khumalo',
				'email': 'naledi@tfsg.co.za',
				'cell_no': '0825551234',
				'username': 'naledi_sm',
				'password': 'Password@2026!',
				'confirm_password': 'Password@2026!',
				'branch': str(tfsg_branch.pk),
				'assigned_scheme': str(tfsg_scheme.pk),
				'security_groups': [str(sm_group.pk)],
				'is_active': 'on',
			},
		)
		self.assertEqual(create_resp.status_code, 302)
		naledi = get_user_model().objects.get(username='naledi_sm')
		self.assertEqual(naledi.branch_id, tfsg_branch.pk)
		self.assertEqual(list(naledi.assigned_schemes.all()), [tfsg_scheme])
		self.assertEqual(list(naledi.groups.values_list('name', flat=True)), ['Scheme Manager'])

		# 3. Escalation to Administrator or assigning LGGS scheme is rejected
		bad_resp = self.client.post(
			reverse('settings:user_create'),
			{
				'first_name': 'Hack',
				'last_name': 'Admin',
				'email': 'hack@tfsg.co.za',
				'cell_no': '0825559999',
				'username': 'hack_admin',
				'password': 'Password@2026!',
				'confirm_password': 'Password@2026!',
				'branch': str(self.branch.pk),
				'assigned_scheme': str(self.scheme.pk),
				'security_groups': [str(admin_group.pk)],
				'is_active': 'on',
			},
		)
		self.assertEqual(bad_resp.status_code, 200)
		self.assertFalse(get_user_model().objects.filter(username='hack_admin').exists())

		# 4. Cannot edit or delete other branch users or superusers
		self.assertEqual(self.client.get(reverse('settings:user_edit', args=[lggs_user.pk])).status_code, 404)
		self.assertEqual(self.client.get(reverse('settings:user_delete', args=[self.superuser.pk])).status_code, 404)

		# 5. Scheme Manager cannot access User Setup (403 Forbidden)
		self.client.force_login(naledi)
		self.assertEqual(self.client.get(reverse('settings:user_setup')).status_code, 403)

	def test_existing_users_shows_newest_first_past_old_10_limit(self):
		from datetime import timedelta
		from django.urls import reverse
		from django.utils import timezone

		UserModel = get_user_model()
		base_time = timezone.now() - timedelta(days=5)
		for idx in range(15):
			u = UserModel.objects.create_user(
				username=f'a_user_{idx:02d}',
				email=f'a_user_{idx:02d}@example.com',
				password='Password@2026!',
				branch=self.branch,
			)
			UserModel.objects.filter(pk=u.pk).update(date_joined=base_time + timedelta(minutes=idx))

		self.client.force_login(self.superuser)
		create_resp = self.client.post(
			reverse('settings:user_create'),
			{
				'first_name': 'Zanele',
				'last_name': 'Newest',
				'email': 'zanele.newest@example.com',
				'cell_no': '0829990001',
				'username': 'z_brand_new_user',
				'password': 'Password@2026!',
				'confirm_password': 'Password@2026!',
				'branch': str(self.branch.pk),
				'assigned_scheme': str(self.scheme.pk),
				'security_groups': [str(self.scheme_mgr_group.pk)],
				'is_active': 'on',
			},
			follow=True,
		)
		self.assertEqual(create_resp.status_code, 200)
		self.assertContains(create_resp, 'z_brand_new_user')
		self.assertContains(create_resp, 'a_user_00')
		first_displayed = create_resp.context['users'][0]
		self.assertEqual(first_displayed.username, 'z_brand_new_user')

	def test_existing_users_pagination_over_50_and_search(self):
		from django.urls import reverse

		UserModel = get_user_model()
		for idx in range(55):
			UserModel.objects.create_user(
				username=f'bulk_user_{idx:02d}',
				email=f'bulk_{idx:02d}@example.com',
				first_name='Member',
				last_name=f'Num{idx:02d}',
				password='Password@2026!',
				branch=self.branch,
			)

		self.client.force_login(self.superuser)
		page1_resp = self.client.get(reverse('settings:user_setup'))
		self.assertEqual(page1_resp.status_code, 200)
		self.assertTrue(page1_resp.context['is_paginated'])
		self.assertEqual(len(page1_resp.context['users']), 50)
		self.assertContains(page1_resp, '?page=2')

		page2_resp = self.client.get(reverse('settings:user_setup'), {'page': 2})
		self.assertEqual(page2_resp.status_code, 200)
		self.assertEqual(len(page2_resp.context['users']), 6)  # 55 + self.superuser

		search_resp = self.client.get(reverse('settings:user_setup'), {'q': 'bulk_user_07'})
		self.assertEqual(search_resp.status_code, 200)
		self.assertContains(search_resp, 'bulk_user_07')
		self.assertNotContains(search_resp, 'bulk_user_08')

	def test_existing_users_search_respects_branch_owner_scope(self):
		from django.contrib.auth.models import Group
		from django.urls import reverse
		from branches.models import Branch

		bo_group, _ = Group.objects.get_or_create(name='Branch Owner')
		other_branch = Branch.objects.create(name='TFSG', bank=self.bank, code='TFSG')

		UserModel = get_user_model()
		branch_owner = UserModel.objects.create_user(
			username='lggs_owner',
			email='owner@lggs.co.za',
			password='Password@2026!',
			branch=self.branch,
		)
		branch_owner.groups.add(bo_group)

		own_staff = UserModel.objects.create_user(
			username='shared_token_lggs',
			email='lggs_staff@example.com',
			password='Password@2026!',
			branch=self.branch,
		)
		own_staff.groups.add(self.scheme_mgr_group)

		other_staff = UserModel.objects.create_user(
			username='shared_token_tfsg',
			email='tfsg_staff@example.com',
			password='Password@2026!',
			branch=other_branch,
		)
		other_staff.groups.add(self.scheme_mgr_group)

		self.client.force_login(branch_owner)
		resp = self.client.get(reverse('settings:user_setup'), {'q': 'shared_token'})
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'shared_token_lggs')
		self.assertNotContains(resp, 'shared_token_tfsg')

	def test_general_settings_renders_hub_not_python_source(self):
		from django.urls import reverse

		self.client.force_login(self.superuser)
		resp = self.client.get(reverse('settings:general_settings'))
		self.assertEqual(resp.status_code, 200)
		self.assertContains(resp, 'General Settings')
		self.assertContains(resp, 'Plan Creator')
		self.assertNotContains(resp, 'def general_settings')
		self.assertNotContains(resp, 'from django.shortcuts import render')

