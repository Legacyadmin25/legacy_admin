from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from config.permissions import (
    get_user_schemes,
    is_read_only_user,
    user_has_role,
)
from schemes.models import Plan, PlanTier, RetailMarkupRequest, Scheme
from settings_app.models import PlanMemberTier


def can_submit_retail_markup(user, scheme):
    """Scheme Manager (for assigned scheme), Branch Owner (for branch schemes), Admin, Superuser."""
    if is_read_only_user(user):
        return False
    if user.is_superuser or user_has_role(user, 'Administrator'):
        return True
    if user_has_role(user, 'Branch Owner'):
        return bool(user.branch_id and scheme.branch_id == user.branch_id)
    if user_has_role(user, 'Scheme Manager'):
        return user.assigned_schemes.filter(pk=scheme.pk).exists()
    return False


def can_review_retail_markup(user, scheme):
    """Strictly Branch Owner (own branch schemes), Administrator, or Superuser."""
    if is_read_only_user(user):
        return False
    if user.is_superuser or user_has_role(user, 'Administrator'):
        return True
    if user_has_role(user, 'Branch Owner'):
        return bool(user.branch_id and scheme.branch_id == user.branch_id)
    return False


def _scheme_safe_tiers_for_plan(plan):
    """
    Build strictly scheme-safe dependent/rider tier dicts.
    NEVER exposes Net Risk (underwriter_premium) or Binder Rate.
    """
    rows = []
    member_tiers = list(PlanMemberTier.objects.filter(plan=plan).order_by('user_type', 'age_from'))
    if member_tiers:
        for t in member_tiers:
            wholesale = Decimal(t.wholesale_rate or 0)
            retail = Decimal(t.premium or 0)
            markup = (retail - wholesale).quantize(Decimal('0.01'))
            rows.append({
                'source': 'member',
                'field_name': f'tier_member_{t.pk}',
                'id': t.pk,
                'user_type': t.user_type,
                'age_from': t.age_from,
                'age_to': t.age_to,
                'cover': Decimal(t.cover or 0),
                'wholesale_rate': wholesale,
                'retail_rate': retail,
                'markup': markup,
            })
        return rows

    for t in PlanTier.objects.filter(plan=plan).order_by('user_type', 'age_from'):
        wholesale = Decimal(t.uw_premium or 0) + Decimal(t.tier_admin_fee or 0)
        retail = Decimal(t.premium_amount or 0)
        markup = (retail - wholesale).quantize(Decimal('0.01'))
        rows.append({
            'source': 'plan',
            'field_name': f'tier_plan_{t.pk}',
            'id': t.pk,
            'user_type': t.get_user_type_display(),
            'age_from': t.age_from,
            'age_to': t.age_to,
            'cover': Decimal(t.cover_amount or 0),
            'wholesale_rate': wholesale,
            'retail_rate': retail,
            'markup': markup,
        })
    return rows


def _plan_category_label(plan) -> str:
    name_upper = (plan.name or '').upper()
    if (plan.extended_allowed or 0) > 0 or 'MEMBER + ' in name_upper or 'EXTENDED' in name_upper:
        return 'Extended / Member + Family'
    if (plan.children_allowed or 0) > 0 and (plan.spouses_allowed or 0) > 0:
        return 'Family Plan'
    if (plan.children_allowed or 0) > 0:
        return 'Single Parent / Children'
    if (plan.spouses_allowed or 0) > 0:
        return 'Member + Spouse'
    return 'Single Member'


def _plan_age_band_label(plan) -> str:
    age_from = int(plan.main_age_from or 0)
    age_to = int(plan.main_age_to or 0)
    if age_from >= 85:
        return '85+'
    return f'{age_from}–{age_to}'


@login_required
def retail_pricing_workspace(request, scheme_id=None):
    """
    Dedicated Scheme / Funeral Parlour Retail Pricing workspace.

    Shows ONLY Wholesale Cost (read-only floor), Retail Selling Price (editable),
    Scheme Markup, and standardized plan rules (cover, ages, waiting/lapse, allowances).
    NEVER exposes Plan Creator, Net Risk Rate, Binder Rate, Branch Markup, or Executive Spread.
    """
    user = request.user
    allowed = (
        user.is_superuser
        or user_has_role(user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Compliance Auditor')
    )
    if not allowed:
        raise PermissionDenied('You do not have permission to access Retail Pricing.')

    accessible_schemes = get_user_schemes(user).filter(active=True).select_related('branch').order_by('name')
    if not accessible_schemes.exists():
        return render(request, 'schemes/retail_pricing.html', {
            'scheme': None,
            'accessible_schemes': accessible_schemes,
            'error': 'No active scheme is assigned to your account yet.',
        })

    if scheme_id:
        scheme = get_object_or_404(accessible_schemes, pk=scheme_id)
    else:
        scheme = accessible_schemes.first()

    plans = (
        Plan.objects.select_related('master_plan')
        .filter(scheme=scheme, is_master_template=False)
        .order_by('-is_active', '-is_diy_visible', 'template_code', 'name')
    )
    pending_by_plan = {}
    for req in RetailMarkupRequest.objects.filter(scheme=scheme, status='pending').order_by('-created_at'):
        pending_by_plan.setdefault(req.plan_id, req)

    status_filter = (request.GET.get('status') or 'active').strip().lower()
    if status_filter not in ('active', 'unpriced', 'inactive', 'all'):
        status_filter = 'active'
    underwriter_filter = (request.GET.get('underwriter') or '').strip()
    plan_type_filter = (request.GET.get('plan_type') or '').strip()
    age_band_filter = (request.GET.get('age_band') or '').strip()
    search_query = (request.GET.get('q') or '').strip()

    all_plan_cards = []
    active_count = 0
    inactive_count = 0
    unpriced_count = 0
    underwriter_all_names = set()
    underwriter_counts_in_status = {}
    plan_type_all_names = set()
    plan_type_counts_in_status = {}
    age_band_sort_keys = {}
    age_band_counts_in_status = {}

    for plan in plans:
        wholesale = plan.effective_wholesale_rate
        retail = plan.effective_retail_rate
        markup = (retail - wholesale).quantize(Decimal('0.01'))
        margin_pct = (
            ((markup / retail) * Decimal('100')).quantize(Decimal('0.01'))
            if retail > 0 else Decimal('0.00')
        )
        uw_label = plan.display_underwriter
        plan_type_label = _plan_category_label(plan)
        age_band_label = _plan_age_band_label(plan)
        needs_retail_price = bool(plan.is_active and wholesale > 0 and retail <= wholesale)

        if plan.is_active:
            active_count += 1
        else:
            inactive_count += 1
        if needs_retail_price:
            unpriced_count += 1
        if uw_label:
            underwriter_all_names.add(uw_label)
        plan_type_all_names.add(plan_type_label)
        age_band_sort_keys[age_band_label] = (int(plan.main_age_from or 0), int(plan.main_age_to or 0))

        card = {
            'id': plan.pk,
            'name': plan.name,
            'plan_code': plan.template_code or '',
            'underwriter': uw_label,
            'plan_type_label': plan_type_label,
            'age_band_label': age_band_label,
            'policy_type_display': plan.get_policy_type_display(),
            'description': plan.description or '',
            'main_cover': Decimal(plan.main_cover or 0),
            'main_age_from': plan.main_age_from,
            'main_age_to': plan.main_age_to,
            'waiting_period': plan.waiting_period,
            'lapse_period': plan.lapse_period,
            'spouses_allowed': plan.spouses_allowed,
            'children_allowed': plan.children_allowed,
            'extended_allowed': plan.extended_allowed,
            'wholesale_rate': wholesale,
            'retail_rate': retail,
            'scheme_markup': markup,
            'scheme_margin_pct': margin_pct,
            'needs_retail_price': needs_retail_price,
            'is_active': bool(plan.is_active),
            'is_diy_visible': bool(plan.is_diy_visible),
            'pending_request': pending_by_plan.get(plan.pk),
            'tiers': _scheme_safe_tiers_for_plan(plan),
        }
        all_plan_cards.append(card)

        in_status = (
            (status_filter == 'all')
            or (status_filter == 'active' and card['is_active'])
            or (status_filter == 'inactive' and not card['is_active'])
            or (status_filter == 'unpriced' and card['needs_retail_price'])
        )
        if in_status:
            if uw_label:
                underwriter_counts_in_status[uw_label] = underwriter_counts_in_status.get(uw_label, 0) + 1
            plan_type_counts_in_status[plan_type_label] = plan_type_counts_in_status.get(plan_type_label, 0) + 1
            age_band_counts_in_status[age_band_label] = age_band_counts_in_status.get(age_band_label, 0) + 1

    underwriter_options = [
        {'name': uw, 'count': underwriter_counts_in_status.get(uw, 0)}
        for uw in sorted(underwriter_all_names)
    ]
    plan_type_options = [
        {'name': pt, 'count': plan_type_counts_in_status.get(pt, 0)}
        for pt in sorted(plan_type_all_names)
    ]
    age_band_options = [
        {'name': ab, 'count': age_band_counts_in_status.get(ab, 0)}
        for ab in sorted(age_band_sort_keys.keys(), key=lambda label: age_band_sort_keys[label])
    ]

    q_lower = search_query.lower()
    uw_lower = underwriter_filter.lower()
    filtered_cards = []
    for card in all_plan_cards:
        if status_filter == 'active' and not card['is_active']:
            continue
        if status_filter == 'inactive' and card['is_active']:
            continue
        if status_filter == 'unpriced' and not card['needs_retail_price']:
            continue
        if uw_lower and (card['underwriter'] or '').lower() != uw_lower:
            continue
        if plan_type_filter and card['plan_type_label'] != plan_type_filter:
            continue
        if age_band_filter and card['age_band_label'] != age_band_filter:
            continue
        if q_lower:
            haystack = ' '.join([
                card['name'] or '',
                card['plan_code'] or '',
                card['underwriter'] or '',
                card['plan_type_label'] or '',
                card['age_band_label'] or '',
                str(card['main_cover']),
            ]).lower()
            if q_lower not in haystack:
                continue
        filtered_cards.append(card)

    paginator = Paginator(filtered_cards, 12)
    page_obj = paginator.get_page(request.GET.get('page'))
    plan_cards = list(page_obj.object_list)

    filter_params = {'status': status_filter}
    if underwriter_filter:
        filter_params['underwriter'] = underwriter_filter
    if plan_type_filter:
        filter_params['plan_type'] = plan_type_filter
    if age_band_filter:
        filter_params['age_band'] = age_band_filter
    if search_query:
        filter_params['q'] = search_query
    filter_querystring = urlencode(filter_params)

    can_edit = can_submit_retail_markup(user, scheme)
    can_toggle_direct = can_review_retail_markup(user, scheme)
    direct_update_enabled = bool(scheme.allow_direct_retail_pricing or can_toggle_direct)

    recent_requests = RetailMarkupRequest.objects.select_related('plan', 'requested_by', 'reviewed_by').filter(
        scheme=scheme
    )[:10]

    return render(request, 'schemes/retail_pricing.html', {
        'scheme': scheme,
        'accessible_schemes': accessible_schemes,
        'plan_cards': plan_cards,
        'page_obj': page_obj,
        'filtered_count': len(filtered_cards),
        'filter_querystring': filter_querystring,
        'status_filter': status_filter,
        'underwriter_filter': underwriter_filter,
        'plan_type_filter': plan_type_filter,
        'age_band_filter': age_band_filter,
        'search_query': search_query,
        'underwriter_options': underwriter_options,
        'plan_type_options': plan_type_options,
        'age_band_options': age_band_options,
        'active_count': active_count,
        'inactive_count': inactive_count,
        'unpriced_count': unpriced_count,
        'total_count': len(all_plan_cards),
        'current_url': request.get_full_path(),
        'can_edit': can_edit,
        'can_toggle_direct': can_toggle_direct,
        'direct_update_enabled': direct_update_enabled,
        'recent_requests': recent_requests,
    })


@login_required
@require_POST
def toggle_direct_retail_pricing(request, scheme_id):
    scheme = get_object_or_404(Scheme.objects.select_related('branch'), pk=scheme_id)
    if not can_review_retail_markup(request.user, scheme):
        raise PermissionDenied('Only the Branch Owner or an Administrator can change direct retail pricing mode.')

    old_val = scheme.allow_direct_retail_pricing
    scheme.allow_direct_retail_pricing = not old_val
    scheme.save(update_fields=['allow_direct_retail_pricing'])

    try:
        from audit.models import AuditLog
        AuditLog.log_update(
            scheme,
            user=request.user,
            request=request,
            changes={'allow_direct_retail_pricing': {'old': old_val, 'new': scheme.allow_direct_retail_pricing}},
        )
    except Exception:
        pass

    state_label = 'enabled (parlour updates apply immediately)' if scheme.allow_direct_retail_pricing else 'disabled (Branch Owner approval required)'
    messages.success(request, f'Direct retail pricing for "{scheme.name}" is now {state_label}.')
    return redirect('schemes:retail_pricing_scheme', scheme_id=scheme.pk)


def _is_closed_old_mutual_plan(plan) -> bool:
    name = (plan.name or '').strip().upper()
    group = (plan.plan_type_group or '').strip().upper()
    uw = (plan.underwriter or '').strip().upper()
    return name.startswith('OMCNT ') or 'OLD MUTUAL' in name or 'OLD MUTUAL' in group or 'OLD MUTUAL' in uw


@login_required
@require_POST
def toggle_plan_visibility(request, scheme_id, plan_id):
    """Toggle a scheme plan's `is_diy_visible` or `is_active` flag in 1 click."""
    scheme = get_object_or_404(Scheme.objects.select_related('branch'), pk=scheme_id)
    if not can_submit_retail_markup(request.user, scheme):
        raise PermissionDenied('You do not have permission to manage plans for this scheme.')

    plan = get_object_or_404(Plan, pk=plan_id, scheme=scheme, is_master_template=False)
    toggle_field = (request.POST.get('toggle_field') or '').strip()
    if toggle_field not in ('is_diy_visible', 'is_active'):
        messages.error(request, 'Invalid visibility toggle requested.')
        return redirect('schemes:retail_pricing_scheme', scheme_id=scheme.pk)

    old_val = bool(getattr(plan, toggle_field))
    new_val = not old_val
    if new_val and _is_closed_old_mutual_plan(plan) and not can_review_retail_markup(request.user, scheme):
        messages.error(
            request,
            f'"{plan.name}" is a closed legacy Old Mutual plan and cannot be reactivated by a scheme user.',
        )
        next_url = (request.POST.get('next') or '').strip()
        if next_url.startswith('/'):
            return redirect(next_url)
        return redirect('schemes:retail_pricing_scheme', scheme_id=scheme.pk)
    setattr(plan, toggle_field, new_val)
    plan.save(update_fields=[toggle_field])

    try:
        from audit.models import AuditLog
        AuditLog.log_update(
            plan,
            user=request.user,
            request=request,
            changes={toggle_field: {'old': old_val, 'new': new_val}},
        )
    except Exception:
        pass

    if toggle_field == 'is_diy_visible':
        msg = (
            f'"{plan.name}" is now visible on DIY client links.'
            if new_val
            else f'"{plan.name}" is now hidden on DIY links (still available to staff).'
        )
    else:
        msg = (
            f'"{plan.name}" is now Active (available for sales).'
            if new_val
            else f'"{plan.name}" has been marked Inactive (hidden from staff and DIY).'
        )
    messages.success(request, msg)

    next_url = (request.POST.get('next') or '').strip()
    if next_url.startswith('/'):
        return redirect(next_url)
    return redirect('schemes:retail_pricing_scheme', scheme_id=scheme.pk)


def _apply_tier_retail_updates(request, plan):
    """
    Validate and collect any dependent/rider tier retail updates submitted from
    the scheme-safe Retail Pricing workspace. Enforces tier_retail >= tier_wholesale.
    """
    member_updates = []
    for tier in PlanMemberTier.objects.filter(plan=plan):
        key = f'tier_member_{tier.pk}'
        if key not in request.POST:
            continue
        raw = (request.POST.get(key) or '').strip()
        if not raw:
            continue
        try:
            new_val = Decimal(raw).quantize(Decimal('0.01'))
        except (InvalidOperation, ValueError):
            raise ValidationError(f'Invalid retail price for tier {tier.user_type} ({tier.age_from}-{tier.age_to}).')
        floor = Decimal(tier.wholesale_rate or 0)
        if new_val < floor:
            raise ValidationError(
                f'Warning: Retail price for {tier.user_type} ({tier.age_from}-{tier.age_to}) '
                f'(R{new_val:.2f}) is lower than your wholesale cost (R{floor:.2f}). '
                f'Please amend it to at least R{floor:.2f} before saving.',
                code='below_wholesale',
            )
        if new_val != Decimal(tier.premium or 0):
            member_updates.append((tier, Decimal(tier.premium or 0), new_val))

    plan_tier_updates = []
    for pt in PlanTier.objects.filter(plan=plan):
        key = f'tier_plan_{pt.pk}'
        if key not in request.POST:
            continue
        raw = (request.POST.get(key) or '').strip()
        if not raw:
            continue
        try:
            new_val = Decimal(raw).quantize(Decimal('0.01'))
        except (InvalidOperation, ValueError):
            raise ValidationError(f'Invalid retail price for tier {pt.get_user_type_display()} ({pt.age_from}-{pt.age_to}).')
        floor = Decimal(pt.uw_premium or 0) + Decimal(pt.tier_admin_fee or 0)
        if new_val < floor:
            raise ValidationError(
                f'Warning: Retail price for {pt.get_user_type_display()} ({pt.age_from}-{pt.age_to}) '
                f'(R{new_val:.2f}) is lower than your wholesale cost (R{floor:.2f}). '
                f'Please amend it to at least R{floor:.2f} before saving.',
                code='below_wholesale',
            )
        if new_val != Decimal(pt.premium_amount or 0):
            plan_tier_updates.append((pt, Decimal(pt.premium_amount or 0), new_val))

    return member_updates, plan_tier_updates


@login_required
def submit_retail_markup_request(request, scheme_id, plan_id):
    scheme = get_object_or_404(Scheme.objects.select_related('branch'), pk=scheme_id)
    if not can_submit_retail_markup(request.user, scheme):
        raise PermissionDenied('You do not have permission to update retail prices for this scheme.')

    plan = get_object_or_404(Plan, pk=plan_id, scheme=scheme)
    default_redirect = reverse('dashboard:scheme_dashboard', kwargs={'scheme_id': scheme.pk})
    next_url = (request.POST.get('next') or request.GET.get('next') or '').strip()
    redirect_target = next_url if next_url.startswith('/') else default_redirect

    if request.method != 'POST':
        return redirect(redirect_target)

    raw_rate = (request.POST.get('requested_retail_rate') or '').strip()
    reason = (request.POST.get('reason') or '').strip()

    try:
        requested_rate = Decimal(raw_rate).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        messages.error(request, 'Please enter a valid numeric retail selling price (e.g. 185.00).')
        return redirect(redirect_target)

    current_wholesale = plan.effective_wholesale_rate
    current_retail = plan.effective_retail_rate

    if requested_rate < current_wholesale:
        messages.warning(
            request,
            f'Warning: Retail selling price (R{requested_rate:.2f}) is lower than your '
            f'Wholesale Cost (R{current_wholesale:.2f}) for "{plan.name}". '
            f'Please amend your retail price to at least R{current_wholesale:.2f} before saving.',
        )
        return redirect(redirect_target)

    try:
        member_tier_updates, plan_tier_updates = _apply_tier_retail_updates(request, plan)
    except ValidationError as exc:
        if any(err.code == 'below_wholesale' for err in exc.error_list):
            messages.warning(request, '; '.join(exc.messages))
        else:
            messages.error(request, '; '.join(exc.messages))
        return redirect(redirect_target)

    has_main_change = requested_rate != current_retail
    has_tier_changes = bool(member_tier_updates or plan_tier_updates)

    if not has_main_change and not has_tier_changes:
        messages.warning(
            request,
            f'"{plan.name}" is already priced at R{current_retail:.2f}. No change submitted.',
        )
        return redirect(redirect_target)

    direct_mode = bool(scheme.allow_direct_retail_pricing or can_review_retail_markup(request.user, scheme))

    if direct_mode:
        try:
            with transaction.atomic():
                tier_changes_log = []
                for tier, old_v, new_v in member_tier_updates:
                    tier.premium = new_v
                    tier.save(update_fields=['premium'])
                    tier_changes_log.append(f'{tier.user_type} ({tier.age_from}-{tier.age_to}): R{old_v:.2f} -> R{new_v:.2f}')
                for pt, old_v, new_v in plan_tier_updates:
                    pt.premium_amount = new_v
                    pt.save(update_fields=['premium_amount'])
                    tier_changes_log.append(f'{pt.get_user_type_display()} ({pt.age_from}-{pt.age_to}): R{old_v:.2f} -> R{new_v:.2f}')

                if has_main_change:
                    plan.premium = requested_rate
                    plan.main_premium = requested_rate
                    plan.save(update_fields=['premium', 'main_premium', 'modified'])

                is_reviewer = can_review_retail_markup(request.user, scheme)
                markup_req = RetailMarkupRequest(
                    plan=plan,
                    scheme=scheme,
                    requested_by=request.user,
                    current_wholesale_rate=current_wholesale,
                    current_retail_rate=current_retail,
                    requested_retail_rate=requested_rate,
                    reason=reason or ('Tier retail rates updated: ' + '; '.join(tier_changes_log) if tier_changes_log else 'Direct retail price update'),
                    status='approved',
                    reviewed_by=request.user,
                    reviewed_at=timezone.now(),
                    review_notes='Applied directly (retail >= wholesale)' if is_reviewer else 'Auto-approved (retail >= wholesale)',
                )
                markup_req.full_clean()
                markup_req.save()

                try:
                    from audit.models import AuditLog
                    AuditLog.log_update(
                        plan,
                        user=request.user,
                        request=request,
                        changes={
                            'premium': {'old': str(current_retail), 'new': str(requested_rate)},
                            'tier_updates': tier_changes_log,
                            'mode': 'direct_retail_pricing',
                            'retail_markup_request_id': markup_req.pk,
                        },
                    )
                except Exception:
                    pass
        except ValidationError as exc:
            messages.error(request, '; '.join(exc.messages))
            return redirect(redirect_target)

        extra = f' (+ {len(member_tier_updates) + len(plan_tier_updates)} tier rate(s))' if has_tier_changes else ''
        messages.success(
            request,
            f'Auto-approved: Retail price updated for "{plan.name}"{extra}: R{current_retail:.2f} -> R{requested_rate:.2f} '
            f'(Your markup: R{(requested_rate - current_wholesale):.2f}).',
        )
        return redirect(redirect_target)

    # Approval-gated mode for Scheme Managers
    if not has_main_change and has_tier_changes:
        messages.warning(
            request,
            'Dependent tier retail updates require Direct Retail Pricing to be enabled by your Branch Owner.',
        )
        return redirect(redirect_target)

    markup_req = RetailMarkupRequest(
        plan=plan,
        scheme=scheme,
        requested_by=request.user,
        current_wholesale_rate=current_wholesale,
        current_retail_rate=current_retail,
        requested_retail_rate=requested_rate,
        reason=reason,
    )
    try:
        markup_req.full_clean()
        markup_req.save()
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
        return redirect(redirect_target)

    messages.success(
        request,
        f'Retail price change request submitted for "{plan.name}" '
        f'(R{current_retail:.2f} -> R{requested_rate:.2f}, markup R{markup_req.requested_markup:.2f}). '
        f'Awaiting Branch Owner approval.',
    )
    return redirect(redirect_target)


@login_required
def retail_markup_request_list(request):
    user = request.user
    allowed = (
        user.is_superuser
        or user_has_role(
            user,
            'Administrator',
            'Branch Owner',
            'Scheme Manager',
            'Finance Officer',
            'Compliance Auditor',
        )
    )
    if not allowed:
        raise PermissionDenied('You do not have permission to view retail markup requests.')

    accessible_schemes = get_user_schemes(user)
    base_qs = RetailMarkupRequest.objects.select_related(
        'plan', 'scheme', 'scheme__branch', 'requested_by', 'reviewed_by'
    ).filter(scheme__in=accessible_schemes)

    status_filter = (request.GET.get('status') or 'all').strip().lower()
    if status_filter in {'pending', 'approved', 'rejected'}:
        requests_qs = base_qs.filter(status=status_filter)
    else:
        status_filter = 'all'
        requests_qs = base_qs

    can_review_any = (
        not is_read_only_user(user)
        and (user.is_superuser or user_has_role(user, 'Administrator', 'Branch Owner'))
    )

    return render(request, 'schemes/retail_markup_requests.html', {
        'markup_requests': requests_qs,
        'status_filter': status_filter,
        'counts': {
            'all': base_qs.count(),
            'pending': base_qs.filter(status='pending').count(),
            'approved': base_qs.filter(status='approved').count(),
            'rejected': base_qs.filter(status='rejected').count(),
        },
        'can_review_any': can_review_any,
        'is_scheme_only': user_has_role(user, 'Scheme Manager') and not can_review_any,
    })


@login_required
@require_POST
def review_retail_markup_request(request, pk):
    markup_req = get_object_or_404(
        RetailMarkupRequest.objects.select_related('plan', 'scheme', 'scheme__branch'),
        pk=pk,
    )
    if not can_review_retail_markup(request.user, markup_req.scheme):
        raise PermissionDenied('Only the Branch Owner or an Administrator can approve or reject markup requests.')

    action = (request.POST.get('action') or '').strip().lower()
    review_notes = (request.POST.get('review_notes') or '').strip()

    try:
        if action == 'approve':
            markup_req.approve(request.user, notes=review_notes, request=request)
            messages.success(
                request,
                f'Approved: "{markup_req.plan.name}" ({markup_req.scheme.name}) retail price updated '
                f'from R{markup_req.current_retail_rate:.2f} to R{markup_req.requested_retail_rate:.2f}.',
            )
        elif action == 'reject':
            markup_req.reject(request.user, notes=review_notes, request=request)
            messages.info(
                request,
                f'Rejected retail price change request for "{markup_req.plan.name}" ({markup_req.scheme.name}).',
            )
        else:
            messages.error(request, 'Invalid review action.')
    except (ValidationError, ValueError) as exc:
        err = '; '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        messages.error(request, err)

    return redirect('schemes:retail_markup_requests')
