"""Centralized policy pricing, tier resolution, and dependent allowance helpers."""

from decimal import Decimal, ROUND_HALF_UP
from django.utils import timezone

from schemes.models import PlanTier
from settings_app.models import PlanMemberTier

CENT = Decimal('0.01')


def _to_money(value):
    if value is None or value == '':
        return Decimal('0.00')
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def calculate_age(dob, as_of=None):
    """Return integer age in years for a date of birth, or None if missing."""
    if not dob:
        return None
    today = as_of or timezone.now().date()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def get_plan_retail_base_premium(plan):
    """Return the plan's retail base monthly premium as a Decimal."""
    if not plan:
        return Decimal('0.00')
    if hasattr(plan, 'effective_retail_rate'):
        return _to_money(plan.effective_retail_rate)
    return _to_money(plan.premium or plan.main_premium or 0)


def _canonical_role_for_tier(raw_user_type):
    val = (raw_user_type or '').strip().lower()
    if val == 'spouse':
        return 'Spouse'
    if val == 'child':
        return 'Child'
    if val in ('extended', 'adult', 'extended child', 'extended family'):
        return 'Extended Family'
    if val == 'main':
        return 'Main Member'
    return raw_user_type


def get_plan_tiers(plan):
    """
    Return normalized tier dictionaries for a plan.
    Uses PlanMemberTier (Plan Creator / Executive Importer) as the primary source,
    falling back to schemes.PlanTier only if PlanMemberTier has no rows.
    """
    if not plan or not getattr(plan, 'pk', None):
        return []

    member_tiers = list(
        PlanMemberTier.objects.filter(plan=plan).order_by('user_type', 'age_from', 'age_to')
    )
    if member_tiers:
        return [
            {
                'id': t.pk,
                'user_type': t.user_type,
                'canonical_role': _canonical_role_for_tier(t.user_type),
                'age_from': int(t.age_from or 0),
                'age_to': int(t.age_to or 0),
                'cover': float(_to_money(t.cover)),
                'premium': float(_to_money(t.premium)),
                'cover_decimal': _to_money(t.cover),
                'premium_decimal': _to_money(t.premium),
            }
            for t in member_tiers
        ]

    legacy_tiers = list(
        PlanTier.objects.filter(plan=plan).order_by('user_type', 'age_from', 'age_to')
    )
    return [
        {
            'id': t.pk,
            'user_type': t.get_user_type_display(),
            'canonical_role': _canonical_role_for_tier(t.user_type),
            'age_from': int(t.age_from or 0),
            'age_to': int(t.age_to or 0),
            'cover': float(_to_money(t.cover_amount)),
            'premium': float(_to_money(t.premium_amount)),
            'cover_decimal': _to_money(t.cover_amount),
            'premium_decimal': _to_money(t.premium_amount),
        }
        for t in legacy_tiers
    ]


def resolve_dependent_tier(plan, relationship, age):
    """
    Match a dependent (Spouse, Child, Extended Family) and age against a plan's tiers.
    Returns cover_amount, premium_amount, is_included, out_of_age_range, and tier info.
    """
    if not plan:
        return {
            'cover_amount': Decimal('0.00'),
            'premium_amount': Decimal('0.00'),
            'is_included': True,
            'out_of_age_range': False,
            'allowed_age_range': None,
            'matched_tier': None,
        }

    canonical_role = _canonical_role_for_tier(relationship)
    tiers = [t for t in get_plan_tiers(plan) if t['canonical_role'] == canonical_role]

    if not tiers:
        min_age = int(getattr(plan, 'dependent_min_age', 0) or 0)
        max_age = int(getattr(plan, 'dependent_max_age', 99) or 99)
        if age is not None and (age < min_age or age > max_age):
            return {
                'cover_amount': Decimal('0.00'),
                'premium_amount': Decimal('0.00'),
                'is_included': True,
                'out_of_age_range': True,
                'allowed_age_range': (min_age, max_age),
                'matched_tier': None,
            }
        return {
            'cover_amount': _to_money(plan.main_cover or 0),
            'premium_amount': Decimal('0.00'),
            'is_included': True,
            'out_of_age_range': False,
            'allowed_age_range': (min_age, max_age),
            'matched_tier': None,
        }

    if age is None:
        return {
            'cover_amount': Decimal('0.00'),
            'premium_amount': Decimal('0.00'),
            'is_included': False,
            'out_of_age_range': True,
            'allowed_age_range': (min(t['age_from'] for t in tiers), max(t['age_to'] for t in tiers)),
            'matched_tier': None,
        }

    if canonical_role == 'Extended Family':
        ext_child_matches = [
            t for t in tiers
            if t['user_type'].lower() == 'extended child' and t['age_from'] <= age <= t['age_to']
        ]
        other_matches = [
            t for t in tiers
            if t['user_type'].lower() != 'extended child' and t['age_from'] <= age <= t['age_to']
        ]
        matches = ext_child_matches or other_matches
    else:
        matches = [t for t in tiers if t['age_from'] <= age <= t['age_to']]

    if not matches:
        return {
            'cover_amount': Decimal('0.00'),
            'premium_amount': Decimal('0.00'),
            'is_included': False,
            'out_of_age_range': True,
            'allowed_age_range': (min(t['age_from'] for t in tiers), max(t['age_to'] for t in tiers)),
            'matched_tier': None,
        }

    matched = matches[0]
    premium_amt = matched['premium_decimal']
    cover_amt = matched['cover_decimal']
    return {
        'cover_amount': cover_amt,
        'premium_amount': premium_amt,
        'is_included': premium_amt == Decimal('0.00'),
        'out_of_age_range': False,
        'allowed_age_range': (matched['age_from'], matched['age_to']),
        'matched_tier': matched,
    }


def get_remaining_allowances(policy):
    """Return member allowances and remaining counts, honoring combined spouse+extended caps."""
    plan = getattr(policy, 'plan', None)
    member = getattr(policy, 'member', None)

    spouses_allowed = int(getattr(plan, 'spouses_allowed', 0) or 0) if plan else 0
    children_allowed = int(getattr(plan, 'children_allowed', 0) or 0) if plan else 0
    raw_extended_allowed = int(getattr(plan, 'extended_allowed', 0) or 0) if plan else 0

    spouse_present = bool(member and (getattr(member, 'spouse_first_name', '') or '').strip())
    children_count = policy.dependents.filter(relationship='Child').count() if getattr(policy, 'pk', None) else 0
    extended_count = policy.dependents.filter(relationship='Extended Family').count() if getattr(policy, 'pk', None) else 0

    spouse_counts_as_extended = bool(getattr(plan, 'spouse_counts_as_extended', False)) if plan else False
    combined_cap = int(getattr(plan, 'total_extended_and_spouse_allowed', 0) or 0) if plan else 0

    if plan and spouse_counts_as_extended and combined_cap > 0:
        effective_extended_allowed = max(0, combined_cap - (1 if spouse_present else 0))
    else:
        effective_extended_allowed = raw_extended_allowed

    return {
        'spouses_allowed': spouses_allowed,
        'children_allowed': children_allowed,
        'extended_allowed': effective_extended_allowed,
        'raw_extended_allowed': raw_extended_allowed,
        'spouse_counts_as_extended': spouse_counts_as_extended,
        'total_extended_and_spouse_allowed': combined_cap,
        'spouse_present': spouse_present,
        'children_count': children_count,
        'extended_count': extended_count,
        'children_remaining': max(0, children_allowed - children_count),
        'extended_remaining': max(0, effective_extended_allowed - extended_count),
    }


def recalculate_policy_pricing(policy, save=True):
    """
    Calculate and optionally persist base retail rate + spouse/dependent/extended
    cover and monthly premium breakdown for a Policy.
    """
    plan = getattr(policy, 'plan', None) if policy else None
    member = getattr(policy, 'member', None) if policy else None

    if not plan:
        return {
            'base_premium': Decimal('0.00'),
            'spouse_cover': Decimal('0.00'),
            'spouse_extra_premium': Decimal('0.00'),
            'children_cover': Decimal('0.00'),
            'children_extra_premium': Decimal('0.00'),
            'extended_cover': Decimal('0.00'),
            'extended_extra_premium': Decimal('0.00'),
            'dependents_extra_premium': Decimal('0.00'),
            'total_premium': Decimal('0.00'),
            'annual_premium': Decimal('0.00'),
            'main_cover': Decimal('0.00'),
            'total_cover': Decimal('0.00'),
        }

    base_premium = get_plan_retail_base_premium(plan)
    main_cover = _to_money(plan.main_cover or 0)

    spouse_cover = Decimal('0.00')
    spouse_extra_premium = Decimal('0.00')
    if member and (getattr(member, 'spouse_first_name', '') or '').strip():
        spouse_age = calculate_age(getattr(member, 'spouse_date_of_birth', None))
        spouse_tier = resolve_dependent_tier(plan, 'Spouse', spouse_age)
        if not spouse_tier['out_of_age_range']:
            spouse_cover = spouse_tier['cover_amount']
            spouse_extra_premium = spouse_tier['premium_amount']
        elif spouse_age is None:
            spouse_tiers = [t for t in get_plan_tiers(plan) if t['canonical_role'] == 'Spouse']
            if spouse_tiers:
                spouse_cover = spouse_tiers[0]['cover_decimal']
                spouse_extra_premium = spouse_tiers[0]['premium_decimal']
            else:
                spouse_cover = main_cover

    children_cover = Decimal('0.00')
    children_extra_premium = Decimal('0.00')
    extended_cover = Decimal('0.00')
    extended_extra_premium = Decimal('0.00')

    if getattr(policy, 'pk', None):
        for dep in policy.dependents.all():
            dep_cover = _to_money(dep.cover_amount)
            dep_prem = _to_money(dep.premium_amount)
            if dep.relationship == 'Child':
                children_cover += dep_cover
                children_extra_premium += dep_prem
            else:
                extended_cover += dep_cover
                extended_extra_premium += dep_prem

    dependents_extra_premium = _to_money(
        spouse_extra_premium + children_extra_premium + extended_extra_premium
    )
    total_premium = _to_money(base_premium + dependents_extra_premium)
    annual_premium = _to_money(total_premium * 12)
    total_cover = _to_money(main_cover + spouse_cover + children_cover + extended_cover)

    if save and getattr(policy, 'pk', None):
        policy.premium_amount = total_premium
        policy.cover_amount = main_cover
        policy.save(update_fields=['premium_amount', 'cover_amount', 'updated_at'])

    return {
        'base_premium': base_premium,
        'spouse_cover': spouse_cover,
        'spouse_extra_premium': spouse_extra_premium,
        'children_cover': children_cover,
        'children_extra_premium': children_extra_premium,
        'extended_cover': extended_cover,
        'extended_extra_premium': extended_extra_premium,
        'dependents_extra_premium': dependents_extra_premium,
        'total_premium': total_premium,
        'annual_premium': annual_premium,
        'main_cover': main_cover,
        'total_cover': total_cover,
    }
