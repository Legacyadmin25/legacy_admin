"""
AI-Assisted Branch Data Importer.

Allows Branch Owners & Administrators to add/import member & policy data into a Branch
from:
  - Multi-tab Excel workbooks (.xlsx) — including LGGS-style multi-scheme workbooks
  - CSV files (.csv)
  - PDF policy schedules (.pdf, via Google Gemini multimodal extraction)
  - Pasted schedule text (tab/CSV or unstructured via AI)

Features:
  - POPIA-safe Zero-PII AI schema mapping for spreadsheets (headers + redacted samples only)
  - Pluggable AI provider: Google Gemini (gemini-4-hydrogen / neon / carbon), OpenAI, Local LLM, or Heuristic
  - Row-level Col-Y data quality validation (13-digit SA ID Luhn checksum, DOB, relationship, plan)
  - HTMX inline row editing & re-validation in staging preview
  - Atomic commit into Branch -> Scheme -> Plan -> Member + Policy (with -1/-2 & /1//2 sub-policy linking) + Dependents
"""
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from difflib import get_close_matches
import io
import logging
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import load_workbook

from branches.models import Branch
from config.permissions import (
    can_use_ai_branch_import,
    filter_by_user_scope,
    get_user_branches,
)
from import_data.models import BranchAIImportBatch, BranchAIImportRow, ImportLog
from members.models import Dependent, Member, Policy
from members.utils_public_enrollment import extract_dob_from_id, extract_gender_from_id
from reports.services import normalize_relationship, validate_insured_life
from schemes.models import Plan, Scheme
from schemes.services_plan_catalog import resolve_plan_by_code
from settings_app.models import AISettings
from settings_app.utils.ai_providers import (
    ai_extract_schedule_from_unstructured,
    ai_map_branch_columns,
    get_active_ai_config,
)

logger = logging.getLogger(__name__)

# Non-member utility/summary sheet patterns to auto-skip in multi-tab workbooks
UTILITY_SHEET_KEYWORDS = (
    'start here',
    'paid policies',
    'bordereau',
    'profit',
    'reconciliation',
    'potential premiums',
    'master policy index',
    'rates',
    'plan rules',
    'ultimate uw',
    'summary',
    'instructions',
)


def _is_utility_sheet(sheet_name):
    low = (sheet_name or '').strip().lower()
    return any(k in low for k in UTILITY_SHEET_KEYWORDS)


def _clean_cell(val):
    if val is None:
        return ''
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    s = str(val).strip()
    if s.endswith('.0') and s[:-2].isdigit():
        s = s[:-2]
    return s


def _parse_date_str(value):
    raw = (value or '').strip()
    if not raw:
        return None
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%Y/%m/%d', '%d-%m-%Y', '%m/%d/%Y', '%d %b %Y'):
        try:
            return datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            continue
    return None


def _parse_decimal_opt(value):
    raw = str(value or '').replace('R', '').replace(',', '').replace(' ', '').strip()
    if not raw:
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _normalize_gender(value):
    low = (value or '').strip().lower()
    if low in ('f', 'female'):
        return 'Female'
    if low in ('m', 'male'):
        return 'Male'
    return 'Female'


def _normalize_policy_status(value):
    low = (value or '').strip().lower()
    if 'lapse' in low:
        return 'lapsed'
    if 'cancel' in low:
        return 'cancelled'
    if 'wait' in low:
        return 'waiting'
    if 'grace' in low:
        return 'grace'
    if 'claim' in low:
        return 'claimed'
    return 'active'


def _fuzzy_match_plan(plan_name, plans_by_lower, plan_keys, plan_code='', plans_by_code=None, branch=None):
    """
    Match a policy row against existing Plans:
      1. Exact Plan Code (`template_code`) in the branch or central catalog
      2. Exact Plan Code entered directly into the `plan_name` cell
      3. Exact Plan Name (case-insensitive)
      4. Fuzzy Plan Name (rapidfuzz / difflib)
    """
    code_lookup = plans_by_code or {}
    clean_code = (plan_code or '').strip().upper()
    if clean_code:
        if clean_code in code_lookup:
            return code_lookup[clean_code]
        central = resolve_plan_by_code(clean_code, branch=branch, prefer_master=False)
        if central:
            return central

    raw = (plan_name or '').strip()
    if not raw:
        return None
    raw_upper = raw.upper()
    if raw_upper in code_lookup:
        return code_lookup[raw_upper]

    raw_lower = raw.lower()
    if raw_lower in plans_by_lower:
        return plans_by_lower[raw_lower]

    # Try rapidfuzz if installed, otherwise stdlib difflib
    try:
        from rapidfuzz import process as rf_process
        match = rf_process.extractOne(raw_lower, plan_keys, score_cutoff=78)
        if match:
            return plans_by_lower[match[0]]
    except ImportError:
        matches = get_close_matches(raw_lower, plan_keys, n=1, cutoff=0.72)
        if matches:
            return plans_by_lower[matches[0]]
    return None


def _read_excel_sheets(uploaded_file, max_rows_per_sheet=500):
    """Read member-schedule tabs from an uploaded .xlsx workbook."""
    wb = load_workbook(uploaded_file, data_only=True, read_only=True)
    sheets_data = []
    for name in wb.sheetnames:
        if _is_utility_sheet(name):
            continue
        ws = wb[name]
        rows_iter = ws.iter_rows(values_only=True)
        header_row = None
        header_idx = 0
        # Locate header row within first 10 rows
        for idx, row in enumerate(rows_iter, start=1):
            if idx > 10:
                break
            non_empty = [_clean_cell(c) for c in row if _clean_cell(c)]
            joined = ' '.join(non_empty).lower()
            if len(non_empty) >= 3 and any(k in joined for k in ('policy', 'surname', 'name', 'id number', 'plan')):
                header_row = [_clean_cell(c) or f'Col_{i+1}' for i, c in enumerate(row)]
                header_idx = idx
                break
        if not header_row:
            continue

        records = []
        for offset, row in enumerate(rows_iter, start=header_idx + 1):
            if len(records) >= max_rows_per_sheet:
                break
            if not row or not any(_clean_cell(c) for c in row):
                continue
            rec = {}
            for i, col_name in enumerate(header_row):
                rec[col_name] = _clean_cell(row[i]) if i < len(row) else ''
            rec['__row_number__'] = offset
            records.append(rec)

        if records:
            sheets_data.append({
                'sheet_name': name,
                'headers': header_row,
                'records': records,
            })
    wb.close()
    return sheets_data


def _read_csv_file(uploaded_file, max_rows=1000):
    text = uploaded_file.read().decode('utf-8-sig', errors='replace')
    reader = csv.DictReader(io.StringIO(text))
    headers = [h.strip() for h in (reader.fieldnames or []) if h and h.strip()]
    records = []
    for idx, row in enumerate(reader, start=2):
        if len(records) >= max_rows:
            break
        if not any((v or '').strip() for v in row.values()):
            continue
        cleaned = {k.strip(): (v or '').strip() for k, v in row.items() if k}
        cleaned['__row_number__'] = idx
        records.append(cleaned)
    return [{'sheet_name': uploaded_file.name or 'CSV', 'headers': headers, 'records': records}] if records else []


def _stage_normalized_row(batch, sheet_name, row_number, mapped_vals, plans_by_lower, plan_keys, default_scheme_name='', plans_by_code=None):
    """Validate and create a BranchAIImportRow instance (unsaved, for bulk_create)."""
    rel = normalize_relationship(mapped_vals.get('relationship_type', 'Main member'))
    first_name = (mapped_vals.get('first_name') or '').strip()
    last_name = (mapped_vals.get('last_name') or '').strip()
    # Handle single combined "Full Name" when surname column is absent
    if first_name and not last_name and ' ' in first_name:
        parts = first_name.split()
        first_name, last_name = ' '.join(parts[:-1]), parts[-1]

    id_number = (mapped_vals.get('id_number') or '').strip()
    passport_number = (mapped_vals.get('passport_number') or '').strip()
    dob_str = (mapped_vals.get('date_of_birth') or '').strip()
    dob_obj = _parse_date_str(dob_str)
    if not dob_obj and id_number and len(id_number) == 13 and id_number.isdigit():
        dob_obj = extract_dob_from_id(id_number)
        if dob_obj:
            dob_str = dob_obj.isoformat()

    gender = (mapped_vals.get('gender') or '').strip()
    if not gender and id_number and len(id_number) == 13 and id_number.isdigit():
        g_code = extract_gender_from_id(id_number)
        gender = 'Male' if g_code == 'M' else ('Female' if g_code == 'F' else '')

    plan_code = (mapped_vals.get('plan_code') or '').strip().upper()
    plan_name = (mapped_vals.get('plan_name') or '').strip()
    matched_plan = _fuzzy_match_plan(
        plan_name,
        plans_by_lower,
        plan_keys,
        plan_code=plan_code,
        plans_by_code=plans_by_code,
        branch=batch.branch,
    )
    if matched_plan and not plan_name:
        plan_name = matched_plan.name

    uw_cover = _parse_decimal_opt(mapped_vals.get('underwriter_cover'))
    uw_prem = _parse_decimal_opt(mapped_vals.get('underwriter_premium'))
    retail_prem = _parse_decimal_opt(mapped_vals.get('retail_premium'))
    if matched_plan:
        if uw_cover is None:
            uw_cover = matched_plan.main_uw_cover
        if uw_prem is None:
            uw_prem = matched_plan.main_uw_premium
        if retail_prem is None:
            retail_prem = matched_plan.premium or matched_plan.main_premium

    val_status, val_notes = validate_insured_life(
        relationship=rel,
        first_name=first_name,
        last_name=last_name,
        id_number=id_number,
        passport_number=passport_number,
        dob=dob_obj,
        plan_name=plan_name or (matched_plan.name if matched_plan else ''),
    )

    scheme_name = (mapped_vals.get('scheme_name') or '').strip() or default_scheme_name
    policy_no = (mapped_vals.get('policy_number') or '').strip()
    if not policy_no:
        val_status = 'ERROR'
        val_notes = (val_notes + '; ' if val_notes != 'OK' else '') + 'Missing Policy Number'

    return BranchAIImportRow(
        batch=batch,
        sheet_name=sheet_name[:120],
        row_number=row_number,
        include_in_import=(val_status != 'ERROR'),
        scheme_name=scheme_name[:200],
        member_branch=(mapped_vals.get('member_branch') or '')[:120],
        policy_number=policy_no[:80],
        underwriter_policy_number=(mapped_vals.get('underwriter_policy_number') or '').strip()[:100],
        relationship_type=rel[:50],
        first_name=first_name[:255],
        last_name=last_name[:255],
        id_number=id_number[:30],
        passport_number=passport_number[:50],
        date_of_birth=dob_str[:30],
        gender=gender[:20],
        phone_number=(mapped_vals.get('phone_number') or '')[:30],
        email=(mapped_vals.get('email') or '')[:255],
        address=(mapped_vals.get('address') or '')[:255],
        city=(mapped_vals.get('city') or '')[:100],
        province=(mapped_vals.get('province') or '')[:100],
        postal_code=(mapped_vals.get('postal_code') or '')[:20],
        inception_date=(mapped_vals.get('inception_date') or '')[:30],
        start_date=(mapped_vals.get('start_date') or '')[:30],
        cover_date=(mapped_vals.get('cover_date') or '')[:30],
        policy_status=_normalize_policy_status(mapped_vals.get('policy_status')),
        plan_name=plan_name[:200],
        matched_plan=matched_plan,
        underwriter_cover=uw_cover,
        underwriter_premium=uw_prem,
        retail_premium=retail_prem,
        validation_status=val_status,
        validation_notes=val_notes,
        raw_payload={k: v for k, v in mapped_vals.items() if k != '__row_number__'},
    )


def _recompute_batch_counts(batch):
    rows = batch.rows.all()
    batch.total_rows = rows.count()
    batch.valid_rows = rows.filter(validation_status='OK').count()
    batch.warning_rows = rows.filter(validation_status='WARNING').count()
    batch.error_rows = rows.filter(validation_status='ERROR').count()
    batch.save(update_fields=['total_rows', 'valid_rows', 'warning_rows', 'error_rows'])


@login_required
def branch_ai_import_upload(request):
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('You do not have permission to import branch data.')

    branches = get_user_branches(request.user).order_by('name')
    schemes = filter_by_user_scope(Scheme.objects.select_related('branch').order_by('name'), request.user, Scheme)
    ai_config = get_active_ai_config()
    ai_settings = AISettings.get_settings()

    if request.method == 'POST':
        branch_id = request.POST.get('branch')
        default_scheme_id = request.POST.get('default_scheme') or None
        provider_choice = (request.POST.get('ai_provider') or ai_config['provider']).strip().lower()
        pasted_text = (request.POST.get('pasted_schedule') or '').strip()
        uploaded_file = request.FILES.get('import_file')
        multimodal_consent = request.POST.get('multimodal_consent') == 'on'

        branch = branches.filter(pk=branch_id).first()
        if not branch:
            messages.error(request, 'Please select an accessible target Branch.')
            return redirect('import_data:branch_ai_import')

        default_scheme = schemes.filter(pk=default_scheme_id, branch=branch).first() if default_scheme_id else None
        branch_plans = list(Plan.objects.filter(scheme__branch=branch, is_active=True).select_related('scheme'))
        plans_by_lower = {p.name.strip().lower(): p for p in branch_plans}
        plans_by_code = {p.template_code.strip().upper(): p for p in branch_plans if p.template_code}
        plan_keys = list(plans_by_lower.keys())
        plan_names = [f'{p.template_code} - {p.name}' if p.template_code else p.name for p in branch_plans]

        if not uploaded_file and not pasted_text:
            messages.error(request, 'Please upload an Excel (.xlsx), CSV, or PDF file, or paste schedule data.')
            return redirect('import_data:branch_ai_import')

        try:
            if uploaded_file:
                filename = uploaded_file.name or ''
                lower_name = filename.lower()
                if lower_name.endswith('.pdf'):
                    if not (multimodal_consent or ai_settings.allow_multimodal_pii_extraction):
                        messages.error(
                            request,
                            'POPIA Consent Required: tick the multimodal extraction consent box (or enable it in AI Privacy Controls) before sending PDFs to AI.',
                        )
                        return redirect('import_data:branch_ai_import')
                    extracted, provider_used, model_used = ai_extract_schedule_from_unstructured(
                        uploaded_file.read(),
                        mime_type='application/pdf',
                        available_plans=plan_names,
                        provider_override=provider_choice,
                        user=request.user,
                    )
                    batch = BranchAIImportBatch.objects.create(
                        branch=branch,
                        default_scheme=default_scheme,
                        source_type='pdf',
                        source_filename=filename[:255],
                        ai_provider_used=provider_used,
                        ai_model_used=model_used,
                        popia_zero_pii_mode=False,
                        detected_sheets=['PDF Extract'],
                        ai_notes=extracted.notes,
                        created_by=request.user,
                    )
                    staged = [
                        _stage_normalized_row(
                            batch, 'PDF Extract', idx, r.model_dump(),
                            plans_by_lower, plan_keys,
                            default_scheme_name=extracted.detected_scheme_name or (default_scheme.name if default_scheme else ''),
                            plans_by_code=plans_by_code,
                        )
                        for idx, r in enumerate(extracted.rows, start=1)
                    ]
                    BranchAIImportRow.objects.bulk_create(staged)
                    _recompute_batch_counts(batch)
                    messages.success(request, f'Extracted {len(staged)} row(s) from PDF using {provider_used} ({model_used}).')
                    return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

                # Excel (.xlsx) or CSV (.csv) — Zero-PII Schema Mapping Mode
                source_type = 'xlsx' if lower_name.endswith('.xlsx') else 'csv'
                sheets = _read_excel_sheets(uploaded_file) if source_type == 'xlsx' else _read_csv_file(uploaded_file)
                if not sheets:
                    messages.error(request, 'No valid policy schedule rows were detected in the uploaded file.')
                    return redirect('import_data:branch_ai_import')

                # Map headers using the first representative sheet (Zero-PII!)
                first_sheet = sheets[0]
                mapping_obj, provider_used, model_used = ai_map_branch_columns(
                    headers=first_sheet['headers'],
                    sample_rows=first_sheet['records'][:4],
                    available_plans=plan_names,
                    sheet_name=first_sheet['sheet_name'],
                    provider_override=provider_choice,
                    user=request.user,
                )

                batch = BranchAIImportBatch.objects.create(
                    branch=branch,
                    default_scheme=default_scheme,
                    source_type=source_type,
                    source_filename=filename[:255],
                    ai_provider_used=provider_used,
                    ai_model_used=model_used,
                    popia_zero_pii_mode=True,
                    detected_sheets=[s['sheet_name'] for s in sheets],
                    column_mapping=mapping_obj.column_map,
                    ai_notes=mapping_obj.notes,
                    created_by=request.user,
                )

                staged_rows = []
                for sheet in sheets:
                    s_name = sheet['sheet_name']
                    guessed_scheme = (
                        default_scheme.name
                        if default_scheme
                        else (s_name[:-5].replace('_', ' ').strip() if s_name.lower().endswith('_lggs') else mapping_obj.detected_scheme_name)
                    )
                    # Build per-sheet column map if headers differ slightly across tabs
                    s_map = dict(mapping_obj.column_map)
                    if set(sheet['headers']) != set(first_sheet['headers']):
                        from settings_app.utils.ai_providers import heuristic_map_columns
                        h_map = heuristic_map_columns(sheet['headers'], sheet_name=s_name).column_map
                        s_map = {**h_map, **{k: v for k, v in s_map.items() if v in sheet['headers']}}

                    for rec in sheet['records']:
                        mapped_vals = {
                            canonical: rec.get(src_col, '')
                            for canonical, src_col in s_map.items()
                        }
                        staged_rows.append(
                            _stage_normalized_row(
                                batch, s_name, rec.get('__row_number__', 1), mapped_vals,
                                plans_by_lower, plan_keys,
                                default_scheme_name=guessed_scheme,
                                plans_by_code=plans_by_code,
                            )
                        )

                BranchAIImportRow.objects.bulk_create(staged_rows, batch_size=500)
                _recompute_batch_counts(batch)
                messages.success(
                    request,
                    f'Staged {len(staged_rows)} row(s) across {len(sheets)} sheet(s) using {provider_used} ({model_used}) in POPIA Zero-PII mode.',
                )
                return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

            else:
                # Pasted Schedule Text: try tabular CSV/TSV first (Zero-PII), else AI text extraction
                lines = [ln for ln in pasted_text.splitlines() if ln.strip()]
                delimiter = '\t' if ('\t' in lines[0]) else (',' if ',' in lines[0] else None)
                if delimiter and len(lines) >= 2:
                    reader = csv.DictReader(io.StringIO(pasted_text), delimiter=delimiter)
                    headers = [h.strip() for h in (reader.fieldnames or []) if h and h.strip()]
                    records = [
                        {**{k.strip(): (v or '').strip() for k, v in r.items() if k}, '__row_number__': idx}
                        for idx, r in enumerate(reader, start=2)
                        if any((v or '').strip() for v in r.values())
                    ]
                    mapping_obj, provider_used, model_used = ai_map_branch_columns(
                        headers=headers,
                        sample_rows=records[:4],
                        available_plans=plan_names,
                        sheet_name='Pasted Table',
                        provider_override=provider_choice,
                        user=request.user,
                    )
                    batch = BranchAIImportBatch.objects.create(
                        branch=branch,
                        default_scheme=default_scheme,
                        source_type='text',
                        source_filename='Pasted Table',
                        ai_provider_used=provider_used,
                        ai_model_used=model_used,
                        popia_zero_pii_mode=True,
                        detected_sheets=['Pasted Table'],
                        column_mapping=mapping_obj.column_map,
                        ai_notes=mapping_obj.notes,
                        created_by=request.user,
                    )
                    staged_rows = [
                        _stage_normalized_row(
                            batch, 'Pasted Table', rec['__row_number__'],
                            {c: rec.get(src, '') for c, src in mapping_obj.column_map.items()},
                            plans_by_lower, plan_keys,
                            default_scheme_name=default_scheme.name if default_scheme else mapping_obj.detected_scheme_name,
                            plans_by_code=plans_by_code,
                        )
                        for rec in records
                    ]
                else:
                    if not (multimodal_consent or ai_settings.allow_multimodal_pii_extraction):
                        messages.error(request, 'POPIA Consent Required to send unstructured pasted text to AI.')
                        return redirect('import_data:branch_ai_import')
                    extracted, provider_used, model_used = ai_extract_schedule_from_unstructured(
                        pasted_text,
                        mime_type='text/plain',
                        available_plans=plan_names,
                        provider_override=provider_choice,
                        user=request.user,
                    )
                    batch = BranchAIImportBatch.objects.create(
                        branch=branch,
                        default_scheme=default_scheme,
                        source_type='text',
                        source_filename='Pasted Unstructured Text',
                        ai_provider_used=provider_used,
                        ai_model_used=model_used,
                        popia_zero_pii_mode=False,
                        detected_sheets=['AI Extract'],
                        ai_notes=extracted.notes,
                        created_by=request.user,
                    )
                    staged_rows = [
                        _stage_normalized_row(
                            batch, 'AI Extract', idx, r.model_dump(),
                            plans_by_lower, plan_keys,
                            default_scheme_name=extracted.detected_scheme_name or (default_scheme.name if default_scheme else ''),
                            plans_by_code=plans_by_code,
                        )
                        for idx, r in enumerate(extracted.rows, start=1)
                    ]

                BranchAIImportRow.objects.bulk_create(staged_rows, batch_size=500)
                _recompute_batch_counts(batch)
                messages.success(request, f'Staged {len(staged_rows)} row(s) for review.')
                return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

        except Exception as exc:
            logger.exception('AI branch import staging failed')
            messages.error(request, f'Could not analyze branch import: {exc}')
            return redirect('import_data:branch_ai_import')

    recent_batches = BranchAIImportBatch.objects.filter(branch__in=branches).select_related('branch', 'default_scheme')[:10]
    return render(request, 'import_data/branch_ai_import.html', {
        'branches': branches,
        'schemes': schemes,
        'ai_config': ai_config,
        'ai_settings': ai_settings,
        'recent_batches': recent_batches,
    })


@login_required
def branch_ai_import_preview(request, batch_id):
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('You do not have permission to review branch AI imports.')

    branches = get_user_branches(request.user)
    batch = get_object_or_404(BranchAIImportBatch.objects.select_related('branch', 'default_scheme'), pk=batch_id, branch__in=branches)
    status_filter = request.GET.get('status', '').strip().upper()
    rows_qs = batch.rows.select_related('matched_plan')
    if status_filter in ('OK', 'WARNING', 'ERROR'):
        rows_qs = rows_qs.filter(validation_status=status_filter)

    branch_plans = Plan.objects.filter(scheme__branch=batch.branch, is_active=True).select_related('scheme').order_by('scheme__name', 'name')
    return render(request, 'import_data/branch_ai_import_preview.html', {
        'batch': batch,
        'rows': rows_qs[:300],
        'total_filtered': rows_qs.count(),
        'status_filter': status_filter,
        'branch_plans': branch_plans,
    })


@login_required
@require_POST
def branch_ai_import_row_update(request, row_id):
    """HTMX endpoint to edit a staged row inline and immediately re-run Col-Y validation."""
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    row = get_object_or_404(BranchAIImportRow.objects.select_related('batch__branch'), pk=row_id, batch__branch__in=branches)

    row.include_in_import = request.POST.get('include_in_import') == 'on'
    row.policy_number = (request.POST.get('policy_number') or row.policy_number).strip()
    row.first_name = (request.POST.get('first_name') or row.first_name).strip()
    row.last_name = (request.POST.get('last_name') or row.last_name).strip()
    row.id_number = (request.POST.get('id_number') or '').strip()
    row.plan_name = (request.POST.get('plan_name') or row.plan_name).strip()
    plan_id = request.POST.get('matched_plan')
    if plan_id:
        row.matched_plan = Plan.objects.filter(pk=plan_id, scheme__branch=row.batch.branch).first()
        if row.matched_plan:
            row.plan_name = row.matched_plan.name

    dob_obj = _parse_date_str(row.date_of_birth)
    if not dob_obj and row.id_number and len(row.id_number) == 13 and row.id_number.isdigit():
        dob_obj = extract_dob_from_id(row.id_number)
        if dob_obj:
            row.date_of_birth = dob_obj.isoformat()

    val_status, val_notes = validate_insured_life(
        relationship=row.relationship_type,
        first_name=row.first_name,
        last_name=row.last_name,
        id_number=row.id_number,
        passport_number=row.passport_number,
        dob=dob_obj,
        plan_name=row.plan_name,
    )
    if not row.policy_number:
        val_status = 'ERROR'
        val_notes = (val_notes + '; ' if val_notes != 'OK' else '') + 'Missing Policy Number'

    row.validation_status = val_status
    row.validation_notes = val_notes
    row.save()
    _recompute_batch_counts(row.batch)

    if request.headers.get('HX-Request') == 'true':
        branch_plans = Plan.objects.filter(scheme__branch=row.batch.branch, is_active=True).order_by('name')
        return render(request, 'import_data/partials/branch_ai_row.html', {
            'row': row,
            'branch_plans': branch_plans,
        })
    return redirect('import_data:branch_ai_import_preview', batch_id=row.batch_id)


@login_required
@require_POST
def branch_ai_import_commit(request, batch_id):
    """Atomically commit validated staged rows into Branch -> Scheme -> Plan -> Member -> Policy & Dependents."""
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    batch = get_object_or_404(BranchAIImportBatch.objects.select_related('branch', 'default_scheme'), pk=batch_id, branch__in=branches)
    if batch.status == 'COMMITTED':
        messages.info(request, f'Batch #{batch.pk} has already been committed.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    auto_create_schemes = request.POST.get('auto_create_schemes') == 'on'
    skip_errors = request.POST.get('skip_errors', 'on') == 'on'

    rows_qs = batch.rows.filter(include_in_import=True).select_related('matched_plan')
    if skip_errors:
        rows_qs = rows_qs.exclude(validation_status='ERROR')

    rows = list(rows_qs)
    if not rows:
        messages.warning(request, 'No eligible rows selected to commit.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    policies_created = 0
    dependents_created = 0
    scheme_cache = {s.name.strip().lower(): s for s in Scheme.objects.filter(branch=batch.branch)}
    policy_lookup = {}

    def _get_or_create_scheme(name):
        clean_name = (name or '').strip()
        if not clean_name:
            return batch.default_scheme
        low = clean_name.lower()
        if low in scheme_cache:
            return scheme_cache[low]
        existing = Scheme.objects.filter(name__iexact=clean_name).first()
        if existing:
            scheme_cache[low] = existing
            return existing
        if not auto_create_schemes:
            return batch.default_scheme
        prefix = re.sub(r'[^A-Z0-9]', '', clean_name.upper())[:6] or 'SCH'
        created = Scheme.objects.create(
            branch=batch.branch,
            name=clean_name,
            prefix=prefix,
            registration_no='PENDING',
            fsp_number='PENDING',
            email=f'{prefix.lower()}@placeholder.local',
            phone='0000000000',
            debit_order_no='PENDING',
            account_no='PENDING',
            active=True,
        )
        scheme_cache[low] = created
        return created

    def _get_or_create_plan(scheme, row):
        if row.matched_plan_id:
            return row.matched_plan
        if not scheme or not row.plan_name:
            return None
        existing = Plan.objects.filter(scheme=scheme, name__iexact=row.plan_name).first()
        if existing:
            return existing
        return Plan.objects.create(
            scheme=scheme,
            name=row.plan_name[:100],
            premium=row.retail_premium or row.underwriter_premium or Decimal('0.00'),
            main_premium=row.retail_premium or row.underwriter_premium or Decimal('0.00'),
            main_cover=row.underwriter_cover or Decimal('0.00'),
            main_uw_cover=row.underwriter_cover or Decimal('0.00'),
            main_uw_premium=row.underwriter_premium or Decimal('0.00'),
            is_active=True,
        )

    main_rows = [r for r in rows if r.relationship_type.lower().startswith('main')]
    dep_rows = [r for r in rows if not r.relationship_type.lower().startswith('main')]

    with transaction.atomic():
        # Pass 1: Main Member Policies
        for r in main_rows:
            scheme = _get_or_create_scheme(r.scheme_name)
            if not scheme:
                continue
            plan = _get_or_create_plan(scheme, r)
            dob = _parse_date_str(r.date_of_birth) or date(1980, 1, 1)
            member = Member.objects.create(
                first_name=r.first_name or 'Unknown',
                last_name=r.last_name or 'Member',
                id_number=r.id_number or None,
                passport_number=r.passport_number or '',
                gender=_normalize_gender(r.gender),
                date_of_birth=dob,
                phone_number=r.phone_number or '0000000000',
                email=r.email or '',
                physical_address_line_1=r.address or '',
                physical_address_city=r.city or '',
                physical_address_postal_code=r.postal_code or '',
            )
            base_no = Policy.extract_base_policy_number(r.policy_number)
            # Avoid colliding on unique Policy.policy_number if re-imported
            unique_pol_no = r.policy_number[:20]
            if Policy.objects.filter(policy_number=unique_pol_no).exists():
                unique_pol_no = None  # Let Policy.save() generate unique code while preserving membership_number

            policy = Policy.objects.create(
                member=member,
                scheme=scheme,
                plan=plan,
                policy_number=unique_pol_no,
                membership_number=r.policy_number[:50],
                underwriter_policy_number=(r.underwriter_policy_number or '').strip()[:100],
                unique_policy_number=r.policy_number[:50],
                base_policy_number=base_no[:50],
                member_branch=r.member_branch[:120],
                status=_normalize_policy_status(r.policy_status),
                inception_date=_parse_date_str(r.inception_date),
                start_date=_parse_date_str(r.start_date) or _parse_date_str(r.inception_date),
                cover_date=_parse_date_str(r.cover_date),
                cover_amount=r.underwriter_cover or (plan.main_cover if plan else Decimal('0.00')),
                premium_amount=r.retail_premium or (plan.premium if plan else Decimal('0.00')),
                is_complete=True,
            )
            policy_lookup[(scheme.pk, r.policy_number.strip().upper())] = policy
            policies_created += 1

        # Pass 2: Link -1/-2 and /1//2 sub-policies to their parent base policy
        for (scheme_pk, pol_key), policy in policy_lookup.items():
            base_key = (policy.base_policy_number or '').strip().upper()
            if base_key and base_key != pol_key:
                parent = policy_lookup.get((scheme_pk, base_key))
                if not parent:
                    parent = Policy.objects.filter(scheme_id=scheme_pk, base_policy_number__iexact=base_key).exclude(pk=policy.pk).order_by('id').first()
                if parent and parent.pk != policy.pk:
                    policy.parent_policy = parent
                    policy.save(update_fields=['parent_policy'])

        # Pass 3: Dependents attached to matching Policy
        for r in dep_rows:
            scheme = _get_or_create_scheme(r.scheme_name)
            pol_key = r.policy_number.strip().upper()
            policy = policy_lookup.get((scheme.pk, pol_key)) if scheme else None
            if not policy and scheme:
                policy = Policy.objects.filter(
                    scheme=scheme,
                ).filter(
                    membership_number__iexact=r.policy_number
                ).first() or Policy.objects.filter(
                    scheme=scheme,
                    policy_number__iexact=r.policy_number,
                ).first()
            if not policy:
                continue

            Dependent.objects.create(
                policy=policy,
                relationship=r.relationship_type or 'Extended',
                first_name=r.first_name or 'Unknown',
                last_name=r.last_name or policy.member.last_name,
                id_number=r.id_number or '',
                gender=_normalize_gender(r.gender),
                date_of_birth=_parse_date_str(r.date_of_birth) or date(2000, 1, 1),
            )
            dependents_created += 1

        batch.status = 'COMMITTED'
        batch.committed_policies = policies_created
        batch.committed_dependents = dependents_created
        batch.committed_at = timezone.now()
        batch.save(update_fields=['status', 'committed_policies', 'committed_dependents', 'committed_at'])

        ImportLog.objects.create(
            import_type='ai_branch',
            category='policy',
            subtype=f'ai_{batch.ai_provider_used}',
            filename=batch.source_filename or f'AI Batch #{batch.pk}',
            records_processed=len(rows),
            records_successful=policies_created + dependents_created,
            records_failed=max(0, len(rows) - (policies_created + dependents_created)),
            status='completed',
            created_by=request.user,
        )

    messages.success(
        request,
        f'Committed Batch #{batch.pk} to {batch.branch.name}: {policies_created} policy(s) and {dependents_created} dependent(s) created.',
    )
    return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)
