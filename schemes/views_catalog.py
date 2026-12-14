"""
Central Plan Code Catalog & Rule Pull views.

Supports strictly isolated per-branch & per-underwriter Master Plans:
  - Browse Central Plan Codes filtered by Branch/Scope, Underwriter, and Plan Group
  - Pull (clone) an exact Master Plan (`master_plan_id` or code + underwriter) into a Scheme
  - Sync updated underwriting/eligibility rules from Master Plan to derived Scheme plans
  - Executive Master 2-Tab Excel Template Download & Importer (Admin / Superuser ONLY)
  - Branch-Safe Rate Sheet Download & Upload (Branch Owner & Admin — ZERO Net Risk leakage)
"""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from branches.models import Branch
from config.permissions import get_user_branches, get_user_schemes, is_read_only_user, user_has_role
from schemes.models import Plan, Scheme
from schemes.services_plan_catalog import (
    get_central_catalog_plans,
    pull_plan_from_code,
    sync_plan_rules_from_master,
)
from schemes.services_plan_excel import (
    build_branch_safe_rate_sheet_workbook,
    build_executive_master_template_workbook,
    import_branch_safe_rate_sheet_workbook,
    import_executive_master_workbook,
    workbook_to_bytes,
)


def _can_view_catalog(user):
    return user.is_superuser or user_has_role(
        user,
        'Administrator',
        'Branch Owner',
        'Finance Officer',
        'Compliance Auditor',
    )


def _can_pull_catalog_plans(user):
    if is_read_only_user(user):
        return False
    return user.is_superuser or user_has_role(user, 'Administrator', 'Branch Owner')


def _is_executive_admin(user):
    return user.is_superuser or user_has_role(user, 'Administrator')


def _parse_optional_decimal(raw):
    text = (raw or '').strip()
    if not text:
        return None
    try:
        return Decimal(text).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        raise ValueError(f'Invalid numeric amount: "{text}"')


@login_required
def plan_catalog_view(request):
    user = request.user
    if not _can_view_catalog(user):
        raise PermissionDenied('Only Branch Owners, Administrators, Finance, and Auditors can access the Central Plan Catalog.')

    search = (request.GET.get('q') or '').strip()
    underwriter_filter = (request.GET.get('underwriter') or '').strip()
    branch_filter = (request.GET.get('branch') or '').strip()
    plan_group_filter = (request.GET.get('plan_group') or '').strip()
    master_only = request.GET.get('master_only') == '1'

    can_see_net_risk = user.is_superuser or user_has_role(
        user, 'Administrator', 'Finance Officer', 'Compliance Auditor'
    )
    can_see_binder = can_see_net_risk or user_has_role(user, 'Branch Owner')
    can_pull = _can_pull_catalog_plans(user)
    is_exec_admin = _is_executive_admin(user)

    base_scoped = get_central_catalog_plans(user=user)
    catalog_plans = get_central_catalog_plans(
        user=user,
        search=search,
        underwriter=underwriter_filter,
        branch_id=branch_filter or None,
        plan_type_group=plan_group_filter,
        master_only=master_only,
    ).annotate(
        derived_count=Count('derived_plans', distinct=True),
        member_tier_count=Count('tiers', distinct=True),
        plan_tier_count=Count('plan_tiers', distinct=True),
    )

    accessible_schemes = get_user_schemes(user).filter(active=True).select_related('branch').order_by('branch__name', 'name')
    accessible_branches = get_user_branches(user).order_by('name')

    underwriters = (
        base_scoped.exclude(underwriter='')
        .values_list('underwriter', flat=True)
        .distinct()
        .order_by('underwriter')
    )
    plan_groups = (
        base_scoped.exclude(plan_type_group='')
        .values_list('plan_type_group', flat=True)
        .distinct()
        .order_by('plan_type_group')
    )

    return render(request, 'schemes/plan_catalog.html', {
        'catalog_plans': catalog_plans,
        'accessible_schemes': accessible_schemes,
        'accessible_branches': accessible_branches,
        'underwriters': underwriters,
        'plan_groups': plan_groups,
        'search': search,
        'underwriter_filter': underwriter_filter,
        'branch_filter': branch_filter,
        'plan_group_filter': plan_group_filter,
        'master_only': master_only,
        'is_global_viewer': can_see_net_risk,
        'is_exec_admin': is_exec_admin,
        'can_see_net_risk': can_see_net_risk,
        'can_see_binder': can_see_binder,
        'can_pull': can_pull,
    })


@login_required
def download_executive_master_template(request):
    """
    Admin / Executive ONLY: Download 2-tab Executive Master Excel template
    ("Policy Fields" + "Plan Rules").
      - ?mode=blank     -> reusable blank 2-sheet template with 2 example rows
      - ?mode=clientele -> pre-populated 144-plan Clientele 2-sheet workbook (default)
    """
    if not _is_executive_admin(request.user):
        raise PermissionDenied('Only Administrators / Executives can download the Executive Master Rate Template.')

    mode = (request.GET.get('mode') or 'clientele').strip().lower()
    if mode not in {'blank', 'clientele'}:
        mode = 'clientele'

    wb = build_executive_master_template_workbook(mode=mode)
    data = workbook_to_bytes(wb)
    filename = (
        'master_plan_and_rules_2tab_template.xlsx'
        if mode == 'blank'
        else 'clientele_executive_master_2tab_template.xlsx'
    )
    resp = HttpResponse(
        data,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp


@login_required
@require_POST
def import_executive_master_view(request):
    """Admin / Executive ONLY: Import a 1-tab or 2-tab Executive Master Plan & Rules workbook."""
    if not _is_executive_admin(request.user):
        raise PermissionDenied('Only Administrators / Executives can import Master Underwriter rate sheets.')

    master_file = request.FILES.get('master_file')
    rules_file = request.FILES.get('rules_file')
    if not master_file:
        messages.error(request, 'Please choose a Policy Fields / Executive Master Excel (.xlsx) file to upload.')
        return redirect('schemes:plan_catalog')

    catalog_scope = (request.POST.get('catalog_scope') or 'branch').strip().lower()
    direct_to_scheme = catalog_scope == 'scheme'
    branch_id = (request.POST.get('target_branch') or '').strip()
    target_branch = Branch.objects.filter(pk=branch_id).first() if branch_id.isdigit() else None
    scheme_id = (request.POST.get('target_scheme') or '').strip()
    target_scheme = None
    if direct_to_scheme:
        target_scheme = Scheme.objects.select_related('branch').filter(pk=scheme_id).first() if scheme_id.isdigit() else None
        if target_scheme is None:
            messages.error(request, 'Please select a Target Scheme / Funeral Parlour to import plans into.')
            return redirect('schemes:plan_catalog')
        target_branch = target_scheme.branch
    underwriter_override = (request.POST.get('underwriter_override') or '').strip()
    spread_type = (request.POST.get('spread_type') or 'none').strip().lower()
    update_existing = request.POST.get('update_existing') == 'on'

    try:
        spread_value = _parse_optional_decimal(request.POST.get('spread_value')) or Decimal('0.00')
        result = import_executive_master_workbook(
            master_file,
            rules_file=rules_file,
            target_branch=target_branch,
            target_scheme=target_scheme,
            catalog_scope='branch' if direct_to_scheme else catalog_scope,
            direct_to_scheme=direct_to_scheme,
            underwriter_override=underwriter_override,
            spread_type=spread_type,
            spread_value=spread_value,
            update_existing=update_existing,
            user=request.user,
            request=request,
        )
        tier_note = ''
        if result.get('extended_addon_rows') or result.get('tiers_created'):
            tier_note = (
                f' {result.get("extended_addon_rows", 0)} extended rate row(s) applied, '
                f'{result.get("tiers_created", 0)} member tier(s) built.'
            )
        if direct_to_scheme:
            msg = (
                f'Imported into Scheme "{target_scheme.name}": {result["created"]} live plan(s) created, '
                f'{result["updated"]} updated, {result["rules_matched"]} matched with Plan Rules.{tier_note} '
                f'Plans are now live in Create Policy & Retail Pricing.'
            )
        else:
            msg = (
                f'Executive Master Import complete: {result["created"]} created, {result["updated"]} updated, '
                f'{result["rules_matched"]} matched with Plan Rules.{tier_note}'
            )
        messages.success(request, msg)
        for err in result['errors'][:8]:
            messages.warning(request, err)
        if len(result['errors']) > 8:
            messages.warning(request, f'... and {len(result["errors"]) - 8} more row warning(s).')
    except (ValidationError, ValueError, PermissionDenied) as exc:
        err = '; '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        messages.error(request, f'Master import failed: {err}')
    except Exception as exc:
        messages.error(request, f'Master import failed: {exc}')

    return redirect('schemes:plan_catalog')


@login_required
def download_branch_rate_sheet_view(request):
    """
    Branch Owner & Admin: Download a Branch-Safe Rate Sheet (.xlsx) containing ONLY
    accessible master plans with Your Branch Rate (Binder) + editable yellow Wholesale/Retail columns.
    STRICTLY ZERO Net Risk Rate or Executive Spread columns.
    """
    user = request.user
    if not _can_pull_catalog_plans(user):
        raise PermissionDenied('Only Branch Owners and Administrators can download Branch Rate Sheets.')

    underwriter = (request.GET.get('underwriter') or '').strip()
    branch_filter = (request.GET.get('branch') or '').strip()
    plan_group = (request.GET.get('plan_group') or '').strip()
    scheme_id = (request.GET.get('scheme') or '').strip()

    target_scheme = None
    if scheme_id.isdigit():
        target_scheme = get_user_schemes(user).filter(pk=int(scheme_id)).first()

    plans_qs = get_central_catalog_plans(
        user=user,
        underwriter=underwriter,
        branch_id=branch_filter or None,
        plan_type_group=plan_group,
        master_only=True,
    )

    wb = build_branch_safe_rate_sheet_workbook(plans_qs, target_scheme=target_scheme)
    data = workbook_to_bytes(wb)
    uw_slug = (underwriter.lower().replace(' ', '_') + '_') if underwriter else ''
    resp = HttpResponse(
        data,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="branch_rate_sheet_{uw_slug}template.xlsx"'
    return resp


@login_required
@require_POST
def import_branch_rate_sheet_view(request):
    """Branch Owner & Admin: Upload a completed Branch-Safe Rate Sheet to bulk-create/update scheme plans."""
    user = request.user
    if not _can_pull_catalog_plans(user):
        raise PermissionDenied('Only Branch Owners and Administrators can upload Branch Rate Sheets.')

    sheet_file = request.FILES.get('branch_sheet_file')
    scheme_id = (request.POST.get('target_scheme') or '').strip()
    update_existing = request.POST.get('update_existing') == 'on'

    if not sheet_file:
        messages.error(request, 'Please select a completed Branch Rate Sheet (.xlsx) to upload.')
        return redirect('schemes:plan_catalog')

    accessible_schemes = get_user_schemes(user)
    target_scheme = get_object_or_404(accessible_schemes, pk=scheme_id)

    try:
        result = import_branch_safe_rate_sheet_workbook(
            sheet_file,
            target_scheme=target_scheme,
            update_existing=update_existing,
            user=user,
            request=request,
        )
        messages.success(
            request,
            f'Branch Rate Sheet applied to "{target_scheme.name}": {result["created"]} plan(s) created, '
            f'{result["updated"]} updated, {result["skipped"]} skipped.',
        )
        for err in result['errors'][:8]:
            messages.warning(request, err)
        if len(result['errors']) > 8:
            messages.warning(request, f'... and {len(result["errors"]) - 8} more row error(s).')
    except (ValidationError, ValueError, PermissionDenied) as exc:
        err = '; '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        messages.error(request, f'Branch Rate Sheet import failed: {err}')
    except Exception as exc:
        messages.error(request, f'Branch Rate Sheet import failed: {exc}')

    return redirect('schemes:plan_catalog')


@login_required
@require_POST
def pull_plan_to_scheme_view(request):
    user = request.user
    if not _can_pull_catalog_plans(user):
        raise PermissionDenied('Only Branch Owners and Administrators can pull central plans into schemes.')

    plan_code = (request.POST.get('plan_code') or '').strip().upper()
    master_plan_id_raw = (request.POST.get('master_plan_id') or '').strip()
    master_plan_id = int(master_plan_id_raw) if master_plan_id_raw.isdigit() else None
    underwriter = (request.POST.get('underwriter') or '').strip()
    scheme_id = request.POST.get('target_scheme')
    custom_name = (request.POST.get('plan_name') or '').strip() or None

    accessible_schemes = get_user_schemes(user)
    target_scheme = get_object_or_404(accessible_schemes, pk=scheme_id)

    try:
        wholesale_rate = _parse_optional_decimal(request.POST.get('wholesale_rate'))
        retail_premium = _parse_optional_decimal(request.POST.get('retail_premium'))
        binder_rate = None
        if user.is_superuser or user_has_role(user, 'Administrator'):
            binder_rate = _parse_optional_decimal(request.POST.get('binder_rate'))

        new_plan = pull_plan_from_code(
            plan_code=plan_code,
            target_scheme=target_scheme,
            master_plan_id=master_plan_id,
            underwriter=underwriter,
            name=custom_name,
            retail_premium=retail_premium,
            wholesale_rate=wholesale_rate,
            binder_rate=binder_rate,
            user=user,
            request=request,
        )
        messages.success(
            request,
            f'Pulled master plan "{new_plan.template_code}" ({new_plan.name}'
            f'{" · " + new_plan.underwriter if new_plan.underwriter else ""}) '
            f'into {target_scheme.name} (Wholesale R{new_plan.effective_wholesale_rate:.2f}, '
            f'Retail R{new_plan.effective_retail_rate:.2f}).',
        )
    except (ValidationError, ValueError) as exc:
        err = '; '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        messages.error(request, err)

    return redirect('schemes:plan_catalog')


@login_required
@require_POST
def sync_plan_from_master_view(request, plan_id):
    user = request.user
    if not _can_pull_catalog_plans(user):
        raise PermissionDenied('Only Branch Owners and Administrators can sync plan rules from a master code.')

    accessible_schemes = get_user_schemes(user)
    plan = get_object_or_404(Plan.objects.select_related('scheme', 'master_plan'), pk=plan_id, scheme__in=accessible_schemes)
    sync_tiers = request.POST.get('sync_tiers') == 'on'

    try:
        result = sync_plan_rules_from_master(plan, sync_tiers=sync_tiers, user=user, request=request)
        updated_count = len(result['updated_fields'])
        messages.success(
            request,
            f'Synced rules for "{plan.name}" from central plan {result["master"].template_code}: '
            f'{updated_count} rule field(s) updated, {result["tiers_synced"]} tier(s) synced. '
            f'Scheme retail selling price preserved (R{plan.effective_retail_rate:.2f}).',
        )
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))

    return redirect(request.POST.get('next') or 'schemes:plan_catalog')
