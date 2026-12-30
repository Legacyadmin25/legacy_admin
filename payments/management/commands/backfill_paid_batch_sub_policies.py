"""
Idempotent management command to backfill Payment + PaymentAllocation records for any
unallocated active linked split sub-policies (-1/-2, /1//2, parent_policy) on already-APPLIED
PaidPolicyBatch records (e.g., Batch #3 — January 2027).

Usage (dry-run by default):
  python manage.py backfill_paid_batch_sub_policies --batch 3
  python manage.py backfill_paid_batch_sub_policies --batch 3 --apply
  python manage.py backfill_paid_batch_sub_policies --apply
"""

from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from payments.models import PaidPolicyBatch
from payments.views_paid_policies import allocate_batch_entry_with_sub_policies


class Command(BaseCommand):
    help = 'Allocate missing active linked split sub-policies on already-APPLIED PaidPolicyBatch records.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--batch',
            type=int,
            default=None,
            help='Optional PaidPolicyBatch ID to backfill (e.g. --batch 3). Defaults to all APPLIED batches.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to the ledger (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        batch_id = options['batch']
        apply = bool(options['apply'])
        mode = 'APPLY' if apply else 'DRY-RUN'

        qs = PaidPolicyBatch.objects.select_related('branch', 'scheme', 'created_by').filter(status='APPLIED').order_by('id')
        if batch_id is not None:
            qs = qs.filter(pk=batch_id)
        batches = list(qs)
        if not batches:
            raise CommandError(
                f'No APPLIED PaidPolicyBatch found' + (f' with id={batch_id}.' if batch_id is not None else '.')
            )

        self.stdout.write(
            self.style.NOTICE(f'=== Backfill Split Sub-Policy Allocations ({mode}) | Batches: {len(batches)} ===')
        )

        grand_primary = 0
        grand_subs = 0
        grand_amount = Decimal('0.00')

        with transaction.atomic():
            for batch in batches:
                b_primary = 0
                b_subs = 0
                b_skipped = 0
                b_amount = Decimal('0.00')
                b_lines = []

                for entry in batch.entries.filter(
                    match_status='MATCHED',
                    matched_policy__isnull=False,
                ).select_related('matched_policy__member', 'matched_policy__plan', 'matched_policy__scheme'):
                    p_cnt, s_cnt, sk_cnt, details = allocate_batch_entry_with_sub_policies(
                        batch,
                        entry,
                        user=batch.created_by,
                    )
                    b_primary += p_cnt
                    b_subs += s_cnt
                    b_skipped += sk_cnt
                    for d in details:
                        b_amount += Decimal(d['amount'] or 0)
                        role = 'MAIN' if d['is_primary'] else 'SUB '
                        b_lines.append(
                            f"  [{role}] {d['parent_policy_no']} -> {d['policy_no']} | "
                            f"{d['member_name']} | {d['plan_name']} | R{Decimal(d['amount']):.2f}"
                        )

                grand_primary += b_primary
                grand_subs += b_subs
                grand_amount += b_amount

                self.stdout.write(
                    f'\nBatch #{batch.pk} ({batch.coverage_month:%Y-%m}) | '
                    f'PrimaryCreated={b_primary}, SubCreated={b_subs}, SkippedAlreadyAllocated={b_skipped}, '
                    f'TotalAmount=R{b_amount:,.2f}'
                )
                for line in b_lines:
                    self.stdout.write(line)

            if not apply:
                transaction.set_rollback(True)

        self.stdout.write(
            f'\nGrand Total: PrimaryCreated={grand_primary}, SubCreated={grand_subs}, Amount=R{grand_amount:,.2f}'
        )
        if apply:
            self.stdout.write(self.style.SUCCESS('APPLIED: Missing split sub-policy allocations saved to ledger.'))
        else:
            self.stdout.write(self.style.WARNING('DRY-RUN COMPLETE (rolled back). Re-run with --apply to persist.'))
