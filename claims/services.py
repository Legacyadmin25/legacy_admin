"""
Claims Eligibility & Benefit Validation Engine.
Evaluates policy standing, waiting period (with accidental death waiver),
payment history / lapse window, tier benefit limits, and duplicate claims.
"""
from decimal import Decimal
from dateutil.relativedelta import relativedelta

from django.utils import timezone

from claims.models import Claim
from payments.models import Payment
from reports.services import calculate_age, resolve_dependent_tier


def resolve_insured_life_cover(policy, dependent=None, insured_life_type='main_member'):
    """Resolve the benefit cover limit for either Main Member or a Dependent from Plan / PlanMemberTier."""
    if not policy:
        return Decimal('0.00')
    plan = policy.plan

    if dependent is not None:
        age = calculate_age(dependent.date_of_birth)
        tier = resolve_dependent_tier(plan, dependent.relationship, age=age)
        if tier and Decimal(tier.get('cover_amount') or 0) > 0:
            return Decimal(tier['cover_amount'])

    if insured_life_type == 'spouse' and plan:
        tier = resolve_dependent_tier(plan, 'Spouse')
        if tier and Decimal(tier.get('cover_amount') or 0) > 0:
            return Decimal(tier['cover_amount'])

    if policy.cover_amount and Decimal(policy.cover_amount) > 0:
        return Decimal(policy.cover_amount)
    if plan and plan.main_cover:
        return Decimal(plan.main_cover)
    return Decimal('0.00')


def evaluate_claim_eligibility(
    policy,
    dependent=None,
    insured_life_type='main_member',
    date_of_death=None,
    cause_of_death='natural',
    claim_amount=None,
    exclude_claim_id=None,
):
    """
    Evaluate all key underwriting & policy eligibility criteria for a claim.
    Returns a JSON-serializable dict:
      {
        'eligible': bool,
        'status_label': 'ELIGIBLE' | 'WARNING' | 'INELIGIBLE',
        'suggested_cover': str (decimal),
        'checks': [{'code', 'label', 'status': 'PASS'|'WARN'|'FAIL', 'detail'}],
      }
    """
    checks = []
    has_fail = False
    has_warn = False

    def _add(code, label, status, detail):
        nonlocal has_fail, has_warn
        if status == 'FAIL':
            has_fail = True
        elif status == 'WARN':
            has_warn = True
        checks.append({'code': code, 'label': label, 'status': status, 'detail': detail})

    if not policy:
        _add('policy', 'Linked Policy', 'FAIL', 'No policy is linked to this claim.')
        return {
            'eligible': False,
            'status_label': 'INELIGIBLE',
            'suggested_cover': '0.00',
            'checks': checks,
        }

    # 1. Policy Status Check
    st = (policy.status or 'active').lower()
    if st in ('cancelled', 'lapsed', 'claimed'):
        _add('policy_status', 'Policy Status', 'FAIL', f"Policy status is '{policy.get_status_display()}' — not eligible for new payout.")
    elif st == 'grace':
        _add('policy_status', 'Policy Status', 'WARN', "Policy is currently in Grace Period — verify arrears before settlement.")
    else:
        _add('policy_status', 'Policy Status', 'PASS', f"Policy is {policy.get_status_display()}.")

    # 2. Waiting Period Check (Accidental death waives natural waiting period)
    ref_date = date_of_death or timezone.localdate()
    plan = policy.plan
    waiting_months = int(getattr(plan, 'waiting_period', 0) or 0) if plan else 0
    effective_cover_date = policy.cover_date
    if not effective_cover_date and policy.inception_date and waiting_months > 0:
        effective_cover_date = policy.inception_date + relativedelta(months=waiting_months)

    if (cause_of_death or '').lower() == 'accidental':
        _add('waiting_period', 'Waiting Period', 'PASS', 'Accidental death — standard natural-cause waiting period waived.')
    elif effective_cover_date and ref_date < effective_cover_date:
        _add(
            'waiting_period',
            'Waiting Period',
            'FAIL',
            f"Incident date ({ref_date}) is before cover effective date ({effective_cover_date}; {waiting_months}-month waiting period).",
        )
    else:
        _add(
            'waiting_period',
            'Waiting Period',
            'PASS',
            f"Waiting period satisfied (cover effective {effective_cover_date or policy.start_date or 'immediately'}).",
        )

    # 3. Payment Standing Check
    completed_payments = Payment.objects.filter(policy=policy, status='COMPLETED').order_by('-date')
    latest_payment = completed_payments.first()
    lapse_months = int(getattr(plan, 'lapse_period', 2) or 2) if plan else 2
    lapse_days = max(60, lapse_months * 30)

    if not latest_payment:
        _add('payment_standing', 'Payment Standing', 'FAIL', 'No completed premium payments found on this policy.')
    else:
        days_since = (ref_date - latest_payment.date).days
        if days_since > lapse_days:
            _add(
                'payment_standing',
                'Payment Standing',
                'FAIL',
                f"Last completed payment was {latest_payment.date} ({days_since} days prior — exceeds {lapse_days}-day lapse window).",
            )
        elif days_since > max(35, lapse_days - 15):
            _add(
                'payment_standing',
                'Payment Standing',
                'WARN',
                f"Last completed payment was {latest_payment.date} ({days_since} days prior — verify current month payment).",
            )
        else:
            _add(
                'payment_standing',
                'Payment Standing',
                'PASS',
                f"Premiums up to date (last completed payment: {latest_payment.date}, R{latest_payment.amount:.2f}).",
            )

    # 4. Benefit Cover Limit Check
    suggested_cover = resolve_insured_life_cover(policy, dependent=dependent, insured_life_type=insured_life_type)
    amt = Decimal(str(claim_amount)) if claim_amount not in (None, '') else suggested_cover
    if suggested_cover > 0 and amt > suggested_cover:
        _add(
            'benefit_limit',
            'Benefit Cover Limit',
            'WARN',
            f"Claimed amount (R{amt:.2f}) exceeds plan cover limit (R{suggested_cover:.2f}).",
        )
    elif suggested_cover > 0:
        _add(
            'benefit_limit',
            'Benefit Cover Limit',
            'PASS',
            f"Claimed amount (R{amt:.2f}) is within plan cover limit (R{suggested_cover:.2f}).",
        )
    else:
        _add('benefit_limit', 'Benefit Cover Limit', 'WARN', 'Plan cover amount is R0.00 — confirm benefit manually.')

    # 5. Duplicate Claim Check
    dup_qs = Claim.objects.filter(policy=policy).exclude(status=Claim.REJECTED)
    if exclude_claim_id:
        dup_qs = dup_qs.exclude(pk=exclude_claim_id)
    if dependent is not None:
        dup_qs = dup_qs.filter(dependent=dependent)
    else:
        dup_qs = dup_qs.filter(dependent__isnull=True, insured_life_type=insured_life_type)

    if dup_qs.exists():
        existing = dup_qs.first()
        _add(
            'duplicate_claim',
            'Duplicate Claim Check',
            'FAIL',
            f"Existing {existing.get_status_display()} claim ({existing.claim_number}) already logged for this insured life.",
        )
    else:
        _add('duplicate_claim', 'Duplicate Claim Check', 'PASS', 'No duplicate claim found for this insured life.')

    status_label = 'INELIGIBLE' if has_fail else ('WARNING' if has_warn else 'ELIGIBLE')
    return {
        'eligible': not has_fail,
        'status_label': status_label,
        'suggested_cover': f"{suggested_cover:.2f}",
        'checks': checks,
    }
