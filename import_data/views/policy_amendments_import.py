# import_data/views/policy_amendments_import.py

import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import io
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from openpyxl import load_workbook

from branches.banks import resolve_canonical_bank_name
from branches.models import Bank
from config.permissions import (
    can_use_ai_branch_import,
    filter_by_user_scope,
    is_read_only_user,
    user_has_role,
)
from import_data.forms import PolicyAmendmentUploadForm
from import_data.models import PolicyAmendmentImport, PolicyAmendmentRowLog
from members.models import Beneficiary, Dependent, Policy, PolicyNote
from members.services_policy_pricing import (
    calculate_age,
    get_plan_retail_base_premium,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from members.utils_public_enrollment import extract_dob_from_id, extract_gender_from_id
from reports.services import luhn_sa_id_valid, normalize_relationship
from schemes.models import Plan


LIFE_AND_PLAN_ACTIONS = {'ADD_DEPENDENT', 'ADD_SPOUSE', 'CHANGE_PLAN'}

VALID_ACTIONS = {
    'ADD_DEPENDENT',
    'REMOVE_DEPENDENT',
    'ADD_SPOUSE',
    'UPDATE_SPOUSE',
    'REMOVE_SPOUSE',
    'CHANGE_PLAN',
    'UPDATE_UW_POLICY_NO',
    'UPDATE_MEMBER',
    'ADD_BENEFICIARY',
    'REPLACE_BENEFICIARY',
    'UPDATE_PAYMENT',
    'CANCEL',
    'REINSTATE',
}

LEGACY_ALLOWED_POLICY_FIELDS = {
    'premium_amount',
    'cover_date',
    'inception_date',
    'start_date',
    'underwriter_policy_number',
    'status',
    'servicing_notes',
    'member_branch',
}


def _require_amendments_import_access(user, write=False):
    if is_read_only_user(user):
        raise PermissionDenied('Read-only users cannot access bulk policy amendments.')
    if user.is_superuser or can_use_ai_branch_import(user) or user_has_role(user, 'Scheme Manager'):
        return
    raise PermissionDenied('You do not have permission to import policy amendments.')


def _normalize_header(raw):
    text = re.sub(r'[\s\-/]+', '_', str(raw or '').strip().lower())
    return re.sub(r'[^a-z0-9_]', '', text).strip('_')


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


def _mask_bank_account(value):
    raw = str(value or '').strip()
    if not raw:
        return ''
    if len(raw) >= 4:
        return f"****{raw[-4:]}"
    return '****'


def _next_month_first(today=None):
    today = today or timezone.now().date()
    if today.month == 12:
        return date(today.year + 1, 1, 1)
    return date(today.year, today.month + 1, 1)


def _parse_date_opt(raw):
    val = str(raw or '').strip()
    if not val:
        return None, False
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%Y/%m/%d', '%d-%m-%Y'):
        try:
            return datetime.strptime(val[:10], fmt).date(), True
        except ValueError:
            continue
    return None, False


def _normalize_gender_full(raw, id_number=''):
    val = (raw or '').strip().lower()
    if val in ('m', 'male'):
        return 'Male'
    if val in ('f', 'female'):
        return 'Female'
    if id_number:
        code = extract_gender_from_id(id_number)
        if code == 'M':
            return 'Male'
        if code == 'F':
            return 'Female'
    return ''


def _normalize_payment_method(raw):
    val = re.sub(r'[\s\-]+', '_', str(raw or '').strip().upper())
    aliases = {
        'EFT': 'EFT',
        'BANK_TRANSFER': 'EFT',
        'EASYPAY': 'EASYPAY',
        'EASY_PAY': 'EASYPAY',
        'DEBIT_ORDER': 'DEBIT_ORDER',
        'DEBIT': 'DEBIT_ORDER',
        'PAYFAST': 'PAYFAST',
    }
    return aliases.get(val, '')


def _read_amendment_rows(file_field):
    """
    Read uploaded .xlsx or .csv file into a list of normalized row dicts.
    Supports both Excel workbooks ('Amendments' sheet preferred) and CSV files.
    """
    name = (getattr(file_field, 'name', '') or '').lower()
    f = file_field.open('rb')
    try:
        raw_bytes = f.read()
    finally:
        f.close()

    rows = []
    if name.endswith('.xlsx'):
        wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        try:
            target_sheet = None
            for sheet_name in wb.sheetnames:
                if sheet_name.strip().lower() == 'amendments':
                    target_sheet = wb[sheet_name]
                    break
            if target_sheet is None:
                target_sheet = wb.active

            row_iter = target_sheet.iter_rows(values_only=True)
            header_row = next(row_iter, None)
            if not header_row:
                return []
            headers = [_normalize_header(h) for h in header_row]
            for excel_idx, values in enumerate(row_iter, start=2):
                cleaned = [_clean_cell(v) for v in values]
                if not any(cleaned):
                    continue
                row_dict = {
                    headers[i]: (cleaned[i] if i < len(cleaned) else '')
                    for i in range(len(headers))
                    if headers[i]
                }
                row_dict['__row_number__'] = excel_idx - 1
                rows.append(row_dict)
        finally:
            wb.close()
        return rows

    text = raw_bytes.decode('utf-8-sig')
    reader = csv.DictReader(io.StringIO(text))
    for csv_idx, raw_row in enumerate(reader, start=1):
        row_dict = {}
        for k, v in raw_row.items():
            if not k:
                continue
            row_dict[_normalize_header(k)] = _clean_cell(v)
        if not any(v for v in row_dict.values()):
            continue
        row_dict['__row_number__'] = csv_idx
        rows.append(row_dict)
    return rows


def _resolve_scoped_policy(user, ref):
    clean_ref = (ref or '').strip()
    if not clean_ref:
        return None
    base_qs = filter_by_user_scope(
        Policy.objects.select_related('member', 'scheme', 'plan', 'bank'),
        user,
        Policy,
    )
    return base_qs.filter(
        Q(membership_number__iexact=clean_ref)
        | Q(policy_number__iexact=clean_ref)
        | Q(underwriter_policy_number__iexact=clean_ref)
    ).first()


def _resolve_scheme_plan(scheme, plan_ref):
    clean_ref = (plan_ref or '').strip()
    if not clean_ref or not scheme:
        return None
    qs = Plan.objects.filter(scheme=scheme, is_active=True)
    match = qs.filter(template_code__iexact=clean_ref).first()
    if match:
        return match
    match = qs.filter(name__iexact=clean_ref).first()
    if match:
        return match
    return qs.filter(name__icontains=clean_ref).first()


def _estimate_plan_total_premium(policy, new_plan):
    base = get_plan_retail_base_premium(new_plan)
    extra = Decimal('0.00')
    member = policy.member
    if member and (member.spouse_first_name or '').strip():
        spouse_tier = resolve_dependent_tier(new_plan, 'Spouse', calculate_age(member.spouse_date_of_birth))
        if not spouse_tier['out_of_age_range']:
            extra += Decimal(str(spouse_tier['premium_amount'] or 0))
    for dep in policy.dependents.all():
        dep_tier = resolve_dependent_tier(new_plan, dep.relationship, calculate_age(dep.date_of_birth))
        if not dep_tier['out_of_age_range']:
            extra += Decimal(str(dep_tier['premium_amount'] or 0))
    return (base + extra).quantize(Decimal('0.01'))


def _find_matching_dependent(policy, row):
    id_num = re.sub(r'\s+', '', row.get('id_number', ''))
    first_name = (row.get('first_name') or '').strip().lower()
    last_name = (row.get('last_name') or '').strip().lower()
    rel_raw = (row.get('relationship') or '').strip()
    rel_norm = normalize_relationship(rel_raw) if rel_raw else ''

    deps = list(policy.dependents.all())
    if id_num:
        by_id = [d for d in deps if re.sub(r'\s+', '', d.id_number or '') == id_num]
        if by_id:
            return by_id[0]

    candidates = []
    for dep in deps:
        if first_name and (dep.first_name or '').strip().lower() != first_name:
            continue
        if last_name and (dep.last_name or '').strip().lower() != last_name:
            continue
        if rel_norm and (dep.relationship or '').strip().lower() != rel_norm.lower():
            continue
        if first_name or last_name:
            candidates.append(dep)
    return candidates[0] if candidates else None


def _evaluate_amendment_row(row, policy, apply=False, user=None):
    """
    Validate and optionally apply a single amendment row against a scoped Policy.
    Returns dict with keys: status ('ready'|'no_change'|'error'), action,
    effective_date, reason, diffs, errors, note_text, skip_policy_note.
    """
    raw_action = (row.get('action') or '').strip().upper().replace(' ', '_').replace('-', '_')
    reason = (row.get('reason') or '').strip()
    raw_eff = (row.get('effective_date') or '').strip()

    eff_date = None
    if raw_eff:
        eff_date, ok = _parse_date_opt(raw_eff)
        if not ok:
            return {
                'status': 'error',
                'action': raw_action or 'FIELD_UPDATE',
                'effective_date': raw_eff,
                'reason': reason,
                'diffs': {},
                'errors': {'effective_date': f"Invalid date '{raw_eff}' (use YYYY-MM-DD)."},
                'note_text': '',
                'skip_policy_note': False,
            }
    elif raw_action in LIFE_AND_PLAN_ACTIONS:
        eff_date = _next_month_first()

    effective_date_str = eff_date.isoformat() if eff_date else ''
    errors = {}
    diffs = {}
    note_text = ''
    skip_policy_note = False

    if raw_action and raw_action not in VALID_ACTIONS:
        return {
            'status': 'error',
            'action': raw_action,
            'effective_date': effective_date_str,
            'reason': reason,
            'diffs': {},
            'errors': {'action': f"Unsupported action '{raw_action}'."},
            'note_text': '',
            'skip_policy_note': False,
        }

    # 1. ADD_DEPENDENT
    if raw_action == 'ADD_DEPENDENT':
        rel_raw = (row.get('relationship') or '').strip() or 'Child'
        rel = normalize_relationship(rel_raw)
        if rel not in ('Child', 'Extended Family'):
            rel = 'Extended Family' if 'extend' in rel_raw.lower() else 'Child'
        first_name = (row.get('first_name') or '').strip()
        last_name = (row.get('last_name') or policy.member.last_name or '').strip()
        id_number = re.sub(r'\s+', '', row.get('id_number') or '')
        dob, dob_ok = _parse_date_opt(row.get('date_of_birth'))

        if row.get('date_of_birth') and not dob_ok:
            errors['date_of_birth'] = f"Invalid date of birth '{row.get('date_of_birth')}'."
        if id_number:
            if not luhn_sa_id_valid(id_number):
                errors['id_number'] = f"Invalid 13-digit SA ID checksum '{id_number}'."
            elif not dob:
                dob = extract_dob_from_id(id_number)
        if not first_name:
            errors['first_name'] = 'first_name is required for ADD_DEPENDENT.'
        if not dob:
            errors['date_of_birth'] = 'date_of_birth or valid 13-digit SA id_number is required.'

        gender = _normalize_gender_full(row.get('gender'), id_number=id_number) or 'Female'
        if errors:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': errors, 'note_text': '', 'skip_policy_note': False,
            }

        age = calculate_age(dob)
        tier = resolve_dependent_tier(policy.plan, rel, age)
        if tier['out_of_age_range']:
            rng = tier['allowed_age_range']
            msg = f"{rel} age {age} is outside allowed age band ({rng[0]}-{rng[1]})." if rng else f"{rel} age {age} not allowed on this plan."
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': {'age': msg}, 'note_text': '', 'skip_policy_note': False,
            }

        old_prem = Decimal(str(policy.premium_amount or get_plan_retail_base_premium(policy.plan) or 0)).quantize(Decimal('0.01'))
        dep_prem = Decimal(str(tier['premium_amount'] or 0)).quantize(Decimal('0.01'))
        est_new_prem = (old_prem + dep_prem).quantize(Decimal('0.01'))

        if apply:
            dep = Dependent.objects.create(
                policy=policy,
                relationship=rel,
                id_number=id_number,
                first_name=first_name,
                last_name=last_name,
                gender=gender,
                date_of_birth=dob,
                cover_amount=tier['cover_amount'],
                premium_amount=dep_prem,
            )
            pricing = recalculate_policy_pricing(policy, save=True)
            est_new_prem = pricing['total_premium']
            dep_label = f"{dep.first_name} {dep.last_name} ({dep.relationship}, +R{dep_prem:.2f}/mo)"
        else:
            dep_label = f"{first_name} {last_name} ({rel}, +R{dep_prem:.2f}/mo)"

        diffs['dependent_added'] = ['None', dep_label]
        if est_new_prem != old_prem:
            diffs['premium_amount'] = [f"R{old_prem:.2f}", f"R{est_new_prem:.2f}"]
        note_text = f"Bulk amendment ADD_DEPENDENT: {dep_label}. Premium R{old_prem:.2f} -> R{est_new_prem:.2f}."

    # 2. REMOVE_DEPENDENT
    elif raw_action == 'REMOVE_DEPENDENT':
        target_dep = _find_matching_dependent(policy, row)
        if not target_dep:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': {'dependent': 'Matching dependent not found on policy.'},
                'note_text': '', 'skip_policy_note': False,
            }
        old_prem = Decimal(str(policy.premium_amount or 0)).quantize(Decimal('0.01'))
        dep_label = f"{target_dep.first_name} {target_dep.last_name} ({target_dep.relationship})"
        est_new_prem = max(Decimal('0.00'), old_prem - Decimal(str(target_dep.premium_amount or 0))).quantize(Decimal('0.01'))
        if apply:
            target_dep.delete()
            pricing = recalculate_policy_pricing(policy, save=True)
            est_new_prem = pricing['total_premium']

        diffs['dependent_removed'] = [dep_label, 'Removed']
        if est_new_prem != old_prem:
            diffs['premium_amount'] = [f"R{old_prem:.2f}", f"R{est_new_prem:.2f}"]
        note_text = f"Bulk amendment REMOVE_DEPENDENT: {dep_label}. Premium R{old_prem:.2f} -> R{est_new_prem:.2f}."

    # 3. ADD_SPOUSE / UPDATE_SPOUSE
    elif raw_action in ('ADD_SPOUSE', 'UPDATE_SPOUSE'):
        first_name = (row.get('first_name') or '').strip()
        last_name = (row.get('last_name') or '').strip()
        id_number = re.sub(r'\s+', '', row.get('id_number') or '')
        passport_number = (row.get('passport_number') or '').strip()
        dob, dob_ok = _parse_date_opt(row.get('date_of_birth'))

        if not first_name or not last_name:
            errors['spouse'] = 'first_name and last_name are required for ADD_SPOUSE / UPDATE_SPOUSE.'
        if row.get('date_of_birth') and not dob_ok:
            errors['date_of_birth'] = f"Invalid date of birth '{row.get('date_of_birth')}'."
        if id_number:
            if not luhn_sa_id_valid(id_number):
                errors['id_number'] = f"Invalid 13-digit SA ID checksum '{id_number}'."
            elif not dob:
                dob = extract_dob_from_id(id_number)
        if errors:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': errors, 'note_text': '', 'skip_policy_note': False,
            }

        member = policy.member
        had_spouse = bool((member.spouse_first_name or '').strip())
        old_spouse = f"{member.spouse_first_name} {member.spouse_last_name}".strip() if had_spouse else 'None'
        gender = _normalize_gender_full(row.get('gender'), id_number=id_number)
        new_spouse = f"{first_name} {last_name} ({id_number or passport_number or 'No ID'})"
        old_prem = Decimal(str(policy.premium_amount or get_plan_retail_base_premium(policy.plan) or 0)).quantize(Decimal('0.01'))

        spouse_tier = resolve_dependent_tier(policy.plan, 'Spouse', calculate_age(dob))
        old_spouse_extra = Decimal('0.00')
        if had_spouse:
            old_tier = resolve_dependent_tier(policy.plan, 'Spouse', calculate_age(member.spouse_date_of_birth))
            if not old_tier['out_of_age_range']:
                old_spouse_extra = Decimal(str(old_tier['premium_amount'] or 0))
        new_spouse_extra = Decimal(str(spouse_tier['premium_amount'] or 0)) if not spouse_tier['out_of_age_range'] else Decimal('0.00')
        est_new_prem = max(Decimal('0.00'), old_prem - old_spouse_extra + new_spouse_extra).quantize(Decimal('0.01'))

        if apply:
            member.spouse_first_name = first_name
            member.spouse_last_name = last_name
            if id_number:
                member.spouse_id_number = id_number
            if passport_number:
                member.spouse_passport_number = passport_number
            if dob:
                member.spouse_date_of_birth = dob
            if gender:
                member.spouse_gender = gender
            if row.get('phone_number'):
                member.spouse_phone_number = row['phone_number']
            if row.get('email'):
                member.spouse_email = row['email']
            member.save()
            pricing = recalculate_policy_pricing(policy, save=True)
            est_new_prem = pricing['total_premium']

        field_key = 'spouse_updated' if (raw_action == 'UPDATE_SPOUSE' or had_spouse) else 'spouse_added'
        diffs[field_key] = [old_spouse, new_spouse]
        if est_new_prem != old_prem:
            diffs['premium_amount'] = [f"R{old_prem:.2f}", f"R{est_new_prem:.2f}"]
        note_text = f"Bulk amendment {raw_action}: {new_spouse}. Premium R{old_prem:.2f} -> R{est_new_prem:.2f}."

    # 4. REMOVE_SPOUSE
    elif raw_action == 'REMOVE_SPOUSE':
        member = policy.member
        old_spouse = f"{member.spouse_first_name} {member.spouse_last_name}".strip()
        if not old_spouse:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': {'spouse': 'Policy has no spouse to remove.'},
                'note_text': '', 'skip_policy_note': False,
            }
        old_prem = Decimal(str(policy.premium_amount or 0)).quantize(Decimal('0.01'))
        old_tier = resolve_dependent_tier(policy.plan, 'Spouse', calculate_age(member.spouse_date_of_birth))
        old_extra = Decimal(str(old_tier['premium_amount'] or 0)) if not old_tier['out_of_age_range'] else Decimal('0.00')
        est_new_prem = max(Decimal('0.00'), old_prem - old_extra).quantize(Decimal('0.01'))
        if apply:
            member.spouse_first_name = ''
            member.spouse_last_name = ''
            member.spouse_id_number = None
            member.spouse_passport_number = None
            member.spouse_date_of_birth = None
            member.spouse_gender = ''
            member.spouse_phone_number = ''
            member.spouse_email = ''
            member.save()
            pricing = recalculate_policy_pricing(policy, save=True)
            est_new_prem = pricing['total_premium']

        diffs['spouse_removed'] = [old_spouse, 'Removed']
        if est_new_prem != old_prem:
            diffs['premium_amount'] = [f"R{old_prem:.2f}", f"R{est_new_prem:.2f}"]
        note_text = f"Bulk amendment REMOVE_SPOUSE: {old_spouse}. Premium R{old_prem:.2f} -> R{est_new_prem:.2f}."

    # 5. CHANGE_PLAN
    elif raw_action == 'CHANGE_PLAN':
        plan_ref = (row.get('plan_code_or_name') or row.get('plan') or '').strip()
        if not plan_ref:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': {'plan_code_or_name': 'plan_code_or_name is required.'},
                'note_text': '', 'skip_policy_note': False,
            }
        new_plan = _resolve_scheme_plan(policy.scheme, plan_ref)
        if not new_plan:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {},
                'errors': {'plan_code_or_name': f"Active plan '{plan_ref}' not found in scheme {policy.scheme.name}."},
                'note_text': '', 'skip_policy_note': False,
            }
        old_plan_name = policy.plan.name if policy.plan else 'None'
        old_prem = Decimal(str(policy.premium_amount or 0)).quantize(Decimal('0.01'))
        if policy.plan_id == new_plan.pk:
            return {
                'status': 'no_change', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': {}, 'note_text': '', 'skip_policy_note': False,
            }
        est_new_prem = _estimate_plan_total_premium(policy, new_plan)
        if apply:
            policy.plan = new_plan
            policy.save(update_fields=['plan', 'updated_at'])
            for dep in policy.dependents.all():
                tier_info = resolve_dependent_tier(new_plan, dep.relationship, calculate_age(dep.date_of_birth))
                dep.cover_amount = tier_info['cover_amount']
                dep.premium_amount = tier_info['premium_amount']
                dep.save(update_fields=['cover_amount', 'premium_amount'])
            pricing = recalculate_policy_pricing(policy, save=True)
            est_new_prem = pricing['total_premium']

        diffs['plan_upgrade'] = [f"{old_plan_name} (R{old_prem:.2f})", f"{new_plan.name} (R{est_new_prem:.2f})"]
        note_text = f"Bulk amendment CHANGE_PLAN: '{old_plan_name}' (R{old_prem:.2f}) -> '{new_plan.name}' (R{est_new_prem:.2f})."

    # 6. UPDATE_UW_POLICY_NO
    elif raw_action == 'UPDATE_UW_POLICY_NO':
        new_uw = (row.get('underwriter_policy_number') or '').strip()
        if not new_uw:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {},
                'errors': {'underwriter_policy_number': 'underwriter_policy_number is required.'},
                'note_text': '', 'skip_policy_note': False,
            }
        old_uw = (policy.underwriter_policy_number or '').strip()
        if old_uw != new_uw:
            if apply:
                policy.underwriter_policy_number = new_uw
                policy.save(update_fields=['underwriter_policy_number', 'updated_at'])
            diffs['underwriter_policy_number'] = [old_uw or '—', new_uw]
            note_text = f"Bulk amendment UPDATE_UW_POLICY_NO: '{old_uw or '—'}' -> '{new_uw}'."

    # 7. UPDATE_MEMBER
    elif raw_action == 'UPDATE_MEMBER':
        member = policy.member
        id_number = re.sub(r'\s+', '', row.get('id_number') or '')
        if id_number and not luhn_sa_id_valid(id_number):
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {},
                'errors': {'id_number': f"Invalid 13-digit SA ID checksum '{id_number}'."},
                'note_text': '', 'skip_policy_note': False,
            }
        dob = None
        if row.get('date_of_birth'):
            dob, dob_ok = _parse_date_opt(row.get('date_of_birth'))
            if not dob_ok:
                return {
                    'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                    'reason': reason, 'diffs': {},
                    'errors': {'date_of_birth': f"Invalid date of birth '{row.get('date_of_birth')}'."},
                    'note_text': '', 'skip_policy_note': False,
                }

        scalar_map = [
            ('first_name', 'first_name'),
            ('last_name', 'last_name'),
            ('passport_number', 'passport_number'),
            ('phone_number', 'phone_number'),
            ('email', 'email'),
        ]
        changed_fields = []
        for col, model_field in scalar_map:
            new_val = (row.get(col) or '').strip()
            if new_val:
                old_val = str(getattr(member, model_field, '') or '').strip()
                if old_val != new_val:
                    diffs[f'member_{model_field}'] = [old_val or '—', new_val]
                    setattr(member, model_field, new_val) if apply else None
                    changed_fields.append(model_field)

        if id_number and (member.id_number or '') != id_number:
            diffs['member_id_number'] = [member.id_number or '—', id_number]
            if apply:
                member.id_number = id_number
            changed_fields.append('id_number')

        if dob and member.date_of_birth != dob:
            diffs['member_date_of_birth'] = [member.date_of_birth.isoformat() if member.date_of_birth else '—', dob.isoformat()]
            if apply:
                member.date_of_birth = dob
            changed_fields.append('date_of_birth')

        if row.get('gender'):
            g = _normalize_gender_full(row.get('gender'), id_number=id_number)
            if g and (member.gender or '') != g:
                diffs['member_gender'] = [member.gender or '—', g]
                if apply:
                    member.gender = g
                changed_fields.append('gender')

        addr_cols = [
            ('address_line_1', 'physical_address_line_1'),
            ('address_line_2', 'physical_address_line_2'),
            ('city', 'physical_address_city'),
            ('postal_code', 'physical_address_postal_code'),
        ]
        old_addr = ', '.join([p for p in [getattr(member, mf, '') for _, mf in addr_cols] if (p or '').strip()]) or '—'
        new_addr_parts = []
        addr_touched = False
        for col, mf in addr_cols:
            incoming = (row.get(col) or '').strip()
            if incoming:
                addr_touched = True
                if apply:
                    setattr(member, mf, incoming)
                new_addr_parts.append(incoming)
            else:
                existing = (getattr(member, mf, '') or '').strip()
                if existing:
                    new_addr_parts.append(existing)
        new_addr = ', '.join(new_addr_parts) or '—'
        if addr_touched and old_addr != new_addr:
            diffs['member_address'] = [old_addr, new_addr]

        if apply and (changed_fields or addr_touched):
            member.save()
        if diffs:
            note_text = f"Bulk amendment UPDATE_MEMBER: updated {', '.join(diffs.keys())}."

    # 8. ADD_BENEFICIARY / REPLACE_BENEFICIARY
    elif raw_action in ('ADD_BENEFICIARY', 'REPLACE_BENEFICIARY'):
        first_name = (row.get('first_name') or '').strip()
        last_name = (row.get('last_name') or '').strip()
        rel = (row.get('relationship') or '').strip()
        id_number = re.sub(r'\s+', '', row.get('id_number') or '')
        share_raw = (row.get('share_percent') or '').replace('%', '').strip()
        try:
            share = int(Decimal(share_raw)) if share_raw else 0
        except (InvalidOperation, ValueError):
            share = 0

        if not first_name or not last_name or not rel:
            errors['beneficiary'] = 'first_name, last_name, and relationship are required.'
        if share < 1 or share > 100:
            errors['share_percent'] = 'share_percent must be between 1 and 100.'
        if id_number and not luhn_sa_id_valid(id_number):
            errors['id_number'] = f"Invalid 13-digit SA ID checksum '{id_number}'."

        existing_bens = list(policy.beneficiaries.all())
        if raw_action == 'ADD_BENEFICIARY' and not errors:
            existing_total = sum(int(b.share or 0) for b in existing_bens)
            if existing_total + share > 100:
                errors['share_percent'] = f"Total beneficiary share would be {existing_total + share}% (exceeds 100%)."

        if errors:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': errors, 'note_text': '', 'skip_policy_note': False,
            }

        new_summary = f"{first_name} {last_name} ({rel}, {share}%)"
        if raw_action == 'REPLACE_BENEFICIARY':
            old_summary = ', '.join(f"{b.first_name} {b.last_name} ({b.share}%)" for b in existing_bens) or 'None'
            if apply:
                policy.beneficiaries.all().delete()
                Beneficiary.objects.create(
                    policy=policy,
                    relationship_to_main_member=rel,
                    id_number=id_number,
                    first_name=first_name,
                    last_name=last_name,
                    share=share,
                )
            diffs['beneficiary_updated'] = [old_summary, new_summary]
        else:
            if apply:
                Beneficiary.objects.create(
                    policy=policy,
                    relationship_to_main_member=rel,
                    id_number=id_number,
                    first_name=first_name,
                    last_name=last_name,
                    share=share,
                )
            diffs['beneficiary_added'] = ['None', new_summary]
        note_text = f"Bulk amendment {raw_action}: {new_summary}."

    # 9. UPDATE_PAYMENT
    elif raw_action == 'UPDATE_PAYMENT':
        pm_raw = (row.get('payment_method') or '').strip()
        bank_name = (row.get('bank_name') or '').strip()
        branch_code = (row.get('branch_code') or '').strip()
        holder = (row.get('account_holder_name') or '').strip()
        acc_num = (row.get('account_number') or '').strip()
        debit_raw = (row.get('debit_day') or '').strip()

        pm_norm = _normalize_payment_method(pm_raw) if pm_raw else ''
        if pm_raw and not pm_norm:
            errors['payment_method'] = f"Invalid payment_method '{pm_raw}' (use EFT, EASYPAY, DEBIT_ORDER, or PAYFAST)."

        bank_obj = None
        if bank_name:
            bank_obj = Bank.objects.filter(name__iexact=bank_name).first()
            if not bank_obj:
                canonical_name = resolve_canonical_bank_name(bank_name)
                if canonical_name:
                    bank_obj = Bank.objects.filter(name__iexact=canonical_name).first()
            if not bank_obj:
                errors['bank_name'] = f"Bank '{bank_name}' not found."

        debit_day = None
        if debit_raw:
            try:
                debit_day = int(Decimal(debit_raw))
                if debit_day < 1 or debit_day > 31:
                    raise ValueError
            except (InvalidOperation, ValueError):
                errors['debit_day'] = f"Invalid debit_day '{debit_raw}' (1-31)."

        if errors:
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': errors, 'note_text': '', 'skip_policy_note': False,
            }

        update_fields = []
        if pm_norm and policy.payment_method != pm_norm:
            diffs['payment_method'] = [policy.payment_method or '—', pm_norm]
            if apply:
                policy.payment_method = pm_norm
                update_fields.append('payment_method')
                if pm_norm == 'EFT' and not policy.eft_agreed:
                    policy.eft_agreed = True
                    update_fields.append('eft_agreed')
        if bank_obj and policy.bank_id != bank_obj.pk:
            diffs['payment_bank'] = [policy.bank.name if policy.bank else '—', bank_obj.name]
            if apply:
                policy.bank = bank_obj
                update_fields.append('bank')
            if not branch_code and bank_obj.branch_code and (policy.branch_code or '') != bank_obj.branch_code:
                branch_code = bank_obj.branch_code
        if branch_code and (policy.branch_code or '') != branch_code:
            diffs['payment_branch_code'] = [policy.branch_code or '—', branch_code]
            if apply:
                policy.branch_code = branch_code
                update_fields.append('branch_code')
        if holder and (policy.account_holder_name or '') != holder:
            diffs['payment_account_holder_name'] = [policy.account_holder_name or '—', holder]
            if apply:
                policy.account_holder_name = holder
                update_fields.append('account_holder_name')
        if acc_num and (policy.account_number or '') != acc_num:
            diffs['payment_account_number'] = [_mask_bank_account(policy.account_number) or '—', _mask_bank_account(acc_num)]
            if apply:
                policy.account_number = acc_num
                update_fields.append('account_number')
        if debit_day is not None and policy.debit_instruction_day != debit_day:
            diffs['payment_debit_instruction_day'] = [str(policy.debit_instruction_day or '—'), str(debit_day)]
            if apply:
                policy.debit_instruction_day = debit_day
                update_fields.append('debit_instruction_day')

        if apply and update_fields:
            update_fields.append('updated_at')
            policy.save(update_fields=update_fields)
        if diffs:
            note_text = f"Bulk amendment UPDATE_PAYMENT: updated {', '.join(diffs.keys())}."

    # 10. CANCEL
    elif raw_action == 'CANCEL':
        if policy.status != 'cancelled':
            diffs['status'] = [policy.status, 'cancelled']
            if apply:
                policy.cancel(user=user, reason=reason, log_audit=False)
                skip_policy_note = True

    # 11. REINSTATE
    elif raw_action == 'REINSTATE':
        raw_status = (row.get('status') or '').strip().lower()
        if raw_status and raw_status not in ('active', 'waiting'):
            return {
                'status': 'error', 'action': raw_action, 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {},
                'errors': {'status': "REINSTATE status must be 'active' or 'waiting'."},
                'note_text': '', 'skip_policy_note': False,
            }
        target_status = raw_status or 'active'
        if policy.status != target_status:
            diffs['status'] = [policy.status, target_status]
            if apply:
                policy.reinstate(user=user, notes=reason, new_status=target_status, log_audit=False)
                skip_policy_note = True

    # 12. Legacy flat Policy field updates (blank action)
    else:
        updates = {}
        for k, v in row.items():
            if k in LEGACY_ALLOWED_POLICY_FIELDS and v != '':
                old_val = getattr(policy, k, None)
                if k == 'premium_amount':
                    try:
                        new_dec = Decimal(str(v).replace('R', '').replace(',', '').strip()).quantize(Decimal('0.01'))
                    except InvalidOperation:
                        errors['premium_amount'] = f"Invalid premium_amount '{v}'."
                        continue
                    if Decimal(str(old_val or 0)).quantize(Decimal('0.01')) != new_dec:
                        updates[k] = new_dec
                        diffs[k] = [str(old_val or ''), str(new_dec)]
                elif k in ('cover_date', 'inception_date', 'start_date'):
                    parsed, ok = _parse_date_opt(v)
                    if not ok:
                        errors[k] = f"Invalid date '{v}' (use YYYY-MM-DD)."
                        continue
                    if old_val != parsed:
                        updates[k] = parsed
                        diffs[k] = [old_val.isoformat() if old_val else '', parsed.isoformat()]
                else:
                    if str(old_val or '') != str(v):
                        updates[k] = v
                        diffs[k] = [str(old_val or ''), str(v)]
        if errors:
            return {
                'status': 'error', 'action': 'FIELD_UPDATE', 'effective_date': effective_date_str,
                'reason': reason, 'diffs': {}, 'errors': errors, 'note_text': '', 'skip_policy_note': False,
            }
        if apply and updates:
            for field_name, val in updates.items():
                setattr(policy, field_name, val)
            policy.save()
        if diffs:
            note_text = f"Bulk amendment field update: {', '.join(diffs.keys())}."

    return {
        'status': 'ready' if diffs else 'no_change',
        'action': raw_action or 'FIELD_UPDATE',
        'effective_date': effective_date_str,
        'reason': reason,
        'diffs': diffs,
        'errors': {},
        'note_text': note_text,
        'skip_policy_note': skip_policy_note,
    }


@method_decorator(login_required, name='dispatch')
class PolicyAmendmentImportView(View):
    """
    Upload Excel (.xlsx) or CSV (.csv) policy amendments for preview & application.
    """
    template_name = 'import_data/policy_amendments_import.html'
    form_class = PolicyAmendmentUploadForm

    def get(self, request):
        _require_amendments_import_access(request.user)
        recent_qs = PolicyAmendmentImport.objects.select_related('uploaded_by').order_by('-uploaded_at')
        if not (request.user.is_superuser or user_has_role(request.user, 'Administrator')):
            recent_qs = recent_qs.filter(uploaded_by=request.user)
        return render(request, self.template_name, {
            'form': self.form_class(),
            'recent_batches': recent_qs[:10],
        })

    def post(self, request):
        _require_amendments_import_access(request.user, write=True)
        files = request.FILES.copy()
        if 'file' not in files and 'csv_file' in files:
            files['file'] = files['csv_file']
        form = self.form_class(request.POST, files)
        if not form.is_valid():
            recent_qs = PolicyAmendmentImport.objects.select_related('uploaded_by').order_by('-uploaded_at')
            if not (request.user.is_superuser or user_has_role(request.user, 'Administrator')):
                recent_qs = recent_qs.filter(uploaded_by=request.user)
            return render(request, self.template_name, {
                'form': form,
                'recent_batches': recent_qs[:10],
            })

        batch = PolicyAmendmentImport.objects.create(
            file=form.cleaned_data['file'],
            uploaded_by=request.user,
        )
        return redirect('import_data:policy_amendments_preview', pk=batch.pk)


@method_decorator(login_required, name='dispatch')
class PolicyAmendmentPreviewView(View):
    """
    Preview and atomically apply .xlsx/.csv policy amendments with full insurer audit logging.
    """
    template_name = 'import_data/policy_amendments_preview.html'

    def _get_scoped_batch(self, request, pk):
        batch = get_object_or_404(PolicyAmendmentImport.objects.select_related('uploaded_by'), pk=pk)
        if not (request.user.is_superuser or user_has_role(request.user, 'Administrator')):
            if batch.uploaded_by_id != request.user.id:
                raise PermissionDenied('You do not have access to this amendment batch.')
        return batch

    def get(self, request, pk):
        _require_amendments_import_access(request.user)
        batch = self._get_scoped_batch(request, pk)

        if batch.status == 'completed':
            saved_logs = batch.row_logs.order_by('row_number')
            preview_rows = []
            counts = {'total': 0, 'ready': 0, 'error': 0, 'not_found': 0, 'no_change': 0}
            for log in saved_logs[:200]:
                raw_changes = dict(log.changes or {})
                meta = raw_changes.pop('__meta__', {}) if isinstance(raw_changes.get('__meta__'), dict) else {}
                policy = _resolve_scoped_policy(request.user, log.membership_number)
                counts['total'] += 1
                if log.status == 'success':
                    counts['ready'] += 1
                elif log.status == 'not_found':
                    counts['not_found'] += 1
                else:
                    counts['error'] += 1
                preview_rows.append({
                    'row': log.row_number,
                    'membership_number': log.membership_number,
                    'client_name': policy.member.full_name if policy and policy.member_id else '',
                    'scheme_name': policy.scheme.name if policy and policy.scheme else '',
                    'action': meta.get('action', 'FIELD_UPDATE'),
                    'effective_date': meta.get('effective_date', ''),
                    'reason': meta.get('reason', ''),
                    'status': log.status,
                    'changes': raw_changes,
                    'errors': log.errors or {},
                })
            return render(request, self.template_name, {
                'batch': batch,
                'preview_rows': preview_rows,
                'counts': counts,
                'is_completed': True,
            })

        try:
            rows = _read_amendment_rows(batch.file)
        except Exception as exc:
            messages.error(request, f"Could not read uploaded file: {exc}")
            return redirect('import_data:policy_amendments_import')

        preview_rows = []
        counts = {'total': len(rows), 'ready': 0, 'error': 0, 'not_found': 0, 'no_change': 0}

        for idx, row in enumerate(rows, start=1):
            ref = (row.get('policy_number') or row.get('membership_number') or '').strip()
            policy = _resolve_scoped_policy(request.user, ref)
            if not policy:
                counts['not_found'] += 1
                if len(preview_rows) < 200:
                    preview_rows.append({
                        'row': idx,
                        'membership_number': ref,
                        'client_name': '',
                        'scheme_name': '',
                        'action': (row.get('action') or 'FIELD_UPDATE').strip().upper(),
                        'effective_date': (row.get('effective_date') or '').strip(),
                        'reason': (row.get('reason') or '').strip(),
                        'status': 'not_found',
                        'changes': {},
                        'errors': {'policy_number': 'Policy not found in your branch/scheme scope.'},
                    })
                continue

            outcome = _evaluate_amendment_row(row, policy, apply=False, user=request.user)
            counts[outcome['status']] += 1
            if len(preview_rows) < 200:
                preview_rows.append({
                    'row': idx,
                    'membership_number': policy.membership_number or policy.policy_number or ref,
                    'client_name': policy.member.full_name if policy.member_id else '',
                    'scheme_name': policy.scheme.name if policy.scheme else '',
                    'action': outcome['action'],
                    'effective_date': outcome['effective_date'],
                    'reason': outcome['reason'],
                    'status': outcome['status'],
                    'changes': outcome['diffs'],
                    'errors': outcome['errors'],
                })

        return render(request, self.template_name, {
            'batch': batch,
            'preview_rows': preview_rows,
            'counts': counts,
            'is_completed': False,
        })

    def post(self, request, pk):
        _require_amendments_import_access(request.user, write=True)
        batch = self._get_scoped_batch(request, pk)

        if batch.status == 'completed':
            messages.info(request, f"Amendment batch #{batch.pk} has already been applied.")
            return redirect('import_data:policy_amendments_preview', pk=batch.pk)

        try:
            rows = _read_amendment_rows(batch.file)
        except Exception as exc:
            batch.status = 'failed'
            batch.save(update_fields=['status'])
            messages.error(request, f"Could not process amendment file: {exc}")
            return redirect('import_data:policy_amendments_import')

        applied_count = 0
        skipped_count = 0

        for idx, row in enumerate(rows, start=1):
            ref = (row.get('policy_number') or row.get('membership_number') or '').strip()
            policy = _resolve_scoped_policy(request.user, ref)
            if not policy:
                skipped_count += 1
                PolicyAmendmentRowLog.objects.create(
                    import_batch=batch,
                    row_number=idx,
                    membership_number=ref[:50],
                    status='not_found',
                    errors={'policy_number': 'Policy not found in your branch/scheme scope.'},
                    changes={},
                )
                continue

            canonical_ref = (policy.membership_number or policy.policy_number or ref)[:50]
            try:
                with transaction.atomic():
                    outcome = _evaluate_amendment_row(row, policy, apply=True, user=request.user)
                    if outcome['status'] == 'error':
                        skipped_count += 1
                        PolicyAmendmentRowLog.objects.create(
                            import_batch=batch,
                            row_number=idx,
                            membership_number=canonical_ref,
                            status='error',
                            errors=outcome['errors'],
                            changes={},
                        )
                        continue

                    diffs = outcome['diffs']
                    if diffs and not outcome['skip_policy_note']:
                        note_parts = [outcome['note_text'] or f"Bulk amendment {outcome['action']} applied."]
                        if outcome['effective_date']:
                            note_parts.append(f"Effective Date: {outcome['effective_date']}")
                        if outcome['reason']:
                            note_parts.append(f"Reason: {outcome['reason']}")
                        note_parts.append(f"Batch Ref: AMEND-{batch.pk}-ROW-{idx}")
                        PolicyNote.objects.create(
                            policy=policy,
                            created_by=request.user,
                            content='\n'.join(note_parts),
                            category='underwriting',
                            priority='medium',
                            tags='insurer-amendment,bulk-amendment',
                        )

                    if diffs:
                        logged_changes = dict(diffs)
                        logged_changes['__meta__'] = {
                            'action': outcome['action'],
                            'effective_date': outcome['effective_date'],
                            'reason': outcome['reason'],
                        }
                        applied_count += 1
                    else:
                        logged_changes = {}

                    PolicyAmendmentRowLog.objects.create(
                        import_batch=batch,
                        row_number=idx,
                        membership_number=canonical_ref,
                        status='success',
                        errors={},
                        changes=logged_changes,
                    )
            except Exception as exc:
                skipped_count += 1
                PolicyAmendmentRowLog.objects.create(
                    import_batch=batch,
                    row_number=idx,
                    membership_number=canonical_ref,
                    status='error',
                    errors={'exception': str(exc)},
                    changes={},
                )

        batch.status = 'completed'
        batch.save(update_fields=['status'])
        messages.success(
            request,
            f"Applied {applied_count} policy amendment(s); {skipped_count} row(s) skipped due to errors or missing policies.",
        )
        return redirect('import_data:policy_amendments_preview', pk=batch.pk)
