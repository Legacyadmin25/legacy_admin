from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from branches.models import Bank, Branch
from dashboard.services import build_financial_snapshot
from dashboard.views import get_active_policies_queryset
from members.management.commands.mark_maake_draft_policies import MAAKE_DRAFT_POLICIES
from members.management.commands.update_maake_deceased_and_lapsed import (
    MAAKE_DECEASED,
    MAAKE_LAPSED,
)
from members.models import Member, Policy, PolicyNote
from payments.models import Payment, PaymentAllocation
from payments.utils.policy_utils import update_policy_status
from payments.views_outstanding import _classify_outstanding_policies
from reports.services import build_profit_and_potential_summary
from reports.views import apply_policy_filters
from schemes.models import Plan, Scheme

User = get_user_model()


class MaakeDraftPoliciesCommandAndBehaviorTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB Draft Test', branch_code='250655')
        self.branch = Branch.objects.create(
            name='TFSG',
            bank=self.bank,
            code='TFSG',
            phone='0110000000',
            physical_address='1 Main St',
        )
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Maake Funeral Services',
            registration_no='REG-MKD',
            fsp_number='0',
            email='maakedraft@example.com',
            phone='0110000001',
            debit_order_no='DO-MKD',
            account_no='100099',
        )
        self.plan = Plan.objects.create(
            name='Maake Single R15 000',
            scheme=self.scheme,
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_premium=Decimal('100.00'),
            premium=Decimal('100.00'),
            wholesale_rate=Decimal('60.00'),
            binder_rate=Decimal('45.00'),
            main_uw_premium=Decimal('40.00'),
            underwriter='CLIENTELE',
            main_age_from=18,
            main_age_to=64,
            max_members=1,
            is_active=True,
        )
        self.admin = User.objects.create_superuser(
            username='admin_draft_test',
            email='admin_draft_test@example.com',
            password='pw',
        )

        self.member_draft = Member.objects.create(
            first_name='Martha Mohwele',
            last_name='Moganedi',
            id_number='6206160647084',
            date_of_birth=date(1962, 6, 16),
            phone_number='0820000001',
        )
        self.pol_draft = Policy.objects.create(
            member=self.member_draft,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='MSFC-2025-083',
            membership_number='MSFC-2025-083',
            base_policy_number='MSFC-2025-083',
            status='active',
            lapse_warning='warning',
            is_complete=True,
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('100.00'),
            start_date=date(2025, 1, 1),
            inception_date=date(2025, 1, 1),
        )
        self.member_sub = Member.objects.create(
            first_name='Sub',
            last_name='Moganedi',
            id_number='9001015000081',
            date_of_birth=date(1990, 1, 1),
            phone_number='0820000002',
        )
        self.pol_sub = Policy.objects.create(
            member=self.member_sub,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='MSFC-2025-083-1',
            membership_number='MSFC-2025-083-1',
            base_policy_number='MSFC-2025-083',
            parent_policy=self.pol_draft,
            status='active',
            is_complete=True,
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('100.00'),
            start_date=date(2025, 1, 1),
            inception_date=date(2025, 1, 1),
        )

        self.member_active = Member.objects.create(
            first_name='Active',
            last_name='Client',
            id_number='8501015000082',
            date_of_birth=date(1985, 1, 1),
            phone_number='0820000003',
        )
        self.pol_active = Policy.objects.create(
            member=self.member_active,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='MSFC-2025-999',
            membership_number='MSFC-2025-999',
            base_policy_number='MSFC-2025-999',
            status='active',
            is_complete=True,
            cover_amount=Decimal('15000.00'),
            premium_amount=Decimal('100.00'),
            start_date=date(2025, 1, 1),
            inception_date=date(2025, 1, 1),
        )

    def test_embedded_draft_list_integrity_and_no_overlap(self):
        draft_nos = [row[0] for row in MAAKE_DRAFT_POLICIES]
        self.assertEqual(len(draft_nos), 129)
        self.assertEqual(len(set(draft_nos)), 129)

        lapsed_nos = {row[0] for row in MAAKE_LAPSED}
        deceased_nos = {row[0] for row in MAAKE_DECEASED}
        self.assertEqual(set(draft_nos) & lapsed_nos, set())
        self.assertEqual(set(draft_nos) & deceased_nos, set())

    def test_command_dry_run_apply_and_idempotency(self):
        out = StringIO()
        call_command('mark_maake_draft_policies', stdout=out)
        self.pol_draft.refresh_from_db()
        self.pol_sub.refresh_from_db()
        self.pol_active.refresh_from_db()
        self.assertEqual(self.pol_draft.status, 'active')
        self.assertEqual(self.pol_sub.status, 'active')
        self.assertEqual(self.pol_active.status, 'active')
        self.assertEqual(PolicyNote.objects.count(), 0)
        self.assertIn('DRY-RUN COMPLETE', out.getvalue())

        out_apply = StringIO()
        call_command('mark_maake_draft_policies', '--apply', stdout=out_apply)
        self.pol_draft.refresh_from_db()
        self.pol_sub.refresh_from_db()
        self.pol_active.refresh_from_db()
        self.assertEqual(self.pol_draft.status, 'draft')
        self.assertEqual(self.pol_draft.lapse_warning, 'none')
        self.assertTrue(self.pol_draft.is_complete)
        self.assertEqual(self.pol_sub.status, 'draft')
        self.assertEqual(self.pol_sub.lapse_warning, 'none')
        self.assertEqual(self.pol_active.status, 'active')
        self.assertEqual(PolicyNote.objects.filter(policy=self.pol_draft).count(), 1)
        self.assertEqual(PolicyNote.objects.filter(policy=self.pol_sub).count(), 1)
        self.assertIn('policies_updated=2', out_apply.getvalue())

        # Re-run is idempotent
        out_rerun = StringIO()
        call_command('mark_maake_draft_policies', '--apply', stdout=out_rerun)
        self.assertIn('policies_updated=0', out_rerun.getvalue())
        self.assertIn('already_draft=2', out_rerun.getvalue())
        self.assertEqual(PolicyNote.objects.filter(policy=self.pol_draft).count(), 1)

    @override_settings(LEGACYCORE_BILLING_START_DATE='2027-01-01')
    def test_draft_exclusions_and_lapse_guard(self):
        self.pol_draft.status = 'draft'
        self.pol_draft.lapse_warning = 'none'
        self.pol_draft.save(update_fields=['status', 'lapse_warning'])

        qs = Policy.objects.filter(scheme=self.scheme)
        active_ids = set(get_active_policies_queryset(qs).values_list('id', flat=True))
        self.assertNotIn(self.pol_draft.pk, active_ids)
        self.assertIn(self.pol_active.pk, active_ids)

        self.assertNotIn(
            self.pol_draft.pk,
            set(apply_policy_filters(qs, self.scheme.pk, 'active').values_list('id', flat=True)),
        )
        self.assertNotIn(
            self.pol_draft.pk,
            set(apply_policy_filters(qs, self.scheme.pk, 'lapsed').values_list('id', flat=True)),
        )
        self.assertEqual(
            set(apply_policy_filters(qs, self.scheme.pk, 'draft').values_list('id', flat=True)),
            {self.pol_draft.pk},
        )

        # Dashboard analytics exclude draft from active & potential totals
        analytics = build_financial_snapshot(
            cover_month=date(2027, 1, 1),
            branches_qs=Branch.objects.filter(pk=self.branch.pk),
            schemes_qs=Scheme.objects.filter(pk=self.scheme.pk),
            policies_qs=qs,
            allocations_qs=PaymentAllocation.objects.none(),
        )
        self.assertEqual(analytics['kpis']['draft_policies'], 1)
        self.assertEqual(analytics['kpis']['active_policies'], 2)
        self.assertEqual(analytics['kpis']['potential_retail'], Decimal('200.00'))

        # Profit summary excludes draft
        profit_rows, _ = build_profit_and_potential_summary(
            cover_month=date(2027, 1, 1),
            schemes_qs=Scheme.objects.filter(pk=self.scheme.pk),
            policies_qs=qs,
            allocations_qs=[],
        )
        self.assertEqual(profit_rows[0]['potential_policies'], 2)

        # check_lapse_risk never lapses a draft policy
        self.assertEqual(self.pol_draft.check_lapse_risk(), 'none')
        self.pol_draft.refresh_from_db()
        self.assertEqual(self.pol_draft.status, 'draft')

        # Outstanding buckets exclude draft
        buckets, _ = _classify_outstanding_policies(
            self.admin,
            year=2027,
            month=1,
            scheme_id=self.scheme.pk,
        )
        bucket_ids = {
            item['policy'].pk
            for key in ('outstanding', 'grace', 'lapsed')
            for item in buckets[key]
        }
        self.assertNotIn(self.pol_draft.pk, bucket_ids)
        self.assertIn(self.pol_active.pk, bucket_ids)

    @override_settings(LEGACYCORE_BILLING_START_DATE='2027-01-01')
    def test_update_policy_status_activates_draft_on_payment_even_before_billing_start(self):
        self.pol_draft.status = 'draft'
        self.pol_draft.lapse_warning = 'warning'
        self.pol_draft.save(update_fields=['status', 'lapse_warning'])

        # Unpaid draft stays draft and clears warning
        self.assertTrue(update_policy_status(self.pol_draft))
        self.pol_draft.refresh_from_db()
        self.assertEqual(self.pol_draft.status, 'draft')
        self.assertEqual(self.pol_draft.lapse_warning, 'none')

        # Paid draft activates even when today < LEGACYCORE_BILLING_START_DATE
        Payment.objects.create(
            policy=self.pol_draft,
            member=self.member_draft,
            amount=Decimal('100.00'),
            date=date(2026, 12, 29),
            status='COMPLETED',
            payment_method='BANK_TRANSFER',
        )
        self.assertTrue(update_policy_status(self.pol_draft))
        self.pol_draft.refresh_from_db()
        self.assertEqual(self.pol_draft.status, 'active')
        self.assertEqual(self.pol_draft.lapse_warning, 'none')

    def test_reinstate_view_allows_activating_draft_policy(self):
        self.pol_draft.status = 'draft'
        self.pol_draft.lapse_warning = 'none'
        self.pol_draft.save(update_fields=['status', 'lapse_warning'])

        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse('members:reinstate_policy', args=[self.pol_draft.pk]),
            {'new_status': 'active', 'reinstatement_notes': 'January payment received'},
        )
        self.assertEqual(resp.status_code, 302)
        self.pol_draft.refresh_from_db()
        self.assertEqual(self.pol_draft.status, 'active')
