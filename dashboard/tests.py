import io
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from branches.models import Bank, Branch
from dashboard.services import build_financial_snapshot
from members.models import Member, Policy
from payments.models import Payment, PaymentAllocation
from schemes.models import Plan, Scheme


class DashboardRoleAndFinancialWaterfallTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.cover_month = date(2026, 6, 1)

        # Groups (get_or_create since migrations seed default role groups)
        self.g_branch_owner, _ = Group.objects.get_or_create(name='Branch Owner')
        self.g_scheme_manager, _ = Group.objects.get_or_create(name='Scheme Manager')
        self.g_agent, _ = Group.objects.get_or_create(name='Agent')
        self.g_finance, _ = Group.objects.get_or_create(name='Finance Officer')

        # Branches & Schemes
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch_a = Branch.objects.create(name='KZN Branch', bank=self.bank, code='KZN01')
        self.branch_b = Branch.objects.create(name='Gauteng Branch', bank=self.bank, code='GP01')

        self.scheme_a1 = Scheme.objects.create(
            branch=self.branch_a,
            name='Shepstone Funeral Scheme',
            prefix='SFS',
            registration_no='REG-A1',
            fsp_number='FSP-A1',
            email='sfs@example.com',
            phone='0390001111',
            debit_order_no='DO-A1',
            account_no='620001111',
        )
        self.scheme_b1 = Scheme.objects.create(
            branch=self.branch_b,
            name='Pretoria Care Scheme',
            prefix='PCS',
            registration_no='REG-B1',
            fsp_number='FSP-B1',
            email='pcs@example.com',
            phone='0120002222',
            debit_order_no='DO-B1',
            account_no='620002222',
        )

        # Plans with explicit underwriting, wholesale/retail, and fee structure
        # Retail = 200.00, main_uw_premium = 80.00, agent_commission = 20.00,
        # admin_fee = 25.00, scheme_fee = 15.00, office_fee = 10.00, manager_fee = 5.00
        self.plan_a1 = Plan.objects.create(
            name='KZN Gold R30k',
            template_code='KZNG30K',
            scheme=self.scheme_a1,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('200.00'),
            main_premium=Decimal('200.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('80.00'),
            admin_fee=Decimal('25.00'),
            scheme_fee=Decimal('15.00'),
            office_fee=Decimal('10.00'),
            manager_fee=Decimal('5.00'),
            agent_commission=Decimal('20.00'),
            waiting_period=6,
            lapse_period=2,
        )
        self.plan_b1 = Plan.objects.create(
            name='GP Silver R20k',
            template_code='GPS20K',
            scheme=self.scheme_b1,
            underwriter='Hollard',
            policy_type='cash',
            premium=Decimal('150.00'),
            main_premium=Decimal('150.00'),
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('60.00'),
            admin_fee=Decimal('20.00'),
            scheme_fee=Decimal('10.00'),
            office_fee=Decimal('10.00'),
            manager_fee=Decimal('0.00'),
            agent_commission=Decimal('15.00'),
            waiting_period=6,
            lapse_period=2,
        )

        # Members & Policies (2 active in Branch A / Scheme A1, 1 active in Branch B / Scheme B1)
        m1 = Member.objects.create(
            first_name='Sipho', last_name='Dlamini', id_number='9001015009087',
            gender='Male', date_of_birth=date(1990, 1, 1), phone_number='0821111111',
        )
        m2 = Member.objects.create(
            first_name='Nomsa', last_name='Zulu', id_number='9202020009081',
            gender='Female', date_of_birth=date(1992, 2, 2), phone_number='0822222222',
        )
        m3 = Member.objects.create(
            first_name='Johan', last_name='Botha', id_number='8503035009084',
            gender='Male', date_of_birth=date(1985, 3, 3), phone_number='0823333333',
        )

        self.pol_a1 = Policy.objects.create(
            member=m1, scheme=self.scheme_a1, plan=self.plan_a1,
            policy_number='SFS001', membership_number='SFS001',
            status='active', start_date=date(2026, 1, 1), cover_date=date(2026, 12, 31),
            payment_method='BANK_TRANSFER', cover_amount=Decimal('30000.00'), premium_amount=Decimal('200.00'),
        )
        self.pol_a2 = Policy.objects.create(
            member=m2, scheme=self.scheme_a1, plan=self.plan_a1,
            policy_number='SFS002', membership_number='SFS002',
            status='active', start_date=date(2026, 1, 1), cover_date=date(2026, 12, 31),
            payment_method='BANK_TRANSFER', cover_amount=Decimal('30000.00'), premium_amount=Decimal('200.00'),
        )
        self.pol_b1 = Policy.objects.create(
            member=m3, scheme=self.scheme_b1, plan=self.plan_b1,
            policy_number='PCS001', membership_number='PCS001',
            status='active', start_date=date(2026, 1, 1), cover_date=date(2026, 12, 31),
            payment_method='BANK_TRANSFER', cover_amount=Decimal('20000.00'), premium_amount=Decimal('150.00'),
        )

        # Payment & Allocation for pol_a1 only (1 of 2 paid in Scheme A1 -> 50% collection)
        self.payment_a1 = Payment.objects.create(
            policy=self.pol_a1,
            member=m1,
            amount=Decimal('200.00'),
            date=date(2026, 6, 5),
            payment_method='EFT',
            status='COMPLETED',
        )
        self.alloc_a1 = PaymentAllocation.objects.create(
            payment=self.payment_a1,
            policy=self.pol_a1,
            member=m1,
            scheme=self.scheme_a1,
            branch=self.branch_a,
            plan=self.plan_a1,
            coverage_month=self.cover_month,
            allocated_amount=Decimal('200.00'),
            retail_premium=Decimal('200.00'),
            underwriter_premium=Decimal('80.00'),
            underwriter_name='Clientele',
            agent_commission=Decimal('20.00'),
            admin_fee=Decimal('25.00'),
            scheme_fee=Decimal('15.00'),
            branch_fee=Decimal('10.00'),
            manager_fee=Decimal('5.00'),
            allocation_status='ALLOCATED',
        )

        # Users
        self.superuser = User.objects.create_user(
            username='exec_admin', password='password123', is_superuser=True, is_staff=True
        )
        self.branch_owner = User.objects.create_user(
            username='kzn_owner', password='password123', branch=self.branch_a
        )
        self.branch_owner.groups.add(self.g_branch_owner)

        self.scheme_manager = User.objects.create_user(
            username='sfs_manager', password='password123', branch=self.branch_a
        )
        self.scheme_manager.groups.add(self.g_scheme_manager)
        self.scheme_manager.assigned_schemes.add(self.scheme_a1)

        self.agent_user = User.objects.create_user(
            username='field_agent', password='password123'
        )
        self.agent_user.groups.add(self.g_agent)

    # ── 1. Role Routing ───────────────────────────────────────────────────────
    def test_role_router_dispatches_each_role_to_correct_dashboard(self):
        # Superuser -> Executive Admin Dashboard directly (200)
        self.client.force_login(self.superuser)
        resp = self.client.get(reverse('dashboard:index'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Executive Dashboard')

        # Branch Owner -> redirects to /dashboard/branch/
        self.client.force_login(self.branch_owner)
        resp = self.client.get(reverse('dashboard:index'))
        self.assertRedirects(resp, reverse('dashboard:branch_dashboard'))

        # Scheme Manager -> redirects to /dashboard/scheme/<scheme_a1.pk>/
        self.client.force_login(self.scheme_manager)
        resp = self.client.get(reverse('dashboard:index'))
        self.assertRedirects(
            resp, reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_a1.pk})
        )

        # Agent -> redirects to /settings/agent-dashboard/
        self.client.force_login(self.agent_user)
        resp = self.client.get(reverse('dashboard:index'))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], reverse('settings:agent_dashboard'))

    # ── 2. Tenant Isolation ───────────────────────────────────────────────────
    def test_tenant_isolation_blocks_cross_branch_and_cross_scheme_access(self):
        # Branch Owner A cannot access Branch B or Scheme B1
        self.client.force_login(self.branch_owner)
        resp = self.client.get(
            reverse('dashboard:branch_dashboard_detail', kwargs={'branch_id': self.branch_b.pk})
        )
        self.assertEqual(resp.status_code, 403)

        resp = self.client.get(
            reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_b1.pk})
        )
        self.assertEqual(resp.status_code, 403)

        # Branch Owner A CAN access their own branch & scheme A1
        resp = self.client.get(reverse('dashboard:branch_dashboard'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'KZN Branch')
        self.assertNotContains(resp, 'Gauteng Branch')

        # Scheme Manager cannot access Branch Dashboard or Scheme B1
        self.client.force_login(self.scheme_manager)
        resp = self.client.get(reverse('dashboard:branch_dashboard'))
        self.assertEqual(resp.status_code, 403)

        resp = self.client.get(
            reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_b1.pk})
        )
        self.assertEqual(resp.status_code, 403)

    # ── 3. Financial Waterfall Accuracy (Underwriting -> Potential -> Actual -> Margin)
    def test_financial_waterfall_service_and_admin_dashboard_totals(self):
        snapshot = build_financial_snapshot(
            cover_month=self.cover_month,
            branches_qs=Branch.objects.all(),
            schemes_qs=Scheme.objects.all(),
            policies_qs=Policy.objects.all(),
            allocations_qs=PaymentAllocation.objects.all(),
        )
        kpis = snapshot['kpis']

        # 3 active policies total: 2 * R200 + 1 * R150 = R550 potential retail
        self.assertEqual(kpis['active_policies'], 3)
        self.assertEqual(kpis['paid_policies'], 1)
        self.assertEqual(kpis['potential_retail'], Decimal('550.00'))

        # Potential Underwriting: 2 * R80 + 1 * R60 = R220
        self.assertEqual(kpis['potential_uw'], Decimal('220.00'))

        # Actual Paid for June 2026: R200 allocated, R80 UW payable, R55 LG portion (25+15+10+5)
        self.assertEqual(kpis['actual_allocated'], Decimal('200.00'))
        self.assertEqual(kpis['actual_uw'], Decimal('80.00'))
        self.assertEqual(kpis['actual_lg_portion'], Decimal('55.00'))

        # Branch A rollup should have 2 active policies, 1 paid (50.00% collection), R160 potential UW
        branch_a_row = next(r for r in snapshot['branch_rows'] if r['branch_id'] == self.branch_a.pk)
        self.assertEqual(branch_a_row['active_policies'], 2)
        self.assertEqual(branch_a_row['paid_policies'], 1)
        self.assertEqual(branch_a_row['collection_rate_pct'], Decimal('50.00'))
        self.assertEqual(branch_a_row['potential_uw'], Decimal('160.00'))
        self.assertEqual(branch_a_row['actual_uw'], Decimal('80.00'))

        # Render Executive Admin Dashboard and verify Branch -> Scheme & UW figures appear
        self.client.force_login(self.superuser)
        resp = self.client.get(f"{reverse('dashboard:admin_dashboard')}?month=2026-06")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'KZN Branch')
        self.assertContains(resp, 'Shepstone Funeral Scheme')
        self.assertContains(resp, 'R220.00')  # Potential UW
        self.assertContains(resp, 'R80.00')   # Actual UW
        self.assertContains(resp, 'R55.00')   # Legacy Guard portion

    # ── 4. 4-Tier Pricing Confidentiality (Executive vs Branch Owner vs Scheme Manager)
    def test_four_tier_pricing_confidentiality_across_dashboards_and_plan_creator(self):
        # Configure explicit 4-tier rates on plan_a1:
        # Net Risk = R65.00, Binder = R85.00 (+R20 Exec Spread), Wholesale = R120.00 (+R35 Branch Markup), Retail = R200.00 (+R80 Scheme Markup)
        self.plan_a1.main_uw_premium = Decimal('65.00')
        self.plan_a1.binder_rate = Decimal('85.00')
        self.plan_a1.wholesale_rate = Decimal('120.00')
        self.plan_a1.premium = Decimal('200.00')
        self.plan_a1.main_premium = Decimal('200.00')
        self.plan_a1.save()

        self.alloc_a1.underwriter_premium = Decimal('65.00')
        self.alloc_a1.binder_rate = Decimal('85.00')
        self.alloc_a1.wholesale_rate_snapshot = Decimal('120.00')
        self.alloc_a1.save()

        scheme_url = f"{reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_a1.pk})}?month=2026-06"
        branch_url = f"{reverse('dashboard:branch_dashboard')}?month=2026-06"
        plan_edit_url = reverse('settings:plan_edit', kwargs={'pk': self.plan_a1.pk})

        # 1) Scheme Manager: sees Retail (R200), Wholesale (R120), Scheme Markup (R80),
        #    and NEVER sees Binder Rate (R85), Net Risk Rate (R65), Branch Markup (R35), or Exec Spread (R20)
        self.client.force_login(self.scheme_manager)
        resp_mgr = self.client.get(scheme_url)
        self.assertEqual(resp_mgr.status_code, 200)
        self.assertContains(resp_mgr, 'Scheme Markup (Profit)')
        self.assertContains(resp_mgr, 'Wholesale Payable to Branch')
        self.assertContains(resp_mgr, 'R80.00')   # Scheme markup (200 - 120)
        self.assertNotContains(resp_mgr, 'Net Risk Rate')
        self.assertNotContains(resp_mgr, 'Binder Rate')
        self.assertNotContains(resp_mgr, 'Branch Markup')
        self.assertNotContains(resp_mgr, 'Exec Spread')
        self.assertNotContains(resp_mgr, 'R65.00')
        self.assertNotContains(resp_mgr, 'R85.00')

        # 2) Branch Owner: sees Binder/Underwriting Payable (R170 book / R85 paid) & Branch Markup (R35),
        #    and NEVER sees Net Risk Rate (R65 / R130) or Executive Spread (R20)
        self.client.force_login(self.branch_owner)
        resp_branch = self.client.get(branch_url)
        self.assertEqual(resp_branch.status_code, 200)
        self.assertContains(resp_branch, 'Branch Markup (Profit)')
        self.assertContains(resp_branch, 'R170.00')  # Potential Binder (2 * R85)
        self.assertContains(resp_branch, 'R35.00')   # Actual Branch Markup (120 - 85)
        self.assertNotContains(resp_branch, 'Net Risk')
        self.assertNotContains(resp_branch, 'Exec Spread')
        self.assertNotContains(resp_branch, 'R65.00')
        self.assertNotContains(resp_branch, 'R130.00')

        # Branch Owner on Plan Creator: Net Risk field is hidden!
        resp_plan_owner = self.client.get(plan_edit_url)
        self.assertEqual(resp_plan_owner.status_code, 200)
        self.assertNotContains(resp_plan_owner, 'name="main_uw_premium"')
        self.assertContains(resp_plan_owner, 'name="binder_rate"')
        self.assertContains(resp_plan_owner, 'name="wholesale_rate"')

        # 3) Executive (Superuser): sees ALL 4 tiers including Net Risk (R65 / R130) & Exec Spread (R20)
        self.client.force_login(self.superuser)
        resp_exec = self.client.get(scheme_url)
        self.assertEqual(resp_exec.status_code, 200)
        self.assertContains(resp_exec, 'Net Risk Rate')
        self.assertContains(resp_exec, 'Exec Spread')
        self.assertContains(resp_exec, 'Binder Rate')
        self.assertContains(resp_exec, 'R65.00')
        self.assertContains(resp_exec, 'R85.00')
        self.assertContains(resp_exec, 'R20.00')

        resp_plan_exec = self.client.get(plan_edit_url)
        self.assertEqual(resp_plan_exec.status_code, 200)
        self.assertContains(resp_plan_exec, 'name="main_uw_premium"')
        self.assertContains(resp_plan_exec, 'name="binder_rate"')
        self.assertContains(resp_plan_exec, 'name="wholesale_rate"')

    # ── 5. Role-Based Sidebar Visibility ──────────────────────────────────────
    def test_sidebar_renders_role_appropriate_navigation(self):
        # Branch Owner sees AI Branch Importer, Paid Policies Input, Reports Hub, Insurer Bordereau
        self.client.force_login(self.branch_owner)
        resp_owner = self.client.get(reverse('dashboard:branch_dashboard'))
        self.assertEqual(resp_owner.status_code, 200)
        self.assertContains(resp_owner, 'AI Branch Importer')
        self.assertContains(resp_owner, 'Paid Policies Input')
        self.assertContains(resp_owner, 'aria-label="Open Reports"')
        self.assertContains(resp_owner, 'Branch Bordereau')

        # Scheme Manager sees Members, Payments, Claims, Reports Hub, but NOT AI Branch Importer / Paid Policies Input
        self.client.force_login(self.scheme_manager)
        resp_mgr = self.client.get(
            reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_a1.pk})
        )
        self.assertEqual(resp_mgr.status_code, 200)
        self.assertContains(resp_mgr, 'aria-label="Open Reports"')
        self.assertContains(resp_mgr, 'Claims')
        self.assertContains(resp_mgr, 'Make a Payment')
        self.assertNotContains(resp_mgr, 'AI Branch Importer')
        self.assertNotContains(resp_mgr, 'Paid Policies Input')
        self.assertNotContains(resp_mgr, 'Insurer Bordereau')

    # ── 6. Scoped Dashboard Excel & PDF Exports ───────────────────────────────
    def test_dashboard_excel_export_scopes_rows_and_hides_margins_for_scheme_manager(self):
        url = f"{reverse('dashboard:dashboard_export_excel')}?month=2026-06"

        # Superuser gets all schemes + all 4-tier columns including Net Risk & Executive Spread
        self.client.force_login(self.superuser)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('spreadsheetml.sheet', resp['Content-Type'])
        wb = load_workbook(io.BytesIO(resp.content))
        ws = wb.active
        headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
        self.assertIn('Potential Net Risk (UW)', headers)
        self.assertIn('Executive Spread', headers)
        self.assertIn('Branch Markup', headers)
        self.assertIn('Scheme Markup', headers)
        self.assertEqual(ws.max_row, 3)  # header + 2 schemes

        # Branch Owner gets Binder + Branch Markup, NEVER Net Risk or Executive Spread
        self.client.force_login(self.branch_owner)
        resp_branch = self.client.get(url)
        self.assertEqual(resp_branch.status_code, 200)
        wb_b = load_workbook(io.BytesIO(resp_branch.content))
        ws_b = wb_b.active
        headers_b = [ws_b.cell(row=1, column=c).value for c in range(1, ws_b.max_column + 1)]
        self.assertIn('Branch Markup', headers_b)
        self.assertNotIn('Potential Net Risk (UW)', headers_b)
        self.assertNotIn('Executive Spread', headers_b)

        # Scheme Manager gets ONLY their assigned scheme + Scheme Markup, NO Binder/Net Risk/Branch Markup
        self.client.force_login(self.scheme_manager)
        resp_mgr = self.client.get(url)
        self.assertEqual(resp_mgr.status_code, 200)
        wb_mgr = load_workbook(io.BytesIO(resp_mgr.content))
        ws_mgr = wb_mgr.active
        headers_mgr = [ws_mgr.cell(row=1, column=c).value for c in range(1, ws_mgr.max_column + 1)]
        self.assertIn('Actual Scheme Markup', headers_mgr)
        self.assertNotIn('Potential Net Risk (UW)', headers_mgr)
        self.assertNotIn('Branch Markup', headers_mgr)
        self.assertNotIn('Executive Spread', headers_mgr)
        self.assertEqual(ws_mgr.max_row, 2)  # header + 1 assigned scheme
        self.assertEqual(ws_mgr.cell(row=2, column=2).value, 'Shepstone Funeral Scheme')

    def test_dashboard_pdf_export_returns_pdf(self):
        self.client.force_login(self.superuser)
        resp = self.client.get(f"{reverse('dashboard:dashboard_export_pdf')}?month=2026-06")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertTrue(resp.content.startswith(b'%PDF'))

    # ── 7. Scheme Owner Dashboard Client Online Signup Link (DIY) ─────────────
    def test_scheme_manager_dashboard_shows_and_auto_creates_signup_link(self):
        from members.models_public_enrollment import EnrollmentLink
        from settings_app.models import UserProfile

        # 1. With no pre-existing EnrollmentLink, Scheme Manager landing on dashboard:index
        #    is redirected to scheme_dashboard and auto-gets an active short signup link.
        self.assertEqual(EnrollmentLink.objects.filter(scheme=self.scheme_a1).count(), 0)
        self.client.force_login(self.scheme_manager)
        resp = self.client.get(reverse('dashboard:index'), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Client Online Signup Link (DIY)')

        created_link = EnrollmentLink.objects.filter(scheme=self.scheme_a1, is_active=True).first()
        self.assertIsNotNone(created_link)
        expected_short = created_link.get_internal_short_url(resp.wsgi_request)
        self.assertEqual(resp.context['scheme_signup_url'], expected_short)
        self.assertContains(resp, expected_short)

        # Short link redirects cleanly to /apply/<token>/
        short_resp = self.client.get(reverse('public_enrollment:short_link', args=[created_link.pk]))
        self.assertEqual(short_resp.status_code, 302)
        self.assertIn(f'/apply/{created_link.token}/', short_resp['Location'])

        # 2. If the user's profile has a latest_enrollment_link for this scheme, reuse it
        custom_link = EnrollmentLink.objects.create(
            scheme=self.scheme_a1,
            branch=self.branch_a,
            created_by=self.superuser,
        )
        profile, _ = UserProfile.objects.get_or_create(user=self.scheme_manager)
        profile.latest_enrollment_link = custom_link
        profile.save(update_fields=['latest_enrollment_link'])

        resp2 = self.client.get(reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_a1.pk}))
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.context['scheme_enrollment_link'].pk, custom_link.pk)
        self.assertContains(resp2, custom_link.get_internal_short_url(resp2.wsgi_request))

    # ── 8. Scheme Dashboard Action Required Member Tasks ──────────────────────
    def test_scheme_dashboard_surfaces_missing_contact_and_bad_id_tasks_until_fixed(self):
        m = self.pol_a1.member
        m.id_number = '9001015009081'  # bad Luhn checksum
        m.phone_number = '0000000000'  # placeholder
        m.physical_address_line_1 = ''
        m.physical_address_city = ''
        m.save()

        # Also clean pol_a2 so we can verify pol_a1 clears cleanly
        m2 = self.pol_a2.member
        m2.id_number = '8501015009086'  # valid SA ID
        m2.phone_number = '0822222222'
        m2.physical_address_line_1 = '22 Oak Ave'
        m2.physical_address_city = 'Durban'
        m2.save()

        self.client.force_login(self.scheme_manager)
        dash_url = reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_a1.pk})
        resp = self.client.get(dash_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Action Required')
        self.assertContains(resp, 'SFS001')
        self.assertContains(resp, 'Invalid Main Member ID Number')
        self.assertContains(resp, 'Missing or Invalid Cell Number')
        self.assertContains(resp, 'Missing Physical Address')
        self.assertContains(resp, f"{reverse('members:policy_detail', args=[self.pol_a1.pk])}?tab=personal")
        task_pks = [t['policy'].pk for t in resp.context['scheme_action_tasks']['tasks']]
        self.assertEqual(task_pks, [self.pol_a1.pk])

        # Fix m1 -> SFS001 disappears from Action Required
        m.id_number = '8706270097086'
        m.phone_number = '0821111111'
        m.physical_address_line_1 = '10 Main Road'
        m.physical_address_city = 'Port Shepstone'
        m.save()

        resp_after = self.client.get(dash_url)
        self.assertEqual(resp_after.status_code, 200)
        self.assertEqual(resp_after.context['scheme_action_tasks']['total_policies_with_issues'], 0)
        self.assertNotContains(resp_after, 'Action Required &mdash; Member Details to Fix')

    def test_scheme_dashboard_flags_placeholder_dob_dependents_and_duplicate_id_conflicts(self):
        from members.models import Dependent

        # Clean both main members and assign a conflicting valid ID on pol_a1 vs a dependent on pol_a2
        m1 = self.pol_a1.member
        m1.first_name = 'Johannah'
        m1.last_name = 'Dlamini'
        m1.id_number = '9507125485081'
        m1.phone_number = '0821111111'
        m1.physical_address_line_1 = '10 Main Road'
        m1.physical_address_city = 'Port Shepstone'
        m1.save()

        m2 = self.pol_a2.member
        m2.id_number = '8501015009086'
        m2.phone_number = '0822222222'
        m2.physical_address_line_1 = '22 Oak Ave'
        m2.physical_address_city = 'Durban'
        m2.save()

        # Dependent with placeholder DOB and missing ID + invalid ID on pol_a2
        dep_missing = Dependent.objects.create(
            policy=self.pol_a2,
            relationship='Extended Family',
            first_name='Thomas',
            last_name='Maphangela',
            id_number='',
            date_of_birth=date(2000, 1, 1),
        )
        dep_invalid = Dependent.objects.create(
            policy=self.pol_a2,
            relationship='Child',
            first_name='Prince',
            last_name='Masombuka',
            id_number='0691235990087',
            date_of_birth=date(2000, 1, 1),
        )
        # Different person sharing Johannah's valid 13-digit SA ID -> MUST flag conflict on both policies
        dep_conflict = Dependent.objects.create(
            policy=self.pol_a2,
            relationship='Extended Family',
            first_name='Mlungisi',
            last_name='Mtshweni',
            id_number='9507125485081',
            date_of_birth=date(1995, 7, 12),
        )
        # Same person dual-covered on both policies (shared name token 'bafana') -> MUST NOT flag conflict
        Dependent.objects.create(
            policy=self.pol_a1,
            relationship='Child',
            first_name='Bafana',
            last_name='Ndlovu',
            id_number='0601225719082',
            date_of_birth=date(2006, 1, 22),
        )
        Dependent.objects.create(
            policy=self.pol_a2,
            relationship='Child',
            first_name='Bafana',
            last_name='Donald',
            id_number='0601225719082',
            date_of_birth=date(2006, 1, 22),
        )

        self.client.force_login(self.scheme_manager)
        dash_url = reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_a1.pk})
        resp = self.client.get(dash_url)
        self.assertEqual(resp.status_code, 200)
        tasks = {t['policy'].pk: t for t in resp.context['scheme_action_tasks']['tasks']}
        self.assertEqual(set(tasks.keys()), {self.pol_a1.pk, self.pol_a2.pk})

        pol1_labels = {i['label'] for i in tasks[self.pol_a1.pk]['issues']}
        pol2_labels = {i['label'] for i in tasks[self.pol_a2.pk]['issues']}
        self.assertIn('Duplicate ID Conflict: Johannah Dlamini', pol1_labels)
        self.assertIn('Duplicate ID Conflict: Mlungisi Mtshweni', pol2_labels)
        self.assertIn('Missing Dependent ID: Thomas Maphangela', pol2_labels)
        self.assertIn('Invalid Dependent ID: Prince Masombuka', pol2_labels)
        self.assertFalse(any('Bafana' in lbl for lbl in pol1_labels | pol2_labels))
        self.assertGreaterEqual(tasks[self.pol_a2.pk]['error_count'], 3)

        # Fix the 3 dependent issues -> both policies clear from the banner
        dep_missing.id_number = '8001015009087'
        dep_missing.date_of_birth = date(1980, 1, 1)
        dep_missing.save()
        dep_invalid.id_number = '0601015009088'
        dep_invalid.date_of_birth = date(2006, 1, 1)
        dep_invalid.save()
        dep_conflict.id_number = '9001015009087'
        dep_conflict.date_of_birth = date(1990, 1, 1)
        dep_conflict.save()

        resp_after = self.client.get(dash_url)
        self.assertEqual(resp_after.status_code, 200)
        self.assertEqual(resp_after.context['scheme_action_tasks']['total_policies_with_issues'], 0)

    # ── 9. Query-Count & Master-Plan Regression Test ──────────────────────────
    def test_build_financial_snapshot_avoids_master_plan_n_plus_one(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        master_scheme = Scheme.objects.create(
            branch=self.branch_a,
            name='KZN Master Templates',
            prefix='KMST',
            registration_no='REG-M',
            fsp_number='FSP-M',
            email='master@example.com',
            phone='0390009999',
            debit_order_no='DO-M',
            account_no='620009999',
        )
        created_count = 12
        for i in range(created_count):
            master_plan = Plan.objects.create(
                name=f'Master Gold {i}',
                template_code=f'MG{i:02d}',
                scheme=master_scheme,
                is_master_template=True,
                underwriter='CLIENTELE',
                policy_type='cash',
                premium=Decimal('100.00'),
                main_premium=Decimal('100.00'),
                main_cover=Decimal('10000.00'),
                main_uw_cover=Decimal('10000.00'),
                main_uw_premium=Decimal('40.00'),
            )
            scheme_plan = Plan.objects.create(
                name=f'Bespoke Gold {i}',
                template_code=f'BG{i:02d}',
                scheme=self.scheme_a1,
                master_plan=master_plan,
                underwriter='CLIENTELE',
                policy_type='cash',
                premium=Decimal('120.00'),
                main_premium=Decimal('120.00'),
                main_cover=Decimal('10000.00'),
                main_uw_cover=Decimal('10000.00'),
                main_uw_premium=Decimal('40.00'),
                admin_fee=Decimal('15.00'),
                binder_rate=Decimal('50.00'),
            )
            m = Member.objects.create(
                first_name=f'Perf{i}',
                last_name='Member',
                id_number='9001015009087',
                gender='Female',
                date_of_birth=date(1990, 1, 1),
                phone_number='0820000001',
            )
            Policy.objects.create(
                member=m,
                scheme=self.scheme_a1,
                plan=scheme_plan,
                policy_number=f'PERF-{i:03d}',
                membership_number=f'PERF-{i:03d}',
                status='active',
                inception_date=self.cover_month,
                start_date=self.cover_month,
                cover_amount=Decimal('10000.00'),
                premium_amount=Decimal('120.00'),
            )

        branches_qs = Branch.objects.filter(pk=self.branch_a.pk)
        schemes_qs = Scheme.objects.filter(pk=self.scheme_a1.pk)
        policies_qs = Policy.objects.filter(scheme=self.scheme_a1)
        allocations_qs = PaymentAllocation.objects.filter(scheme=self.scheme_a1)

        with CaptureQueriesContext(connection) as ctx:
            snapshot = build_financial_snapshot(
                cover_month=self.cover_month,
                branches_qs=branches_qs,
                schemes_qs=schemes_qs,
                policies_qs=policies_qs,
                allocations_qs=allocations_qs,
            )

        self.assertLessEqual(len(ctx), 15, f'Expected <= 15 queries, got {len(ctx)}')
        # 2 original active policies (pol_a1, pol_a2) + 12 new master-linked policies
        self.assertEqual(snapshot['kpis']['active_policies'], 2 + created_count)
        # 12 new policies each contribute UW=40, Binder=50, Wholesale=65 (50+15), Retail=120
        self.assertEqual(snapshot['kpis']['potential_uw'], Decimal('160.00') + Decimal('40.00') * created_count)
        self.assertEqual(snapshot['kpis']['potential_binder'], Decimal('160.00') + Decimal('50.00') * created_count)
        self.assertEqual(snapshot['kpis']['potential_wholesale'], Decimal('270.00') + Decimal('65.00') * created_count)
        self.assertEqual(snapshot['kpis']['potential_retail'], Decimal('400.00') + Decimal('120.00') * created_count)

    def test_dashboards_render_month_dropdown_with_selected_option(self):
        self.client.force_login(self.superuser)
        urls = [
            f"{reverse('dashboard:admin_dashboard')}?month=2025-03",
            f"{reverse('dashboard:branch_dashboard_detail', kwargs={'branch_id': self.branch_a.pk})}?month=2025-03",
            f"{reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_a1.pk})}?month=2025-03",
            f"{reverse('dashboard:scheme_billing_hub')}?month=2025-03",
        ]
        for url in urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, '<select name="month"')
            self.assertNotContains(resp, 'type="month"')
            self.assertContains(resp, '<option value="2025-03" selected>March 2025</option>')

    def test_scheme_dashboard_unpriced_retail_popup_and_inactive_plan_filter(self):
        # Configure plan_a1 at wholesale cost (retail == wholesale -> needs retail price)
        self.plan_a1.wholesale_rate = Decimal('120.00')
        self.plan_a1.premium = Decimal('120.00')
        self.plan_a1.main_premium = Decimal('120.00')
        self.plan_a1.is_active = True
        self.plan_a1.save()

        # Add a deactivated plan with 0 policies
        Plan.objects.create(
            name='RMA Old Closed Plan',
            template_code='RMASM1864R10K',
            scheme=self.scheme_a1,
            underwriter='Rand Mutual Assurance',
            policy_type='cash',
            premium=Decimal('80.00'),
            main_premium=Decimal('80.00'),
            wholesale_rate=Decimal('60.00'),
            main_cover=Decimal('10000.00'),
            is_active=False,
        )

        url = reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': self.scheme_a1.pk})

        # Scheme Manager sees popup + banner + link to ?status=unpriced + Show Inactive checkbox
        self.client.force_login(self.scheme_manager)
        resp_mgr = self.client.get(url)
        self.assertEqual(resp_mgr.status_code, 200)
        self.assertEqual(resp_mgr.context['unpriced_active_plans_count'], 1)
        self.assertEqual(resp_mgr.context['inactive_zero_policy_count'], 1)
        self.assertTrue(resp_mgr.context['show_retail_pricing_popup'])
        self.assertContains(resp_mgr, 'Action Required: Update Your Retail Selling Prices')
        self.assertContains(resp_mgr, '?status=unpriced')
        self.assertContains(resp_mgr, 'Show Inactive (1)')

        # Superuser / Branch Owner do NOT get the blocking popup, only the banner
        self.client.force_login(self.superuser)
        resp_exec = self.client.get(url)
        self.assertEqual(resp_exec.status_code, 200)
        self.assertFalse(resp_exec.context['show_retail_pricing_popup'])
        self.assertNotContains(resp_exec, 'Action Required: Update Your Retail Selling Prices')
        self.assertContains(resp_exec, 'Retail Selling Prices Not Yet Updated')

        # Once retail > wholesale, popup and banner both clear
        self.plan_a1.premium = Decimal('180.00')
        self.plan_a1.main_premium = Decimal('180.00')
        self.plan_a1.save()
        self.client.force_login(self.scheme_manager)
        resp_done = self.client.get(url)
        self.assertEqual(resp_done.status_code, 200)
        self.assertEqual(resp_done.context['unpriced_active_plans_count'], 0)
        self.assertFalse(resp_done.context['show_retail_pricing_popup'])
        self.assertNotContains(resp_done, 'Action Required: Update Your Retail Selling Prices')
        self.assertNotContains(resp_done, 'Retail Selling Prices Not Yet Updated')
