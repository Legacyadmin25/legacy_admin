from django.contrib.auth.decorators import login_required
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse

from branches.models import Branch
from config.permissions import (
    filter_by_user_scope,
    get_primary_group,
    get_user_branches,
    get_user_schemes,
    user_has_role,
)
from members.models import Policy
from schemes.models import Scheme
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
    date_from = (request.GET.get('date_from') or '').strip()
    date_to = (request.GET.get('date_to') or '').strip()
    cover_min = (request.GET.get('cover_min') or '').strip()
    cover_max = (request.GET.get('cover_max') or '').strip()
    payment_method = (request.GET.get('payment_method') or '').strip()

    # Multi-tenant base queryset scoped by central permissions
    base_qs = filter_by_user_scope(
        Policy.objects.select_related('member', 'plan', 'scheme', 'scheme__branch', 'underwritten_by')
        .prefetch_related('dependents', 'beneficiaries'),
        user,
        Policy,
    )

    # Exact policy / membership / underwriter policy number auto-redirect (within user's scope!)
    if q and len(q) >= 4:
        exact_policy = base_qs.filter(
            Q(policy_number__iexact=q)
            | Q(membership_number__iexact=q)
            | Q(uw_membership_number__iexact=q)
            | Q(underwriter_policy_number__iexact=q)
            | Q(easypay_number__iexact=q)
        ).first()
        if exact_policy:
            return redirect(reverse('members:policy_detail', kwargs={'policy_id': exact_policy.id}))

    policies = base_qs

    # Text search across member details + all policy identifiers (incl. Underwriter Policy Number)
    if q:
        policies = policies.filter(
            Q(member__first_name__icontains=q)
            | Q(member__last_name__icontains=q)
            | Q(member__phone_number__icontains=q)
            | Q(member__email__icontains=q)
            | Q(policy_number__icontains=q)
            | Q(membership_number__icontains=q)
            | Q(uw_membership_number__icontains=q)
            | Q(underwriter_policy_number__icontains=q)
            | Q(easypay_number__icontains=q)
        )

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

    policies = policies.order_by('-created_at', '-id')

    paginator = Paginator(policies, 25)
    page = request.GET.get('page')
    try:
        paginated_policies = paginator.page(page)
    except PageNotAnInteger:
        paginated_policies = paginator.page(1)
    except EmptyPage:
        paginated_policies = paginator.page(paginator.num_pages)

    agents = Agent.objects.filter(scheme__in=accessible_schemes).order_by('full_name')
    can_use_ai_search = user.is_superuser or user_has_role(
        user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Internal Admin'
    )

    context = {
        'policies': paginated_policies,
        'branches': accessible_branches,
        'schemes': accessible_schemes,
        'agents': agents,
        'status_choices': Policy.STATUS_CHOICES,
        'payment_methods': Policy.PAYMENT_METHODS,
        'q': q,
        'status': status,
        'selected_branch': branch_id,
        'selected_scheme': scheme_id,
        'selected_agent': agent_id,
        'date_from': date_from,
        'date_to': date_to,
        'cover_min': cover_min,
        'cover_max': cover_max,
        'selected_payment_method': payment_method,
        'selected_tab': 'search',
        'user_role': get_primary_group(user),
        'can_use_ai_search': can_use_ai_search,
        'total_results': paginator.count,
        'is_paginated': paginator.num_pages > 1,
        'page_obj': paginated_policies,
    }
    return render(request, 'members/find_policy/tabs/member_search.html', context)
