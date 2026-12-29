"""
Utility functions for policy-related payment and status operations.
"""
import logging
from datetime import date, datetime
from decimal import Decimal
from django.conf import settings
from django.utils import timezone
from django.db import transaction
from django.db.models import Sum

from payments.models import Payment, PaymentAllocation

logger = logging.getLogger(__name__)


def get_billing_start_date() -> date:
    """
    Return the configured global billing start date for the new insurer.
    Defaults to 2027-01-01 (first payment due 7 January 2027).
    """
    raw = getattr(settings, 'LEGACYCORE_BILLING_START_DATE', '2027-01-01')
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        value = raw.strip()
        if value:
            try:
                return datetime.strptime(value, '%Y-%m-%d').date()
            except ValueError:
                pass
    return date(2027, 1, 1)


def get_policy_monthly_premium(policy):
    """Return the monthly retail premium for a policy from its Plan or Policy record."""
    if not policy:
        return Decimal('0.00')
    if policy.plan_id:
        plan_premium = policy.plan.premium or policy.plan.main_premium or Decimal('0.00')
        if plan_premium:
            return Decimal(plan_premium)
    return Decimal(policy.premium_amount or 0)


def update_policy_status(policy):
    """
    Update the policy status and lapse_warning based on completed payments.
    Respects LEGACYCORE_BILLING_START_DATE so no pre-launch arrears/lapses apply.
    """
    if not policy:
        return False

    try:
        with transaction.atomic():
            today = timezone.now().date()
            billing_start = get_billing_start_date()

            monthly_premium = get_policy_monthly_premium(policy)
            latest_payment = Payment.objects.filter(
                policy=policy,
                status='COMPLETED',
            ).order_by('-date').first()

            if policy.status == 'draft':
                if latest_payment and latest_payment.amount >= monthly_premium:
                    policy.status = 'active'
                    policy.lapse_warning = 'none'
                    policy.updated_at = timezone.now()
                    policy.save(update_fields=['status', 'lapse_warning', 'updated_at'])
                elif policy.lapse_warning != 'none':
                    policy.lapse_warning = 'none'
                    policy.updated_at = timezone.now()
                    policy.save(update_fields=['lapse_warning', 'updated_at'])
                return True

            if today < billing_start:
                if policy.status not in ('cancelled', 'claimed', 'draft') and policy.lapse_warning != 'none':
                    policy.lapse_warning = 'none'
                    policy.updated_at = timezone.now()
                    policy.save(update_fields=['lapse_warning', 'updated_at'])
                return True

            if not latest_payment:
                new_warning = 'warning' if (today - billing_start).days > 30 else 'none'
                if policy.lapse_warning != new_warning:
                    policy.lapse_warning = new_warning
                    policy.updated_at = timezone.now()
                    policy.save(update_fields=['lapse_warning', 'updated_at'])
                return True

            ref_date = max(latest_payment.date, billing_start)
            days_since_payment = max(0, (today - ref_date).days)
            lapse_months = getattr(policy.plan, 'lapse_period', 2) if policy.plan_id else 2
            lapse_days = max(60, int(lapse_months or 2) * 30)
            warning_days = max(35, lapse_days - 15)

            if days_since_payment > lapse_days:
                policy.lapse_warning = 'lapsed'
                if policy.status not in ('cancelled', 'claimed', 'draft'):
                    policy.status = 'lapsed'
            elif days_since_payment > warning_days:
                policy.lapse_warning = 'warning'
                if policy.status == 'active':
                    policy.status = 'grace'
            else:
                policy.lapse_warning = 'none'
                if policy.status in ('grace', 'lapsed') and latest_payment.amount >= monthly_premium:
                    policy.status = 'active'

            policy.updated_at = timezone.now()
            policy.save(update_fields=['status', 'lapse_warning', 'updated_at'])
            return True

    except Exception as e:
        logger.error(f"Error updating policy {policy.id} status: {str(e)}")
        return False


def calculate_outstanding_balance(policy):
    """
    Calculate the outstanding balance for the current billing month of a policy.
    Returns R0.00 before LEGACYCORE_BILLING_START_DATE.
    """
    if not policy:
        return Decimal('0.00')

    try:
        today = timezone.now().date()
        billing_start = get_billing_start_date()
        if today < billing_start:
            return Decimal('0.00')

        monthly_premium = get_policy_monthly_premium(policy)
        month_start = today.replace(day=1)

        allocated_total = PaymentAllocation.objects.filter(
            policy=policy,
            coverage_month=month_start,
            allocation_status='ALLOCATED',
        ).aggregate(total=Sum('allocated_amount'))['total'] or Decimal('0.00')

        month_paid_total = Payment.objects.filter(
            policy=policy,
            status='COMPLETED',
            date__gte=month_start,
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        paid = max(Decimal(allocated_total), Decimal(month_paid_total))
        return max(Decimal('0.00'), monthly_premium - paid)
    except Exception as e:
        logger.error(f"Error calculating outstanding balance for policy {policy.id}: {str(e)}")
        return Decimal('0.00')
