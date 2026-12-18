from decimal import Decimal
import io

import openpyxl
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from audit.models import AuditLog
from branches.models import Bank, Branch
from import_data.views.ai_branch_import import _fuzzy_match_plan
from schemes.models import Plan, RetailMarkupRequest, Scheme
from schemes.services_plan_catalog import pull_plan_from_code, resolve_plan_by_code
from settings_app.models import PlanMemberTier

User = get_user_model()


class PlanCatalogAndParlourRetailPricingTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='KZN Branch', code='KZN', bank=self.bank)

        self.hq_scheme = Scheme.objects.create(
            branch=self.branch,
            name='Legacy Core Master Templates',
            prefix='HQ',
            registration_no='REG-HQ',
            fsp_number='FSP-HQ',
            email='hq@example.com',
            phone='0110000000',
            debit_order_no='DO-HQ',
            account_no='1000000',
        )
        self.parlour_scheme = Scheme.objects.create(
            branch=self.branch,
            name='Ubuntu Funeral Parlour',
            prefix='UBU',
            registration_no='REG-UBU',
            fsp_number='FSP-UBU',
            email='ubuntu@example.com',
            phone='0110000011',
            debit_order_no='DO-UBU',
            account_no='1000011',
            allow_direct_retail_pricing=False,
        )

        # Central Master Plan with 4-tier ladder:
        # Net Risk 55 -> Binder 75 -> Wholesale 95 -> Retail 145
        self.master_plan = Plan.objects.create(
            scheme=self.hq_scheme,
            name='Guardrisk Family 10K',
            template_code='gr-fam-10k',  # auto-uppercased to GR-FAM-10K
            is_master_template=True,
            is_wholesale=True,
            description='Standard 10K family funeral cover',
            policy_type='service',
            underwriter='Guardrisk',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('55.00'),
            binder_rate=Decimal('75.00'),
            wholesale_rate=Decimal('95.00'),
            premium=Decimal('145.00'),
            main_premium=Decimal('145.00'),
            main_age_from=18,
            main_age_to=64,
            waiting_period=6,
            lapse_period=2,
            spouses_allowed=1,
            children_allowed=5,
            extended_allowed=4,
            is_active=True,
        )
        self.master_tier = PlanMemberTier.objects.create(
            plan=self.master_plan,
            user_type='Extended',
            age_from=18,
            age_to=64,
            cover=Decimal('5000.00'),
            premium=Decimal('45.00'),
            underwriter_cover=Decimal('5000.00'),
            underwriter_premium=Decimal('18.00'),
            binder_rate=Decimal('24.00'),
            wholesale_rate=Decimal('30.00'),
        )

        self.admin_group, _ = Group.objects.get_or_create(name='Administrator')
        self.branch_group, _ = Group.objects.get_or_create(name='Branch Owner')
        self.scheme_group, _ = Group.objects.get_or_create(name='Scheme Manager')

        self.admin_user = User.objects.create_user(username='exec_admin', password='Password123!')
        self.admin_user.groups.add(self.admin_group)

        self.branch_user = User.objects.create_user(
            username='kzn_owner', password='Password123!', branch=self.branch
        )
        self.branch_user.groups.add(self.branch_group)

        self.scheme_user = User.objects.create_user(
            username='ubuntu_mgr', password='Password123!', branch=self.branch
        )
        self.scheme_user.groups.add(self.scheme_group)
        self.scheme_user.assigned_schemes.add(self.parlour_scheme)

    def test_central_plan_code_pull_sync_and_role_gated_lookup(self):
        self.master_plan.refresh_from_db()
        self.assertEqual(self.master_plan.template_code, 'GR-FAM-10K')

        # Branch Owner pulls GR-FAM-10K into Ubuntu Funeral Parlour via view
        self.client.force_login(self.branch_user)
        resp = self.client.post(
            reverse('schemes:pull_plan_to_scheme'),
            {
                'plan_code': 'gr-fam-10k',
                'target_scheme': self.parlour_scheme.pk,
                'plan_name': 'Ubuntu Family 10K',
                'wholesale_rate': '100.00',
                'retail_premium': '160.00',
            },
        )
        self.assertEqual(resp.status_code, 302)

        pulled = Plan.objects.get(scheme=self.parlour_scheme, name='Ubuntu Family 10K')
        self.assertEqual(pulled.template_code, 'GR-FAM-10K')
        self.assertEqual(pulled.master_plan_id, self.master_plan.pk)
        self.assertEqual(pulled.waiting_period, 6)
        self.assertEqual(pulled.spouses_allowed, 1)
        self.assertEqual(pulled.children_allowed, 5)
        self.assertEqual(pulled.main_uw_premium, Decimal('55.00'))
        self.assertEqual(pulled.binder_rate, Decimal('75.00'))
        self.assertEqual(pulled.wholesale_rate, Decimal('100.00'))
        self.assertEqual(pulled.premium, Decimal('160.00'))
        self.assertEqual(PlanMemberTier.objects.filter(plan=pulled).count(), 1)

        # Update rule on Central Master Plan and sync rules -> retail price stays R160.00!
        self.master_plan.waiting_period = 3
        self.master_plan.extended_allowed = 6
        self.master_plan.save()

        sync_resp = self.client.post(
            reverse('schemes:sync_plan_from_master', kwargs={'plan_id': pulled.pk}),
            {'sync_tiers': 'on'},
        )
        self.assertEqual(sync_resp.status_code, 302)
        pulled.refresh_from_db()
        self.assertEqual(pulled.waiting_period, 3)
        self.assertEqual(pulled.extended_allowed, 6)
        self.assertEqual(pulled.premium, Decimal('160.00'))

        # AJAX lookup confidentiality checks
        # 1) Branch Owner: sees binder_rate & wholesale_rate, NEVER main_uw_premium
        bo_json = self.client.get(reverse('settings:plan_lookup_code'), {'code': 'GR-FAM-10K'}).json()
        self.assertEqual(bo_json['status'], 'success')
        self.assertIn('binder_rate', bo_json['plan'])
        self.assertNotIn('main_uw_premium', bo_json['plan'])
        self.assertNotIn('executive_spread', bo_json['plan'])
        self.assertNotIn('underwriter_premium', bo_json['plan']['tiers'][0])

        # 2) Executive Admin: sees all 4 tiers including main_uw_premium
        self.client.force_login(self.admin_user)
        ex_json = self.client.get(reverse('settings:plan_lookup_code'), {'code': 'GR-FAM-10K'}).json()
        self.assertEqual(ex_json['plan']['main_uw_premium'], '55.00')
        self.assertEqual(ex_json['plan']['binder_rate'], '75.00')

        # 3) Scheme Manager: sees ONLY wholesale & retail for own scheme; blocked from Central Catalog page
        self.client.force_login(self.scheme_user)
        self.assertEqual(self.client.get(reverse('schemes:plan_catalog')).status_code, 403)
        sm_json = self.client.get(reverse('settings:plan_lookup_code'), {'code': 'GR-FAM-10K'}).json()
        self.assertEqual(sm_json['plan']['wholesale_rate'], '100.00')
        self.assertEqual(sm_json['plan']['retail_rate'], '160.00')
        self.assertNotIn('main_uw_premium', sm_json['plan'])
        self.assertNotIn('binder_rate', sm_json['plan'])
        self.assertNotIn('admin_fee', sm_json['plan'])

    def test_parlour_retail_pricing_workspace_direct_and_approval_modes_without_leaks(self):
        pulled = pull_plan_from_code(
            'GR-FAM-10K',
            self.parlour_scheme,
            name='Ubuntu Family 10K',
            wholesale_rate=Decimal('100.00'),
            retail_premium=Decimal('150.00'),
            user=self.branch_user,
        )
        tier = PlanMemberTier.objects.get(plan=pulled)

        # Scheme Manager loads My Retail Pricing workspace
        self.client.force_login(self.scheme_user)
        page = self.client.get(reverse('schemes:retail_pricing'))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode('utf-8')
        self.assertContains(page, 'GR-FAM-10K')
        self.assertContains(page, 'R100.00')
        self.assertContains(page, '150.00')
        # Zero leakage of confidential upstream tiers
        self.assertNotIn('55.00', html)
        self.assertNotIn('75.00', html)
        self.assertNotIn('18.00', html)
        self.assertNotIn('24.00', html)
        self.assertNotIn('Net Risk', html)
        self.assertNotIn('Binder Rate', html)

        # Mode 1: Direct pricing OFF -> queues approval request, plan unchanged
        submit_url = reverse('schemes:request_retail_markup', kwargs={'scheme_id': self.parlour_scheme.pk, 'plan_id': pulled.pk})
        self.client.post(submit_url, {'requested_retail_rate': '175.00', 'next': reverse('schemes:retail_pricing')})
        pulled.refresh_from_db()
        self.assertEqual(pulled.premium, Decimal('150.00'))
        self.assertEqual(RetailMarkupRequest.objects.filter(plan=pulled, status='pending').count(), 1)

        # Branch Owner enables Direct Parlour Pricing
        self.client.force_login(self.branch_user)
        toggle_resp = self.client.post(
            reverse('schemes:toggle_direct_retail_pricing', kwargs={'scheme_id': self.parlour_scheme.pk})
        )
        self.assertEqual(toggle_resp.status_code, 302)
        self.parlour_scheme.refresh_from_db()
        self.assertTrue(self.parlour_scheme.allow_direct_retail_pricing)

        # Mode 2: Direct pricing ON -> Scheme Manager updates main & tier retail directly
        self.client.force_login(self.scheme_user)
        # Floor guard blocks below wholesale (90 < 100)
        self.client.post(submit_url, {'requested_retail_rate': '90.00', 'next': reverse('schemes:retail_pricing')})
        pulled.refresh_from_db()
        self.assertEqual(pulled.premium, Decimal('150.00'))

        # Valid direct update updates main retail + tier retail immediately, preserving Net Risk / Binder / Wholesale
        self.client.post(
            submit_url,
            {
                'requested_retail_rate': '185.00',
                f'tier_member_{tier.pk}': '55.00',
                'reason': 'Parlour seasonal pricing',
                'next': reverse('schemes:retail_pricing'),
            },
        )
        pulled.refresh_from_db()
        tier.refresh_from_db()
        self.assertEqual(pulled.premium, Decimal('185.00'))
        self.assertEqual(pulled.main_premium, Decimal('185.00'))
        self.assertEqual(pulled.wholesale_rate, Decimal('100.00'))
        self.assertEqual(pulled.binder_rate, Decimal('75.00'))
        self.assertEqual(pulled.main_uw_premium, Decimal('55.00'))
        self.assertEqual(tier.premium, Decimal('55.00'))
        self.assertEqual(tier.underwriter_premium, Decimal('18.00'))
        self.assertTrue(RetailMarkupRequest.objects.filter(plan=pulled, status='approved', requested_retail_rate=Decimal('185.00')).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                content_type__model='plan',
                object_id=str(pulled.pk),
                user=self.scheme_user,
            ).exists()
        )

    def test_importer_matches_plan_by_central_plan_code(self):
        pulled = pull_plan_from_code(
            'GR-FAM-10K',
            self.parlour_scheme,
            name='Ubuntu Family 10K',
            wholesale_rate=Decimal('100.00'),
            retail_premium=Decimal('160.00'),
        )
        plans_by_lower = {pulled.name.lower(): pulled}
        plans_by_code = {pulled.template_code.upper(): pulled}

        # Exact match via plan_code column even with blank plan_name
        matched = _fuzzy_match_plan(
            '',
            plans_by_lower,
            list(plans_by_lower.keys()),
            plan_code='gr-fam-10k',
            plans_by_code=plans_by_code,
            branch=self.branch,
        )
        self.assertEqual(matched.pk, pulled.pk)

        # Direct code lookup via service resolves scheme-specific plan first
        resolved = resolve_plan_by_code('GR-FAM-10K', scheme=self.parlour_scheme)
        self.assertEqual(resolved.pk, pulled.pk)

    def test_per_branch_and_per_underwriter_master_plan_isolation(self):
        # Create a second branch (Gauteng) + its own Branch Owner + scheme
        gp_branch = Branch.objects.create(name='Gauteng Branch', code='GP', bank=self.bank)
        gp_hq_scheme = Scheme.objects.create(
            branch=gp_branch,
            name='GP Master Templates',
            prefix='GPHQ',
            registration_no='REG-GPHQ',
            fsp_number='FSP-GPHQ',
            email='gphq@example.com',
            phone='0110000022',
            debit_order_no='DO-GPHQ',
            account_no='1000022',
        )
        gp_parlour = Scheme.objects.create(
            branch=gp_branch,
            name='Soweto Parlour',
            prefix='SOW',
            registration_no='REG-SOW',
            fsp_number='FSP-SOW',
            email='soweto@example.com',
            phone='0110000033',
            debit_order_no='DO-SOW',
            account_no='1000033',
        )
        gp_owner = User.objects.create_user(
            username='gp_owner', password='Password123!', branch=gp_branch
        )
        gp_owner.groups.add(self.branch_group)

        # KZN Branch has TWO underwriters with the SAME Plan Code (FAM10K): Clientele & Hollard
        kzn_clientele = Plan.objects.create(
            scheme=self.hq_scheme,
            name='KZN Clientele Family 10K',
            plan_type_group='CLIENTELE MEMBER + 6',
            template_code='FAM10K',
            is_master_template=True,
            catalog_scope='branch',
            master_branch=self.branch,
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('50.00'),
            binder_rate=Decimal('70.00'),
            wholesale_rate=Decimal('90.00'),
            premium=Decimal('140.00'),
            main_premium=Decimal('140.00'),
            spouses_allowed=1,
            extended_allowed=6,
            spouse_counts_as_extended=True,
            total_extended_and_spouse_allowed=6,
            is_active=True,
        )
        kzn_hollard = Plan.objects.create(
            scheme=self.hq_scheme,
            name='KZN Hollard Family 10K',
            template_code='FAM10K',
            is_master_template=True,
            catalog_scope='branch',
            master_branch=self.branch,
            underwriter='HOLLARD',
            main_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('60.00'),
            binder_rate=Decimal('82.00'),
            wholesale_rate=Decimal('105.00'),
            premium=Decimal('155.00'),
            main_premium=Decimal('155.00'),
            is_active=True,
        )
        # GP Branch has its own negotiated Clientele master plan with a DIFFERENT Binder Rate (R88.00)
        gp_clientele = Plan.objects.create(
            scheme=gp_hq_scheme,
            name='GP Clientele Family 10K',
            template_code='FAM10K',
            is_master_template=True,
            catalog_scope='branch',
            master_branch=gp_branch,
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('50.00'),
            binder_rate=Decimal('88.00'),
            wholesale_rate=Decimal('112.00'),
            premium=Decimal('165.00'),
            main_premium=Decimal('165.00'),
            is_active=True,
        )
        # Global master plan visible to ALL branches
        global_master = Plan.objects.create(
            scheme=self.hq_scheme,
            name='National Standard 5K',
            template_code='NAT5K',
            is_master_template=True,
            catalog_scope='global',
            underwriter='GUARDRISK',
            main_cover=Decimal('5000.00'),
            main_uw_premium=Decimal('25.00'),
            binder_rate=Decimal('35.00'),
            wholesale_rate=Decimal('45.00'),
            premium=Decimal('75.00'),
            main_premium=Decimal('75.00'),
            is_active=True,
        )

        # 1) GP Branch Owner sees GP Clientele + Global National 5K, NEVER KZN Clientele/Hollard or KZN binder rates!
        self.client.force_login(gp_owner)
        cat_resp = self.client.get(reverse('schemes:plan_catalog'))
        self.assertEqual(cat_resp.status_code, 200)
        html = cat_resp.content.decode('utf-8')
        self.assertIn('GP Clientele Family 10K', html)
        self.assertIn('National Standard 5K', html)
        self.assertNotIn('KZN Clientele Family 10K', html)
        self.assertNotIn('KZN Hollard Family 10K', html)
        self.assertNotIn('70.00', html)
        self.assertNotIn('82.00', html)

        # 2) GP Branch Owner CANNOT lookup or pull KZN's private master plan by ID (403 Forbidden!)
        forbidden_lookup = self.client.get(reverse('settings:plan_lookup_code'), {'plan_id': kzn_clientele.pk})
        self.assertEqual(forbidden_lookup.status_code, 403)
        forbidden_pull = self.client.post(
            reverse('schemes:pull_plan_to_scheme'),
            {
                'master_plan_id': kzn_clientele.pk,
                'plan_code': 'FAM10K',
                'target_scheme': gp_parlour.pk,
                'plan_name': 'Sneaky Pull',
                'wholesale_rate': '100.00',
                'retail_premium': '150.00',
            },
        )
        self.assertEqual(forbidden_pull.status_code, 403)

        # 3) GP Branch Owner CAN pull Global master plan AND its own GP Clientele plan
        gp_pull = self.client.post(
            reverse('schemes:pull_plan_to_scheme'),
            {
                'master_plan_id': global_master.pk,
                'plan_code': 'NAT5K',
                'target_scheme': gp_parlour.pk,
                'plan_name': 'Soweto Standard 5K',
                'wholesale_rate': '45.00',
                'retail_premium': '80.00',
            },
        )
        self.assertEqual(gp_pull.status_code, 302)
        self.assertTrue(Plan.objects.filter(scheme=gp_parlour, template_code='NAT5K').exists())

        # 4) KZN Branch Owner can choose specifically between Clientele vs Hollard for the same code FAM10K!
        self.client.force_login(self.branch_user)
        hollard_pull = self.client.post(
            reverse('schemes:pull_plan_to_scheme'),
            {
                'master_plan_id': kzn_hollard.pk,
                'plan_code': 'FAM10K',
                'target_scheme': self.parlour_scheme.pk,
                'plan_name': 'Ubuntu Hollard Family 10K',
                'wholesale_rate': '105.00',
                'retail_premium': '160.00',
            },
        )
        self.assertEqual(hollard_pull.status_code, 302)
        pulled_h = Plan.objects.get(scheme=self.parlour_scheme, name='Ubuntu Hollard Family 10K')
        self.assertEqual(pulled_h.underwriter, 'HOLLARD')
        self.assertEqual(pulled_h.binder_rate, Decimal('82.00'))
        self.assertEqual(pulled_h.master_plan_id, kzn_hollard.pk)

        # Pull Clientele too and verify spouse_counts_as_extended rule copied cleanly
        cnt_pull = self.client.post(
            reverse('schemes:pull_plan_to_scheme'),
            {
                'master_plan_id': kzn_clientele.pk,
                'plan_code': 'FAM10K',
                'target_scheme': self.parlour_scheme.pk,
                'plan_name': 'Ubuntu Clientele Member+6 10K',
                'wholesale_rate': '95.00',
                'retail_premium': '145.00',
            },
        )
        self.assertEqual(cnt_pull.status_code, 302)
        pulled_c = Plan.objects.get(scheme=self.parlour_scheme, name='Ubuntu Clientele Member+6 10K')
        self.assertEqual(pulled_c.underwriter, 'CLIENTELE')
        self.assertTrue(pulled_c.spouse_counts_as_extended)
        self.assertEqual(pulled_c.total_extended_and_spouse_allowed, 6)
        self.assertEqual(pulled_c.plan_type_group, 'CLIENTELE MEMBER + 6')

        # 5) Executive Admin sees BOTH branches & can filter by branch + underwriter
        self.client.force_login(self.admin_user)
        admin_gp_only = self.client.get(
            reverse('schemes:plan_catalog'),
            {'branch': str(gp_branch.pk), 'underwriter': 'CLIENTELE'},
        )
        self.assertEqual(admin_gp_only.status_code, 200)
        self.assertContains(admin_gp_only, 'GP Clientele Family 10K')
        self.assertNotContains(admin_gp_only, 'KZN Clientele Family 10K')
        self.assertNotContains(admin_gp_only, 'KZN Hollard Family 10K')
        # Ensure GP Clientele plan was created & isolated properly
        self.assertEqual(gp_clientele.effective_branch.pk, gp_branch.pk)

    def test_executive_master_2tab_import_and_branch_safe_rate_sheet_roundtrip(self):
        # 1) Non-admins are strictly blocked from Executive Master Template & Importer (403)
        self.client.force_login(self.branch_user)
        self.assertEqual(self.client.get(reverse('schemes:download_master_template')).status_code, 403)
        self.assertEqual(self.client.post(reverse('schemes:import_master_plans')).status_code, 403)

        self.client.force_login(self.scheme_user)
        self.assertEqual(self.client.get(reverse('schemes:download_branch_rate_sheet')).status_code, 403)

        # 2) Executive Admin downloads BOTH blank 2-tab template and 144-plan Clientele 2-tab workbook
        self.client.force_login(self.admin_user)
        blank_resp = self.client.get(reverse('schemes:download_master_template'), {'mode': 'blank'})
        self.assertEqual(blank_resp.status_code, 200)
        blank_wb = openpyxl.load_workbook(io.BytesIO(blank_resp.content), data_only=True)
        self.assertEqual(blank_wb.sheetnames, ['Policy Fields', 'Plan Rules'])
        self.assertEqual(blank_wb['Policy Fields'].max_row, 3)  # header + 2 example rows
        self.assertEqual(blank_wb['Plan Rules'].max_row, 3)

        dl_resp = self.client.get(reverse('schemes:download_master_template'), {'mode': 'clientele'})
        self.assertEqual(dl_resp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(dl_resp.content), data_only=True)
        self.assertEqual(wb.sheetnames, ['Policy Fields', 'Plan Rules'])
        ws_pf = wb['Policy Fields']
        ws_rules = wb['Plan Rules']
        self.assertEqual(ws_pf.max_row, 145)  # 1 header + 144 plans
        self.assertEqual(ws_rules.max_row, 145)

        # Verify ALL 48 75+ senior rows preserve (75 - 89) name, code 7584, min_age=75, max_age=99 (no upper limit)
        rows_7584 = 0
        for row in ws_pf.iter_rows(min_row=2, values_only=True):
            name, code, min_age, max_age = row[1], row[2], row[13], row[14]
            if '7584' in str(code):
                rows_7584 += 1
                self.assertIn('(75 - 89)', str(name))
                self.assertEqual(int(min_age), 75)
                self.assertEqual(int(max_age), 99)
        self.assertEqual(rows_7584, 48)

        # 3) Executive Admin imports the 144-plan 2-tab workbook for KZN Branch with +R15 Executive Spread
        upload_file = SimpleUploadedFile(
            'clientele_master.xlsx',
            dl_resp.content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        imp_resp = self.client.post(
            reverse('schemes:import_master_plans'),
            {
                'master_file': upload_file,
                'catalog_scope': 'branch',
                'target_branch': self.branch.pk,
                'spread_type': 'flat',
                'spread_value': '15.00',
                'update_existing': 'on',
                'auto_fix_7584': 'on',
            },
        )
        self.assertEqual(imp_resp.status_code, 302)

        # Verify Member+6 10K (18-64) & Single Member 5K (75-84) rules and 4-tier rates
        cnt_m6 = Plan.objects.get(
            template_code='CNTM61864R10K',
            is_master_template=True,
            master_branch=self.branch,
        )
        self.assertEqual(cnt_m6.underwriter, 'CLIENTELE')
        self.assertEqual(cnt_m6.plan_type_group, 'CLIENTELE MEMBER + 6')
        self.assertEqual(cnt_m6.main_uw_premium, Decimal('143.00'))
        self.assertEqual(cnt_m6.binder_rate, Decimal('158.00'))  # 143 + 15 spread
        self.assertTrue(cnt_m6.spouse_counts_as_extended)
        self.assertEqual(cnt_m6.total_extended_and_spouse_allowed, 6)
        self.assertEqual(cnt_m6.children_allowed, 6)
        self.assertEqual(cnt_m6.spouses_allowed, 1)

        cnt_7584 = Plan.objects.get(
            template_code='CNTSM7584R5K',
            is_master_template=True,
            master_branch=self.branch,
        )
        self.assertEqual(cnt_7584.main_age_from, 75)
        self.assertEqual(cnt_7584.main_age_to, 99)
        self.assertIn('(75 - 89)', cnt_7584.name)

        # 4) Branch Owner downloads the Branch-Safe Rate Sheet — ZERO Net Risk leakage!
        self.client.force_login(self.branch_user)
        b_dl = self.client.get(reverse('schemes:download_branch_rate_sheet'), {'underwriter': 'CLIENTELE'})
        self.assertEqual(b_dl.status_code, 200)
        b_wb = openpyxl.load_workbook(io.BytesIO(b_dl.content))
        b_ws = b_wb['Branch Rate Sheet']
        b_headers = [str(c.value or '') for c in b_ws[1]]
        joined_headers = ' | '.join(b_headers).lower()
        self.assertNotIn('underwriter premium', joined_headers)
        self.assertNotIn('net risk', joined_headers)
        self.assertIn('your branch rate', joined_headers)
        self.assertIn('wholesale rate', joined_headers)
        self.assertIn('retail selling price', joined_headers)

        # Fill in 3 rows: 1 valid (CNTM61864R10K -> WS 180 / Retail 240), 1 underpriced (blocked), 1 Include=NO (skipped)
        edited_rows = 0
        for r in range(2, b_ws.max_row + 1):
            code = str(b_ws.cell(row=r, column=2).value or '').upper()
            if code == 'CNTM61864R10K':
                # Verify Branch Rate cell shows R158.00 (Binder), NOT R143.00 (Net Risk)!
                self.assertEqual(float(b_ws.cell(row=r, column=9).value), 158.0)
                b_ws.cell(row=r, column=10).value = 180.00  # Wholesale
                b_ws.cell(row=r, column=11).value = 240.00  # Retail
                edited_rows += 1
            elif code == 'CNTSM1864R5K':
                # Underpriced: Wholesale 20.00 < Branch Rate 31.00 (16 + 15) -> must be rejected!
                b_ws.cell(row=r, column=10).value = 20.00
                b_ws.cell(row=r, column=11).value = 50.00
                edited_rows += 1
            elif code == 'CNTSM1864R10K':
                b_ws.cell(row=r, column=10).value = 60.00
                b_ws.cell(row=r, column=11).value = 90.00
                b_ws.cell(row=r, column=16).value = 'NO'
                edited_rows += 1
        self.assertEqual(edited_rows, 3)

        out_buf = io.BytesIO()
        b_wb.save(out_buf)
        out_buf.seek(0)

        b_upload = SimpleUploadedFile(
            'branch_sheet_ubuntu.xlsx',
            out_buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        b_imp = self.client.post(
            reverse('schemes:import_branch_rate_sheet'),
            {
                'target_scheme': self.parlour_scheme.pk,
                'branch_sheet_file': b_upload,
                'update_existing': 'on',
            },
        )
        self.assertEqual(b_imp.status_code, 302)

        # Valid plan created under Ubuntu Funeral Parlour with locked Net Risk & Binder + branch Wholesale/Retail
        parlour_plan = Plan.objects.get(scheme=self.parlour_scheme, template_code='CNTM61864R10K')
        self.assertEqual(parlour_plan.main_uw_premium, Decimal('143.00'))  # locked from master
        self.assertEqual(parlour_plan.binder_rate, Decimal('158.00'))      # locked from master
        self.assertEqual(parlour_plan.wholesale_rate, Decimal('180.00'))
        self.assertEqual(parlour_plan.premium, Decimal('240.00'))
        self.assertTrue(parlour_plan.spouse_counts_as_extended)
        self.assertEqual(parlour_plan.total_extended_and_spouse_allowed, 6)

        # Underpriced row & Include=NO row were NOT created
        self.assertFalse(Plan.objects.filter(scheme=self.parlour_scheme, template_code='CNTSM1864R5K').exists())
        self.assertFalse(Plan.objects.filter(scheme=self.parlour_scheme, template_code='CNTSM1864R10K').exists())

    def test_branch_owner_scheme_create_edit_and_list_never_show_no_schemes_found(self):
        self.client.force_login(self.branch_user)

        # 1. Legacy /settings/scheme-setup/ displays branch schemes instead of 'No schemes found'
        legacy_list = self.client.get(reverse('settings:scheme'))
        self.assertEqual(legacy_list.status_code, 200)
        self.assertContains(legacy_list, 'Ubuntu Funeral Parlour')
        self.assertNotContains(legacy_list, 'No schemes found')

        # 2. Creating via schemes:scheme_create saves, redirects to schemes:scheme_list, and renders new scheme
        create_res = self.client.post(
            reverse('schemes:scheme_create'),
            {
                'branch': self.branch.pk,
                'name': 'New KZN Society',
                'prefix': 'NKS',
                'registration_no': 'REG-NKS',
                'fsp_number': 'FSP-NKS',
                'email': 'nks@example.com',
                'phone': '0310002222',
                'account_no': '620009999',
                'account_type': 'Current',
                'active': 'on',
            },
            follow=True,
        )
        self.assertRedirects(create_res, reverse('schemes:scheme_list'))
        self.assertContains(create_res, 'New KZN Society')
        self.assertNotContains(create_res, 'No schemes found')

        created_scheme = Scheme.objects.get(name='New KZN Society')

        # 3. Editing via schemes:scheme_edit saves and redirects to schemes:scheme_list showing updated name
        edit_res = self.client.post(
            reverse('schemes:scheme_edit', args=[created_scheme.pk]),
            {
                'branch': self.branch.pk,
                'name': 'New KZN Society Edited',
                'prefix': 'NKS',
                'registration_no': 'REG-NKS',
                'fsp_number': 'FSP-NKS',
                'email': 'nks@example.com',
                'phone': '0310002222',
                'account_no': '620009999',
                'account_type': 'Current',
                'active': 'on',
            },
            follow=True,
        )
        self.assertRedirects(edit_res, reverse('schemes:scheme_list'))
        self.assertContains(edit_res, 'New KZN Society Edited')

        # 4. Creating via legacy settings:scheme_create also redirects cleanly to schemes:scheme_list
        legacy_create = self.client.post(
            reverse('settings:scheme_create'),
            {
                'branch': self.branch.pk,
                'name': 'Second KZN Parlour',
                'prefix': 'SKP',
                'registration_no': 'REG-SKP',
                'fsp_number': 'FSP-SKP',
                'email': 'skp@example.com',
                'phone': '0310003333',
                'account_no': '620008888',
                'account_type': 'Savings',
                'active': 'on',
            },
            follow=True,
        )
        self.assertRedirects(legacy_create, reverse('schemes:scheme_list'))
        self.assertContains(legacy_create, 'Second KZN Parlour')

    def test_direct_to_scheme_2tab_import_creates_live_sellable_plans(self):
        self.client.force_login(self.admin_user)

        dl_resp = self.client.get(reverse('schemes:download_master_template'), {'mode': 'blank'})
        self.assertEqual(dl_resp.status_code, 200)
        tpl_bytes = dl_resp.content

        # 1. Missing target_scheme with catalog_scope='scheme' creates 0 plans and warns clearly
        missing_scheme_file = SimpleUploadedFile(
            'direct_scheme_missing.xlsx',
            tpl_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        missing_resp = self.client.post(
            reverse('schemes:import_master_plans'),
            {
                'master_file': missing_scheme_file,
                'catalog_scope': 'scheme',
                'target_scheme': '',
                'update_existing': 'on',
            },
            follow=True,
        )
        self.assertRedirects(missing_resp, reverse('schemes:plan_catalog'))
        self.assertContains(missing_resp, 'Please select a Target Scheme')
        self.assertEqual(Plan.objects.filter(scheme=self.parlour_scheme, is_master_template=False).count(), 0)

        # 2. Importing with catalog_scope='scheme' & target_scheme imports live sellable plans directly
        upload_1 = SimpleUploadedFile(
            'direct_scheme_1.xlsx',
            tpl_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        ok_resp = self.client.post(
            reverse('schemes:import_master_plans'),
            {
                'master_file': upload_1,
                'catalog_scope': 'scheme',
                'target_scheme': self.parlour_scheme.pk,
                'update_existing': 'on',
            },
            follow=True,
        )
        self.assertRedirects(ok_resp, reverse('schemes:plan_catalog'))
        self.assertContains(ok_resp, f'Imported into Scheme &quot;{self.parlour_scheme.name}&quot;')

        live_plans = Plan.objects.filter(scheme=self.parlour_scheme, is_master_template=False)
        self.assertEqual(live_plans.count(), 2)
        for lp in live_plans:
            self.assertFalse(lp.is_master_template)
            self.assertFalse(lp.is_wholesale)
            self.assertTrue(lp.is_active)
            self.assertEqual(lp.catalog_scope, 'branch')
            self.assertEqual(lp.master_branch_id, self.branch.pk)

        fam_plan = live_plans.get(template_code='UWFAM1864R10K')
        self.assertEqual(fam_plan.spouses_allowed, 1)
        self.assertEqual(fam_plan.children_allowed, 6)
        self.assertEqual(fam_plan.extended_allowed, 0)
        self.assertEqual(fam_plan.main_age_from, 18)
        self.assertEqual(fam_plan.main_age_to, 64)

        m6_plan = live_plans.get(template_code='UWM67584R10K')
        self.assertEqual(m6_plan.spouses_allowed, 1)
        self.assertEqual(m6_plan.children_allowed, 6)
        self.assertEqual(m6_plan.extended_allowed, 6)
        self.assertTrue(m6_plan.spouse_counts_as_extended)
        self.assertEqual(m6_plan.total_extended_and_spouse_allowed, 6)
        self.assertEqual(m6_plan.main_age_from, 75)
        self.assertEqual(m6_plan.main_age_to, 99)

        # 3. Re-importing same workbook with update_existing='on' updates in place (no duplicate plans)
        upload_2 = SimpleUploadedFile(
            'direct_scheme_2.xlsx',
            tpl_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        reimp_resp = self.client.post(
            reverse('schemes:import_master_plans'),
            {
                'master_file': upload_2,
                'catalog_scope': 'scheme',
                'target_scheme': self.parlour_scheme.pk,
                'update_existing': 'on',
            },
            follow=True,
        )
        self.assertRedirects(reimp_resp, reverse('schemes:plan_catalog'))
        self.assertContains(reimp_resp, '2 updated')
        self.assertEqual(Plan.objects.filter(scheme=self.parlour_scheme, is_master_template=False).count(), 2)

    def test_plan_creator_actions_preserve_scheme_filter_and_bulk_delete(self):
        from datetime import date
        from members.models import Member, Policy

        self.client.force_login(self.branch_user)

        p1 = Plan.objects.create(
            scheme=self.parlour_scheme, name='Test Plan A', template_code='TPA01',
            premium=Decimal('100.00'), main_premium=Decimal('100.00'), main_cover=Decimal('10000.00'), is_active=True,
        )
        p2 = Plan.objects.create(
            scheme=self.parlour_scheme, name='Test Plan B', template_code='TPB02',
            premium=Decimal('120.00'), main_premium=Decimal('120.00'), main_cover=Decimal('12000.00'), is_active=True,
        )
        p3 = Plan.objects.create(
            scheme=self.parlour_scheme, name='Test Plan C Protected', template_code='TPC03',
            premium=Decimal('150.00'), main_premium=Decimal('150.00'), main_cover=Decimal('15000.00'), is_active=True,
        )
        member = Member.objects.create(
            first_name='Sipho', last_name='Dlamini', id_number='9001015009086',
            gender='Male', date_of_birth=date(1990, 1, 1), phone_number='0821234567',
        )
        Policy.objects.create(
            member=member, scheme=self.parlour_scheme, plan=p3,
            policy_number='PROT001', membership_number='PROT001',
            premium_amount=Decimal('150.00'), cover_amount=Decimal('15000.00'),
        )

        # 1. Single delete redirects back to the exact same scheme + search query + page
        del_resp = self.client.get(
            f"{reverse('settings:plan_delete', args=[p1.pk])}?scheme={self.parlour_scheme.pk}&q=Test&page=2"
        )
        self.assertEqual(del_resp.status_code, 302)
        self.assertIn(f"scheme={self.parlour_scheme.pk}", del_resp.url)
        self.assertIn('q=Test', del_resp.url)
        self.assertFalse(Plan.objects.filter(pk=p1.pk).exists())

        # 2. Protected plan delete catches ProtectedError gracefully instead of 500, and keeps scheme filter
        prot_resp = self.client.get(
            f"{reverse('settings:plan_delete', args=[p3.pk])}?scheme={self.parlour_scheme.pk}",
            follow=True,
        )
        self.assertEqual(prot_resp.status_code, 200)
        self.assertContains(prot_resp, 'linked to existing policies')
        self.assertTrue(Plan.objects.filter(pk=p3.pk).exists())

        # 3. Deactivate & clone preserve scheme filter
        deact_resp = self.client.get(
            f"{reverse('settings:plan_deactivate', args=[p2.pk])}?scheme={self.parlour_scheme.pk}"
        )
        self.assertRedirects(deact_resp, f"{reverse('settings:plan')}?scheme={self.parlour_scheme.pk}")
        p2.refresh_from_db()
        self.assertFalse(p2.is_active)

        clone_resp = self.client.get(
            f"{reverse('settings:plan_clone', args=[p2.pk])}?scheme={self.parlour_scheme.pk}"
        )
        self.assertRedirects(clone_resp, f"{reverse('settings:plan')}?scheme={self.parlour_scheme.pk}")
        cloned = Plan.objects.get(scheme=self.parlour_scheme, name='Copy of Test Plan B')

        # 4. Bulk delete removes p2 + cloned while skipping protected p3 and staying on the selected scheme
        bulk_resp = self.client.post(
            reverse('settings:plan_bulk_delete'),
            {
                'scheme': str(self.parlour_scheme.pk),
                'q': 'Test',
                'plan_ids': [str(p2.pk), str(cloned.pk), str(p3.pk)],
            },
            follow=True,
        )
        self.assertEqual(bulk_resp.status_code, 200)
        self.assertContains(bulk_resp, '2 plan(s) permanently deleted')
        self.assertContains(bulk_resp, 'Skipped 1 plan(s) linked to existing policies')
        self.assertFalse(Plan.objects.filter(pk=p2.pk).exists())
        self.assertFalse(Plan.objects.filter(pk=cloned.pk).exists())
        self.assertTrue(Plan.objects.filter(pk=p3.pk).exists())

        # 5. Out-of-range page never 404s after deleting items
        clamped_page = self.client.get(f"{reverse('settings:plan')}?scheme={self.parlour_scheme.pk}&page=99")
        self.assertEqual(clamped_page.status_code, 200)

    def test_rma_single_sheet_import_with_extended_addon_rows_and_statutory_child_scale(self):
        from schemes.services_plan_excel import import_executive_master_workbook

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Policy Fields'
        ws.append([
            'Plan Type',
            'Policy Type Name',
            'Policy Type Code',
            'Underwriter Premium',
            'Monthly Premium',
            'Joining Fee',
            'Waiting Period (months)',
            'Maximum Members',
            'Payout Type',
            'Underwritter Cover Amount',
            'Cover Amount',
            'Policy Holder Minimum Age',
            'Policy Holder Maximum Age',
            'Dependent Minimum Age',
            'Dependent Holder Maximum Age',
            'Underwriter',
            'Enable for Extended Members',
            'Enable for Online Applications',
            'Lapse Period',
        ])

        # Extended add-on rows (5 age bands x 5 covers = 25 rows), including Row 2 typo (18/64 instead of 0/17)
        covers = [
            ('R10k', 10000),
            ('R15k', 15000),
            ('R20k', 20000),
            ('R25k', 25000),
            ('R30k', 30000),
        ]
        ext_bands = [
            ('0  - 17', '017', 0, 17, [(8, 11), (11, 15), (15, 21), (19, 27), (23, 32)]),
            ('18 - 64', '1864', 18, 64, [(42, 59), (63, 88), (83, 116), (104, 146), (125, 175)]),
            ('65 - 74', '6574', 65, 74, [(114, 160), (170, 238), (227, 318), (284, 398), (341, 477)]),
            ('75 - 80', '7580', 75, 80, [(259, 363), (389, 545), (518, 725), (648, 907), (778, 1089)]),
            ('81 - 85', '8185', 81, 85, [(408, 571), (612, 857), (816, 1142), (1020, 1428), (1224, 1714)]),
        ]
        for band_label, band_code, a_from, a_to, rates in ext_bands:
            for idx, (c_code, c_amt) in enumerate(covers):
                uw_p, ret_p = rates[idx]
                row_min = 18 if (band_code == '017' and c_code == 'R10k') else a_from
                row_max = 64 if (band_code == '017' and c_code == 'R10k') else a_to
                ws.append([
                    'RMA3 EXTENDED MEMBERS',
                    f'RMA3 EXTENDED MEMBER ({band_label}) R{c_amt:,}'.replace(',', ' '),
                    f'RMA3EXT{band_code}{c_code}',
                    uw_p,
                    ret_p,
                    0, 3, 1, 'STANDARD', c_amt, c_amt,
                    row_min, row_max, 0, 0,
                    'RAND MUTUAL ASSURANCE', 'YES', 'YES', 2,
                ])

        # Base plans (R15k & R50k across Family, Single Parent, Member & Spouse, Single)
        base_specs = [
            ('RMA3 SINGLE MEMBERS', 'RMA3 SINGLE MEMBER - (18 - 64) - R15 000', 'RMA3SM1864R15K', 52, 83, 1, 15000, 0, 0),
            ('RMA3 SINGLE PARENT', 'RMA3 SINGLE PARENT PLAN - (18 - 64) - R15 000', 'RMA3SP1864R15K', 78, 119, 7, 15000, 0, 21),
            ('RMA3 MEMBER & SPOUSE', 'RMA3 MEMBER & SPOUSE PLAN - (18 - 64) - R50 000', 'RMA3MS1864R50K', 276, 396, 2, 50000, 18, 84),
            ('RMA3 FAMILY', 'RMA3 FAMILY PLAN - (18 - 64) - R15 000', 'RMA3FAM1864R15K', 124, 184, 8, 15000, 0, 84),
            ('RMA3 FAMILY', 'RMA3 FAMILY PLAN - (18 - 64) - R50 000', 'RMA3FAM1864R50K', 413, 588, 8, 50000, 0, 84),
        ]
        for grp, name, code, uw_p, ret_p, max_m, cov, dep_min, dep_max in base_specs:
            ws.append([
                grp, name, code, uw_p, ret_p,
                0, 3, max_m, 'STANDARD', cov, cov,
                18, 64, dep_min, dep_max,
                'RAND MUTUAL ASSURANCE', 'NO', 'YES', 2,
            ])

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        res1 = import_executive_master_workbook(
            buf,
            target_scheme=self.parlour_scheme,
            direct_to_scheme=True,
            update_existing=True,
            user=self.admin_user,
        )
        self.assertEqual(res1['created'], 5)
        self.assertEqual(res1['extended_addon_rows'], 25)
        self.assertEqual(res1['errors'], [])

        # Extended rows are NOT created as standalone main-member plans
        self.assertFalse(Plan.objects.filter(scheme=self.parlour_scheme, template_code__startswith='RMA3EXT').exists())

        fam50 = Plan.objects.get(scheme=self.parlour_scheme, template_code='RMA3FAM1864R50K')
        self.assertEqual(fam50.policy_type, 'cash')
        self.assertEqual(fam50.spouses_allowed, 1)
        self.assertEqual(fam50.children_allowed, 6)
        self.assertEqual(fam50.extended_allowed, 8)
        self.assertEqual(fam50.dependent_max_age, 85)

        # R50k Family gets all 25 extended tiers (5 age bands x R10k..R30k)
        ext_50 = PlanMemberTier.objects.filter(plan=fam50, user_type__in=['Extended', 'Extended Child'])
        self.assertEqual(ext_50.count(), 25)
        # Row 2 (0 - 17) typo auto-corrected from 18-64 to 0-17 Extended Child
        row2_tier = ext_50.get(user_type='Extended Child', cover=Decimal('10000.00'))
        self.assertEqual(row2_tier.age_from, 0)
        self.assertEqual(row2_tier.age_to, 17)
        self.assertEqual(row2_tier.underwriter_premium, Decimal('8.00'))
        self.assertEqual(row2_tier.premium, Decimal('11.00'))

        # Statutory SA child scale (12.5% / 25% / 50% / 100% of R50k)
        child_50 = {
            (t.age_from, t.age_to): (t.cover, t.premium)
            for t in PlanMemberTier.objects.filter(plan=fam50, user_type='Child')
        }
        self.assertEqual(child_50[(0, 0)], (Decimal('6250.00'), Decimal('0.00')))
        self.assertEqual(child_50[(1, 5)], (Decimal('12500.00'), Decimal('0.00')))
        self.assertEqual(child_50[(6, 13)], (Decimal('25000.00'), Decimal('0.00')))
        self.assertEqual(child_50[(14, 21)], (Decimal('50000.00'), Decimal('0.00')))

        # R15k Family caps extended tiers at main cover (R10k & R15k across 5 age bands = 10 tiers)
        fam15 = Plan.objects.get(scheme=self.parlour_scheme, template_code='RMA3FAM1864R15K')
        ext_15 = PlanMemberTier.objects.filter(plan=fam15, user_type__in=['Extended', 'Extended Child'])
        self.assertEqual(ext_15.count(), 10)
        self.assertFalse(ext_15.filter(cover__gt=Decimal('15000.00')).exists())

        # Re-importing updates cleanly without duplicating PlanMemberTier rows
        buf.seek(0)
        res2 = import_executive_master_workbook(
            buf,
            target_scheme=self.parlour_scheme,
            direct_to_scheme=True,
            update_existing=True,
            user=self.admin_user,
        )
        self.assertEqual(res2['updated'], 5)
        self.assertEqual(PlanMemberTier.objects.filter(plan=fam50, user_type__in=['Extended', 'Extended Child']).count(), 25)
        self.assertEqual(PlanMemberTier.objects.filter(plan=fam15, user_type__in=['Extended', 'Extended Child']).count(), 10)

    def test_plan_catalog_grouping_underwriter_tabs_and_bulk_pull_with_isolation(self):
        second_master = Plan.objects.create(
            name='Second KZN Clientele Single 10K',
            plan_type_group='CLIENTELE SINGLE MEMBER',
            template_code='CNT_SGL_10K',
            is_master_template=True,
            is_wholesale=True,
            catalog_scope='branch',
            master_branch=self.branch,
            underwriter='CLIENTELE',
            policy_type='service',
            scheme=self.master_plan.scheme,
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('30.00'),
            binder_rate=Decimal('40.00'),
            wholesale_rate=Decimal('55.00'),
            premium=Decimal('90.00'),
            main_premium=Decimal('90.00'),
            is_active=True,
        )

        # Other branch master plan must be blocked from cross-branch bulk pull
        other_branch = Branch.objects.create(name='Limpopo Branch', code='LP01', bank=self.branch.bank)
        other_wholesale = Scheme.objects.create(
            branch=other_branch,
            name='LP Wholesale Hub',
            prefix='LPWH',
            registration_no='REG-LP',
            fsp_number='FSP-LP',
            email='lp@example.com',
            phone='0150001111',
            debit_order_no='DO-LP',
            account_no='62000999',
        )
        other_master = Plan.objects.create(
            name='Limpopo Secret Plan',
            plan_type_group='RMA FAMILY',
            template_code='LP_SEC_10K',
            is_master_template=True,
            is_wholesale=True,
            catalog_scope='branch',
            master_branch=other_branch,
            underwriter='RMA',
            policy_type='cash',
            scheme=other_wholesale,
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('45.00'),
            binder_rate=Decimal('60.00'),
            wholesale_rate=Decimal('75.00'),
            premium=Decimal('110.00'),
            main_premium=Decimal('110.00'),
            is_active=True,
        )

        # 1. Branch Owner gets grouped catalog, underwriter tabs, and NEVER sees Net Risk
        self.client.force_login(self.branch_user)
        resp = self.client.get(reverse('schemes:plan_catalog'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['view_mode'], 'master')
        self.assertGreaterEqual(len(resp.context['grouped_catalog']), 2)
        self.assertTrue(any(tab['name'] == 'CLIENTELE' for tab in resp.context['underwriter_tabs']))
        html = resp.content.decode('utf-8')
        self.assertIn('Bulk Pull', html)
        self.assertIn('Show Cost Breakdown', html)
        self.assertIn('toggleSelectAll()', html)
        self.assertIn('allPlanIds:', html)
        self.assertNotIn('bg-slate-200 px-2 py-0.5 text-[11px] font-bold text-slate-800', html)
        self.assertNotIn('Net Risk', html)

        # 2. Bulk pull clones multiple plans into Ubuntu Parlour Scheme in one POST
        bulk_resp = self.client.post(
            reverse('schemes:bulk_pull_plans_to_scheme'),
            {
                'target_scheme': self.parlour_scheme.pk,
                'plan_ids': [self.master_plan.pk, second_master.pk],
                'skip_existing': 'on',
            },
        )
        self.assertEqual(bulk_resp.status_code, 302)
        self.assertTrue(Plan.objects.filter(scheme=self.parlour_scheme, template_code='GR-FAM-10K').exists())
        self.assertTrue(Plan.objects.filter(scheme=self.parlour_scheme, template_code='CNT_SGL_10K').exists())

        # 3. Repeating bulk pull skips existing plans without error or duplicate creation
        count_before = Plan.objects.filter(scheme=self.parlour_scheme).count()
        repeat_resp = self.client.post(
            reverse('schemes:bulk_pull_plans_to_scheme'),
            {
                'target_scheme': self.parlour_scheme.pk,
                'plan_ids_csv': f'{self.master_plan.pk},{second_master.pk}',
                'skip_existing': 'on',
            },
            follow=True,
        )
        self.assertEqual(repeat_resp.status_code, 200)
        self.assertEqual(Plan.objects.filter(scheme=self.parlour_scheme).count(), count_before)

        # 4. Target scheme preview marks already-pulled plans with In <Scheme> badge
        target_view = self.client.get(
            reverse('schemes:plan_catalog'),
            {'target_scheme': str(self.parlour_scheme.pk)},
        )
        self.assertContains(target_view, f'In {self.parlour_scheme.name}')

        # 5. Cross-branch bulk pull is denied (403)
        forbidden_bulk = self.client.post(
            reverse('schemes:bulk_pull_plans_to_scheme'),
            {
                'target_scheme': self.parlour_scheme.pk,
                'plan_ids': [other_master.pk],
            },
        )
        self.assertEqual(forbidden_bulk.status_code, 403)

        # 6. Executive Administrator CAN bulk-pull a branch-scoped plan across branches
        self.client.force_login(self.admin_user)
        admin_bulk = self.client.post(
            reverse('schemes:bulk_pull_plans_to_scheme'),
            {
                'target_scheme': self.parlour_scheme.pk,
                'plan_ids': [other_master.pk],
                'skip_existing': 'on',
            },
        )
        self.assertEqual(admin_bulk.status_code, 302)
        cloned = Plan.objects.filter(scheme=self.parlour_scheme, template_code='LP_SEC_10K').first()
        self.assertIsNotNone(cloned)
        self.assertEqual(cloned.master_branch_id, self.parlour_scheme.branch_id)

    def test_retail_pricing_toggle_diy_and_active_visibility_with_permissions(self):
        pulled = pull_plan_from_code(
            plan_code='GR-FAM-10K',
            target_scheme=self.parlour_scheme,
            master_plan_id=self.master_plan.pk,
            underwriter='Guardrisk',
            user=self.branch_user,
        )
        self.assertTrue(pulled.is_active)
        self.assertTrue(pulled.is_diy_visible)

        toggle_url = reverse('schemes:toggle_plan_visibility', args=[self.parlour_scheme.pk, pulled.pk])

        # 1. Read-only / unrelated user is forbidden (403)
        other_user = User.objects.create_user(username='other_scheme_mgr', password='Password123!')
        other_user.groups.add(self.scheme_group)
        self.client.force_login(other_user)
        self.assertEqual(self.client.post(toggle_url, {'toggle_field': 'is_diy_visible'}).status_code, 403)

        # 2. Assigned Scheme Manager can hide plan from DIY (remains Active for staff)
        self.client.force_login(self.scheme_user)
        r1 = self.client.post(toggle_url, {'toggle_field': 'is_diy_visible'})
        self.assertEqual(r1.status_code, 302)
        pulled.refresh_from_db()
        self.assertFalse(pulled.is_diy_visible)
        self.assertTrue(pulled.is_active)

        # 3. Assigned Scheme Manager can deactivate plan, and it stays visible in Retail Pricing so it can be re-enabled
        r2 = self.client.post(toggle_url, {'toggle_field': 'is_active'})
        self.assertEqual(r2.status_code, 302)
        pulled.refresh_from_db()
        self.assertFalse(pulled.is_active)

        ws = self.client.get(reverse('schemes:retail_pricing_scheme', args=[self.parlour_scheme.pk]))
        self.assertEqual(ws.status_code, 200)
        ws_html = ws.content.decode('utf-8')
        self.assertIn(pulled.name, ws_html)
        self.assertIn('Reactivate', ws_html)
        self.assertIn('Show on DIY', ws_html)
        self.assertNotIn('Net Risk', ws_html)
        self.assertNotIn('Binder Rate', ws_html)

    def test_bespoke_scheme_products_template_download_and_import_and_sync(self):
        from schemes.services_plan_catalog import sync_plan_rules_from_master

        cnt_master = Plan.objects.create(
            name='CNT FAMILY PLAN - (18 - 64) - R30 000',
            plan_type_group='CLIENTELE FAMILY',
            template_code='CNTFAM1864R30K',
            is_master_template=True,
            catalog_scope='branch',
            master_branch=self.branch,
            scheme=self.hq_scheme,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal('180.00'),
            main_premium=Decimal('180.00'),
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('95.00'),
            binder_rate=Decimal('110.00'),
            waiting_period=6,
            lapse_period=2,
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=0,
        )
        PlanMemberTier.objects.create(
            plan=cnt_master,
            user_type='Spouse',
            age_from=18,
            age_to=64,
            cover=Decimal('30000.00'),
            premium=Decimal('0.00'),
            underwriter_cover=Decimal('30000.00'),
            underwriter_premium=Decimal('0.00'),
            binder_rate=Decimal('0.00'),
        )
        rma_master = Plan.objects.create(
            name='RMA SINGLE MEMBER - (18 - 64) - R20 000',
            plan_type_group='RMA SINGLE',
            template_code='RMASM1864R20K',
            is_master_template=True,
            catalog_scope='branch',
            master_branch=self.branch,
            scheme=self.hq_scheme,
            underwriter='RMA',
            policy_type='cash',
            premium=Decimal('120.00'),
            main_premium=Decimal('120.00'),
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('60.00'),
            binder_rate=Decimal('75.00'),
            waiting_period=6,
            lapse_period=2,
        )

        # 1. Branch Owner downloads 3-tab Bespoke Products Template with ZERO Net Risk leakage
        self.client.force_login(self.branch_user)
        dl_resp = self.client.get(reverse('schemes:download_bespoke_products_template'))
        self.assertEqual(dl_resp.status_code, 200)
        wb_dl = openpyxl.load_workbook(io.BytesIO(dl_resp.content))
        self.assertEqual(wb_dl.sheetnames, ['Bespoke Products', 'Master Code Reference', 'Instructions'])

        ws_ref = wb_dl['Master Code Reference']
        ref_headers = [ws_ref.cell(row=1, column=c).value for c in range(1, ws_ref.max_column + 1)]
        self.assertNotIn('Underwriter Premium', ref_headers)
        self.assertNotIn('Net Risk Rate', ref_headers)
        ref_codes = [ws_ref.cell(row=r, column=2).value for r in range(2, ws_ref.max_row + 1)]
        self.assertIn('CNTFAM1864R30K', ref_codes)
        self.assertIn('RMASM1864R20K', ref_codes)

        # 2. Upload 2 bespoke Service products sharing the SAME Clientele code + 1 RMA product + 1 invalid ClientCover > UW Cover row
        wb_up = openpyxl.Workbook()
        ws_up = wb_up.active
        ws_up.title = 'Bespoke Products'
        ws_up.append([
            'Master Product Code*', 'Underwriter', 'Bespoke Product Name*', 'Policy Type (Service/Cash)*',
            'Client Cover Amount*', 'Cash Payout (Optional)', 'Wholesale Rate (Scheme Cost)',
            'Retail Selling Price*', 'Joining Fee', 'Admin Fee', 'Scheme Fee', 'Agent Commission',
            'Service Benefits / Description', 'Include (YES/NO)',
        ])
        ws_up.append([
            'CNTFAM1864R30K', 'Clientele', 'Ubuntu Silver Service Plan', 'Service',
            15000, 2000, 125, 195, 50, 10, 5, 15, 'Silver coffin + hearse + family car', 'YES',
        ])
        ws_up.append([
            'CNTFAM1864R30K', 'Clientele', 'Ubuntu Bronze Service Plan', 'Service',
            10000, 1000, 115, 165, 50, 10, 5, 10, 'Standard coffin + hearse service', 'YES',
        ])
        ws_up.append([
            'RMASM1864R20K', 'RMA', 'Ubuntu Dignity Service', 'Service',
            12000, 0, 85, 130, 0, 0, 0, 0, 'RMA-backed bespoke funeral service', 'YES',
        ])
        ws_up.append([
            'CNTFAM1864R30K', 'Clientele', 'Invalid Overcover Service', 'Service',
            45000, 0, 125, 195, 0, 0, 0, 0, 'Should fail validation', 'YES',
        ])
        buf = io.BytesIO()
        wb_up.save(buf)
        buf.seek(0)

        upload = SimpleUploadedFile(
            'bespoke_products.xlsx',
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        up_resp = self.client.post(
            reverse('schemes:import_bespoke_products'),
            {
                'target_scheme': self.parlour_scheme.pk,
                'bespoke_sheet_file': upload,
                'update_existing': 'on',
            },
            follow=True,
        )
        self.assertEqual(up_resp.status_code, 200)
        page_text = up_resp.content.decode('utf-8')
        self.assertIn('3 plan(s) created', page_text)
        self.assertIn('cannot exceed Master Underwriting Cover', page_text)

        self.assertFalse(Plan.objects.filter(scheme=self.parlour_scheme, name='Invalid Overcover Service').exists())

        silver = Plan.objects.get(scheme=self.parlour_scheme, name='Ubuntu Silver Service Plan')
        bronze = Plan.objects.get(scheme=self.parlour_scheme, name='Ubuntu Bronze Service Plan')
        dignity = Plan.objects.get(scheme=self.parlour_scheme, name='Ubuntu Dignity Service')

        self.assertEqual(silver.master_plan_id, cnt_master.pk)
        self.assertEqual(bronze.master_plan_id, cnt_master.pk)
        self.assertEqual(dignity.master_plan_id, rma_master.pk)

        self.assertEqual(silver.policy_type, 'service')
        self.assertEqual(silver.main_cover, Decimal('15000.00'))
        self.assertEqual(silver.main_uw_cover, Decimal('30000.00'))
        self.assertEqual(silver.main_uw_premium, Decimal('95.00'))
        self.assertEqual(silver.binder_rate, Decimal('110.00'))
        self.assertEqual(silver.wholesale_rate, Decimal('125.00'))
        self.assertEqual(silver.premium, Decimal('195.00'))
        self.assertEqual(silver.insurer_plan_name, 'CNT FAMILY PLAN - (18 - 64) - R30 000')
        self.assertEqual(silver.insurer_plan_code, 'CNTFAM1864R30K')
        self.assertEqual(silver.insurer_uw_cover, Decimal('30000.00'))
        self.assertTrue(silver.is_bespoke_linked)

        # Cloned Spouse tier caps client cover to R15k while keeping R30k UW cover
        sp_tier = PlanMemberTier.objects.get(plan=silver, user_type='Spouse')
        self.assertEqual(sp_tier.cover, Decimal('15000.00'))
        self.assertEqual(sp_tier.underwriter_cover, Decimal('30000.00'))

        # 3. Syncing rules from Master updates waiting_period without overwriting bespoke name/service/client cover
        cnt_master.waiting_period = 3
        cnt_master.save()
        sync_plan_rules_from_master(silver, sync_tiers=True, user=self.branch_user)
        silver.refresh_from_db()
        sp_tier.refresh_from_db()
        self.assertEqual(silver.waiting_period, 3)
        self.assertEqual(silver.name, 'Ubuntu Silver Service Plan')
        self.assertEqual(silver.policy_type, 'service')
        self.assertEqual(silver.main_cover, Decimal('15000.00'))
        self.assertEqual(silver.main_uw_cover, Decimal('30000.00'))
        self.assertEqual(sp_tier.cover, Decimal('15000.00'))
        self.assertEqual(sp_tier.underwriter_cover, Decimal('30000.00'))

    def test_default_policy_type_is_cash_and_explicit_service_supported(self):
        from importlib import import_module
        from django.apps import apps
        from schemes.services_plan_excel import (
            build_executive_master_template_workbook,
            import_executive_master_workbook,
        )

        # 1. Creating a Plan without specifying policy_type defaults to 'cash'
        default_plan = Plan.objects.create(
            name='Default Payout Cash Plan',
            scheme=self.parlour_scheme,
            premium=Decimal('120.00'),
            main_premium=Decimal('120.00'),
            main_cover=Decimal('15000.00'),
        )
        self.assertEqual(default_plan.policy_type, 'cash')

        # 2. Executive Master templates emit 'CASH' in Payout Type column
        for mode in ('clientele', 'blank'):
            wb = build_executive_master_template_workbook(mode=mode)
            ws = wb['Policy Fields']
            headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
            payout_idx = headers.index('Payout Type') + 1
            self.assertEqual(ws.cell(row=2, column=payout_idx).value, 'CASH')

        # 3. Executive Master import maps blank/'STANDARD'/'CASH' to 'cash' and explicit 'SERVICE' to 'service'
        wb_in = openpyxl.Workbook()
        ws_in = wb_in.active
        ws_in.title = 'Policy Fields'
        ws_in.append([
            'Plan Type', 'Policy Type Name', 'Policy Type Code',
            'Underwriter Premium', 'Monthly Premium', 'Joining Fee',
            'Waiting Period (months)', 'Maximum Members', 'Payout Type',
            'Underwriter Cover Amount', 'Cover Amount',
            'Policy Holder Minimum Age', 'Policy Holder Maximum Age',
            'Dependent Minimum Age', 'Dependent Holder Maximum Age',
            'Underwriter', 'Enable for Online Applications', 'Lapse Period',
        ])
        ws_in.append([
            'SINGLE MEMBERS', 'Standard Cash Plan', 'STD_CASH_01',
            50, 90, 0, 6, 1, 'STANDARD', 10000, 10000, 18, 64, 0, 0, 'CLIENTELE', 'YES', 2,
        ])
        ws_in.append([
            'SINGLE MEMBERS', 'Blank Cash Plan', 'BLK_CASH_02',
            50, 90, 0, 6, 1, '', 10000, 10000, 18, 64, 0, 0, 'CLIENTELE', 'YES', 2,
        ])
        ws_in.append([
            'SINGLE MEMBERS', 'Explicit Cash Plan', 'EXP_CASH_03',
            50, 90, 0, 6, 1, 'CASH', 10000, 10000, 18, 64, 0, 0, 'CLIENTELE', 'YES', 2,
        ])
        ws_in.append([
            'SINGLE MEMBERS', 'Explicit Service Plan', 'EXP_SERV_04',
            50, 90, 0, 6, 1, 'SERVICE', 10000, 10000, 18, 64, 0, 0, 'CLIENTELE', 'YES', 2,
        ])
        buf = io.BytesIO()
        wb_in.save(buf)
        buf.seek(0)

        res = import_executive_master_workbook(
            buf,
            target_scheme=self.parlour_scheme,
            direct_to_scheme=True,
            update_existing=True,
            user=self.admin_user,
        )
        self.assertEqual(res['errors'], [])
        self.assertEqual(Plan.objects.get(scheme=self.parlour_scheme, template_code='STD_CASH_01').policy_type, 'cash')
        self.assertEqual(Plan.objects.get(scheme=self.parlour_scheme, template_code='BLK_CASH_02').policy_type, 'cash')
        self.assertEqual(Plan.objects.get(scheme=self.parlour_scheme, template_code='EXP_CASH_03').policy_type, 'cash')
        self.assertEqual(Plan.objects.get(scheme=self.parlour_scheme, template_code='EXP_SERV_04').policy_type, 'service')

        # 4. Migration 0024 data helper converts existing 'service' plans to 'cash'
        mig_mod = import_module('schemes.migrations.0024_plan_policy_type_cash_default')
        mig_mod.convert_existing_plans_to_cash(apps, None)
        self.assertEqual(
            Plan.objects.get(scheme=self.parlour_scheme, template_code='EXP_SERV_04').policy_type,
            'cash',
        )
