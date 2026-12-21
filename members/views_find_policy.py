from django.contrib.auth.decorators import login_required
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse

from config.permissions import (
    filter_by_user_scope,
    get_primary_group,
    get_user_branches,
    get_user_schemes,
    user_has_role,
)
from members.models import Policy
from members.services_policy_search import (
    annotate_match_reasons,
    find_exact_policy_redirect,
    search_policies,
)
from settings_app.models import Agent


@login_required
def find_policy(request):
    user = request.user
    q = (request.GET.get('q') or '').strip()

    # Advanced filters
    status = (request.GET.get('status') or '').strip()
    branch_id = (request.GET.get('branch') or '').strip()
    scheme_id = (request.GET.get('scheme') or '').strip()
    agent_id = (request.GET.get('agent') or '').strip()
    underwriter = (request.GET.get('underwriter') or '').strip()
    date_from = (request.GET.get('date_from') or '').strip()
    date_to = (request.GET.get('date_to') or '').strip()
    cover_min = (request.GET.get('cover_min') or '').strip()
    cover_max = (request.GET.get('cover_max') or '').strip()
    payment_method = (request.GET.get('payment_method') or '').strip()
    has_dependents = (request.GET.get('has_dependents') or '').strip().lower()
    has_spouse = (request.GET.get('has_spouse') or '').strip().lower()

    # Multi-tenant base queryset scoped by central permissions
    base_qs = filter_by_user_scope(
        Policy.objects.select_related('member', 'plan', 'plan__master_plan', 'scheme', 'scheme__branch', 'underwritten_by')
        .prefetch_related('dependents', 'beneficiaries'),
        user,
        Policy,
    )
    total_in_scope = base_qs.count()

    # Exact policy / membership / underwriter policy / EasyPay number auto-redirect (within scope)
    if q and not any([
        status, branch_id, scheme_id, agent_id, underwriter,
        date_from, date_to, cover_min, cover_max, payment_method,
        has_dependents, has_spouse,
    ]):
        exact_policy = find_exact_policy_redirect(base_qs, q)
        if exact_policy:
            return redirect(reverse('members:policy_detail', kwargs={'policy_id': exact_policy.id}))

    policies = base_qs
    encrypted_reasons = {}

    # Multi-field universal search (including encrypted ID / passport numbers)
    if q:
        policies, encrypted_reasons = search_policies(base_qs, q, include_reasons=True)

    # Status filter using real Policy.status choices
    valid_statuses = {code for code, _ in Policy.STATUS_CHOICES}
    if status in valid_statuses:
        policies = policies.filter(status=status)

    accessible_branches = get_user_branches(user).order_by('name')
    accessible_schemes = get_user_schemes(user).select_related('branch').order_by('name')

    if branch_id.isdigit() and accessible_branches.filter(pk=int(branch_id)).exists():
        policies = policies.filter(scheme__branch_id=int(branch_id))

    if scheme_id.isdigit() and accessible_schemes.filter(pk=int(scheme_id)).exists():
        policies = policies.filter(scheme_id=int(scheme_id))

    if agent_id.isdigit():
        policies = policies.filter(underwritten_by_id=int(agent_id))

    if underwriter:
        policies = policies.filter(plan__underwriter__iexact=underwriter)

    if date_from:
        try:
            policies = policies.filter(start_date__gte=date_from)
        except ValueError:
            pass

    if date_to:
        try:
            policies = policies.filter(start_date__lte=date_to)
        except ValueError:
            pass

    if cover_min.isdigit():
        policies = policies.filter(cover_amount__gte=cover_min)

    if cover_max.isdigit():
        policies = policies.filter(cover_amount__lte=cover_max)

    if payment_method:
        policies = policies.filter(payment_method=payment_method)

    if has_dependents == 'yes':
        policies = policies.filter(dependents__isnull=False).distinct()
    elif has_dependents == 'no':
        policies = policies.filter(dependents__isnull=True)

    if has_spouse == 'yes':
        policies = policies.exclude(member__spouse_first_name='').exclude(member__spouse_first_name__isnull=True)
    elif has_spouse == 'no':
        policies = policies.filter(Q(member__spouse_first_name='') | Q(member__spouse_first_name__isnull=True))

    policies = policies.order_by('-created_at', '-id')

    paginator = Paginator(policies, 25)
    page = request.GET.get('page')
    try:
        paginated_policies = paginator.page(page)
    except PageNotAnInteger:
        paginated_policies = paginator.page(1)
    except EmptyPage:
        paginated_policies = paginator.page(paginator.num_pages)

    if q:
        annotate_match_reasons(paginated_policies.object_list, q, encrypted_reasons)

    agents = Agent.objects.filter(scheme__in=accessible_schemes).order_by('full_name', 'surname')
    underwriters = sorted({
        u.strip()
        for u in base_qs.exclude(plan__underwriter__isnull=True).exclude(plan__underwriter='').values_list('plan__underwriter', flat=True).distinct()
        if u and u.strip()
    })
    can_use_ai_search = user.is_superuser or user_has_role(
        user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Internal Admin'
    )
    has_active_filters = any([
        q, status, branch_id, scheme_id, agent_id, underwriter,
        date_from, date_to, cover_min, cover_max, payment_method,
        has_dependents, has_spouse,
    ])

    context = {
        'policies': paginated_policies,
        'branches': accessible_branches,
        'schemes': accessible_schemes,
        'agents': agents,
        'underwriters': underwriters,
        'status_choices': Policy.STATUS_CHOICES,
        'payment_methods': Policy.PAYMENT_METHODS,
        'q': q,
        'status': status,
        'selected_branch': branch_id,
        'selected_scheme': scheme_id,
        'selected_agent': agent_id,
        'selected_underwriter': underwriter,
        'date_from': date_from,
        'date_to': date_to,
        'cover_min': cover_min,
        'cover_max': cover_max,
        'selected_payment_method': payment_method,
        'selected_has_dependents': has_dependents,
        'selected_has_spouse': has_spouse,
        'selected_tab': 'search',
        'user_role': get_primary_group(user),
        'can_use_ai_search': can_use_ai_search,
        'total_results': paginator.count,
        'total_in_scope': total_in_scope,
        'has_active_filters': has_active_filters,
        'is_paginated': paginator.num_pages > 1,
        'page_obj': paginated_policies,
    }
    return render(request, 'members/find_policy/tabs/member_search.html', context)
