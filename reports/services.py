"""
Shared rate-resolution, data-quality validation, sub-policy expansion, and
reconciliation services for policy administration reports and imports.
"""
from datetime import date
from decimal import Decimal
import re

from django.db.models import Q, Sum, Count
from django.utils import timezone


def calculate_age(dob, on_date=None):
    """Calculate age in completed years from a date of birth."""
    if not dob:
        return None
    ref = on_date or timezone.now().date()
    return ref.year - dob.year - ((ref.month, ref.day) < (dob.month, dob.day))


def luhn_sa_id_valid(id_number):
    """Validate a 13-digit South African ID number using the Luhn checksum."""
    raw = (id_number or '').strip()
    if not re.fullmatch(r'\d{13}', raw):
        return False
    odd_sum = sum(int(raw[i]) for i in range(0, 12, 2))
    even_digits = ''.join(raw[i] for i in range(1, 12, 2))
    even_doubled = str(int(even_digits) * 2)
    even_sum = sum(int(d) for d in even_doubled)
    total = odd_sum + even_sum
    check_digit = (10 - (total % 10)) % 10
    return check_digit == int(raw[12])


def normalize_relationship(value):
    """Normalize relationship strings to canonical categories."""
    raw = (value or '').strip().lower()
    if not raw or 'main' in raw or 'principal' in raw or 'member' == raw:
        return 'Main member'
    if 'spouse' in raw or 'partner' in raw or 'wife' in raw or 'husband' in raw:
        return 'Spouse'
    if 'extended child' in raw or 'rider' in raw:
        return 'Extended Child'
    if 'child' in raw or 'son' in raw or 'daughter' in raw:
        return 'Child'
    if 'adult' in raw:
        return 'Adult'
    if 'extend' in raw or 'parent' in raw or 'mother' in raw or 'father' in raw or 'in-law' in raw or 'brother' in raw or 'sister' in raw or 'family' in raw:
        return 'Extended'
    return (value or '').strip()


def validate_insured_life(
    relationship,
    first_name,
    last_name,
    id_number='',
    passport_number='',
    dob=None,
    plan_name='',
):
    """
    Row-level data quality check modeled on LGGS Column Y validation.
    Returns (status, notes) where status is 'OK', 'WARNING', or 'ERROR'.
    """
    rel_norm = (relationship or '').strip().lower()
    is_main = 'main' in rel_norm or rel_norm == ''
    is_spouse = 'spouse' in rel_norm or 'partner' in rel_norm

    errors = []
    warnings = []

    if not (relationship or '').strip():
        errors.append('Missing Relationship Type')

    fn = (first_name or '').strip()
    ln = (last_name or '').strip()
    if not fn and not ln:
        errors.append('Missing Surname & Full Names')
    elif not ln:
        errors.append('Missing Surname')
    elif not fn:
        errors.append('Missing Full Names')

    clean_id = (id_number or '').strip()
    clean_passport = (passport_number or '').strip()
    has_dob = bool(dob)

    if not clean_id and not clean_passport:
        if is_main or is_spouse:
            role_label = 'Main Member' if is_main else 'Spouse'
            warnings.append(f'Missing ID/Passport (recommended for {role_label})')
        elif not has_dob:
            errors.append('Missing ID Number and Date of Birth')
    elif clean_id:
        is_valid_13 = bool(re.fullmatch(r'\d{13}', clean_id)) and luhn_sa_id_valid(clean_id)
        if not is_valid_13:
            if is_main or is_spouse:
                if not re.fullmatch(r'\d{13}', clean_id):
                    errors.append('Invalid ID Number (must be 13 digits)')
                else:
                    errors.append('Invalid ID Number (failed Luhn checksum)')
            elif has_dob:
                warnings.append('Incomplete/unverified ID (using Date of Birth)')
            else:
                errors.append('Invalid ID Number and missing Date of Birth')

    if not has_dob and (clean_id or is_main or is_spouse):
        warnings.append('Missing Date of Birth')

    if is_main and not (plan_name or '').strip():
        errors.append('Missing Plan Name')

    if errors:
        return 'ERROR', '; '.join(errors + warnings)
    if warnings:
        return 'WARNING', '; '.join(warnings)
    return 'OK', 'OK'


def get_plan_rate_breakdown(plan, policy=None):
    """
    Extract complete rate & fee distribution from a Plan (as configured in Plan Creator).
    Returns a dict of Decimal values including wholesale_amount, underwriter_premium,
    legacy_guard_portion, and net_margin_pct.
    """
    zero = Decimal('0.00')
    if not plan:
        retail_prem = Decimal(getattr(policy, 'premium_amount', 0) or 0)
        retail_cover = Decimal(getattr(policy, 'cover_amount', 0) or 0)
        return {
            'underwriter': '',
            'insurer_plan_name': '',
            'insurer_plan_code': '',
            'client_plan_name': '',
            'retail_premium': retail_prem,
            'retail_cover': retail_cover,
            'net_risk_rate': zero,
            'underwriter_premium': zero,
            'underwriter_cover': zero,
            'binder_rate': zero,
            'admin_fee': zero,
            'scheme_fee': zero,
            'branch_fee': zero,
            'manager_fee': zero,
            'cash_payout': zero,
            'loyalty_programme': zero,
            'service_fee': zero,
            'penalty_fee': zero,
            'other_fees': zero,
            'agent_commission': zero,
            'wholesale_amount': zero,
            'executive_spread': zero,
            'branch_markup': zero,
            'branch_margin_pct': zero,
            'scheme_markup': retail_prem,
            'scheme_margin_pct': Decimal('100.00') if retail_prem > zero else zero,
            'legacy_guard_portion': zero,
            'net_margin_pct': zero,
            'waiting_period': 0,
            'lapse_period': 2,
        }

    retail_premium = Decimal(plan.premium or plan.main_premium or (policy.premium_amount if policy else 0) or 0)
    retail_cover = Decimal(plan.main_cover or (policy.cover_amount if policy else 0) or 0)
    net_risk_rate = Decimal(plan.main_uw_premium or 0)
    uw_cover = plan.insurer_uw_cover
    raw_binder = Decimal(getattr(plan, 'binder_rate', 0) or 0)
    binder_rate = raw_binder if raw_binder > zero else net_risk_rate
    admin_fee = Decimal(plan.admin_fee or 0)
    scheme_fee = Decimal(plan.scheme_fee or 0)
    branch_fee = Decimal(plan.office_fee or 0)
    manager_fee = Decimal(plan.manager_fee or 0)
    cash_payout = Decimal(plan.cash_payout or 0)
    loyalty_programme = Decimal(plan.loyalty_programme or 0)
    service_fee = Decimal(plan.service_fee or 0)
    penalty_fee = Decimal(plan.penalty_fee or 0)
    other_fees = Decimal(plan.other_fees or 0)
    agent_commission = Decimal(plan.agent_commission or 0)

    explicit_wholesale = Decimal(getattr(plan, 'wholesale_rate', 0) or 0)
    if explicit_wholesale > zero:
        wholesale_amount = explicit_wholesale
    else:
        wholesale_amount = (
            binder_rate
            + admin_fee
            + scheme_fee
            + branch_fee
            + manager_fee
            + cash_payout
            + loyalty_programme
            + service_fee
            + other_fees
        )
        # If plan is flagged wholesale and no itemized fees were entered, use plan.premium as wholesale
        if wholesale_amount == zero and getattr(plan, 'is_wholesale', False) and retail_premium > zero:
            wholesale_amount = retail_premium

    executive_spread = binder_rate - net_risk_rate
    branch_markup = wholesale_amount - binder_rate
    scheme_markup = retail_premium - wholesale_amount
    legacy_guard_portion = wholesale_amount - net_risk_rate

    net_margin_pct = (
        ((legacy_guard_portion / wholesale_amount) * Decimal('100')).quantize(Decimal('0.01'))
        if wholesale_amount > zero
        else zero
    )
    branch_margin_pct = (
        ((branch_markup / wholesale_amount) * Decimal('100')).quantize(Decimal('0.01'))
        if wholesale_amount > zero
        else zero
    )
    scheme_margin_pct = (
        ((scheme_markup / retail_premium) * Decimal('100')).quantize(Decimal('0.01'))
        if retail_premium > zero
        else zero
    )

    return {
        'underwriter': plan.insurer_underwriter,
        'insurer_plan_name': plan.insurer_plan_name,
        'insurer_plan_code': plan.insurer_plan_code,
        'client_plan_name': plan.name or '',
        'retail_premium': retail_premium,
        'retail_cover': retail_cover,
        'net_risk_rate': net_risk_rate,
        'underwriter_premium': net_risk_rate,
        'underwriter_cover': uw_cover,
        'binder_rate': binder_rate,
        'admin_fee': admin_fee,
        'scheme_fee': scheme_fee,
        'branch_fee': branch_fee,
        'manager_fee': manager_fee,
        'cash_payout': cash_payout,
        'loyalty_programme': loyalty_programme,
        'service_fee': service_fee,
        'penalty_fee': penalty_fee,
        'other_fees': other_fees,
        'agent_commission': agent_commission,
        'wholesale_amount': wholesale_amount,
        'executive_spread': executive_spread,
        'branch_markup': branch_markup,
        'branch_margin_pct': branch_margin_pct,
        'scheme_markup': scheme_markup,
        'scheme_margin_pct': scheme_margin_pct,
        'legacy_guard_portion': legacy_guard_portion,
        'net_margin_pct': net_margin_pct,
        'waiting_period': int(plan.waiting_period or 0),
        'lapse_period': int(plan.lapse_period or 2),
    }


def resolve_dependent_tier(plan, relationship, age=None):
    """
    Match a dependent against PlanMemberTier (Plan Creator tiers) first,
    then schemes.PlanTier, using normalized relationship type and age bracket.
    Returns dict with retail_premium, cover_amount, uw_premium, uw_cover or None.
    """
    if not plan:
        return None

    rel_norm = normalize_relationship(relationship)
    target_types = {rel_norm.lower()}
    if rel_norm == 'Extended':
        target_types.update({'extended', 'extended family', 'adult'})
    elif rel_norm == 'Child':
        target_types.update({'child', 'children'})
    elif rel_norm == 'Spouse':
        target_types.update({'spouse', 'partner'})

    # 1) Check settings_app.PlanMemberTier (related_name='tiers')
    member_tiers = list(plan.tiers.all()) if hasattr(plan, 'tiers') else []
    for tier in member_tiers:
        if (tier.user_type or '').strip().lower() in target_types:
            if age is None or (tier.age_from <= age <= tier.age_to):
                return {
                    'retail_premium': Decimal(tier.premium or 0),
                    'cover_amount': Decimal(tier.cover or 0),
                    'uw_premium': Decimal(tier.underwriter_premium or 0),
                    'uw_cover': Decimal(tier.underwriter_cover or 0),
                    'wholesale_rate': Decimal(getattr(tier, 'wholesale_rate', 0) or 0),
                    'binder_rate': Decimal(getattr(tier, 'binder_rate', 0) or 0),
                }

    # 2) Fallback to schemes.PlanTier (related_name='plan_tiers')
    plan_tiers = list(plan.plan_tiers.all()) if hasattr(plan, 'plan_tiers') else []
    for tier in plan_tiers:
        if (tier.user_type or '').strip().lower() in target_types:
            if age is None or (tier.age_from <= age <= tier.age_to):
                return {
                    'retail_premium': Decimal(tier.premium_amount or 0),
                    'cover_amount': Decimal(tier.cover_amount or 0),
                    'uw_premium': Decimal(tier.uw_premium or 0),
                    'uw_cover': Decimal(tier.uw_cover or 0),
                    'wholesale_rate': Decimal(getattr(tier, 'wholesale_rate', 0) or 0),
                    'binder_rate': Decimal(getattr(tier, 'binder_rate', 0) or 0),
                }

    return None


def find_related_sub_policies(policy, candidate_queryset=None):
    """
    Given a base policy, return [policy] plus any linked sub-policies via either:
    - parent_policy FK, OR
    - matching base_policy_number in the same scheme (e.g. GFS102 -> GFS102-1, GFS102/1).
    """
    from members.models import Policy

    qs = candidate_queryset if candidate_queryset is not None else Policy.objects.select_related(
        'member', 'scheme', 'scheme__branch', 'plan', 'plan__master_plan', 'underwritten_by'
    )
    base_no = policy.base_policy_number or Policy.extract_base_policy_number(
        policy.membership_number or policy.policy_number or ''
    )

    query = Q(pk=policy.pk) | Q(parent_policy=policy)
    if base_no and policy.scheme_id:
        query |= Q(scheme_id=policy.scheme_id, base_policy_number=base_no)

    return list(qs.filter(query).distinct().order_by('policy_number', 'membership_number', 'id'))


def build_insurer_bordereau_rows(allocations_qs, expand_sub_policies=True, candidate_policies_qs=None):
    """
    Build Insurer Bordereau rows from allocated payments for a month,
    optionally expanding linked -1/-2 or /1//2 sub-policies just like the LGGS Bordereau.
    Returns (rows, summary).
    """
    rows = []
    seen_policy_ids = set()
    allocations_list = list(allocations_qs)

    # Pass 1: emit all directly allocated policies first so allocated sub-policies keep their real amount
    for allocation in allocations_list:
        policy = allocation.policy
        if not policy or policy.pk in seen_policy_ids:
            continue
        seen_policy_ids.add(policy.pk)
        primary_plan = allocation.plan or policy.plan
        wholesale = allocation.wholesale_amount
        uw_payable = Decimal(allocation.underwriter_premium or 0)
        lg_portion = allocation.legacy_guard_portion
        margin_pct = allocation.net_margin_pct
        is_sub = bool(policy.parent_policy_id)
        rows.append({
            'policy_id': policy.pk,
            'policy_number': policy.effective_policy_number,
            'underwriter_policy_number': policy.underwriter_policy_number or '',
            'base_policy_number': policy.base_policy_number or policy.effective_policy_number,
            'is_sub_policy': is_sub,
            'scheme_name': allocation.scheme.name if allocation.scheme else '',
            'sub_branch': policy.member_branch or '',
            'branch_name': allocation.branch.name if allocation.branch else '',
            'underwriter': allocation.underwriter_name or (primary_plan.insurer_underwriter if primary_plan else ''),
            'main_member': f"{allocation.member.first_name} {allocation.member.last_name}".strip(),
            'plan_name': primary_plan.insurer_plan_name if primary_plan else (allocation.product_name or ''),
            'client_plan_name': allocation.product_name or (primary_plan.name if primary_plan else ''),
            'plan_code': primary_plan.insurer_plan_code if primary_plan else '',
            'underwriter_cover': primary_plan.insurer_uw_cover if primary_plan else Decimal('0.00'),
            'payment_date': allocation.payment.date,
            'payment_method': (
                f"{allocation.payment.get_payment_method_display()} (Sub-policy)"
                if is_sub
                else allocation.payment.get_payment_method_display()
            ),
            'allocated_amount': Decimal(allocation.allocated_amount or 0),
            'retail_premium': Decimal(allocation.retail_premium or 0),
            'wholesale_premium': wholesale,
            'underwriter_payable': uw_payable,
            'legacy_guard_portion': lg_portion,
            'net_margin_pct': margin_pct,
            'agent_commission': Decimal(allocation.agent_commission or 0),
            'agent_name': allocation.agent_name,
        })

    # Pass 2: expand any linked sub-policies that do not yet have their own direct allocation
    if expand_sub_policies:
        for allocation in allocations_list:
            policy = allocation.policy
            if not policy:
                continue
            related = find_related_sub_policies(policy, candidate_queryset=candidate_policies_qs)
            for sub in related:
                if sub.pk in seen_policy_ids or sub.status in ('cancelled', 'claimed', 'lapsed', 'draft'):
                    continue
                seen_policy_ids.add(sub.pk)
                rates = get_plan_rate_breakdown(sub.plan, sub)
                rows.append({
                    'policy_id': sub.pk,
                    'policy_number': sub.effective_policy_number,
                    'underwriter_policy_number': sub.underwriter_policy_number or '',
                    'base_policy_number': sub.base_policy_number or policy.base_policy_number,
                    'is_sub_policy': True,
                    'scheme_name': sub.scheme.name if sub.scheme else '',
                    'sub_branch': sub.member_branch or '',
                    'branch_name': sub.scheme.branch.name if sub.scheme and sub.scheme.branch_id else '',
                    'underwriter': rates['underwriter'],
                    'main_member': f"{sub.member.first_name} {sub.member.last_name}".strip(),
                    'plan_name': sub.plan.insurer_plan_name if sub.plan else '',
                    'client_plan_name': sub.plan.name if sub.plan else '',
                    'plan_code': sub.plan.insurer_plan_code if sub.plan else '',
                    'underwriter_cover': sub.plan.insurer_uw_cover if sub.plan else Decimal('0.00'),
                    'payment_date': allocation.payment.date,
                    'payment_method': f"{allocation.payment.get_payment_method_display()} (Sub-policy)",
                    'allocated_amount': Decimal('0.00'),
                    'retail_premium': rates['retail_premium'],
                    'wholesale_premium': rates['wholesale_amount'],
                    'underwriter_payable': rates['underwriter_premium'],
                    'legacy_guard_portion': rates['legacy_guard_portion'],
                    'net_margin_pct': rates['net_margin_pct'],
                    'agent_commission': rates['agent_commission'],
                    'agent_name': sub.underwritten_by.full_name if sub.underwritten_by else '',
                })

    zero = Decimal('0.00')
    total_allocated = sum((r['allocated_amount'] for r in rows), zero)
    total_wholesale = sum((r['wholesale_premium'] for r in rows), zero)
    total_uw = sum((r['underwriter_payable'] for r in rows), zero)
    total_lg = sum((r['legacy_guard_portion'] for r in rows), zero)
    total_commission = sum((r['agent_commission'] for r in rows), zero)
    overall_margin = (
        ((total_lg / total_wholesale) * Decimal('100')).quantize(Decimal('0.01'))
        if total_wholesale > zero
        else zero
    )

    # Underwriter breakdown for insurer remittances
    uw_map = {}
    for r in rows:
        uw_key = r['underwriter'] or 'Unassigned Underwriter'
        bucket = uw_map.setdefault(uw_key, {
            'underwriter': uw_key,
            'policy_count': 0,
            'wholesale_premium': zero,
            'underwriter_payable': zero,
            'legacy_guard_portion': zero,
        })
        bucket['policy_count'] += 1
        bucket['wholesale_premium'] += r['wholesale_premium']
        bucket['underwriter_payable'] += r['underwriter_payable']
        bucket['legacy_guard_portion'] += r['legacy_guard_portion']

    summary = {
        'paid_policy_count': len(rows),
        'sub_policy_count': sum(1 for r in rows if r['is_sub_policy']),
        'total_allocated': total_allocated,
        'total_wholesale': total_wholesale,
        'total_underwriter_payable': total_uw,
        'total_legacy_guard_portion': total_lg,
        'total_agent_commission': total_commission,
        'net_margin_pct': overall_margin,
        'underwriter_breakdown': sorted(uw_map.values(), key=lambda x: x['underwriter']),
    }
    return rows, summary


def build_profit_and_potential_summary(
    cover_month,
    schemes_qs,
    policies_qs,
    allocations_qs,
    unmatched_count=0,
):
    """
    Build combined Profit & Reconciliation Summary (actual paid) AND
    Potential Premiums Summary (full active book) per Scheme.
    """
    zero = Decimal('0.00')
    scheme_rows = {}

    for scheme in schemes_qs:
        scheme_rows[scheme.pk] = {
            'scheme_id': scheme.pk,
            'scheme_name': scheme.name,
            'branch_name': scheme.branch.name if scheme.branch_id else '',
            'potential_policies': 0,
            'potential_retail': zero,
            'potential_wholesale': zero,
            'potential_uw': zero,
            'potential_lg_portion': zero,
            'potential_margin_pct': zero,
            'paid_policies': 0,
            'actual_allocated': zero,
            'actual_wholesale': zero,
            'actual_uw': zero,
            'actual_lg_portion': zero,
            'actual_margin_pct': zero,
            'actual_commission': zero,
            'collection_rate_pct': zero,
            'book_share_pct': zero,
            'underpriced_warning': False,
        }

    # 1) Potential book from all active policies
    for policy in policies_qs.exclude(status__in=['cancelled', 'claimed', 'draft']):
        if not policy.scheme_id or policy.scheme_id not in scheme_rows:
            continue
        row = scheme_rows[policy.scheme_id]
        rates = get_plan_rate_breakdown(policy.plan, policy)
        row['potential_policies'] += 1
        row['potential_retail'] += rates['retail_premium']
        row['potential_wholesale'] += rates['wholesale_amount']
        row['potential_uw'] += rates['underwriter_premium']
        row['potential_lg_portion'] += rates['legacy_guard_portion']

    # 2) Actual paid allocations for selected month
    for alloc in allocations_qs:
        if not alloc.scheme_id or alloc.scheme_id not in scheme_rows:
            continue
        row = scheme_rows[alloc.scheme_id]
        row['paid_policies'] += 1
        row['actual_allocated'] += Decimal(alloc.allocated_amount or 0)
        row['actual_wholesale'] += alloc.wholesale_amount
        row['actual_uw'] += Decimal(alloc.underwriter_premium or 0)
        row['actual_lg_portion'] += alloc.legacy_guard_portion
        row['actual_commission'] += Decimal(alloc.agent_commission or 0)

    ordered_rows = sorted(scheme_rows.values(), key=lambda r: r['scheme_name'])
    total_potential_wholesale = sum((r['potential_wholesale'] for r in ordered_rows), zero)

    for row in ordered_rows:
        if row['potential_wholesale'] > zero:
            row['potential_margin_pct'] = (
                (row['potential_lg_portion'] / row['potential_wholesale']) * Decimal('100')
            ).quantize(Decimal('0.01'))
        if row['actual_wholesale'] > zero:
            row['actual_margin_pct'] = (
                (row['actual_lg_portion'] / row['actual_wholesale']) * Decimal('100')
            ).quantize(Decimal('0.01'))
        if row['potential_policies'] > 0:
            row['collection_rate_pct'] = (
                (Decimal(row['paid_policies']) / Decimal(row['potential_policies'])) * Decimal('100')
            ).quantize(Decimal('0.01'))
        if total_potential_wholesale > zero:
            row['book_share_pct'] = (
                (row['potential_wholesale'] / total_potential_wholesale) * Decimal('100')
            ).quantize(Decimal('0.01'))
        row['underpriced_warning'] = (
            (row['potential_policies'] > 0 and row['potential_lg_portion'] < zero)
            or (row['paid_policies'] > 0 and row['actual_lg_portion'] < zero)
        )

    # Filter out completely empty schemes only if they have neither policies nor payments
    active_rows = [r for r in ordered_rows if r['potential_policies'] > 0 or r['paid_policies'] > 0]

    totals = {
        'cover_month': cover_month,
        'potential_policies': sum(r['potential_policies'] for r in active_rows),
        'potential_retail': sum((r['potential_retail'] for r in active_rows), zero),
        'potential_wholesale': total_potential_wholesale,
        'potential_uw': sum((r['potential_uw'] for r in active_rows), zero),
        'potential_lg_portion': sum((r['potential_lg_portion'] for r in active_rows), zero),
        'paid_policies': sum(r['paid_policies'] for r in active_rows),
        'actual_allocated': sum((r['actual_allocated'] for r in active_rows), zero),
        'actual_wholesale': sum((r['actual_wholesale'] for r in active_rows), zero),
        'actual_uw': sum((r['actual_uw'] for r in active_rows), zero),
        'actual_lg_portion': sum((r['actual_lg_portion'] for r in active_rows), zero),
        'actual_commission': sum((r['actual_commission'] for r in active_rows), zero),
        'unmatched_policies': unmatched_count,
        'underpriced_schemes_count': sum(1 for r in active_rows if r['underpriced_warning']),
    }
    totals['potential_margin_pct'] = (
        ((totals['potential_lg_portion'] / totals['potential_wholesale']) * Decimal('100')).quantize(Decimal('0.01'))
        if totals['potential_wholesale'] > zero
        else zero
    )
    totals['actual_margin_pct'] = (
        ((totals['actual_lg_portion'] / totals['actual_wholesale']) * Decimal('100')).quantize(Decimal('0.01'))
        if totals['actual_wholesale'] > zero
        else zero
    )
    totals['collection_rate_pct'] = (
        ((Decimal(totals['paid_policies']) / Decimal(totals['potential_policies'])) * Decimal('100')).quantize(Decimal('0.01'))
        if totals['potential_policies'] > 0
        else zero
    )

    return active_rows, totals
