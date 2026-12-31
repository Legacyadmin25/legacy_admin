from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Member, Policy
from payments.models import PaidPolicyBatch, PaidPolicyEntry, Payment, PaymentAllocation
from schemes.models import Plan, Scheme


class MovePaymentAllocationsMonthTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='Capitec Bank', branch_code='470010')
        self.branch = Branch.objects.create(name='LGGS Branch', bank=self.bank, code='LGGS')
        self.scheme = Scheme.objects.create(
            name='Test Scheme',
            branch=self.branch,
            bank=self.bank,
            branch_code='470010',
            account_no='1234567890',
            active=True,
        )
        self.plan = Plan.objects.create(
            name='Standard R15k',
            scheme=self.scheme,
            policy_type='cash',
            premium=Decimal('150.00'),
            main_cover=Decimal('15000.00'),
            is_active=True,
        )
        self.member_a = Member.objects.create(
            first_name='Sipho',
            last_name='Dlamini',
            id_number='9001015009087',
            date_of_birth=date(1990, 1, 1),
            phone_number='0821111111',
        )
        self.member_b = Member.objects.create(
            first_name='Nomsa',
            last_name='Zulu',
            id_number='9202020009081',
            date_of_birth=date(1992, 2, 2),
            phone_number='0822222222',
        )
        self.policy_a = Policy.objects.create(
            member=self.member_a,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='TST-001',
            premium_amount=Decimal('150.00'),
            cover_amount=Decimal('15000.00'),
            status='active',
        )
        self.policy_b = Policy.objects.create(
            member=self.member_b,
            scheme=self.scheme,
            plan=self.plan,
            policy_number='TST-002',
            premium_amount=Decimal('150.00'),
            cover_amount=Decimal('15000.00'),
            status='active',
        )

    def test_dry_run_does_not_mutate_and_apply_moves_dec_to_jan_preserving_payment_date(self):
        payment = Payment.objects.create(
            member=self.member_a,
            policy=self.policy_a,
            amount=Decimal('150.00'),
            date=date(2026, 12, 15),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
        )
        alloc = PaymentAllocation.objects.create(
            payment=payment,
            member=self.member_a,
            policy=self.policy_a,
            scheme=self.scheme,
            branch=self.branch,
            plan=self.plan,
            coverage_month=date(2026, 12, 1),
            allocated_amount=Decimal('150.00'),
            allocation_status='ALLOCATED',
        )
        batch = PaidPolicyBatch.objects.create(
            coverage_month=date(2026, 12, 1),
            branch=self.branch,
            scheme=self.scheme,
            source_name='Dec Batch',
            status='APPLIED',
        )
        PaidPolicyEntry.objects.create(
            batch=batch,
            raw_policy_number='TST-001',
            matched_policy=self.policy_a,
            match_status='MATCHED',
            allocated_payment=payment,
        )

        # Dry-run leaves DB untouched
        dry_out = StringIO()
        call_command('move_payment_allocations_month', stdout=dry_out)
        alloc.refresh_from_db()
        batch.refresh_from_db()
        self.assertEqual(alloc.coverage_month, date(2026, 12, 1))
        self.assertEqual(batch.coverage_month, date(2026, 12, 1))
        self.assertIn('DRY-RUN', dry_out.getvalue())
        self.assertIn('[MOVE] TST-001', dry_out.getvalue())

        # Apply moves allocation and batch while preserving Payment.date
        apply_out = StringIO()
        call_command('move_payment_allocations_month', '--apply', stdout=apply_out)
        alloc.refresh_from_db()
        payment.refresh_from_db()
        batch.refresh_from_db()
        self.assertEqual(alloc.coverage_month, date(2027, 1, 1))
        self.assertEqual(payment.date, date(2026, 12, 15))
        self.assertEqual(batch.coverage_month, date(2027, 1, 1))
        self.assertIn('[Moved coverage_month 2026-12 -> 2027-01]', alloc.notes)

        # Second run is idempotent
        second_out = StringIO()
        call_command('move_payment_allocations_month', '--apply', stdout=second_out)
        self.assertIn('Moved allocations:          0', second_out.getvalue())

    def test_skips_policy_already_allocated_in_target_month_and_reversed_allocations(self):
        # Policy A already has a Jan 2027 allocation AND a Dec 2026 allocation
        pay_dec_a = Payment.objects.create(
            member=self.member_a,
            policy=self.policy_a,
            amount=Decimal('150.00'),
            date=date(2026, 12, 10),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
        )
        alloc_dec_a = PaymentAllocation.objects.create(
            payment=pay_dec_a,
            member=self.member_a,
            policy=self.policy_a,
            scheme=self.scheme,
            branch=self.branch,
            plan=self.plan,
            coverage_month=date(2026, 12, 1),
            allocated_amount=Decimal('150.00'),
            allocation_status='ALLOCATED',
        )
        pay_jan_a = Payment.objects.create(
            member=self.member_a,
            policy=self.policy_a,
            amount=Decimal('150.00'),
            date=date(2026, 12, 28),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
        )
        PaymentAllocation.objects.create(
            payment=pay_jan_a,
            member=self.member_a,
            policy=self.policy_a,
            scheme=self.scheme,
            branch=self.branch,
            plan=self.plan,
            coverage_month=date(2027, 1, 1),
            allocated_amount=Decimal('150.00'),
            allocation_status='ALLOCATED',
        )

        # Policy B has a REVERSED Dec 2026 allocation
        pay_rev_b = Payment.objects.create(
            member=self.member_b,
            policy=self.policy_b,
            amount=Decimal('150.00'),
            date=date(2026, 12, 5),
            payment_method='BANK_TRANSFER',
            status='REVERSED',
        )
        alloc_rev_b = PaymentAllocation.objects.create(
            payment=pay_rev_b,
            member=self.member_b,
            policy=self.policy_b,
            scheme=self.scheme,
            branch=self.branch,
            plan=self.plan,
            coverage_month=date(2026, 12, 1),
            allocated_amount=Decimal('150.00'),
            allocation_status='REVERSED',
        )

        out = StringIO()
        call_command('move_payment_allocations_month', '--apply', stdout=out)
        alloc_dec_a.refresh_from_db()
        alloc_rev_b.refresh_from_db()
        self.assertEqual(alloc_dec_a.coverage_month, date(2026, 12, 1))
        self.assertEqual(alloc_rev_b.coverage_month, date(2026, 12, 1))
        self.assertIn('[SKIP ALREADY PAID IN 2027-01] TST-001', out.getvalue())
        self.assertIn('Reversed rows untouched:    1', out.getvalue())

    def test_creates_jan_allocation_for_orphan_dec_completed_payment(self):
        orphan = Payment.objects.create(
            member=self.member_b,
            policy=self.policy_b,
            amount=Decimal('150.00'),
            date=date(2026, 12, 20),
            payment_method='BANK_TRANSFER',
            status='COMPLETED',
        )
        self.assertEqual(orphan.allocations.count(), 0)

        out = StringIO()
        call_command('move_payment_allocations_month', '--apply', stdout=out)
        self.assertIn('[CREATE ALLOC FOR ORPHAN PAYMENT] TST-002', out.getvalue())
        self.assertEqual(orphan.allocations.count(), 1)
        created_alloc = orphan.allocations.first()
        self.assertEqual(created_alloc.coverage_month, date(2027, 1, 1))
        self.assertEqual(orphan.date, date(2026, 12, 20))
