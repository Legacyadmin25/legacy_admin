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
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from branches.models import Branch
from config.permissions import get_user_branches, get_user_schemes, is_read_only_user, user_has_role
from schemes.models import Plan, Scheme
from schemes.services_plan_catalog import (
    can_user_access_catalog_plan,
    get_central_catalog_plans,
    pull_plan_from_code,
    sync_plan_rules_from_master,
)
from schemes.services_plan_excel import (
    build_bespoke_scheme_products_template_workbook,
    build_branch_safe_rate_sheet_workbook,
    build_executive_master_template_workbook,
    import_bespoke_scheme_products_workbook,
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
    scheme_filter = (request.GET.get('scheme') or '').strip()
    target_scheme_id = (request.GET.get('target_scheme') or '').strip()
    raw_view = (request.GET.get('view') or '').strip().lower()
    master_only_param = request.GET.get('master_only') == '1'

    can_see_net_risk = user.is_superuser or user_has_role(
        user, 'Administrator', 'Finance Officer', 'Compliance Auditor'
    )
    can_see_binder = can_see_net_risk or user_has_role(user, 'Branch Owner')
    can_pull = _can_pull_catalog_plans(user)
    is_exec_admin = _is_executive_admin(user)

    base_scoped = get_central_catalog_plans(user=user)
    master_q = Q(is_master_template=True) | Q(is_wholesale=True)
    master_count = base_scoped.filter(master_q).count()
    all_count = base_scoped.count()

    if raw_view in ('master', 'scheme', 'all'):
        view_mode = raw_view
    elif master_only_param:
        view_mode = 'master'
    elif scheme_filter.isdigit():
        view_mode = 'scheme'
    else:
        view_mode = 'master' if master_count > 0 else 'all'
    master_only = (view_mode == 'master')

    catalog_qs = get_central_catalog_plans(
        user=user,
        search=search,
        underwriter=underwriter_filter,
        branch_id=branch_filter or None,
        plan_type_group=plan_group_filter,
        master_only=master_only,
    )
    if view_mode == 'scheme' and scheme_filter.isdigit():
        catalog_qs = catalog_qs.filter(scheme_id=int(scheme_filter))

    catalog_plans = list(
        catalog_qs.annotate(
            derived_count=Count('derived_plans', distinct=True),
            member_tier_count=Count('tiers', distinct=True),
            plan_tier_count=Count('plan_tiers', distinct=True),
        )
    )

    accessible_schemes = get_user_schemes(user).filter(active=True).select_related('branch').order_by('branch__name', 'name')
    accessible_branches = get_user_branches(user).order_by('name')

    selected_target_scheme = None
    existing_target_codes = set()
    existing_target_names = set()
    if target_scheme_id.isdigit():
        selected_target_scheme = accessible_schemes.filter(pk=int(target_scheme_id)).first()
        if selected_target_scheme:
            for tc, nm in Plan.objects.filter(scheme=selected_target_scheme).values_list('template_code', 'name'):
                if tc:
                    existing_target_codes.add(tc.strip().upper())
                if nm:
                    existing_target_names.add(nm.strip().lower())

    view_base = get_central_catalog_plans(
        user=user,
        search=search,
        branch_id=branch_filter or None,
        master_only=master_only,
    )
    if view_mode == 'scheme' and scheme_filter.isdigit():
        view_base = view_base.filter(scheme_id=int(scheme_filter))
    uw_rows = view_base.exclude(underwriter='').values('underwriter').annotate(cnt=Count('id')).order_by('underwriter')
    underwriter_tabs = [
        {'name': row['underwriter'], 'count': row['cnt']}
        for row in uw_rows
    ]
    all_uw_total = view_base.count()
    underwriters = [row['name'] for row in underwriter_tabs]

    plan_groups_qs = view_base
    if underwriter_filter:
        plan_groups_qs = plan_groups_qs.filter(underwriter__iexact=underwriter_filter)
    plan_groups = (
        plan_groups_qs.exclude(plan_type_group='')
        .values_list('plan_type_group', flat=True)
        .distinct()
        .order_by('plan_type_group')
    )

    groups_map = {}
    for plan in catalog_plans:
        code_norm = (plan.template_code or '').strip().upper()
        name_norm = (plan.name or '').strip().lower()
        plan.already_in_target = bool(
            selected_target_scheme
            and (
                (code_norm and code_norm in existing_target_codes)
                or (name_norm and name_norm in existing_target_names)
            )
        )
        uw_label = (plan.underwriter or '').strip() or 'Other / Unassigned'
        grp_label = (plan.plan_type_group or '').strip() or 'General Plans'
        gkey = f"{uw_label}::{grp_label}"
        if gkey not in groups_map:
            groups_map[gkey] = {
                'group_key': gkey,
                'underwriter': uw_label,
                'plan_group': grp_label,
                'plans': [],
                'plan_ids': [],
                'missing_plan_ids': [],
                'count': 0,
                'already_count': 0,
            }
        grp = groups_map[gkey]
        grp['plans'].append(plan)
        grp['plan_ids'].append(plan.pk)
        if plan.already_in_target:
            grp['already_count'] += 1
        else:
            grp['missing_plan_ids'].append(plan.pk)
        grp['count'] += 1

    grouped_catalog = sorted(
        groups_map.values(),
        key=lambda g: (g['underwriter'].lower(), g['plan_group'].lower()),
    )

    all_visible_plan_ids = [plan.pk for plan in catalog_plans]
    all_missing_plan_ids = (
        [plan.pk for plan in catalog_plans if not plan.already_in_target]
        if selected_target_scheme
        else []
    )

    return render(request, 'schemes/plan_catalog.html', {
        'catalog_plans': catalog_plans,
        'grouped_catalog': grouped_catalog,
        'all_visible_plan_ids': all_visible_plan_ids,
        'all_missing_plan_ids': all_missing_plan_ids,
        'total_matching_count': len(catalog_plans),
        'master_count': master_count,
        'all_count': all_count,
        'accessible_schemes': accessible_schemes,
        'accessible_branches': accessible_branches,
        'underwriters': underwriters,
        'underwriter_tabs': underwriter_tabs,
        'all_uw_total': all_uw_total,
        'plan_groups': plan_groups,
        'search': search,
        'underwriter_filter': underwriter_filter,
        'branch_filter': branch_filter,
        'plan_group_filter': plan_group_filter,
        'scheme_filter': scheme_filter,
        'selected_target_scheme': selected_target_scheme,
        'target_scheme_id': str(selected_target_scheme.pk) if selected_target_scheme else '',
        'view_mode': view_mode,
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
def download_bespoke_products_template_view(request):
    """
    Branch Owner & Admin: Download a 3-tab Bespoke Scheme Products template (.xlsx)
    to link scheme-specific Service/Cash products and custom client cover amounts
    to central Clientele / RMA Master Codes.
    """
    user = request.user
    if not _can_pull_catalog_plans(user):
        raise PermissionDenied('Only Branch Owners and Administrators can download Bespoke Products templates.')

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

    wb = build_bespoke_scheme_products_template_workbook(plans_qs, target_scheme=target_scheme)
    data = workbook_to_bytes(wb)
    resp = HttpResponse(
        data,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = 'attachment; filename="bespoke_scheme_products_template.xlsx"'
    return resp


@login_required
@require_POST
def import_bespoke_products_view(request):
    """Branch Owner & Admin: Upload a completed Bespoke Scheme Products (.xlsx) workbook."""
    user = request.user
    if not _can_pull_catalog_plans(user):
        raise PermissionDenied('Only Branch Owners and Administrators can upload Bespoke Products.')

    sheet_file = request.FILES.get('bespoke_sheet_file')
    scheme_id = (request.POST.get('target_scheme') or '').strip()
    update_existing = request.POST.get('update_existing') == 'on'

    if not sheet_file:
        messages.error(request, 'Please select a completed Bespoke Products Excel (.xlsx) file to upload.')
        return redirect('schemes:plan_catalog')

    accessible_schemes = get_user_schemes(user)
    target_scheme = get_object_or_404(accessible_schemes, pk=scheme_id)

    try:
        result = import_bespoke_scheme_products_workbook(
            sheet_file,
            target_scheme=target_scheme,
            update_existing=update_existing,
            user=user,
            request=request,
        )
        messages.success(
            request,
            f'Bespoke Products applied to "{target_scheme.name}": {result["created"]} plan(s) created, '
            f'{result["updated"]} updated, {result["skipped"]} skipped.',
        )
        for err in result['errors'][:8]:
            messages.warning(request, err)
        if len(result['errors']) > 8:
            messages.warning(request, f'... and {len(result["errors"]) - 8} more row error(s).')
    except (ValidationError, ValueError, PermissionDenied) as exc:
        err = '; '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        messages.error(request, f'Bespoke Products import failed: {err}')
    except Exception as exc:
        messages.error(request, f'Bespoke Products import failed: {exc}')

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
def bulk_pull_plans_to_scheme_view(request):
    """Clone multiple checked master/catalog plans into a selected target scheme in one click."""
    user = request.user
    if not _can_pull_catalog_plans(user):
        raise PermissionDenied('Only Branch Owners and Administrators can pull central plans into schemes.')

    scheme_id = (request.POST.get('target_scheme') or '').strip()
    if not scheme_id.isdigit():
        messages.error(request, 'Please select a Target Scheme / Funeral Parlour before pulling plans.')
        return redirect('schemes:plan_catalog')

    accessible_schemes = get_user_schemes(user)
    target_scheme = get_object_or_404(accessible_schemes, pk=int(scheme_id))

    raw_ids = list(request.POST.getlist('plan_ids'))
    csv_ids = (request.POST.get('plan_ids_csv') or '').strip()
    if csv_ids:
        raw_ids.extend(csv_ids.split(','))
    parsed_ids = []
    seen_ids = set()
    for val in raw_ids:
        s = str(val or '').strip()
        if s.isdigit():
            pk_int = int(s)
            if pk_int not in seen_ids:
                seen_ids.add(pk_int)
                parsed_ids.append(pk_int)

    if not parsed_ids:
        messages.warning(request, 'Please select at least one plan to pull into the scheme.')
        return redirect(f"{reverse('schemes:plan_catalog')}?target_scheme={target_scheme.pk}")

    source_plans = list(
        Plan.objects.select_related('scheme', 'scheme__branch', 'master_branch')
        .filter(pk__in=parsed_ids)
        .order_by('underwriter', 'template_code', 'name')
    )
    is_exec = _is_executive_admin(user)
    for src in source_plans:
        if not can_user_access_catalog_plan(user, src):
            raise PermissionDenied('You do not have access to one or more selected plans.')
        if not is_exec and src.catalog_scope != 'global':
            src_branch_id = src.master_branch_id or (src.scheme.branch_id if src.scheme_id else None)
            if target_scheme.branch_id and src_branch_id and src_branch_id != target_scheme.branch_id:
                raise PermissionDenied('One or more selected plans belong to a different branch.')

    skip_existing = request.POST.get('skip_existing', 'on') == 'on'
    pulled_count = 0
    skipped_count = 0
    errors = []

    for src in source_plans:
        if skip_existing:
            dup_name = Plan.objects.filter(scheme=target_scheme, name__iexact=src.name).exists()
            dup_code = bool(
                src.template_code
                and Plan.objects.filter(
                    scheme=target_scheme,
                    template_code__iexact=src.template_code,
                    underwriter__iexact=src.underwriter or '',
                ).exists()
            )
            if dup_name or dup_code:
                skipped_count += 1
                continue
        try:
            pull_plan_from_code(
                plan_code=src.template_code,
                target_scheme=target_scheme,
                master_plan_id=src.pk,
                underwriter=src.underwriter,
                user=user,
                request=request,
            )
            pulled_count += 1
        except (ValidationError, ValueError) as exc:
            err = '; '.join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            if 'already exists' in err.lower() and skip_existing:
                skipped_count += 1
            else:
                errors.append(f'{src.template_code or src.name}: {err}')

    if pulled_count or skipped_count:
        skip_note = f' ({skipped_count} already existed and skipped)' if skipped_count else ''
        messages.success(request, f'Pulled {pulled_count} plan(s) into {target_scheme.name}{skip_note}.')
    elif not errors:
        messages.info(request, 'No new plans were pulled.')

    for err in errors[:6]:
        messages.warning(request, err)
    if len(errors) > 6:
        messages.warning(request, f'... and {len(errors) - 6} more warning(s).')

    next_url = (request.POST.get('next') or '').strip()
    if next_url.startswith('/'):
        return redirect(next_url)
    return redirect(f"{reverse('schemes:plan_catalog')}?target_scheme={target_scheme.pk}")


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
