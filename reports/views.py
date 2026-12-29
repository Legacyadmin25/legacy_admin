from datetime import date, datetime
from decimal import Decimal
import io
import csv
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from django.apps import apps
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.template.loader import render_to_string
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from django.contrib.contenttypes.models import ContentType
from django.utils.html import escape
from weasyprint import CSS, HTML
from utils.pdf_fonts import get_weasyprint_font_config_and_css

from config.permissions import (
    can_view_all_members_report,
    can_view_amendments_report,
    can_view_bordereau_report,
    can_view_payment_allocation_report,
    can_view_reconciliation_report,
    filter_by_user_scope,
    get_user_branches,
    get_user_schemes,
    user_has_role,
)
from branches.models import Branch
from members.models import Dependent, Policy
from schemes.models import Plan, Scheme, SchemeSubBranch
from import_data.models import PolicyAmendmentRowLog
from audit.models import AuditLog
from settings_app.models import Agent
from reports.services import (
    build_insurer_bordereau_rows,
    build_profit_and_potential_summary,
    calculate_age,
    get_plan_rate_breakdown,
    resolve_dependent_tier,
    validate_insured_life,
)


def parse_month_param(value):
    if not value:
        return None
    for fmt in ('%Y-%m', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, fmt).date().replace(day=1)
        except ValueError:
            continue
    return None


def payment_allocation_model():
    return apps.get_model('payments', 'PaymentAllocation')


def _plan_underwriter_q(filter_underwriter, prefix='plan'):
    """Match Plan.insurer_underwriter (master_plan.underwriter fallback to plan.underwriter)."""
    uw = (filter_underwriter or '').strip()
    if not uw:
        return Q()
    return (
        Q(**{f'{prefix}__master_plan__underwriter__iexact': uw})
        | (
            (Q(**{f'{prefix}__master_plan__isnull': True}) | Q(**{f'{prefix}__master_plan__underwriter': ''}))
            & Q(**{f'{prefix}__underwriter__iexact': uw})
        )
    )


def _allocation_underwriter_q(filter_underwriter):
    """Match allocation.underwriter_name with fallback to Plan.insurer_underwriter."""
    uw = (filter_underwriter or '').strip()
    if not uw:
        return Q()
    return (
        Q(underwriter_name__iexact=uw)
        | (Q(underwriter_name='') & _plan_underwriter_q(uw, prefix='plan'))
    )


def apply_policy_filters(queryset, filter_scheme, filter_status, filter_underwriter=''):
    if filter_scheme:
        queryset = queryset.filter(scheme_id=filter_scheme)
    if filter_underwriter:
        queryset = queryset.filter(_plan_underwriter_q(filter_underwriter))

    today = timezone.now().date()
    if filter_status == 'active':
        queryset = queryset.filter(Q(cover_date__gte=today) | Q(cover_date__isnull=True, status='active')).exclude(status__in=['lapsed', 'cancelled', 'claimed', 'draft'])
    elif filter_status == 'lapsed':
        queryset = queryset.filter(Q(cover_date__lt=today) | Q(status='lapsed')).exclude(status='draft')
    elif filter_status in ('waiting', 'grace', 'cancelled', 'claimed', 'draft'):
        queryset = queryset.filter(status=filter_status)

    return queryset


def build_report_workbook(title, headers, rows):
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = title[:31]

    title_fill = PatternFill(fill_type='solid', fgColor='1F4E78')
    header_fill = PatternFill(fill_type='solid', fgColor='D9EAF7')
    bold_font = Font(bold=True, color='FFFFFF')
    header_font = Font(bold=True)

    worksheet.cell(row=1, column=1, value=title)
    worksheet.cell(row=1, column=1).fill = title_fill
    worksheet.cell(row=1, column=1).font = bold_font

    for column, header in enumerate(headers, start=1):
        cell = worksheet.cell(row=3, column=column, value=header)
        cell.fill = header_fill
        cell.font = header_font

    for row_index, row_data in enumerate(rows, start=4):
        for column, value in enumerate(row_data, start=1):
            worksheet.cell(row=row_index, column=column, value=value)

    for column_cells in worksheet.columns:
        max_length = 0
        column_letter = column_cells[0].column_letter
        for cell in column_cells:
            if cell.value is not None:
                max_length = max(max_length, len(str(cell.value)))
        worksheet.column_dimensions[column_letter].width = min(max_length + 2, 28)

    worksheet.freeze_panes = 'A4'
    return workbook


def workbook_response(workbook, filename):
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def csv_response(headers, rows, filename):
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        writer = csv.writer(response)
        writer.writerow(headers)
        for row in rows:
                writer.writerow(row)
        return response


def pdf_response(title, headers, rows, filename):
        table_headers = ''.join(f'<th>{escape(str(header))}</th>' for header in headers)
        table_rows = ''.join(
                '<tr>' + ''.join(f'<td>{escape(str(value))}</td>' for value in row) + '</tr>'
                for row in rows
        )
        html = f"""
        <html>
            <head>
                <style>
                    body {{ font-family: Arial, sans-serif; font-size: 10px; }}
                    h1 {{ font-size: 18px; margin-bottom: 12px; }}
                    table {{ width: 100%; border-collapse: collapse; }}
                    th, td {{ border: 1px solid #cbd5e1; padding: 6px; text-align: left; }}
                    th {{ background: #d9eaf7; }}
                </style>
            </head>
            <body>
                <h1>{escape(title)}</h1>
                <table>
                    <thead><tr>{table_headers}</tr></thead>
                    <tbody>{table_rows}</tbody>
                </table>
            </body>
        </html>
        """
        font_config, font_css = get_weasyprint_font_config_and_css()
        pdf_bytes = HTML(string=html, base_url=str(settings.BASE_DIR)).write_pdf(
            stylesheets=[CSS(string=font_css, font_config=font_config)],
            font_config=font_config,
            full_fonts=True,
        )
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


def export_all_members_report(policies, cover_title):
    headers = [
        'Scheme', 'Branch', 'Policy Number', 'Membership Number', 'Policy Status', 'Client Name', 'ID Number', 'Phone',
        'Plan', 'Product Type', 'Retail Rate', 'Cover Amount', 'Underwriter Premium', 'Underwriter Cover',
        'Payment Method', 'Agent Name', 'Agent Code', 'Dependants', 'Beneficiaries', 'Start Date', 'Cover Date'
    ]
    rows = [
        [
            policy.scheme.name if policy.scheme else '',
            policy.member_branch or (policy.scheme.branch.name if policy.scheme and policy.scheme.branch_id else ''),
            policy.policy_number or policy.unique_policy_number or '',
            policy.membership_number or '',
            policy.get_status_display() if policy.status else '',
            f"{policy.member.first_name} {policy.member.last_name}",
            policy.member.id_number or '',
            policy.member.phone_number or '',
            policy.plan.name if policy.plan else '',
            policy.plan.get_policy_type_display() if policy.plan else '',
            float(policy.plan.premium if policy.plan else policy.premium_amount or 0),
            float(policy.plan.main_cover if policy.plan else policy.cover_amount or 0),
            float(policy.plan.main_uw_premium if policy.plan else 0),
            float(policy.plan.main_uw_cover if policy.plan else 0),
            policy.get_payment_method_display() if policy.payment_method else '',
            policy.underwritten_by.full_name if policy.underwritten_by else '',
            policy.underwritten_by.code if policy.underwritten_by else '',
            policy.dependents_count,
            policy.beneficiaries_count,
            policy.start_date.isoformat() if policy.start_date else '',
            policy.cover_date.isoformat() if policy.cover_date else '',
        ]
        for policy in policies
    ]
    workbook = build_report_workbook(cover_title, headers, rows)
    return workbook_response(workbook, 'all-members-report.xlsx')


def build_all_members_dataset(policies, title='All Members Report', report_version='branch'):
    is_scheme_facing = (report_version == 'scheme')
    if is_scheme_facing:
        if title == 'All Members Report':
            title = 'All Members Report (Scheme)'
        headers = [
            'Scheme', 'Branch', 'Policy Number', 'Membership Number', 'Policy Status', 'Client Name', 'ID Number', 'Phone',
            'Plan', 'Product Type', 'Retail Rate', 'Wholesale Rate', 'Cover Amount', 'Underwriter Cover',
            'Payment Method', 'Agent Name', 'Agent Code', 'Agent Commission', 'Dependants', 'Beneficiaries', 'Start Date', 'Cover Date',
        ]
        rows = []
        for policy in policies:
            rates = get_plan_rate_breakdown(policy.plan, policy)
            rows.append([
                policy.scheme.name if policy.scheme else '',
                policy.member_branch or (policy.scheme.branch.name if policy.scheme and policy.scheme.branch_id else ''),
                policy.policy_number or policy.unique_policy_number or '',
                policy.membership_number or '',
                policy.get_status_display() if policy.status else '',
                f"{policy.member.first_name} {policy.member.last_name}",
                policy.member.id_number or '',
                policy.member.phone_number or '',
                policy.plan.name if policy.plan else '',
                policy.plan.get_policy_type_display() if policy.plan else '',
                float(rates['retail_premium']),
                float(rates['wholesale_amount']),
                float(rates['retail_cover']),
                float(rates['underwriter_cover']),
                policy.get_payment_method_display() if policy.payment_method else '',
                policy.underwritten_by.full_name if policy.underwritten_by else '',
                policy.underwritten_by.code if policy.underwritten_by else '',
                float(rates['agent_commission']),
                policy.dependents_count,
                policy.beneficiaries_count,
                policy.start_date.isoformat() if policy.start_date else '',
                policy.cover_date.isoformat() if policy.cover_date else '',
            ])
        return title, headers, rows

    headers = [
        'Scheme', 'Branch', 'Policy Number', 'Membership Number', 'Policy Status', 'Client Name', 'ID Number', 'Phone',
        'Plan', 'Product Type', 'Retail Rate', 'Cover Amount', 'Underwriter Premium', 'Underwriter Cover',
        'Payment Method', 'Agent Name', 'Agent Code', 'Agent Commission', 'Dependants', 'Beneficiaries', 'Start Date', 'Cover Date'
    ]
    rows = []
    for policy in policies:
        rates = get_plan_rate_breakdown(policy.plan, policy)
        rows.append([
            policy.scheme.name if policy.scheme else '',
            policy.member_branch or (policy.scheme.branch.name if policy.scheme and policy.scheme.branch_id else ''),
            policy.policy_number or policy.unique_policy_number or '',
            policy.membership_number or '',
            policy.get_status_display() if policy.status else '',
            f"{policy.member.first_name} {policy.member.last_name}",
            policy.member.id_number or '',
            policy.member.phone_number or '',
            policy.plan.name if policy.plan else '',
            policy.plan.get_policy_type_display() if policy.plan else '',
            float(policy.plan.premium if policy.plan else policy.premium_amount or 0),
            float(policy.plan.main_cover if policy.plan else policy.cover_amount or 0),
            float(policy.plan.main_uw_premium if policy.plan else 0),
            float(policy.plan.main_uw_cover if policy.plan else 0),
            policy.get_payment_method_display() if policy.payment_method else '',
            policy.underwritten_by.full_name if policy.underwritten_by else '',
            policy.underwritten_by.code if policy.underwritten_by else '',
            float(rates['agent_commission']),
            policy.dependents_count,
            policy.beneficiaries_count,
            policy.start_date.isoformat() if policy.start_date else '',
            policy.cover_date.isoformat() if policy.cover_date else '',
        ])
    return title, headers, rows


def _has_member_spouse(member, dependents):
    """Return True when a Member carries spouse_* details not already present in policy.dependents."""
    if not member:
        return False
    has_name = bool((getattr(member, 'spouse_first_name', '') or '').strip() or (getattr(member, 'spouse_last_name', '') or '').strip())
    if not has_name:
        return False
    for dep in dependents or ():
        rel_low = (getattr(dep, 'relationship', '') or '').strip().lower()
        if 'spouse' in rel_low or 'partner' in rel_low or 'wife' in rel_low or 'husband' in rel_low:
            return False
    return True


def build_all_members_workbook(policies, selected_scheme=None, selected_branch=None, selected_sub_branch=None, date_from=None, date_to=None, report_version='branch'):
    is_scheme_facing = (report_version == 'scheme')
    def _excel_safe(value):
        if value is None:
            return ''
        if isinstance(value, datetime):
            return timezone.make_naive(value) if timezone.is_aware(value) else value
        if isinstance(value, date):
            return value
        if isinstance(value, Decimal):
            return float(value)
        return value

    def _resolve_field_file_path(file_field):
        if not file_field:
            return None
        try:
            name = getattr(file_field, 'name', '')
            if not name:
                return None
            file_path = file_field.path
            if file_path and os.path.isfile(file_path):
                return file_path
        except (ValueError, NotImplementedError, OSError):
            return None
        return None

    def _resolve_logo_path(scheme_obj, branch_obj):
        branch_logo = getattr(branch_obj, 'logo', None) if branch_obj else None
        branch_logo_path = _resolve_field_file_path(branch_logo)
        if branch_logo_path:
            return branch_logo_path

        scheme_logo = getattr(scheme_obj, 'logo', None) if scheme_obj else None
        scheme_logo_path = _resolve_field_file_path(scheme_logo)
        if scheme_logo_path:
            return scheme_logo_path

        candidate_paths = []
        base_dir = getattr(settings, 'BASE_DIR', None)
        if base_dir:
            candidate_paths.append(Path(base_dir) / 'static' / 'images' / 'default-logo.png')
        for static_dir in getattr(settings, 'STATICFILES_DIRS', []):
            candidate_paths.append(Path(static_dir) / 'images' / 'default-logo.png')

        for candidate in candidate_paths:
            if candidate and os.path.isfile(candidate):
                return str(candidate)
        return None

    def _format_header_date(value):
        if not value:
            return 'All'
        if isinstance(value, (date, datetime)):
            return value.strftime('%Y-%m-%d')
        return str(value)

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = 'All Members Report'

    scheme_obj = selected_scheme
    branch_obj = selected_branch or (scheme_obj.branch if scheme_obj and getattr(scheme_obj, 'branch_id', None) else None)

    scheme_name = scheme_obj.name if scheme_obj else 'All Schemes'
    branch_name = branch_obj.name if branch_obj else 'All Branches'
    fsp_number = scheme_obj.fsp_number if scheme_obj and scheme_obj.fsp_number else ''

    contact_parts = []
    if scheme_obj:
        if scheme_obj.phone:
            contact_parts.append(scheme_obj.phone)
        if scheme_obj.email:
            contact_parts.append(scheme_obj.email)
    elif branch_obj:
        if branch_obj.phone:
            contact_parts.append(branch_obj.phone)
        if branch_obj.cell:
            contact_parts.append(branch_obj.cell)
    contacts_text = ' | '.join(contact_parts)

    address_parts = []
    if scheme_obj:
        address_parts = [
            part for part in (
                scheme_obj.address,
                scheme_obj.city,
                scheme_obj.province,
                scheme_obj.postal_code,
            ) if part
        ]
    elif branch_obj:
        address_parts = [
            part for part in (
                branch_obj.physical_address or branch_obj.street,
                branch_obj.town,
                branch_obj.province,
                branch_obj.postal_code,
            ) if part
        ]
    address_text = ', '.join(address_parts)

    header_lines = [
        f"Scheme Name: {scheme_name}",
        f"Branch Name: {branch_name}",
    ]
    if selected_sub_branch:
        header_lines.append(f"Sub-Branch: {selected_sub_branch}")
    header_lines.extend([
        f"Date From: {_format_header_date(date_from)} | Date To: {_format_header_date(date_to)}",
        f"FSP Number: {fsp_number}" if fsp_number else "FSP Number: -",
        f"Contacts: {contacts_text}" if contacts_text else "Contacts: -",
        f"Address: {address_text}" if address_text else "Address: -",
    ])

    worksheet.merge_cells('A1:F1')
    header_cell = worksheet['A1']
    header_cell.value = '\n'.join(header_lines)
    header_cell.alignment = Alignment(wrap_text=True, vertical='top', horizontal='left')
    header_cell.font = Font(size=10, bold=False)
    worksheet.row_dimensions[1].height = 95

    worksheet.merge_cells('G1:H1')
    logo_path = _resolve_logo_path(scheme_obj, branch_obj)
    if logo_path:
        try:
            logo_img = XLImage(logo_path)
            logo_img.width = 140
            logo_img.height = 80
            worksheet.add_image(logo_img, 'G1')
        except Exception:
            pass

    if is_scheme_facing:
        worksheet.merge_cells('A3:AG3')
        title_cell = worksheet['A3']
        title_cell.value = 'All Members Report (Scheme)'
    else:
        worksheet.merge_cells('A3:AG3')
        title_cell = worksheet['A3']
        title_cell.value = 'All Members Report'
    title_cell.fill = PatternFill(fill_type='solid', fgColor='1F4E78')
    title_cell.font = Font(bold=True, color='FFFFFF', size=12)
    title_cell.alignment = Alignment(horizontal='left', vertical='center')

    if is_scheme_facing:
        headers = [
            'Scheme', 'Branch', 'Start/Inception Date', 'Cover Date', 'Policy Number',
            'Membership Number', 'Policy Status', 'Relationship Type', 'Client Name', 'Client Surname',
            'ID Number', 'Date Of Birth', 'Passport No', 'Gender', 'Phone', 'Email Address',
            'Street Address', 'City', 'Province', 'Postal Code', 'Plan', 'Plan Code',
            'Product Type', 'Retail Rate', 'Wholesale Rate', 'Cover Amount', 'Underwriter Cover',
            'Payment Method', 'Beneficiary Names', 'Beneficiary Surname',
            'Agent Name', 'Agent Code', 'Agent Commission',
        ]
    else:
        headers = [
            'Scheme', 'Branch', 'Start/Inception Date', 'Cover Date', 'Policy Number',
            'Underwriter Membership Number', 'Policy Status', 'Relationship Type', 'Client Name', 'Client Surname',
            'ID Number', 'Date Of Birth', 'Passport No', 'Gender', 'Phone', 'Email Address',
            'Street Address', 'City', 'Province', 'Postal Code', 'Plan', 'Plan Code',
            'Product Type', 'Retail Rate', 'Cover Amount', 'Gross Underwriter Premium',
            'Underwriter Cover', 'Payment Method', 'Beneficiary Names', 'Beneficiary Surname',
            'Agent Name', 'Agent Code', 'Agent Commission',
        ]

    header_fill = PatternFill(fill_type='solid', fgColor='D9EAF7')
    header_font = Font(bold=True)
    for col_idx, header in enumerate(headers, start=1):
        cell = worksheet.cell(row=5, column=col_idx, value=header)
        cell.fill = header_fill
        cell.font = header_font

    row_idx = 6
    for policy in policies:
        member = policy.member
        scheme = policy.scheme
        branch = scheme.branch if scheme and getattr(scheme, 'branch_id', None) else None
        plan = policy.plan
        agent = policy.underwritten_by

        beneficiaries = list(policy.beneficiaries.all())
        beneficiary_names = ', '.join(
            b.first_name for b in beneficiaries if getattr(b, 'first_name', '')
        )
        beneficiary_surnames = ', '.join(
            b.last_name for b in beneficiaries if getattr(b, 'last_name', '')
        )

        scheme_label = scheme.name if scheme else ''
        branch_label = policy.member_branch or (branch.name if branch else '')
        start_or_inception = policy.start_date or policy.inception_date
        cover_date = policy.cover_date
        policy_num = policy.policy_number or policy.unique_policy_number or ''
        membership_num = policy.membership_number or ''
        uw_membership_num = policy.uw_membership_number or ''
        policy_status = policy.get_status_display() if policy.status else ''
        rates = get_plan_rate_breakdown(plan, policy)
        plan_name = plan.name if plan else ''
        plan_code = plan.insurer_plan_code if plan else ''
        product_type = plan.get_policy_type_display() if plan else ''
        retail_rate = float(rates['retail_premium'])
        wholesale_rate = float(rates['wholesale_amount'])
        cover_amount = float(rates['retail_cover'])
        gross_uw_premium = float(rates['underwriter_premium'])
        uw_cover = float(rates['underwriter_cover'])
        payment_method = policy.get_payment_method_display() if policy.payment_method else ''
        agent_name = agent.full_name if agent else ''
        agent_code = agent.code if agent else ''
        agent_commission = float(rates['agent_commission'])

        province_value = ''
        if scheme and scheme.province:
            province_value = scheme.province
        elif branch and branch.province:
            province_value = branch.province

        if is_scheme_facing:
            main_row = [
                scheme_label,
                branch_label,
                start_or_inception,
                cover_date,
                policy_num,
                membership_num,
                policy_status,
                'A Main member',
                member.first_name if member else '',
                member.last_name if member else '',
                (member.id_number or '') if member else '',
                member.date_of_birth if member else None,
                (member.passport_number or '') if member else '',
                (member.gender or '') if member else '',
                (member.phone_number or '') if member else '',
                (member.email or '') if member else '',
                (member.physical_address_line_1 or '') if member else '',
                (member.physical_address_city or '') if member else '',
                province_value,
                (member.physical_address_postal_code or '') if member else '',
                plan_name,
                plan_code,
                product_type,
                retail_rate,
                wholesale_rate,
                cover_amount,
                uw_cover,
                payment_method,
                beneficiary_names,
                beneficiary_surnames,
                agent_name,
                agent_code,
                agent_commission,
            ]
        else:
            main_row = [
                scheme_label,
                branch_label,
                start_or_inception,
                cover_date,
                policy_num,
                uw_membership_num,
                policy_status,
                'A Main member',
                member.first_name if member else '',
                member.last_name if member else '',
                (member.id_number or '') if member else '',
                member.date_of_birth if member else None,
                (member.passport_number or '') if member else '',
                (member.gender or '') if member else '',
                (member.phone_number or '') if member else '',
                (member.email or '') if member else '',
                (member.physical_address_line_1 or '') if member else '',
                (member.physical_address_city or '') if member else '',
                province_value,
                (member.physical_address_postal_code or '') if member else '',
                plan_name,
                plan_code,
                product_type,
                retail_rate,
                cover_amount,
                gross_uw_premium,
                uw_cover,
                payment_method,
                beneficiary_names,
                beneficiary_surnames,
                agent_name,
                agent_code,
                agent_commission,
            ]
        for col_idx, val in enumerate(main_row, start=1):
            worksheet.cell(row=row_idx, column=col_idx, value=_excel_safe(val))
        row_idx += 1

        deps = list(policy.dependents.all())
        if _has_member_spouse(member, deps):
            sp_age = calculate_age(member.spouse_date_of_birth)
            sp_tier = resolve_dependent_tier(plan, 'Spouse', sp_age)
            sp_retail = float(sp_tier['retail_premium']) if sp_tier else 0.0
            sp_wholesale = float(sp_tier['wholesale_rate']) if sp_tier else 0.0
            sp_cover = float(sp_tier['cover_amount']) if sp_tier else cover_amount
            sp_uw_prem = float(sp_tier['uw_premium']) if sp_tier else 0.0
            sp_uw_cov = float(sp_tier['uw_cover']) if sp_tier else uw_cover
            if is_scheme_facing:
                spouse_row = [
                    scheme_label,
                    branch_label,
                    start_or_inception,
                    cover_date,
                    policy_num,
                    membership_num,
                    policy_status,
                    'Spouse',
                    member.spouse_first_name or '',
                    member.spouse_last_name or '',
                    member.spouse_id_number or '',
                    member.spouse_date_of_birth,
                    member.spouse_passport_number or '',
                    member.spouse_gender or '',
                    member.spouse_phone_number or '',
                    member.spouse_email or '',
                    '',
                    '',
                    province_value,
                    '',
                    plan_name,
                    plan_code,
                    product_type,
                    sp_retail,
                    sp_wholesale,
                    sp_cover,
                    sp_uw_cov,
                    payment_method,
                    beneficiary_names,
                    beneficiary_surnames,
                    agent_name,
                    agent_code,
                    0.0,
                ]
            else:
                spouse_row = [
                    scheme_label,
                    branch_label,
                    start_or_inception,
                    cover_date,
                    policy_num,
                    uw_membership_num,
                    policy_status,
                    'Spouse',
                    member.spouse_first_name or '',
                    member.spouse_last_name or '',
                    member.spouse_id_number or '',
                    member.spouse_date_of_birth,
                    member.spouse_passport_number or '',
                    member.spouse_gender or '',
                    member.spouse_phone_number or '',
                    member.spouse_email or '',
                    '',
                    '',
                    province_value,
                    '',
                    plan_name,
                    plan_code,
                    product_type,
                    sp_retail,
                    sp_cover,
                    sp_uw_prem,
                    sp_uw_cov,
                    payment_method,
                    beneficiary_names,
                    beneficiary_surnames,
                    agent_name,
                    agent_code,
                    0.0,
                ]
            for col_idx, val in enumerate(spouse_row, start=1):
                worksheet.cell(row=row_idx, column=col_idx, value=_excel_safe(val))
            row_idx += 1

        for dep in deps:
            dep_age = calculate_age(dep.date_of_birth)
            dep_tier = resolve_dependent_tier(plan, dep.relationship, dep_age)
            dep_rel_low = (dep.relationship or '').strip().lower()
            dep_is_included_role = (
                'spouse' in dep_rel_low
                or 'partner' in dep_rel_low
                or 'wife' in dep_rel_low
                or 'husband' in dep_rel_low
                or ('child' in dep_rel_low and 'extended' not in dep_rel_low)
            )
            dep_retail = (
                float(dep_tier['retail_premium'])
                if dep_tier
                else (0.0 if dep_is_included_role else float(dep.premium_amount or 0))
            )
            dep_wholesale = float(dep_tier['wholesale_rate']) if dep_tier else 0.0
            dep_cover = (
                float(dep_tier['cover_amount'])
                if dep_tier
                else (float(dep.cover_amount) if dep.cover_amount else cover_amount)
            )
            dep_uw_prem = float(dep_tier['uw_premium']) if dep_tier else 0.0
            dep_uw_cov = (
                float(dep_tier['uw_cover'])
                if dep_tier
                else (float(dep.cover_amount) if dep.cover_amount else uw_cover)
            )
            if is_scheme_facing:
                dep_row = [
                    scheme_label,
                    branch_label,
                    start_or_inception,
                    cover_date,
                    policy_num,
                    membership_num,
                    policy_status,
                    dep.relationship or 'Extended',
                    dep.first_name or '',
                    dep.last_name or '',
                    dep.id_number or '',
                    dep.date_of_birth,
                    '',
                    dep.gender or '',
                    '',
                    '',
                    '',
                    '',
                    province_value,
                    '',
                    plan_name,
                    plan_code,
                    product_type,
                    dep_retail,
                    dep_wholesale,
                    dep_cover,
                    dep_uw_cov,
                    payment_method,
                    beneficiary_names,
                    beneficiary_surnames,
                    agent_name,
                    agent_code,
                    0.0,
                ]
            else:
                dep_row = [
                    scheme_label,
                    branch_label,
                    start_or_inception,
                    cover_date,
                    policy_num,
                    uw_membership_num,
                    policy_status,
                    dep.relationship or 'Extended',
                    dep.first_name or '',
                    dep.last_name or '',
                    dep.id_number or '',
                    dep.date_of_birth,
                    '',
                    dep.gender or '',
                    '',
                    '',
                    '',
                    '',
                    province_value,
                    '',
                    plan_name,
                    plan_code,
                    product_type,
                    dep_retail,
                    dep_cover,
                    dep_uw_prem,
                    dep_uw_cov,
                    payment_method,
                    beneficiary_names,
                    beneficiary_surnames,
                    agent_name,
                    agent_code,
                    0.0,
                ]
            for col_idx, val in enumerate(dep_row, start=1):
                worksheet.cell(row=row_idx, column=col_idx, value=_excel_safe(val))
            row_idx += 1

    for col_idx in range(1, len(headers) + 1):
        col_letter = get_column_letter(col_idx)
        max_length = len(str(headers[col_idx - 1]))
        for r in range(5, row_idx):
            cell_val = worksheet.cell(row=r, column=col_idx).value
            if cell_val is not None:
                max_length = max(max_length, len(str(cell_val)))
        worksheet.column_dimensions[col_letter].width = min(max_length + 2, 32)

    worksheet.freeze_panes = 'A6'

    # Sheet 2: Plan Rates & Data Quality (Col Y Validation)
    ws_dq = workbook.create_sheet(title='Plan Rates & Data Quality')
    if is_scheme_facing:
        dq_headers = [
            'Scheme', 'Policy Number', 'Base Policy', 'Policy Status', 'Relationship',
            'Full Names', 'Surname', 'Age', 'Plan', 'Waiting (m)', 'Lapse (m)',
            'Retail Rate', 'Wholesale Rate', 'Agent Comm.', 'Validation Status', 'Notes',
        ]
    else:
        dq_headers = [
            'Scheme', 'Policy Number', 'Base Policy', 'Policy Status', 'Relationship',
            'Full Names', 'Surname', 'Age', 'Underwriter', 'Plan', 'Waiting (m)', 'Lapse (m)',
            'Retail Rate', 'Wholesale Rate', 'UW Premium', 'Legacy Guard Portion', 'Net Margin %',
            'Admin Fee', 'Scheme Fee', 'Branch Fee', 'Manager Fee', 'Agent Comm.',
            'Validation Status', 'Notes',
        ]
    for col_idx, h in enumerate(dq_headers, start=1):
        c = ws_dq.cell(row=1, column=col_idx, value=h)
        c.fill = header_fill
        c.font = header_font

    dq_row_idx = 2
    for policy in policies:
        member = policy.member
        plan = policy.plan
        rates = get_plan_rate_breakdown(plan, policy)
        main_age = calculate_age(member.date_of_birth) if member else None
        dq_status, dq_notes = validate_insured_life(
            relationship='Main member',
            first_name=member.first_name if member else '',
            last_name=member.last_name if member else '',
            id_number=member.id_number if member else '',
            passport_number=member.passport_number if member else '',
            dob=member.date_of_birth if member else None,
            plan_name=plan.name if plan else '',
        )
        if is_scheme_facing:
            main_dq = [
                policy.scheme.name if policy.scheme else '',
                policy.effective_policy_number,
                policy.base_policy_number or policy.effective_policy_number,
                policy.get_status_display(),
                'Main member',
                member.first_name if member else '',
                member.last_name if member else '',
                main_age if main_age is not None else '',
                plan.name if plan else '',
                rates['waiting_period'],
                rates['lapse_period'],
                float(rates['retail_premium']),
                float(rates['wholesale_amount']),
                float(rates['agent_commission']),
                dq_status,
                dq_notes,
            ]
        else:
            main_dq = [
                policy.scheme.name if policy.scheme else '',
                policy.effective_policy_number,
                policy.base_policy_number or policy.effective_policy_number,
                policy.get_status_display(),
                'Main member',
                member.first_name if member else '',
                member.last_name if member else '',
                main_age if main_age is not None else '',
                rates['underwriter'],
                plan.name if plan else '',
                rates['waiting_period'],
                rates['lapse_period'],
                float(rates['retail_premium']),
                float(rates['wholesale_amount']),
                float(rates['underwriter_premium']),
                float(rates['legacy_guard_portion']),
                float(rates['net_margin_pct']),
                float(rates['admin_fee']),
                float(rates['scheme_fee']),
                float(rates['branch_fee']),
                float(rates['manager_fee']),
                float(rates['agent_commission']),
                dq_status,
                dq_notes,
            ]
        for col_idx, val in enumerate(main_dq, start=1):
            ws_dq.cell(row=dq_row_idx, column=col_idx, value=_excel_safe(val))
        dq_row_idx += 1

        deps = list(policy.dependents.all())
        if _has_member_spouse(member, deps):
            sp_age = calculate_age(member.spouse_date_of_birth)
            sp_tier = resolve_dependent_tier(plan, 'Spouse', sp_age)
            sp_dq_status, sp_dq_notes = validate_insured_life(
                relationship='Spouse',
                first_name=member.spouse_first_name or '',
                last_name=member.spouse_last_name or '',
                id_number=member.spouse_id_number or '',
                passport_number=member.spouse_passport_number or '',
                dob=member.spouse_date_of_birth,
                plan_name=plan.name if plan else '',
            )
            if is_scheme_facing:
                sp_dq = [
                    policy.scheme.name if policy.scheme else '',
                    policy.effective_policy_number,
                    policy.base_policy_number or policy.effective_policy_number,
                    policy.get_status_display(),
                    'Spouse',
                    member.spouse_first_name or '',
                    member.spouse_last_name or '',
                    sp_age if sp_age is not None else '',
                    plan.name if plan else '',
                    rates['waiting_period'],
                    rates['lapse_period'],
                    float(sp_tier['retail_premium']) if sp_tier else 0.0,
                    float(sp_tier['wholesale_rate']) if sp_tier else 0.0,
                    0.0,
                    sp_dq_status,
                    sp_dq_notes,
                ]
            else:
                sp_dq = [
                    policy.scheme.name if policy.scheme else '',
                    policy.effective_policy_number,
                    policy.base_policy_number or policy.effective_policy_number,
                    policy.get_status_display(),
                    'Spouse',
                    member.spouse_first_name or '',
                    member.spouse_last_name or '',
                    sp_age if sp_age is not None else '',
                    rates['underwriter'],
                    plan.name if plan else '',
                    rates['waiting_period'],
                    rates['lapse_period'],
                    float(sp_tier['retail_premium']) if sp_tier else 0.0,
                    float(sp_tier['wholesale_rate']) if sp_tier else 0.0,
                    float(sp_tier['uw_premium']) if sp_tier else 0.0,
                    0.0,
                    0.0,
                    0.0, 0.0, 0.0, 0.0, 0.0,
                    sp_dq_status,
                    sp_dq_notes,
                ]
            for col_idx, val in enumerate(sp_dq, start=1):
                ws_dq.cell(row=dq_row_idx, column=col_idx, value=_excel_safe(val))
            dq_row_idx += 1

        for dep in deps:
            dep_age = calculate_age(dep.date_of_birth)
            dep_tier = resolve_dependent_tier(plan, dep.relationship, dep_age)
            dep_dq_status, dep_dq_notes = validate_insured_life(
                relationship=dep.relationship,
                first_name=dep.first_name,
                last_name=dep.last_name,
                id_number=dep.id_number,
                dob=dep.date_of_birth,
                plan_name=plan.name if plan else '',
            )
            if is_scheme_facing:
                dep_dq = [
                    policy.scheme.name if policy.scheme else '',
                    policy.effective_policy_number,
                    policy.base_policy_number or policy.effective_policy_number,
                    policy.get_status_display(),
                    dep.relationship,
                    dep.first_name,
                    dep.last_name,
                    dep_age if dep_age is not None else '',
                    plan.name if plan else '',
                    rates['waiting_period'],
                    rates['lapse_period'],
                    float(dep_tier['retail_premium']) if dep_tier else 0.0,
                    float(dep_tier['wholesale_rate']) if dep_tier else 0.0,
                    0.0,
                    dep_dq_status,
                    dep_dq_notes,
                ]
            else:
                dep_dq = [
                    policy.scheme.name if policy.scheme else '',
                    policy.effective_policy_number,
                    policy.base_policy_number or policy.effective_policy_number,
                    policy.get_status_display(),
                    dep.relationship,
                    dep.first_name,
                    dep.last_name,
                    dep_age if dep_age is not None else '',
                    rates['underwriter'],
                    plan.name if plan else '',
                    rates['waiting_period'],
                    rates['lapse_period'],
                    float(dep_tier['retail_premium']) if dep_tier else 0.0,
                    float(dep_tier['wholesale_rate']) if dep_tier else 0.0,
                    float(dep_tier['uw_premium']) if dep_tier else 0.0,
                    0.0,
                    0.0,
                    0.0, 0.0, 0.0, 0.0, 0.0,
                    dep_dq_status,
                    dep_dq_notes,
                ]
            for col_idx, val in enumerate(dep_dq, start=1):
                ws_dq.cell(row=dq_row_idx, column=col_idx, value=_excel_safe(val))
            dq_row_idx += 1

    for col_idx in range(1, len(dq_headers) + 1):
        col_letter = get_column_letter(col_idx)
        max_length = len(str(dq_headers[col_idx - 1]))
        for r in range(1, dq_row_idx):
            cell_val = ws_dq.cell(row=r, column=col_idx).value
            if cell_val is not None:
                max_length = max(max_length, len(str(cell_val)))
        ws_dq.column_dimensions[col_letter].width = min(max_length + 2, 32)

    ws_dq.freeze_panes = 'A2'
    return workbook


def build_lggs_schedule_workbook(policies):
    """
    Build the 25-column LGGS Master Policy Schedule Excel workbook
    (Scheme Name -> Underwriter Cover -> Underwriter Premium -> Notes validation).
    """
    headers = [
        'Scheme Name', 'Member Branch', 'Policy Number', 'Inception Date', 'Start Date',
        'Cover Date', 'Relationship Type', 'Surname', 'Full Names', 'Date Of Birth',
        'ID Number', 'Passport', 'Age', 'Gender', 'Address 1', 'Address 2', 'Address 3',
        'Address 4', 'Area Code', 'Policy Status', 'Cellphone', 'Plan Name',
        'Underwriter Cover', 'Underwriter Premium', 'Notes',
    ]
    rows = []
    for policy in policies:
        member = policy.member
        plan = policy.plan
        scheme = policy.scheme
        rates = get_plan_rate_breakdown(plan, policy)
        insurer_plan_name = plan.insurer_plan_name if plan else ''
        main_age = calculate_age(member.date_of_birth) if member else ''
        _, dq_notes = validate_insured_life(
            relationship='Main member',
            first_name=member.first_name if member else '',
            last_name=member.last_name if member else '',
            id_number=member.id_number if member else '',
            passport_number=member.passport_number if member else '',
            dob=member.date_of_birth if member else None,
            plan_name=insurer_plan_name,
        )
        province_val = ''
        if scheme and scheme.province:
            province_val = scheme.province
        elif scheme and scheme.branch_id and scheme.branch.province:
            province_val = scheme.branch.province

        rows.append([
            scheme.name if scheme else '',
            policy.member_branch or (scheme.branch.name if scheme and scheme.branch_id else ''),
            policy.effective_policy_number,
            policy.inception_date.isoformat() if policy.inception_date else '',
            policy.start_date.isoformat() if policy.start_date else '',
            policy.cover_date.isoformat() if policy.cover_date else '',
            'Main member',
            member.last_name if member else '',
            member.first_name if member else '',
            member.date_of_birth.isoformat() if member and member.date_of_birth else '',
            (member.id_number or '') if member else '',
            (member.passport_number or '') if member else '',
            main_age if main_age is not None else '',
            (member.gender or '') if member else '',
            (member.physical_address_line_1 or '') if member else '',
            (member.physical_address_line_2 or '') if member else '',
            (member.physical_address_city or '') if member else '',
            province_val,
            (member.physical_address_postal_code or '') if member else '',
            policy.get_status_display(),
            (member.phone_number or '') if member else '',
            insurer_plan_name,
            float(rates['underwriter_cover']),
            float(rates['underwriter_premium']),
            dq_notes,
        ])

        deps = list(policy.dependents.all())
        if _has_member_spouse(member, deps):
            sp_age = calculate_age(member.spouse_date_of_birth)
            sp_tier = resolve_dependent_tier(plan, 'Spouse', sp_age)
            _, sp_notes = validate_insured_life(
                relationship='Spouse',
                first_name=member.spouse_first_name or '',
                last_name=member.spouse_last_name or '',
                id_number=member.spouse_id_number or '',
                passport_number=member.spouse_passport_number or '',
                dob=member.spouse_date_of_birth,
                plan_name=plan.name if plan else '',
            )
            rows.append([
                scheme.name if scheme else '',
                policy.member_branch or (scheme.branch.name if scheme and scheme.branch_id else ''),
                policy.effective_policy_number,
                policy.inception_date.isoformat() if policy.inception_date else '',
                policy.start_date.isoformat() if policy.start_date else '',
                policy.cover_date.isoformat() if policy.cover_date else '',
                'Spouse',
                member.spouse_last_name or '',
                member.spouse_first_name or '',
                member.spouse_date_of_birth.isoformat() if member.spouse_date_of_birth else '',
                member.spouse_id_number or '',
                member.spouse_passport_number or '',
                sp_age if sp_age is not None else '',
                member.spouse_gender or '',
                '', '', '', '', '',
                policy.get_status_display(),
                member.spouse_phone_number or '',
                insurer_plan_name,
                float(sp_tier['uw_cover']) if (sp_tier and sp_tier.get('uw_cover')) else float(rates['underwriter_cover']),
                float(sp_tier['uw_premium']) if sp_tier else 0.0,
                sp_notes,
            ])

        for dep in deps:
            dep_age = calculate_age(dep.date_of_birth)
            dep_tier = resolve_dependent_tier(plan, dep.relationship, dep_age)
            _, dep_notes = validate_insured_life(
                relationship=dep.relationship,
                first_name=dep.first_name,
                last_name=dep.last_name,
                id_number=dep.id_number,
                dob=dep.date_of_birth,
                plan_name=plan.name if plan else '',
            )
            rows.append([
                scheme.name if scheme else '',
                policy.member_branch or (scheme.branch.name if scheme and scheme.branch_id else ''),
                policy.effective_policy_number,
                policy.inception_date.isoformat() if policy.inception_date else '',
                policy.start_date.isoformat() if policy.start_date else '',
                policy.cover_date.isoformat() if policy.cover_date else '',
                dep.relationship,
                dep.last_name,
                dep.first_name,
                dep.date_of_birth.isoformat() if dep.date_of_birth else '',
                dep.id_number or '',
                '',
                dep_age if dep_age is not None else '',
                dep.gender or '',
                '', '', '', '', '',
                policy.get_status_display(),
                '',
                insurer_plan_name,
                float(dep_tier['uw_cover']) if (dep_tier and dep_tier.get('uw_cover')) else float(rates['underwriter_cover']),
                float(dep_tier['uw_premium']) if dep_tier else 0.0,
                dep_notes,
            ])

    return build_report_workbook('LGGS Master Policy Schedule', headers, rows)


def export_payment_allocation_report(allocations, cover_month, report_version):
    if report_version == 'scheme':
        headers = [
            'Paid Date', 'Cover Month', 'Scheme', 'Policy Number', 'Client Name', 'Product', 'Payment Method',
            'Allocated Amount', 'Retail Rate', 'Wholesale Amount', 'Agent Commission', 'Agent Name', 'Agent Code'
        ]
        rows = [
            [
                allocation.payment.date.isoformat(),
                allocation.coverage_month.strftime('%Y-%m'),
                allocation.scheme.name if allocation.scheme else '',
                allocation.policy.policy_number,
                f"{allocation.member.first_name} {allocation.member.last_name}",
                allocation.product_name or (allocation.plan.name if allocation.plan else ''),
                allocation.payment.get_payment_method_display(),
                float(allocation.allocated_amount),
                float(allocation.retail_premium),
                float(allocation.wholesale_amount),
                float(allocation.agent_commission),
                allocation.agent_name,
                allocation.agent_code,
            ]
            for allocation in allocations
        ]
    else:
        headers = [
            'Paid Date', 'Cover Month', 'Scheme', 'Policy Number', 'Client Name', 'Product', 'Payment Method',
            'Allocated Amount', 'Retail Rate', 'Underwriter Premium', 'Admin Fee', 'Scheme Fee', 'Branch Fee',
            'Manager Fee', 'Cash Payout', 'Loyalty Programme', 'Other Fees', 'Agent Commission', 'Agent Name', 'Agent Code'
        ]
        rows = [
            [
                allocation.payment.date.isoformat(),
                allocation.coverage_month.strftime('%Y-%m'),
                allocation.scheme.name if allocation.scheme else '',
                allocation.policy.policy_number,
                f"{allocation.member.first_name} {allocation.member.last_name}",
                allocation.product_name or (allocation.plan.name if allocation.plan else ''),
                allocation.payment.get_payment_method_display(),
                float(allocation.allocated_amount),
                float(allocation.retail_premium),
                float(allocation.underwriter_premium),
                float(allocation.admin_fee),
                float(allocation.scheme_fee),
                float(allocation.branch_fee),
                float(allocation.manager_fee),
                float(allocation.cash_payout),
                float(allocation.loyalty_programme),
                float(allocation.other_fees),
                float(allocation.agent_commission),
                allocation.agent_name,
                allocation.agent_code,
            ]
            for allocation in allocations
        ]

    workbook = build_report_workbook(
        f"Payment Allocation Report {cover_month.strftime('%B %Y')} ({report_version.title()})",
        headers,
        rows,
    )
    return workbook_response(workbook, f'payment-allocation-{cover_month.strftime("%Y-%m")}-{report_version}.xlsx')


def build_payment_allocation_dataset(allocations, cover_month, report_version):
    title = f"Payment Allocation Report {cover_month.strftime('%B %Y')} ({report_version.title()})"
    if report_version == 'scheme':
        headers = [
            'Paid Date', 'Cover Month', 'Scheme', 'Sub-Branch', 'Policy Number', 'Client Name', 'Product', 'Payment Method',
            'Allocated Amount', 'Retail Rate', 'Wholesale Amount', 'Agent Commission', 'Agent Name', 'Agent Code'
        ]
        rows = [
            [
                allocation.payment.date.isoformat(),
                allocation.coverage_month.strftime('%Y-%m'),
                allocation.scheme.name if allocation.scheme else '',
                (allocation.policy.member_branch or '') if allocation.policy_id else '',
                allocation.policy.policy_number,
                f"{allocation.member.first_name} {allocation.member.last_name}",
                allocation.product_name or (allocation.plan.name if allocation.plan else ''),
                allocation.payment.get_payment_method_display(),
                float(allocation.allocated_amount),
                float(allocation.retail_premium),
                float(allocation.wholesale_amount),
                float(allocation.agent_commission),
                allocation.agent_name,
                allocation.agent_code,
            ] for allocation in allocations
        ]
    else:
        headers = [
            'Paid Date', 'Cover Month', 'Scheme', 'Sub-Branch', 'Underwriter', 'Policy Number', 'Client Name', 'Product', 'Payment Method',
            'Allocated Amount', 'Retail Rate', 'Underwriter Premium', 'Admin Fee', 'Scheme Fee', 'Branch Fee',
            'Manager Fee', 'Cash Payout', 'Loyalty Programme', 'Service Fee', 'Other Fees',
            'Wholesale Total', 'Legacy Guard Portion', 'Net Margin %', 'Agent Commission', 'Agent Name', 'Agent Code'
        ]
        rows = [
            [
                allocation.payment.date.isoformat(),
                allocation.coverage_month.strftime('%Y-%m'),
                allocation.scheme.name if allocation.scheme else '',
                (allocation.policy.member_branch or '') if allocation.policy_id else '',
                allocation.underwriter_name or (allocation.plan.underwriter if allocation.plan else ''),
                allocation.policy.policy_number,
                f"{allocation.member.first_name} {allocation.member.last_name}",
                allocation.product_name or (allocation.plan.name if allocation.plan else ''),
                allocation.payment.get_payment_method_display(),
                float(allocation.allocated_amount),
                float(allocation.retail_premium),
                float(allocation.underwriter_premium),
                float(allocation.admin_fee),
                float(allocation.scheme_fee),
                float(allocation.branch_fee),
                float(allocation.manager_fee),
                float(allocation.cash_payout),
                float(allocation.loyalty_programme),
                float(allocation.service_fee),
                float(allocation.other_fees),
                float(allocation.wholesale_amount),
                float(allocation.legacy_guard_portion),
                float(allocation.net_margin_pct),
                float(allocation.agent_commission),
                allocation.agent_name,
                allocation.agent_code,
            ] for allocation in allocations
        ]
    return title, headers, rows


def build_amendments_dataset(entries):
    headers = [
        'Date', 'Source', 'Scheme', 'Sub-Branch', 'Policy Number', 'UW Policy No.', 'Membership Number', 'Client', 'Entity',
        'Amendment', 'Old Value', 'New Value', 'Changed By', 'Reference', 'Reason / Notes'
    ]
    rows = [
        [
            entry['date'], entry['source'], entry['scheme'], entry.get('sub_branch', ''), entry['policy_number'], entry.get('uw_policy_number', ''),
            entry['membership_number'], entry['client'], entry['entity'], entry['field'], entry['old_value'],
            entry['new_value'], entry['changed_by'], entry['reference'], entry['notes']
        ] for entry in entries
    ]
    return 'Amendments Report', headers, rows


AMENDMENT_FIELD_LABELS = {
    'plan_upgrade': 'Plan Upgraded / Amended',
    'spouse_added': 'Spouse Added',
    'spouse_updated': 'Spouse Updated',
    'spouse_removed': 'Spouse Removed',
    'dependent_added': 'Dependent Added',
    'dependent_updated': 'Dependent Updated',
    'dependent_removed': 'Dependent Removed',
    'beneficiary_added': 'Beneficiary Added',
    'beneficiary_updated': 'Beneficiary Updated',
    'beneficiary_removed': 'Beneficiary Removed',
    'member_title': 'Member Title',
    'member_first_name': 'Member First Name',
    'member_last_name': 'Member Surname',
    'member_id_number': 'Member SA ID Number',
    'member_passport_number': 'Member Passport Number',
    'member_gender': 'Member Gender',
    'member_date_of_birth': 'Member Date of Birth',
    'member_phone_number': 'Member Cell Number',
    'member_whatsapp_number': 'Member WhatsApp Number',
    'member_email': 'Member Email',
    'member_marital_status': 'Member Marital Status',
    'member_nationality': 'Member Nationality',
    'member_country_of_birth': 'Member Country of Birth',
    'member_country_of_residence': 'Member Country of Residence',
    'member_address': 'Member Physical Address',
    'payment_method': 'Payment Method',
    'payment_bank': 'Payment Bank',
    'payment_branch_code': 'Payment Branch Code',
    'payment_account_holder_name': 'Account Holder Name',
    'payment_account_number': 'Bank Account Number',
    'payment_debit_instruction_day': 'Debit Order Day',
    'payment_eft_agreed': 'EFT Agreement',
    'referring_agent': 'Referring Agent',
    'underwriter_policy_number': 'Underwriter Policy No.',
    'status': 'Policy Status',
    'cover_date': 'Cover Date',
    'inception_date': 'Inception Date',
    'start_date': 'Start Date',
}


def collect_amendment_entries(filter_scheme='', filter_branch='', filter_sub_branch='', start_date='', end_date='', source='', search_term=''):
    entries = []

    import_logs = PolicyAmendmentRowLog.objects.filter(status='success').exclude(changes={}).select_related(
        'import_batch', 'import_batch__uploaded_by'
    ).order_by('-import_batch__uploaded_at', '-row_number')
    if start_date:
        import_logs = import_logs.filter(import_batch__uploaded_at__date__gte=start_date)
    if end_date:
        import_logs = import_logs.filter(import_batch__uploaded_at__date__lte=end_date)

    for log in import_logs:
        policy = Policy.objects.select_related('member', 'scheme').filter(
            Q(membership_number=log.membership_number) | Q(policy_number=log.membership_number)
        ).first()
        if filter_scheme and (not policy or str(policy.scheme_id) != str(filter_scheme)):
            continue
        if filter_branch and (not policy or str(policy.scheme.branch_id if policy and policy.scheme_id else '') != str(filter_branch)):
            continue
        if filter_sub_branch and (not policy or (policy.member_branch or '').strip().lower() != filter_sub_branch.lower()):
            continue
        if source and source != 'import':
            continue
        raw_changes = log.changes or {}
        meta = raw_changes.get('__meta__') if isinstance(raw_changes.get('__meta__'), dict) else {}
        note_parts = []
        if meta.get('effective_date'):
            note_parts.append(f"Effective: {meta['effective_date']}")
        if meta.get('reason'):
            note_parts.append(str(meta['reason']))
        notes_text = ' | '.join(note_parts)

        for field_name, values in raw_changes.items():
            if field_name == '__meta__':
                continue
            old_value, new_value = (values + ['', ''])[:2] if isinstance(values, list) else ('', values)
            client_name = f"{policy.member.first_name} {policy.member.last_name}" if policy and policy.member_id else ''
            if search_term:
                haystack = ' '.join([
                    log.membership_number or '',
                    policy.policy_number if policy else '',
                    policy.underwriter_policy_number if policy else '',
                    client_name,
                    field_name,
                    AMENDMENT_FIELD_LABELS.get(field_name, field_name),
                    notes_text,
                ]).lower()
                if search_term.lower() not in haystack:
                    continue
            entries.append({
                'date': log.import_batch.uploaded_at.strftime('%Y-%m-%d %H:%M'),
                'source': 'Import Amendment',
                'scheme': policy.scheme.name if policy and policy.scheme else '',
                'sub_branch': policy.member_branch if policy else '',
                'policy_number': policy.policy_number if policy else '',
                'uw_policy_number': policy.underwriter_policy_number if policy else '',
                'membership_number': log.membership_number,
                'client': client_name,
                'entity': 'Policy',
                'field': AMENDMENT_FIELD_LABELS.get(field_name, field_name),
                'old_value': old_value,
                'new_value': new_value,
                'changed_by': log.import_batch.uploaded_by.username if log.import_batch.uploaded_by else 'system',
                'reference': f'AMEND-{log.import_batch_id}-ROW-{log.row_number}',
                'notes': notes_text,
            })

    policy_ct = ContentType.objects.get_for_model(Policy)
    member_ct = ContentType.objects.get(app_label='members', model='member')
    audit_logs = AuditLog.objects.select_related('user', 'content_type').filter(
        action='update',
        content_type__in=[policy_ct, member_ct],
    ).order_by('-timestamp')
    if start_date:
        audit_logs = audit_logs.filter(timestamp__date__gte=start_date)
    if end_date:
        audit_logs = audit_logs.filter(timestamp__date__lte=end_date)

    for log in audit_logs:
        if source and source != 'audit':
            continue
        obj = log.content_object
        policy = obj if isinstance(obj, Policy) else None
        if obj is not None and not policy and hasattr(obj, 'policies'):
            policy = obj.policies.select_related('scheme', 'member').order_by('-created_at', '-id').first()
        if filter_scheme and (not policy or str(policy.scheme_id) != str(filter_scheme)):
            continue
        if filter_branch and (not policy or str(policy.scheme.branch_id if policy and policy.scheme_id else '') != str(filter_branch)):
            continue
        if filter_sub_branch and (not policy or (policy.member_branch or '').strip().lower() != filter_sub_branch.lower()):
            continue
        data = log.data or {}
        client_name = f"{policy.member.first_name} {policy.member.last_name}" if policy and policy.member_id else log.object_repr
        if search_term:
            haystack = ' '.join([
                policy.policy_number if policy else '',
                policy.membership_number if policy else '',
                client_name,
                data.get('field', ''),
                log.object_repr or '',
            ]).lower()
            if search_term.lower() not in haystack:
                continue
        raw_field = data.get('field', 'Record updated')
        entries.append({
            'date': log.timestamp.strftime('%Y-%m-%d %H:%M'),
            'source': 'Audit Update',
            'scheme': policy.scheme.name if policy and policy.scheme else '',
            'sub_branch': policy.member_branch if policy else '',
            'policy_number': policy.policy_number if policy else '',
            'uw_policy_number': policy.underwriter_policy_number if policy else '',
            'membership_number': policy.membership_number if policy else '',
            'client': client_name,
            'entity': log.content_type.model.title(),
            'field': AMENDMENT_FIELD_LABELS.get(raw_field, raw_field),
            'old_value': data.get('old_value', ''),
            'new_value': data.get('new_value', ''),
            'changed_by': log.username,
            'reference': f'AUDIT-{log.id}',
            'notes': data.get('reason', '') or data.get('details', ''),
        })

    entries.sort(key=lambda item: item['date'], reverse=True)
    return entries


def require_all_members_access(user, report_version='scheme'):
    if not can_view_all_members_report(user, report_version):
        raise PermissionDenied('You do not have access to this all members report version.')


def require_payment_allocation_access(user, report_version):
    if not can_view_payment_allocation_report(user, report_version):
        raise PermissionDenied('You do not have access to this payment allocation report version.')


def require_amendments_access(user):
    if not can_view_amendments_report(user):
        raise PermissionDenied('You do not have access to the amendments report.')


def require_bordereau_access(user):
    if not can_view_bordereau_report(user):
        raise PermissionDenied('You do not have access to the insurer bordereau report.')


def require_reconciliation_access(user):
    if not can_view_reconciliation_report(user):
        raise PermissionDenied('You do not have access to the profit & reconciliation summary.')


def get_available_underwriters(user):
    plans_qs = filter_by_user_scope(Plan.objects.all(), user, Plan)
    seen = {}
    for own_uw, master_uw in plans_qs.values_list('underwriter', 'master_plan__underwriter'):
        for raw in (master_uw, own_uw):
            clean = (raw or '').strip()
            if clean and clean.lower() not in seen:
                seen[clean.lower()] = clean
    return sorted(seen.values(), key=str.lower)


def get_available_sub_branches(user, filter_scheme='', filter_branch=''):
    schemes_qs = filter_by_user_scope(Scheme.objects.all(), user, Scheme)
    policies_qs = filter_by_user_scope(Policy.objects.all(), user, Policy)
    if filter_scheme:
        schemes_qs = schemes_qs.filter(pk=filter_scheme)
        policies_qs = policies_qs.filter(scheme_id=filter_scheme)
    if filter_branch:
        schemes_qs = schemes_qs.filter(branch_id=filter_branch)
        policies_qs = policies_qs.filter(scheme__branch_id=filter_branch)

    seen = {}
    for name in SchemeSubBranch.objects.filter(scheme__in=schemes_qs, is_active=True).values_list('name', flat=True):
        clean = (name or '').strip()
        if clean and clean.lower() not in seen:
            seen[clean.lower()] = clean
    for name in policies_qs.exclude(member_branch='').values_list('member_branch', flat=True).distinct():
        clean = (name or '').strip()
        if clean and clean.lower() not in seen:
            seen[clean.lower()] = clean
    return sorted(seen.values(), key=str.lower)


def get_available_report_options(user):
    options = []

    if can_view_all_members_report(user, 'branch'):
        options.append({
            'key': 'all_members',
            'label': 'All Members Report: Branch',
            'description': 'Branch-facing member and policy schedule with plan rates, underwriter premiums, fees, margins, and data-quality validation.',
        })
    if can_view_all_members_report(user, 'scheme'):
        options.append({
            'key': 'all_members_scheme',
            'label': 'All Members Report: Scheme',
            'description': 'Scheme-facing member and policy schedule with retail and wholesale rates only.',
        })
    if can_view_payment_allocation_report(user, 'admin'):
        options.append({
            'key': 'payment_admin',
            'label': 'Payment Report: Admin',
            'description': 'Administrator and branch payment allocation cash-up with full fee & margin breakdown.',
        })
    if can_view_payment_allocation_report(user, 'scheme'):
        options.append({
            'key': 'payment_scheme',
            'label': 'Payment Report: Scheme',
            'description': 'Scheme-facing payment allocation summary.',
        })
    if can_view_bordereau_report(user):
        options.append({
            'key': 'insurer_bordereau',
            'label': 'Insurer Bordereau',
            'description': 'Monthly insurer-facing paid-policy bordereau with automatic sub-policy expansion and underwriter payable summary.',
        })
    if can_view_reconciliation_report(user):
        options.append({
            'key': 'reconciliation_summary',
            'label': 'Profit & Reconciliation Summary',
            'description': 'Executive KPIs, scheme-by-scheme paid vs. potential premiums, net margin %, and unmatched policy checks.',
        })
    if can_view_amendments_report(user):
        options.append({
            'key': 'amendments',
            'label': 'Amendments Report',
            'description': 'Policy changes from imports and audited updates.',
        })

    return options


def build_report_redirect(report_key, request):
    if report_key == 'all_members':
        params = {
            'branch': request.GET.get('branch', '').strip(),
            'sub_branch': request.GET.get('sub_branch', '').strip(),
            'scheme': request.GET.get('scheme', '').strip(),
            'agent': request.GET.get('agent', '').strip(),
            'underwriter': request.GET.get('underwriter', '').strip(),
            'status': request.GET.get('status', '').strip(),
            'search': request.GET.get('search', '').strip(),
            'version': 'branch',
        }
        base_url = reverse('reports:all_members_report')
    elif report_key == 'all_members_scheme':
        params = {
            'branch': request.GET.get('branch', '').strip(),
            'sub_branch': request.GET.get('sub_branch', '').strip(),
            'scheme': request.GET.get('scheme', '').strip(),
            'agent': request.GET.get('agent', '').strip(),
            'status': request.GET.get('status', '').strip(),
            'search': request.GET.get('search', '').strip(),
            'version': 'scheme',
        }
        if can_view_all_members_report(request.user, 'branch'):
            params['underwriter'] = request.GET.get('underwriter', '').strip()
        base_url = reverse('reports:all_members_report')
    elif report_key == 'payment_admin':
        params = {
            'branch': request.GET.get('branch', '').strip(),
            'sub_branch': request.GET.get('sub_branch', '').strip(),
            'scheme': request.GET.get('scheme', '').strip(),
            'agent': request.GET.get('agent', '').strip(),
            'underwriter': request.GET.get('underwriter', '').strip(),
            'search': request.GET.get('search', '').strip(),
            'cover_month': request.GET.get('cover_month', '').strip(),
            'version': 'admin',
        }
        base_url = reverse('reports:payment_allocation_report')
    elif report_key == 'payment_scheme':
        params = {
            'branch': request.GET.get('branch', '').strip(),
            'sub_branch': request.GET.get('sub_branch', '').strip(),
            'scheme': request.GET.get('scheme', '').strip(),
            'agent': request.GET.get('agent', '').strip(),
            'search': request.GET.get('search', '').strip(),
            'cover_month': request.GET.get('cover_month', '').strip(),
            'version': 'scheme',
        }
        if can_view_payment_allocation_report(request.user, 'admin'):
            params['underwriter'] = request.GET.get('underwriter', '').strip()
        base_url = reverse('reports:payment_allocation_report')
    elif report_key == 'insurer_bordereau':
        params = {
            'branch': request.GET.get('branch', '').strip(),
            'sub_branch': request.GET.get('sub_branch', '').strip(),
            'scheme': request.GET.get('scheme', '').strip(),
            'underwriter': request.GET.get('underwriter', '').strip(),
            'search': request.GET.get('search', '').strip(),
            'cover_month': request.GET.get('cover_month', '').strip(),
        }
        base_url = reverse('reports:insurer_bordereau_report')
    elif report_key == 'reconciliation_summary':
        params = {
            'branch': request.GET.get('branch', '').strip(),
            'scheme': request.GET.get('scheme', '').strip(),
            'underwriter': request.GET.get('underwriter', '').strip(),
            'cover_month': request.GET.get('cover_month', '').strip(),
        }
        base_url = reverse('reports:reconciliation_summary_report')
    elif report_key == 'amendments':
        params = {
            'branch': request.GET.get('branch', '').strip(),
            'sub_branch': request.GET.get('sub_branch', '').strip(),
            'scheme': request.GET.get('scheme', '').strip(),
            'search': request.GET.get('search', '').strip(),
            'start_date': request.GET.get('start_date', '').strip(),
            'end_date': request.GET.get('end_date', '').strip(),
            'source': request.GET.get('source', '').strip(),
        }
        base_url = reverse('reports:amendments_report')
    else:
        return None

    export_format = request.GET.get('export', '').strip().lower()
    allowed_exports = {'excel', 'lggs_excel', 'csv', 'pdf'} if report_key == 'all_members' else {'excel', 'csv', 'pdf'}
    if export_format == 'lggs_excel' and report_key != 'all_members':
        export_format = 'excel'
    if export_format in allowed_exports:
        params['export'] = export_format

    cleaned_params = {key: value for key, value in params.items() if value not in ('', None)}
    return f"{base_url}?{urlencode(cleaned_params)}" if cleaned_params else base_url


def build_hub_url(report_key, params):
    cleaned_params = {'report': report_key}
    cleaned_params.update({key: value for key, value in params.items() if value not in ('', None)})
    query_string = urlencode(cleaned_params)
    base_url = reverse('reports:report_hub')
    return f"{base_url}?{query_string}" if query_string else base_url


@login_required
def all_members_report(request):
    requested_version = request.GET.get('version', '').strip().lower()
    if requested_version in ('branch', 'scheme'):
        report_version = requested_version
    elif can_view_all_members_report(request.user, 'branch'):
        report_version = 'branch'
    else:
        report_version = 'scheme'
    require_all_members_access(request.user, report_version)
    schemes = filter_by_user_scope(Scheme.objects.select_related('branch').order_by('name'), request.user, Scheme)
    branches = get_user_branches(request.user).order_by('name')
    agents = filter_by_user_scope(Agent.objects.select_related('scheme').order_by('full_name'), request.user, Agent)
    underwriters = get_available_underwriters(request.user) if report_version != 'scheme' else []
    filter_scheme = request.GET.get('scheme', '').strip()
    filter_branch = request.GET.get('branch', '').strip()
    filter_sub_branch = request.GET.get('sub_branch', '').strip()
    sub_branches = get_available_sub_branches(request.user, filter_scheme=filter_scheme, filter_branch=filter_branch)
    filter_agent = request.GET.get('agent', '').strip()
    can_filter_underwriter = can_view_all_members_report(request.user, 'branch')
    filter_underwriter = request.GET.get('underwriter', '').strip() if can_filter_underwriter else ''
    filter_status = request.GET.get('status', '').strip()
    filter_dq = request.GET.get('dq', '').strip()
    search_term = request.GET.get('search', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()

    selected_scheme = schemes.filter(pk=filter_scheme).first() if filter_scheme else None
    selected_branch = branches.filter(pk=filter_branch).first() if filter_branch else None

    policies = filter_by_user_scope(
        Policy.objects.select_related(
            'member', 'scheme', 'scheme__branch', 'plan', 'plan__master_plan', 'underwritten_by'
        ).annotate(
            dependents_count=Count('dependents', distinct=True),
            beneficiaries_count=Count('beneficiaries', distinct=True),
        ),
        request.user,
        Policy,
    )
    if filter_branch:
        policies = policies.filter(scheme__branch_id=filter_branch)
    if filter_sub_branch:
        policies = policies.filter(member_branch__iexact=filter_sub_branch)
    if filter_agent:
        policies = policies.filter(underwritten_by_id=filter_agent)
    if date_from:
        try:
            parsed_date_from = datetime.strptime(date_from, '%Y-%m-%d').date()
            policies = policies.filter(start_date__gte=parsed_date_from)
        except ValueError:
            pass
    if date_to:
        try:
            parsed_date_to = datetime.strptime(date_to, '%Y-%m-%d').date()
            policies = policies.filter(start_date__lte=parsed_date_to)
        except ValueError:
            pass
    if search_term:
        policies = policies.filter(
            Q(member__first_name__icontains=search_term)
            | Q(member__last_name__icontains=search_term)
            | Q(policy_number__icontains=search_term)
            | Q(unique_policy_number__icontains=search_term)
            | Q(membership_number__icontains=search_term)
        )
    policies = apply_policy_filters(policies, filter_scheme, filter_status, filter_underwriter).order_by(
        'scheme__name', 'member__last_name', 'member__first_name'
    )

    export_format = request.GET.get('export')
    if export_format:
        export_policies = policies.prefetch_related(
            'dependents', 'beneficiaries', 'plan__tiers', 'plan__plan_tiers'
        )
        if export_format == 'excel':
            workbook = build_all_members_workbook(
                export_policies,
                selected_scheme=selected_scheme,
                selected_branch=selected_branch,
                selected_sub_branch=filter_sub_branch or None,
                date_from=date_from or None,
                date_to=date_to or None,
                report_version=report_version,
            )
            filename = 'all-members-report-scheme.xlsx' if report_version == 'scheme' else 'all-members-report.xlsx'
            return workbook_response(workbook, filename)
        if export_format == 'lggs_excel':
            require_all_members_access(request.user, 'branch')
            workbook = build_lggs_schedule_workbook(export_policies)
            return workbook_response(workbook, 'lggs-master-policy-schedule.xlsx')
        title, headers, rows = build_all_members_dataset(export_policies, report_version=report_version)
        suffix = '-scheme' if report_version == 'scheme' else ''
        if export_format == 'csv':
            return csv_response(headers, rows, f'all-members-report{suffix}.csv')
        if export_format == 'pdf':
            return pdf_response(title, headers, rows, f'all-members-report{suffix}.pdf')

    show_policies = request.GET.get('show_policies', '').strip() == '1'
    total_policies_count = policies.count()
    zero = Decimal('0.00')
    book_summary = {
        'total_policies': 0,
        'total_lives': 0,
        'potential_retail': zero,
        'potential_wholesale': zero,
        'potential_uw': zero,
        'potential_lg_portion': zero,
        'dq_ok': 0,
        'dq_issues': 0,
        'dq_deferred': False,
    }
    policies_deferred = False
    policies_truncated = False
    filtered_policies = []

    if not show_policies and not filter_dq and total_policies_count > 200:
        # Fast scalar summary avoids decrypting thousands of PII rows when rendering the HTML overview.
        policies_deferred = True
        book_summary['dq_deferred'] = True
        policy_rows = list(
            policies.values(
                'id', 'plan_id', 'premium_amount', 'cover_amount', 'member__spouse_first_name'
            )
        )
        plan_ids = {r['plan_id'] for r in policy_rows if r['plan_id']}
        plans_by_id = (
            {pl.pk: pl for pl in Plan.objects.select_related('master_plan').filter(pk__in=plan_ids)}
            if plan_ids
            else {}
        )
        plan_rates_cache = {}
        for pid, pl in plans_by_id.items():
            if (pl.premium or pl.main_premium) and pl.main_cover:
                plan_rates_cache[pid] = get_plan_rate_breakdown(pl)

        dep_total = Dependent.objects.filter(policy__in=policies.values('pk')).count() if policy_rows else 0
        spouse_total = sum(1 for r in policy_rows if (r['member__spouse_first_name'] or '').strip())
        book_summary['total_policies'] = len(policy_rows)
        book_summary['total_lives'] = len(policy_rows) + dep_total + spouse_total
        for r in policy_rows:
            pid = r['plan_id']
            if pid in plan_rates_cache:
                rate_info = plan_rates_cache[pid]
            else:
                rate_info = get_plan_rate_breakdown(
                    plans_by_id.get(pid),
                    SimpleNamespace(premium_amount=r['premium_amount'], cover_amount=r['cover_amount']),
                )
            book_summary['potential_retail'] += rate_info['retail_premium']
            book_summary['potential_wholesale'] += rate_info['wholesale_amount']
            book_summary['potential_uw'] += rate_info['underwriter_premium']
            book_summary['potential_lg_portion'] += rate_info['legacy_guard_portion']
    else:
        # Attach Plan Creator rate breakdowns and Col-Y data-quality status to each policy
        policy_list = list(policies.prefetch_related('dependents'))
        plan_rates_cache = {}
        for p in policy_list:
            pl = p.plan
            if pl and (pl.premium or pl.main_premium) and pl.main_cover:
                if pl.pk not in plan_rates_cache:
                    plan_rates_cache[pl.pk] = get_plan_rate_breakdown(pl)
                p.rate_info = plan_rates_cache[pl.pk]
            else:
                p.rate_info = get_plan_rate_breakdown(pl, p)
            p.member_age = calculate_age(p.member.date_of_birth) if p.member_id else None
            dq_status, dq_notes = validate_insured_life(
                relationship='Main member',
                first_name=p.member.first_name if p.member_id else '',
                last_name=p.member.last_name if p.member_id else '',
                id_number=p.member.id_number if p.member_id else '',
                passport_number=p.member.passport_number if p.member_id else '',
                dob=p.member.date_of_birth if p.member_id else None,
                plan_name=p.plan.name if p.plan_id else '',
            )
            p.dq_status = dq_status
            p.dq_notes = dq_notes

            if filter_dq == 'ok' and dq_status != 'OK':
                continue
            if filter_dq == 'issues' and dq_status == 'OK':
                continue

            filtered_policies.append(p)
            book_summary['total_policies'] += 1
            book_summary['total_lives'] += (
                1
                + int(getattr(p, 'dependents_count', 0) or 0)
                + (1 if _has_member_spouse(p.member, list(p.dependents.all())) else 0)
            )
            book_summary['potential_retail'] += p.rate_info['retail_premium']
            book_summary['potential_wholesale'] += p.rate_info['wholesale_amount']
            book_summary['potential_uw'] += p.rate_info['underwriter_premium']
            book_summary['potential_lg_portion'] += p.rate_info['legacy_guard_portion']
            if dq_status == 'OK':
                book_summary['dq_ok'] += 1
            else:
                book_summary['dq_issues'] += 1

        if show_policies and not filter_dq and len(filtered_policies) > 200:
            filtered_policies = filtered_policies[:200]
            policies_truncated = True

    return render(request, 'reports/all_members_report.html', {
        'branches': branches,
        'sub_branches': sub_branches,
        'agents': agents,
        'underwriters': underwriters,
        'schemes': schemes,
        'policies': filtered_policies,
        'policies_deferred': policies_deferred,
        'policies_truncated': policies_truncated,
        'book_summary': book_summary,
        'selected_scheme': selected_scheme,
        'selected_branch': selected_branch,
        'date_from': date_from,
        'date_to': date_to,
        'report_version': report_version,
        'can_view_branch_version': can_view_all_members_report(request.user, 'branch'),
        'report_hub_url': build_hub_url('all_members_scheme' if report_version == 'scheme' else 'all_members', {
            'branch': filter_branch,
            'sub_branch': filter_sub_branch,
            'scheme': filter_scheme,
            'agent': filter_agent,
            'underwriter': filter_underwriter,
            'status': filter_status,
            'search': search_term,
            'date_from': date_from,
            'date_to': date_to,
        }),
        'filter_branch': filter_branch,
        'filter_sub_branch': filter_sub_branch,
        'filter_agent': filter_agent,
        'filter_underwriter': filter_underwriter,
        'filter_scheme': filter_scheme,
        'filter_status': filter_status,
        'filter_dq': filter_dq,
        'search_term': search_term,
    })


@login_required
def payment_allocation_report(request):
    report_version = request.GET.get('version', 'admin').strip() or 'admin'
    require_payment_allocation_access(request.user, report_version)

    branches = get_user_branches(request.user).order_by('name')
    schemes = filter_by_user_scope(Scheme.objects.select_related('branch').order_by('name'), request.user, Scheme)
    agents = filter_by_user_scope(Agent.objects.select_related('scheme').order_by('full_name'), request.user, Agent)
    underwriters = get_available_underwriters(request.user)
    filter_branch = request.GET.get('branch', '').strip()
    filter_scheme = request.GET.get('scheme', '').strip()
    filter_sub_branch = request.GET.get('sub_branch', '').strip()
    sub_branches = get_available_sub_branches(request.user, filter_scheme=filter_scheme, filter_branch=filter_branch)
    filter_agent = request.GET.get('agent', '').strip()
    filter_underwriter = (
        request.GET.get('underwriter', '').strip()
        if can_view_payment_allocation_report(request.user, 'admin')
        else ''
    )
    search_term = request.GET.get('search', '').strip()
    cover_month = parse_month_param(request.GET.get('cover_month')) or timezone.now().date().replace(day=1)
    payment_allocation = payment_allocation_model()

    allocations = payment_allocation.objects.select_related(
        'payment', 'member', 'policy', 'scheme', 'branch', 'plan', 'plan__master_plan', 'agent'
    ).filter(
        payment__status='COMPLETED',
        allocation_status='ALLOCATED',
    )

    if not request.user.is_superuser and not user_has_role(request.user, 'Administrator'):
        allocations = allocations.filter(scheme__in=get_user_schemes(request.user))

    if filter_branch:
        allocations = allocations.filter(scheme__branch_id=filter_branch)
    if filter_sub_branch:
        allocations = allocations.filter(policy__member_branch__iexact=filter_sub_branch)
    if filter_scheme:
        allocations = allocations.filter(scheme_id=filter_scheme)
    if filter_agent:
        allocations = allocations.filter(agent_id=filter_agent)
    if filter_underwriter:
        allocations = allocations.filter(_allocation_underwriter_q(filter_underwriter))
    if search_term:
        allocations = allocations.filter(
            Q(member__first_name__icontains=search_term)
            | Q(member__last_name__icontains=search_term)
            | Q(policy__policy_number__icontains=search_term)
            | Q(policy__membership_number__icontains=search_term)
        )

    allocations = allocations.filter(coverage_month=cover_month).order_by(
        'scheme__name', 'payment__date', 'policy__policy_number'
    )

    wholesale_expression = ExpressionWrapper(
        F('underwriter_premium')
        + F('admin_fee')
        + F('scheme_fee')
        + F('branch_fee')
        + F('manager_fee')
        + F('cash_payout')
        + F('loyalty_programme')
        + F('service_fee')
        + F('other_fees'),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )
    internal_total_expression = ExpressionWrapper(
        wholesale_expression + F('agent_commission'),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )

    summary = allocations.aggregate(
        total_allocated=Sum('allocated_amount'),
        total_underwriter_premium=Sum('underwriter_premium'),
        total_agent_commission=Sum('agent_commission'),
        total_wholesale=Sum(wholesale_expression),
        total_internal=Sum(internal_total_expression),
        payment_count=Count('id'),
    )

    for key in ('total_allocated', 'total_underwriter_premium', 'total_agent_commission', 'total_wholesale', 'total_internal'):
        summary[key] = summary[key] or Decimal('0.00')
    summary['payment_count'] = summary['payment_count'] or 0
    summary['total_legacy_guard_portion'] = summary['total_wholesale'] - summary['total_underwriter_premium']
    summary['net_margin_pct'] = (
        ((summary['total_legacy_guard_portion'] / summary['total_wholesale']) * Decimal('100')).quantize(Decimal('0.01'))
        if summary['total_wholesale'] > 0
        else Decimal('0.00')
    )

    # Chart.js breakdown by Scheme for Admin view
    scheme_chart_map = {}
    for alloc in allocations:
        s_name = alloc.scheme.name if alloc.scheme else 'Unassigned'
        b = scheme_chart_map.setdefault(s_name, {'wholesale': 0.0, 'uw': 0.0, 'lg': 0.0})
        b['wholesale'] += float(alloc.wholesale_amount)
        b['uw'] += float(alloc.underwriter_premium or 0)
        b['lg'] += float(alloc.legacy_guard_portion)
    chart_labels = sorted(scheme_chart_map.keys())
    chart_payload = json.dumps({
        'labels': chart_labels,
        'wholesale': [round(scheme_chart_map[k]['wholesale'], 2) for k in chart_labels],
        'underwriter': [round(scheme_chart_map[k]['uw'], 2) for k in chart_labels],
        'legacy_guard': [round(scheme_chart_map[k]['lg'], 2) for k in chart_labels],
    })

    export_format = request.GET.get('export')
    if export_format:
        title, headers, rows = build_payment_allocation_dataset(allocations, cover_month, report_version)
        if export_format == 'excel':
            return workbook_response(build_report_workbook(title, headers, rows), f'payment-allocation-{cover_month.strftime("%Y-%m")}-{report_version}.xlsx')
        if export_format == 'csv':
            return csv_response(headers, rows, f'payment-allocation-{cover_month.strftime("%Y-%m")}-{report_version}.csv')
        if export_format == 'pdf':
            return pdf_response(title, headers, rows, f'payment-allocation-{cover_month.strftime("%Y-%m")}-{report_version}.pdf')

    return render(request, 'reports/payment_allocation_report.html', {
        'allocations': allocations,
        'branches': branches,
        'sub_branches': sub_branches,
        'agents': agents,
        'underwriters': underwriters,
        'schemes': schemes,
        'report_hub_url': build_hub_url(f'payment_{report_version}', {
            'branch': filter_branch,
            'sub_branch': filter_sub_branch,
            'scheme': filter_scheme,
            'agent': filter_agent,
            'underwriter': filter_underwriter,
            'search': search_term,
            'cover_month': cover_month.strftime('%Y-%m'),
        }),
        'filter_branch': filter_branch,
        'filter_sub_branch': filter_sub_branch,
        'filter_scheme': filter_scheme,
        'filter_agent': filter_agent,
        'filter_underwriter': filter_underwriter,
        'search_term': search_term,
        'cover_month': cover_month,
        'report_version': report_version,
        'summary': summary,
        'chart_payload': chart_payload,
    })


@login_required
def insurer_bordereau_report(request):
    """
    Step 2 of Monthly Reconciliation: Insurer-facing monthly Bordereau
    with automatic -1/-2 and /1//2 sub-policy expansion and Underwriter Payable breakdown.
    """
    require_bordereau_access(request.user)

    branches = get_user_branches(request.user).order_by('name')
    schemes = filter_by_user_scope(Scheme.objects.select_related('branch').order_by('name'), request.user, Scheme)
    underwriters = get_available_underwriters(request.user)
    filter_branch = request.GET.get('branch', '').strip()
    filter_scheme = request.GET.get('scheme', '').strip()
    filter_sub_branch = request.GET.get('sub_branch', '').strip()
    sub_branches = get_available_sub_branches(request.user, filter_scheme=filter_scheme, filter_branch=filter_branch)
    filter_underwriter = request.GET.get('underwriter', '').strip()
    search_term = request.GET.get('search', '').strip()
    expand_sub = request.GET.get('expand_sub', '1') != '0'
    cover_month = parse_month_param(request.GET.get('cover_month'))
    payment_allocation = payment_allocation_model()

    allocations = payment_allocation.objects.select_related(
        'payment', 'member', 'policy', 'scheme', 'branch', 'plan', 'plan__master_plan', 'agent'
    ).filter(
        payment__status='COMPLETED',
        allocation_status='ALLOCATED',
    )
    if not request.user.is_superuser and not user_has_role(request.user, 'Administrator', 'Finance Officer'):
        allocations = allocations.filter(scheme__in=get_user_schemes(request.user))
    if cover_month:
        allocations = allocations.filter(coverage_month=cover_month)
    if filter_branch:
        allocations = allocations.filter(scheme__branch_id=filter_branch)
    if filter_sub_branch:
        allocations = allocations.filter(policy__member_branch__iexact=filter_sub_branch)
    if filter_scheme:
        allocations = allocations.filter(scheme_id=filter_scheme)
    if filter_underwriter:
        allocations = allocations.filter(_allocation_underwriter_q(filter_underwriter))
    if search_term:
        allocations = allocations.filter(
            Q(member__first_name__icontains=search_term)
            | Q(member__last_name__icontains=search_term)
            | Q(policy__policy_number__icontains=search_term)
            | Q(policy__membership_number__icontains=search_term)
        )
    allocations = allocations.order_by('scheme__name', 'policy__policy_number', 'payment__date')

    candidate_policies = filter_by_user_scope(
        Policy.objects.select_related('member', 'scheme', 'scheme__branch', 'plan', 'plan__master_plan', 'underwritten_by'),
        request.user,
        Policy,
    )
    if filter_underwriter:
        candidate_policies = candidate_policies.filter(_plan_underwriter_q(filter_underwriter))
    rows, summary = build_insurer_bordereau_rows(
        allocations,
        expand_sub_policies=expand_sub,
        candidate_policies_qs=candidate_policies,
    )

    export_format = request.GET.get('export')
    if export_format:
        month_label = cover_month.strftime('%B %Y') if cover_month else 'All Months'
        title = f"Insurer Bordereau - {month_label}"
        headers = [
            'Policy Number', 'UW Policy Number', 'Base Policy', 'Sub-Policy', 'Scheme', 'Sub-Branch', 'Underwriter',
            'Main Member', 'Plan Type', 'Plan Code', 'Underwriter Cover', 'Wholesale Premium',
            'Underwriter Payable', 'Legacy Guard Portion', 'Net Margin %', 'Agent Commission',
        ]
        export_rows = [
            [
                r['policy_number'],
                r['underwriter_policy_number'],
                r['base_policy_number'],
                'Yes' if r['is_sub_policy'] else 'No',
                r['scheme_name'],
                r.get('sub_branch', ''),
                r['underwriter'],
                r['main_member'],
                r['plan_name'],
                r['plan_code'],
                float(r.get('underwriter_cover', 0) or 0),
                float(r['wholesale_premium']),
                float(r['underwriter_payable']),
                float(r['legacy_guard_portion']),
                float(r['net_margin_pct']),
                float(r['agent_commission']),
            ]
            for r in rows
        ]
        suffix = cover_month.strftime('%Y-%m') if cover_month else 'all'
        if export_format == 'excel':
            wb = build_report_workbook(title, headers, export_rows)
            ws_uw = wb.create_sheet(title='Underwriter Summary')
            uw_headers = ['Underwriter', 'Paid Policies', 'Wholesale Premium', 'Underwriter Payable', 'Legacy Guard Portion']
            for col_idx, h in enumerate(uw_headers, start=1):
                ws_uw.cell(row=1, column=col_idx, value=h).font = Font(bold=True)
            for idx_u, uw in enumerate(summary['underwriter_breakdown'], start=2):
                ws_uw.cell(row=idx_u, column=1, value=uw['underwriter'])
                ws_uw.cell(row=idx_u, column=2, value=uw['policy_count'])
                ws_uw.cell(row=idx_u, column=3, value=float(uw['wholesale_premium']))
                ws_uw.cell(row=idx_u, column=4, value=float(uw['underwriter_payable']))
                ws_uw.cell(row=idx_u, column=5, value=float(uw['legacy_guard_portion']))
            return workbook_response(wb, f'insurer-bordereau-{suffix}.xlsx')
        if export_format == 'csv':
            return csv_response(headers, export_rows, f'insurer-bordereau-{suffix}.csv')
        if export_format == 'pdf':
            return pdf_response(title, headers, export_rows, f'insurer-bordereau-{suffix}.pdf')

    return render(request, 'reports/insurer_bordereau_report.html', {
        'branches': branches,
        'sub_branches': sub_branches,
        'schemes': schemes,
        'underwriters': underwriters,
        'rows': rows,
        'summary': summary,
        'cover_month': cover_month,
        'expand_sub': expand_sub,
        'filter_branch': filter_branch,
        'filter_sub_branch': filter_sub_branch,
        'filter_scheme': filter_scheme,
        'filter_underwriter': filter_underwriter,
        'search_term': search_term,
        'report_hub_url': build_hub_url('insurer_bordereau', {
            'branch': filter_branch,
            'sub_branch': filter_sub_branch,
            'scheme': filter_scheme,
            'underwriter': filter_underwriter,
            'search': search_term,
            'cover_month': cover_month.strftime('%Y-%m') if cover_month else '',
        }),
    })


@login_required
def reconciliation_summary_report(request):
    """
    Step 3 of Monthly Reconciliation: Executive Profit & Reconciliation Summary
    paired with Potential Premiums Summary (Paid vs. Full Book) per Scheme.
    """
    require_reconciliation_access(request.user)

    branches = get_user_branches(request.user).order_by('name')
    schemes = filter_by_user_scope(Scheme.objects.select_related('branch').order_by('name'), request.user, Scheme)
    underwriters = get_available_underwriters(request.user)
    filter_branch = request.GET.get('branch', '').strip()
    filter_scheme = request.GET.get('scheme', '').strip()
    filter_sub_branch = request.GET.get('sub_branch', '').strip()
    sub_branches = get_available_sub_branches(request.user, filter_scheme=filter_scheme, filter_branch=filter_branch)
    filter_underwriter = request.GET.get('underwriter', '').strip()
    cover_month = parse_month_param(request.GET.get('cover_month')) or timezone.now().date().replace(day=1)

    if filter_branch:
        schemes = schemes.filter(branch_id=filter_branch)
    if filter_scheme:
        schemes = schemes.filter(pk=filter_scheme)

    policies_qs = filter_by_user_scope(
        Policy.objects.select_related('scheme', 'scheme__branch', 'plan'),
        request.user,
        Policy,
    ).filter(scheme__in=schemes)
    if filter_underwriter:
        policies_qs = policies_qs.filter(_plan_underwriter_q(filter_underwriter))

    payment_allocation = payment_allocation_model()
    allocations_qs = payment_allocation.objects.select_related('scheme', 'plan', 'payment').filter(
        payment__status='COMPLETED',
        allocation_status='ALLOCATED',
        coverage_month=cover_month,
        scheme__in=schemes,
    )
    if filter_underwriter:
        allocations_qs = allocations_qs.filter(_allocation_underwriter_q(filter_underwriter))

    PaidPolicyEntry = apps.get_model('payments', 'PaidPolicyEntry')
    unmatched_qs = PaidPolicyEntry.objects.filter(
        batch__coverage_month=cover_month,
        match_status='UNMATCHED',
    )
    if filter_branch:
        unmatched_qs = unmatched_qs.filter(Q(batch__branch_id=filter_branch) | Q(batch__branch__isnull=True))
    if filter_scheme:
        selected_scheme_obj = schemes.filter(pk=filter_scheme).first()
        scheme_q = Q(batch__scheme_id=filter_scheme)
        if selected_scheme_obj and selected_scheme_obj.branch_id:
            scheme_q |= Q(batch__scheme__isnull=True, batch__branch_id=selected_scheme_obj.branch_id)
        else:
            scheme_q |= Q(batch__scheme__isnull=True)
        unmatched_qs = unmatched_qs.filter(scheme_q)
    unmatched_count = unmatched_qs.count()

    scheme_rows, totals = build_profit_and_potential_summary(
        cover_month=cover_month,
        schemes_qs=schemes,
        policies_qs=policies_qs,
        allocations_qs=allocations_qs,
        unmatched_count=unmatched_count,
    )

    chart_payload = json.dumps({
        'labels': [r['scheme_name'] for r in scheme_rows],
        'potential_wholesale': [float(r['potential_wholesale']) for r in scheme_rows],
        'actual_wholesale': [float(r['actual_wholesale']) for r in scheme_rows],
        'actual_uw': [float(r['actual_uw']) for r in scheme_rows],
        'actual_lg': [float(r['actual_lg_portion']) for r in scheme_rows],
    })

    export_format = request.GET.get('export')
    if export_format:
        title = f"Profit & Reconciliation Summary - {cover_month.strftime('%B %Y')}"
        headers = [
            'Scheme', 'Branch', 'Potential Policies', 'Paid Policies', 'Collection Rate %',
            'Potential Wholesale', 'Actual Wholesale', 'Actual UW Payable',
            'Legacy Guard Portion', 'Net Margin %', '% of Total Book', 'Margin Alert',
        ]
        export_rows = [
            [
                r['scheme_name'],
                r['branch_name'],
                r['potential_policies'],
                r['paid_policies'],
                float(r['collection_rate_pct']),
                float(r['potential_wholesale']),
                float(r['actual_wholesale']),
                float(r['actual_uw']),
                float(r['actual_lg_portion']),
                float(r['actual_margin_pct']),
                float(r['book_share_pct']),
                'UNDERPRICED' if r['underpriced_warning'] else 'OK',
            ]
            for r in scheme_rows
        ]
        suffix = cover_month.strftime('%Y-%m')
        if export_format == 'excel':
            return workbook_response(build_report_workbook(title, headers, export_rows), f'profit-reconciliation-{suffix}.xlsx')
        if export_format == 'csv':
            return csv_response(headers, export_rows, f'profit-reconciliation-{suffix}.csv')
        if export_format == 'pdf':
            return pdf_response(title, headers, export_rows, f'profit-reconciliation-{suffix}.pdf')

    return render(request, 'reports/reconciliation_summary_report.html', {
        'branches': branches,
        'schemes': schemes,
        'underwriters': underwriters,
        'scheme_rows': scheme_rows,
        'totals': totals,
        'cover_month': cover_month,
        'filter_branch': filter_branch,
        'filter_scheme': filter_scheme,
        'filter_underwriter': filter_underwriter,
        'chart_payload': chart_payload,
        'report_hub_url': build_hub_url('reconciliation_summary', {
            'branch': filter_branch,
            'scheme': filter_scheme,
            'underwriter': filter_underwriter,
            'cover_month': cover_month.strftime('%Y-%m'),
        }),
    })


@login_required
def generate_report(request):
    report_options = get_available_report_options(request.user)
    if not report_options:
        raise PermissionDenied('You do not have access to reporting.')

    selected_report = request.GET.get('report', '').strip() or report_options[0]['key']
    valid_report_keys = {option['key'] for option in report_options}
    if selected_report not in valid_report_keys:
        selected_report = report_options[0]['key']

    if request.GET.get('generate') == '1':
        redirect_url = build_report_redirect(selected_report, request)
        if redirect_url:
            return redirect(redirect_url)

    report_descriptions = {option['key']: option['description'] for option in report_options}

    filter_branch = request.GET.get('branch', '').strip()
    filter_scheme = request.GET.get('scheme', '').strip()
    filter_sub_branch = request.GET.get('sub_branch', '').strip()

    return render(request, 'reports/report_hub.html', {
        'branches': get_user_branches(request.user).order_by('name'),
        'sub_branches': get_available_sub_branches(request.user, filter_scheme=filter_scheme, filter_branch=filter_branch),
        'schemes': filter_by_user_scope(Scheme.objects.select_related('branch').order_by('name'), request.user, Scheme),
        'agents': filter_by_user_scope(Agent.objects.select_related('scheme').order_by('full_name'), request.user, Agent),
        'underwriters': get_available_underwriters(request.user),
        'report_options': report_options,
        'selected_report': selected_report,
        'selected_report_description': report_descriptions.get(selected_report, ''),
        'selected_export': request.GET.get('export', 'excel').strip().lower() or 'excel',
        'filter_branch': filter_branch,
        'filter_sub_branch': filter_sub_branch,
        'filter_scheme': filter_scheme,
        'filter_agent': request.GET.get('agent', '').strip(),
        'filter_underwriter': request.GET.get('underwriter', '').strip(),
        'filter_status': request.GET.get('status', '').strip(),
        'search_term': request.GET.get('search', '').strip(),
        'cover_month': parse_month_param(request.GET.get('cover_month')) or timezone.now().date().replace(day=1),
        'start_date': request.GET.get('start_date', '').strip(),
        'end_date': request.GET.get('end_date', '').strip(),
        'source': request.GET.get('source', '').strip(),
    })


@login_required
def amendments_report(request):
    require_amendments_access(request.user)
    branches = get_user_branches(request.user).order_by('name')
    schemes = filter_by_user_scope(Scheme.objects.select_related('branch').order_by('name'), request.user, Scheme)
    filter_branch = request.GET.get('branch', '').strip()
    filter_scheme = request.GET.get('scheme', '').strip()
    filter_sub_branch = request.GET.get('sub_branch', '').strip()
    sub_branches = get_available_sub_branches(request.user, filter_scheme=filter_scheme, filter_branch=filter_branch)
    start_date = request.GET.get('start_date', '').strip()
    end_date = request.GET.get('end_date', '').strip()
    source = request.GET.get('source', '').strip()
    search_term = request.GET.get('search', '').strip()

    entries = collect_amendment_entries(
        filter_scheme=filter_scheme,
        filter_branch=filter_branch,
        filter_sub_branch=filter_sub_branch,
        start_date=start_date,
        end_date=end_date,
        source=source,
        search_term=search_term,
    )
    export_format = request.GET.get('export')
    if export_format:
        title, headers, rows = build_amendments_dataset(entries)
        if export_format == 'excel':
            return workbook_response(build_report_workbook(title, headers, rows), 'amendments-report.xlsx')
        if export_format == 'csv':
            return csv_response(headers, rows, 'amendments-report.csv')
        if export_format == 'pdf':
            return pdf_response(title, headers, rows, 'amendments-report.pdf')

    return render(request, 'reports/amendments_report.html', {
        'branches': branches,
        'sub_branches': sub_branches,
        'schemes': schemes,
        'entries': entries,
        'report_hub_url': build_hub_url('amendments', {
            'branch': filter_branch,
            'sub_branch': filter_sub_branch,
            'scheme': filter_scheme,
            'search': search_term,
            'start_date': start_date,
            'end_date': end_date,
            'source': source,
        }),
        'filter_branch': filter_branch,
        'filter_sub_branch': filter_sub_branch,
        'filter_scheme': filter_scheme,
        'start_date': start_date,
        'end_date': end_date,
        'source': source,
        'search_term': search_term,
    })
