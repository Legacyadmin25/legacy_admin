"""Centralized policy pricing, tier resolution, and dependent allowance helpers."""

from decimal import Decimal, ROUND_HALF_UP
import re
from django.utils import timezone

from schemes.models import PlanTier
from settings_app.models import PlanMemberTier

CENT = Decimal('0.01')

STATUTORY_CHILD_COVER_BANDS = (
    (0, 0, Decimal('0.125'), 'Stillborn–11 months (12.5%)'),
    (1, 5, Decimal('0.25'), '1–5 years (25%)'),
    (6, 13, Decimal('0.50'), '6–13 years (50%)'),
    (14, 21, Decimal('1.00'), '14–21 years (100%)'),
)


def plan_includes_extended_members(plan):
    """Return True if a plan covers extended family members by allowance or MEMBER + N name."""
    if not plan:
        return False
    if (
        int(getattr(plan, 'extended_allowed', 0) or 0) > 0
        or int(getattr(plan, 'total_extended_and_spouse_allowed', 0) or 0) > 0
    ):
        return True
    label = f"{getattr(plan, 'plan_type_group', '') or ''} {getattr(plan, 'name', '') or ''}"
    return bool(re.search(r'(?:MEMBER|\bM)\s*\+\s*\d+', label, re.IGNORECASE))


def _to_money(value):
    if value is None or value == '':
        return Decimal('0.00')
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def get_statutory_child_cover(main_cover, age):
    """Return `(capped_cover_decimal, band_label)` for a child age (0-21), else `(None, None)`."""
    base_cover = _to_money(main_cover or 0)
    if base_cover <= 0 or age is None or age < 0 or age > 21:
        return None, None
    for band_from, band_to, pct, label in STATUTORY_CHILD_COVER_BANDS:
        if band_from <= age <= band_to:
            return _to_money(base_cover * pct), label
    return None, None


def build_statutory_child_tier_specs(main_cover, main_uw_cover=None):
    """Build standard SA child cover scale rows (12.5% / 25% / 50% / 100% of main cover)."""
    base_cover = _to_money(main_cover or 0)
    uw_base = _to_money(main_uw_cover if main_uw_cover is not None else base_cover)
    specs = []
    for age_from, age_to, pct, label in STATUTORY_CHILD_COVER_BANDS:
        cov = _to_money(base_cover * pct)
        uw_cov = _to_money(uw_base * pct)
        specs.append({
            'id': None,
            'user_type': 'Child',
            'canonical_role': 'Child',
            'age_from': age_from,
            'age_to': age_to,
            'cover': float(cov),
            'premium': 0.0,
            'cover_decimal': cov,
            'uw_cover_decimal': uw_cov,
            'premium_decimal': Decimal('0.00'),
            'label': label,
        })
    return specs


def normalize_child_tiers(child_tiers, main_cover, main_uw_cover=None):
    """
    Normalize child tiers so statutory SA child cover bands (0: 12.5%, 1-5: 25%,
    6-13: 50%, 14-21: 100% of main cover) are enforced even when a plan has a
    single flat 0-21 Child tier. Stricter insurer limits are never inflated.
    """
    if not child_tiers:
        return build_statutory_child_tier_specs(main_cover, main_uw_cover)

    base_cover = _to_money(main_cover or 0)
    normalized = []
    for t in child_tiers:
        age_from = int(t.get('age_from', 0) or 0)
        age_to = int(t.get('age_to', 0) or 0)
        cover_dec = _to_money(t.get('cover_decimal', t.get('cover', 0)))
        prem_dec = _to_money(t.get('premium_decimal', t.get('premium', 0)))

        overlapping = [
            (band_from, band_to, pct, label)
            for band_from, band_to, pct, label in STATUTORY_CHILD_COVER_BANDS
            if max(age_from, band_from) <= min(age_to, band_to)
        ]
        if len(overlapping) > 1 and base_cover > 0:
            for band_from, band_to, pct, label in overlapping:
                sub_from = max(age_from, band_from)
                sub_to = min(age_to, band_to)
                capped = min(cover_dec, _to_money(base_cover * pct))
                normalized.append({
                    'id': t.get('id'),
                    'user_type': t.get('user_type', 'Child'),
                    'canonical_role': 'Child',
                    'age_from': sub_from,
                    'age_to': sub_to,
                    'cover': float(capped),
                    'premium': float(prem_dec),
                    'cover_decimal': capped,
                    'premium_decimal': prem_dec,
                    'label': label,
                })
            if age_to > 21:
                normalized.append({
                    'id': t.get('id'),
                    'user_type': t.get('user_type', 'Child'),
                    'canonical_role': 'Child',
                    'age_from': max(age_from, 22),
                    'age_to': age_to,
                    'cover': float(cover_dec),
                    'premium': float(prem_dec),
                    'cover_decimal': cover_dec,
                    'premium_decimal': prem_dec,
                })
        else:
            capped = cover_dec
            stat_label = t.get('label')
            if base_cover > 0 and 0 <= age_to <= 21:
                stat_cap, band_label = get_statutory_child_cover(base_cover, age_to)
                if stat_cap is not None:
                    capped = min(cover_dec, stat_cap)
                    if not stat_label:
                        stat_label = band_label
            entry = {
                'id': t.get('id'),
                'user_type': t.get('user_type', 'Child'),
                'canonical_role': 'Child',
                'age_from': age_from,
                'age_to': age_to,
                'cover': float(capped),
                'premium': float(prem_dec),
                'cover_decimal': capped,
                'premium_decimal': prem_dec,
            }
            if stat_label:
                entry['label'] = stat_label
            normalized.append(entry)

    normalized.sort(key=lambda item: (item['age_from'], item['age_to'], item['cover_decimal']))
    return normalized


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
    if 'spouse' in val or 'partner' in val or 'wife' in val or 'husband' in val:
        return 'Spouse'
    if 'child' in val and 'extended' not in val:
        return 'Child'
    if val in ('extended', 'adult', 'extended child', 'extended family'):
        return 'Extended Family'
    if val == 'main':
        return 'Main Member'
    return raw_user_type


def _format_member_tier_dict(t):
    return {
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


def _format_legacy_tier_dict(t):
    return {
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


def attach_prefetched_plan_tiers(plans):
    """
    Batch-load PlanMemberTier / PlanTier rows for all given Plan instances in at most
    2 SQL queries and attach them as `_prefetched_plan_tiers` to avoid N+1 lookups.
    """
    plan_list = [p for p in (plans or []) if getattr(p, 'pk', None) is not None]
    if not plan_list:
        return

    unique_plans = {}
    for p in plan_list:
        if getattr(p, '_prefetched_plan_tiers', None) is None:
            unique_plans[p.pk] = p
    if not unique_plans:
        return

    plan_ids = list(unique_plans.keys())
    tiers_by_plan_id = {}
    for t in PlanMemberTier.objects.filter(plan_id__in=plan_ids).order_by(
        'plan_id', 'user_type', 'age_from', 'age_to', 'cover'
    ):
        tiers_by_plan_id.setdefault(t.plan_id, []).append(_format_member_tier_dict(t))

    missing_plan_ids = [pid for pid in plan_ids if pid not in tiers_by_plan_id]
    if missing_plan_ids:
        for t in PlanTier.objects.filter(plan_id__in=missing_plan_ids).order_by(
            'plan_id', 'user_type', 'age_from', 'age_to', 'cover_amount'
        ):
            tiers_by_plan_id.setdefault(t.plan_id, []).append(_format_legacy_tier_dict(t))

    for p in plan_list:
        if getattr(p, '_prefetched_plan_tiers', None) is None:
            p._prefetched_plan_tiers = tiers_by_plan_id.get(p.pk, [])


def get_plan_tiers(plan):
    """
    Return normalized tier dictionaries for a plan.
    Uses PlanMemberTier (Plan Creator / Executive Importer) as the primary source,
    falling back to schemes.PlanTier only if PlanMemberTier has no rows.
    """
    if not plan or not getattr(plan, 'pk', None):
        return []

    cached = getattr(plan, '_prefetched_plan_tiers', None)
    if cached is not None:
        return cached

    member_tiers = list(
        PlanMemberTier.objects.filter(plan=plan).order_by('user_type', 'age_from', 'age_to', 'cover')
    )
    if member_tiers:
        tiers = [_format_member_tier_dict(t) for t in member_tiers]
        plan._prefetched_plan_tiers = tiers
        return tiers

    legacy_tiers = list(
        PlanTier.objects.filter(plan=plan).order_by('user_type', 'age_from', 'age_to', 'cover_amount')
    )
    tiers = [_format_legacy_tier_dict(t) for t in legacy_tiers]
    plan._prefetched_plan_tiers = tiers
    return tiers


def resolve_dependent_tier(plan, relationship, age, selected_tier_id=None, selected_cover=None):
    """
    Match a dependent (Spouse, Child, Extended Family) and age against a plan's tiers.
    For Extended Family, enforces that extended cover never exceeds main member cover
    and respects optional `selected_tier_id` / `selected_cover` selection.
    Returns cover_amount, premium_amount, is_included, out_of_age_range, available_tiers, and tier info.
    """
    if not plan:
        return {
            'cover_amount': Decimal('0.00'),
            'premium_amount': Decimal('0.00'),
            'is_included': True,
            'out_of_age_range': False,
            'allowed_age_range': None,
            'matched_tier': None,
            'available_tiers': [],
        }

    main_cover = _to_money(getattr(plan, 'main_cover', 0) or 0)
    canonical_role = _canonical_role_for_tier(relationship)
    tiers = [t for t in get_plan_tiers(plan) if t['canonical_role'] == canonical_role]

    if canonical_role == 'Extended Family' and main_cover > 0:
        tiers = [t for t in tiers if t['cover_decimal'] <= main_cover]
    elif canonical_role == 'Child' and tiers:
        tiers = normalize_child_tiers(tiers, main_cover, getattr(plan, 'main_uw_cover', None))

    if not tiers:
        min_age = int(getattr(plan, 'dependent_min_age', 0) or 0)
        max_age = int(getattr(plan, 'dependent_max_age', 99) or 99)
        if canonical_role == 'Extended Family' and max_age <= 0 and plan_includes_extended_members(plan):
            max_age = 99
        if canonical_role == 'Child':
            eff_max_child_age = min(max_age, 21) if max_age >= 0 else 21
            if age is not None and (age < min_age or age > eff_max_child_age):
                return {
                    'cover_amount': Decimal('0.00'),
                    'premium_amount': Decimal('0.00'),
                    'is_included': True,
                    'out_of_age_range': True,
                    'allowed_age_range': (min_age, eff_max_child_age),
                    'matched_tier': None,
                    'available_tiers': [],
                }
            if age is not None and 0 <= age <= 21:
                for band_from, band_to, pct, _label in STATUTORY_CHILD_COVER_BANDS:
                    if band_from <= age <= band_to:
                        return {
                            'cover_amount': _to_money(main_cover * pct),
                            'premium_amount': Decimal('0.00'),
                            'is_included': True,
                            'out_of_age_range': False,
                            'allowed_age_range': (min_age, eff_max_child_age),
                            'matched_tier': None,
                            'available_tiers': [],
                        }
        if age is not None and (age < min_age or age > max_age):
            return {
                'cover_amount': Decimal('0.00'),
                'premium_amount': Decimal('0.00'),
                'is_included': True,
                'out_of_age_range': True,
                'allowed_age_range': (min_age, max_age),
                'matched_tier': None,
                'available_tiers': [],
            }
        return {
            'cover_amount': main_cover,
            'premium_amount': Decimal('0.00'),
            'is_included': True,
            'out_of_age_range': False,
            'allowed_age_range': (min_age, max_age),
            'matched_tier': None,
            'available_tiers': [],
        }

    if age is None:
        return {
            'cover_amount': Decimal('0.00'),
            'premium_amount': Decimal('0.00'),
            'is_included': False,
            'out_of_age_range': True,
            'allowed_age_range': (min(t['age_from'] for t in tiers), max(t['age_to'] for t in tiers)),
            'matched_tier': None,
            'available_tiers': [],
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
        matches = sorted(ext_child_matches or other_matches, key=lambda t: (t['cover_decimal'], t['premium_decimal']))
    else:
        matches = sorted(
            [t for t in tiers if t['age_from'] <= age <= t['age_to']],
            key=lambda t: (t['cover_decimal'], t['premium_decimal']),
        )

    if not matches:
        return {
            'cover_amount': Decimal('0.00'),
            'premium_amount': Decimal('0.00'),
            'is_included': False,
            'out_of_age_range': True,
            'allowed_age_range': (min(t['age_from'] for t in tiers), max(t['age_to'] for t in tiers)),
            'matched_tier': None,
            'available_tiers': [],
        }

    matched = None
    if selected_tier_id not in (None, ''):
        try:
            int_id = int(selected_tier_id)
            matched = next((t for t in matches if t['id'] == int_id), None)
        except (TypeError, ValueError):
            matched = None
    if matched is None and selected_cover not in (None, ''):
        try:
            sel_cov = _to_money(selected_cover)
            matched = next((t for t in matches if t['cover_decimal'] == sel_cov), None)
        except Exception:
            matched = None
    if matched is None:
        matched = matches[0]

    premium_amt = matched['premium_decimal']
    cover_amt = matched['cover_decimal']
    if (
        canonical_role == 'Extended Family'
        and cover_amt == Decimal('0.00')
        and premium_amt == Decimal('0.00')
        and main_cover > 0
        and plan_includes_extended_members(plan)
    ):
        cover_amt = main_cover
    if canonical_role == 'Child' and main_cover > 0 and age is not None and 0 <= age <= 21:
        stat_cover, _ = get_statutory_child_cover(main_cover, age)
        if stat_cover is not None:
            cover_amt = min(cover_amt, stat_cover)
    return {
        'cover_amount': cover_amt,
        'premium_amount': premium_amt,
        'is_included': premium_amt == Decimal('0.00'),
        'out_of_age_range': False,
        'allowed_age_range': (matched['age_from'], matched['age_to']),
        'matched_tier': matched,
        'available_tiers': matches,
    }


def validate_dependent_allowance(
    policy,
    relationship,
    *,
    is_update=False,
    existing_relationship=None,
):
    """
    Validate whether a dependent with `relationship` can be added (or changed to)
    on `policy` under its Plan's member allowance rules.

    Returns an error message string if disallowed, or `None` if permitted.
    Notes:
      - If a policy has no plan attached yet, returns `None`.
      - When `relationship == 'Child'` and `children_allowed > 0` slots are full,
        allows the addition if `extended_remaining > 0` (so `resolve_dependent_addition`
        overflows the 7th+ child to paid Extended Family rates).
    """
    plan = getattr(policy, 'plan', None)
    if not plan:
        return None

    allowances = get_remaining_allowances(policy)
    rel = (relationship or '').strip()
    old_rel = (existing_relationship or '').strip() if is_update else ''

    label_low = f"{getattr(plan, 'plan_type_group', '') or ''} {getattr(plan, 'name', '') or ''}".lower()
    is_explicit_single = (
        int(getattr(plan, 'max_members', 0) or 0) == 1
        or ('single' in label_low and 'single parent' not in label_low)
    )
    has_configured_allowances = (
        allowances['spouses_allowed'] > 0
        or allowances['children_allowed'] > 0
        or allowances['raw_extended_allowed'] > 0
        or allowances['total_extended_and_spouse_allowed'] > 0
        or is_explicit_single
    )
    if not has_configured_allowances:
        if rel == 'Spouse' and allowances['spouse_present'] and not (is_update and old_rel == 'Spouse'):
            return 'A spouse is already recorded on this policy. Use "Edit Spouse" above to update their details.'
        return None

    if rel == 'Spouse':
        if allowances['spouses_allowed'] <= 0:
            return 'This plan does not allow a spouse (0 spouses allowed).'
        if allowances['spouse_present'] and not (is_update and old_rel == 'Spouse'):
            return 'A spouse is already recorded on this policy. Use "Edit Spouse" above to update their details.'
        if (
            allowances['spouse_counts_as_extended']
            and allowances['total_extended_and_spouse_allowed'] > 0
            and not (is_update and old_rel in ('Spouse', 'Extended Family'))
            and allowances['extended_count'] >= allowances['total_extended_and_spouse_allowed']
        ):
            return (
                f"This plan shares a combined cap of {allowances['total_extended_and_spouse_allowed']} "
                f"between Spouse and Extended Family (all slots are currently full)."
            )
        return None

    if rel == 'Child':
        if is_update and old_rel == 'Child':
            return None
        if allowances['children_allowed'] <= 0:
            if allowances['extended_remaining'] > 0:
                return (
                    'This plan does not include child dependents (0 children allowed). '
                    'Add them as Extended Family instead if covered under extended rates.'
                )
            return 'This plan does not allow child dependents (0 children allowed).'
        if allowances['children_count'] >= allowances['children_allowed']:
            if allowances['extended_remaining'] > 0:
                return None  # Permitted: resolve_dependent_addition overflows to Extended Family
            return (
                f"This plan allows a maximum of {allowances['children_allowed']} child dependent(s) "
                f"and has no remaining Extended Family slots."
            )
        return None

    # Extended Family (or any other extended relationship)
    if is_update and old_rel == 'Extended Family':
        return None
    if allowances['extended_allowed'] <= 0:
        if allowances['spouse_counts_as_extended'] and allowances['spouse_present']:
            return (
                f"This plan shares a combined cap of {allowances['total_extended_and_spouse_allowed']} "
                f"between Spouse and Extended Family (1 slot used by Spouse, 0 extended remaining)."
            )
        return 'This plan does not allow extended family dependents (0 extended allowed).'
    if allowances['extended_count'] >= allowances['extended_allowed']:
        if allowances['spouse_counts_as_extended'] and allowances['spouse_present']:
            return (
                f"This plan shares a combined cap of {allowances['total_extended_and_spouse_allowed']} "
                f"between Spouse and Extended Family (1 slot used by Spouse, "
                f"{allowances['extended_allowed']} extended max)."
            )
        return f"This plan allows a maximum of {allowances['extended_allowed']} extended family dependent(s)."
    return None


def resolve_dependent_addition(
    policy,
    relationship,
    age,
    selected_tier_id=None,
    selected_cover=None,
    is_update=False,
):
    """
    Resolve tier and effective relationship when adding (or updating) a dependent.

    If a policy's included child slots (e.g. 6 on RMA3 Single Parent / Family plans)
    are already full and the plan still has Extended Family slots available, any
    additional Child automatically overflows to Extended Family and is priced using
    the age-appropriate Extended rate (0–17 Extended Child or 18–64 Extended).
    """
    plan = getattr(policy, 'plan', None)
    effective_relationship = relationship
    overflowed_from_child = False

    if plan and not is_update and relationship == 'Child':
        allowances = get_remaining_allowances(policy)
        if (
            allowances['children_allowed'] > 0
            and allowances['children_count'] >= allowances['children_allowed']
            and allowances['extended_remaining'] > 0
        ):
            effective_relationship = 'Extended Family'
            overflowed_from_child = True

    tier_info = resolve_dependent_tier(
        plan,
        effective_relationship,
        age,
        selected_tier_id=selected_tier_id,
        selected_cover=selected_cover,
    )
    tier_info['effective_relationship'] = effective_relationship
    tier_info['overflowed_from_child'] = overflowed_from_child
    return tier_info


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
            rel_low = (dep.relationship or '').strip().lower()
            if 'child' in rel_low and 'extended' not in rel_low:
                children_cover += dep_cover
                children_extra_premium += dep_prem
            elif 'spouse' in rel_low or 'partner' in rel_low or 'wife' in rel_low or 'husband' in rel_low:
                spouse_cover += dep_cover
                spouse_extra_premium += dep_prem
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


def sync_missing_included_dependent_covers(policy):
    """
    Backfill missing cover_amount (0.00) for included Child and Extended Family
    dependents on plans that cover them without paid add-on tiers.
    Never modifies rows with non-zero cover or non-zero monthly premium.
    """
    if not policy or not getattr(policy, 'pk', None) or not getattr(policy, 'plan_id', None):
        return 0
    plan = policy.plan
    plan_includes_extended = plan_includes_extended_members(plan)
    updated = 0
    for dep in policy.dependents.all():
        if _to_money(dep.cover_amount) > Decimal('0.00') or _to_money(dep.premium_amount) > Decimal('0.00'):
            continue
        rel = (dep.relationship or '').strip()
        is_child = rel == 'Child'
        is_ext = rel in ('Extended Family', 'Extended', 'Extended Child')
        if not is_child and not (is_ext and plan_includes_extended):
            continue
        tier_info = resolve_dependent_tier(plan, rel, calculate_age(dep.date_of_birth))
        if (
            not tier_info.get('out_of_age_range')
            and tier_info.get('is_included')
            and tier_info.get('cover_amount', Decimal('0.00')) > Decimal('0.00')
        ):
            dep.cover_amount = tier_info['cover_amount']
            dep.save(update_fields=['cover_amount'])
            updated += 1
    return updated
