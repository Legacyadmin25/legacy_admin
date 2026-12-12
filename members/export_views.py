import csv
from io import BytesIO

import xlsxwriter
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import HttpResponse

from config.permissions import filter_by_user_scope, get_user_branches, get_user_schemes
from members.models import Policy
from members.services_policy_search import search_policies


@login_required
def export_search_results(request):
    """Export filtered policy search results to CSV or Excel using universal tenant-scoped search."""
    export_format = (request.GET.get('format') or 'csv').lower()

    q = (request.GET.get('q') or '').strip()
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

    base_qs = filter_by_user_scope(
        Policy.objects.select_related('member', 'plan', 'scheme', 'scheme__branch', 'underwritten_by')
        .prefetch_related('dependents', 'beneficiaries'),
        request.user,
        Policy,
    )
    policies, _ = search_policies(base_qs, q) if q else (base_qs, {})

    valid_statuses = {code for code, _ in Policy.STATUS_CHOICES}
    if status in valid_statuses:
        policies = policies.filter(status=status)

    accessible_branches = get_user_branches(request.user)
    accessible_schemes = get_user_schemes(request.user)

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

    columns = [
        'Policy Number', 'UW Policy Number', 'EasyPay Number', 'Member Name', 'ID Number',
        'Phone', 'Scheme', 'Plan', 'Underwriter', 'Premium', 'Cover Amount',
        'Status', 'Agent', 'Start Date', 'Payment Method',
    ]

    def _row_values(policy):
        prem = policy.premium_amount or (policy.plan.premium if policy.plan else 0) or 0
        cov = policy.cover_amount or (policy.plan.main_cover if policy.plan else 0) or 0
        agent_name = (
            f"{policy.underwritten_by.full_name} {policy.underwritten_by.surname}".strip()
            if policy.underwritten_by
            else ''
        )
        return [
            policy.membership_number or policy.policy_number or policy.uw_membership_number or '',
            policy.underwriter_policy_number or '',
            policy.easypay_number or '',
            policy.member.full_name if policy.member else '',
            (policy.member.id_number or '') if policy.member else '',
            (policy.member.phone_number or '') if policy.member else '',
            policy.scheme.name if policy.scheme else '',
            policy.plan.name if policy.plan else '',
            policy.plan.underwriter if policy.plan else '',
            f"R{prem:.2f}",
            f"R{cov:.2f}",
            policy.get_status_display(),
            agent_name,
            policy.start_date.strftime('%Y-%m-%d') if policy.start_date else '',
            policy.get_payment_method_display(),
        ]

    if export_format == 'excel':
        output = BytesIO()
        workbook = xlsxwriter.Workbook(output)
        worksheet = workbook.add_worksheet('Policies')
        header_format = workbook.add_format({'bold': True, 'bg_color': '#f0f0f0'})
        for col_num, column_title in enumerate(columns):
            worksheet.write(0, col_num, column_title, header_format)
        for row_num, policy in enumerate(policies, 1):
            for col_num, val in enumerate(_row_values(policy)):
                worksheet.write(row_num, col_num, val)
        for i, column in enumerate(columns):
            worksheet.set_column(i, i, len(column) + 5)
        workbook.close()
        output.seek(0)
        response = HttpResponse(
            output.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = 'attachment; filename="policy_search_results.xlsx"'
        return response

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="policy_search_results.csv"'
    writer = csv.writer(response)
    writer.writerow(columns)
    for policy in policies:
        writer.writerow(_row_values(policy))
    return response
