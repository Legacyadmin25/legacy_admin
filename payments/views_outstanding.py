"""
Scheme-, branch-, and admin-scoped Outstanding, 30-Day Grace Period, and Lapsed
policies dashboard under the Payments menu.

Schemes manually initiate SMS or WhatsApp reminders (single or bulk) from here —
policies with missing numbers or numbers matching the scheme's own office number
are automatically flagged and skipped on send.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from audit.models import AuditLog
from config.permissions import filter_by_user_scope, get_user_schemes, has_permission, is_read_only_user
from members.communications.models import SMSLog
from members.communications.sms_sender import send_bulksms
from members.models import Policy, PolicyNote
from members.views_policy_detail import evaluate_member_phone_verification
from payments.models import Payment, PaymentAllocation
from payments.utils.policy_utils import get_billing_start_date
from schemes.models import Scheme
from whatsapp_gateway.models import WhatsAppMessageLog, WhatsAppOptInLog
from whatsapp_gateway.services import (
    TEMPLATE_ARREAR_REMINDER,
    TEMPLATE_LAPSE_WARNING,
    is_whatsapp_configured,
    normalize_sa_phone,
    send_arrear_reminder,
    send_lapse_warning,
)


def _parse_billing_month(raw: str) -> tuple[int, int]:
    today = timezone.localdate()
    value = (raw or '').strip()
    if len(value) == 7 and value[4] == '-':
        try:
            yr, mo = int(value[:4]), int(value[5:7])
            if 2000 <= yr <= 2100 and 1 <= mo <= 12:
                return yr, mo
        except ValueError:
            pass
    return today.year, today.month


def _resolve_amount_due(policy: Policy) -> Decimal:
    if policy.premium_amount and policy.premium_amount > 0:
        return Decimal(policy.premium_amount).quantize(Decimal('0.01'))
    if policy.plan_id and policy.plan and policy.plan.premium:
        return Decimal(policy.plan.premium).quantize(Decimal('0.01'))
    return Decimal('0.00')


def _build_sms_message(policy: Policy, bucket: str, amount_due: Decimal, due_date: date, days_remaining: int) -> str:
    scheme_name = policy.scheme.name if policy.scheme_id and policy.scheme else 'your funeral scheme'
    pol_no = policy.membership_number or policy.policy_number or f'POL-{policy.pk}'
    first_name = (policy.member.first_name if policy.member_id else '') or 'Valued Client'
    amt_str = f'R{amount_due:,.2f}'
    if bucket == 'outstanding':
        return (
            f'Dear {first_name}, reminder from {scheme_name}: premium of {amt_str} for policy {pol_no} '
            f'was due by {due_date.strftime("%d %b %Y")}. Please ignore if already paid.'
        )
    if bucket == 'grace':
        return (
            f'Dear {first_name}, urgent notice from {scheme_name}: policy {pol_no} ({amt_str}) is in its '
            f'30-day grace period ({days_remaining} day(s) left before lapse). Please settle to keep cover active.'
        )
    return (
        f'Dear {first_name}, notice from {scheme_name}: policy {pol_no} has had no payment for 2+ months '
        f'and is lapsed/at risk of lapsing. Please contact {scheme_name} to arrange reinstatement.'
    )


def _classify_outstanding_policies(user, *, year: int, month: int, scheme_id=None, search: str = ''):
    cycle_start = date(year, month, 1)
    due_date = date(year, month, 7)
    billing_cycle = f'{year:04d}-{month:02d}'
    today = timezone.localdate()

    billing_start = get_billing_start_date()
    billing_start_month = billing_start.replace(day=1)
    billing_start_cycle = billing_start_month.strftime('%Y-%m')
    before_billing_start = cycle_start < billing_start_month

    qs = (
        filter_by_user_scope(
            Policy.objects.select_related('member', 'scheme', 'scheme__branch', 'plan'),
            user,
            Policy,
        )
        .filter(is_complete=True)
        .exclude(status__in=['cancelled', 'claimed', 'draft'])
    )
    if scheme_id:
        qs = qs.filter(scheme_id=scheme_id)
    if search:
        qs = qs.filter(
            Q(policy_number__icontains=search)
            | Q(membership_number__icontains=search)
            | Q(member__first_name__icontains=search)
            | Q(member__last_name__icontains=search)
            | Q(member__phone_number__icontains=search)
        )

    policies = list(qs.order_by('scheme__name', 'policy_number', 'id'))
    buckets: dict[str, list[dict]] = {'outstanding': [], 'grace': [], 'lapsed': []}

    if before_billing_start:
        unverified_count = sum(
            1 for policy in policies
            if evaluate_member_phone_verification(policy)['needs_verification']
        )
        return buckets, {
            'cycle_start': cycle_start,
            'due_date': due_date,
            'billing_cycle': billing_cycle,
            'before_billing_start': True,
            'billing_start_date': billing_start,
            'billing_start_cycle': billing_start_cycle,
            'is_past_7th': False,
            'outstanding_count': 0,
            'grace_count': 0,
            'lapsed_count': 0,
            'unverified_count': unverified_count,
            'outstanding_amount': Decimal('0.00'),
            'grace_amount': Decimal('0.00'),
            'lapsed_amount': Decimal('0.00'),
        }

    policy_ids = [p.pk for p in policies]

    latest_paid_month: dict[int, date] = {}
    if policy_ids:
        for pid, cov_month in (
            PaymentAllocation.objects.filter(
                policy_id__in=policy_ids,
                allocation_status='ALLOCATED',
                coverage_month__gte=billing_start_month,
            )
            .order_by('coverage_month')
            .values_list('policy_id', 'coverage_month')
        ):
            if cov_month:
                m_start = date(cov_month.year, cov_month.month, 1)
                prev = latest_paid_month.get(pid)
                if prev is None or m_start > prev:
                    latest_paid_month[pid] = m_start

        for pid, pay_date in (
            Payment.objects.filter(
                policy_id__in=policy_ids,
                status='COMPLETED',
                date__gte=billing_start,
            )
            .order_by('date')
            .values_list('policy_id', 'date')
        ):
            if pay_date:
                m_start = date(pay_date.year, pay_date.month, 1)
                prev = latest_paid_month.get(pid)
                if prev is None or m_start > prev:
                    latest_paid_month[pid] = m_start

    sent_sms_ids = set()
    sent_wa_ids = set()
    opted_out_phones = set(
        WhatsAppOptInLog.objects.filter(opted_out=True).values_list('phone_e164', flat=True)
    )
    if policy_ids:
        sent_sms_ids = set(
            SMSLog.objects.filter(
                policy_id__in=policy_ids,
                sent_at__year=year,
                sent_at__month=month,
                status__in=['SENT', 'TEST'],
            ).values_list('policy_id', flat=True)
        )
        sent_wa_ids = set(
            WhatsAppMessageLog.objects.filter(
                policy_id__in=policy_ids,
                billing_cycle=billing_cycle,
                template_name__in=[TEMPLATE_ARREAR_REMINDER, TEMPLATE_LAPSE_WARNING],
                status__in=['queued', 'sent', 'delivered', 'read'],
            ).values_list('policy_id', flat=True)
        )

    unverified_count = 0
    is_launch_month = cycle_start == billing_start_month

    for policy in policies:
        raw_start = policy.start_date or policy.inception_date or (
            policy.created_at.date() if getattr(policy, 'created_at', None) else cycle_start
        )
        start_month = max(date(raw_start.year, raw_start.month, 1), billing_start_month)
        if start_month > cycle_start:
            continue

        last_paid = latest_paid_month.get(policy.pk)
        if last_paid and last_paid >= cycle_start and policy.status != 'lapsed':
            continue

        if last_paid:
            months_unpaid = (cycle_start.year - last_paid.year) * 12 + (cycle_start.month - last_paid.month)
        else:
            months_unpaid = (cycle_start.year - start_month.year) * 12 + (cycle_start.month - start_month.month) + 1
        months_unpaid = max(1, months_unpaid)

        if policy.status == 'lapsed' or months_unpaid >= 3 or (not is_launch_month and policy.lapse_warning == 'lapsed'):
            bucket = 'lapsed'
        elif policy.status == 'grace' or months_unpaid == 2 or (not is_launch_month and policy.lapse_warning == 'warning'):
            bucket = 'grace'
        else:
            bucket = 'outstanding'

        grace_days_remaining = 0
        if bucket == 'grace':
            grace_end = due_date + timedelta(days=30)
            grace_days_remaining = max(0, (grace_end - today).days)

        phone_status = evaluate_member_phone_verification(policy)
        if phone_status['needs_verification']:
            unverified_count += 1

        wa_opted_out = False
        raw_phone = phone_status['whatsapp_number'] or phone_status['phone_number']
        if raw_phone:
            try:
                wa_opted_out = normalize_sa_phone(raw_phone) in opted_out_phones
            except ValueError:
                wa_opted_out = False

        monthly_due = _resolve_amount_due(policy)
        total_arrears = (monthly_due * months_unpaid).quantize(Decimal('0.01'))

        buckets[bucket].append({
            'policy': policy,
            'bucket': bucket,
            'amount_due': monthly_due,
            'total_arrears': total_arrears,
            'last_paid_month': last_paid,
            'months_unpaid': months_unpaid,
            'grace_days_remaining': grace_days_remaining,
            'phone_status': phone_status,
            'wa_opted_out': wa_opted_out,
            'sent_sms_this_month': policy.pk in sent_sms_ids,
            'sent_wa_this_month': policy.pk in sent_wa_ids,
        })

    return buckets, {
        'cycle_start': cycle_start,
        'due_date': due_date,
        'billing_cycle': billing_cycle,
        'before_billing_start': False,
        'billing_start_date': billing_start,
        'billing_start_cycle': billing_start_cycle,
        'is_past_7th': (year, month) < (today.year, today.month) or ((year, month) == (today.year, today.month) and today.day >= 7),
        'outstanding_count': len(buckets['outstanding']),
        'grace_count': len(buckets['grace']),
        'lapsed_count': len(buckets['lapsed']),
        'unverified_count': unverified_count,
        'outstanding_amount': sum((r['amount_due'] for r in buckets['outstanding']), Decimal('0.00')),
        'grace_amount': sum((r['total_arrears'] for r in buckets['grace']), Decimal('0.00')),
        'lapsed_amount': sum((r['total_arrears'] for r in buckets['lapsed']), Decimal('0.00')),
    }


def _redirect_with_filters(request, bucket: str, billing_cycle: str, scheme_id=''):
    params = {'tab': bucket, 'month': billing_cycle}
    if scheme_id:
        params['scheme'] = scheme_id
    return redirect(f"{reverse('payments:outstanding_policies')}?{urlencode(params)}")


@login_required
def outstanding_policies(request):
    if not has_permission(request.user, 'manage_payments'):
        raise PermissionDenied('You do not have permission to view outstanding policies.')

    year, month = _parse_billing_month(request.GET.get('month', ''))
    active_tab = (request.GET.get('tab') or 'outstanding').strip().lower()
    if active_tab not in ('outstanding', 'grace', 'lapsed'):
        active_tab = 'outstanding'

    scheme_raw = (request.GET.get('scheme') or '').strip()
    scheme_id = int(scheme_raw) if scheme_raw.isdigit() else None
    search = (request.GET.get('q') or '').strip()

    schemes = get_user_schemes(request.user).filter(active=True).order_by('name')
    if scheme_id and not schemes.filter(pk=scheme_id).exists():
        scheme_id = None
        scheme_raw = ''

    buckets, summary = _classify_outstanding_policies(
        request.user,
        year=year,
        month=month,
        scheme_id=scheme_id,
        search=search,
    )

    return render(request, 'payments/outstanding_policies.html', {
        'active_tab': active_tab,
        'rows': buckets[active_tab],
        'summary': summary,
        'schemes': schemes,
        'selected_scheme_id': scheme_id,
        'selected_month': summary['billing_cycle'],
        'search_query': search,
        'whatsapp_configured': is_whatsapp_configured(),
        'can_send': not is_read_only_user(request.user),
    })


@login_required
@require_POST
def send_outstanding_reminder(request):
    if not has_permission(request.user, 'manage_payments') or is_read_only_user(request.user):
        raise PermissionDenied('You do not have permission to send payment reminders.')

    channel = (request.POST.get('channel') or '').strip().lower()
    bucket = (request.POST.get('bucket') or 'outstanding').strip().lower()
    scheme_raw = (request.POST.get('scheme') or '').strip()
    year, month = _parse_billing_month(request.POST.get('month', ''))
    billing_cycle = f'{year:04d}-{month:02d}'
    cycle_start = date(year, month, 1)
    due_date = date(year, month, 7)
    today = timezone.localdate()

    billing_start = get_billing_start_date()
    billing_start_month = billing_start.replace(day=1)
    if cycle_start < billing_start_month:
        messages.warning(
            request,
            f'Billing starts {billing_start.strftime("%d %B %Y")} — reminders cannot be sent for pre-launch months.',
        )
        return _redirect_with_filters(request, bucket, billing_cycle, scheme_raw)

    if channel not in ('sms', 'whatsapp'):
        messages.error(request, 'Invalid reminder channel selected.')
        return _redirect_with_filters(request, bucket, billing_cycle, scheme_raw)
    if bucket not in ('outstanding', 'grace', 'lapsed'):
        bucket = 'outstanding'

    raw_ids = [int(i) for i in request.POST.getlist('policy_ids') if str(i).isdigit()]
    if not raw_ids:
        messages.warning(request, 'Please select at least one policy first.')
        return _redirect_with_filters(request, bucket, billing_cycle, scheme_raw)

    if channel == 'whatsapp' and not is_whatsapp_configured():
        messages.error(request, 'WhatsApp Cloud API is not active right now. Use SMS instead.')
        return _redirect_with_filters(request, bucket, billing_cycle, scheme_raw)

    scoped_policies = list(
        filter_by_user_scope(
            Policy.objects.select_related('member', 'scheme', 'scheme__branch', 'plan'),
            request.user,
            Policy,
        ).filter(pk__in=raw_ids)
    )

    sent = 0
    failed = 0
    skipped_bad_phone = 0
    skipped_opted_out = 0
    days_remaining = max(0, ((due_date + timedelta(days=30)) - today).days)

    for pol in scoped_policies:
        phone_info = evaluate_member_phone_verification(pol)
        if phone_info['is_missing'] or phone_info['matches_scheme_phone']:
            skipped_bad_phone += 1
            continue

        amount_due = _resolve_amount_due(pol)
        scheme_obj = pol.scheme if pol.scheme_id else None
        branch_obj = scheme_obj.branch if (scheme_obj and scheme_obj.branch_id) else None

        if channel == 'sms':
            sms_text = _build_sms_message(pol, bucket, amount_due, due_date, days_remaining)
            log = send_bulksms(
                phone_info['phone_number'],
                sms_text,
                policy=pol,
                scheme=scheme_obj,
                branch=branch_obj,
                sent_by=request.user,
            )
            if str(getattr(log, 'status', '')).upper() in ('SENT', 'TEST'):
                sent += 1
            else:
                failed += 1
        else:
            try:
                if bucket == 'outstanding':
                    wa_log = send_arrear_reminder(
                        pol,
                        amount_due=amount_due,
                        due_date=due_date,
                        scheme_name=scheme_obj.name if scheme_obj else '',
                        billing_cycle=billing_cycle,
                    )
                else:
                    wa_log = send_lapse_warning(
                        pol,
                        days_remaining=days_remaining if bucket == 'grace' else 0,
                        scheme_name=scheme_obj.name if scheme_obj else '',
                        billing_cycle=billing_cycle,
                    )
                if wa_log.status in ('sent', 'delivered', 'read'):
                    sent += 1
                elif wa_log.error_code == 'OPTED_OUT':
                    skipped_opted_out += 1
                else:
                    failed += 1
            except Exception:
                failed += 1

    label = 'SMS' if channel == 'sms' else 'WhatsApp'
    parts = [f'Sent {sent} {label} reminder(s).']
    if skipped_bad_phone:
        parts.append(f'Skipped {skipped_bad_phone} with missing or scheme office phone number.')
    if skipped_opted_out:
        parts.append(f'Skipped {skipped_opted_out} opted-out WhatsApp contact(s).')
    if failed:
        parts.append(f'{failed} failed to send.')
    flash_fn = messages.success if sent > 0 else messages.warning
    flash_fn(request, ' '.join(parts))
    return _redirect_with_filters(request, bucket, billing_cycle, scheme_raw)


@login_required
@require_POST
def mark_policies_lapsed(request):
    if not has_permission(request.user, 'manage_payments') or is_read_only_user(request.user):
        raise PermissionDenied('You do not have permission to update policy statuses.')

    scheme_raw = (request.POST.get('scheme') or '').strip()
    year, month = _parse_billing_month(request.POST.get('month', ''))
    billing_cycle = f'{year:04d}-{month:02d}'

    raw_ids = [int(i) for i in request.POST.getlist('policy_ids') if str(i).isdigit()]
    if not raw_ids:
        messages.warning(request, 'Please select at least one policy to mark as Lapsed.')
        return _redirect_with_filters(request, 'lapsed', billing_cycle, scheme_raw)

    scoped_policies = list(
        filter_by_user_scope(
            Policy.objects.select_related('scheme'),
            request.user,
            Policy,
        )
        .filter(pk__in=raw_ids)
        .exclude(status__in=['cancelled', 'lapsed', 'claimed', 'draft'])
    )

    updated = 0
    for pol in scoped_policies:
        old_status = pol.status
        pol.status = 'lapsed'
        pol.lapse_warning = 'lapsed'
        pol.save(update_fields=['status', 'lapse_warning'])
        PolicyNote.objects.create(
            policy=pol,
            created_by=request.user,
            category='billing',
            content=f'Policy marked Lapsed from Outstanding Policies ({billing_cycle}: 2+ months unpaid).',
        )
        try:
            AuditLog.log_update(
                pol,
                user=request.user,
                request=request,
                changes={'status': {'old': old_status, 'new': 'lapsed'}},
            )
        except Exception:
            pass
        updated += 1

    messages.success(request, f'Marked {updated} policy/policies as Lapsed.')
    return _redirect_with_filters(request, 'lapsed', billing_cycle, scheme_raw)
