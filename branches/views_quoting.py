"""Views for the Branch Book Quoting tab (auto-purging expired quotes after 90 days)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import io
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from branches.models import BranchBookQuote
from branches.services_quoting import (
    build_quote_export_workbook,
    build_quote_template_workbook,
    get_branch_underwriters,
    parse_quote_input,
    purge_expired_quotes,
    run_book_quote,
)
from config.permissions import can_use_branch_quoting, get_user_accessible_branches


def _require_quoting_access(user):
    if not can_use_branch_quoting(user):
        raise PermissionDenied('Only Branch Owners and Administrators can access Book Quoting.')


def _get_scoped_quote(user, quote_id: int) -> BranchBookQuote:
    _require_quoting_access(user)
    branches = get_user_accessible_branches(user)
    return get_object_or_404(
        BranchBookQuote.objects.select_related('branch', 'created_by'),
        pk=quote_id,
        branch__in=branches,
    )


def _workbook_http_response(wb, filename: str) -> HttpResponse:
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    resp = HttpResponse(
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp


@login_required
def quote_list(request):
    _require_quoting_access(request.user)
    branches = list(get_user_accessible_branches(request.user).order_by('name'))

    purged_total = 0
    for b in branches:
        cnt, _ = purge_expired_quotes(branch=b)
        purged_total += cnt
    if purged_total:
        messages.info(
            request,
            f'Automatically deleted {purged_total} expired quote(s) older than 3 months (90 days).',
        )

    status_filter = (request.GET.get('status') or '').strip()
    search = (request.GET.get('search') or '').strip()

    qs = BranchBookQuote.objects.select_related('branch', 'created_by').filter(branch__in=branches)
    if status_filter in ('quoted', 'taken_up'):
        qs = qs.filter(status=status_filter)
    if search:
        qs = qs.filter(
            Q(prospect_name__icontains=search)
            | Q(reference_code__icontains=search)
            | Q(branch__name__icontains=search)
        )

    all_quotes = BranchBookQuote.objects.filter(branch__in=branches)
    kpis = {
        'active_count': all_quotes.filter(status='quoted').count(),
        'taken_up_count': all_quotes.filter(status='taken_up').count(),
        'total_policies_quoted': all_quotes.aggregate(s=Sum('quoted_policies'))['s'] or 0,
        'total_monthly_pipeline': all_quotes.filter(status='quoted').aggregate(s=Sum('total_monthly_wholesale'))['s'] or Decimal('0.00'),
    }

    return render(
        request,
        'branches/quoting/quote_list.html',
        {
            'quotes': qs.order_by('-created_at'),
            'kpis': kpis,
            'status_filter': status_filter,
            'search': search,
            'branches': branches,
        },
    )


@login_required
def quote_template_download(request):
    _require_quoting_access(request.user)
    wb = build_quote_template_workbook()
    return _workbook_http_response(wb, 'LegacyCore_Book_Quote_Template.xlsx')


@login_required
def quote_create(request):
    _require_quoting_access(request.user)
    branches = list(get_user_accessible_branches(request.user).order_by('name'))
    if not branches:
        messages.error(request, 'No branch is assigned to your account.')
        return redirect('branches:quote_list')

    branch_underwriters_map = {
        str(b.pk): get_branch_underwriters(b)
        for b in branches
    }

    form_state = {
        'branch_id': str(branches[0].pk),
        'prospect_name': '',
        'underwriter_mode': 'auto_cheapest',
        'selected_underwriter': '',
        'waiting_period_preference': 'any',
        'markup_pct': '0',
        'notes': '',
        'raw_text': '',
    }

    if request.method == 'POST':
        form_state.update({
            'branch_id': (request.POST.get('branch_id') or str(branches[0].pk)).strip(),
            'prospect_name': (request.POST.get('prospect_name') or '').strip(),
            'underwriter_mode': (request.POST.get('underwriter_mode') or 'auto_cheapest').strip(),
            'selected_underwriter': (request.POST.get('selected_underwriter') or '').strip(),
            'waiting_period_preference': (request.POST.get('waiting_period_preference') or 'any').strip(),
            'markup_pct': (request.POST.get('markup_pct') or '0').strip(),
            'notes': (request.POST.get('notes') or '').strip(),
            'raw_text': request.POST.get('raw_text') or '',
        })
        uploaded_file = request.FILES.get('upload_file')

        branch = next((b for b in branches if str(b.pk) == form_state['branch_id']), None)
        if branch is None:
            messages.error(request, 'Please select an accessible branch.')
        elif not form_state['prospect_name']:
            messages.error(request, 'Please enter a prospect / scheme name for this quote.')
        else:
            try:
                markup_pct = Decimal(form_state['markup_pct'] or '0')
                if markup_pct < Decimal('0') or markup_pct > Decimal('500'):
                    raise ValidationError('Extra wholesale markup % must be between 0 and 500.')
            except (InvalidOperation, ValueError):
                messages.error(request, 'Invalid wholesale markup percentage.')
                markup_pct = None

            if markup_pct is not None:
                if form_state['underwriter_mode'] not in ('auto_cheapest', 'specific'):
                    form_state['underwriter_mode'] = 'auto_cheapest'
                if form_state['waiting_period_preference'] not in ('any', '3', '6'):
                    form_state['waiting_period_preference'] = 'any'
                if form_state['underwriter_mode'] == 'specific' and not form_state['selected_underwriter']:
                    messages.error(request, 'Please select an underwriter or choose Cheapest Option (Auto-Compare).')
                else:
                    try:
                        parsed = parse_quote_input(
                            raw_text=form_state['raw_text'],
                            uploaded_file=uploaded_file,
                        )
                        quote = BranchBookQuote.objects.create(
                            branch=branch,
                            created_by=request.user,
                            prospect_name=form_state['prospect_name'],
                            notes=form_state['notes'],
                            underwriter_mode=form_state['underwriter_mode'],
                            selected_underwriter=(
                                form_state['selected_underwriter']
                                if form_state['underwriter_mode'] == 'specific'
                                else ''
                            ),
                            waiting_period_preference=form_state['waiting_period_preference'],
                            markup_pct=markup_pct,
                        )
                        run_book_quote(quote, parsed_policies=parsed)
                        messages.success(
                            request,
                            f'Quote {quote.reference_code} generated: '
                            f'{quote.quoted_policies}/{quote.total_policies} policies quoted '
                            f'(R{quote.total_monthly_wholesale:,.2f}/mo).',
                        )
                        return redirect('branches:quote_detail', quote_id=quote.pk)
                    except ValidationError as exc:
                        err = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
                        messages.error(request, err)

    return render(
        request,
        'branches/quoting/quote_create.html',
        {
            'branches': branches,
            'branch_underwriters_json': json.dumps(branch_underwriters_map),
            'form_state': form_state,
        },
    )


@login_required
def quote_detail(request, quote_id: int):
    quote = _get_scoped_quote(request.user, quote_id)
    if quote.is_expired:
        ref = quote.reference_code
        purge_expired_quotes(branch=quote.branch)
        messages.info(request, f'Quote {ref} exceeded its 3-month retention window and was deleted.')
        return redirect('branches:quote_list')

    search = (request.GET.get('search') or '').strip()
    status_filter = (request.GET.get('status') or '').strip()

    rows_qs = quote.rows.all().order_by('row_order', 'id')
    if status_filter in ('quoted', 'warning', 'unquoted'):
        rows_qs = rows_qs.filter(status=status_filter)
    if search:
        rows_qs = rows_qs.filter(
            Q(policy_ref__icontains=search)
            | Q(main_member_name__icontains=search)
            | Q(matched_plan_code__icontains=search)
            | Q(matched_plan_name__icontains=search)
        )

    # Plan breakdown across all quoted rows
    plan_summary_map: dict[tuple, dict] = {}
    for r in quote.rows.exclude(status='unquoted'):
        key = (r.matched_underwriter, r.matched_waiting_period, r.matched_plan_code, r.matched_plan_name)
        b = plan_summary_map.setdefault(
            key,
            {
                'underwriter': r.matched_underwriter,
                'waiting_period': r.matched_waiting_period,
                'plan_code': r.matched_plan_code,
                'plan_name': r.matched_plan_name,
                'count': 0,
                'total_wholesale': Decimal('0.00'),
                'total_binder': Decimal('0.00'),
                'total_margin': Decimal('0.00'),
            },
        )
        b['count'] += 1
        b['total_wholesale'] += r.total_wholesale_rate
        b['total_binder'] += r.total_binder_rate
        b['total_margin'] += r.branch_margin

    plan_summary = sorted(plan_summary_map.values(), key=lambda x: (-x['count'], x['plan_code']))
    underwriters = get_branch_underwriters(quote.branch)

    paginator = Paginator(rows_qs, 50)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(
        request,
        'branches/quoting/quote_detail.html',
        {
            'quote': quote,
            'page_obj': page_obj,
            'plan_summary': plan_summary,
            'underwriters': underwriters,
            'search': search,
            'status_filter': status_filter,
        },
    )


@login_required
@require_http_methods(['POST'])
def quote_recalculate(request, quote_id: int):
    quote = _get_scoped_quote(request.user, quote_id)
    uw_mode = (request.POST.get('underwriter_mode') or quote.underwriter_mode).strip()
    selected_uw = (request.POST.get('selected_underwriter') or '').strip()
    wp_pref = (request.POST.get('waiting_period_preference') or quote.waiting_period_preference).strip()
    markup_raw = (request.POST.get('markup_pct') or str(quote.markup_pct)).strip()

    if uw_mode not in ('auto_cheapest', 'specific'):
        uw_mode = 'auto_cheapest'
    if wp_pref not in ('any', '3', '6'):
        wp_pref = 'any'
    if uw_mode == 'auto_cheapest':
        selected_uw = ''
    try:
        markup_pct = Decimal(markup_raw or '0')
        if markup_pct < Decimal('0') or markup_pct > Decimal('500'):
            raise InvalidOperation()
    except (InvalidOperation, ValueError):
        messages.error(request, 'Invalid wholesale markup percentage.')
        return redirect('branches:quote_detail', quote_id=quote.pk)

    quote.underwriter_mode = uw_mode
    quote.selected_underwriter = selected_uw
    quote.waiting_period_preference = wp_pref
    quote.markup_pct = markup_pct
    quote.save(update_fields=['underwriter_mode', 'selected_underwriter', 'waiting_period_preference', 'markup_pct', 'updated_at'])

    run_book_quote(quote, parsed_policies=None)
    messages.success(
        request,
        f'Quote recalculated: {quote.quoted_policies}/{quote.total_policies} policies quoted '
        f'(R{quote.total_monthly_wholesale:,.2f}/mo).',
    )
    return redirect('branches:quote_detail', quote_id=quote.pk)


@login_required
@require_http_methods(['POST'])
def quote_update_status(request, quote_id: int):
    quote = _get_scoped_quote(request.user, quote_id)
    new_status = (request.POST.get('status') or '').strip()
    if new_status == 'taken_up':
        quote.status = 'taken_up'
        quote.taken_up_at = timezone.now()
        quote.save(update_fields=['status', 'taken_up_at', 'updated_at'])
        messages.success(
            request,
            f'Quote {quote.reference_code} marked as Taken Up and excluded from 3-month auto-deletion.',
        )
    elif new_status == 'quoted':
        quote.status = 'quoted'
        quote.taken_up_at = None
        quote.save(update_fields=['status', 'taken_up_at', 'updated_at'])
        messages.info(request, f'Quote {quote.reference_code} reverted to Quoted (subject to 3-month retention).')
    return redirect('branches:quote_detail', quote_id=quote.pk)


@login_required
@require_http_methods(['POST'])
def quote_delete(request, quote_id: int):
    quote = _get_scoped_quote(request.user, quote_id)
    ref = quote.reference_code
    quote.delete()
    messages.warning(request, f'Quote {ref} and all associated row data were permanently deleted.')
    return redirect('branches:quote_list')


@login_required
def quote_export_excel(request, quote_id: int):
    quote = _get_scoped_quote(request.user, quote_id)
    mode = (request.GET.get('mode') or 'proposal').strip().lower()
    include_costs = mode == 'internal'
    wb = build_quote_export_workbook(quote, include_branch_costs=include_costs)
    suffix = 'internal' if include_costs else 'proposal'
    filename = f'{quote.reference_code}_{suffix}.xlsx'
    return _workbook_http_response(wb, filename)
