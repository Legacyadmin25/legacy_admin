"""
Scheduled Meta WhatsApp Cloud API reminder runner for LegacyCore.

Sends deduplicated transactional utility reminders per billing cycle (YYYY-MM):
  - `arrear_reminder`: Active unpaid policies approaching the 7th (days 1-6) or in arrears (day >= 8).
  - `lapse_warning`: Policies currently inside the 31-day grace period (`lapse_warning='warning'`
    or `status='grace'`, or 31..61 days overdue since last allocated coverage month).

Usage:
  python manage.py send_whatsapp_reminders --dry-run
  python manage.py send_whatsapp_reminders
  python manage.py send_whatsapp_reminders --as-of 2026-05-05 --scheme-id 12 --dry-run
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from members.models import Policy
from payments.models import PaymentAllocation
from payments.utils.policy_utils import get_billing_start_date
from whatsapp_gateway.models import WhatsAppMessageLog
from whatsapp_gateway.services import (
    TEMPLATE_ARREAR_REMINDER,
    TEMPLATE_LAPSE_WARNING,
    is_phone_opted_out,
    is_whatsapp_configured,
    normalize_sa_phone,
    send_arrear_reminder,
    send_lapse_warning,
)


class Command(BaseCommand):
    help = (
        'Send deduplicated WhatsApp payment/arrear reminders and 31-day grace-period '
        'lapse warnings for unpaid active policies.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview which policies would be messaged without calling Meta or writing logs.',
        )
        parser.add_argument(
            '--as-of',
            type=str,
            default='',
            help='Optional YYYY-MM-DD reference date (defaults to today).',
        )
        parser.add_argument(
            '--scheme-id',
            type=int,
            default=None,
            help='Optional scheme ID filter.',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=0,
            help='Optional max number of notifications to send in this run (0 = unlimited).',
        )

    def _parse_as_of(self, raw: str) -> date:
        if not raw:
            return timezone.localdate()
        try:
            return datetime.strptime(raw.strip(), '%Y-%m-%d').date()
        except ValueError as exc:
            raise CommandError(f'Invalid --as-of date {raw!r}; expected YYYY-MM-DD.') from exc

    def _already_sent_in_cycle(self, policy: Policy, template_name: str, billing_cycle: str) -> bool:
        return WhatsAppMessageLog.objects.filter(
            policy=policy,
            template_name=template_name,
            billing_cycle=billing_cycle,
            status__in=['queued', 'sent', 'delivered', 'read'],
        ).exists()

    def _resolve_amount_due(self, policy: Policy) -> Decimal:
        if policy.premium_amount and policy.premium_amount > 0:
            return Decimal(policy.premium_amount)
        if policy.plan_id and policy.plan and policy.plan.premium:
            return Decimal(policy.plan.premium)
        return Decimal('0.00')

    def handle(self, *args, **options):
        dry_run = bool(options['dry_run'])
        as_of = self._parse_as_of(options['as_of'])
        scheme_id = options['scheme_id']
        limit = int(options['limit'] or 0)

        cycle_month_start = as_of.replace(day=1)
        billing_cycle = as_of.strftime('%Y-%m')
        due_date = as_of.replace(day=7)

        billing_start = get_billing_start_date()
        billing_start_month = billing_start.replace(day=1)
        if cycle_month_start < billing_start_month:
            self.stdout.write(
                self.style.WARNING(
                    f'Billing starts {billing_start.isoformat()}; skipping reminders for pre-launch cycle {billing_cycle}.'
                )
            )
            return

        if not dry_run and not getattr(settings, 'META_WA_REMINDERS_ENABLED', False):
            self.stdout.write(
                self.style.WARNING(
                    'WhatsApp arrear/lapse reminders are disabled (META_WA_REMINDERS_ENABLED=False). '
                    'Only OTP messaging is active; aborting live send (use --dry-run to preview).'
                )
            )
            return

        if not dry_run and not is_whatsapp_configured():
            self.stdout.write(
                self.style.WARNING(
                    'Meta WhatsApp Cloud API is not configured (META_WA_PHONE_NUMBER_ID / '
                    'META_WA_ACCESS_TOKEN missing). Aborting live send; use --dry-run to preview.'
                )
            )
            return

        paid_policy_ids = set(
            PaymentAllocation.objects.filter(
                coverage_month=cycle_month_start,
                allocation_status='ALLOCATED',
            ).values_list('policy_id', flat=True)
        )

        # Latest allocated payment date per policy for grace-period day calculation
        latest_alloc_by_policy: dict[int, date] = {}
        for pid, cov_month in (
            PaymentAllocation.objects.filter(
                allocation_status='ALLOCATED',
                coverage_month__gte=billing_start_month,
            )
            .order_by('policy_id', '-coverage_month')
            .values_list('policy_id', 'coverage_month')
        ):
            if pid not in latest_alloc_by_policy:
                latest_alloc_by_policy[pid] = cov_month

        qs = (
            Policy.objects.select_related('member', 'scheme', 'plan')
            .filter(is_complete=True, status__in=['active', 'grace'])
            .order_by('id')
        )
        if scheme_id:
            qs = qs.filter(scheme_id=scheme_id)

        mode_label = 'DRY-RUN' if dry_run else 'LIVE'
        self.stdout.write(
            f'=== WhatsApp Reminders ({mode_label}) | Date: {as_of.isoformat()} | Cycle: {billing_cycle} ==='
        )

        stats = {
            'evaluated': 0,
            'paid_skipped': 0,
            'opted_out_skipped': 0,
            'invalid_phone_skipped': 0,
            'dedup_skipped': 0,
            'arrear_sent': 0,
            'lapse_sent': 0,
            'failed': 0,
        }

        is_launch_month = cycle_month_start == billing_start_month
        sent_this_run = 0
        for policy in qs.iterator(chunk_size=200):
            stats['evaluated'] += 1

            raw_start = policy.start_date or policy.inception_date or as_of
            eff_start = max(raw_start, billing_start)
            if eff_start.replace(day=1) > cycle_month_start:
                continue

            if policy.pk in paid_policy_ids:
                stats['paid_skipped'] += 1
                continue

            member = policy.member
            raw_phone = (getattr(member, 'whatsapp_number', '') or getattr(member, 'phone_number', '') or '').strip() if member else ''
            try:
                phone_e164 = normalize_sa_phone(raw_phone)
            except ValueError:
                stats['invalid_phone_skipped'] += 1
                continue

            if is_phone_opted_out(phone_e164):
                stats['opted_out_skipped'] += 1
                continue

            # Determine if policy is in 31-day grace period vs. approaching 7th / arrears
            last_paid_month = latest_alloc_by_policy.get(policy.pk)
            ref_date = max(last_paid_month, billing_start) if last_paid_month else eff_start
            days_overdue = max(0, (as_of - ref_date).days)

            in_grace = (
                policy.status == 'grace'
                or (not is_launch_month and policy.lapse_warning == 'warning')
                or (31 <= days_overdue <= 62)
            )
            scheme_name = policy.scheme.name if policy.scheme_id and policy.scheme else ''

            if in_grace:
                template = TEMPLATE_LAPSE_WARNING
                if self._already_sent_in_cycle(policy, template, billing_cycle):
                    stats['dedup_skipped'] += 1
                    continue

                days_remaining = max(1, 31 - max(0, days_overdue - 31)) if days_overdue >= 31 else 31
                if dry_run:
                    self.stdout.write(
                        f'  [DRY-RUN lapse_warning] {policy.effective_policy_number} -> {phone_e164} '
                        f'({scheme_name}) | days_remaining={days_remaining}'
                    )
                    stats['lapse_sent'] += 1
                else:
                    log = send_lapse_warning(
                        policy,
                        days_remaining=days_remaining,
                        scheme_name=scheme_name,
                        billing_cycle=billing_cycle,
                    )
                    if log.status == 'sent':
                        stats['lapse_sent'] += 1
                    else:
                        stats['failed'] += 1
            else:
                # Approaching the 7th (days 1..6) or in arrears (day >= 7)
                template = TEMPLATE_ARREAR_REMINDER
                if self._already_sent_in_cycle(policy, template, billing_cycle):
                    stats['dedup_skipped'] += 1
                    continue

                amount_due = self._resolve_amount_due(policy)
                if dry_run:
                    self.stdout.write(
                        f'  [DRY-RUN arrear_reminder] {policy.effective_policy_number} -> {phone_e164} '
                        f'({scheme_name}) | due=R{amount_due:.2f} by {due_date.isoformat()}'
                    )
                    stats['arrear_sent'] += 1
                else:
                    log = send_arrear_reminder(
                        policy,
                        amount_due=amount_due,
                        due_date=due_date,
                        scheme_name=scheme_name,
                        billing_cycle=billing_cycle,
                    )
                    if log.status == 'sent':
                        stats['arrear_sent'] += 1
                    else:
                        stats['failed'] += 1

            sent_this_run += 1
            if limit and sent_this_run >= limit:
                break

        self.stdout.write(
            self.style.SUCCESS(
                f"Done ({mode_label}): evaluated={stats['evaluated']}, "
                f"arrear_sent={stats['arrear_sent']}, lapse_sent={stats['lapse_sent']}, "
                f"paid_skipped={stats['paid_skipped']}, dedup_skipped={stats['dedup_skipped']}, "
                f"opted_out_skipped={stats['opted_out_skipped']}, "
                f"invalid_phone_skipped={stats['invalid_phone_skipped']}, failed={stats['failed']}"
            )
        )
