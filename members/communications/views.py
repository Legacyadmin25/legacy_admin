import csv
from datetime import datetime, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone

from branches.models import Branch
from config.permissions import filter_by_user_scope, get_user_branches, user_has_role
from schemes.models import Scheme

from .forms import SmsForm
from .models import SMSLog
from .sms_sender import send_bulksms


@login_required
def sms_sending(request):
    form = SmsForm(request.POST or None)

    if request.method == 'POST' and form.is_valid():
        cellphone = form.cleaned_data['cellphone']
        message = form.cleaned_data['message']
        sms_log = send_bulksms(cellphone, message, sent_by=request.user)

        if sms_log.status in ('SENT', 'TEST'):
            label = 'logged in test mode' if sms_log.status == 'TEST' else 'sent'
            messages.success(request, f"SMS {label} to {sms_log.phone_number}.")
        else:
            messages.error(request, f"SMS failed to {sms_log.phone_number}: {sms_log.detail}")
        return redirect('communications:sms_sending')

    recent_logs = SMSLog.objects.select_related('policy', 'scheme', 'branch', 'sent_by')[:20]
    return render(request, 'communications/sms_sending.html', {
        'form': form,
        'recent_logs': recent_logs,
    })


@login_required
def sms_usage_tracker(request):
    """Track SMS counts sent per Branch and per Scheme with date/status filters and CSV export."""
    user = request.user
    branches_qs = get_user_branches(user).order_by('name')
    schemes_qs = filter_by_user_scope(
        Scheme.objects.select_related('branch').order_by('name'),
        user,
        Scheme,
    )

    qs = SMSLog.objects.select_related('policy', 'policy__scheme', 'scheme', 'scheme__branch', 'branch', 'sent_by')

    # Role-based scoping
    if not (user.is_superuser or user_has_role(user, 'Administrator')):
        allowed_branch_ids = list(branches_qs.values_list('id', flat=True))
        allowed_scheme_ids = list(schemes_qs.values_list('id', flat=True))
        qs = qs.filter(
            Q(scheme_id__in=allowed_scheme_ids)
            | Q(policy__scheme_id__in=allowed_scheme_ids)
            | (Q(scheme__isnull=True, policy__isnull=True, branch_id__in=allowed_branch_ids))
        )

    # Filters
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    preset = request.GET.get('preset', '').strip()
    filter_branch = request.GET.get('branch', '').strip()
    filter_scheme = request.GET.get('scheme', '').strip()
    filter_status = request.GET.get('status', '').strip().upper()

    today = timezone.localdate()
    if preset == 'this_month':
        date_from = today.replace(day=1).isoformat()
        date_to = today.isoformat()
    elif preset == 'last_30':
        date_from = (today - timedelta(days=30)).isoformat()
        date_to = today.isoformat()

    if date_from:
        try:
            d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
            qs = qs.filter(sent_at__date__gte=d_from)
        except ValueError:
            date_from = ''
    if date_to:
        try:
            d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
            qs = qs.filter(sent_at__date__lte=d_to)
        except ValueError:
            date_to = ''

    if filter_branch:
        qs = qs.filter(Q(branch_id=filter_branch) | Q(scheme__branch_id=filter_branch) | Q(policy__scheme__branch_id=filter_branch))
    if filter_scheme:
        qs = qs.filter(Q(scheme_id=filter_scheme) | Q(policy__scheme_id=filter_scheme))
    if filter_status in ('SENT', 'FAILED', 'TEST'):
        qs = qs.filter(status__iexact=filter_status)

    summary = qs.aggregate(
        total=Count('id'),
        sent=Count('id', filter=Q(status__iexact='SENT')),
        failed=Count('id', filter=Q(status__iexact='FAILED')),
        test=Count('id', filter=Q(status__iexact='TEST')),
    )

    branch_rows = list(
        qs.values('branch_id', 'branch__name', 'branch__code')
        .annotate(
            total=Count('id'),
            sent=Count('id', filter=Q(status__iexact='SENT')),
            failed=Count('id', filter=Q(status__iexact='FAILED')),
            test=Count('id', filter=Q(status__iexact='TEST')),
            schemes_active=Count('scheme_id', distinct=True),
        )
        .order_by('-total', 'branch__name')
    )

    scheme_rows = list(
        qs.values('scheme_id', 'scheme__name', 'branch__name')
        .annotate(
            total=Count('id'),
            sent=Count('id', filter=Q(status__iexact='SENT')),
            failed=Count('id', filter=Q(status__iexact='FAILED')),
            test=Count('id', filter=Q(status__iexact='TEST')),
        )
        .order_by('-total', 'scheme__name')
    )

    if request.GET.get('export') == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="sms-usage-by-scheme-and-branch.csv"'
        writer = csv.writer(response)
        writer.writerow(['Level', 'Branch', 'Scheme', 'Total SMS', 'Sent', 'Failed', 'Test Mode'])
        for row in branch_rows:
            writer.writerow([
                'Branch',
                row['branch__name'] or 'Unassigned / System',
                '-',
                row['total'],
                row['sent'],
                row['failed'],
                row['test'],
            ])
        for row in scheme_rows:
            writer.writerow([
                'Scheme',
                row['branch__name'] or 'Unassigned / System',
                row['scheme__name'] or 'Unassigned / General',
                row['total'],
                row['sent'],
                row['failed'],
                row['test'],
            ])
        return response

    recent_logs = qs[:50]

    return render(request, 'communications/sms_usage_tracker.html', {
        'summary': summary,
        'branch_rows': branch_rows,
        'scheme_rows': scheme_rows,
        'recent_logs': recent_logs,
        'branches': branches_qs,
        'schemes': schemes_qs,
        'date_from': date_from,
        'date_to': date_to,
        'filter_branch': filter_branch,
        'filter_scheme': filter_scheme,
        'filter_status': filter_status,
    })


@login_required
def whatsapp_usage_tracker(request):
    """Track Meta WhatsApp Cloud API messages sent per Branch and per Scheme."""
    from whatsapp_gateway.models import WhatsAppMessageLog

    user = request.user
    branches_qs = get_user_branches(user).order_by('name')
    schemes_qs = filter_by_user_scope(
        Scheme.objects.select_related('branch').order_by('name'),
        user,
        Scheme,
    )

    qs = WhatsAppMessageLog.objects.select_related(
        'policy', 'policy__scheme', 'scheme', 'scheme__branch', 'branch'
    )

    if not (user.is_superuser or user_has_role(user, 'Administrator')):
        allowed_branch_ids = list(branches_qs.values_list('id', flat=True))
        allowed_scheme_ids = list(schemes_qs.values_list('id', flat=True))
        qs = qs.filter(
            Q(scheme_id__in=allowed_scheme_ids)
            | Q(policy__scheme_id__in=allowed_scheme_ids)
            | Q(scheme__isnull=True, policy__isnull=True, branch_id__in=allowed_branch_ids)
        )

    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    preset = request.GET.get('preset', '').strip()
    filter_branch = request.GET.get('branch', '').strip()
    filter_scheme = request.GET.get('scheme', '').strip()
    filter_category = request.GET.get('category', '').strip().lower()
    filter_status = request.GET.get('status', '').strip().lower()

    today = timezone.localdate()
    if preset == 'this_month':
        date_from = today.replace(day=1).isoformat()
        date_to = today.isoformat()
    elif preset == 'last_30':
        date_from = (today - timedelta(days=30)).isoformat()
        date_to = today.isoformat()

    if date_from:
        try:
            d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
            qs = qs.filter(created_at__date__gte=d_from)
        except ValueError:
            date_from = ''
    if date_to:
        try:
            d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
            qs = qs.filter(created_at__date__lte=d_to)
        except ValueError:
            date_to = ''

    if filter_branch:
        qs = qs.filter(
            Q(branch_id=filter_branch)
            | Q(scheme__branch_id=filter_branch)
            | Q(policy__scheme__branch_id=filter_branch)
        )
    if filter_scheme:
        qs = qs.filter(Q(scheme_id=filter_scheme) | Q(policy__scheme_id=filter_scheme))
    if filter_category in ('authentication', 'utility'):
        qs = qs.filter(category=filter_category)
    if filter_status in ('queued', 'sent', 'delivered', 'read', 'failed', 'skipped_opt_out'):
        qs = qs.filter(status=filter_status)

    delivered_statuses = ['sent', 'delivered', 'read']
    summary = qs.aggregate(
        total=Count('id'),
        delivered_or_sent=Count('id', filter=Q(status__in=delivered_statuses)),
        auth_count=Count('id', filter=Q(category='authentication')),
        utility_count=Count('id', filter=Q(category='utility')),
        failed=Count('id', filter=Q(status='failed')),
        opted_out=Count('id', filter=Q(status='skipped_opt_out')),
    )

    branch_rows = list(
        qs.values('branch_id', 'branch__name', 'branch__code')
        .annotate(
            total=Count('id'),
            delivered_or_sent=Count('id', filter=Q(status__in=delivered_statuses)),
            auth_count=Count('id', filter=Q(category='authentication')),
            utility_count=Count('id', filter=Q(category='utility')),
            failed=Count('id', filter=Q(status='failed')),
            schemes_active=Count('scheme_id', distinct=True),
        )
        .order_by('-total', 'branch__name')
    )

    scheme_rows = list(
        qs.values('scheme_id', 'scheme__name', 'branch__name')
        .annotate(
            total=Count('id'),
            delivered_or_sent=Count('id', filter=Q(status__in=delivered_statuses)),
            auth_count=Count('id', filter=Q(category='authentication')),
            utility_count=Count('id', filter=Q(category='utility')),
            failed=Count('id', filter=Q(status='failed')),
        )
        .order_by('-total', 'scheme__name')
    )

    if request.GET.get('export') == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="whatsapp-usage-by-scheme-and-branch.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'Level', 'Branch', 'Scheme', 'Total WhatsApp',
            'Sent/Delivered/Read', 'Auth (OTP)', 'Utility', 'Failed',
        ])
        for row in branch_rows:
            writer.writerow([
                'Branch',
                row['branch__name'] or 'Unassigned / System',
                '-',
                row['total'],
                row['delivered_or_sent'],
                row['auth_count'],
                row['utility_count'],
                row['failed'],
            ])
        for row in scheme_rows:
            writer.writerow([
                'Scheme',
                row['branch__name'] or 'Unassigned / System',
                row['scheme__name'] or 'Unassigned / General',
                row['total'],
                row['delivered_or_sent'],
                row['auth_count'],
                row['utility_count'],
                row['failed'],
            ])
        return response

    recent_logs = qs[:50]

    return render(request, 'communications/whatsapp_usage_tracker.html', {
        'summary': summary,
        'branch_rows': branch_rows,
        'scheme_rows': scheme_rows,
        'recent_logs': recent_logs,
        'branches': branches_qs,
        'schemes': schemes_qs,
        'date_from': date_from,
        'date_to': date_to,
        'filter_branch': filter_branch,
        'filter_scheme': filter_scheme,
        'filter_category': filter_category,
        'filter_status': filter_status,
    })
