from datetime import datetime
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from payments.models import PaidPolicyBatch, Payment, PaymentAllocation


def _parse_month(raw_value: str):
    try:
        return datetime.strptime((raw_value or '').strip(), '%Y-%m').date().replace(day=1)
    except ValueError as exc:
        raise CommandError(f"Invalid month '{raw_value}'. Expected YYYY-MM format (e.g. 2026-12).") from exc


class Command(BaseCommand):
    help = (
        'Move payment allocations from one coverage month (default: 2026-12) '
        'to another (default: 2027-01) while preserving actual Payment.date values.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--from-month',
            default='2026-12',
            help='Source coverage month in YYYY-MM format (default: 2026-12).',
        )
        parser.add_argument(
            '--to-month',
            default='2027-01',
            help='Target coverage month in YYYY-MM format (default: 2027-01).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to the database. Without this flag, runs in DRY-RUN mode.',
        )
        parser.add_argument(
            '--include-reversed',
            action='store_true',
            help='Also move REVERSED allocations (default: leave reversed audit history untouched).',
        )
        parser.add_argument(
            '--force-policy-duplicates',
            action='store_true',
            help='Move allocations even if the policy already has a non-reversed allocation in the target month.',
        )

    def handle(self, *args, **options):
        from_month = _parse_month(options['from_month'])
        to_month = _parse_month(options['to_month'])
        if from_month == to_month:
            raise CommandError('Source month (--from-month) and target month (--to-month) must be different.')

        next_after_from = from_month + relativedelta(months=1)
        apply_changes = bool(options['apply'])
        include_reversed = bool(options['include_reversed'])
        force_policy_duplicates = bool(options['force_policy_duplicates'])

        from_label = from_month.strftime('%Y-%m')
        to_label = to_month.strftime('%Y-%m')
        mode_label = 'APPLY' if apply_changes else 'DRY-RUN'
        move_tag = f'[Moved coverage_month {from_label} -> {to_label}]'
        orphan_note = f'[Created allocation for {to_label} from {from_label} payment]'

        self.stdout.write(
            f'=== Move Payment Allocations ({mode_label}) | {from_label} -> {to_label} ==='
        )

        def _execute():
            base_qs = (
                PaymentAllocation.objects.select_related('payment', 'policy', 'member', 'scheme')
                .filter(coverage_month=from_month)
                .order_by('scheme__name', 'policy__policy_number', 'id')
            )
            reversed_count = base_qs.filter(allocation_status='REVERSED').count()
            allocs = list(base_qs if include_reversed else base_qs.exclude(allocation_status='REVERSED'))

            moved_count = 0
            moved_total = Decimal('0.00')
            skipped_same_payment = 0
            skipped_policy_dup = 0
            moved_alloc_ids = set()
            skipped_alloc_ids = set()

            for alloc in allocs:
                policy_no = alloc.policy.effective_policy_number if alloc.policy_id else 'N/A'
                scheme_name = alloc.scheme.name if alloc.scheme_id else 'No Scheme'
                member_name = alloc.member.full_name if alloc.member_id else 'Unknown'
                pay_date = alloc.payment.date if alloc.payment_id else 'N/A'
                amount = Decimal(alloc.allocated_amount or 0)

                if PaymentAllocation.objects.filter(
                    payment_id=alloc.payment_id, coverage_month=to_month
                ).exclude(pk=alloc.pk).exists():
                    skipped_same_payment += 1
                    skipped_alloc_ids.add(alloc.pk)
                    self.stdout.write(
                        f'  [SKIP SAME-PAYMENT CONFLICT] {policy_no} | {scheme_name} | {member_name} '
                        f'| Pay#{alloc.payment_id} ({pay_date}) | R{amount:.2f} | already has {to_label} alloc'
                    )
                    continue

                if not force_policy_duplicates and PaymentAllocation.objects.filter(
                    policy_id=alloc.policy_id, coverage_month=to_month
                ).exclude(allocation_status='REVERSED').exclude(pk=alloc.pk).exists():
                    skipped_policy_dup += 1
                    skipped_alloc_ids.add(alloc.pk)
                    self.stdout.write(
                        f'  [SKIP ALREADY PAID IN {to_label}] {policy_no} | {scheme_name} | {member_name} '
                        f'| Pay#{alloc.payment_id} ({pay_date}) | R{amount:.2f} | {alloc.allocation_status}'
                    )
                    continue

                moved_count += 1
                moved_total += amount
                moved_alloc_ids.add(alloc.pk)
                self.stdout.write(
                    f'  [MOVE] {policy_no} | {scheme_name} | {member_name} '
                    f'| Pay#{alloc.payment_id} ({pay_date}) | R{amount:.2f} | {alloc.allocation_status}'
                )

                if apply_changes:
                    alloc.coverage_month = to_month
                    existing_notes = (alloc.notes or '').strip()
                    if move_tag not in existing_notes:
                        alloc.notes = f'{existing_notes}\n{move_tag}'.strip() if existing_notes else move_tag
                    alloc.save(update_fields=['coverage_month', 'notes', 'updated_at'])

            # Check for orphan completed payments dated in from_month with zero allocations
            orphan_qs = (
                Payment.objects.select_related('policy', 'policy__scheme', 'member')
                .filter(
                    date__gte=from_month,
                    date__lt=next_after_from,
                    status='COMPLETED',
                    policy__isnull=False,
                    allocations__isnull=True,
                )
                .order_by('date', 'id')
            )
            orphan_created = 0
            orphan_total = Decimal('0.00')
            orphan_skipped = 0

            for payment in orphan_qs:
                policy_no = payment.policy.effective_policy_number if payment.policy_id else 'N/A'
                scheme_name = payment.policy.scheme.name if (payment.policy_id and payment.policy.scheme_id) else 'No Scheme'
                member_name = payment.member.full_name if payment.member_id else 'Unknown'
                amount = Decimal(payment.amount or 0)

                if not force_policy_duplicates and PaymentAllocation.objects.filter(
                    policy_id=payment.policy_id, coverage_month=to_month
                ).exclude(allocation_status='REVERSED').exists():
                    orphan_skipped += 1
                    self.stdout.write(
                        f'  [SKIP ORPHAN ALREADY PAID IN {to_label}] {policy_no} | {scheme_name} | {member_name} '
                        f'| Pay#{payment.pk} ({payment.date}) | R{amount:.2f}'
                    )
                    continue

                orphan_created += 1
                orphan_total += amount
                self.stdout.write(
                    f'  [CREATE ALLOC FOR ORPHAN PAYMENT] {policy_no} | {scheme_name} | {member_name} '
                    f'| Pay#{payment.pk} ({payment.date}) | R{amount:.2f}'
                )
                if apply_changes:
                    payment.create_default_allocation(
                        coverage_month=to_month,
                        notes=orphan_note,
                    )

            # Move PaidPolicyBatch records for from_month when no linked/remaining non-reversed allocations stay behind
            batches = list(PaidPolicyBatch.objects.filter(coverage_month=from_month).order_by('id'))
            moved_batches = 0
            kept_batches = 0

            for batch in batches:
                entry_payment_ids = list(
                    batch.entries.exclude(allocated_payment_id__isnull=True).values_list('allocated_payment_id', flat=True)
                )
                has_skipped_in_batch = False
                if entry_payment_ids:
                    if apply_changes:
                        has_skipped_in_batch = (
                            PaymentAllocation.objects.filter(
                                payment_id__in=entry_payment_ids, coverage_month=from_month
                            )
                            .exclude(allocation_status='REVERSED')
                            .exists()
                        )
                    else:
                        has_skipped_in_batch = any(
                            a.pk in skipped_alloc_ids and a.payment_id in entry_payment_ids
                            for a in allocs
                        )
                else:
                    if apply_changes:
                        has_skipped_in_batch = (
                            PaymentAllocation.objects.filter(coverage_month=from_month)
                            .exclude(allocation_status='REVERSED')
                            .exists()
                        )
                    else:
                        has_skipped_in_batch = bool(skipped_alloc_ids)

                if has_skipped_in_batch:
                    kept_batches += 1
                    self.stdout.write(
                        f'  [KEEP BATCH - HAS SKIPPED CONFLICTS] Batch #{batch.pk} ({batch.source_name})'
                    )
                else:
                    moved_batches += 1
                    self.stdout.write(
                        f'  [MOVE BATCH] Batch #{batch.pk} ({batch.source_name}) | {from_label} -> {to_label}'
                    )
                    if apply_changes:
                        batch.coverage_month = to_month
                        batch.save(update_fields=['coverage_month'])

            if apply_changes:
                remaining_from = (
                    PaymentAllocation.objects.filter(coverage_month=from_month)
                    .exclude(allocation_status='REVERSED')
                    .count()
                )
                total_target = (
                    PaymentAllocation.objects.filter(coverage_month=to_month)
                    .exclude(allocation_status='REVERSED')
                    .count()
                )
            else:
                remaining_from = len(skipped_alloc_ids)
                total_target = (
                    PaymentAllocation.objects.filter(coverage_month=to_month)
                    .exclude(allocation_status='REVERSED')
                    .count()
                    + moved_count
                    + orphan_created
                )

            self.stdout.write('')
            self.stdout.write(f'--- Summary ({mode_label}) ---')
            self.stdout.write(f'Moved allocations:          {moved_count} (R{moved_total:,.2f})')
            self.stdout.write(f'Created orphan allocations: {orphan_created} (R{orphan_total:,.2f})')
            self.stdout.write(f'Moved batches:              {moved_batches} (kept: {kept_batches})')
            self.stdout.write(
                f'Skipped conflicts:          {skipped_same_payment + skipped_policy_dup + orphan_skipped} '
                f'(same-payment={skipped_same_payment}, policy-dup={skipped_policy_dup}, orphan-dup={orphan_skipped})'
            )
            if not include_reversed and reversed_count:
                self.stdout.write(f'Reversed rows untouched:    {reversed_count}')
            self.stdout.write(f'Remaining active in {from_label}: {remaining_from}')
            self.stdout.write(f'Total active in {to_label}:     {total_target}')
            if not apply_changes:
                self.stdout.write('No database changes were made (DRY-RUN). Re-run with --apply to commit.')

        if apply_changes:
            with transaction.atomic():
                _execute()
        else:
            _execute()
