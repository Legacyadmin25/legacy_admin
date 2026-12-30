"""
Step 1 of Monthly Paid-Policy Reconciliation:
Paste or upload paid policy numbers for a coverage month, auto-match against active
policies (including -1/-2 and /1//2 sub-policy expansion), review Unmatched entries,
and allocate matched payments into Payment + PaymentAllocation ledger records.
"""
import csv
import io
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from openpyxl import load_workbook

from config.permissions import (
    can_view_reconciliation_report,
    filter_by_user_scope,
    get_user_branches,
)
from members.models import Policy
from payments.models import (
    PaidPolicyBatch,
    PaidPolicyEntry,
    Payment,
    PaymentAllocation,
    normalize_coverage_month,
)
from payments.utils.policy_utils import (
    get_billing_start_date,
    get_policy_monthly_premium,
    update_policy_status,
)
from reports.services import find_related_sub_policies
from schemes.models import Scheme


def _parse_month(value):
    if not value:
        return timezone.now().date().replace(day=1)
    for fmt in ('%Y-%m', '%Y-%m-%d'):
        try:
            return datetime.strptime(value.strip(), fmt).date().replace(day=1)
        except ValueError:
            continue
    return timezone.now().date().replace(day=1)


def _parse_decimal(value):
    raw = str(value or '').replace('R', '').replace(',', '').strip()
    if not raw:
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _extract_entries_from_paste(raw_text):
    """Parse pasted lines of 'POLICY_NO' or 'POLICY_NO,AMOUNT' or tab-separated values."""
    items = []
    for line in (raw_text or '').splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        # Skip obvious header lines
        lower = cleaned.lower()
        if lower.startswith('policy') or lower.startswith('month'):
            continue
        parts = [p.strip() for p in (cleaned.split('\t') if '\t' in cleaned else cleaned.split(','))]
        if len(parts) >= 2:
            # Handle either (Month, PolicyNumber) or (PolicyNumber, Amount)
            if _parse_decimal(parts[1]) is not None and not any(ch.isalpha() for ch in parts[1]):
                items.append((parts[0], _parse_decimal(parts[1])))
            else:
                # Could be Month | Policy Number (from LGGS Paid Policies Input sheet)
                amt = _parse_decimal(parts[2]) if len(parts) >= 3 else None
                items.append((parts[1], amt))
        else:
            items.append((parts[0], None))
    return items


def _extract_entries_from_file(uploaded_file):
    """Parse CSV or XLSX file for Policy Number (and optional Amount) columns."""
    filename = (uploaded_file.name or '').lower()
    rows = []
    if filename.endswith('.xlsx'):
        wb = load_workbook(uploaded_file, data_only=True, read_only=True)
        ws = wb.active
        all_rows = list(ws.iter_rows(values_only=True))
        if not all_rows:
            return []
        headers = [str(c or '').strip().lower() for c in all_rows[0]]
        data_rows = all_rows[1:]
    else:
        content = uploaded_file.read().decode('utf-8-sig', errors='replace')
        reader = list(csv.reader(io.StringIO(content)))
        if not reader:
            return []
        headers = [str(c or '').strip().lower() for c in reader[0]]
        data_rows = reader[1:]

    pol_idx = 0
    amt_idx = None
    for idx, h in enumerate(headers):
        if any(k in h for k in ('policy', 'membership', 'reference')):
            pol_idx = idx
            break
    for idx, h in enumerate(headers):
        if any(k in h for k in ('amount', 'premium', 'paid')):
            amt_idx = idx
            break

    for r in data_rows:
        if not r or pol_idx >= len(r):
            continue
        pol_val = str(r[pol_idx] or '').strip()
        if not pol_val:
            continue
        amt_val = _parse_decimal(r[amt_idx]) if (amt_idx is not None and amt_idx < len(r)) else None
        rows.append((pol_val, amt_val))
    return rows


def _match_policy(raw_number, scoped_policies_qs):
    """Match a submitted policy number against Policy records and return (policy, covered_count)."""
    cleaned = (raw_number or '').strip()
    if not cleaned:
        return None, 0
    base_no = Policy.extract_base_policy_number(cleaned)

    policy = scoped_policies_qs.filter(
        Q(policy_number__iexact=cleaned)
        | Q(membership_number__iexact=cleaned)
        | Q(unique_policy_number__iexact=cleaned)
        | Q(underwriter_policy_number__iexact=cleaned)
        | Q(uw_membership_number__iexact=cleaned)
        | Q(easypay_number__iexact=cleaned)
    ).first()
    if not policy and base_no:
        policy = scoped_policies_qs.filter(
            Q(base_policy_number__iexact=base_no)
            | Q(policy_number__iexact=base_no)
            | Q(membership_number__iexact=base_no)
        ).order_by('id').first()

    if not policy:
        return None, 0

    related = find_related_sub_policies(policy, candidate_queryset=scoped_policies_qs)
    return policy, len(related)


@login_required
def paid_policies_input(request, batch_id=None):
    if not can_view_reconciliation_report(request.user):
        raise PermissionDenied('You do not have permission to manage paid-policy batches.')

    branches = get_user_branches(request.user).order_by('name')
    schemes = filter_by_user_scope(Scheme.objects.select_related('branch').order_by('name'), request.user, Scheme)
    scoped_policies = filter_by_user_scope(
        Policy.objects.select_related('member', 'scheme', 'scheme__branch', 'plan', 'underwritten_by'),
        request.user,
        Policy,
    )

    if request.method == 'POST':
        coverage_month = _parse_month(request.POST.get('coverage_month'))
        branch_id = request.POST.get('branch') or None
        scheme_id = request.POST.get('scheme') or None
        payment_method = request.POST.get('payment_method') or 'BANK_TRANSFER'
        payment_date_str = (request.POST.get('payment_date') or '').strip()
        try:
            payment_date = datetime.strptime(payment_date_str, '%Y-%m-%d').date() if payment_date_str else timezone.now().date()
        except ValueError:
            payment_date = timezone.now().date()

        raw_entries = []
        source_name = 'Manual Paste'
        uploaded = request.FILES.get('paid_file')
        if uploaded:
            source_name = uploaded.name
            raw_entries = _extract_entries_from_file(uploaded)
        else:
            raw_entries = _extract_entries_from_paste(request.POST.get('policy_numbers', ''))

        if not raw_entries:
            messages.error(request, 'Please paste at least one policy number or upload a CSV/Excel file.')
            return redirect('payments:paid_policies_input')

        if branch_id:
            scoped_policies = scoped_policies.filter(scheme__branch_id=branch_id)
        if scheme_id:
            scoped_policies = scoped_policies.filter(scheme_id=scheme_id)

        with transaction.atomic():
            batch = PaidPolicyBatch.objects.create(
                coverage_month=coverage_month,
                branch_id=branch_id,
                scheme_id=scheme_id,
                payment_method=payment_method,
                payment_date=payment_date,
                source_name=source_name,
                created_by=request.user,
            )
            seen_policy_ids = set()
            for raw_no, amt in raw_entries:
                base_no = Policy.extract_base_policy_number(raw_no)
                policy, covered_count = _match_policy(raw_no, scoped_policies)
                if policy and policy.pk in seen_policy_ids:
                    match_status = 'DUPLICATE'
                    notes = 'Duplicate policy in this batch'
                elif policy:
                    seen_policy_ids.add(policy.pk)
                    match_status = 'MATCHED'
                    notes = f'{covered_count} policy record(s) covered'
                else:
                    match_status = 'UNMATCHED'
                    notes = 'Policy number not found in selected scope'

                PaidPolicyEntry.objects.create(
                    batch=batch,
                    raw_policy_number=raw_no,
                    normalized_base_number=base_no,
                    matched_policy=policy,
                    match_status=match_status,
                    policies_covered_count=covered_count,
                    amount_override=amt,
                    notes=notes,
                )

        messages.success(request, f'Batch #{batch.pk} staged with {len(raw_entries)} policy line(s). Review matched/unmatched rows below.')
        return redirect('payments:paid_policies_batch', batch_id=batch.pk)

    active_batch = None
    entries = []
    batch_stats = None
    if batch_id:
        active_batch = get_object_or_404(PaidPolicyBatch, pk=batch_id)
        entries = list(active_batch.entries.select_related('matched_policy__member', 'matched_policy__scheme', 'matched_policy__plan'))
        batch_stats = {
            'total': len(entries),
            'matched': sum(1 for e in entries if e.match_status == 'MATCHED'),
            'unmatched': sum(1 for e in entries if e.match_status == 'UNMATCHED'),
            'duplicate': sum(1 for e in entries if e.match_status == 'DUPLICATE'),
            'policies_covered': sum(e.policies_covered_count for e in entries if e.match_status == 'MATCHED'),
        }

    recent_batches = PaidPolicyBatch.objects.select_related('branch', 'scheme', 'created_by')[:10]

    return render(request, 'payments/paid_policies_input.html', {
        'branches': branches,
        'schemes': schemes,
        'payment_methods': Payment.PAYMENT_METHODS,
        'active_batch': active_batch,
        'entries': entries,
        'batch_stats': batch_stats,
        'recent_batches': recent_batches,
        'default_month': max(
            timezone.now().date().replace(day=1),
            get_billing_start_date().replace(day=1),
        ),
        'default_date': timezone.now().date(),
    })


def allocate_batch_entry_with_sub_policies(
    batch: PaidPolicyBatch,
    entry: PaidPolicyEntry,
    *,
    user=None,
) -> tuple[int, int, int, list[dict]]:
    """
    Allocate a matched PaidPolicyEntry AND any active linked split sub-policies
    (-1/-2, /1//2, or parent_policy) for `batch.coverage_month`.
    Prevents double-allocation per (policy, coverage_month).

    Returns (primary_created, sub_created, skipped, created_details).
    """
    cover_month = normalize_coverage_month(batch.coverage_month)
    primary = entry.matched_policy
    if not primary:
        return 0, 0, 0, []

    related_subs = [
        s
        for s in find_related_sub_policies(primary)
        if s.pk != primary.pk and s.status not in ('cancelled', 'claimed', 'lapsed', 'draft')
    ]
    targets = [(primary, True)] + [(s, False) for s in related_subs]

    primary_created = 0
    sub_created = 0
    skipped = 0
    created_details: list[dict] = []
    primary_payment = entry.allocated_payment

    for pol, is_primary in targets:
        already_allocated = PaymentAllocation.objects.filter(
            policy=pol,
            coverage_month=cover_month,
            allocation_status='ALLOCATED',
        ).exists()
        if already_allocated:
            skipped += 1
            continue

        if is_primary:
            amount = entry.amount_override if entry.amount_override is not None else get_policy_monthly_premium(pol)
            ref_no = f'BATCH-{batch.pk}-{entry.raw_policy_number}'
            note_txt = f'Allocated via Paid Policies Batch #{batch.pk} ({cover_month:%Y-%m})'
        else:
            amount = get_policy_monthly_premium(pol)
            ref_no = f'BATCH-{batch.pk}-{pol.effective_policy_number}'
            note_txt = (
                f'Allocated via Paid Policies Batch #{batch.pk} ({cover_month:%Y-%m}) '
                f'— linked sub-policy of {primary.effective_policy_number}'
            )

        payment = Payment.objects.create(
            member=pol.member,
            policy=pol,
            amount=amount,
            date=batch.payment_date,
            payment_method=batch.payment_method,
            status='COMPLETED',
            reference_number=ref_no,
            notes=note_txt,
            created_by=user,
        )
        payment.create_default_allocation(coverage_month=cover_month, created_by=user)
        update_policy_status(pol)

        if is_primary:
            primary_payment = payment
            primary_created += 1
        else:
            sub_created += 1

        created_details.append({
            'parent_policy_no': primary.effective_policy_number,
            'policy_no': pol.effective_policy_number,
            'is_primary': is_primary,
            'member_name': pol.member.full_name if pol.member_id else '',
            'plan_name': pol.plan.name if pol.plan_id else '',
            'amount': amount,
            'payment_id': payment.pk,
        })

    if primary_created or sub_created:
        parts = []
        if primary_payment is not None:
            parts.append(f'Payment #{primary_payment.pk}')
        total_subs = sub_created
        if total_subs:
            parts.append(f'+ {total_subs} sub-policy payment(s)')
        entry.allocated_payment = primary_payment
        entry.notes = f"Allocated ({' '.join(parts)})" if parts else 'Allocated'
        entry.save(update_fields=['allocated_payment', 'notes'])
    elif skipped:
        if not entry.allocated_payment_id:
            entry.notes = 'Already allocated for this coverage month'
            entry.save(update_fields=['notes'])

    return primary_created, sub_created, skipped, created_details


@login_required
def apply_paid_policy_batch(request, batch_id):
    if not can_view_reconciliation_report(request.user):
        raise PermissionDenied('You do not have permission to apply paid-policy batches.')
    if request.method != 'POST':
        return redirect('payments:paid_policies_batch', batch_id=batch_id)

    batch = get_object_or_404(PaidPolicyBatch, pk=batch_id)
    if batch.status == 'APPLIED':
        messages.info(request, f'Batch #{batch.pk} has already been allocated to the payment ledger.')
        return redirect('payments:paid_policies_batch', batch_id=batch.pk)

    primary_count = 0
    sub_count = 0
    skipped_count = 0
    cover_month = normalize_coverage_month(batch.coverage_month)

    with transaction.atomic():
        for entry in batch.entries.filter(match_status='MATCHED', matched_policy__isnull=False).select_related(
            'matched_policy__member', 'matched_policy__plan', 'matched_policy__scheme'
        ):
            p_cnt, s_cnt, sk_cnt, _ = allocate_batch_entry_with_sub_policies(
                batch,
                entry,
                user=request.user,
            )
            primary_count += p_cnt
            sub_count += s_cnt
            skipped_count += sk_cnt

        batch.status = 'APPLIED'
        batch.applied_at = timezone.now()
        batch.save(update_fields=['status', 'applied_at'])

    sub_msg = f' (+ {sub_count} linked sub-policy payment(s))' if sub_count else ''
    skip_msg = f' ({skipped_count} already allocated and skipped).' if skipped_count else '.'
    messages.success(
        request,
        f'Batch #{batch.pk} applied: {primary_count} main payment(s){sub_msg} allocated for {cover_month:%B %Y}{skip_msg}',
    )
    return redirect('payments:paid_policies_batch', batch_id=batch.pk)
