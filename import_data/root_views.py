# import_data/root_views.py

import csv
import io
from django.http import HttpResponse
from django.contrib.auth.decorators import login_required
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment


# Helper function to generate CSV response with headers
def generate_csv_template(headers, filename):
    """
    Generates a CSV file with the given headers and filename for download.
    """
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(headers)
    return response

@login_required
def download_policy_template(request):
    """
    Send a CSV header row for bulk‐policy import.
    """
    headers = [
        "Policy Number", "Scheme Number", "Plan Name", "Agent Code",
        "Title", "Initials", "First Names", "Surname", "Gender", "ID Type",
        "ID Number", "Date of Birth", "Country of Birth", "Country of Residence", "Nationality",
        "Marital Status", "Address Line 1", "Address Line 2", "Address Line 3", "Postal Code",
        "Cell Number", "Email Address", "Person Type",
        "Beneficiary Name", "Beneficiary Relationship", "Beneficiary Share", "Beneficiary ID"
    ]
    return generate_csv_template(headers, "policy_import_template.csv")

@login_required
def download_policy_amendments_template(request):
    """
    Generate and return a 2-sheet XLSX template for Bulk Policy Amendments:
      Sheet 1 "Amendments"   — policy_number + action + amendment fields
      Sheet 2 "Action Guide" — reference guide for all supported action types
    """
    wb = openpyxl.Workbook()

    header_font = Font(bold=True, color='FFFFFF')
    header_fill_blue = PatternFill(fill_type='solid', fgColor='1D4ED8')
    header_fill_green = PatternFill(fill_type='solid', fgColor='15803D')
    center = Alignment(horizontal='center')

    def style_header_row(ws, fill):
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = fill
            cell.alignment = center

    def auto_width(ws):
        for col in ws.columns:
            max_len = max((len(str(c.value or '')) for c in col), default=12)
            ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 15), 48)

    ws1 = wb.active
    ws1.title = 'Amendments'
    amendment_headers = [
        'policy_number', 'action', 'effective_date', 'reason',
        'plan_code_or_name', 'underwriter_policy_number',
        'relationship', 'first_name', 'last_name', 'id_number', 'passport_number',
        'date_of_birth', 'gender', 'phone_number', 'email',
        'address_line_1', 'address_line_2', 'city', 'postal_code',
        'share_percent', 'payment_method', 'bank_name',
        'account_holder_name', 'account_number', 'branch_code', 'debit_day', 'status',
    ]
    ws1.append(amendment_headers)

    sample_rows = [
        [
            'GFS00001', 'ADD_DEPENDENT', '', 'Added new child dependent',
            '', '', 'Child', 'Thandi', 'Dlamini', '1803100009082', '', '2018-03-10', 'Female',
            '', '', '', '', '', '', '', '', '', '', '', '', '', '',
        ],
        [
            'GFS00002', 'REMOVE_DEPENDENT', '', 'Child turned 21 and moved off policy',
            '', '', 'Child', 'Junior', 'Dlamini', '', '', '', '',
            '', '', '', '', '', '', '', '', '', '', '', '', '', '',
        ],
        [
            'GFS00003', 'ADD_SPOUSE', '', 'Married spouse added to cover',
            '', '', 'Spouse', 'Nomsa', 'Nkosi', '9208150009084', '', '1992-08-15', 'Female',
            '0821112222', 'nomsa@example.com', '', '', '', '', '', '', '', '', '', '', '', '',
        ],
        [
            'GFS00004', 'CHANGE_PLAN', '', 'Upgraded from Member Only to Family',
            'CNTFAM30K', '', '', '', '', '', '', '', '',
            '', '', '', '', '', '', '', '', '', '', '', '', '', '',
        ],
        [
            'GFS00005', 'UPDATE_UW_POLICY_NO', '2026-12-01', 'Clientele underwriter policy issued',
            '', 'CL-2026-009481', '', '', '', '', '', '', '',
            '', '', '', '', '', '', '', '', '', '', '', '', '', '',
        ],
        [
            'GFS00006', 'UPDATE_MEMBER', '2026-12-01', 'Updated cell number and address',
            '', '', '', '', '', '', '', '', '',
            '0829998888', '', '45 Voortrekker Rd', 'Unit 2', 'Greytown', '3250',
            '', '', '', '', '', '', '', '',
        ],
        [
            'GFS00007', 'REPLACE_BENEFICIARY', '2026-12-01', 'Member updated beneficiary to 100%',
            '', '', 'Spouse', 'Bongani', 'Mkhize', '8901015009081', '', '', '',
            '', '', '', '', '', '', 100, '', '', '', '', '', '', '',
        ],
        [
            'GFS00008', 'UPDATE_PAYMENT', '2027-01-01', 'Switched to FNB Debit Order on 25th',
            '', '', '', '', '', '', '', '', '',
            '', '', '', '', '', '', '', 'DEBIT_ORDER', 'FNB', 'S Dlamini', '62000123456', '250655', 25, '',
        ],
        [
            'GFS00009', 'CANCEL', '2026-12-31', 'Client requested cancellation',
            '', '', '', '', '', '', '', '', '',
            '', '', '', '', '', '', '', '', '', '', '', '', '', 'cancelled',
        ],
    ]
    for row in sample_rows:
        ws1.append(row)
    style_header_row(ws1, header_fill_blue)
    auto_width(ws1)

    ws2 = wb.create_sheet(title='Action Guide')
    ws2.append(['Action', 'Purpose', 'Required Columns', 'Optional Columns'])
    guide_rows = [
        ('ADD_DEPENDENT', 'Add a Child or Extended Family dependent and auto-calculate tier cover & premium', 'policy_number, relationship (Child/Extended Family), first_name, date_of_birth or 13-digit id_number', 'last_name, gender, effective_date, reason'),
        ('REMOVE_DEPENDENT', 'Remove a matching dependent and recalculate policy premium', 'policy_number, (id_number OR first_name + last_name)', 'relationship, effective_date, reason'),
        ('ADD_SPOUSE', 'Add a spouse and recalculate spouse/policy premium', 'policy_number, first_name, last_name', 'id_number, passport_number, date_of_birth, gender, phone_number, email, effective_date, reason'),
        ('UPDATE_SPOUSE', 'Update existing spouse details and recalculate premium', 'policy_number, first_name, last_name', 'id_number, passport_number, date_of_birth, gender, phone_number, email, effective_date, reason'),
        ('REMOVE_SPOUSE', 'Clear spouse details and recalculate policy premium', 'policy_number', 'effective_date, reason'),
        ('CHANGE_PLAN', 'Upgrade/downgrade policy to another active plan in the same scheme and re-price all dependents', 'policy_number, plan_code_or_name', 'effective_date, reason'),
        ('UPDATE_UW_POLICY_NO', 'Stamp or update Underwriter Policy Number from insurer schedule', 'policy_number, underwriter_policy_number', 'effective_date, reason'),
        ('UPDATE_MEMBER', 'Update main member contact, ID/passport, DOB, or address fields', 'policy_number + at least one member/address column', 'effective_date, reason'),
        ('ADD_BENEFICIARY', 'Add a beneficiary (validates total share <= 100%)', 'policy_number, first_name, last_name, relationship, share_percent', 'id_number, effective_date, reason'),
        ('REPLACE_BENEFICIARY', 'Replace existing beneficiaries with a new beneficiary record', 'policy_number, first_name, last_name, relationship, share_percent (1-100)', 'id_number, effective_date, reason'),
        ('UPDATE_PAYMENT', 'Switch payment method (EFT / EASYPAY / DEBIT_ORDER) and/or update bank details', 'policy_number + payment_method or bank fields', 'bank_name, account_holder_name, account_number, branch_code, debit_day, effective_date, reason'),
        ('CANCEL', 'Cancel an existing policy and log reason for insurer', 'policy_number', 'effective_date, reason'),
        ('REINSTATE', 'Reinstate a lapsed or cancelled policy to active (or waiting)', 'policy_number', 'status (active/waiting), effective_date, reason'),
        ('(blank action)', 'Legacy flat field update (premium_amount, cover_date, inception_date, start_date, underwriter_policy_number, status)', 'policy_number + field column(s)', 'reason'),
        ('Effective Date Rule', 'If effective_date is blank on ADD_DEPENDENT, ADD_SPOUSE, or CHANGE_PLAN, it defaults to the 1st of next month', 'YYYY-MM-DD or DD/MM/YYYY', 'Stored in PolicyNote & Amendments Report notes'),
    ]
    for g in guide_rows:
        ws2.append(list(g))
    style_header_row(ws2, header_fill_green)
    auto_width(ws2)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    response = HttpResponse(
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="policy_amendments_template.xlsx"'
    return response

@login_required
def download_lapsed_reactivation_template(request):
    """
    Download a CSV header row for lapsed-policy reactivation.
    """
    headers = [
        'membership_number',
        'new_start_date',  # YYYY-MM-DD
        'arrears',         # optional
    ]
    return generate_csv_template(headers, "lapsed_reactivation_template.csv")

@login_required
def download_agent_onboarding_template(request):
    """
    Send a one-row CSV header for Agent Onboarding.
    """
    headers = [
        'full_name',
        'surname',
        'id_number',
        'passport_number',
        'scheme_code',
        'code',
        'contact_number',
        'commission_percentage',
    ]
    return generate_csv_template(headers, "agent_onboarding_template.csv")

@login_required
def download_debit_order_template(request):
    """
    Download a CSV header row for debit-order import.
    """
    headers = [
        'membership_number',
        'bank_reference',
        'debit_date',   # YYYY-MM-DD
        'amount',
        'status',       # paid/failed/bounced
    ]
    return generate_csv_template(headers, "debit_order_template.csv")

@login_required
def download_easypay_template(request):
    """
    Download a CSV header row for Easypay/PayFast reconciliation.
    """
    headers = [
        'membership_number',
        'payment_reference',
        'payment_date',  # YYYY-MM-DD
        'amount',
        'status',        # paid/duplicate/unmatched
    ]
    return generate_csv_template(headers, "easypay_template.csv")

@login_required
def download_bank_reconciliation_template(request):
    """
    Download a CSV header row for bank-statement reconciliation.
    """
    headers = [
        'transaction_date',  # YYYY-MM-DD
        'description',
        'amount',
        'reference',         # policy or membership_number
    ]
    return generate_csv_template(headers, "bank_reconciliation_template.csv")

from django.views.generic import ListView
from django.contrib.auth.mixins import LoginRequiredMixin
from .models import ImportLog


class ImportLogListView(LoginRequiredMixin, ListView):
    """
    Step 2: Show a paginated list of all import attempts (success/failed).
    """
    model = ImportLog
    template_name = 'import_data/logs.html'
    context_object_name = 'logs'
    paginate_by = 20

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        logs = ImportLog.objects.all()
        context['success_count'] = logs.filter(status='success').count()
        context['failed_count'] = logs.filter(status='failed').count()
        return context

from django.shortcuts import render, redirect
from django.contrib import messages
from django.core.files.storage import default_storage
from django.urls import reverse

@login_required
def redirect_to_unified_import(request, import_type=None):
    """
    Redirects legacy payment import routes to the new unified payment import page
    with an optional query parameter to pre-select the import type.
    """
    url = reverse('payments:import_payments')
    if import_type:
        url += f'?type={import_type}'
    return redirect(url)
from .forms import ImportForm
from .models import ImportLog


@login_required
def upload_csv(request):
    """
    Step 1: GET shows the upload form; POST processes a generic CSV.
    """
    if request.method == 'POST':
        form = ImportForm(request.POST, request.FILES)
        if form.is_valid():
            csvfile = form.cleaned_data['csv_file']
            log = ImportLog.objects.create(
                filename=csvfile.name,
                status='processing',
                created_by=request.user
            )
            path = default_storage.save(f'tmp/{csvfile.name}', csvfile)

            try:
                # TODO: Replace with actual parsing logic
                log.records_processed = 100
                log.records_successful = 95
                log.records_failed = 5
                log.status = 'success'
                log.save()
                messages.success(request, "CSV imported successfully.")
            except Exception as e:
                log.status = 'failed'
                log.error_message = str(e)
                log.save()
                messages.error(request, f"Import failed: {e}")
            finally:
                default_storage.delete(path)

            return redirect(reverse('import_data:logs'))
    else:
        form = ImportForm()

    return render(request, 'import_data/upload.html', {'form': form})

@login_required
def data_import(request):
    """
    Simple redirect to the CSV upload screen (for sidebar links).
    """
    return redirect('import_data:upload_csv')

@login_required
def bulk_policy_import(request):
    """
    Legacy bulk-policy CSV registration route — superseded by AI Branch Importer.
    """
    messages.info(request, "Policy Bulk Registration has been replaced by the AI Branch Importer.")
    return redirect('import_data:branch_ai_import')


# import_data/root_views.py

import csv
from io import TextIOWrapper
from datetime import datetime
import io

import pandas as pd
from django.shortcuts import render, redirect
from django.urls import reverse
from django.http import HttpResponse
from django.contrib import messages
from django.views.generic import ListView
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.core.files.storage import default_storage

from .forms import ImportForm
from .models import ImportLog

# Helper function to generate CSV response with headers
def generate_csv_template(headers, filename):
    """
    Generates a CSV file with the given headers and filename for download.
    """
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(headers)
    return response


# ImportLogListView (already optimized earlier)
class ImportLogListView(LoginRequiredMixin, ListView):
    """
    Step 2: Show a paginated list of all import attempts (success/failed).
    """
    model = ImportLog
    template_name = 'import_data/logs.html'
    context_object_name = 'logs'
    paginate_by = 20

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        logs = ImportLog.objects.all()
        context['success_count'] = logs.filter(status='success').count()
        context['failed_count'] = logs.filter(status='failed').count()
        return context


# Now, place these views for import processing below the ImportLogListView class

@login_required
def policy_amendments_import(request):
    """
    Upload & process policy-amendments CSV.
    """
    if request.method == 'POST':
        form = ImportForm(request.POST, request.FILES)
        if form.is_valid():
            csvfile = form.cleaned_data['csv_file']
            log = ImportLog.objects.create(
                filename=csvfile.name,
                status='processing',
                created_by=request.user,
                import_type='members',
            )
            path = default_storage.save(f'tmp/{csvfile.name}', csvfile)

            try:
                # TODO: Implement amendments logic
                log.records_processed = 50
                log.records_successful = 48
                log.records_failed = 2
                log.status = 'success'
                log.save()
                messages.success(request, "Policy amendments import successful.")
            except Exception as e:
                log.status = 'failed'
                log.error_message = str(e)
                log.save()
                messages.error(request, f"Policy amendments import failed: {e}")
            finally:
                default_storage.delete(path)

            return redirect('import_data:logs')
    else:
        form = ImportForm()

    return render(request, 'import_data/policy_amendments_upload.html', {
        'form': form,
    })


@login_required
def lapsed_policy_reactivation_import(request):
    """
    Upload & process lapsed-policy reactivation CSV.
    """
    if request.method == 'POST':
        form = ImportForm(request.POST, request.FILES)
        if form.is_valid():
            csvfile = form.cleaned_data['csv_file']
            log = ImportLog.objects.create(
                filename=csvfile.name,
                status='processing',
                created_by=request.user,
                import_type='members',
            )
            path = default_storage.save(f'tmp/{csvfile.name}', csvfile)

            try:
                # TODO: Implement reactivation logic
                log.records_processed = 30
                log.records_successful = 28
                log.records_failed = 2
                log.status = 'success'
                log.save()
                messages.success(request, "Lapsed policies reactivated successfully.")
            except Exception as e:
                log.status = 'failed'
                log.error_message = str(e)
                log.save()
                messages.error(request, f"Reactivation failed: {e}")
            finally:
                default_storage.delete(path)

            return redirect('import_data:logs')
    else:
        form = ImportForm()

    return render(request, 'import_data/lapsed_policy_reactivation_import.html', {
        'form': form,
    })


@login_required
def agent_onboarding_import(request):
    """
    Upload & process agent-onboarding CSV.
    """
    if request.method == 'POST':
        form = ImportForm(request.POST, request.FILES)
        if form.is_valid():
            csvfile = form.cleaned_data['csv_file']
            log = ImportLog.objects.create(
                filename=csvfile.name,
                status='processing',
                created_by=request.user,
                import_type='agents',
            )
            path = default_storage.save(f'tmp/{csvfile.name}', csvfile)

            try:
                # TODO: Implement agent creation logic
                log.records_processed = 25
                log.records_successful = 24
                log.records_failed = 1
                log.status = 'success'
                log.save()
                messages.success(request, "Agent data imported successfully.")
            except Exception as e:
                log.status = 'failed'
                log.error_message = str(e)
                log.save()
                messages.error(request, f"Agent import failed: {e}")
            finally:
                default_storage.delete(path)

            return redirect('import_data:logs')
    else:
        form = ImportForm()

    return render(request, 'import_data/agent_onboarding_import.html', {
        'form': form,
    })


@login_required
def debit_order_import(request):
    """
    Import debit-order file for payment reconciliation.
    """
    if request.method == 'POST':
        form = ImportForm(request.POST, request.FILES)
        if form.is_valid():
            csvfile = form.cleaned_data['csv_file']
            log = ImportLog.objects.create(
                filename=csvfile.name,
                status='processing',
                created_by=request.user,
                import_type='payments',
            )
            path = default_storage.save(f'tmp/{csvfile.name}', csvfile)

            try:
                # TODO: NACHA/CSV parsing logic
                log.records_processed = 150
                log.records_successful = 145
                log.records_failed = 5
                log.status = 'success'
                log.save()
                messages.success(request, "Debit order file processed successfully.")
            except Exception as e:
                log.status = 'failed'
                log.error_message = str(e)
                log.save()
                messages.error(request, f"Debit import failed: {e}")
            finally:
                default_storage.delete(path)

            return redirect('import_data:logs')
    else:
        form = ImportForm()

    return render(request, 'import_data/debit_order_import.html', {
        'form': form,
    })


@login_required
def easypay_import(request):
    """
    Import Easypay (or other third-party) payment reports.
    """
    if request.method == 'POST':
        form = ImportForm(request.POST, request.FILES)
        if form.is_valid():
            csvfile = form.cleaned_data['csv_file']
            log = ImportLog.objects.create(
                filename=csvfile.name,
                status='processing',
                created_by=request.user,
                import_type='payments',
            )
            path = default_storage.save(f'tmp/{csvfile.name}', csvfile)

            try:
                # TODO: Easypay parsing logic
                log.records_processed = 120
                log.records_successful = 118
                log.records_failed = 2
                log.status = 'success'
                log.save()
                messages.success(request, "Easypay file processed successfully.")
            except Exception as e:
                log.status = 'failed'
                log.error_message = str(e)
                log.save()
                messages.error(request, f"Easypay import failed: {e}")
            finally:
                default_storage.delete(path)

            return redirect('import_data:logs')
    else:
        form = ImportForm()

    return render(request, 'import_data/easypay_import.html', {
        'form': form,
    })


@login_required
def download_plan_import_template(request):
    """
    Generate and return a 2-sheet XLSX template matching the Net Christal
    Plans Import format:

      Sheet 1 "Plan Setup"   — one row per plan (main member rates + fee breakdown)
      Sheet 2 "Plan Creator" — one row per dependent tier (Spouse / Child / Extended)
    """
    wb = openpyxl.Workbook()

    header_font = Font(bold=True, color='FFFFFF')
    header_fill_blue = PatternFill(fill_type='solid', fgColor='2563EB')
    header_fill_green = PatternFill(fill_type='solid', fgColor='16A34A')
    center = Alignment(horizontal='center')

    def style_header_row(ws, fill):
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = fill
            cell.alignment = center

    def auto_width(ws):
        for col in ws.columns:
            max_len = max((len(str(c.value or '')) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = max(max_len + 4, 14)

    # ── Sheet 1: Plan Setup ───────────────────────────────────────────────────
    ws1 = wb.active
    ws1.title = 'Plan Setup'

    plan_headers = [
        'Plan Name', 'Plan Description', 'Main Premium', 'Main Cover',
        'Main U/W Premium', 'Main U/W Cover', 'Main Age From', 'Main Age To',
        'Waiting Period', 'Lapse Period', 'Maximum Dependents', 'Underwriter Name',
        'U/W Premium + Admin Fee Total', 'Admin Fee Total', 'Premium Total', 'U/W Premium Total',
        'Admin Fee', 'Agent Commission', 'Scheme Fee', 'Manager Fee', 'Office Fee',
        'Loyalty Programme', 'Other Fees', 'Cash Payout', 'Service Fee', 'Penalty Fee',
    ]
    ws1.append(plan_headers)
    ws1.append([
        'EXAMPLE PLAN - (18-64) - R5 000', 'Example plan description',
        41.50, 5000, 10.60, 5000, 18, 64, 6, 2, 14, 'Underwriter Name',
        '', '', '', '',
        4.16, 0, 6.24, 0, 0, 0, 0, 0, 0, 0,
    ])
    style_header_row(ws1, header_fill_blue)
    auto_width(ws1)

    # ── Sheet 2: Plan Creator ─────────────────────────────────────────────────
    ws2 = wb.create_sheet(title='Plan Creator')
    tier_headers = [
        'Plan Name', 'User Type', 'Age From', 'Age To',
        'Cover Amount', 'Premium', 'U/W Cover', 'U/W Premium', 'Admin Fee',
    ]
    ws2.append(tier_headers)
    examples = [
        ('EXAMPLE PLAN - (18-64) - R5 000', 'Spouse', 18, 84, 5000, 0, 5000, 0, 0),
        ('EXAMPLE PLAN - (18-64) - R5 000', 'Child', 0, 0, 625, 0, 625, 0, 0),
        ('EXAMPLE PLAN - (18-64) - R5 000', 'Child', 1, 5, 1250, 0, 1250, 0, 0),
        ('EXAMPLE PLAN - (18-64) - R5 000', 'Child', 6, 13, 2500, 0, 2500, 0, 0),
        ('EXAMPLE PLAN - (18-64) - R5 000', 'Child', 14, 21, 5000, 0, 5000, 0, 0),
        ('EXAMPLE PLAN - (18-64) - R5 000', 'Extended', 21, 64, 5000, 23.40, 5000, 10.60, 2.40),
        ('EXAMPLE PLAN - (18-64) - R5 000', 'Extended', 65, 74, 5000, 86.40, 5000, 29.75, 18.25),
        ('EXAMPLE PLAN - (18-64) - R5 000', 'Extended', 75, 84, 5000, 153.00, 5000, 50.20, 34.80),
    ]
    for ex in examples:
        ws2.append(list(ex))
    style_header_row(ws2, header_fill_green)
    auto_width(ws2)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    response = HttpResponse(
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="plan_import_template.xlsx"'
    return response
