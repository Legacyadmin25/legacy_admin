"""
Role-based Dashboards for Legacyadmin with 4-tier pricing confidentiality:
  - Tier 1 (Net Risk / Insurer Cost): Executive / Superuser / Finance / Compliance ONLY
  - Tier 2 (Binder / Branch Buy Rate + Branch Markup): Executive + Branch Owner ONLY
  - Tier 3 (Wholesale / Scheme Cost + Scheme Markup): Executive + Branch + Scheme Manager
  - Tier 4 (Retail / Client Premium): Everyone
"""
from decimal import Decimal
import io
import json
from urllib.parse import quote

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from branches.models import Branch
from config.permissions import (
    filter_by_user_scope,
    get_user_branches,
    get_user_schemes,
    is_read_only_user,
    user_has_role,
)
from dashboard.services import build_dashboard_month_choices, build_financial_snapshot, parse_dashboard_month
from members.models import Policy
from members.models_public_enrollment import EnrollmentLink
from members.services_data_quality import build_scheme_action_tasks
from payments.models import PaymentAllocation
from reports.services import get_plan_rate_breakdown
from schemes.models import Plan, RetailMarkupRequest, Scheme
from settings_app.models import Agent, Underwriter


def get_active_policies_queryset(queryset=None):
    if queryset is None:
        queryset = Policy.objects.all()
    today = timezone.now().date()
    return queryset.exclude(status__in=['lapsed', 'cancelled', 'claimed', 'draft']).exclude(lapse_warning='lapsed').filter(
        Q(cover_date__isnull=True) | Q(cover_date__gte=today)
    )


def _can_see_net_risk(user):
    """Confidential Insurer Net Risk Rate & Executive Spread — Executive / Finance / Auditor ONLY."""
    return user.is_superuser or user_has_role(
        user, 'Administrator', 'Finance Officer', 'Compliance Auditor'
    )


def _can_see_binder_rate(user):
    """Branch Buy / Binder Rate & Branch Markup — Executive + Branch Owner ONLY."""
    return _can_see_net_risk(user) or user_has_role(user, 'Branch Owner')


def _is_executive_role(user):
    return user.is_superuser or user_has_role(
        user, 'Administrator', 'Finance Officer', 'Compliance Auditor', 'Claims Officer'
    )


# ─── ROLE ROUTER (/) ──────────────────────────────────────────────────────────
@login_required
def index(request):
    user = request.user

    if _is_executive_role(user):
        return admin_dashboard(request)

    if user_has_role(user, 'Branch Owner'):
        return redirect('dashboard:branch_dashboard')

    if user_has_role(user, 'Scheme Manager', 'Internal Admin'):
        first_scheme = get_user_schemes(user).order_by('name').first()
        if first_scheme:
            return redirect('dashboard:scheme_dashboard', scheme_id=first_scheme.pk)
        return render(request, 'dashboard/scheme_dashboard.html', {
            'error': 'No scheme has been assigned to your account yet. Please contact an administrator.',
        })

    if user_has_role(user, 'Agent'):
        return redirect('settings:agent_dashboard')

    if user.is_staff:
        return admin_dashboard(request)

    return render(request, 'dashboard/branch_dashboard.html', {
        'error': 'Your account does not have a dashboard role assigned yet. Please contact an administrator.',
    })


# ─── EXECUTIVE ADMIN DASHBOARD ────────────────────────────────────────────────
@login_required
def admin_dashboard(request):
    user = request.user
    if not (_is_executive_role(user) or user.is_staff):
        return redirect('dashboard:index')

    cover_month = parse_dashboard_month(request.GET.get('month'))
    filter_branch = (request.GET.get('branch') or '').strip()

    all_branches = get_user_branches(user).order_by('name')
    scoped_branches = all_branches.filter(pk=filter_branch) if filter_branch.isdigit() else all_branches
    scoped_schemes = filter_by_user_scope(
        Scheme.objects.select_related('branch').order_by('branch__name', 'name'),
        user,
        Scheme,
    )
    if filter_branch.isdigit():
        scoped_schemes = scoped_schemes.filter(branch_id=int(filter_branch))

    scoped_policies = filter_by_user_scope(Policy.objects.all(), user, Policy).filter(scheme__in=scoped_schemes)
    scoped_allocations = PaymentAllocation.objects.filter(scheme__in=scoped_schemes)

    snapshot = build_financial_snapshot(
        cover_month=cover_month,
        branches_qs=scoped_branches,
        schemes_qs=scoped_schemes,
        policies_qs=scoped_policies,
        allocations_qs=scoped_allocations,
    )

    plans_qs = Plan.objects.filter(scheme__in=scoped_schemes)
    agents_qs = Agent.objects.filter(scheme__in=scoped_schemes)
    top_agents = (
        scoped_policies.filter(underwritten_by__isnull=False)
        .values('underwritten_by__id', 'underwritten_by__full_name', 'underwritten_by__scheme__name')
        .annotate(policy_count=Count('id'))
        .order_by('-policy_count')[:6]
    )
    recent_policies = (
        scoped_policies.select_related('member', 'scheme', 'scheme__branch', 'plan', 'plan__master_plan')
        .order_by('-created_at', '-id')[:8]
    )

    branch_chart_json = json.dumps({
        'labels': [b['branch_name'] for b in snapshot['branch_rows']],
        'potential_wholesale': [float(b['potential_wholesale']) for b in snapshot['branch_rows']],
        'potential_uw': [float(b['potential_uw']) for b in snapshot['branch_rows']],
        'potential_binder': [float(b['potential_binder']) for b in snapshot['branch_rows']],
        'actual_allocated': [float(b['actual_allocated']) for b in snapshot['branch_rows']],
        'actual_lg': [float(b['actual_lg_portion']) for b in snapshot['branch_rows']],
    })
    trend_chart_json = json.dumps(snapshot['trend'])

    return render(request, 'dashboard/admin_dashboard.html', {
        'kpis': snapshot['kpis'],
        'branch_rows': snapshot['branch_rows'],
        'scheme_rows': snapshot['scheme_rows'],
        'underwriter_rows': snapshot['underwriter_rows'],
        'all_branches': all_branches,
        'filter_branch': filter_branch,
        'cover_month': cover_month,
        'month_choices': build_dashboard_month_choices(cover_month),
        'selected_month_value': cover_month.strftime('%Y-%m'),
        'total_plans': plans_qs.count(),
        'active_plans': plans_qs.filter(is_active=True).count(),
        'total_agents': agents_qs.count(),
        'total_underwriters': Underwriter.objects.count(),
        'top_agents': top_agents,
        'recent_policies': recent_policies,
        'branch_chart_json': branch_chart_json,
        'trend_chart_json': trend_chart_json,
        'pending_markup_requests_count': RetailMarkupRequest.objects.filter(
            scheme__in=scoped_schemes, status='pending'
        ).count(),
        'can_see_net_risk': _can_see_net_risk(user),
        'can_see_binder': _can_see_binder_rate(user),
    })


# ─── BRANCH OPERATIONS DASHBOARD ──────────────────────────────────────────────
@login_required
def branch_dashboard(request, branch_id=None):
    user = request.user
    if not (user.is_superuser or user_has_role(user, 'Administrator', 'Branch Owner', 'Finance Officer', 'Compliance Auditor')):
        raise PermissionDenied('You do not have permission to view the branch dashboard.')

    accessible_branches = get_user_branches(user).order_by('name')
    if branch_id is not None:
        branch = get_object_or_404(Branch, pk=branch_id)
        if not accessible_branches.filter(pk=branch.pk).exists():
            raise PermissionDenied('You do not have access to this branch.')
    elif user_has_role(user, 'Branch Owner') and not _is_executive_role(user):
        branch = user.branch
        if not branch:
            return render(request, 'dashboard/branch_dashboard.html', {
                'error': 'No branch is assigned to your user profile yet. Please contact an administrator.',
            })
    else:
        branch = accessible_branches.first()
        if not branch:
            return render(request, 'dashboard/branch_dashboard.html', {
                'error': 'No branches exist yet. Create a branch in Settings → Branch Setup to get started.',
            })

    cover_month = parse_dashboard_month(request.GET.get('month'))
    branch_qs = Branch.objects.filter(pk=branch.pk)
    schemes_qs = Scheme.objects.filter(branch=branch).select_related('branch').order_by('name')
    policies_qs = Policy.objects.filter(scheme__branch=branch)
    allocations_qs = PaymentAllocation.objects.filter(Q(branch=branch) | Q(scheme__branch=branch))

    snapshot = build_financial_snapshot(
        cover_month=cover_month,
        branches_qs=branch_qs,
        schemes_qs=schemes_qs,
        policies_qs=policies_qs,
        allocations_qs=allocations_qs,
    )

    can_see_net_risk = _can_see_net_risk(user)
    can_see_binder = _can_see_binder_rate(user)

    agents = Agent.objects.filter(scheme__branch=branch).select_related('scheme').order_by('full_name')
    top_agents = (
        policies_qs.filter(underwritten_by__isnull=False)
        .values('underwritten_by__id', 'underwritten_by__full_name', 'underwritten_by__scheme__name')
        .annotate(policy_count=Count('id'))
        .order_by('-policy_count')[:6]
    )
    recent_policies = (
        policies_qs.select_related('member', 'scheme', 'plan', 'plan__master_plan')
        .order_by('-created_at', '-id')[:8]
    )

    # Confidentiality-filtered chart JSON: Branch Owner sees Binder & Branch Markup, NEVER Net Risk / Exec Spread
    scheme_chart_json = json.dumps({
        'labels': [s['scheme_name'] for s in snapshot['scheme_rows']],
        'potential_wholesale': [float(s['potential_wholesale']) for s in snapshot['scheme_rows']],
        'potential_binder': [float(s['potential_binder']) for s in snapshot['scheme_rows']],
        'actual_allocated': [float(s['actual_allocated']) for s in snapshot['scheme_rows']],
        'actual_branch_markup': [float(s['actual_branch_markup']) for s in snapshot['scheme_rows']],
    })
    trend_payload = {
        'labels': snapshot['trend']['labels'],
        'actual_paid': snapshot['trend']['actual_paid'],
        'actual_binder': snapshot['trend']['actual_binder'],
        'actual_branch_markup': snapshot['trend']['actual_branch_markup'],
        'new_policies': snapshot['trend']['new_policies'],
    }
    if can_see_net_risk:
        trend_payload['actual_uw'] = snapshot['trend']['actual_uw']
        trend_payload['actual_lg'] = snapshot['trend']['actual_lg']

    return render(request, 'dashboard/branch_dashboard.html', {
        'branch': branch,
        'accessible_branches': accessible_branches,
        'cover_month': cover_month,
        'month_choices': build_dashboard_month_choices(cover_month),
        'selected_month_value': cover_month.strftime('%Y-%m'),
        'kpis': snapshot['kpis'],
        'scheme_rows': snapshot['scheme_rows'],
        'underwriter_rows': snapshot['underwriter_rows'],
        'agents': agents,
        'top_agents': top_agents,
        'recent_policies': recent_policies,
        'scheme_chart_json': scheme_chart_json,
        'trend_chart_json': json.dumps(trend_payload),
        'pending_markup_requests_count': RetailMarkupRequest.objects.filter(
            scheme__branch=branch, status='pending'
        ).count(),
        'can_see_net_risk': can_see_net_risk,
        'can_see_binder': can_see_binder,
        'can_see_internal_margins': can_see_binder,
    })


def _get_or_create_scheme_enrollment_link(request, user, scheme):
    """Resolve the user's or scheme's active public DIY enrollment link, creating one if needed."""
    try:
        profile = user.userprofile
        profile_link = getattr(profile, 'latest_enrollment_link', None)
    except (AttributeError, ObjectDoesNotExist):
        profile_link = None

    if profile_link and profile_link.scheme_id == scheme.pk and profile_link.is_valid():
        return profile_link

    try:
        agent = user.agent
    except (AttributeError, ObjectDoesNotExist):
        agent = None

    if agent:
        for link in agent.enrollment_links.filter(scheme=scheme, is_active=True).order_by('-created_at'):
            if link.is_valid():
                return link

    for link in EnrollmentLink.objects.filter(scheme=scheme, is_active=True, agent__isnull=True).order_by('-created_at'):
        if link.is_valid():
            return link

    for link in EnrollmentLink.objects.filter(scheme=scheme, is_active=True).order_by('-created_at'):
        if link.is_valid():
            return link

    if not scheme.branch_id:
        return None

    link = EnrollmentLink.objects.create(
        scheme=scheme,
        branch=scheme.branch,
        created_by=user,
    )
    short_url = link.get_internal_short_url(request)
    if short_url:
        link.short_url = short_url
        link.short_url_provider = 'internal'
        link.save(update_fields=['short_url', 'short_url_provider'])
    return link


# ─── SCHEME OPERATIONS DASHBOARD ──────────────────────────────────────────────
@login_required
def scheme_dashboard(request, scheme_id):
    user = request.user
    scheme = get_object_or_404(Scheme.objects.select_related('branch'), pk=scheme_id)

    accessible_schemes = get_user_schemes(user).select_related('branch').order_by('name')
    if not accessible_schemes.filter(pk=scheme.pk).exists():
        raise PermissionDenied('You do not have permission to view this scheme dashboard.')

    cover_month = parse_dashboard_month(request.GET.get('month'))
    branch_qs = Branch.objects.filter(pk=scheme.branch_id) if scheme.branch_id else Branch.objects.none()
    schemes_qs = Scheme.objects.filter(pk=scheme.pk)
    policies_qs = Policy.objects.filter(scheme=scheme)
    allocations_qs = PaymentAllocation.objects.filter(scheme=scheme)

    snapshot = build_financial_snapshot(
        cover_month=cover_month,
        branches_qs=branch_qs,
        schemes_qs=schemes_qs,
        policies_qs=policies_qs,
        allocations_qs=allocations_qs,
    )

    can_see_net_risk = _can_see_net_risk(user)
    can_see_binder = _can_see_binder_rate(user)

    # Plan-level 4-tier breakdown (pulled from Plan Creator setup)
    plans_qs = (
        Plan.objects.select_related('master_plan')
        .filter(scheme=scheme, is_master_template=False)
        .order_by('-is_active', 'name')
    )
    plan_counts = {
        row['plan_id']: row['total']
        for row in policies_qs.exclude(status__in=['cancelled', 'claimed', 'lapsed', 'draft'])
        .values('plan_id')
        .annotate(total=Count('id'))
    }
    plan_rows = []
    for plan in plans_qs:
        rates = get_plan_rate_breakdown(plan)
        active_cnt = plan_counts.get(plan.pk, 0)
        needs_retail_price = bool(
            plan.is_active
            and rates['wholesale_amount'] > Decimal('0.00')
            and rates['retail_premium'] <= rates['wholesale_amount']
        )
        plan_rows.append({
            'plan': plan,
            'is_active': bool(plan.is_active),
            'underwriter_label': plan.display_underwriter,
            'needs_retail_price': needs_retail_price,
            'active_policies': active_cnt,
            'underwriter': rates['underwriter'],
            'retail_premium': rates['retail_premium'],
            'wholesale_amount': rates['wholesale_amount'],
            'scheme_markup': rates['scheme_markup'],
            'scheme_margin_pct': rates['scheme_margin_pct'],
            'binder_rate': rates['binder_rate'],
            'branch_markup': rates['branch_markup'],
            'uw_premium': rates['net_risk_rate'],
            'exec_spread': rates['executive_spread'],
            'lg_portion': rates['legacy_guard_portion'],
            'margin_pct': rates['net_margin_pct'],
            'potential_retail': rates['retail_premium'] * active_cnt,
            'potential_wholesale': rates['wholesale_amount'] * active_cnt,
            'potential_scheme_markup': rates['scheme_markup'] * active_cnt,
            'potential_binder': rates['binder_rate'] * active_cnt,
            'potential_uw': rates['net_risk_rate'] * active_cnt,
        })

    total_active_plans_count = sum(1 for r in plan_rows if r['is_active'])
    unpriced_active_plans_count = sum(1 for r in plan_rows if r['needs_retail_price'])
    inactive_zero_policy_count = sum(
        1 for r in plan_rows if (not r['is_active']) and r['active_policies'] == 0
    )
    plan_underwriters = sorted({r['underwriter_label'] for r in plan_rows if r['underwriter_label']})

    agents = (
        Agent.objects.filter(scheme=scheme)
        .annotate(policy_count=Count('policy', filter=Q(policy__scheme=scheme)))
        .order_by('-policy_count', 'full_name')
    )
    recent_policies = (
        policies_qs.select_related('member', 'plan', 'plan__master_plan', 'underwritten_by')
        .order_by('-created_at', '-id')[:10]
    )

    # Confidentiality-filtered trend JSON for Scheme Dashboard
    trend_payload = {
        'labels': snapshot['trend']['labels'],
        'actual_paid': snapshot['trend']['actual_paid'],
        'actual_wholesale': snapshot['trend']['actual_wholesale'],
        'actual_scheme_markup': snapshot['trend']['actual_scheme_markup'],
        'new_policies': snapshot['trend']['new_policies'],
    }
    if can_see_binder:
        trend_payload['actual_binder'] = snapshot['trend']['actual_binder']
        trend_payload['actual_branch_markup'] = snapshot['trend']['actual_branch_markup']
    if can_see_net_risk:
        trend_payload['actual_uw'] = snapshot['trend']['actual_uw']
        trend_payload['actual_lg'] = snapshot['trend']['actual_lg']

    scheme_markup_requests = (
        RetailMarkupRequest.objects.filter(scheme=scheme)
        .select_related('plan', 'requested_by', 'reviewed_by')
        .order_by('-created_at', '-id')[:10]
    )
    pending_markup_requests_count = RetailMarkupRequest.objects.filter(
        scheme=scheme, status='pending'
    ).count()
    can_request_retail_markup = (
        not is_read_only_user(user)
        and (
            user.is_superuser
            or user_has_role(user, 'Administrator', 'Branch Owner', 'Scheme Manager')
        )
    )

    scheme_enrollment_link = _get_or_create_scheme_enrollment_link(request, user, scheme)
    scheme_signup_url = (
        (scheme_enrollment_link.short_url or scheme_enrollment_link.get_internal_short_url(request))
        if scheme_enrollment_link else ''
    )
    scheme_full_signup_url = scheme_enrollment_link.get_apply_url(request) if scheme_enrollment_link else ''
    scheme_signup_whatsapp_url = (
        f"https://wa.me/?text={quote(f'Apply online for {scheme.name} funeral cover: {scheme_signup_url}')}"
        if scheme_signup_url else ''
    )
    scheme_action_tasks = build_scheme_action_tasks(policies_qs, limit=25)

    billing_banner_invoice = None
    billing_banner_overdue = False
    billing_settings = None
    try:
        from settings_app.models import SchemeBillingInvoice, SystemBillingSettings

        billing_settings = SystemBillingSettings.get_solo()
        if (
            billing_settings.show_dashboard_banner
            and (not scheme.branch or scheme.branch.code != 'DEMO')
        ):
            unpaid_qs = SchemeBillingInvoice.objects.filter(
                scheme=scheme,
                status='UNPAID',
                total_amount__gt=Decimal('0.00'),
            )
            if scheme.billing_paid_by_branch:
                unpaid_qs = unpaid_qs.filter(base_system_fee=Decimal('0.00'))
            billing_banner_invoice = (
                unpaid_qs.filter(billing_month=cover_month).first()
                or unpaid_qs.order_by('-billing_month').first()
            )
            if billing_banner_invoice:
                billing_banner_overdue = timezone.localdate() > billing_banner_invoice.due_date
    except Exception:
        billing_banner_invoice = None

    return render(request, 'dashboard/scheme_dashboard.html', {
        'scheme': scheme,
        'accessible_schemes': accessible_schemes,
        'cover_month': cover_month,
        'month_choices': build_dashboard_month_choices(cover_month),
        'selected_month_value': cover_month.strftime('%Y-%m'),
        'kpis': snapshot['kpis'],
        'plan_rows': plan_rows,
        'total_active_plans_count': total_active_plans_count,
        'unpriced_active_plans_count': unpriced_active_plans_count,
        'inactive_zero_policy_count': inactive_zero_policy_count,
        'plan_underwriters': plan_underwriters,
        'show_retail_pricing_popup': bool(
            unpriced_active_plans_count > 0 and can_request_retail_markup and not can_see_binder
        ),
        'underwriter_rows': snapshot['underwriter_rows'],
        'agents': agents,
        'recent_policies': recent_policies,
        'scheme_markup_requests': scheme_markup_requests,
        'pending_markup_requests_count': pending_markup_requests_count,
        'can_request_retail_markup': can_request_retail_markup,
        'direct_retail_pricing_enabled': bool(scheme.allow_direct_retail_pricing or can_see_binder),
        'scheme_enrollment_link': scheme_enrollment_link,
        'scheme_signup_url': scheme_signup_url,
        'scheme_full_signup_url': scheme_full_signup_url,
        'scheme_signup_whatsapp_url': scheme_signup_whatsapp_url,
        'scheme_action_tasks': scheme_action_tasks,
        'trend_chart_json': json.dumps(trend_payload),
        'can_see_net_risk': can_see_net_risk,
        'can_see_binder': can_see_binder,
        'can_see_internal_margins': can_see_binder,
        'billing_settings': billing_settings,
        'billing_banner_invoice': billing_banner_invoice,
        'billing_banner_overdue': billing_banner_overdue,
        'is_billing_admin': bool(user.is_superuser or user_has_role(user, 'Administrator')),
    })


# ─── DASHBOARD EXPORTS ────────────────────────────────────────────────────────
@login_required
def export_dashboard_excel(request):
    user = request.user
    cover_month = parse_dashboard_month(request.GET.get('month'))
    branches_qs = get_user_branches(user)
    schemes_qs = get_user_schemes(user)
    policies_qs = filter_by_user_scope(Policy.objects.all(), user, Policy)
    allocations_qs = PaymentAllocation.objects.filter(scheme__in=schemes_qs)

    snapshot = build_financial_snapshot(
        cover_month=cover_month,
        branches_qs=branches_qs,
        schemes_qs=schemes_qs,
        policies_qs=policies_qs,
        allocations_qs=allocations_qs,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = 'Branch-Scheme Summary'
    header_fill = PatternFill(fill_type='solid', fgColor='D9EAF7')
    bold = Font(bold=True)

    can_see_net_risk = _can_see_net_risk(user)
    can_see_binder = _can_see_binder_rate(user)

    if can_see_net_risk:
        headers = [
            'Branch', 'Scheme', 'Active Policies', 'Paid Policies', 'Collection %',
            'Potential Retail', 'Potential Wholesale', 'Potential Binder', 'Potential Net Risk (UW)',
            'Actual Paid', 'Actual Binder', 'Actual Net Risk Payable',
            'Executive Spread', 'Branch Markup', 'Scheme Markup', 'Legacy Guard Portion', 'Net Margin %',
        ]
    elif can_see_binder:
        headers = [
            'Branch', 'Scheme', 'Active Policies', 'Paid Policies', 'Collection %',
            'Potential Retail', 'Potential Wholesale', 'Potential Underwriting (Binder)',
            'Actual Paid', 'Actual Underwriting Payable', 'Branch Markup', 'Branch Margin %', 'Scheme Markup',
        ]
    else:
        headers = [
            'Branch', 'Scheme', 'Active Policies', 'Paid Policies', 'Collection %',
            'Potential Retail', 'Wholesale Cost (to Branch)', 'Potential Scheme Markup',
            'Actual Paid', 'Actual Wholesale', 'Actual Scheme Markup', 'Scheme Markup %',
        ]

    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=h)
        cell.fill = header_fill
        cell.font = bold

    for row_idx, r in enumerate(snapshot['scheme_rows'], start=2):
        if can_see_net_risk:
            vals = [
                r['branch_name'], r['scheme_name'], r['active_policies'], r['paid_policies'],
                float(r['collection_rate_pct']), float(r['potential_retail']), float(r['potential_wholesale']),
                float(r['potential_binder']), float(r['potential_uw']),
                float(r['actual_allocated']), float(r['actual_binder']), float(r['actual_uw']),
                float(r['actual_exec_spread']), float(r['actual_branch_markup']), float(r['actual_scheme_markup']),
                float(r['actual_lg_portion']), float(r['actual_margin_pct']),
            ]
        elif can_see_binder:
            vals = [
                r['branch_name'], r['scheme_name'], r['active_policies'], r['paid_policies'],
                float(r['collection_rate_pct']), float(r['potential_retail']), float(r['potential_wholesale']),
                float(r['potential_binder']), float(r['actual_allocated']), float(r['actual_binder']),
                float(r['actual_branch_markup']), float(r['branch_margin_pct']), float(r['actual_scheme_markup']),
            ]
        else:
            vals = [
                r['branch_name'], r['scheme_name'], r['active_policies'], r['paid_policies'],
                float(r['collection_rate_pct']), float(r['potential_retail']), float(r['potential_wholesale']),
                float(r['potential_scheme_markup']), float(r['actual_allocated']), float(r['actual_wholesale']),
                float(r['actual_scheme_markup']), float(r['scheme_margin_pct']),
            ]
        for col_idx, val in enumerate(vals, start=1):
            ws.cell(row=row_idx, column=col_idx, value=val)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    resp = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="dashboard-summary-{cover_month:%Y-%m}.xlsx"'
    return resp


@login_required
def export_dashboard_pdf(request):
    from weasyprint import HTML
    from django.utils.html import escape

    user = request.user
    cover_month = parse_dashboard_month(request.GET.get('month'))
    snapshot = build_financial_snapshot(
        cover_month=cover_month,
        branches_qs=get_user_branches(user),
        schemes_qs=get_user_schemes(user),
        policies_qs=filter_by_user_scope(Policy.objects.all(), user, Policy),
        allocations_qs=PaymentAllocation.objects.filter(scheme__in=get_user_schemes(user)),
    )
    k = snapshot['kpis']
    rows_html = ''.join(
        f"<tr><td>{escape(r['branch_name'])}</td><td>{escape(r['scheme_name'])}</td>"
        f"<td>{r['active_policies']}</td><td>{r['paid_policies']}</td><td>{r['collection_rate_pct']}%</td>"
        f"<td>R{r['potential_retail']:.2f}</td><td>R{r['potential_wholesale']:.2f}</td><td>R{r['actual_allocated']:.2f}</td></tr>"
        for r in snapshot['scheme_rows']
    )
    html = f"""
    <html><head><style>
      body {{ font-family: Arial, sans-serif; font-size: 10px; }}
      table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
      th, td {{ border: 1px solid #cbd5e1; padding: 6px; text-align: left; }}
      th {{ background: #d9eaf7; }}
    </style></head><body>
      <h1>Legacy Core Dashboard Summary ({cover_month:%B %Y})</h1>
      <p>Active Policies: {k['active_policies']} | Paid: {k['paid_policies']} ({k['collection_rate_pct']}%) |
         Potential Retail: R{k['potential_retail']:.2f} | Potential Wholesale: R{k['potential_wholesale']:.2f} |
         Actual Paid: R{k['actual_allocated']:.2f}</p>
      <table>
        <thead><tr><th>Branch</th><th>Scheme</th><th>Active</th><th>Paid</th><th>Collection %</th><th>Potential Retail</th><th>Potential Wholesale</th><th>Actual Paid</th></tr></thead>
        <tbody>{rows_html}</tbody>
      </table>
    </body></html>
    """
    pdf = HTML(string=html).write_pdf()
    resp = HttpResponse(pdf, content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="dashboard-summary-{cover_month:%Y-%m}.pdf"'
    return resp
