"""
Role-Safe Excel Import & Export Service for the Central Plan Code Catalog.

Two strictly separated Excel workflows:
  1. Executive / HQ Master 2-Tab Template & Importer (Admin / Superuser ONLY):
     - Tab 1: "Policy Fields" (Net Risk / Underwriter Premium, optional Binder Rate,
       Wholesale Rate, Retail Rate, Covers, Ages, Waiting/Lapse, Fees)
     - Tab 2: "Plan Rules" (Policy Type Code -> Main/Spouse/Children/Extended allowed,
       counts, Spouse counts as extended, Combined Spouse+Extended cap)
     - Also supports uploading the two sheets as two separate .xlsx files.
     - Automatically normalizes header typos ("Underwritter", "alllowed") and the
       75-84 vs 75-89/99 age band mismatch when requested.

  2. Branch-Safe Rate Sheet Download & Upload (Branch Owner & Admin):
     - Exports ONLY accessible branch/global master plans with ZERO Net Risk Rate
       or Executive Spread columns.
     - Branch Owners fill in yellow Wholesale Rate & Retail Selling Price columns
       for a target Funeral Parlour / Scheme and upload to bulk-create/update plans
       while strictly preserving Master Plan rules, Net Risk Rate, and Binder Rate.
"""
from decimal import Decimal, InvalidOperation
import io
import re

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from branches.models import Bank, Branch
from config.permissions import user_has_role
from schemes.models import Plan, PlanTier, Scheme
from schemes.services_plan_catalog import (
    can_user_access_catalog_plan,
    normalize_plan_code,
    resolve_plan_by_code,
)
from settings_app.models import PlanMemberTier


# ──────────────────────────────────────────────────────────────────────────────
# Corrected 144-Plan Clientele Master Dataset (75-84 age band aligned)
# ──────────────────────────────────────────────────────────────────────────────

_CLIENTELE_COVERS = [
    (5000, 'R5 000', 'R5K'),
    (10000, 'R10 000', 'R10K'),
    (15000, 'R15 000', 'R15K'),
    (20000, 'R20 000', 'R20K'),
    (25000, 'R25 000', 'R25K'),
    (30000, 'R30 000', 'R30K'),
]

_CLIENTELE_AGE_BANDS = [
    ('1864', 18, 64, '(18 - 64)'),
    ('6574', 65, 74, '(65 - 74)'),
    ('7584', 75, 99, '(75 - 89)'),  # 75+ senior band: no upper age limit (99)
]

_CLIENTELE_GROUPS = [
    {
        'plan_type': 'CLIENTELE SINGLE MEMBERS',
        'name_prefix': 'CNT SINGLE MEMBER',
        'code_prefix': 'CNTSM',
        'max_members': 1,
        'dep_max_age': 0,
        'spouse_allowed': False,
        'children_allowed': False,
        'extended_allowed': False,
        'no_extended': 0,
        'no_children': 0,
        'no_spouse': 0,
        'spouse_counts_as_ext': False,
        'total_ext_spouse': 0,
        'rates': {
            '1864': [16, 33, 49, 67, 78, 99],
            '6574': [41, 58, 80, 106, 126, 151],
            '7584': [54, 62, 87, 115, 137, 164],
        },
    },
    {
        'plan_type': 'CLIENTELE MEMBER + CHILDREN',
        'name_prefix': 'CNT MEMBER + CHILDREN PLAN',
        'code_prefix': 'CNTMC',
        'max_members': 7,
        'dep_max_age': 99,
        'spouse_allowed': False,
        'children_allowed': True,
        'extended_allowed': False,
        'no_extended': 0,
        'no_children': 6,
        'no_spouse': 0,
        'spouse_counts_as_ext': False,
        'total_ext_spouse': 0,
        'rates': {
            '1864': [18, 46, 62, 92, 110, 136],
            '6574': [48, 124, 192, 256, 320, 372],
            '7584': [165, 216, 268, 313, 355, 475],
        },
    },
    {
        'plan_type': 'CLIENTELE MEMBER + SPOUSE',
        'name_prefix': 'CNT MEMBER + SPOUSE PLAN',
        'code_prefix': 'CNTMS',
        'max_members': 2,
        'dep_max_age': 99,
        'spouse_allowed': True,
        'children_allowed': False,
        'extended_allowed': False,
        'no_extended': 0,
        'no_children': 0,
        'no_spouse': 1,
        'spouse_counts_as_ext': False,
        'total_ext_spouse': 0,
        'rates': {
            '1864': [36, 68, 83, 110, 149, 173],
            '6574': [63, 105, 163, 245, 313, 338],
            '7584': [76, 126, 195, 294, 375, 405],
        },
    },
    {
        'plan_type': 'CLIENTELE FAMILY',
        'name_prefix': 'CNT FAMILY PLAN',
        'code_prefix': 'CNTFAM',
        'max_members': 8,
        'dep_max_age': 99,
        'spouse_allowed': True,
        'children_allowed': True,
        'extended_allowed': False,
        'no_extended': 0,
        'no_children': 6,
        'no_spouse': 1,
        'spouse_counts_as_ext': False,
        'total_ext_spouse': 0,
        'rates': {
            '1864': [33, 68, 97, 125, 153, 183],
            '6574': [77, 80, 117, 152, 186, 223],
            '7584': [83, 87, 127, 166, 203, 243],
        },
    },
    {
        'plan_type': 'CLIENTELE MEMBER + 6',
        'name_prefix': 'CNT MEMBER + 6 PLAN',
        'code_prefix': 'CNTM6',
        'max_members': 13,
        'dep_max_age': 99,
        'spouse_allowed': True,
        'children_allowed': True,
        'extended_allowed': True,
        'no_extended': 6,
        'no_children': 6,
        'no_spouse': 1,
        'spouse_counts_as_ext': True,
        'total_ext_spouse': 6,
        'rates': {
            '1864': [118, 143, 209, 274, 338, 405],
            '6574': [128, 165, 245, 323, 442, 506],
            '7584': [160, 184, 273, 360, 447, 536],
        },
    },
    {
        'plan_type': 'CLIENTELE MEMBER + 9',
        'name_prefix': 'CNT MEMBER + 9 PLAN',
        'code_prefix': 'CNTM9',
        'max_members': 16,
        'dep_max_age': 99,
        'spouse_allowed': True,
        'children_allowed': True,
        'extended_allowed': True,
        'no_extended': 9,
        'no_children': 6,
        'no_spouse': 1,
        'spouse_counts_as_ext': True,
        'total_ext_spouse': 9,
        'rates': {
            '1864': [143, 177, 260, 341, 413, 495],
            '6574': [180, 205, 305, 402, 499, 599],
            '7584': [192, 229, 341, 449, 558, 670],
        },
    },
    {
        'plan_type': 'CLIENTELE MEMBER + 13',
        'name_prefix': 'CNT MEMBER + 13 PLAN',
        'code_prefix': 'CNTM13',
        'max_members': 20,
        'dep_max_age': 99,
        'spouse_allowed': True,
        'children_allowed': True,
        'extended_allowed': True,
        'no_extended': 13,
        'no_children': 6,
        'no_spouse': 1,
        'spouse_counts_as_ext': True,
        'total_ext_spouse': 13,
        'rates': {
            '1864': [188, 251, 300, 413, 540, 635],
            '6574': [210, 278, 389, 474, 646, 714],
            '7584': [258, 296, 413, 503, 687, 758],
        },
    },
    {
        'plan_type': 'CLIENTELE MEMBER + 15',
        'name_prefix': 'CNT MEMBER + 15 PLAN',
        'code_prefix': 'CNTM15',
        'max_members': 22,
        'dep_max_age': 99,
        'spouse_allowed': True,
        'children_allowed': True,
        'extended_allowed': True,
        'no_extended': 15,
        'no_children': 6,
        'no_spouse': 1,
        'spouse_counts_as_ext': True,
        'total_ext_spouse': 15,
        'rates': {
            '1864': [240, 357, 434, 621, 764, 912],
            '6574': [279, 450, 579, 669, 812, 960],
            '7584': [330, 654, 708, 783, 930, 1082],
        },
    },
]


def _norm_header(value):
    return re.sub(r'[^a-z0-9]+', ' ', str(value or '').strip().lower()).strip()


def _parse_dec(val, default=Decimal('0.00')):
    if val is None or str(val).strip() == '':
        return default
    cleaned = str(val).replace('R', '').replace(',', '').replace(' ', '').strip()
    try:
        return Decimal(cleaned).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        raise ValueError(f'Invalid decimal value "{val}"')


def _parse_opt_dec(val):
    if val is None or str(val).strip() == '':
        return None
    return _parse_dec(val)


def _parse_int(val, default=0):
    if val is None or str(val).strip() == '':
        return default
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        raise ValueError(f'Invalid integer value "{val}"')


def _parse_bool(val, default=False):
    if val is None or str(val).strip() == '':
        return default
    low = str(val).strip().lower()
    if low in {'yes', 'y', 'true', '1', 'allowed'}:
        return True
    if low in {'no', 'n', 'false', '0', 'not allowed'}:
        return False
    return default


def _style_header_row(ws, fill_hex='0A2540', font_hex='FFFFFF'):
    fill = PatternFill(start_color=fill_hex, end_color=fill_hex, fill_type='solid')
    font = Font(bold=True, color=font_hex, size=10)
    for cell in ws[1]:
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    ws.row_dimensions[1].height = 28
    ws.freeze_panes = 'A2'


def _autosize_columns(ws, max_width=42):
    for col in ws.columns:
        letter = get_column_letter(col[0].column)
        best = 12
        for cell in col[:200]:
            length = len(str(cell.value or ''))
            if length > best:
                best = length
        ws.column_dimensions[letter].width = min(best + 3, max_width)


def build_executive_master_template_workbook(mode='clientele'):
    """
    Generate the Executive Master 2-Tab Excel workbook ("Policy Fields" + "Plan Rules").

    - mode='clientele': Pre-populated with all 144 Clientele plans (75+ senior band kept at max age 99).
    - mode='blank': Clean reusable 2-sheet template (with 2 example rows) for any underwriter.
    """
    wb = openpyxl.Workbook()

    # ── Tab 1: Policy Fields ──────────────────────────────────────────────────
    ws_fields = wb.active
    ws_fields.title = 'Policy Fields'
    pf_headers = [
        'Plan Type',
        'Policy Type Name',
        'Policy Type Code',
        'Underwriter Premium',
        'Binder / Branch Rate',
        'Wholesale Rate',
        'Monthly Premium',
        'Joining Fee',
        'Waiting Period (months)',
        'Maximum Members',
        'Payout Type',
        'Underwriter Cover Amount',
        'Cover Amount',
        'Policy Holder Minimum Age',
        'Policy Holder Maximum Age',
        'Dependent Minimum Age',
        'Dependent Holder Maximum Age',
        'Underwriter',
        'Enable for Online Applications',
        'Terms and Conditions (Optional)',
        'Admin Fee',
        'Agent Commission',
        'Scheme Fee',
        'Manager Fee',
        'Office Fee',
        'Loyalty Programme Fee',
        'Other Fees',
        'Service Fee',
        'Penalty Fee',
        'Cash Payout',
        'Lapse Period',
    ]
    ws_fields.append(pf_headers)
    _style_header_row(ws_fields, fill_hex='0A2540')

    yellow_fill = PatternFill(start_color='FEF3C7', end_color='FEF3C7', fill_type='solid')
    # Highlight editable pricing columns (Binder, Wholesale, Monthly Retail)
    for col_idx in (5, 6, 7):
        ws_fields.cell(row=1, column=col_idx).fill = PatternFill(
            start_color='B45309', end_color='B45309', fill_type='solid'
        )

    # ── Tab 2: Plan Rules ─────────────────────────────────────────────────────
    ws_rules = wb.create_sheet(title='Plan Rules')
    rules_headers = [
        'Plan Type',
        'Policy Type Name',
        'Policy Type Code',
        'Main Member',
        'Spouse',
        'Children',
        'Extended',
        'No of Extended Allowed',
        'No of Children Allowed',
        'No of Spouse Allowed',
        'Spouse Counts as Member on Plan Same as Extended',
        'Total Extended and Spouse Allowed',
    ]
    ws_rules.append(rules_headers)
    _style_header_row(ws_rules, fill_hex='1E3A8A')

    if mode == 'blank':
        examples = [
            (
                'EXAMPLE FAMILY PLAN',
                'UNDERWRITER FAMILY - (18 - 64) - R10 000',
                'UWFAM1864R10K',
                68, 80, 95, 145, 0, 6, 8, 'CASH', 10000, 10000, 18, 64, 0, 99, 'GUARDRISK',
                'Allowed', 'Allowed', 'Allowed', 'Not Allowed', 0, 6, 1, 'NO', 0,
            ),
            (
                'EXAMPLE MEMBER + 6',
                'UNDERWRITER MEMBER + 6 - (75 - 89) - R10 000',
                'UWM67584R10K',
                184, 200, 225, 295, 0, 6, 13, 'CASH', 10000, 10000, 75, 99, 0, 99, 'GUARDRISK',
                'Allowed', 'Allowed', 'Allowed', 'Allowed', 6, 6, 1, 'YES', 6,
            ),
        ]
        for ex in examples:
            ws_fields.append([
                ex[0], ex[1], ex[2], ex[3], ex[4], ex[5], ex[6], ex[7], ex[8], ex[9],
                ex[10], ex[11], ex[12], ex[13], ex[14], ex[15], ex[16], ex[17], 'YES', '',
                0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2,
            ])
            row_num = ws_fields.max_row
            for col_idx in (5, 6, 7):
                ws_fields.cell(row=row_num, column=col_idx).fill = yellow_fill
            ws_rules.append([
                ex[0], ex[1], ex[2], ex[18], ex[19], ex[20], ex[21], ex[22], ex[23], ex[24], ex[25], ex[26],
            ])
    else:
        for grp in _CLIENTELE_GROUPS:
            for band_code, min_age, max_age, band_label in _CLIENTELE_AGE_BANDS:
                rates = grp['rates'][band_code]
                for idx, (cover_val, cover_label, cover_code) in enumerate(_CLIENTELE_COVERS):
                    uw_prem = rates[idx]
                    plan_name = f"{grp['name_prefix']} - {band_label} - {cover_label}"
                    plan_code = f"{grp['code_prefix']}{band_code}{cover_code}"

                    ws_fields.append([
                        grp['plan_type'],
                        plan_name,
                        plan_code,
                        uw_prem,
                        '',  # Binder / Branch Rate (fill per branch or use upload spread)
                        '',  # Wholesale Rate (optional default)
                        '',  # Monthly Premium / Retail (optional default)
                        0,
                        6,
                        grp['max_members'],
                        'CASH',
                        cover_val,
                        cover_val,
                        min_age,
                        max_age,
                        0,
                        grp['dep_max_age'],
                        'CLIENTELE',
                        'YES',
                        '',
                        0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                        2,
                    ])
                    row_num = ws_fields.max_row
                    for col_idx in (5, 6, 7):
                        ws_fields.cell(row=row_num, column=col_idx).fill = yellow_fill

                    ws_rules.append([
                        grp['plan_type'],
                        plan_name,
                        plan_code,
                        'Allowed',
                        'Allowed' if grp['spouse_allowed'] else 'Not Allowed',
                        'Allowed' if grp['children_allowed'] else 'Not Allowed',
                        'Allowed' if grp['extended_allowed'] else 'Not Allowed',
                        grp['no_extended'],
                        grp['no_children'],
                        grp['no_spouse'],
                        'YES' if grp['spouse_counts_as_ext'] else 'NO',
                        grp['total_ext_spouse'],
                    ])

    ws_fields.auto_filter.ref = f'A1:{get_column_letter(len(pf_headers))}{ws_fields.max_row}'
    ws_rules.auto_filter.ref = f'A1:{get_column_letter(len(rules_headers))}{ws_rules.max_row}'
    _autosize_columns(ws_fields)
    _autosize_columns(ws_rules)
    return wb


def _map_headers(header_row, alias_map):
    """Map canonical keys -> column index (0-based) using normalized header aliases."""
    normalized = [_norm_header(h) for h in header_row]
    col_map = {}
    for canonical, aliases in alias_map.items():
        for alias in aliases:
            if alias in normalized:
                col_map[canonical] = normalized.index(alias)
                break
    return col_map


_PF_ALIASES = {
    'plan_type': ['plan type', 'plan group', 'plan type group'],
    'plan_name': ['policy type name', 'plan name', 'name'],
    'plan_code': ['policy type code', 'plan code', 'template code', 'code'],
    'uw_premium': ['underwriter premium', 'net risk rate', 'net risk', 'uw premium', 'main uw premium'],
    'binder_rate': ['binder branch rate', 'binder rate', 'branch rate', 'branch premium', 'branch buy rate'],
    'wholesale_rate': ['wholesale rate', 'wholesale rate scheme cost', 'wholesale cost'],
    'retail_premium': ['monthly premium', 'retail selling price', 'retail rate', 'retail premium', 'main premium', 'premium'],
    'joining_fee': ['joining fee'],
    'waiting_period': ['waiting period months', 'waiting period'],
    'max_members': ['maximum members', 'max members'],
    'payout_type': ['payout type', 'policy type'],
    'uw_cover': ['underwriter cover amount', 'underwritter cover amount', 'uw cover', 'main uw cover'],
    'cover': ['cover amount', 'main cover', 'cover'],
    'min_age': ['policy holder minimum age', 'minimum age', 'min age', 'main age from'],
    'max_age': ['policy holder maximum age', 'maximum age', 'max age', 'main age to'],
    'dep_min_age': ['dependent minimum age', 'dep min age'],
    'dep_max_age': ['dependent holder maximum age', 'dependent maximum age', 'dep max age'],
    'underwriter': ['underwriter', 'insurer'],
    'enable_extended': [
        'enable for extended members',
        'enable extended members',
        'is extended addon',
        'extended member addon',
    ],
    'online_enabled': ['enable for online applications', 'is diy visible', 'diy visible'],
    'terms': ['terms and conditions optional', 'terms and conditions', 'terms text'],
    'admin_fee': ['admin fee'],
    'agent_commission': ['agent commission'],
    'scheme_fee': ['scheme fee'],
    'manager_fee': ['manager fee'],
    'office_fee': ['office fee'],
    'loyalty_programme': ['loyalty programme fee', 'loyalty programme'],
    'other_fees': ['other fees'],
    'service_fee': ['service fee'],
    'penalty_fee': ['penalty fee'],
    'cash_payout': ['cash payout'],
    'lapse_period': ['lapse period'],
}

_RULES_ALIASES = {
    'plan_type': ['plan type'],
    'plan_name': ['policy type name', 'plan name'],
    'plan_code': ['policy type code', 'plan code', 'template code'],
    'spouse_allowed': ['spouse', 'allow spouse'],
    'children_allowed': ['children', 'allow children'],
    'extended_allowed': ['extended', 'allow extended'],
    'no_extended': ['no of extended allowed', 'no of extended alllowed', 'extended allowed'],
    'no_children': ['no of children allowed', 'children allowed'],
    'no_spouse': ['no of spouse allowed', 'spouses allowed', 'spouse allowed'],
    'spouse_counts_as_ext': [
        'spouse counts as member on plan same as extended',
        'spouse counts as extended',
    ],
    'total_ext_spouse': [
        'total extended and spouse allowed',
        'total extended spouse allowed',
    ],
}


_TIER_SHEET_ALIASES = {
    'plan_code': ['policy type code', 'plan code', 'template code', 'code'],
    'plan_type': ['plan type', 'plan group', 'plan type group'],
    'user_type': ['member type', 'user type', 'dependent type', 'relationship'],
    'age_from': ['age from', 'min age', 'minimum age'],
    'age_to': ['age to', 'max age', 'maximum age'],
    'uw_cover': ['underwriter cover', 'underwriter cover amount', 'underwritter cover amount', 'uw cover'],
    'cover': ['cover amount', 'cover'],
    'uw_premium': ['underwriter premium', 'net risk rate', 'net risk', 'uw premium'],
    'binder_rate': ['binder branch rate', 'binder rate', 'branch rate', 'branch premium', 'branch buy rate'],
    'wholesale_rate': ['wholesale rate', 'wholesale cost'],
    'retail_premium': ['monthly premium', 'retail selling price', 'retail rate', 'retail premium', 'premium'],
    'underwriter': ['underwriter', 'insurer'],
}


def _extract_age_band_from_name(name):
    """Extract explicit `(min - max)` age band from a plan or extended row name."""
    m = re.search(r'\((\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\)', str(name or ''), flags=re.IGNORECASE)
    if not m:
        return None
    a_min, a_max = int(m.group(1)), int(m.group(2))
    if a_min <= a_max:
        return a_min, a_max
    return None


def _infer_rules_from_plan_row(plan_type_group, plan_name, max_members, has_extended_addons):
    """Infer allowance rules for 1-tab underwriter workbooks (e.g. RMA) lacking a Plan Rules tab."""
    label = f"{plan_type_group or ''} {plan_name or ''}".upper()
    m_plus = re.search(r'(?:MEMBER|\bM)\s*\+\s*(\d+)', label)
    if m_plus:
        ext_count = int(m_plus.group(1))
        return {
            'plan_type_group': str(plan_type_group or '').strip(),
            'spouses_allowed': 1,
            'children_allowed': 6,
            'extended_allowed': ext_count,
            'spouse_counts_as_extended': True,
            'total_extended_and_spouse_allowed': ext_count,
        }

    if 'FAMILY' in label:
        spouses_allowed = 1
        children_allowed = max(0, max_members - 2) if max_members >= 2 else 6
    elif 'SINGLE PARENT' in label or 'CHILDREN' in label:
        spouses_allowed = 0
        children_allowed = max(0, max_members - 1) if max_members >= 2 else 6
    elif 'SPOUSE' in label:
        spouses_allowed = 1
        children_allowed = 0
    else:
        spouses_allowed = 0
        children_allowed = 0

    return {
        'plan_type_group': str(plan_type_group or '').strip(),
        'spouses_allowed': spouses_allowed,
        'children_allowed': children_allowed,
        'extended_allowed': 8 if has_extended_addons else 0,
        'spouse_counts_as_extended': False,
        'total_extended_and_spouse_allowed': 0,
    }


def _canonical_member_tier_type(raw_val, max_age=99):
    low = str(raw_val or '').strip().lower()
    if low == 'spouse':
        return 'Spouse'
    if low == 'child':
        return 'Child'
    if low in ('extended child', 'extended rider 1') or ('extended' in low and int(max_age or 99) <= 17):
        return 'Extended Child'
    if low in ('extended', 'extended family', 'adult'):
        return 'Extended'
    return 'Extended Child' if int(max_age or 99) <= 17 else 'Extended'


def _parse_member_tiers_sheet(ws):
    """Parse an optional 3rd 'Member Tiers' sheet into tier specification dicts."""
    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter, None)
    if not header:
        return []
    col = _map_headers(header, _TIER_SHEET_ALIASES)
    if 'age_from' not in col or 'age_to' not in col or 'cover' not in col:
        return []

    parsed = []
    for row in rows_iter:
        raw_code = row[col['plan_code']] if 'plan_code' in col and col['plan_code'] < len(row) else 'ALL'
        code = 'ALL' if str(raw_code or '').strip().upper() in ('', 'ALL', '*') else normalize_plan_code(raw_code)

        def _val(key):
            idx = col.get(key)
            return row[idx] if idx is not None and idx < len(row) else None

        age_from = _parse_int(_val('age_from'), 0)
        age_to = _parse_int(_val('age_to'), 99)
        cover_amt = _parse_dec(_val('cover'), Decimal('0.00'))
        if cover_amt <= 0:
            continue
        uw_cover_amt = _parse_dec(_val('uw_cover'), cover_amt)
        uw_prem = _parse_dec(_val('uw_premium'), Decimal('0.00'))
        raw_binder = _parse_opt_dec(_val('binder_rate'))
        raw_wholesale = _parse_opt_dec(_val('wholesale_rate'))
        raw_retail = _parse_opt_dec(_val('retail_premium'))
        binder_rate = raw_binder if raw_binder is not None else uw_prem
        wholesale_rate = raw_wholesale if raw_wholesale is not None else binder_rate
        retail_rate = raw_retail if raw_retail is not None else wholesale_rate

        parsed.append({
            'plan_code': code,
            'plan_type_group': str(_val('plan_type') or '').strip(),
            'underwriter': str(_val('underwriter') or '').strip(),
            'user_type': _canonical_member_tier_type(_val('user_type'), max_age=age_to),
            'age_from': age_from,
            'age_to': age_to,
            'cover': cover_amt,
            'underwriter_cover': uw_cover_amt,
            'underwriter_premium': uw_prem,
            'binder_rate': binder_rate,
            'wholesale_rate': wholesale_rate,
            'premium': retail_rate,
        })
    return parsed


def _parse_rules_sheet(ws):
    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter, None)
    if not header:
        return {}
    col = _map_headers(header, _RULES_ALIASES)
    if 'plan_code' not in col:
        return {}

    rules_by_code = {}
    for row in rows_iter:
        raw_code = row[col['plan_code']] if col['plan_code'] < len(row) else None
        code = normalize_plan_code(raw_code)
        if not code:
            continue

        def _val(key):
            idx = col.get(key)
            return row[idx] if idx is not None and idx < len(row) else None

        sp_allowed = _parse_bool(_val('spouse_allowed'), default=False)
        ch_allowed = _parse_bool(_val('children_allowed'), default=False)
        ex_allowed = _parse_bool(_val('extended_allowed'), default=False)

        no_sp = _parse_int(_val('no_spouse'), 1 if sp_allowed else 0)
        no_ch = _parse_int(_val('no_children'), 0)
        no_ex = _parse_int(_val('no_extended'), 0)
        sp_counts = _parse_bool(_val('spouse_counts_as_ext'), default=False)
        total_ext_sp = _parse_int(_val('total_ext_spouse'), 0)

        rules_by_code[code] = {
            'plan_type_group': str(_val('plan_type') or '').strip(),
            'spouses_allowed': no_sp if sp_allowed or no_sp > 0 else 0,
            'children_allowed': no_ch if ch_allowed or no_ch > 0 else 0,
            'extended_allowed': no_ex if ex_allowed or no_ex > 0 else 0,
            'spouse_counts_as_extended': sp_counts,
            'total_extended_and_spouse_allowed': total_ext_sp,
        }
    return rules_by_code


def _get_or_create_branch_master_scheme(branch):
    """
    Find or auto-create a dedicated Master Templates container scheme under `branch`
    so Executives can import underwriter master books per branch without manually
    creating a placeholder scheme first.
    """
    scheme_name = f'{branch.name} — Master Templates'
    existing = Scheme.objects.filter(branch=branch, name=scheme_name).first()
    if existing:
        return existing
    bank = branch.bank or Bank.objects.first()
    prefix_base = re.sub(r'[^A-Z0-9]', '', (branch.code or branch.name).upper())[:8] or 'MSTR'
    return Scheme.objects.create(
        branch=branch,
        name=scheme_name,
        prefix=f'{prefix_base}-MT',
        registration_no='MASTER-CATALOG',
        fsp_number='MASTER-CATALOG',
        email=f'master-{branch.pk}@legacycore.local',
        phone='0000000000',
        debit_order_no='MASTER',
        bank=bank,
        account_no='0000000000',
        active=True,
    )


@transaction.atomic
def import_executive_master_workbook(
    master_file,
    *,
    rules_file=None,
    target_branch=None,
    target_scheme=None,
    catalog_scope='branch',
    direct_to_scheme=False,
    underwriter_override='',
    spread_type='none',
    spread_value=Decimal('0.00'),
    update_existing=True,
    user=None,
    request=None,
):
    """
    Executive / Admin ONLY: Import a 1-tab or 2-tab Plan & Rules workbook
    (or two separate Policy Fields + Plan Rules files) into the Central Plan Catalog
    or directly into a specific Scheme / Funeral Parlour as live sellable plans.
    """
    if user is not None and not (user.is_superuser or user_has_role(user, 'Administrator')):
        raise PermissionDenied('Only Administrators / Executives may import Master Underwriter rate sheets.')

    if catalog_scope == 'scheme':
        direct_to_scheme = True
        catalog_scope = 'branch'
    if catalog_scope not in ('branch', 'global'):
        catalog_scope = 'branch'

    if direct_to_scheme:
        if target_scheme is None:
            raise ValidationError('Please select a Target Scheme / Funeral Parlour.')
        container_scheme = target_scheme
        eff_branch = target_scheme.branch
        eff_scope = 'branch'
    elif target_scheme is not None:
        container_scheme = target_scheme
        eff_branch = None if catalog_scope == 'global' else target_scheme.branch
        eff_scope = catalog_scope
    else:
        if target_branch is None:
            target_branch = Branch.objects.order_by('id').first()
        if target_branch is None:
            raise ValidationError('Please create at least one Branch before importing master plans.')
        container_scheme = _get_or_create_branch_master_scheme(target_branch)
        eff_branch = None if catalog_scope == 'global' else target_branch
        eff_scope = catalog_scope

    wb = openpyxl.load_workbook(master_file, data_only=True)

    # Identify Policy Fields sheet, optional Plan Rules sheet, and optional Member Tiers sheet
    ws_fields = None
    ws_rules = None
    ws_tiers = None
    for sname in wb.sheetnames:
        low = sname.strip().lower()
        if 'policy field' in low or 'plan setup' in low:
            ws_fields = wb[sname]
        elif 'tier' in low or 'extended rate' in low:
            ws_tiers = wb[sname]
        elif 'rule' in low or low == 'sheet1':
            if ws_fields is None and len(wb.sheetnames) == 1:
                ws_fields = wb[sname]
            else:
                ws_rules = wb[sname]

    if ws_fields is None:
        ws_fields = wb.active

    # Parse rules from optional second file OR embedded Plan Rules tab
    rules_by_code = {}
    if rules_file is not None:
        wb_rules = openpyxl.load_workbook(rules_file, data_only=True)
        for sname in wb_rules.sheetnames:
            parsed = _parse_rules_sheet(wb_rules[sname])
            if parsed:
                rules_by_code.update(parsed)
                break
        wb_rules.close()
    elif ws_rules is not None and ws_rules != ws_fields:
        rules_by_code = _parse_rules_sheet(ws_rules)

    explicit_sheet_tiers = []
    if ws_tiers is not None and ws_tiers != ws_fields:
        explicit_sheet_tiers = _parse_member_tiers_sheet(ws_tiers)

    rows_iter = ws_fields.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if not header_row:
        raise ValidationError('Uploaded Policy Fields workbook is empty.')

    col = _map_headers(header_row, _PF_ALIASES)
    if 'plan_code' not in col or 'plan_name' not in col:
        raise ValidationError(
            'Could not find required "Policy Type Code" and "Policy Type Name" columns in the Policy Fields sheet.'
        )

    from members.services_policy_pricing import build_statutory_child_tier_specs

    base_rows = []
    extended_addon_rows = []
    errors = []

    def _compute_pricing_tiers(uw_prem, raw_binder, raw_wholesale, raw_retail):
        if raw_binder is not None:
            b_rate = raw_binder
        elif spread_type == 'flat' and spread_value:
            b_rate = (uw_prem + Decimal(spread_value)).quantize(Decimal('0.01'))
        elif spread_type == 'pct' and spread_value:
            b_rate = (uw_prem * (Decimal('1') + (Decimal(spread_value) / Decimal('100')))).quantize(Decimal('0.01'))
        else:
            b_rate = uw_prem
        w_rate = raw_wholesale if raw_wholesale is not None else b_rate
        r_rate = raw_retail if raw_retail is not None else w_rate
        return b_rate, w_rate, r_rate

    for row_idx, row in enumerate(rows_iter, start=2):
        def _val(key):
            idx = col.get(key)
            return row[idx] if idx is not None and idx < len(row) else None

        code = normalize_plan_code(_val('plan_code'))
        plan_name = str(_val('plan_name') or '').strip()
        if not code and not plan_name:
            continue
        if not code or not plan_name:
            errors.append(f'Row {row_idx}: Missing Policy Type Code or Policy Type Name.')
            continue

        try:
            uw_prem = _parse_dec(_val('uw_premium'), Decimal('0.00'))
            binder_rate, wholesale_rate, retail_rate = _compute_pricing_tiers(
                uw_prem,
                _parse_opt_dec(_val('binder_rate')),
                _parse_opt_dec(_val('wholesale_rate')),
                _parse_opt_dec(_val('retail_premium')),
            )
            min_age = _parse_int(_val('min_age'), 18)
            max_age = _parse_int(_val('max_age'), 99)
            cover_amt = _parse_dec(_val('cover'), Decimal('0.00'))
            uw_cover_amt = _parse_dec(_val('uw_cover'), cover_amt)
            payout_raw = str(_val('payout_type') or '').strip().lower()
            policy_type = 'service' if 'serv' in payout_raw else 'cash'
            underwriter = (underwriter_override or str(_val('underwriter') or '')).strip()
            plan_type_group = str(_val('plan_type') or '').strip()
            enable_ext_flag = _parse_bool(_val('enable_extended'), default=False)
            is_ext_group = (
                'EXTENDED MEMBER' in plan_type_group.upper()
                and 'MEMBER +' not in plan_type_group.upper()
            )

            if enable_ext_flag or is_ext_group:
                name_band = _extract_age_band_from_name(plan_name)
                if name_band and name_band != (min_age, max_age):
                    min_age, max_age = name_band
                extended_addon_rows.append({
                    'plan_code': code,
                    'plan_type_group': plan_type_group,
                    'underwriter': underwriter,
                    'user_type': 'Extended Child' if max_age <= 17 else 'Extended',
                    'age_from': min_age,
                    'age_to': max_age,
                    'cover': cover_amt,
                    'underwriter_cover': uw_cover_amt,
                    'underwriter_premium': uw_prem,
                    'binder_rate': binder_rate,
                    'wholesale_rate': wholesale_rate,
                    'premium': retail_rate,
                })
                continue

            base_rows.append({
                'row_idx': row_idx,
                'code': code,
                'plan_name': plan_name,
                'plan_type_group': plan_type_group,
                'policy_type': policy_type,
                'underwriter': underwriter,
                'cover_amt': cover_amt,
                'uw_cover_amt': uw_cover_amt,
                'uw_prem': uw_prem,
                'binder_rate': binder_rate,
                'wholesale_rate': wholesale_rate,
                'retail_rate': retail_rate,
                'min_age': min_age,
                'max_age': max_age,
                'dep_min_age': _parse_int(_val('dep_min_age'), 0),
                'dep_max_age': _parse_int(_val('dep_max_age'), 99),
                'joining_fee': _parse_dec(_val('joining_fee'), Decimal('0.00')),
                'waiting_period': _parse_int(_val('waiting_period'), 6),
                'lapse_period': _parse_int(_val('lapse_period'), 2),
                'max_members': _parse_int(_val('max_members'), 0),
                'online_enabled': _parse_bool(_val('online_enabled'), default=True),
                'terms_text': str(_val('terms') or '').strip(),
                'admin_fee': _parse_dec(_val('admin_fee'), Decimal('0.00')),
                'agent_commission': _parse_dec(_val('agent_commission'), Decimal('0.00')),
                'scheme_fee': _parse_dec(_val('scheme_fee'), Decimal('0.00')),
                'manager_fee': _parse_dec(_val('manager_fee'), Decimal('0.00')),
                'office_fee': _parse_dec(_val('office_fee'), Decimal('0.00')),
                'loyalty_programme': _parse_dec(_val('loyalty_programme'), Decimal('0.00')),
                'other_fees': _parse_dec(_val('other_fees'), Decimal('0.00')),
                'service_fee': _parse_dec(_val('service_fee'), Decimal('0.00')),
                'penalty_fee': _parse_dec(_val('penalty_fee'), Decimal('0.00')),
                'cash_payout': _parse_dec(_val('cash_payout'), Decimal('0.00')),
            })
        except Exception as exc:
            errors.append(f'Row {row_idx} ({code}): {exc}')

    created_count = 0
    updated_count = 0
    rules_matched = 0
    tiers_created = 0

    for item in base_rows:
        code = item['code']
        underwriter = item['underwriter']
        plan_type_group = item['plan_type_group']

        try:
            matching_ext_addons = [
                t for t in extended_addon_rows
                if not underwriter or not t['underwriter'] or t['underwriter'].lower() == underwriter.lower()
            ]
            matching_sheet_tiers = [
                t for t in explicit_sheet_tiers
                if (
                    t['plan_code'] == 'ALL'
                    or t['plan_code'].upper() == code.upper()
                    or (t['plan_type_group'] and plan_type_group and t['plan_type_group'].lower() == plan_type_group.lower())
                )
                and (not underwriter or not t['underwriter'] or t['underwriter'].lower() == underwriter.lower())
            ]
            has_ext_addons = bool(matching_ext_addons or any(t['user_type'] in ('Extended', 'Extended Child') for t in matching_sheet_tiers))

            rule = rules_by_code.get(code)
            if rule:
                rules_matched += 1
                if not plan_type_group:
                    plan_type_group = rule['plan_type_group']
            else:
                rule = _infer_rules_from_plan_row(
                    plan_type_group,
                    item['plan_name'],
                    item['max_members'],
                    has_ext_addons,
                )

            dep_max_age = item['dep_max_age']
            all_ext_candidates = matching_ext_addons + [
                t for t in matching_sheet_tiers if t['user_type'] in ('Extended', 'Extended Child')
            ]
            if all_ext_candidates:
                dep_max_age = max(dep_max_age, max(t['age_to'] for t in all_ext_candidates))

            defaults = {
                'name': item['plan_name'][:100],
                'plan_type_group': plan_type_group[:120],
                'template_code': code[:50],
                'is_master_template': not direct_to_scheme,
                'is_wholesale': not direct_to_scheme,
                'catalog_scope': eff_scope,
                'master_branch': eff_branch,
                'scheme': container_scheme,
                'policy_type': item['policy_type'],
                'underwriter': underwriter[:100],
                'main_cover': item['cover_amt'],
                'main_uw_cover': item['uw_cover_amt'],
                'main_uw_premium': item['uw_prem'],
                'binder_rate': item['binder_rate'],
                'wholesale_rate': item['wholesale_rate'],
                'main_premium': item['retail_rate'],
                'premium': item['retail_rate'],
                'joining_fee': item['joining_fee'],
                'waiting_period': item['waiting_period'],
                'lapse_period': item['lapse_period'],
                'max_members': item['max_members'],
                'main_age_from': item['min_age'],
                'main_age_to': item['max_age'],
                'min_age': item['min_age'],
                'max_age': item['max_age'],
                'dependent_min_age': item['dep_min_age'],
                'dependent_max_age': dep_max_age,
                'is_diy_visible': item['online_enabled'],
                'terms_text': item['terms_text'],
                'admin_fee': item['admin_fee'],
                'agent_commission': item['agent_commission'],
                'scheme_fee': item['scheme_fee'],
                'manager_fee': item['manager_fee'],
                'office_fee': item['office_fee'],
                'loyalty_programme': item['loyalty_programme'],
                'other_fees': item['other_fees'],
                'service_fee': item['service_fee'],
                'penalty_fee': item['penalty_fee'],
                'cash_payout': item['cash_payout'],
                'is_active': True,
            }

            if rule:
                defaults.update({
                    'spouses_allowed': rule['spouses_allowed'],
                    'children_allowed': rule['children_allowed'],
                    'extended_allowed': rule['extended_allowed'],
                    'spouse_counts_as_extended': rule['spouse_counts_as_extended'],
                    'total_extended_and_spouse_allowed': rule['total_extended_and_spouse_allowed'],
                })

            if direct_to_scheme:
                existing_qs = Plan.objects.filter(
                    scheme=container_scheme,
                    template_code__iexact=code,
                    name__iexact=item['plan_name'][:100],
                    is_master_template=False,
                )
            else:
                existing_qs = Plan.objects.filter(
                    template_code__iexact=code,
                    is_master_template=True,
                    catalog_scope=eff_scope,
                    master_branch=eff_branch,
                )
            if underwriter:
                existing_qs = existing_qs.filter(underwriter__iexact=underwriter)
            existing = existing_qs.first()

            if existing:
                if update_existing:
                    for k, v in defaults.items():
                        setattr(existing, k, v)
                    existing.save()
                    plan_obj = existing
                    updated_count += 1
                else:
                    plan_obj = None
            else:
                plan_obj = Plan.objects.create(**defaults)
                created_count += 1

            if plan_obj is not None:
                has_imported_tiers = bool(all_ext_candidates or matching_sheet_tiers)
                if has_imported_tiers:
                    PlanMemberTier.objects.filter(plan=plan_obj).delete()
                    tier_objs = []
                    seen_keys = set()

                    def _queue_tier(user_type, age_from, age_to, cover, uw_cover, uw_prem, b_rate, w_rate, prem):
                        key = (user_type, int(age_from), int(age_to), Decimal(cover))
                        if key in seen_keys:
                            return
                        seen_keys.add(key)
                        tier_objs.append(PlanMemberTier(
                            plan=plan_obj,
                            user_type=user_type,
                            age_from=age_from,
                            age_to=age_to,
                            cover=cover,
                            underwriter_cover=uw_cover,
                            underwriter_premium=uw_prem,
                            binder_rate=b_rate,
                            wholesale_rate=w_rate,
                            premium=prem,
                        ))

                    for t in matching_sheet_tiers:
                        if t['user_type'] in ('Extended', 'Extended Child') and item['cover_amt'] > 0 and t['cover'] > item['cover_amt']:
                            continue
                        _queue_tier(
                            t['user_type'],
                            t['age_from'],
                            t['age_to'],
                            t['cover'],
                            t['underwriter_cover'],
                            t['underwriter_premium'],
                            t['binder_rate'],
                            t['wholesale_rate'],
                            t['premium'],
                        )

                    if plan_obj.spouses_allowed > 0 and not any(t.user_type == 'Spouse' for t in tier_objs):
                        sp_min = max(18, int(plan_obj.dependent_min_age or 18))
                        sp_max = max(sp_min, int(plan_obj.dependent_max_age or 84))
                        _queue_tier(
                            'Spouse',
                            sp_min,
                            sp_max,
                            plan_obj.main_cover,
                            plan_obj.main_uw_cover,
                            Decimal('0.00'),
                            Decimal('0.00'),
                            Decimal('0.00'),
                            Decimal('0.00'),
                        )

                    if plan_obj.children_allowed > 0 and not any(t.user_type == 'Child' for t in tier_objs):
                        for spec in build_statutory_child_tier_specs(plan_obj.main_cover, plan_obj.main_uw_cover):
                            _queue_tier(
                                'Child',
                                spec['age_from'],
                                spec['age_to'],
                                spec['cover_decimal'],
                                spec['uw_cover_decimal'],
                                Decimal('0.00'),
                                Decimal('0.00'),
                                Decimal('0.00'),
                                Decimal('0.00'),
                            )

                    if plan_obj.extended_allowed > 0:
                        for ext in matching_ext_addons:
                            if item['cover_amt'] > 0 and ext['cover'] > item['cover_amt']:
                                continue
                            _queue_tier(
                                ext['user_type'],
                                ext['age_from'],
                                ext['age_to'],
                                ext['cover'],
                                ext['underwriter_cover'],
                                ext['underwriter_premium'],
                                ext['binder_rate'],
                                ext['wholesale_rate'],
                                ext['premium'],
                            )

                    if tier_objs:
                        PlanMemberTier.objects.bulk_create(tier_objs)
                        tiers_created += len(tier_objs)
                else:
                    if plan_obj.spouses_allowed > 0 and not PlanMemberTier.objects.filter(plan=plan_obj, user_type='Spouse').exists():
                        sp_min = max(18, int(plan_obj.dependent_min_age or 18))
                        sp_max = max(sp_min, int(plan_obj.dependent_max_age or 99))
                        PlanMemberTier.objects.create(
                            plan=plan_obj,
                            user_type='Spouse',
                            age_from=sp_min,
                            age_to=sp_max,
                            cover=plan_obj.main_cover,
                            underwriter_cover=plan_obj.main_uw_cover,
                            underwriter_premium=Decimal('0.00'),
                            binder_rate=Decimal('0.00'),
                            wholesale_rate=Decimal('0.00'),
                            premium=Decimal('0.00'),
                        )
                        tiers_created += 1
                    if plan_obj.children_allowed > 0 and not PlanMemberTier.objects.filter(plan=plan_obj, user_type='Child').exists():
                        child_objs = [
                            PlanMemberTier(
                                plan=plan_obj,
                                user_type='Child',
                                age_from=spec['age_from'],
                                age_to=spec['age_to'],
                                cover=spec['cover_decimal'],
                                underwriter_cover=spec['uw_cover_decimal'],
                                underwriter_premium=Decimal('0.00'),
                                binder_rate=Decimal('0.00'),
                                wholesale_rate=Decimal('0.00'),
                                premium=Decimal('0.00'),
                            )
                            for spec in build_statutory_child_tier_specs(plan_obj.main_cover, plan_obj.main_uw_cover)
                        ]
                        PlanMemberTier.objects.bulk_create(child_objs)
                        tiers_created += len(child_objs)

        except Exception as exc:
            errors.append(f'Row {item["row_idx"]} ({code}): {exc}')

    wb.close()

    try:
        from audit.models import AuditLog
        AuditLog.log_update(
            container_scheme,
            user=user,
            request=request,
            changes={
                'action': 'direct_scheme_plan_import' if direct_to_scheme else 'executive_master_plan_import',
                'catalog_scope': eff_scope,
                'scheme': container_scheme.name if direct_to_scheme else '',
                'branch': eff_branch.name if eff_branch else 'Global',
                'created': created_count,
                'updated': updated_count,
                'rules_matched': rules_matched,
                'extended_addon_rows': len(extended_addon_rows),
                'tiers_created': tiers_created,
            },
        )
    except Exception:
        pass

    return {
        'created': created_count,
        'updated': updated_count,
        'rules_matched': rules_matched,
        'extended_addon_rows': len(extended_addon_rows),
        'tiers_created': tiers_created,
        'errors': errors,
        'container_scheme': container_scheme,
    }


# ──────────────────────────────────────────────────────────────────────────────
# Branch-Safe Rate Sheet Export & Upload (ZERO Net Risk / Executive Spread!)
# ──────────────────────────────────────────────────────────────────────────────

def _format_rules_summary(plan):
    parts = [
        f'Wait {plan.waiting_period}m',
        f'Lapse {plan.lapse_period}m',
        f'Sp:{plan.spouses_allowed} Ch:{plan.children_allowed} Ext:{plan.extended_allowed}',
    ]
    if plan.spouse_counts_as_extended and plan.total_extended_and_spouse_allowed:
        parts.append(f'Sp+Ext<={plan.total_extended_and_spouse_allowed}')
    if plan.max_members:
        parts.append(f'Max:{plan.max_members}')
    return ' | '.join(parts)


def build_branch_safe_rate_sheet_workbook(plans_qs, *, target_scheme=None):
    """
    Generate a Branch-Safe Rate Sheet (.xlsx) containing ONLY:
      - Master Plan ID, Code, Underwriter, Plan Type, Name, Cover, Ages, Rules Summary
      - Your Branch Rate (Read-Only) = Binder Rate
      - Editable yellow columns: Wholesale Rate (Scheme Cost), Retail Selling Price,
        Joining Fee, Admin Fee, Scheme Fee, Agent Commission, Include (YES/NO)

    STRICTLY NEVER includes Underwriter Premium (Net Risk Rate) or Executive Spread.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Branch Rate Sheet'

    headers = [
        'Master Plan ID',
        'Policy Type Code',
        'Underwriter',
        'Plan Type',
        'Policy Type Name',
        'Cover Amount',
        'Age Band',
        'Rules Summary',
        'Your Branch Rate (Read-Only)',
        'Wholesale Rate (Scheme Cost)',
        'Retail Selling Price',
        'Joining Fee',
        'Admin Fee',
        'Scheme Fee',
        'Agent Commission',
        'Include (YES/NO)',
    ]
    ws.append(headers)
    _style_header_row(ws, fill_hex='0F172A')

    # Distinct header colors: blue for locked Branch Rate, amber for editable yellow inputs
    ws.cell(row=1, column=9).fill = PatternFill(start_color='1D4ED8', end_color='1D4ED8', fill_type='solid')
    for c in (10, 11, 12, 13, 14, 15, 16):
        ws.cell(row=1, column=c).fill = PatternFill(start_color='B45309', end_color='B45309', fill_type='solid')

    existing_by_master = {}
    existing_by_code = {}
    if target_scheme is not None:
        for sp in Plan.objects.filter(scheme=target_scheme):
            if sp.master_plan_id:
                existing_by_master[sp.master_plan_id] = sp
            if sp.template_code:
                existing_by_code[sp.template_code.upper()] = sp

    blue_fill = PatternFill(start_color='EFF6FF', end_color='EFF6FF', fill_type='solid')
    yellow_fill = PatternFill(start_color='FEF3C7', end_color='FEF3C7', fill_type='solid')

    for master in plans_qs:
        existing = existing_by_master.get(master.pk) or existing_by_code.get((master.template_code or '').upper())
        branch_rate = float(master.effective_binder_rate)
        ws_val = float(existing.effective_wholesale_rate) if existing else ''
        retail_val = float(existing.effective_retail_rate) if existing else ''

        ws.append([
            master.pk,
            master.template_code,
            master.underwriter or '',
            master.plan_type_group or '',
            existing.name if existing else master.name,
            float(master.main_cover or 0),
            f'{master.main_age_from}+ (No max)' if (master.main_age_to or 0) >= 99 else f'{master.main_age_from} - {master.main_age_to}',
            _format_rules_summary(master),
            branch_rate,
            ws_val,
            retail_val,
            float(existing.joining_fee if existing else master.joining_fee or 0),
            float(existing.admin_fee if existing else master.admin_fee or 0),
            float(existing.scheme_fee if existing else master.scheme_fee or 0),
            float(existing.agent_commission if existing else master.agent_commission or 0),
            'YES',
        ])
        r = ws.max_row
        ws.cell(row=r, column=9).fill = blue_fill
        ws.cell(row=r, column=9).font = Font(bold=True, color='1E3A8A')
        for c in (10, 11, 12, 13, 14, 15, 16):
            ws.cell(row=r, column=c).fill = yellow_fill

    ws.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{ws.max_row}'
    _autosize_columns(ws)
    return wb


_BRANCH_SHEET_ALIASES = {
    'master_plan_id': ['master plan id', 'master id'],
    'plan_code': ['policy type code', 'plan code', 'template code'],
    'underwriter': ['underwriter'],
    'plan_name': ['policy type name', 'plan name'],
    'wholesale_rate': ['wholesale rate scheme cost', 'wholesale rate', 'wholesale cost'],
    'retail_premium': ['retail selling price', 'monthly premium', 'retail rate', 'retail premium'],
    'joining_fee': ['joining fee'],
    'admin_fee': ['admin fee'],
    'scheme_fee': ['scheme fee'],
    'agent_commission': ['agent commission'],
    'include': ['include yes no', 'include'],
}


@transaction.atomic
def import_branch_safe_rate_sheet_workbook(
    file_obj,
    *,
    target_scheme,
    update_existing=True,
    user=None,
    request=None,
):
    """
    Branch Owner / Admin: Upload a completed Branch Rate Sheet (.xlsx) to bulk-create
    or update plans for `target_scheme`, strictly enforcing:
      - Per-branch isolation on referenced Master Plans
      - Wholesale Rate >= Master Binder Rate (Branch Rate)
      - Retail Selling Price >= Wholesale Rate
      - Master Net Risk Rate & Binder Rate are NEVER overwritten by branch uploads
    """
    if user is not None and not (user.is_superuser or user_has_role(user, 'Administrator')):
        if not user_has_role(user, 'Branch Owner') or not getattr(user, 'branch_id', None) or target_scheme.branch_id != user.branch_id:
            raise PermissionDenied('You can only upload Branch Rate Sheets for schemes in your own branch.')

    wb = openpyxl.load_workbook(file_obj, data_only=True)
    ws = wb['Branch Rate Sheet'] if 'Branch Rate Sheet' in wb.sheetnames else wb.active
    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter, None)
    if not header:
        raise ValidationError('Uploaded Branch Rate Sheet is empty.')

    col = _map_headers(header, _BRANCH_SHEET_ALIASES)
    if 'master_plan_id' not in col and 'plan_code' not in col:
        raise ValidationError('Branch Rate Sheet must contain "Master Plan ID" or "Policy Type Code".')

    created_count = 0
    updated_count = 0
    skipped_count = 0
    errors = []

    for row_idx, row in enumerate(rows_iter, start=2):
        def _val(key):
            idx = col.get(key)
            return row[idx] if idx is not None and idx < len(row) else None

        include_flag = _parse_bool(_val('include'), default=True)
        if not include_flag:
            skipped_count += 1
            continue

        raw_mid = _val('master_plan_id')
        master_id = int(float(raw_mid)) if raw_mid is not None and str(raw_mid).strip() != '' else None
        code = normalize_plan_code(_val('plan_code'))
        uw = str(_val('underwriter') or '').strip()

        if not master_id and not code:
            continue

        try:
            raw_ws = _parse_opt_dec(_val('wholesale_rate'))
            raw_ret = _parse_opt_dec(_val('retail_premium'))
            if raw_ws is None and raw_ret is None:
                skipped_count += 1
                continue

            source = resolve_plan_by_code(
                plan_code=code,
                branch=target_scheme.branch,
                underwriter=uw,
                prefer_master=True,
                master_plan_id=master_id,
                user=user,
            )
            if not source:
                errors.append(f'Row {row_idx}: Master plan not found for code "{code or master_id}".')
                continue

            if user is not None and not can_user_access_catalog_plan(user, source):
                errors.append(f'Row {row_idx}: Access denied to master plan #{source.pk}.')
                continue

            locked_binder = source.effective_binder_rate
            wholesale = raw_ws if raw_ws is not None else locked_binder
            retail = raw_ret if raw_ret is not None else wholesale

            if wholesale < locked_binder:
                errors.append(
                    f'Row {row_idx} ({source.template_code}): Wholesale rate (R{wholesale:.2f}) '
                    f'cannot be lower than your Branch Rate (R{locked_binder:.2f}).'
                )
                continue
            if retail < wholesale:
                errors.append(
                    f'Row {row_idx} ({source.template_code}): Retail selling price (R{retail:.2f}) '
                    f'cannot be lower than Wholesale cost (R{wholesale:.2f}).'
                )
                continue

            plan_name = str(_val('plan_name') or source.name).strip()[:100]
            joining_fee = _parse_opt_dec(_val('joining_fee'))
            admin_fee = _parse_opt_dec(_val('admin_fee'))
            scheme_fee = _parse_opt_dec(_val('scheme_fee'))
            agent_comm = _parse_opt_dec(_val('agent_commission'))

            existing = (
                Plan.objects.filter(scheme=target_scheme, master_plan=source).first()
                or Plan.objects.filter(scheme=target_scheme, template_code__iexact=source.template_code, underwriter__iexact=source.underwriter).first()
                or Plan.objects.filter(scheme=target_scheme, name__iexact=plan_name).first()
            )

            fields_data = {
                'name': plan_name,
                'plan_type_group': source.plan_type_group,
                'template_code': source.template_code,
                'is_master_template': False,
                'is_wholesale': False,
                'catalog_scope': 'branch',
                'master_branch': target_scheme.branch,
                'master_plan': source,
                'description': source.description,
                'policy_type': source.policy_type,
                'scheme': target_scheme,
                'underwriter': source.underwriter,
                'main_cover': source.main_cover,
                'main_uw_cover': source.main_uw_cover,
                # Strictly locked to Master Plan upstream tiers
                'main_uw_premium': source.main_uw_premium,
                'binder_rate': locked_binder,
                # Branch-set Wholesale & Retail
                'wholesale_rate': wholesale,
                'main_premium': retail,
                'premium': retail,
                'main_age_from': source.main_age_from,
                'main_age_to': source.main_age_to,
                'min_age': source.min_age,
                'max_age': source.max_age,
                'dependent_min_age': source.dependent_min_age,
                'dependent_max_age': source.dependent_max_age,
                'waiting_period': source.waiting_period,
                'lapse_period': source.lapse_period,
                'max_members': source.max_members,
                'spouses_allowed': source.spouses_allowed,
                'children_allowed': source.children_allowed,
                'extended_allowed': source.extended_allowed,
                'spouse_counts_as_extended': source.spouse_counts_as_extended,
                'total_extended_and_spouse_allowed': source.total_extended_and_spouse_allowed,
                'joining_fee': joining_fee if joining_fee is not None else source.joining_fee,
                'admin_fee': admin_fee if admin_fee is not None else source.admin_fee,
                'scheme_fee': scheme_fee if scheme_fee is not None else source.scheme_fee,
                'agent_commission': agent_comm if agent_comm is not None else source.agent_commission,
                'cash_payout': source.cash_payout,
                'office_fee': source.office_fee,
                'manager_fee': source.manager_fee,
                'loyalty_programme': source.loyalty_programme,
                'other_fees': source.other_fees,
                'service_fee': source.service_fee,
                'penalty_fee': source.penalty_fee,
                'terms_text': source.terms_text,
                'is_active': True,
                'is_diy_visible': source.is_diy_visible,
            }

            if existing:
                if update_existing:
                    for k, v in fields_data.items():
                        setattr(existing, k, v)
                    existing.save()
                    updated_count += 1
                else:
                    skipped_count += 1
            else:
                new_plan = Plan.objects.create(**fields_data)
                for tier in PlanMemberTier.objects.filter(plan=source):
                    PlanMemberTier.objects.create(
                        plan=new_plan,
                        user_type=tier.user_type,
                        age_from=tier.age_from,
                        age_to=tier.age_to,
                        cover=tier.cover,
                        premium=tier.premium,
                        underwriter_cover=tier.underwriter_cover,
                        underwriter_premium=tier.underwriter_premium,
                        binder_rate=tier.binder_rate,
                        wholesale_rate=tier.wholesale_rate,
                        extended_commission=tier.extended_commission,
                    )
                for pt in PlanTier.objects.filter(plan=source):
                    PlanTier.objects.create(
                        plan=new_plan,
                        user_type=pt.user_type,
                        age_from=pt.age_from,
                        age_to=pt.age_to,
                        cover_amount=pt.cover_amount,
                        premium_amount=pt.premium_amount,
                        uw_cover=pt.uw_cover,
                        uw_premium=pt.uw_premium,
                        tier_admin_fee=pt.tier_admin_fee,
                        description=pt.description,
                    )
                created_count += 1

        except PermissionDenied as exc:
            errors.append(f'Row {row_idx}: {exc}')
        except Exception as exc:
            errors.append(f'Row {row_idx} ({code}): {exc}')

    wb.close()

    try:
        from audit.models import AuditLog
        AuditLog.log_update(
            target_scheme,
            user=user,
            request=request,
            changes={
                'action': 'branch_safe_rate_sheet_import',
                'created': created_count,
                'updated': updated_count,
                'skipped': skipped_count,
                'errors_count': len(errors),
            },
        )
    except Exception:
        pass

    return {
        'created': created_count,
        'updated': updated_count,
        'skipped': skipped_count,
        'errors': errors,
    }


_BESPOKE_SHEET_ALIASES = {
    'plan_code': ['master product code', 'policy type code', 'plan code', 'template code', 'master code'],
    'underwriter': ['underwriter'],
    'bespoke_name': ['bespoke product name', 'client plan name', 'policy type name', 'plan name', 'bespoke name'],
    'policy_type': ['policy type service cash', 'policy type', 'service or cash'],
    'client_cover': ['client cover amount', 'client cover', 'cover amount'],
    'cash_payout': ['cash payout optional', 'cash payout'],
    'wholesale_rate': ['wholesale rate scheme cost', 'wholesale rate', 'wholesale cost'],
    'retail_premium': ['retail selling price', 'monthly premium', 'retail rate', 'retail premium'],
    'joining_fee': ['joining fee'],
    'admin_fee': ['admin fee'],
    'scheme_fee': ['scheme fee'],
    'agent_commission': ['agent commission'],
    'description': ['service benefits description', 'service benefits', 'description', 'benefits'],
    'include': ['include yes no', 'include'],
}


def _parse_policy_type_label(raw_val, default='service'):
    text = str(raw_val or '').strip().lower()
    if not text:
        return default
    if text.startswith('serv'):
        return 'service'
    if text.startswith('cash'):
        return 'cash'
    return default


def build_bespoke_scheme_products_template_workbook(plans_qs, *, target_scheme=None):
    """
    Generate the 3-tab Bespoke Scheme Products Excel template (.xlsx):
      1. "Bespoke Products": editable sheet mapping Scheme-specific bespoke product names,
         Service/Cash type, and lesser Client Cover Amount to a Master Clientele/RMA code.
      2. "Master Code Reference": read-only list of accessible Master Codes & Branch Rates
         (NEVER exposes Net Risk Rate or Executive Spread).
      3. "Instructions": step-by-step guide explaining insurer reporting behavior.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Bespoke Products'

    headers = [
        'Master Product Code*',
        'Underwriter',
        'Bespoke Product Name*',
        'Policy Type (Service/Cash)*',
        'Client Cover Amount*',
        'Cash Payout (Optional)',
        'Wholesale Rate (Scheme Cost)',
        'Retail Selling Price*',
        'Joining Fee',
        'Admin Fee',
        'Scheme Fee',
        'Agent Commission',
        'Service Benefits / Description',
        'Include (YES/NO)',
    ]
    ws.append(headers)
    _style_header_row(ws, fill_hex='0F172A')
    for col_idx in range(1, len(headers) + 1):
        ws.cell(row=1, column=col_idx).fill = PatternFill(start_color='B45309', end_color='B45309', fill_type='solid')

    yellow_fill = PatternFill(start_color='FEF3C7', end_color='FEF3C7', fill_type='solid')
    plans_list = list(plans_qs)

    existing_bespoke = []
    if target_scheme is not None:
        linked = (
            Plan.objects.filter(scheme=target_scheme, master_plan__isnull=False)
            .select_related('master_plan')
            .order_by('id')
        )
        existing_bespoke = [sp for sp in linked if sp.is_bespoke_linked]

    if existing_bespoke:
        for sp in existing_bespoke:
            ws.append([
                sp.insurer_plan_code,
                sp.insurer_underwriter,
                sp.name,
                'Service' if sp.policy_type == 'service' else 'Cash',
                float(sp.main_cover or 0),
                float(sp.cash_payout or 0) if sp.cash_payout else '',
                float(sp.effective_wholesale_rate),
                float(sp.effective_retail_rate),
                float(sp.joining_fee or 0),
                float(sp.admin_fee or 0),
                float(sp.scheme_fee or 0),
                float(sp.agent_commission or 0),
                sp.description or '',
                'YES',
            ])
            r = ws.max_row
            for col_idx in range(1, len(headers) + 1):
                ws.cell(row=r, column=col_idx).fill = yellow_fill
    else:
        cnt_sample = next(
            (p for p in plans_list if 'clientele' in (p.underwriter or '').lower() and p.template_code),
            None,
        )
        rma_sample = next(
            (p for p in plans_list if 'rma' in (p.underwriter or '').lower() and p.template_code),
            None,
        )
        sample_rows = []
        if cnt_sample:
            uw_cov = float(cnt_sample.main_uw_cover or cnt_sample.main_cover or 30000)
            client_cov = round(uw_cov / 2, 2) if uw_cov >= 10000 else uw_cov
            binder = float(cnt_sample.effective_binder_rate or 100)
            sample_rows.append([
                cnt_sample.template_code,
                cnt_sample.underwriter,
                f'{target_scheme.name if target_scheme else "Scheme"} Gold Service Plan',
                'Service',
                client_cov,
                2500,
                round(binder + 10, 2),
                round(binder + 45, 2),
                float(cnt_sample.joining_fee or 0),
                float(cnt_sample.admin_fee or 0),
                float(cnt_sample.scheme_fee or 0),
                float(cnt_sample.agent_commission or 0),
                'Full coffin, hearse, family cars & grocery benefit (example — set Include=YES to import)',
                'NO',
            ])
        else:
            sample_rows.append([
                'CNTFAM1864R30K',
                'Clientele',
                'Scheme Gold Service Plan (Example)',
                'Service',
                15000,
                2500,
                195,
                245,
                0,
                0,
                0,
                0,
                'Full funeral service + cash grocery benefit (example — set Include=YES to import)',
                'NO',
            ])
        if rma_sample:
            uw_cov = float(rma_sample.main_uw_cover or rma_sample.main_cover or 20000)
            client_cov = round(uw_cov * 0.75, 2) if uw_cov >= 10000 else uw_cov
            binder = float(rma_sample.effective_binder_rate or 90)
            sample_rows.append([
                rma_sample.template_code,
                rma_sample.underwriter,
                f'{target_scheme.name if target_scheme else "Scheme"} Dignity Service Plan',
                'Service',
                client_cov,
                0,
                round(binder + 10, 2),
                round(binder + 35, 2),
                float(rma_sample.joining_fee or 0),
                float(rma_sample.admin_fee or 0),
                float(rma_sample.scheme_fee or 0),
                float(rma_sample.agent_commission or 0),
                'RMA-underwritten bespoke service package (example — set Include=YES to import)',
                'NO',
            ])
        else:
            sample_rows.append([
                'RMASINGLE1864R20K',
                'RMA',
                'Scheme Dignity Service Plan (Example)',
                'Service',
                12000,
                0,
                95,
                130,
                0,
                0,
                0,
                0,
                'RMA-underwritten bespoke service package (example — set Include=YES to import)',
                'NO',
            ])

        for row_vals in sample_rows:
            ws.append(row_vals)
            r = ws.max_row
            for col_idx in range(1, len(headers) + 1):
                ws.cell(row=r, column=col_idx).fill = yellow_fill

    ws.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{ws.max_row}'
    _autosize_columns(ws)

    # Tab 2: Master Code Reference (strictly Branch-safe — ZERO Net Risk Rate or Executive Spread)
    ws_ref = wb.create_sheet('Master Code Reference')
    ref_headers = [
        'Master Plan ID',
        'Master Product Code',
        'Underwriter',
        'Original Insurer Plan Name',
        'Plan Type Group',
        'Underwriting Cover',
        'Age Band',
        'Plan Rules Summary',
        'Your Branch Rate (Binder)',
    ]
    ws_ref.append(ref_headers)
    _style_header_row(ws_ref, fill_hex='1E293B')
    blue_fill = PatternFill(start_color='EFF6FF', end_color='EFF6FF', fill_type='solid')

    for master in plans_list:
        ws_ref.append([
            master.pk,
            master.template_code,
            master.underwriter or '',
            master.name,
            master.plan_type_group or '',
            float(master.main_uw_cover or master.main_cover or 0),
            f'{master.main_age_from}+ (No max)' if (master.main_age_to or 0) >= 99 else f'{master.main_age_from} - {master.main_age_to}',
            _format_rules_summary(master),
            float(master.effective_binder_rate),
        ])
        r = ws_ref.max_row
        ws_ref.cell(row=r, column=9).fill = blue_fill
        ws_ref.cell(row=r, column=9).font = Font(bold=True, color='1E3A8A')

    ws_ref.auto_filter.ref = f'A1:{get_column_letter(len(ref_headers))}{ws_ref.max_row}'
    _autosize_columns(ws_ref)

    # Tab 3: Instructions
    ws_inst = wb.create_sheet('Instructions')
    ws_inst.append(['Topic', 'Guidance'])
    _style_header_row(ws_inst, fill_hex='0A2540')
    instructions = [
        ('Purpose', 'Create bespoke scheme-specific Service or Cash products (with custom product names and optional lower client payout amounts) linked to approved Clientele or RMA Master Product Codes.'),
        ('Master Product Code*', 'Copy the exact Master Product Code from Tab 2 ("Master Code Reference"). All age bands, waiting/lapse periods, member caps, Net Risk Rates, and Binder Rates are inherited automatically and locked.'),
        ('Bespoke Product Name*', 'Name shown to your Funeral Parlour / client on schedules, DIY links, certificates, and retail pricing (e.g. "Thusho Gold Service Plan").'),
        ('Multiple Products per Code', 'You can link multiple differently named bespoke products inside the same scheme to the exact same Clientele or RMA Master Product Code.'),
        ('Policy Type (Service/Cash)*', 'Enter "Service" if the client receives a funeral service package, or "Cash" for cash benefit.'),
        ('Client Cover Amount*', 'Benefit amount shown to clients (can be equal to or LESS than the Master Underwriting Cover on Tab 2; cannot exceed Underwriting Cover).'),
        ('Insurer Exports (LGGS & Bordereau)', 'When exporting LGGS Master Policy Schedule or Insurer Bordereau to Clientele/RMA, Legacy Core automatically outputs the Original Insurer Plan Name, Master Product Code, and full Underwriting Cover.'),
        ('Wholesale & Retail Pricing', 'Wholesale Rate must be >= Your Branch Rate (Binder) on Tab 2, and Retail Selling Price must be >= Wholesale Rate.'),
        ('Include (YES/NO)', 'Only rows with Include = "YES" are imported. Sample rows start with "NO" so they are safely skipped until you edit them.'),
    ]
    for topic, detail in instructions:
        ws_inst.append([topic, detail])
    ws_inst.column_dimensions['A'].width = 30
    ws_inst.column_dimensions['B'].width = 105
    for row_cells in ws_inst.iter_rows(min_row=2, max_col=2):
        row_cells[0].font = Font(bold=True)
        row_cells[1].alignment = Alignment(wrap_text=True, vertical='top')

    return wb


@transaction.atomic
def import_bespoke_scheme_products_workbook(
    file_obj,
    *,
    target_scheme,
    update_existing=True,
    user=None,
    request=None,
):
    """
    Branch Owner / Admin: Upload a Bespoke Scheme Products workbook (.xlsx)
    to create/update scheme-specific products linked to central Clientele / RMA
    master plans, preserving master rules, Net Risk Rate, Binder Rate, and full
    Underwriting Cover while displaying bespoke names, Service/Cash type, and
    client cover amounts to clients.
    """
    if user is not None and not (user.is_superuser or user_has_role(user, 'Administrator')):
        if not user_has_role(user, 'Branch Owner') or not getattr(user, 'branch_id', None) or target_scheme.branch_id != user.branch_id:
            raise PermissionDenied('You can only upload Bespoke Products for schemes in your own branch.')

    wb = openpyxl.load_workbook(file_obj, data_only=True)
    ws = wb['Bespoke Products'] if 'Bespoke Products' in wb.sheetnames else wb.active
    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter, None)
    if not header:
        raise ValidationError('Uploaded Bespoke Products workbook is empty.')

    col = _map_headers(header, _BESPOKE_SHEET_ALIASES)
    if 'plan_code' not in col or 'bespoke_name' not in col:
        raise ValidationError(
            'Bespoke Products sheet must contain "Master Product Code*" and "Bespoke Product Name*".'
        )

    created_count = 0
    updated_count = 0
    skipped_count = 0
    errors = []

    for row_idx, row in enumerate(rows_iter, start=2):
        def _val(key):
            idx = col.get(key)
            return row[idx] if idx is not None and idx < len(row) else None

        include_flag = _parse_bool(_val('include'), default=True)
        if not include_flag:
            skipped_count += 1
            continue

        code = normalize_plan_code(_val('plan_code'))
        uw = str(_val('underwriter') or '').strip()
        bespoke_name = str(_val('bespoke_name') or '').strip()[:100]

        if not code and not bespoke_name:
            continue
        if not code or not bespoke_name:
            errors.append(f'Row {row_idx}: Both Master Product Code and Bespoke Product Name are required.')
            continue

        try:
            source = resolve_plan_by_code(
                plan_code=code,
                branch=target_scheme.branch,
                underwriter=uw,
                prefer_master=True,
                user=user,
            )
            if not source:
                errors.append(f'Row {row_idx}: Master plan not found for code "{code}".')
                continue

            if user is not None and not can_user_access_catalog_plan(user, source):
                errors.append(f'Row {row_idx}: Access denied to master plan #{source.pk}.')
                continue

            source_uw_cover = Decimal(source.main_uw_cover or source.main_cover or 0)
            raw_client_cover = _parse_opt_dec(_val('client_cover'))
            client_cover = raw_client_cover if raw_client_cover is not None else source_uw_cover
            if client_cover <= Decimal('0.00'):
                errors.append(f'Row {row_idx} ({bespoke_name}): Client Cover Amount must be greater than R0.00.')
                continue
            if source_uw_cover > Decimal('0.00') and client_cover > source_uw_cover:
                errors.append(
                    f'Row {row_idx} ({bespoke_name}): Client Cover Amount (R{client_cover:.2f}) '
                    f'cannot exceed Master Underwriting Cover (R{source_uw_cover:.2f}).'
                )
                continue

            locked_binder = source.effective_binder_rate
            raw_ws = _parse_opt_dec(_val('wholesale_rate'))
            raw_ret = _parse_opt_dec(_val('retail_premium'))
            wholesale = raw_ws if raw_ws is not None else locked_binder
            retail = raw_ret if raw_ret is not None else wholesale

            if wholesale < locked_binder:
                errors.append(
                    f'Row {row_idx} ({bespoke_name}): Wholesale rate (R{wholesale:.2f}) '
                    f'cannot be lower than your Branch Rate (R{locked_binder:.2f}).'
                )
                continue
            if retail < wholesale:
                errors.append(
                    f'Row {row_idx} ({bespoke_name}): Retail selling price (R{retail:.2f}) '
                    f'cannot be lower than Wholesale cost (R{wholesale:.2f}).'
                )
                continue

            policy_type = _parse_policy_type_label(_val('policy_type'), default='service')
            cash_payout = _parse_opt_dec(_val('cash_payout'))
            joining_fee = _parse_opt_dec(_val('joining_fee'))
            admin_fee = _parse_opt_dec(_val('admin_fee'))
            scheme_fee = _parse_opt_dec(_val('scheme_fee'))
            agent_comm = _parse_opt_dec(_val('agent_commission'))
            description = str(_val('description') or '').strip() or source.description

            existing = Plan.objects.filter(scheme=target_scheme, name__iexact=bespoke_name).first()

            fields_data = {
                'name': bespoke_name,
                'plan_type_group': source.plan_type_group,
                'template_code': source.template_code,
                'is_master_template': False,
                'is_wholesale': False,
                'catalog_scope': 'branch',
                'master_branch': target_scheme.branch,
                'master_plan': source,
                'description': description,
                'policy_type': policy_type,
                'scheme': target_scheme,
                'underwriter': source.underwriter,
                # Bespoke client-facing cover vs locked Master underwriting cover
                'main_cover': client_cover,
                'main_uw_cover': source_uw_cover,
                # Strictly locked to Master Plan upstream rates
                'main_uw_premium': source.main_uw_premium,
                'binder_rate': locked_binder,
                # Branch-set Wholesale & Retail
                'wholesale_rate': wholesale,
                'main_premium': retail,
                'premium': retail,
                # Eligibility & underwriting rules inherited strictly from Master
                'main_age_from': source.main_age_from,
                'main_age_to': source.main_age_to,
                'min_age': source.min_age,
                'max_age': source.max_age,
                'dependent_min_age': source.dependent_min_age,
                'dependent_max_age': source.dependent_max_age,
                'waiting_period': source.waiting_period,
                'lapse_period': source.lapse_period,
                'max_members': source.max_members,
                'spouses_allowed': source.spouses_allowed,
                'children_allowed': source.children_allowed,
                'extended_allowed': source.extended_allowed,
                'spouse_counts_as_extended': source.spouse_counts_as_extended,
                'total_extended_and_spouse_allowed': source.total_extended_and_spouse_allowed,
                'joining_fee': joining_fee if joining_fee is not None else source.joining_fee,
                'admin_fee': admin_fee if admin_fee is not None else source.admin_fee,
                'scheme_fee': scheme_fee if scheme_fee is not None else source.scheme_fee,
                'agent_commission': agent_comm if agent_comm is not None else source.agent_commission,
                'cash_payout': cash_payout if cash_payout is not None else source.cash_payout,
                'office_fee': source.office_fee,
                'manager_fee': source.manager_fee,
                'loyalty_programme': source.loyalty_programme,
                'other_fees': source.other_fees,
                'service_fee': source.service_fee,
                'penalty_fee': source.penalty_fee,
                'terms_text': source.terms_text,
                'is_active': True,
                'is_diy_visible': source.is_diy_visible,
            }

            target_plan = None
            if existing:
                if update_existing:
                    for k, v in fields_data.items():
                        setattr(existing, k, v)
                    existing.save()
                    target_plan = existing
                    updated_count += 1
                else:
                    skipped_count += 1
            else:
                target_plan = Plan.objects.create(**fields_data)
                created_count += 1

            if target_plan is not None:
                if not PlanMemberTier.objects.filter(plan=target_plan).exists():
                    for tier in PlanMemberTier.objects.filter(plan=source):
                        capped_cover = min(Decimal(tier.cover or 0), client_cover)
                        PlanMemberTier.objects.create(
                            plan=target_plan,
                            user_type=tier.user_type,
                            age_from=tier.age_from,
                            age_to=tier.age_to,
                            cover=capped_cover,
                            premium=tier.premium,
                            underwriter_cover=tier.underwriter_cover,
                            underwriter_premium=tier.underwriter_premium,
                            binder_rate=tier.binder_rate,
                            wholesale_rate=tier.wholesale_rate,
                            extended_commission=tier.extended_commission,
                        )
                if not PlanTier.objects.filter(plan=target_plan).exists():
                    for pt in PlanTier.objects.filter(plan=source):
                        capped_pt_cover = min(Decimal(pt.cover_amount or 0), client_cover)
                        PlanTier.objects.create(
                            plan=target_plan,
                            user_type=pt.user_type,
                            age_from=pt.age_from,
                            age_to=pt.age_to,
                            cover_amount=capped_pt_cover,
                            premium_amount=pt.premium_amount,
                            uw_cover=pt.uw_cover,
                            uw_premium=pt.uw_premium,
                            tier_admin_fee=pt.tier_admin_fee,
                            description=pt.description,
                        )

        except PermissionDenied as exc:
            errors.append(f'Row {row_idx}: {exc}')
        except Exception as exc:
            errors.append(f'Row {row_idx} ({code}): {exc}')

    wb.close()

    try:
        from audit.models import AuditLog
        AuditLog.log_update(
            target_scheme,
            user=user,
            request=request,
            changes={
                'action': 'bespoke_scheme_products_import',
                'created': created_count,
                'updated': updated_count,
                'skipped': skipped_count,
                'errors_count': len(errors),
            },
        )
    except Exception:
        pass

    return {
        'created': created_count,
        'updated': updated_count,
        'skipped': skipped_count,
        'errors': errors,
    }


def workbook_to_bytes(wb):
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()
