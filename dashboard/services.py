"""
Shared financial & operational aggregation service for the Executive Admin,
Branch, and Scheme dashboards.

Models the full 4-tier distribution & confidentiality pricing ladder:
  1. Net Risk Rate (Insurer Cost)           — Executive / Finance ONLY
  2. Binder / Branch Buy Rate               — Executive + Branch Owner (+ Executive Spread)
  3. Wholesale Rate (Scheme Cost)           — Executive + Branch + Scheme (+ Branch Markup)
  4. Retail Rate (Public Client Premium)    — Everyone (+ Scheme Markup)
"""
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from dateutil.relativedelta import relativedelta

from django.db.models import Q
from django.utils import timezone

from claims.models import Claim
from members.models import Dependent
from members.models_public_enrollment import PublicApplication
from payments.models import PaidPolicyEntry
from reports.services import get_plan_rate_breakdown
from schemes.models import Plan


def parse_dashboard_month(value):
    if not value:
        return timezone.now().date().replace(day=1)
    for fmt in ('%Y-%m', '%Y-%m-%d'):
        try:
            return datetime.strptime(value.strip(), fmt).date().replace(day=1)
        except ValueError:
            continue
    return timezone.now().date().replace(day=1)


def build_dashboard_month_choices(selected_month=None, months_back=24, months_forward=6):
    """Build descending list of {value: 'YYYY-MM', label: 'Month YYYY'} options for dashboard dropdowns."""
    anchor = timezone.now().date().replace(day=1)
    months = {anchor + relativedelta(months=offset) for offset in range(-months_back, months_forward + 1)}
    if selected_month:
        months.add(selected_month.replace(day=1))
    ordered = sorted(months, reverse=True)
    return [{'value': dt.strftime('%Y-%m'), 'label': dt.strftime('%B %Y')} for dt in ordered]


def _pct(numerator, denominator):
    if not denominator or denominator <= 0:
        return Decimal('0.00')
    return ((Decimal(numerator) / Decimal(denominator)) * Decimal('100')).quantize(Decimal('0.01'))


def _new_financial_bucket(extra=None):
    zero = Decimal('0.00')
    bucket = {
        'active_policies': 0,
        'lapsed_policies': 0,
        'paid_policies': 0,
        # Potential (in-force book)
        'potential_retail': zero,
        'potential_wholesale': zero,
        'potential_binder': zero,
        'potential_uw': zero,           # Net Risk Rate (Insurer Cost)
        'potential_exec_spread': zero,  # Binder - Net Risk
        'potential_branch_markup': zero, # Wholesale - Binder
        'potential_scheme_markup': zero, # Retail - Wholesale
        'potential_lg_portion': zero,   # Wholesale - Net Risk (total upstream spread)
        # Actual (completed allocations for cover_month)
        'actual_allocated': zero,
        'actual_retail': zero,
        'actual_wholesale': zero,
        'actual_binder': zero,
        'actual_uw': zero,
        'actual_exec_spread': zero,
        'actual_branch_markup': zero,
        'actual_scheme_markup': zero,
        'actual_lg_portion': zero,
        'actual_commission': zero,
        # Percentages
        'collection_rate_pct': zero,
        'actual_margin_pct': zero,
        'potential_margin_pct': zero,
        'branch_margin_pct': zero,
        'potential_branch_margin_pct': zero,
        'scheme_margin_pct': zero,
        'potential_scheme_margin_pct': zero,
    }
    if extra:
        bucket.update(extra)
    return bucket


def build_financial_snapshot(
    cover_month,
    branches_qs,
    schemes_qs,
    policies_qs,
    allocations_qs,
    include_unmatched=True,
):
    zero = Decimal('0.00')
    month_start = cover_month.replace(day=1)
    next_month = month_start + relativedelta(months=1)
    trend_start = (month_start - relativedelta(months=5)).replace(day=1)

    branches_list = list(branches_qs.order_by('name'))
    schemes_list = list(schemes_qs.select_related('branch').order_by('branch__name', 'name'))
    scheme_ids = [s.pk for s in schemes_list]

    # Scalar query skips Member/Agent joins and avoids decrypting EncryptedCharField PII columns.
    policy_rows = list(
        policies_qs.values(
            'id',
            'status',
            'scheme_id',
            'scheme__branch_id',
            'plan_id',
            'member_id',
            'inception_date',
            'start_date',
            'created_at',
            'premium_amount',
            'cover_amount',
        )
    )

    plan_ids = {r['plan_id'] for r in policy_rows if r['plan_id']}
    plans_by_id = (
        {
            pl.pk: pl
            for pl in Plan.objects.select_related('master_plan').filter(pk__in=plan_ids)
        }
        if plan_ids
        else {}
    )
    plan_rates_cache = {}
    for pid, pl in plans_by_id.items():
        if (pl.premium or pl.main_premium) and pl.main_cover:
            plan_rates_cache[pid] = get_plan_rate_breakdown(pl)

    # Single query across the 6-month trend window (replaces 7 separate allocation queries).
    allocs_by_month = defaultdict(list)
    window_allocations = (
        allocations_qs.select_related(
            'payment', 'policy', 'scheme', 'branch', 'plan', 'plan__master_plan', 'agent'
        ).filter(
            payment__status='COMPLETED',
            allocation_status='ALLOCATED',
            coverage_month__gte=trend_start,
            coverage_month__lt=next_month,
        )
    )
    for alloc in window_allocations:
        if alloc.coverage_month:
            allocs_by_month[alloc.coverage_month.replace(day=1)].append(alloc)
    month_allocations = allocs_by_month.get(month_start, [])

    status_counts = {
        'total': len(policy_rows),
        'active': 0,
        'waiting': 0,
        'grace': 0,
        'lapsed': 0,
        'cancelled': 0,
        'claimed': 0,
        'draft': 0,
        'new_this_month': 0,
    }

    branch_map = {
        b.pk: _new_financial_bucket({
            'branch_id': b.pk,
            'branch_name': b.name,
            'branch_code': b.code or '',
            'scheme_count': 0,
        })
        for b in branches_list
    }

    scheme_map = {}
    for s in schemes_list:
        if s.branch_id in branch_map:
            branch_map[s.branch_id]['scheme_count'] += 1
        scheme_map[s.pk] = _new_financial_bucket({
            'scheme_id': s.pk,
            'scheme_name': s.name,
            'branch_id': s.branch_id,
            'branch_name': s.branch.name if s.branch_id else '',
            'book_share_pct': zero,
            'underpriced_warning': False,
        })

    underwriter_map = {}

    def _get_uw_bucket(uw_name):
        key = (uw_name or '').strip() or 'Unassigned Underwriter'
        return underwriter_map.setdefault(key, {
            'underwriter': key,
            'active_policies': 0,
            'paid_policies': 0,
            'potential_uw': zero,
            'potential_binder': zero,
            'potential_wholesale': zero,
            'actual_uw': zero,
            'actual_binder': zero,
            'actual_wholesale': zero,
            'actual_branch_markup': zero,
            'actual_lg_portion': zero,
        })

    # 1) Accumulate Potential Book from Policies & their Plans
    new_by_month = Counter()
    member_ids = set()
    for r in policy_rows:
        st = (r['status'] or 'active').lower()
        status_counts[st if st in status_counts else 'active'] += 1
        if r['member_id']:
            member_ids.add(r['member_id'])

        created_at = r['created_at']
        ref_date = r['inception_date'] or r['start_date'] or (created_at.date() if created_at else None)
        if ref_date:
            new_by_month[(ref_date.year, ref_date.month)] += 1
            if month_start <= ref_date < next_month:
                status_counts['new_this_month'] += 1

        is_in_force = st not in ('cancelled', 'claimed', 'lapsed', 'draft')
        pid = r['plan_id']
        if pid in plan_rates_cache:
            rates = plan_rates_cache[pid]
        else:
            rates = get_plan_rate_breakdown(
                plans_by_id.get(pid),
                SimpleNamespace(premium_amount=r['premium_amount'], cover_amount=r['cover_amount']),
            )

        s_bucket = scheme_map.get(r['scheme_id'])
        b_id = r['scheme__branch_id']
        b_bucket = branch_map.get(b_id)

        if st == 'lapsed':
            if s_bucket:
                s_bucket['lapsed_policies'] += 1
            if b_bucket:
                b_bucket['lapsed_policies'] += 1

        if is_in_force:
            uw_bucket = _get_uw_bucket(rates['underwriter'])
            uw_bucket['active_policies'] += 1
            uw_bucket['potential_uw'] += rates['net_risk_rate']
            uw_bucket['potential_binder'] += rates['binder_rate']
            uw_bucket['potential_wholesale'] += rates['wholesale_amount']

            for bucket in (s_bucket, b_bucket):
                if not bucket:
                    continue
                bucket['active_policies'] += 1
                bucket['potential_retail'] += rates['retail_premium']
                bucket['potential_wholesale'] += rates['wholesale_amount']
                bucket['potential_binder'] += rates['binder_rate']
                bucket['potential_uw'] += rates['net_risk_rate']
                bucket['potential_exec_spread'] += rates['executive_spread']
                bucket['potential_branch_markup'] += rates['branch_markup']
                bucket['potential_scheme_markup'] += rates['scheme_markup']
                bucket['potential_lg_portion'] += rates['legacy_guard_portion']

    # 2) Accumulate Actual Paid Allocations for cover_month
    for alloc in month_allocations:
        uw_name = alloc.underwriter_name or (alloc.plan.underwriter if alloc.plan_id else '')
        alloc_amt = Decimal(alloc.allocated_amount or 0)
        alloc_retail = Decimal(alloc.retail_premium or alloc_amt or 0)
        alloc_wholesale = alloc.wholesale_amount
        alloc_binder = alloc.effective_binder_rate
        alloc_uw = Decimal(alloc.underwriter_premium or 0)
        alloc_exec = alloc.executive_spread
        alloc_branch_m = alloc.branch_markup
        alloc_scheme_m = alloc_retail - alloc_wholesale
        alloc_lg = alloc.legacy_guard_portion
        alloc_comm = Decimal(alloc.agent_commission or 0)

        uw_bucket = _get_uw_bucket(uw_name)
        uw_bucket['paid_policies'] += 1
        uw_bucket['actual_uw'] += alloc_uw
        uw_bucket['actual_binder'] += alloc_binder
        uw_bucket['actual_wholesale'] += alloc_wholesale
        uw_bucket['actual_branch_markup'] += alloc_branch_m
        uw_bucket['actual_lg_portion'] += alloc_lg

        s_bucket = scheme_map.get(alloc.scheme_id)
        b_id = alloc.branch_id or (alloc.scheme.branch_id if alloc.scheme_id else None)
        b_bucket = branch_map.get(b_id)

        for bucket in (s_bucket, b_bucket):
            if not bucket:
                continue
            bucket['paid_policies'] += 1
            bucket['actual_allocated'] += alloc_amt
            bucket['actual_retail'] += alloc_retail
            bucket['actual_wholesale'] += alloc_wholesale
            bucket['actual_binder'] += alloc_binder
            bucket['actual_uw'] += alloc_uw
            bucket['actual_exec_spread'] += alloc_exec
            bucket['actual_branch_markup'] += alloc_branch_m
            bucket['actual_scheme_markup'] += alloc_scheme_m
            bucket['actual_lg_portion'] += alloc_lg
            bucket['actual_commission'] += alloc_comm

    # Finalize percentages
    branch_rows = sorted(branch_map.values(), key=lambda r: (-r['potential_wholesale'], r['branch_name']))
    scheme_rows = sorted(scheme_map.values(), key=lambda r: (-r['potential_wholesale'], r['scheme_name']))
    total_potential_wholesale = sum((r['potential_wholesale'] for r in scheme_rows), zero)

    for r in branch_rows + scheme_rows:
        r['collection_rate_pct'] = _pct(r['paid_policies'], r['active_policies'])
        r['actual_margin_pct'] = _pct(r['actual_lg_portion'], r['actual_wholesale'])
        r['potential_margin_pct'] = _pct(r['potential_lg_portion'], r['potential_wholesale'])
        r['branch_margin_pct'] = _pct(r['actual_branch_markup'], r['actual_wholesale'])
        r['potential_branch_margin_pct'] = _pct(r['potential_branch_markup'], r['potential_wholesale'])
        r['scheme_margin_pct'] = _pct(r['actual_scheme_markup'], r['actual_retail'])
        r['potential_scheme_margin_pct'] = _pct(r['potential_scheme_markup'], r['potential_retail'])

    for r in scheme_rows:
        r['book_share_pct'] = _pct(r['potential_wholesale'], total_potential_wholesale)
        r['underpriced_warning'] = (
            (r['active_policies'] > 0 and r['potential_lg_portion'] < zero)
            or (r['paid_policies'] > 0 and r['actual_lg_portion'] < zero)
        )

    underwriter_rows = sorted(underwriter_map.values(), key=lambda r: (-r['potential_uw'], r['underwriter']))

    # Totals KPI block
    total_active = sum(r['active_policies'] for r in scheme_rows)
    total_paid_policies = sum(r['paid_policies'] for r in scheme_rows)
    total_potential_retail = sum((r['potential_retail'] for r in scheme_rows), zero)
    total_potential_binder = sum((r['potential_binder'] for r in scheme_rows), zero)
    total_potential_uw = sum((r['potential_uw'] for r in scheme_rows), zero)
    total_potential_exec = sum((r['potential_exec_spread'] for r in scheme_rows), zero)
    total_potential_branch_m = sum((r['potential_branch_markup'] for r in scheme_rows), zero)
    total_potential_scheme_m = sum((r['potential_scheme_markup'] for r in scheme_rows), zero)
    total_potential_lg = sum((r['potential_lg_portion'] for r in scheme_rows), zero)

    total_actual_allocated = sum((r['actual_allocated'] for r in scheme_rows), zero)
    total_actual_retail = sum((r['actual_retail'] for r in scheme_rows), zero)
    total_actual_wholesale = sum((r['actual_wholesale'] for r in scheme_rows), zero)
    total_actual_binder = sum((r['actual_binder'] for r in scheme_rows), zero)
    total_actual_uw = sum((r['actual_uw'] for r in scheme_rows), zero)
    total_actual_exec = sum((r['actual_exec_spread'] for r in scheme_rows), zero)
    total_actual_branch_m = sum((r['actual_branch_markup'] for r in scheme_rows), zero)
    total_actual_scheme_m = sum((r['actual_scheme_markup'] for r in scheme_rows), zero)
    total_actual_lg = sum((r['actual_lg_portion'] for r in scheme_rows), zero)
    total_actual_commission = sum((r['actual_commission'] for r in scheme_rows), zero)

    # Operational action queues (scoped)
    pending_applications = PublicApplication.objects.filter(
        status='submitted',
        scheme_id__in=scheme_ids,
    ).count() if scheme_ids else 0

    open_claims = Claim.objects.filter(
        status__in=['pending', 'under_review'],
    ).filter(
        Q(policy__scheme_id__in=scheme_ids) | Q(policy__isnull=True, member_id__in=policies_qs.values('member_id'))
    ).distinct().count() if (scheme_ids or member_ids) else 0
    dependents_count = Dependent.objects.filter(policy__in=policies_qs.values('pk')).count() if policy_rows else 0

    unmatched_count = 0
    if include_unmatched:
        branch_ids = [b.pk for b in branches_list]
        unmatched_qs = PaidPolicyEntry.objects.filter(
            batch__coverage_month=month_start,
            match_status='UNMATCHED',
        )
        if scheme_ids or branch_ids:
            unmatched_qs = unmatched_qs.filter(
                Q(batch__scheme_id__in=scheme_ids)
                | Q(batch__scheme__isnull=True, batch__branch_id__in=branch_ids)
                | Q(batch__scheme__isnull=True, batch__branch__isnull=True)
            )
        unmatched_count = unmatched_qs.count()

    # 6-month trend
    trend_labels = []
    trend_actual_paid = []
    trend_actual_wholesale = []
    trend_actual_binder = []
    trend_actual_uw = []
    trend_actual_lg = []
    trend_actual_branch_markup = []
    trend_actual_scheme_markup = []
    trend_new_policies = []
    for offset in range(5, -1, -1):
        m_start = (month_start - relativedelta(months=offset)).replace(day=1)
        m_allocs = allocs_by_month.get(m_start, [])
        m_paid = zero
        m_wh = zero
        m_binder = zero
        m_uw = zero
        m_lg = zero
        m_bm = zero
        m_sm = zero
        for a in m_allocs:
            m_paid += Decimal(a.allocated_amount or 0)
            m_wh += a.wholesale_amount
            m_binder += a.effective_binder_rate
            m_uw += Decimal(a.underwriter_premium or 0)
            m_lg += a.legacy_guard_portion
            m_bm += a.branch_markup
            m_sm += a.scheme_markup

        m_new = new_by_month[(m_start.year, m_start.month)]
        trend_labels.append(m_start.strftime('%b %Y'))
        trend_actual_paid.append(float(m_paid))
        trend_actual_wholesale.append(float(m_wh))
        trend_actual_binder.append(float(m_binder))
        trend_actual_uw.append(float(m_uw))
        trend_actual_lg.append(float(m_lg))
        trend_actual_branch_markup.append(float(m_bm))
        trend_actual_scheme_markup.append(float(m_sm))
        trend_new_policies.append(m_new)

    kpis = {
        'cover_month': month_start,
        'branch_count': len(branches_list),
        'scheme_count': len(schemes_list),
        'total_policies': status_counts['total'],
        'active_policies': total_active,
        'lapsed_policies': status_counts['lapsed'],
        'waiting_policies': status_counts['waiting'],
        'grace_policies': status_counts['grace'],
        'draft_policies': status_counts['draft'],
        'new_signups_month': status_counts['new_this_month'],
        'total_members': len(member_ids),
        'total_dependents': dependents_count,
        'total_lives': len(member_ids) + dependents_count,
        'paid_policies': total_paid_policies,
        'collection_rate_pct': _pct(total_paid_policies, total_active),
        # 4-tier financial waterfall
        'potential_uw': total_potential_uw,                  # Tier 1: Net Risk (Insurer Cost)
        'potential_binder': total_potential_binder,          # Tier 2: Binder / Branch Buy Rate
        'potential_wholesale': total_potential_wholesale,    # Tier 3: Wholesale (Scheme Cost)
        'potential_retail': total_potential_retail,          # Tier 4: Retail (Client Premium)
        'potential_exec_spread': total_potential_exec,
        'potential_branch_markup': total_potential_branch_m,
        'potential_branch_margin_pct': _pct(total_potential_branch_m, total_potential_wholesale),
        'potential_scheme_markup': total_potential_scheme_m,
        'potential_scheme_margin_pct': _pct(total_potential_scheme_m, total_potential_retail),
        'potential_lg_portion': total_potential_lg,
        'potential_margin_pct': _pct(total_potential_lg, total_potential_wholesale),
        'actual_allocated': total_actual_allocated,
        'actual_retail': total_actual_retail,
        'actual_wholesale': total_actual_wholesale,
        'actual_binder': total_actual_binder,
        'actual_uw': total_actual_uw,
        'actual_exec_spread': total_actual_exec,
        'actual_branch_markup': total_actual_branch_m,
        'actual_branch_margin_pct': _pct(total_actual_branch_m, total_actual_wholesale),
        'actual_scheme_markup': total_actual_scheme_m,
        'actual_scheme_margin_pct': _pct(total_actual_scheme_m, total_actual_retail),
        'actual_lg_portion': total_actual_lg,
        'actual_margin_pct': _pct(total_actual_lg, total_actual_wholesale),
        'actual_commission': total_actual_commission,
        'uncollected_potential_wholesale': max(zero, total_potential_wholesale - total_actual_wholesale),
        'uncollected_potential_retail': max(zero, total_potential_retail - total_actual_allocated),
        # Queues
        'pending_applications': pending_applications,
        'open_claims': open_claims,
        'unmatched_policies': unmatched_count,
        'underpriced_schemes': sum(1 for r in scheme_rows if r['underpriced_warning']),
    }

    trend = {
        'labels': trend_labels,
        'actual_paid': trend_actual_paid,
        'actual_wholesale': trend_actual_wholesale,
        'actual_binder': trend_actual_binder,
        'actual_uw': trend_actual_uw,
        'actual_lg': trend_actual_lg,
        'actual_branch_markup': trend_actual_branch_markup,
        'actual_scheme_markup': trend_actual_scheme_markup,
        'new_policies': trend_new_policies,
    }

    return {
        'kpis': kpis,
        'branch_rows': branch_rows,
        'scheme_rows': scheme_rows,
        'underwriter_rows': underwriter_rows,
        'trend': trend,
    }
