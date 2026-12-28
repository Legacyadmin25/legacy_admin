from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from audit.models import AuditLog
from branches.models import Bank, Branch
from schemes.models import Plan, RetailMarkupRequest, Scheme

User = get_user_model()


class RetailMarkupRequestTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch_a = Branch.objects.create(name='Branch Alpha', code='ALP', bank=self.bank)
        self.branch_b = Branch.objects.create(name='Branch Beta', code='BET', bank=self.bank)

        self.scheme_a = Scheme.objects.create(
            branch=self.branch_a,
            name='Parlour Alpha',
            prefix='ALP',
            registration_no='REG-A',
            fsp_number='FSP-A',
            email='alpha@example.com',
            phone='0110000001',
            debit_order_no='DO-A',
            account_no='1000001',
        )
        self.scheme_b = Scheme.objects.create(
            branch=self.branch_b,
            name='Parlour Beta',
            prefix='BET',
            registration_no='REG-B',
            fsp_number='FSP-B',
            email='beta@example.com',
            phone='0110000002',
            debit_order_no='DO-B',
            account_no='1000002',
        )

        # 4-tier ladder: Net Risk 60 -> Binder 80 -> Wholesale 100 -> Retail 150
        self.plan_a = Plan.objects.create(
            scheme=self.scheme_a,
            name='Gold Family',
            premium=Decimal('150.00'),
            main_premium=Decimal('150.00'),
            main_uw_premium=Decimal('60.00'),
            binder_rate=Decimal('80.00'),
            wholesale_rate=Decimal('100.00'),
            underwriter='Guardrisk',
            is_active=True,
        )
        self.plan_b = Plan.objects.create(
            scheme=self.scheme_b,
            name='Silver Family',
            premium=Decimal('140.00'),
            main_premium=Decimal('140.00'),
            main_uw_premium=Decimal('55.00'),
            binder_rate=Decimal('75.00'),
            wholesale_rate=Decimal('95.00'),
            underwriter='Guardrisk',
            is_active=True,
        )

        self.grp_branch, _ = Group.objects.get_or_create(name='Branch Owner')
        self.grp_scheme, _ = Group.objects.get_or_create(name='Scheme Manager')
        self.grp_auditor, _ = Group.objects.get_or_create(name='Compliance Auditor')

        self.branch_owner_a = User.objects.create_user(
            username='bo_alpha', password='Password123!', branch=self.branch_a
        )
        self.branch_owner_a.groups.add(self.grp_branch)

        self.branch_owner_b = User.objects.create_user(
            username='bo_beta', password='Password123!', branch=self.branch_b
        )
        self.branch_owner_b.groups.add(self.grp_branch)

        self.scheme_mgr_a = User.objects.create_user(
            username='sm_alpha', password='Password123!'
        )
        self.scheme_mgr_a.groups.add(self.grp_scheme)
        self.scheme_mgr_a.assigned_schemes.add(self.scheme_a)

        self.auditor = User.objects.create_user(
            username='auditor_ro', password='Password123!'
        )
        self.auditor.groups.add(self.grp_auditor)

    def test_default_auto_approve_above_wholesale_and_warn_below_wholesale(self):
        # Default is now auto-approve for all schemes
        self.assertTrue(self.scheme_a.allow_direct_retail_pricing)
        self.client.force_login(self.scheme_mgr_a)
        submit_url = reverse('schemes:request_retail_markup', args=[self.scheme_a.pk, self.plan_a.pk])

        # Below wholesale (R90 < R100) shows warning to amend and does NOT save
        bad_resp = self.client.post(
            submit_url,
            {'requested_retail_rate': '90.00', 'reason': 'Too low'},
            follow=True,
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, 'Warning:')
        self.assertContains(bad_resp, 'amend')
        self.plan_a.refresh_from_db()
        self.assertEqual(self.plan_a.premium, Decimal('150.00'))
        self.assertEqual(RetailMarkupRequest.objects.count(), 0)

        # At or above wholesale (R175 >= R100) is auto-approved immediately
        ok_resp = self.client.post(
            submit_url,
            {'requested_retail_rate': '175.00', 'reason': '2026 local pricing adjustment'},
            follow=True,
        )
        self.assertEqual(ok_resp.status_code, 200)
        self.assertContains(ok_resp, 'Auto-approved')
        self.plan_a.refresh_from_db()
        self.assertEqual(self.plan_a.premium, Decimal('175.00'))
        self.assertEqual(self.plan_a.main_premium, Decimal('175.00'))
        # Confidential upstream tiers stay completely untouched
        self.assertEqual(self.plan_a.wholesale_rate, Decimal('100.00'))
        self.assertEqual(self.plan_a.binder_rate, Decimal('80.00'))
        self.assertEqual(self.plan_a.main_uw_premium, Decimal('60.00'))
        req = RetailMarkupRequest.objects.get()
        self.assertEqual(req.status, 'approved')
        self.assertEqual(req.requested_retail_rate, Decimal('175.00'))
        self.assertEqual(req.requested_markup, Decimal('75.00'))
        self.assertIn('Auto-approved', req.review_notes)
        self.assertTrue(
            AuditLog.objects.filter(object_id=str(self.plan_a.pk), user=self.scheme_mgr_a).exists()
        )

    def test_scheme_manager_can_submit_request_and_never_sees_confidential_tiers(self):
        # Explicitly disable direct retail pricing to test approval-gated fallback mode
        self.scheme_a.allow_direct_retail_pricing = False
        self.scheme_a.save(update_fields=['allow_direct_retail_pricing'])
        self.client.force_login(self.scheme_mgr_a)

        # Scheme dashboard renders Request Markup button without leaking confidential rates
        dash_resp = self.client.get(reverse('dashboard:scheme_dashboard', args=[self.scheme_a.pk]))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, 'Request Markup')
        self.assertNotContains(dash_resp, 'Net Risk')
        self.assertNotContains(dash_resp, 'Binder Rate')
        self.assertNotContains(dash_resp, 'Branch Markup')
        self.assertNotContains(dash_resp, 'Exec Spread')

        # Rejects retail price below wholesale cost (R90 < R100)
        submit_url = reverse('schemes:request_retail_markup', args=[self.scheme_a.pk, self.plan_a.pk])
        bad_resp = self.client.post(submit_url, {'requested_retail_rate': '90.00', 'reason': 'Too low'})
        self.assertEqual(bad_resp.status_code, 302)
        self.assertEqual(RetailMarkupRequest.objects.count(), 0)

        # Accepts valid retail price above wholesale (R175 >= R100)
        ok_resp = self.client.post(
            submit_url,
            {'requested_retail_rate': '175.00', 'reason': '2026 local pricing adjustment'},
        )
        self.assertEqual(ok_resp.status_code, 302)
        req = RetailMarkupRequest.objects.get()
        self.assertEqual(req.status, 'pending')
        self.assertEqual(req.current_wholesale_rate, Decimal('100.00'))
        self.assertEqual(req.current_retail_rate, Decimal('150.00'))
        self.assertEqual(req.requested_retail_rate, Decimal('175.00'))
        self.assertEqual(req.requested_markup, Decimal('75.00'))

        # Scheme manager can see request list read-only, with ZERO Approve button & ZERO confidential labels
        list_resp = self.client.get(reverse('schemes:retail_markup_requests'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'Gold Family')
        self.assertNotContains(list_resp, 'name="action" value="approve"')
        self.assertNotContains(list_resp, 'Net Risk')
        self.assertNotContains(list_resp, 'Binder Rate')

        # Scheme manager CANNOT self-approve (403)
        review_url = reverse('schemes:review_retail_markup_request', args=[req.pk])
        self.assertEqual(self.client.post(review_url, {'action': 'approve'}).status_code, 403)

        # Scheme manager CANNOT submit for another scheme's plan (403)
        other_url = reverse('schemes:request_retail_markup', args=[self.scheme_b.pk, self.plan_b.pk])
        self.assertEqual(self.client.post(other_url, {'requested_retail_rate': '180.00'}).status_code, 403)

    def test_branch_owner_approval_updates_plan_and_logs_audit_and_isolates_branches(self):
        req = RetailMarkupRequest.objects.create(
            plan=self.plan_a,
            scheme=self.scheme_a,
            requested_by=self.scheme_mgr_a,
            current_wholesale_rate=Decimal('100.00'),
            current_retail_rate=Decimal('150.00'),
            requested_retail_rate=Decimal('185.00'),
            reason='Increase parlour margin',
        )
        review_url = reverse('schemes:review_retail_markup_request', args=[req.pk])

        # Cross-branch Branch Owner B is blocked (403)
        self.client.force_login(self.branch_owner_b)
        self.assertEqual(self.client.post(review_url, {'action': 'approve'}).status_code, 403)

        # Compliance Auditor is read-only (403)
        self.client.force_login(self.auditor)
        self.assertEqual(self.client.post(review_url, {'action': 'approve'}).status_code, 403)

        # Branch Owner A sees pending count on Branch Dashboard and approves
        self.client.force_login(self.branch_owner_a)
        b_dash = self.client.get(reverse('dashboard:branch_dashboard'))
        self.assertEqual(b_dash.status_code, 200)
        self.assertContains(b_dash, 'Markup Requests (1)')
        self.assertNotContains(b_dash, 'Net Risk')

        resp = self.client.post(review_url, {'action': 'approve', 'review_notes': 'Approved for Q2'})
        self.assertEqual(resp.status_code, 302)

        req.refresh_from_db()
        self.plan_a.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        self.assertEqual(req.reviewed_by, self.branch_owner_a)
        self.assertEqual(req.review_notes, 'Approved for Q2')
        self.assertEqual(self.plan_a.premium, Decimal('185.00'))
        self.assertEqual(self.plan_a.main_premium, Decimal('185.00'))
        # Confidential tiers stay completely untouched!
        self.assertEqual(self.plan_a.wholesale_rate, Decimal('100.00'))
        self.assertEqual(self.plan_a.binder_rate, Decimal('80.00'))
        self.assertEqual(self.plan_a.main_uw_premium, Decimal('60.00'))

        self.assertTrue(
            AuditLog.objects.filter(object_id=str(self.plan_a.pk), user=self.branch_owner_a).exists()
        )

    def test_branch_owner_rejection_keeps_plan_price_unchanged(self):
        req = RetailMarkupRequest.objects.create(
            plan=self.plan_a,
            scheme=self.scheme_a,
            requested_by=self.scheme_mgr_a,
            current_wholesale_rate=Decimal('100.00'),
            current_retail_rate=Decimal('150.00'),
            requested_retail_rate=Decimal('220.00'),
            reason='Large hike',
        )
        self.client.force_login(self.branch_owner_a)
        resp = self.client.post(
            reverse('schemes:review_retail_markup_request', args=[req.pk]),
            {'action': 'reject', 'review_notes': 'Exceeds market cap'},
        )
        self.assertEqual(resp.status_code, 302)
        req.refresh_from_db()
        self.plan_a.refresh_from_db()
        self.assertEqual(req.status, 'rejected')
        self.assertEqual(req.review_notes, 'Exceeds market cap')
        self.assertEqual(self.plan_a.premium, Decimal('150.00'))
