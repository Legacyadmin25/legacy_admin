"""
Utility functions for policy-related payment and status operations.
"""
import logging
from decimal import Decimal
from django.utils import timezone
from django.db import transaction
from django.db.models import Sum

from payments.models import Payment

logger = logging.getLogger(__name__)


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
    """
    if not policy:
        return False

    try:
        with transaction.atomic():
            monthly_premium = get_policy_monthly_premium(policy)
            latest_payment = Payment.objects.filter(
                policy=policy,
                status='COMPLETED',
            ).order_by('-date').first()

            if not latest_payment:
                policy.lapse_warning = 'warning'
                policy.updated_at = timezone.now()
                policy.save(update_fields=['lapse_warning', 'updated_at'])
                return True

            days_since_payment = (timezone.now().date() - latest_payment.date).days
            lapse_months = getattr(policy.plan, 'lapse_period', 2) if policy.plan_id else 2
            lapse_days = max(60, int(lapse_months or 2) * 30)
            warning_days = max(35, lapse_days - 15)

            if days_since_payment > lapse_days:
                policy.lapse_warning = 'lapsed'
                if policy.status not in ('cancelled', 'claimed'):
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
    """
    if not policy:
        return Decimal('0.00')

    try:
        monthly_premium = get_policy_monthly_premium(policy)
        today = timezone.now().date()
        month_start = today.replace(day=1)

        month_paid = Payment.objects.filter(
            policy=policy,
            status='COMPLETED',
            date__gte=month_start,
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        return max(Decimal('0.00'), monthly_premium - Decimal(month_paid))
    except Exception as e:
        logger.error(f"Error calculating outstanding balance for policy {policy.id}: {str(e)}")
        return Decimal('0.00')
