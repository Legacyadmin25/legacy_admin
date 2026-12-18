"""
One-shot TFSG Master Policy Workbook importer and pre-import audit builder.

Parses multi-tab TFSG Master Policy workbooks (e.g. ``TFSG Master Policy List CNT.xlsx``),
maps each scheme tab onto its exact existing ``Scheme`` under the ``TFSG`` branch,
cleans SA IDs / passports / DOBs / shifted status cells, resolves cross-scheme and
within-scheme policy collisions, deduplicates same-policy member duplicates, and
executes atomic per-scheme upserts (or dry-run simulation) against the database.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import os
import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from branches.models import Branch
from import_data.models import ImportLog
from import_data.views.ai_branch_import import (
    _clean_cell,
    _clean_phone,
    _clean_policy_no,
    _clean_sa_id,
    _normalize_policy_status,
)
from members.models import Dependent, Member, Policy, format_person_name
from members.services_policy_pricing import (
    attach_prefetched_plan_tiers,
    calculate_age,
    plan_includes_extended_members,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from members.utils_public_enrollment import extract_dob_from_id, extract_gender_from_id
from schemes.models import Plan, Scheme, SchemeSubBranch
from schemes.services_plan_catalog import pull_plan_from_code
from utils.easypay import generate_easypay_number_for_policy

# Exact mapping of the 39 existing TFSG scheme tabs to live DB Scheme names.
TFSG_SHEET_TO_SCHEME: dict[str, str] = {
    'Amabinda_TFSG': 'Amabinda',
    'Apex_TFSG': 'Apex Memorial Solutions',
    'BMN_TFSG': 'BMN Funerals',
    'Bolokang_TFSG': 'Bolokang Bahlakoana Funeral Home',
    'Buhlebenkosi_TFSG': 'Buhlebenkosi',
    'C&M_TFSG': 'C & M Funerals Douglas',
    'CJ Rhoda_TFSG': 'CJ Rhoda Funeral Services',
    'Debt Review_TFSG': 'Debt Removal',
    'Dignified_TFSG': 'Dignify Funeral Solutions',
    'Ecclesia_TFSG': 'Ecclesa Funeral Services',
    'GFS_TFSG': 'GFS Funeral Solutions',
    'GuardianWealth_TFSG': 'Guardian Wealth Hub',
    'Infinite Growth_TFSG': 'Infinite Growth',
    'Isidimah_TFSG': 'Isidimah',
    'Kametse_TFSG': 'Kametse Funerals',
    'Kannanelo_TFSG': 'Kananelo Funeral Home',
    'Kimane_TFSG': 'Kimane Holdings',
    'Kobo_TFSG': 'Kobo ya Makoti Burial Society',
    'Kuzolunga_TFSG': 'Kuzolunga Funeral Policies',
    'Kwamohale_TFSG': 'Kwamohale Funeral Undertakers',
    'Lerato_TFSG': 'Lerato Funeral Services',
    'Lesiding_TFSG': 'Lesiding Granite & tombstone',
    'Maake_TFSG': 'Maake',
    'Manase_TFSG': 'Manase',
    'Marwane_TFSG': 'Marwane',
    'Maxxi_TFSG': 'Maxxi Funerals',
    'MMLIFE_TFSG': 'MM Life',
    'MontBlanc_TFSG': 'Mont Blanc Funeral Services',
    'Patrick Funeral_TFSG': 'Patrick Royal Funeral',
    'Rabboni_TFSG': 'Rabboni Funeral Services',
    'Raise_TFSG': 'Raise Up Cover',
    'Robinson_TFSG': 'Robinson',
    'Sammy_TFSG': 'Sammys Funerals',
    'SaraLee_TFSG': 'Saraliee Funeral Services',
    'Sodinga_TFSG': 'Sodinga Funeral',
    'Songiwe_TFSG': 'Songiwe Group',
    'StuurmanFuneral_TFSG': 'Stuurman Funeral Services',
    'Tumi_TFSG': 'Tumi Funeral Home',
    'UMndeni_TFSG': 'Umndeni Funeral Parlour',
}

TFSG_SKIPPED_SHEETS: dict[str, str] = {
    'Dandelion_TFGS': 'Not yet created under TFSG (skipped per user)',
    'TFIBrokers_TFSG': 'Not yet created under TFSG (skipped per user)',
    'Mont Blanc_TFSG': 'Empty duplicate tab',
    'TFI Umbrella_TFSG': 'Empty tab',
}

_DATE_FORMATS = (
    '%Y-%m-%d',
    '%d/%m/%Y',
    '%Y/%m/%d',
    '%d-%m-%Y',
    '%d.%m.%Y',
    '%Y%m%d',
    '%d %b %Y',
    '%d %B %Y',
)


@dataclass
class CleanedMemberRow:
    sheet_name: str
    row_num: int
    scheme_name: str
    member_branch: str
    relationship: str  # 'Main Member', 'Spouse', 'Child', 'Extended Family'
    first_name: str
    last_name: str
    id_number: str
    passport_number: str
    date_of_birth: date
    gender: str
    phone_number: str
    address_1: str
    address_2: str
    city: str
    postal_code: str


@dataclass
class CleanedPolicyBlock:
    sheet_name: str
    scheme_name: str
    start_row: int
    raw_policy_number: str
    policy_number: str
    member_branch: str
    inception_date: date | None
    start_date: date | None
    cover_date: date | None
    status: str
    raw_status: str
    servicing_notes: str
    plan_name: str
    plan_code: str
    uw_cover: Decimal | None
    uw_premium: Decimal | None
    main_member: CleanedMemberRow
    dependents: list[CleanedMemberRow] = field(default_factory=list)


@dataclass
class ParsedTFSGWorkbook:
    file_path: str
    plan_code_map: dict[str, tuple[str, str]]
    schemes: list[str]
    policies_by_scheme: dict[str, list[CleanedPolicyBlock]]
    raw_row_counts_by_sheet: dict[str, int]
    policy_collisions: list[dict]
    duplicate_id_events: list[dict]
    irregular_ids: list[dict]
    status_fixes: list[dict]
    blank_plans: list[dict]
    om_plans: list[dict]
    skipped_tabs: list[dict]


def _parse_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = _clean_cell(value)
    if not raw:
        return None
    head = re.split(r'[T ]\d{2}:\d{2}:\d{2}', raw, maxsplit=1)[0].strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(head, fmt).date()
        except ValueError:
            continue
    return None


def _parse_6digit_yymmdd(digits: str) -> date | None:
    if not (digits and len(digits) == 6 and digits.isdigit()):
        return None
    yy = int(digits[0:2])
    mm = int(digits[2:4])
    dd = int(digits[4:6])
    yyyy = 1900 + yy if yy > 26 else 2000 + yy
    try:
        return date(yyyy, mm, dd)
    except ValueError:
        return None


def _parse_decimal(value) -> Decimal | None:
    raw = _clean_cell(value)
    if not raw:
        return None
    cleaned = re.sub(r'[R$,\s]', '', raw)
    try:
        return Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None


def _parse_int_age(value) -> int | None:
    raw = _clean_cell(value)
    if not raw:
        return None
    try:
        val = int(float(raw))
        return val if 0 <= val <= 115 else None
    except (ValueError, TypeError):
        return None


def _norm_gender(raw_gender, id_number: str = '') -> str:
    low = _clean_cell(raw_gender).lower()
    if low in ('m', 'male'):
        return 'Male'
    if low in ('f', 'female'):
        return 'Female'
    if id_number and len(id_number) == 13 and id_number.isdigit():
        derived = extract_gender_from_id(id_number)
        if derived in ('Male', 'Female'):
            return derived
    return 'Female'


def _norm_relationship(raw_rel: str) -> str:
    low = _clean_cell(raw_rel).lower()
    if 'main' in low:
        return 'Main Member'
    if 'spouse' in low:
        return 'Spouse'
    if 'child' in low:
        return 'Child'
    return 'Extended Family'


def _norm_name_key(first_name: str, last_name: str) -> tuple[str, str]:
    f = re.sub(r'[^A-Z]', '', (first_name or '').upper())
    l = re.sub(r'[^A-Z]', '', (last_name or '').upper())
    return f, l


def _scheme_short_prefix(scheme_name: str) -> str:
    letters = re.sub(r'[^A-Z0-9]', '', (scheme_name or '').upper())
    return letters[:3] or 'SCH'


def _load_plan_code_map(wb) -> dict[str, tuple[str, str]]:
    """Read Clientele wholesale & underwriting rate sheets to map Plan Name -> Plan Code."""
    plan_map: dict[str, tuple[str, str]] = {}
    for rate_sheet in ('Clientele rates Wholesale', 'Clientele Nett Underwriting'):
        if rate_sheet not in wb.sheetnames:
            continue
        ws = wb[rate_sheet]
        header = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
        if not header:
            continue
        name_idx = next(
            (i for i, h in enumerate(header) if h and 'policy type name' in str(h).lower()),
            None,
        )
        code_idx = next(
            (i for i, h in enumerate(header) if h and 'policy type code' in str(h).lower()),
            None,
        )
        if name_idx is None or code_idx is None:
            continue
        for row in ws.iter_rows(min_row=2, values_only=True):
            pname = _clean_cell(row[name_idx] if name_idx < len(row) else '')
            pcode = _clean_cell(row[code_idx] if code_idx < len(row) else '')
            if pname and pcode:
                plan_map.setdefault(pname.upper(), (pname, pcode))
    return plan_map


def _build_col_index(header_row) -> dict[str, int]:
    """Map lowercased column header names to 0-based indices with fallback defaults."""
    defaults = {
        'scheme name': 0,
        'member branch': 1,
        'policy number': 2,
        'inception date': 3,
        'start date': 4,
        'cover date': 5,
        'relationship type': 6,
        'surname': 7,
        'full names': 8,
        'date of birth': 9,
        'id number': 10,
        'passport': 11,
        'age': 12,
        'gender': 13,
        'address 1': 14,
        'address 2': 15,
        'address 3': 16,
        'area code': 18,
        'policy status': 19,
        'cellphone': 20,
        'plan name': 21,
        'underwriter cover': 22,
        'underwriter premium': 23,
        'notes': 24,
    }
    if not header_row:
        return defaults
    col_map = dict(defaults)
    for idx, h in enumerate(header_row):
        key = _clean_cell(h).lower()
        if key:
            col_map[key] = idx
    return col_map


def _cell(row, col_map: dict[str, int], key: str):
    idx = col_map.get(key)
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _clean_id_and_passport(
    raw_id_val,
    raw_passport_val,
    raw_dob_val,
    raw_age_val,
    is_main_or_spouse: bool,
    sheet_name: str,
    row_num: int,
    pol_no: str,
    full_name: str,
    irregular_ids: list[dict],
) -> tuple[str, str, date]:
    raw_id_str = _clean_cell(raw_id_val)
    passport = _clean_cell(raw_passport_val)[:20]
    dob = _parse_date(raw_dob_val)
    clean_id = ''

    if raw_id_str:
        # Remove whitespace/separators first, preserve letters for passport detection
        compact = re.sub(r"[\s\-_'`‘’\"\u00a0\u200b\ufeff]+", '', raw_id_str)
        if any(c.isalpha() for c in compact):
            if not passport:
                passport = compact[:20]
            irregular_ids.append({
                'sheet': sheet_name,
                'row': row_num,
                'policy': pol_no,
                'name': full_name,
                'raw_id': raw_id_str,
                'category': 'PASSPORT_MOVED',
                'resolution': f'Moved "{compact[:20]}" to passport_number; cleared id_number',
            })
        else:
            candidate = _clean_sa_id(raw_id_str)
            if candidate.isdigit() and len(candidate) == 13:
                clean_id = candidate
                if raw_id_str != clean_id and len(re.sub(r'\D', '', raw_id_str)) < 13:
                    irregular_ids.append({
                        'sheet': sheet_name,
                        'row': row_num,
                        'policy': pol_no,
                        'name': full_name,
                        'raw_id': raw_id_str,
                        'category': 'RECOVERED_LEADING_ZERO',
                        'resolution': f'Recovered 13-digit SA ID: {clean_id}',
                    })
            elif candidate.isdigit() and len(candidate) == 6:
                parsed6 = _parse_6digit_yymmdd(candidate)
                if dob is None and parsed6 is not None:
                    dob = parsed6
                irregular_ids.append({
                    'sheet': sheet_name,
                    'row': row_num,
                    'policy': pol_no,
                    'name': full_name,
                    'raw_id': raw_id_str,
                    'category': 'DOB_6_DIGITS_IN_ID',
                    'resolution': f'Cleared 6-digit ID; DOB={dob.isoformat() if dob else "fallback"}',
                })
            elif candidate.isdigit() and 10 <= len(candidate) <= 12:
                # Try simple leading-zero pad if DOB extracted cleanly even when Luhn fails
                padded = candidate.zfill(13)
                derived_dob = extract_dob_from_id(padded)
                if derived_dob is not None:
                    clean_id = padded
                    if dob is None:
                        dob = derived_dob
                    irregular_ids.append({
                        'sheet': sheet_name,
                        'row': row_num,
                        'policy': pol_no,
                        'name': full_name,
                        'raw_id': raw_id_str,
                        'category': 'PADDED_13_NON_LUHN',
                        'resolution': f'Zero-padded to {clean_id} (non-Luhn checksum)',
                    })
                else:
                    irregular_ids.append({
                        'sheet': sheet_name,
                        'row': row_num,
                        'policy': pol_no,
                        'name': full_name,
                        'raw_id': raw_id_str,
                        'category': f'INVALID_LENGTH_{len(candidate)}',
                        'resolution': 'Cleared invalid-length ID; kept DOB',
                    })
            else:
                irregular_ids.append({
                    'sheet': sheet_name,
                    'row': row_num,
                    'policy': pol_no,
                    'name': full_name,
                    'raw_id': raw_id_str,
                    'category': f'INVALID_ID_LEN_{len(candidate)}',
                    'resolution': 'Cleared invalid ID; kept DOB',
                })

    if dob is None and clean_id:
        dob = extract_dob_from_id(clean_id)
    if dob is None:
        age_int = _parse_int_age(raw_age_val)
        if age_int is not None:
            dob = date(max(1910, 2026 - age_int), 1, 1)
    if dob is None:
        dob = date(1980, 1, 1) if is_main_or_spouse else date(2000, 1, 1)

    return clean_id, passport, dob


def _clean_status(
    raw_status_val,
    raw_phone_val,
    sheet_name: str,
    row_num: int,
    pol_no: str,
    status_fixes: list[dict],
) -> tuple[str, str, str, str]:
    """Return (normalized_status, servicing_note, cleaned_phone, raw_status)."""
    raw_status = _clean_cell(raw_status_val)
    phone = _clean_phone(raw_phone_val)
    low = raw_status.lower()

    # Shifted phone number inside Policy Status column (e.g. Maxxi_TFSG)
    digits_only = re.sub(r'\D', '', raw_status)
    if digits_only and len(digits_only) >= 9 and digits_only.startswith('0'):
        if not phone:
            phone = _clean_phone(digits_only[:20])
        status_fixes.append({
            'sheet': sheet_name,
            'row': row_num,
            'policy': pol_no,
            'raw_status': raw_status,
            'normalized_status': 'active',
            'note': f'Shifted cellphone "{raw_status}" in Status column treated as active',
        })
        return 'active', '', phone, raw_status

    if not low or low == 'active':
        return 'active', '', phone, raw_status
    if low in ('draft', 'pending'):
        return 'waiting', f'Original import status: {raw_status}', phone, raw_status
    if low == 'inactive':
        return 'cancelled', 'Original import status: inactive', phone, raw_status
    if low == 'deceased':
        return 'claimed', 'Original import status: Deceased', phone, raw_status
    return _normalize_policy_status(raw_status), f'Original import status: {raw_status}', phone, raw_status


def parse_tfsg_workbook(
    xlsx_path: str,
    allowed_schemes: set[str] | None = None,
) -> ParsedTFSGWorkbook:
    """Parse and clean a TFSG Master Policy workbook for the 39 existing TFSG schemes."""
    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    plan_code_map = _load_plan_code_map(wb)

    policies_by_scheme: dict[str, list[CleanedPolicyBlock]] = defaultdict(list)
    raw_row_counts_by_sheet: dict[str, int] = {}
    policy_collisions: list[dict] = []
    duplicate_id_events: list[dict] = []
    irregular_ids: list[dict] = []
    status_fixes: list[dict] = []
    blank_plans: list[dict] = []
    om_plans: list[dict] = []
    skipped_tabs: list[dict] = []

    allowed_lower = {s.strip().lower() for s in allowed_schemes} if allowed_schemes else None

    all_blocks: list[CleanedPolicyBlock] = []

    for sheet_name in wb.sheetnames:
        if sheet_name in TFSG_SKIPPED_SHEETS:
            ws = wb[sheet_name]
            cnt = sum(
                1
                for r in ws.iter_rows(min_row=2, values_only=True)
                if any(v is not None and str(v).strip() != '' for v in r)
            )
            skipped_tabs.append({
                'sheet_name': sheet_name,
                'row_count': cnt,
                'reason': TFSG_SKIPPED_SHEETS[sheet_name],
            })
            continue

        target_scheme = TFSG_SHEET_TO_SCHEME.get(sheet_name)
        if not target_scheme:
            continue
        if allowed_lower is not None and (
            target_scheme.lower() not in allowed_lower
            and sheet_name.lower() not in allowed_lower
        ):
            continue

        ws = wb[sheet_name]
        header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
        col_map = _build_col_index(header_row)

        sheet_row_count = 0
        current_block: CleanedPolicyBlock | None = None
        current_raw_pol = ''

        for rnum, row in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
            if not any(v is not None and str(v).strip() != '' for v in row):
                continue
            sheet_row_count += 1

            raw_rel = _clean_cell(_cell(row, col_map, 'relationship type'))
            rel = _norm_relationship(raw_rel)
            pol_val = _clean_policy_no(_cell(row, col_map, 'policy number'))
            surname = format_person_name(_clean_cell(_cell(row, col_map, 'surname')))
            first_names = format_person_name(_clean_cell(_cell(row, col_map, 'full names')))
            if not first_names and not surname:
                first_names = 'Unknown'
            member_branch = _clean_cell(_cell(row, col_map, 'member branch'))[:120]

            if rel == 'Main Member':
                if not pol_val:
                    # Assign deterministic placeholder when a Main Member has a blank policy cell
                    pol_val = f'{_scheme_short_prefix(target_scheme)}-ROW{rnum}'[:20]
                    policy_collisions.append({
                        'type': 'BLANK_MAIN_POLICY_NO',
                        'scheme': target_scheme,
                        'sheet': sheet_name,
                        'row': rnum,
                        'old_policy': '(BLANK)',
                        'new_policy': pol_val,
                        'main_member': f'{first_names} {surname}'.strip(),
                        'reason': f'Blank policy number on Main Member row {rnum}; assigned {pol_val}.',
                    })
                current_raw_pol = pol_val
                clean_id, passport, dob = _clean_id_and_passport(
                    _cell(row, col_map, 'id number'),
                    _cell(row, col_map, 'passport'),
                    _cell(row, col_map, 'date of birth'),
                    _cell(row, col_map, 'age'),
                    True,
                    sheet_name,
                    rnum,
                    pol_val,
                    f'{first_names} {surname}'.strip(),
                    irregular_ids,
                )
                gender = _norm_gender(_cell(row, col_map, 'gender'), clean_id)
                norm_status, status_note, phone, raw_status = _clean_status(
                    _cell(row, col_map, 'policy status'),
                    _cell(row, col_map, 'cellphone'),
                    sheet_name,
                    rnum,
                    pol_val,
                    status_fixes,
                )
                plan_name = _clean_cell(_cell(row, col_map, 'plan name'))
                plan_code = ''
                if plan_name and plan_name.upper() in plan_code_map:
                    plan_name, plan_code = plan_code_map[plan_name.upper()]

                uw_cover = _parse_decimal(_cell(row, col_map, 'underwriter cover'))
                uw_premium = _parse_decimal(_cell(row, col_map, 'underwriter premium'))
                notes_col = _clean_cell(_cell(row, col_map, 'notes'))
                combined_notes = ' | '.join(x for x in (status_note, notes_col) if x)[:500]

                if not plan_name:
                    blank_plans.append({
                        'scheme': target_scheme,
                        'sheet': sheet_name,
                        'row': rnum,
                        'policy': pol_val,
                        'main_member': f'{first_names} {surname}'.strip(),
                        'id_number': clean_id,
                    })
                elif plan_name.upper().startswith('OM '):
                    om_plans.append({
                        'scheme': target_scheme,
                        'sheet': sheet_name,
                        'row': rnum,
                        'policy': pol_val,
                        'main_member': f'{first_names} {surname}'.strip(),
                        'plan_name': plan_name,
                        'uw_cover': str(uw_cover or ''),
                        'uw_premium': str(uw_premium or ''),
                    })

                main_rec = CleanedMemberRow(
                    sheet_name=sheet_name,
                    row_num=rnum,
                    scheme_name=target_scheme,
                    member_branch=member_branch,
                    relationship='Main Member',
                    first_name=first_names or 'Unknown',
                    last_name=surname or 'Member',
                    id_number=clean_id,
                    passport_number=passport,
                    date_of_birth=dob,
                    gender=gender,
                    phone_number=phone or '0000000000',
                    address_1=_clean_cell(_cell(row, col_map, 'address 1'))[:255],
                    address_2=_clean_cell(_cell(row, col_map, 'address 2'))[:255],
                    city=_clean_cell(_cell(row, col_map, 'address 3'))[:100],
                    postal_code=_clean_cell(_cell(row, col_map, 'area code'))[:10],
                )
                inc_dt = _parse_date(_cell(row, col_map, 'inception date'))
                st_dt = _parse_date(_cell(row, col_map, 'start date')) or inc_dt
                cov_dt = _parse_date(_cell(row, col_map, 'cover date'))

                current_block = CleanedPolicyBlock(
                    sheet_name=sheet_name,
                    scheme_name=target_scheme,
                    start_row=rnum,
                    raw_policy_number=pol_val,
                    policy_number=pol_val,
                    member_branch=member_branch,
                    inception_date=inc_dt,
                    start_date=st_dt,
                    cover_date=cov_dt,
                    status=norm_status,
                    raw_status=raw_status,
                    servicing_notes=combined_notes,
                    plan_name=plan_name,
                    plan_code=plan_code,
                    uw_cover=uw_cover,
                    uw_premium=uw_premium,
                    main_member=main_rec,
                )
                all_blocks.append(current_block)
            else:
                if current_block is None:
                    continue
                pol_ref = pol_val or current_raw_pol
                clean_id, passport, dob = _clean_id_and_passport(
                    _cell(row, col_map, 'id number'),
                    _cell(row, col_map, 'passport'),
                    _cell(row, col_map, 'date of birth'),
                    _cell(row, col_map, 'age'),
                    rel == 'Spouse',
                    sheet_name,
                    rnum,
                    pol_ref,
                    f'{first_names} {surname}'.strip(),
                    irregular_ids,
                )
                gender = _norm_gender(_cell(row, col_map, 'gender'), clean_id)
                dep_rec = CleanedMemberRow(
                    sheet_name=sheet_name,
                    row_num=rnum,
                    scheme_name=target_scheme,
                    member_branch=member_branch or current_block.member_branch,
                    relationship=rel,
                    first_name=first_names or 'Unknown',
                    last_name=surname or current_block.main_member.last_name,
                    id_number=clean_id,
                    passport_number=passport,
                    date_of_birth=dob,
                    gender=gender,
                    phone_number='',
                    address_1='',
                    address_2='',
                    city='',
                    postal_code='',
                )
                current_block.dependents.append(dep_rec)

        raw_row_counts_by_sheet[sheet_name] = sheet_row_count

    wb.close()

    # Resolve cross-scheme & within-scheme policy number collisions deterministically.
    by_raw_pol: dict[str, list[CleanedPolicyBlock]] = defaultdict(list)
    for blk in all_blocks:
        by_raw_pol[blk.raw_policy_number.upper()].append(blk)

    for _, blocks in by_raw_pol.items():
        if len(blocks) <= 1:
            continue
        distinct_schemes = {b.scheme_name for b in blocks}
        if len(distinct_schemes) > 1:
            # Cross-scheme collision (e.g. BMN Funerals vs Lerato Funeral Services LFS0025..LFS0033):
            # Prefer Lerato Funeral Services to keep original LFS* policy numbers, prefix others.
            lerato_first = sorted(
                blocks,
                key=lambda b: (0 if b.scheme_name == 'Lerato Funeral Services' else 1, b.start_row),
            )
            used_here = {lerato_first[0].policy_number.upper()}
            for blk in lerato_first[1:]:
                prefix = _scheme_short_prefix(blk.scheme_name)
                cand = f'{prefix}-{blk.raw_policy_number}'[:20]
                suffix = 2
                while cand.upper() in used_here:
                    cand = f'{prefix}-{blk.raw_policy_number}-{suffix}'[:20]
                    suffix += 1
                used_here.add(cand.upper())
                policy_collisions.append({
                    'type': 'CROSS_SCHEME_COLLISION',
                    'scheme': blk.scheme_name,
                    'sheet': blk.sheet_name,
                    'row': blk.start_row,
                    'old_policy': blk.raw_policy_number,
                    'new_policy': cand,
                    'main_member': f'{blk.main_member.first_name} {blk.main_member.last_name}'.strip(),
                    'reason': f'Policy {blk.raw_policy_number} also exists on {lerato_first[0].scheme_name}; prefixed to {cand}.',
                })
                blk.policy_number = cand
        else:
            # Within-scheme collision (e.g. Songiwe SG0000152): keep 1st, suffix 2nd with -2
            used_here = {blocks[0].policy_number.upper()}
            suffix = 2
            for blk in blocks[1:]:
                cand = f'{blk.raw_policy_number}-{suffix}'[:20]
                while cand.upper() in used_here:
                    suffix += 1
                    cand = f'{blk.raw_policy_number}-{suffix}'[:20]
                used_here.add(cand.upper())
                suffix += 1
                policy_collisions.append({
                    'type': 'WITHIN_SCHEME_COLLISION',
                    'scheme': blk.scheme_name,
                    'sheet': blk.sheet_name,
                    'row': blk.start_row,
                    'old_policy': blk.raw_policy_number,
                    'new_policy': cand,
                    'main_member': f'{blk.main_member.first_name} {blk.main_member.last_name}'.strip(),
                    'reason': f'Duplicate policy number within {blk.scheme_name}; renamed 2nd policy to {cand}.',
                })
                blk.policy_number = cand

    # Deduplicate / blank shared IDs inside each policy block so nobody is silently lost.
    for blk in all_blocks:
        seen_by_id: dict[str, tuple[str, str]] = {}
        if blk.main_member.id_number:
            seen_by_id[blk.main_member.id_number] = _norm_name_key(
                blk.main_member.first_name, blk.main_member.last_name
            )
        kept_deps: list[CleanedMemberRow] = []
        for dep in blk.dependents:
            if not dep.id_number:
                kept_deps.append(dep)
                continue
            dep_name_key = _norm_name_key(dep.first_name, dep.last_name)
            if dep.id_number in seen_by_id:
                existing_name_key = seen_by_id[dep.id_number]
                if dep_name_key == existing_name_key:
                    duplicate_id_events.append({
                        'action': 'SELF_DUPLICATE_DROPPED',
                        'scheme': blk.scheme_name,
                        'sheet': blk.sheet_name,
                        'row': dep.row_num,
                        'policy': blk.policy_number,
                        'name': f'{dep.first_name} {dep.last_name}'.strip(),
                        'id_number': dep.id_number,
                        'details': 'Exact duplicate person & ID within the same policy; duplicate row skipped.',
                    })
                    continue
                old_id = dep.id_number
                dep.id_number = ''
                duplicate_id_events.append({
                    'action': 'SHARED_ID_BLANKED_FOR_SAFETY',
                    'scheme': blk.scheme_name,
                    'sheet': blk.sheet_name,
                    'row': dep.row_num,
                    'policy': blk.policy_number,
                    'name': f'{dep.first_name} {dep.last_name}'.strip(),
                    'id_number': old_id,
                    'details': f'Different person shares ID {old_id} on policy {blk.policy_number}; kept member with blank ID + DOB {dep.date_of_birth.isoformat()}.',
                })
            else:
                seen_by_id[dep.id_number] = dep_name_key
            kept_deps.append(dep)
        blk.dependents = kept_deps

    for blk in all_blocks:
        policies_by_scheme[blk.scheme_name].append(blk)

    ordered_schemes = list(policies_by_scheme.keys())
    return ParsedTFSGWorkbook(
        file_path=xlsx_path,
        plan_code_map=plan_code_map,
        schemes=ordered_schemes,
        policies_by_scheme=dict(policies_by_scheme),
        raw_row_counts_by_sheet=raw_row_counts_by_sheet,
        policy_collisions=policy_collisions,
        duplicate_id_events=duplicate_id_events,
        irregular_ids=irregular_ids,
        status_fixes=status_fixes,
        blank_plans=blank_plans,
        om_plans=om_plans,
        skipped_tabs=skipped_tabs,
    )


def _next_unique_policy_number(candidate_raw: str, used_numbers: set[str]) -> str:
    candidate = (candidate_raw or '').strip()[:20]
    if candidate and candidate.upper() not in used_numbers:
        used_numbers.add(candidate.upper())
        return candidate
    import uuid
    while True:
        gen = f'POL-{uuid.uuid4().hex[:8].upper()}'
        if gen.upper() not in used_numbers:
            used_numbers.add(gen.upper())
            return gen


def _build_master_plan_index(branch: Branch) -> tuple[dict[str, Plan], dict[str, Plan]]:
    """Index master plans accessible to branch by template_code and lowercased name."""
    by_code: dict[str, Plan] = {}
    by_name: dict[str, Plan] = {}
    # Priority order: branch-specific master -> global master -> branch wholesale -> global wholesale
    masters = list(
        Plan.objects.select_related('scheme', 'master_branch')
        .filter(is_active=True)
        .filter(is_master_template=True)
        .order_by('id')
    )
    branch_masters = [
        p for p in masters
        if p.master_branch_id == branch.pk or (p.scheme_id and p.scheme.branch_id == branch.pk)
    ]
    global_masters = [p for p in masters if p.catalog_scope == 'global']
    other_masters = [p for p in masters if p not in branch_masters and p not in global_masters]

    for p in branch_masters + global_masters + other_masters:
        if p.template_code:
            by_code.setdefault(p.template_code.strip().upper(), p)
        if p.name:
            by_name.setdefault(p.name.strip().lower(), p)
    return by_code, by_name


def _resolve_or_pull_plan(
    scheme: Scheme,
    plan_name: str,
    plan_code: str,
    uw_cover: Decimal | None,
    uw_premium: Decimal | None,
    scheme_plans_by_name: dict[str, Plan],
    scheme_plans_by_code: dict[str, Plan],
    master_by_code: dict[str, Plan],
    master_by_name: dict[str, Plan],
    apply: bool,
    scheme_stats: Counter,
    planned_pulls: set[tuple[int, str]],
) -> Plan | None:
    clean_name = (plan_name or '').strip()
    clean_code = (plan_code or '').strip().upper()
    if not clean_name and not clean_code:
        return None

    if clean_name and clean_name.lower() in scheme_plans_by_name:
        return scheme_plans_by_name[clean_name.lower()]
    if clean_code and clean_code in scheme_plans_by_code:
        return scheme_plans_by_code[clean_code]

    master = None
    if clean_code and clean_code in master_by_code:
        master = master_by_code[clean_code]
    elif clean_name and clean_name.lower() in master_by_name:
        master = master_by_name[clean_name.lower()]

    if master is not None:
        pull_key = (scheme.pk, master.name.strip().lower())
        if not apply:
            if pull_key not in planned_pulls:
                planned_pulls.add(pull_key)
                scheme_stats['plans_pulled'] += 1
            return master
        try:
            pulled = pull_plan_from_code(
                master.template_code or clean_code or master.name,
                scheme,
                master_plan_id=master.pk,
                name=clean_name or master.name,
            )
            scheme_plans_by_name[pulled.name.strip().lower()] = pulled
            if pulled.template_code:
                scheme_plans_by_code[pulled.template_code.strip().upper()] = pulled
            scheme_stats['plans_pulled'] += 1
            return pulled
        except ValidationError:
            pass

    # Fallback: create scheme plan directly (e.g. Old Mutual OM SINGLE MEMBER plan)
    fallback_key = (scheme.pk, clean_name.lower())
    if not apply:
        if fallback_key not in planned_pulls:
            planned_pulls.add(fallback_key)
            scheme_stats['plans_fallback_created'] += 1
        return None

    prem = uw_premium or Decimal('0.00')
    cov = uw_cover or Decimal('0.00')
    created = Plan.objects.create(
        scheme=scheme,
        name=clean_name[:100],
        template_code=clean_code[:50] if clean_code else '',
        premium=prem,
        main_premium=prem,
        main_cover=cov,
        main_uw_cover=cov,
        main_uw_premium=prem,
        is_active=True,
    )
    scheme_plans_by_name[created.name.strip().lower()] = created
    if created.template_code:
        scheme_plans_by_code[created.template_code.strip().upper()] = created
    scheme_stats['plans_fallback_created'] += 1
    return created


def execute_tfsg_import(
    parsed: ParsedTFSGWorkbook,
    *,
    branch_name: str = 'TFSG',
    apply: bool = False,
) -> dict:
    """Validate and optionally apply all parsed TFSG schemes into LegacyCore."""
    branch = Branch.objects.filter(name__iexact=branch_name.strip()).first()
    if not branch:
        raise ValueError(f'Branch "{branch_name}" was not found in the database.')

    scheme_map = {
        s.name.strip().lower(): s
        for s in Scheme.objects.filter(branch=branch).select_related('branch')
    }
    missing_schemes = [
        name for name in parsed.schemes if name.strip().lower() not in scheme_map
    ]
    if missing_schemes:
        raise ValueError(
            f'Missing Scheme(s) under branch "{branch.name}": {", ".join(missing_schemes)}. '
            f'Create them first or fix the mapping.'
        )

    master_by_code, master_by_name = _build_master_plan_index(branch)
    used_policy_numbers = {
        pn.strip().upper()
        for pn in Policy.objects.exclude(policy_number__isnull=True).values_list('policy_number', flat=True)
        if pn and pn.strip()
    }

    totals: Counter = Counter({
        'source_policies': 0,
        'source_dependents': 0,
        'plans_pulled': 0,
        'plans_fallback_created': 0,
        'policies_created': 0,
        'policies_updated': 0,
        'spouses_created': 0,
        'spouses_updated': 0,
        'dependents_created': 0,
        'dependents_updated': 0,
    })
    per_scheme_stats: dict[str, dict] = {}
    planned_pulls: set[tuple[int, str]] = set()
    now_ts = timezone.now()

    for scheme_name in parsed.schemes:
        scheme = scheme_map[scheme_name.strip().lower()]
        blocks = parsed.policies_by_scheme.get(scheme_name, [])
        st: Counter = Counter()
        st['source_policies'] = len(blocks)
        st['source_dependents'] = sum(len(b.dependents) for b in blocks)

        existing_plans = list(Plan.objects.filter(scheme=scheme).order_by('id'))
        attach_prefetched_plan_tiers(existing_plans)
        scheme_plans_by_name = {(p.name or '').strip().lower(): p for p in existing_plans if p.name}
        scheme_plans_by_code = {
            p.template_code.strip().upper(): p for p in existing_plans if p.template_code
        }

        existing_policies_by_key: dict[str, Policy] = {}
        for ep in (
            Policy.objects.select_related('member', 'plan', 'scheme')
            .prefetch_related('dependents')
            .filter(scheme=scheme)
            .order_by('id')
        ):
            if ep.membership_number:
                existing_policies_by_key.setdefault(ep.membership_number.strip().upper(), ep)
            if ep.unique_policy_number:
                existing_policies_by_key.setdefault(ep.unique_policy_number.strip().upper(), ep)
            if ep.policy_number:
                existing_policies_by_key.setdefault(ep.policy_number.strip().upper(), ep)

        if not apply:
            for blk in blocks:
                _resolve_or_pull_plan(
                    scheme,
                    blk.plan_name,
                    blk.plan_code,
                    blk.uw_cover,
                    blk.uw_premium,
                    scheme_plans_by_name,
                    scheme_plans_by_code,
                    master_by_code,
                    master_by_name,
                    apply=False,
                    scheme_stats=st,
                    planned_pulls=planned_pulls,
                )
                pol_key = blk.policy_number.strip().upper()
                ep = existing_policies_by_key.get(pol_key)
                if ep is not None:
                    st['policies_updated'] += 1
                    existing_dep_ids = {
                        _clean_sa_id(d.id_number) for d in ep.dependents.all() if _clean_sa_id(d.id_number)
                    }
                    existing_dep_names = {
                        ((d.first_name or '').strip().lower(), (d.last_name or '').strip().lower(), d.date_of_birth)
                        for d in ep.dependents.all()
                    }
                    for dep in blk.dependents:
                        if dep.relationship == 'Spouse':
                            if (ep.member.spouse_first_name or '').strip():
                                st['spouses_updated'] += 1
                            else:
                                st['spouses_created'] += 1
                        else:
                            d_key = (dep.first_name.strip().lower(), dep.last_name.strip().lower(), dep.date_of_birth)
                            if (dep.id_number and dep.id_number in existing_dep_ids) or d_key in existing_dep_names:
                                st['dependents_updated'] += 1
                            else:
                                st['dependents_created'] += 1
                else:
                    st['policies_created'] += 1
                    for dep in blk.dependents:
                        if dep.relationship == 'Spouse':
                            st['spouses_created'] += 1
                        else:
                            st['dependents_created'] += 1
        else:
            with transaction.atomic():
                existing_sb = {
                    (n or '').strip().lower()
                    for n in SchemeSubBranch.objects.filter(scheme=scheme).values_list('name', flat=True)
                }
                new_sb_objs = []
                for blk in blocks:
                    sb = (blk.member_branch or '').strip()[:120]
                    if sb and sb.lower() not in existing_sb:
                        existing_sb.add(sb.lower())
                        new_sb_objs.append(SchemeSubBranch(scheme=scheme, name=sb))
                if new_sb_objs:
                    SchemeSubBranch.objects.bulk_create(new_sb_objs, batch_size=100)

                scheme_prefix = re.sub(r'[^A-Z0-9]', '', scheme.name.upper())[:3] or 'POL'

                for blk in blocks:
                    plan = _resolve_or_pull_plan(
                        scheme,
                        blk.plan_name,
                        blk.plan_code,
                        blk.uw_cover,
                        blk.uw_premium,
                        scheme_plans_by_name,
                        scheme_plans_by_code,
                        master_by_code,
                        master_by_name,
                        apply=True,
                        scheme_stats=st,
                        planned_pulls=planned_pulls,
                    )
                    if plan is not None and getattr(plan, '_prefetched_plan_tiers', None) is None:
                        attach_prefetched_plan_tiers([plan])

                    m_rec = blk.main_member
                    pol_key = blk.policy_number.strip().upper()
                    ep = existing_policies_by_key.get(pol_key)

                    if ep is not None:
                        member = ep.member
                        member.first_name = format_person_name(m_rec.first_name[:255]) or 'Unknown'
                        member.last_name = format_person_name(m_rec.last_name[:255]) or 'Member'
                        if m_rec.id_number:
                            member.id_number = m_rec.id_number[:13]
                        if m_rec.passport_number:
                            member.passport_number = m_rec.passport_number[:20]
                        member.gender = m_rec.gender
                        member.date_of_birth = m_rec.date_of_birth
                        if m_rec.phone_number and m_rec.phone_number != '0000000000':
                            member.phone_number = m_rec.phone_number[:20]
                        elif not (member.phone_number or '').strip():
                            member.phone_number = '0000000000'
                        if m_rec.address_1:
                            member.physical_address_line_1 = m_rec.address_1
                        if m_rec.address_2:
                            member.physical_address_line_2 = m_rec.address_2
                        if m_rec.city:
                            member.physical_address_city = m_rec.city
                        if m_rec.postal_code:
                            member.physical_address_postal_code = m_rec.postal_code
                        member.save()

                        if plan is not None:
                            ep.plan = plan
                        ep.membership_number = blk.policy_number[:50]
                        ep.unique_policy_number = blk.policy_number[:50]
                        ep.base_policy_number = Policy.extract_base_policy_number(blk.policy_number)[:50]
                        if blk.member_branch:
                            ep.member_branch = blk.member_branch[:120]
                        if blk.servicing_notes:
                            ep.servicing_notes = blk.servicing_notes[:500]
                        ep.status = blk.status
                        if blk.inception_date:
                            ep.inception_date = blk.inception_date
                        if blk.start_date:
                            ep.start_date = blk.start_date
                        if blk.cover_date:
                            ep.cover_date = blk.cover_date
                        if blk.uw_cover is not None:
                            ep.cover_amount = blk.uw_cover
                        elif plan is not None and not ep.cover_amount:
                            ep.cover_amount = plan.main_cover
                        if blk.uw_premium is not None:
                            ep.premium_amount = blk.uw_premium
                        elif plan is not None and not ep.premium_amount:
                            ep.premium_amount = plan.premium
                        ep.is_complete = True
                        ep.updated_at = now_ts
                        ep.save()
                        policy = ep
                        st['policies_updated'] += 1
                    else:
                        member = Member.objects.create(
                            first_name=format_person_name(m_rec.first_name[:255]) or 'Unknown',
                            last_name=format_person_name(m_rec.last_name[:255]) or 'Member',
                            id_number=m_rec.id_number[:13] if m_rec.id_number else None,
                            passport_number=m_rec.passport_number[:20],
                            gender=m_rec.gender,
                            date_of_birth=m_rec.date_of_birth,
                            phone_number=(m_rec.phone_number or '0000000000')[:20],
                            physical_address_line_1=m_rec.address_1,
                            physical_address_line_2=m_rec.address_2,
                            physical_address_city=m_rec.city,
                            physical_address_postal_code=m_rec.postal_code,
                        )
                        unique_pol_no = _next_unique_policy_number(blk.policy_number, used_policy_numbers)
                        base_no = Policy.extract_base_policy_number(blk.policy_number or unique_pol_no)[:50]
                        cover_amt = (
                            blk.uw_cover
                            if blk.uw_cover is not None
                            else (plan.main_cover if plan else Decimal('0.00'))
                        )
                        prem_amt = (
                            blk.uw_premium
                            if blk.uw_premium is not None
                            else (plan.premium if plan else Decimal('0.00'))
                        )
                        policy = Policy.objects.create(
                            member=member,
                            scheme=scheme,
                            plan=plan,
                            policy_number=unique_pol_no,
                            membership_number=blk.policy_number[:50] or unique_pol_no,
                            unique_policy_number=blk.policy_number[:50] or unique_pol_no,
                            base_policy_number=base_no,
                            member_branch=blk.member_branch[:120],
                            servicing_notes=blk.servicing_notes[:500],
                            status=blk.status,
                            payment_method='EFT',
                            eft_agreed=True,
                            inception_date=blk.inception_date,
                            start_date=blk.start_date or blk.inception_date,
                            cover_date=blk.cover_date,
                            cover_amount=cover_amt,
                            premium_amount=prem_amt,
                            is_complete=True,
                            created_at=now_ts,
                            updated_at=now_ts,
                        )
                        policy.uw_membership_number = f'{scheme_prefix}-{policy.pk:06d}'
                        ep_num = generate_easypay_number_for_policy(policy)
                        update_fields = ['uw_membership_number']
                        if ep_num:
                            policy.easypay_number = ep_num
                            update_fields.append('easypay_number')
                        policy.save(update_fields=update_fields)
                        existing_policies_by_key[pol_key] = policy
                        st['policies_created'] += 1

                    # Dependents & Spouse
                    existing_deps = list(policy.dependents.all()) if ep is not None else []
                    deps_by_id = {}
                    deps_by_name = {}
                    for ed in existing_deps:
                        cid = _clean_sa_id(ed.id_number)
                        if cid:
                            deps_by_id[cid] = ed
                        deps_by_name[
                            ((ed.first_name or '').strip().lower(), (ed.last_name or '').strip().lower(), ed.date_of_birth)
                        ] = ed

                    needs_reprice = False
                    new_deps_to_create = []
                    for dep in blk.dependents:
                        if dep.relationship == 'Spouse':
                            had_spouse = bool((member.spouse_first_name or '').strip())
                            member.spouse_first_name = format_person_name(dep.first_name[:100]) or 'Unknown'
                            member.spouse_last_name = format_person_name(dep.last_name[:100])
                            if dep.id_number:
                                member.spouse_id_number = dep.id_number[:13]
                            if dep.passport_number:
                                member.spouse_passport_number = dep.passport_number[:50]
                            member.spouse_date_of_birth = dep.date_of_birth
                            member.spouse_gender = dep.gender
                            member.save(update_fields=[
                                'spouse_first_name', 'spouse_last_name', 'spouse_id_number',
                                'spouse_passport_number', 'spouse_date_of_birth', 'spouse_gender',
                            ])
                            if had_spouse:
                                st['spouses_updated'] += 1
                            else:
                                st['spouses_created'] += 1
                            if policy.plan_id:
                                sp_tier = resolve_dependent_tier(policy.plan, 'Spouse', calculate_age(dep.date_of_birth))
                                if sp_tier.get('premium_amount', Decimal('0.00')) > 0:
                                    needs_reprice = True
                            continue

                        dep_rel = 'Child' if dep.relationship == 'Child' else 'Extended Family'
                        dep_cover = Decimal('0.00')
                        dep_prem = Decimal('0.00')
                        if policy.plan_id:
                            tier_info = resolve_dependent_tier(policy.plan, dep_rel, calculate_age(dep.date_of_birth))
                            if (
                                tier_info.get('matched_tier')
                                or (dep_rel == 'Child' and not tier_info.get('out_of_age_range'))
                                or (dep_rel == 'Extended Family' and plan_includes_extended_members(policy.plan) and not tier_info.get('out_of_age_range'))
                            ):
                                dep_cover = tier_info['cover_amount']
                                dep_prem = tier_info['premium_amount']

                        dep_first = format_person_name(dep.first_name[:255]) or 'Unknown'
                        dep_last = format_person_name(dep.last_name[:255]) or member.last_name
                        d_key = (dep_first.strip().lower(), dep_last.strip().lower(), dep.date_of_birth)
                        existing_dep = deps_by_id.get(dep.id_number) if dep.id_number else None
                        if existing_dep is None:
                            existing_dep = deps_by_name.get(d_key)

                        if existing_dep is not None:
                            existing_dep.relationship = dep_rel[:50]
                            existing_dep.first_name = dep_first
                            existing_dep.last_name = dep_last
                            if dep.id_number:
                                existing_dep.id_number = dep.id_number[:13]
                            existing_dep.gender = dep.gender
                            existing_dep.date_of_birth = dep.date_of_birth
                            existing_dep.cover_amount = dep_cover
                            existing_dep.premium_amount = dep_prem
                            if existing_dep.pk is not None:
                                existing_dep.save()
                                st['dependents_updated'] += 1
                        else:
                            nd = Dependent(
                                policy=policy,
                                relationship=dep_rel[:50],
                                first_name=dep_first,
                                last_name=dep_last,
                                id_number=dep.id_number[:13] if dep.id_number else '',
                                gender=dep.gender,
                                date_of_birth=dep.date_of_birth,
                                cover_amount=dep_cover,
                                premium_amount=dep_prem,
                            )
                            new_deps_to_create.append(nd)
                            if dep.id_number:
                                deps_by_id[dep.id_number] = nd
                            deps_by_name[d_key] = nd
                            st['dependents_created'] += 1
                        if dep_prem > 0:
                            needs_reprice = True

                    if new_deps_to_create:
                        Dependent.objects.bulk_create(new_deps_to_create, batch_size=100)

                    if needs_reprice and policy.plan_id:
                        recalculate_policy_pricing(policy, save=True)

        per_scheme_stats[scheme_name] = dict(st)
        totals.update(st)

    if apply:
        total_ok = (
            totals['policies_created']
            + totals['policies_updated']
            + totals['dependents_created']
            + totals['dependents_updated']
            + totals['spouses_created']
            + totals['spouses_updated']
        )
        ImportLog.objects.create(
            import_type='ai_branch',
            category='policy',
            subtype='tfsg_master_cli',
            filename=os.path.basename(parsed.file_path)[:255],
            records_processed=totals['source_policies'] + totals['source_dependents'],
            records_successful=total_ok,
            records_failed=0,
            status='completed',
        )

    return {
        'mode': 'APPLIED' if apply else 'DRY_RUN',
        'branch': branch.name,
        'schemes_count': len(parsed.schemes),
        'totals': dict(totals),
        'per_scheme': per_scheme_stats,
    }


def _style_sheet(ws, text_cols=None, status_col=None, max_width=58):
    navy_fill = PatternFill('solid', fgColor='1F4E78')
    warn_fill = PatternFill('solid', fgColor='FFF2CC')
    red_fill = PatternFill('solid', fgColor='FCE4D6')
    ok_fill = PatternFill('solid', fgColor='E2EFDA')
    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    body_font = Font(name='Calibri', size=10, color='000000')
    border = Border(
        left=Side(style='thin', color='D9D9D9'),
        right=Side(style='thin', color='D9D9D9'),
        top=Side(style='thin', color='D9D9D9'),
        bottom=Side(style='thin', color='D9D9D9'),
    )
    text_cols = set(text_cols or [])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for cell in ws[1]:
        cell.fill = navy_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
        cell.border = border
    ws.row_dimensions[1].height = 24

    widths = {}
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=ws.max_column):
        for cell in row:
            widths[cell.column] = max(
                widths.get(cell.column, 12),
                min((len(str(cell.value)) if cell.value is not None else 0) + 3, max_width),
            )
            if cell.row > 1:
                cell.font = body_font
                cell.border = border
                cell.alignment = Alignment(vertical='top', wrap_text=True)
                if cell.column in text_cols:
                    cell.number_format = '@'
                    if cell.value is not None:
                        cell.value = str(cell.value)
                if status_col and cell.column == status_col and cell.value:
                    sv = str(cell.value).upper()
                    if any(k in sv for k in ('COLLISION', 'BLANK_MAIN', 'DROPPED')):
                        cell.fill = red_fill
                    elif any(k in sv for k in ('SHARED_ID', 'SKIPPED', 'OM_', 'INVALID', 'DOB_6')):
                        cell.fill = warn_fill
                    elif any(k in sv for k in ('RECOVERED', 'PADDED', 'ACTIVE', 'PASSPORT')):
                        cell.fill = ok_fill

    for col_idx, w in widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = w


def write_tfsg_audit_workbook(
    parsed: ParsedTFSGWorkbook,
    summary: dict | None,
    output_path: str,
) -> str:
    """Write a 7-tab TFSG pre-import / post-import audit report workbook."""
    out_dir = os.path.dirname(os.path.abspath(output_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    wb = openpyxl.Workbook()
    totals = (summary or {}).get('totals', {})

    # 1. Summary
    ws1 = wb.active
    ws1.title = '1_Summary'
    ws1.append(['Metric', 'Value'])
    total_policies = sum(len(v) for v in parsed.policies_by_scheme.values())
    total_deps = sum(len(b.dependents) for v in parsed.policies_by_scheme.values() for b in v)
    ws1.append(['Source File', os.path.basename(parsed.file_path)])
    ws1.append(['Mode', (summary or {}).get('mode', 'PARSE_ONLY')])
    ws1.append(['Target Branch', (summary or {}).get('branch', 'TFSG')])
    ws1.append(['Active Schemes Included', len(parsed.schemes)])
    ws1.append(['Skipped Tabs', len(parsed.skipped_tabs)])
    ws1.append(['Cleaned Policies', total_policies])
    ws1.append(['Cleaned Dependents & Spouses', total_deps])
    ws1.append(['Cleaned Total Members', total_policies + total_deps])
    ws1.append(['Policy Collisions & Blank Policy Numbers Fixed', len(parsed.policy_collisions)])
    ws1.append(['Duplicate-ID Events Handled', len(parsed.duplicate_id_events)])
    ws1.append(['Irregular IDs Cleaned / Flagged', len(parsed.irregular_ids)])
    ws1.append(['Shifted Cellphone Statuses Fixed to active', len(parsed.status_fixes)])
    ws1.append(['Maake Policies with Blank Plan Name', len(parsed.blank_plans)])
    ws1.append(['Old Mutual (OM) Plan Policies Flagged', len(parsed.om_plans)])
    if totals:
        for k in (
            'plans_pulled', 'plans_fallback_created', 'policies_created',
            'policies_updated', 'spouses_created', 'spouses_updated',
            'dependents_created', 'dependents_updated',
        ):
            ws1.append([f'DB {k}', totals.get(k, 0)])
    _style_sheet(ws1, text_cols={2}, max_width=85)

    # 2. Per Scheme Breakdown
    ws2 = wb.create_sheet('2_Per_Scheme_Breakdown')
    ws2.append([
        'LegacyCore Scheme Name', 'Source Sheet', 'Cleaned Policies', 'Cleaned Dependents',
        'Total Members', 'Plans Pulled', 'Fallback Plans', 'Policies Created',
        'Policies Updated', 'Dependents Created', 'Dependents Updated',
    ])
    per_scheme = (summary or {}).get('per_scheme', {})
    for sch in parsed.schemes:
        blks = parsed.policies_by_scheme[sch]
        sh = blks[0].sheet_name if blks else ''
        deps_cnt = sum(len(b.dependents) for b in blks)
        st = per_scheme.get(sch, {})
        ws2.append([
            sch, sh, len(blks), deps_cnt, len(blks) + deps_cnt,
            st.get('plans_pulled', 0), st.get('plans_fallback_created', 0),
            st.get('policies_created', 0), st.get('policies_updated', 0),
            st.get('dependents_created', 0) + st.get('spouses_created', 0),
            st.get('dependents_updated', 0) + st.get('spouses_updated', 0),
        ])
    _style_sheet(ws2)

    # 3. Policy Collisions Fixed
    ws3 = wb.create_sheet('3_Policy_Collisions_Fixed')
    ws3.append([
        'Collision Type', 'Scheme', 'Sheet', 'Row', 'Old Policy No',
        'Resolved Policy No', 'Main Member', 'Reason',
    ])
    for c in parsed.policy_collisions:
        ws3.append([
            c['type'], c['scheme'], c['sheet'], c['row'],
            c['old_policy'], c['new_policy'], c['main_member'], c['reason'],
        ])
    _style_sheet(ws3, text_cols={5, 6}, status_col=1)

    # 4. Duplicate IDs Handled
    ws4 = wb.create_sheet('4_Duplicate_IDs_Handled')
    ws4.append(['Action', 'Scheme', 'Sheet', 'Row', 'Policy No', 'Member Name', 'ID Number', 'Details'])
    for d in parsed.duplicate_id_events:
        ws4.append([
            d['action'], d['scheme'], d['sheet'], d['row'],
            d['policy'], d['name'], d['id_number'], d['details'],
        ])
    _style_sheet(ws4, text_cols={5, 7}, status_col=1)

    # 5. Blank Plans & OM Plans
    ws5 = wb.create_sheet('5_Blank_Plans_And_OM')
    ws5.append(['Category', 'Scheme', 'Sheet', 'Row', 'Policy No', 'Main Member', 'Plan / Notes'])
    for bp in parsed.blank_plans:
        ws5.append([
            'BLANK_PLAN_NAME', bp['scheme'], bp['sheet'], bp['row'],
            bp['policy'], bp['main_member'],
            f"ID={bp['id_number']} — assign plan in LegacyCore",
        ])
    for om in parsed.om_plans:
        ws5.append([
            'OM_SINGLE_MEMBER_PLAN', om['scheme'], om['sheet'], om['row'],
            om['policy'], om['main_member'],
            f"{om['plan_name']} (UW Cover={om['uw_cover']}, UW Prem={om['uw_premium']})",
        ])
    _style_sheet(ws5, text_cols={5}, status_col=1)

    # 6. Irregular IDs & Shifted Statuses
    ws6 = wb.create_sheet('6_Irregular_IDs_And_Statuses')
    ws6.append(['Category', 'Sheet', 'Row', 'Policy No', 'Name / Raw Value', 'Resolution'])
    for sf in parsed.status_fixes:
        ws6.append([
            'SHIFTED_PHONE_STATUS', sf['sheet'], sf['row'],
            sf['policy'], sf['raw_status'], sf['note'],
        ])
    for ir in parsed.irregular_ids:
        ws6.append([
            ir['category'], ir['sheet'], ir['row'],
            ir['policy'], f"{ir['name']} ({ir['raw_id']})", ir['resolution'],
        ])
    _style_sheet(ws6, text_cols={4}, status_col=1)

    # 7. Skipped Tabs
    ws7 = wb.create_sheet('7_Skipped_Tabs')
    ws7.append(['Sheet Name', 'Rows in Sheet', 'Status / Reason'])
    for sk in parsed.skipped_tabs:
        ws7.append([sk['sheet_name'], sk['row_count'], sk['reason']])
    _style_sheet(ws7, status_col=3)

    wb.save(output_path)
    return os.path.abspath(output_path)
