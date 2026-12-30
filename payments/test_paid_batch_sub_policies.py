from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from branches.models import Bank, Branch
from members.models import Member, Policy
from payments.models import PaidPolicyBatch, PaidPolicyEntry, Payment, PaymentAllocation
from reports.services import build_insurer_bordereau_rows
from schemes.models import Plan, Scheme

User = get_user_model()


class PaidBatchSubPolicyAllocationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB Batch Test', branch_code='250655')
        cls.branch = Branch.objects.create(
            name='LGGS', bank=cls.bank, code='LGGS', phone='0110000000', physical_address='1 Main St',
        )
        cls.scheme = Scheme.objects.create(
            branch=cls.branch,
            name='Batch Split Scheme',
            registration_no='REG-BS',
            fsp_number='0',
            email='bs@example.com',
            phone='0110000001',
            debit_order_no='DO-BS',
            account_no='100077',
        )
        cls.plan_parent = Plan.objects.create(
            scheme=cls.scheme,
            name='CNT FAMILY PLAN - (18 - 64) - R15 000',
            template_code='CNTFAM1864R15K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('46.00'),
            binder_rate=Decimal('46.00'),
            wholesale_rate=Decimal('97.00'),
            premium=Decimal('120.00'),
            main_premium=Decimal('120.00'),
        )
        cls.plan_sub = Plan.objects.create(
            scheme=cls.scheme,
            name='CNT SINGLE MEMBER - (18 - 64) - R15 000',
            template_code='CNTSM1864R15K',
            underwriter='CLIENTELE',
            policy_type='cash',
            main_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('22.00'),
            binder_rate=Decimal('22.00'),
            wholesale_rate=Decimal('49.00'),
            premium=Decimal('65.00'),
            main_premium=Decimal('65.00'),
        )
        cls.admin = User.objects.create_superuser(
            username='admin_batch_sub', email='admin_bs@example.com', password='pw',
        )

    def _make_split_family(self):
        m_main = Member.objects.create(
            first_name='Main', last_name='Holder', id_number='8001015000081',
            gender='Male', date_of_birth=date(1980, 1, 1), phone_number='0820000001',
        )
        p_main = Policy.objects.create(
            member=m_main, scheme=self.scheme, plan=self.plan_parent,
            policy_number='SPL100', membership_number='SPL100', base_policy_number='SPL100',
            status='active', is_complete=True, cover_amount=Decimal('15000.00'), premium_amount=Decimal('120.00'),
        )
        subs = []
        for idx, st in ((1, 'active'), (2, 'active'), (3, 'cancelled')):
            m_sub = Member.objects.create(
                first_name=f'Sub{idx}', last_name='Holder', id_number=f'90010{idx}5000081',
                gender='Female', date_of_birth=date(1990, 1, idx), phone_number='0820000002',
            )
            subs.append(
                Policy.objects.create(
                    member=m_sub, scheme=self.scheme, plan=self.plan_sub,
                    policy_number=f'SPL100-{idx}', membership_number=f'SPL100-{idx}',
                    base_policy_number='SPL100', parent_policy=p_main,
                    status=st, is_complete=True, cover_amount=Decimal('15000.00'), premium_amount=Decimal('65.00'),
                )
            )
        return p_main, subs[0], subs[1], subs[2]

    def test_apply_batch_allocates_active_split_sub_policies_and_bordereau_dedups(self):
        p_main, sub1, sub2, sub_can = self._make_split_family()
        self.client.force_login(self.admin)

        self.client.post(reverse('payments:paid_policies_input'), {
            'coverage_month': '2027-01',
            'payment_date': '2027-01-05',
            'payment_method': 'BANK_TRANSFER',
            'branch': self.branch.pk,
            'policy_numbers': 'SPL100',
        })
        batch = PaidPolicyBatch.objects.latest('id')
        self.client.post(reverse('payments:apply_paid_policy_batch', args=[batch.pk]))

        cov = date(2027, 1, 1)
        a_main = PaymentAllocation.objects.get(policy=p_main, coverage_month=cov)
        a_sub1 = PaymentAllocation.objects.get(policy=sub1, coverage_month=cov)
        a_sub2 = PaymentAllocation.objects.get(policy=sub2, coverage_month=cov)
        self.assertFalse(PaymentAllocation.objects.filter(policy=sub_can, coverage_month=cov).exists())

        self.assertEqual(a_main.allocated_amount, Decimal('120.00'))
        self.assertEqual(a_sub1.allocated_amount, Decimal('65.00'))
        self.assertEqual(a_sub2.allocated_amount, Decimal('65.00'))

        # 2-pass bordereau returns exactly 3 rows with real allocated amounts (no duplicates!)
        allocs = PaymentAllocation.objects.filter(coverage_month=cov, allocation_status='ALLOCATED').select_related(
            'payment', 'policy', 'member', 'plan', 'scheme', 'branch'
        )
        rows, summary = build_insurer_bordereau_rows(allocs, expand_sub_policies=True)
        self.assertEqual(len(rows), 3)
        self.assertEqual(summary['sub_policy_count'], 2)
        self.assertEqual(summary['total_allocated'], Decimal('250.00'))

    def test_backfill_command_allocates_missing_subs_on_applied_batch_idempotently(self):
        p_main, sub1, sub2, sub_can = self._make_split_family()
        cov = date(2027, 1, 1)

        # Simulate legacy applied Batch #3 where ONLY main policy was allocated
        batch = PaidPolicyBatch.objects.create(
            coverage_month=cov,
            branch=self.branch,
            scheme=self.scheme,
            payment_method='BANK_TRANSFER',
            payment_date=date(2027, 1, 5),
            status='APPLIED',
            applied_at=timezone.now(),
            created_by=self.admin,
        )
        pay_main = Payment.objects.create(
            member=p_main.member,
            policy=p_main,
            amount=Decimal('120.00'),
            date=date(2027, 1, 5),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
        )
        pay_main.create_default_allocation(coverage_month=cov, created_by=self.admin)
        PaidPolicyEntry.objects.create(
            batch=batch,
            raw_policy_number='SPL100',
            normalized_base_number='SPL100',
            matched_policy=p_main,
            match_status='MATCHED',
            policies_covered_count=4,
            allocated_payment=pay_main,
        )

        # Dry-run creates zero new allocations
        out_dry = StringIO()
        call_command('backfill_paid_batch_sub_policies', '--batch', str(batch.pk), stdout=out_dry)
        self.assertEqual(PaymentAllocation.objects.filter(coverage_month=cov).count(), 1)
        self.assertIn('SubCreated=2', out_dry.getvalue())
        self.assertIn('DRY-RUN COMPLETE', out_dry.getvalue())

        # Apply creates ONLY the 2 missing active sub-policy allocations (cancelled skipped, main untouched)
        out_apply = StringIO()
        call_command('backfill_paid_batch_sub_policies', '--batch', str(batch.pk), '--apply', stdout=out_apply)
        self.assertEqual(PaymentAllocation.objects.filter(coverage_month=cov).count(), 3)
        self.assertTrue(PaymentAllocation.objects.filter(policy=sub1, coverage_month=cov).exists())
        self.assertTrue(PaymentAllocation.objects.filter(policy=sub2, coverage_month=cov).exists())
        self.assertFalse(PaymentAllocation.objects.filter(policy=sub_can, coverage_month=cov).exists())
        self.assertIn('PrimaryCreated=0, SubCreated=2', out_apply.getvalue())

        # Re-run is idempotent
        out_rerun = StringIO()
        call_command('backfill_paid_batch_sub_policies', '--batch', str(batch.pk), '--apply', stdout=out_rerun)
        self.assertIn('PrimaryCreated=0, SubCreated=0', out_rerun.getvalue())
        self.assertEqual(PaymentAllocation.objects.filter(coverage_month=cov).count(), 3)
