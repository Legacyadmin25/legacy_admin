"""
Reconciliation engine for Legacy Core member/policy data against Policy 12
(authoritative names/surnames) and All Members Report 2 (manual servicing edits).

Supports both:
- Offline reconciliation & Excel audit preview from the three workbooks.
- Live Django database reconciliation (used by `reconcile_scheme_members`).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
import re
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from members.models import format_person_name


# ---------------------------------------------------------------------------
# Constants & Plan Aliases
# ---------------------------------------------------------------------------

PLAN_ALIAS_MAP: dict[str, str] = {
    'family 65-74 r30k': 'CNT FAMILY PLAN - (65 - 74) - R30 000',
    'family - (65 - 74) - r30 000': 'CNT FAMILY PLAN - (65 - 74) - R30 000',
    'family 65-74 - (65 - 74) - r20 000': 'CNT FAMILY PLAN - (65 - 74) - R20 000',
    'm+13 18-64 r10000': 'CNT MEMBER + 13 PLAN - (18 - 64) - R10 000',
    'cnt member + children - (18 - 64) - r10 000': 'CNT MEMBER + CHILDREN PLAN - (18 - 64) - R10 000',
    'cnt member and child plan - (18 - 64) - r20 000': 'CNT MEMBER + CHILDREN PLAN - (18 - 64) - R20 000',
}

MAIN_ROLE_LABELS = {'main member', 'a main member', 'main', 'policyholder'}

REPORT_HEADERS = [
    'Scheme', 'Branch', 'Start/Inception Date', 'Cover Date', 'Policy Number',
    'Underwriter Membership Number', 'Relationship Type', 'Client Name', 'Client Surname',
    'ID Number', 'Date Of Birth', 'Passport No', 'Gender', 'Phone', 'Email Address',
    'Street Address', 'City', 'Province', 'Postal Code', 'Plan', 'Plan Code',
    'Product Type', 'Retail Rate', 'Cover Amount', 'Gross Underwriter Premium',
    'Underwriter Cover', 'Payment Method', 'Beneficiary Names', 'Beneficiary Surname',
    'Agent Name', 'Agent Code',
]


# ---------------------------------------------------------------------------
# Normalization Helpers
# ---------------------------------------------------------------------------

def clean_str(value: Any) -> str:
    """Convert cell/model value to trimmed string without leading Excel apostrophe."""
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip().lstrip("'").strip()
    if text.endswith('.0') and text[:-2].isdigit():
        text = text[:-2]
    return text


def norm_digits(value: Any) -> str:
    """Extract only numeric digits from an ID or phone value."""
    return re.sub(r'\D', '', clean_str(value))


def norm_id_13(value: Any) -> str:
    """Zero-pad SA ID numbers of length 10..13 up to 13 digits; return raw digits otherwise."""
    digits = norm_digits(value)
    if 10 <= len(digits) <= 13:
        return digits.zfill(13)
    return digits


def norm_pol(value: Any) -> str:
    """Normalize policy number so TH000094 and TH00094 both map to TH-94."""
    text = clean_str(value).upper()
    if not text:
        return ''
    match = re.match(r'^([A-Z]+)0*(\d+)$', text)
    if match:
        return f'{match.group(1)}-{int(match.group(2))}'
    return text


def norm_name(value: Any) -> str:
    """Collapse internal whitespace and lowercase for comparison."""
    return re.sub(r'\s+', ' ', clean_str(value)).strip().lower()


def name_token_set(first: Any, last: Any) -> set[str]:
    """Return non-empty normalized name/surname token set for order-insensitive checks."""
    return {norm_name(first), norm_name(last)} - {''}


def name_word_counter(first: Any, last: Any) -> Counter[str]:
    """Return word multiset across first + last name to catch split shifts like 'Bangani Junior | Ernes' vs 'Junior Ernes | Bangani'."""
    combined = f"{norm_name(first)} {norm_name(last)}".strip()
    return Counter(combined.split()) if combined else Counter()


def parse_dob_value(value: Any) -> date | None:
    """Parse date/datetime/ISO string into a `date`, or None."""
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = clean_str(value)
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%d/%m/%Y', '%d-%m-%Y'):
        try:
            return datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            continue
    return None


def resolve_plan_alias(raw_plan: Any) -> str:
    """Resolve known Report 2 shorthand plan names to canonical Legacy Core plan names."""
    cleaned = re.sub(r'\s+', ' ', clean_str(raw_plan))
    if not cleaned:
        return ''
    return PLAN_ALIAS_MAP.get(cleaned.lower(), cleaned)


# ---------------------------------------------------------------------------
# Main-Member-As-Dependent Detector
# ---------------------------------------------------------------------------

def is_same_person_as_main(
    main_first: Any,
    main_last: Any,
    main_id: Any,
    main_dob: Any,
    dep_first: Any,
    dep_last: Any,
    dep_id: Any,
    dep_dob: Any,
) -> tuple[bool, str]:
    """
    Determine whether a dependent row represents the same person as the Main Member.

    Explicitly guards father/son or same-name family members who carry distinct
    full ID numbers (10-13 digits) so they are NEVER deleted.
    """
    m_digits = norm_digits(main_id)
    d_digits = norm_digits(dep_id)
    m_id13 = norm_id_13(m_digits)
    d_id13 = norm_id_13(d_digits)

    # Guard FIRST: distinct full IDs are always distinct people (e.g. TH00020, TH00061, TH00063)
    if len(m_digits) >= 10 and len(d_digits) >= 10 and m_id13 != d_id13:
        return False, 'distinct_full_ids_keep'

    # 1. Exact full SA ID match
    if len(m_digits) >= 10 and len(d_digits) >= 10 and m_id13 == d_id13:
        return True, 'exact_full_id_match'

    m_set = name_token_set(main_first, main_last)
    d_set = name_token_set(dep_first, dep_last)
    names_match = bool(m_set and d_set and m_set == d_set)
    if not names_match:
        return False, ''

    # 2. 6-digit YYMMDD prefix matching 13-digit SA ID + matching name
    if len(m_digits) == 6 and len(d_digits) >= 10 and d_id13.startswith(m_digits):
        return True, 'id_prefix_and_name_match'
    if len(d_digits) == 6 and len(m_digits) >= 10 and m_id13.startswith(d_digits):
        return True, 'id_prefix_and_name_match'

    # 3. Matching 6-digit IDs + matching name
    if len(m_digits) == 6 and len(d_digits) == 6 and m_digits == d_digits:
        return True, 'short_id_and_name_match'

    # 4. At least one blank ID, equal DOBs, and matching name
    if not m_digits or not d_digits:
        m_dob_parsed = parse_dob_value(main_dob)
        d_dob_parsed = parse_dob_value(dep_dob)
        if m_dob_parsed is not None and d_dob_parsed is not None and m_dob_parsed == d_dob_parsed:
            return True, 'dob_and_name_match_no_id'

    return False, ''


# ---------------------------------------------------------------------------
# Workbook Loaders & Policy 12 Index
# ---------------------------------------------------------------------------

@dataclass
class PolicyInsuredIndex:
    by_policy: dict[str, list[dict[str, Any]]]
    by_id13: dict[str, list[dict[str, Any]]]
    all_clean_rows: list[dict[str, Any]]
    removed_main_as_dep: list[dict[str, Any]]
    kept_distinct_id_audit: list[dict[str, Any]]
    raw_total_rows: int = 0


def load_policy_insured(path: str | Path) -> PolicyInsuredIndex:
    """
    Load `policy-insured-12.xlsx` ('Worksheet', header on row 1),
    strip main-member-as-dependent duplicate rows per policy, and index records.
    """
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb['Worksheet']
    headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]

    grouped_raw: dict[str, list[dict[str, Any]]] = defaultdict(list)
    raw_total = 0
    for r in range(2, ws.max_row + 1):
        vals = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
        if not any(v is not None for v in vals):
            continue
        raw_total += 1
        rec = dict(zip(headers, vals))
        rec['_row'] = r
        rec['_pol'] = norm_pol(rec.get('Policy Number'))
        rec['_id13'] = norm_id_13(rec.get('ID Number'))
        rec['_digits'] = norm_digits(rec.get('ID Number'))
        grouped_raw[rec['_pol']].append(rec)

    by_policy: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_id13: dict[str, list[dict[str, Any]]] = defaultdict(list)
    all_clean: list[dict[str, Any]] = []
    removed_main_as_dep: list[dict[str, Any]] = []
    kept_distinct_audit: list[dict[str, Any]] = []

    for pol, rows in grouped_raw.items():
        mains = [x for x in rows if clean_str(x.get('Member Type')).lower() in MAIN_ROLE_LABELS]
        for row in rows:
            is_main = clean_str(row.get('Member Type')).lower() in MAIN_ROLE_LABELS
            dup_reason = ''
            distinct_guard = False
            if not is_main:
                for m in mains:
                    same, reason = is_same_person_as_main(
                        m.get('Fullnames'), m.get('Surname'), m.get('ID Number'), m.get('DOB'),
                        row.get('Fullnames'), row.get('Surname'), row.get('ID Number'), row.get('DOB'),
                    )
                    if same:
                        dup_reason = reason
                        break
                    if reason == 'distinct_full_ids_keep':
                        m_set = name_token_set(m.get('Fullnames'), m.get('Surname'))
                        d_set = name_token_set(row.get('Fullnames'), row.get('Surname'))
                        if m_set and m_set == d_set:
                            distinct_guard = True
            if dup_reason:
                removed_main_as_dep.append({
                    'source': 'Policy 12',
                    'policy_number': clean_str(row.get('Policy Number')),
                    'pol_norm': pol,
                    'excel_row': row['_row'],
                    'relationship': clean_str(row.get('Member Type')),
                    'first_name': clean_str(row.get('Fullnames')),
                    'last_name': clean_str(row.get('Surname')),
                    'id_number': clean_str(row.get('ID Number')),
                    'dob': clean_str(row.get('DOB')),
                    'action': 'REMOVED_FROM_INDEX',
                    'reason': dup_reason,
                })
                continue

            if distinct_guard:
                kept_distinct_audit.append({
                    'source': 'Policy 12',
                    'policy_number': clean_str(row.get('Policy Number')),
                    'pol_norm': pol,
                    'excel_row': row['_row'],
                    'relationship': clean_str(row.get('Member Type')),
                    'first_name': clean_str(row.get('Fullnames')),
                    'last_name': clean_str(row.get('Surname')),
                    'id_number': clean_str(row.get('ID Number')),
                    'dob': clean_str(row.get('DOB')),
                    'action': 'KEPT_DISTINCT_ID',
                    'reason': 'distinct_full_ids_keep',
                })

            by_policy[pol].append(row)
            all_clean.append(row)
            if len(row['_digits']) >= 10:
                by_id13[row['_id13']].append(row)

    return PolicyInsuredIndex(
        by_policy=dict(by_policy),
        by_id13=dict(by_id13),
        all_clean_rows=all_clean,
        removed_main_as_dep=removed_main_as_dep,
        kept_distinct_id_audit=kept_distinct_audit,
        raw_total_rows=raw_total,
    )


def load_all_members_report(path: str | Path, include_fills: bool = False) -> list[dict[str, Any]]:
    """Load `All Members Report` sheet (headers on row 5, data from row 6)."""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb['All Members Report']
    headers = [ws.cell(5, c).value for c in range(1, ws.max_column + 1)]
    rows: list[dict[str, Any]] = []
    for r in range(6, ws.max_row + 1):
        vals = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
        if not any(v is not None for v in vals):
            continue
        rec = dict(zip(headers, vals))
        rec['_row'] = r
        rec['_pol'] = norm_pol(rec.get('Policy Number'))
        rec['_id13'] = norm_id_13(rec.get('ID Number'))
        rec['_digits'] = norm_digits(rec.get('ID Number'))
        if include_fills:
            fills = set()
            for c in range(1, ws.max_column + 1):
                fill = ws.cell(r, c).fill
                if (
                    fill
                    and fill.fill_type == 'solid'
                    and fill.start_color
                    and isinstance(fill.start_color.rgb, str)
                    and fill.start_color.rgb not in ('00000000', 'FFFFFFFF')
                ):
                    fills.add(fill.start_color.rgb)
            rec['_fills'] = sorted(fills)
        rows.append(rec)
    return rows


# ---------------------------------------------------------------------------
# Person Matching Against Policy 12
# ---------------------------------------------------------------------------

@dataclass
class MatchResult:
    status: str  # OK_EXACT*, AUTO_FIX_SWAP*, REVIEW_*
    target_first: str = ''
    target_last: str = ''
    ins_first: str = ''
    ins_last: str = ''
    ins_id: str = ''
    ins_policy: str = ''
    note: str = ''
    candidates: list[str] = field(default_factory=list)

    @property
    def is_swap(self) -> bool:
        return self.status.startswith('AUTO_FIX_SWAP')

    @property
    def is_ok(self) -> bool:
        return self.status.startswith('OK_')

    @property
    def needs_review(self) -> bool:
        return self.status.startswith('REVIEW_')


def _evaluate_candidate(first_name: Any, last_name: Any, cand: dict[str, Any], status_prefix: str, cross_policy: bool = False) -> MatchResult:
    nf = norm_name(first_name)
    nl = norm_name(last_name)
    cf = norm_name(cand.get('Fullnames'))
    cs = norm_name(cand.get('Surname'))
    fmt_first = format_person_name(clean_str(cand.get('Fullnames')))
    fmt_last = format_person_name(clean_str(cand.get('Surname')))
    ins_pol = clean_str(cand.get('Policy Number'))
    ins_id = clean_str(cand.get('ID Number'))

    if nf == cf and nl == cs:
        return MatchResult(
            status=f'OK_EXACT{status_prefix}',
            target_first=fmt_first,
            target_last=fmt_last,
            ins_first=clean_str(cand.get('Fullnames')),
            ins_last=clean_str(cand.get('Surname')),
            ins_id=ins_id,
            ins_policy=ins_pol,
            note=f"Matched Policy 12 ({ins_pol})" if cross_policy else '',
        )
    if nf == cs and nl == cf:
        return MatchResult(
            status=f'AUTO_FIX_SWAP{status_prefix}',
            target_first=fmt_first,
            target_last=fmt_last,
            ins_first=clean_str(cand.get('Fullnames')),
            ins_last=clean_str(cand.get('Surname')),
            ins_id=ins_id,
            ins_policy=ins_pol,
            note=f"Exact swap verified by Policy 12 ({ins_pol})",
        )
    return MatchResult(
        status='REVIEW_CROSS_POLICY_ID_DIFF' if cross_policy else 'REVIEW_ID_MATCH_NAME_DIFF',
        ins_first=clean_str(cand.get('Fullnames')),
        ins_last=clean_str(cand.get('Surname')),
        ins_id=ins_id,
        ins_policy=ins_pol,
        note=f"ID matched Policy 12 ({ins_pol}) but names differ non-swap",
    )


def match_person_to_policy12(
    policy_number: Any,
    first_name: Any,
    last_name: Any,
    id_number: Any,
    ins_index: PolicyInsuredIndex,
) -> MatchResult:
    """Match a member or dependent record against Policy 12 using strict safe priority."""
    pol_key = norm_pol(policy_number)
    digits = norm_digits(id_number)
    id13 = norm_id_13(digits)
    cands = ins_index.by_policy.get(pol_key, [])

    # Priority 1: Same normalized policy + matching ID (full 10-13 digits or matching 6-digit ID)
    if cands and digits:
        id_matches = []
        for c in cands:
            c_digits = c['_digits']
            if len(digits) >= 10 and len(c_digits) >= 10 and id13 == c['_id13']:
                id_matches.append(c)
            elif len(digits) == 6 and len(c_digits) == 6 and digits == c_digits:
                id_matches.append(c)
        if id_matches:
            # Prefer exact/swapped name candidate if multiple rows share an ID
            best = None
            for c in id_matches:
                res = _evaluate_candidate(first_name, last_name, c, '')
                if res.is_ok or res.is_swap:
                    return res
                if best is None:
                    best = res
            if best is not None:
                return best

    # Priority 2: Same normalized policy + exact or swapped name (even if ID blank/truncated/mismatched)
    if cands:
        nf = norm_name(first_name)
        nl = norm_name(last_name)
        for c in cands:
            cf = norm_name(c.get('Fullnames'))
            cs = norm_name(c.get('Surname'))
            if nf == cf and nl == cs:
                return _evaluate_candidate(first_name, last_name, c, '_BY_POLICY_NAME')
        for c in cands:
            cf = norm_name(c.get('Fullnames'))
            cs = norm_name(c.get('Surname'))
            if nf == cs and nl == cf:
                return _evaluate_candidate(first_name, last_name, c, '_BY_POLICY_NAME')

    # Priority 3: Global 13-digit SA ID fallback across re-prefixed policies
    if len(digits) >= 10 and id13 in ins_index.by_id13:
        global_matches = ins_index.by_id13[id13]
        distinct_names = {(norm_name(x.get('Fullnames')), norm_name(x.get('Surname'))) for x in global_matches}
        if len(distinct_names) == 1:
            return _evaluate_candidate(first_name, last_name, global_matches[0], '_CROSS_POLICY_ID', cross_policy=True)
        return MatchResult(
            status='REVIEW_CROSS_POLICY_ID_DIFF',
            ins_first=clean_str(global_matches[0].get('Fullnames')),
            ins_last=clean_str(global_matches[0].get('Surname')),
            ins_id=clean_str(global_matches[0].get('ID Number')),
            ins_policy=clean_str(global_matches[0].get('Policy Number')),
            note='ID appears in Policy 12 under multiple conflicting names across policies',
        )

    # Priority 4: Unmatched
    if pol_key not in ins_index.by_policy:
        return MatchResult(
            status='REVIEW_POLICY_NOT_IN_INS',
            note=f"Policy '{clean_str(policy_number)}' not found in Policy 12 and ID not matched globally",
        )

    cand_preview = [
        f"{clean_str(c.get('Fullnames'))} {clean_str(c.get('Surname'))} ({clean_str(c.get('ID Number')) or 'no ID'})"
        for c in cands[:5]
    ]
    return MatchResult(
        status='REVIEW_UNMATCHED_IN_POLICY',
        note=f"Person not matched in Policy 12 under {clean_str(policy_number)}",
        candidates=cand_preview,
    )


# ---------------------------------------------------------------------------
# Report 2 vs Report 3 Edit Extractor
# ---------------------------------------------------------------------------

@dataclass
class PlanChangeSpec:
    pol_norm: str
    policy_number: str
    old_plan: str
    raw_new_plan: str
    canonical_plan: str
    r2_rows: list[int]


@dataclass
class RelationshipChangeSpec:
    pol_norm: str
    policy_number: str
    first_name: str
    last_name: str
    id_number: str
    old_relationship: str
    new_relationship: str
    r2_row: int


@dataclass
class DuplicateRemovalSpec:
    pol_norm: str
    policy_number: str
    relationship: str
    first_name: str
    last_name: str
    id_number: str
    r3_row: int
    reason: str


@dataclass
class Report2Edits:
    plan_changes: list[PlanChangeSpec] = field(default_factory=list)
    relationship_changes: list[RelationshipChangeSpec] = field(default_factory=list)
    duplicate_removals: list[DuplicateRemovalSpec] = field(default_factory=list)
    manual_reviews: list[dict[str, Any]] = field(default_factory=list)


def _pair_policy_rows(r2_list: list[dict[str, Any]], r3_list: list[dict[str, Any]]) -> tuple[list[tuple[dict, dict]], list[dict], list[dict]]:
    """Pair rows between R2 and R3 within the same policy."""
    if len(r2_list) == len(r3_list):
        return list(zip(r2_list, r3_list)), [], []

    used_r3: set[int] = set()
    pairs: list[tuple[dict, dict]] = []
    unmatched_r2: list[dict] = []

    for r2 in r2_list:
        r2_digits = r2['_digits']
        r2_id13 = r2['_id13']
        r2_nset = name_token_set(r2.get('Client Name'), r2.get('Client Surname'))
        matched_idx = None
        for idx, r3 in enumerate(r3_list):
            if idx in used_r3:
                continue
            r3_digits = r3['_digits']
            if r2_digits and r3_digits and (
                (len(r2_digits) >= 10 and len(r3_digits) >= 10 and r2_id13 == r3['_id13'])
                or r2_digits == r3_digits
            ):
                matched_idx = idx
                break
        if matched_idx is None:
            for idx, r3 in enumerate(r3_list):
                if idx in used_r3:
                    continue
                if r2_nset and r2_nset == name_token_set(r3.get('Client Name'), r3.get('Client Surname')):
                    matched_idx = idx
                    break
        if matched_idx is not None:
            used_r3.add(matched_idx)
            pairs.append((r2, r3_list[matched_idx]))
        else:
            unmatched_r2.append(r2)

    unmatched_r3 = [r3 for idx, r3 in enumerate(r3_list) if idx not in used_r3]
    return pairs, unmatched_r2, unmatched_r3


def extract_report2_changes(
    r2_rows: list[dict[str, Any]],
    r3_rows: list[dict[str, Any]],
    ins_index: PolicyInsuredIndex,
) -> Report2Edits:
    """Compare Report 2 against Report 3 and extract safe edits vs manual-review flags."""
    edits = Report2Edits()

    r2_by_pol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    r3_by_pol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in r2_rows:
        r2_by_pol[row['_pol']].append(row)
    for row in r3_rows:
        r3_by_pol[row['_pol']].append(row)

    for pol_norm in sorted(set(r2_by_pol) | set(r3_by_pol)):
        r2_list = r2_by_pol.get(pol_norm, [])
        r3_list = r3_by_pol.get(pol_norm, [])
        pairs, unmatched_r2, unmatched_r3 = _pair_policy_rows(r2_list, r3_list)
        sample_pol = clean_str((r2_list or r3_list)[0].get('Policy Number'))

        # 1. Removed rows in Report 2 (present in R3, absent in R2)
        for rem in unmatched_r3:
            rem_digits = rem['_digits']
            rem_words = name_word_counter(rem.get('Client Name'), rem.get('Client Surname'))
            survivor_same = any(
                s['_digits']
                and len(rem_words) >= 2
                and rem_words == name_word_counter(s.get('Client Name'), s.get('Client Surname'))
                for s in r2_list
            )
            if not rem_digits and survivor_same:
                edits.duplicate_removals.append(DuplicateRemovalSpec(
                    pol_norm=pol_norm,
                    policy_number=sample_pol,
                    relationship=clean_str(rem.get('Relationship Type')),
                    first_name=clean_str(rem.get('Client Name')),
                    last_name=clean_str(rem.get('Client Surname')),
                    id_number='',
                    r3_row=rem['_row'],
                    reason='Blank-ID duplicate dependent removed in Report 2 (matching ID-bearing record remains)',
                ))
            else:
                edits.manual_reviews.append({
                    'category': 'R2_ROW_REMOVED',
                    'policy_number': sample_pol,
                    'relationship': clean_str(rem.get('Relationship Type')),
                    'r3_value': f"{clean_str(rem.get('Client Name'))} {clean_str(rem.get('Client Surname'))} ({clean_str(rem.get('ID Number'))})",
                    'p12_value': '',
                    'r2_value': 'Removed in Report 2',
                    'note': 'Row exists in Report 3 but missing in Report 2 (not a blank-ID exact duplicate)',
                    'recommended_action': 'Verify whether dependent should be removed in Legacy Core.',
                })

        for added in unmatched_r2:
            edits.manual_reviews.append({
                'category': 'R2_ROW_ADDED',
                'policy_number': sample_pol,
                'relationship': clean_str(added.get('Relationship Type')),
                'r3_value': '',
                'p12_value': '',
                'r2_value': f"{clean_str(added.get('Client Name'))} {clean_str(added.get('Client Surname'))} ({clean_str(added.get('ID Number'))})",
                'note': f"Row {added['_row']} in Report 2 not paired to Report 3",
                'recommended_action': 'Review Report 2 row addition/edit manually.',
            })

        # 2. Paired row inspections: Plan, Relationship, Notes, Name Conflicts
        plan_changes_for_pol: list[tuple[str, str, str, int]] = []
        for r2, r3 in pairs:
            r2_pol = clean_str(r2.get('Policy Number'))
            r2_rel = clean_str(r2.get('Relationship Type'))
            r3_rel = clean_str(r3.get('Relationship Type'))
            r2_plan = clean_str(r2.get('Plan'))
            r3_plan = clean_str(r3.get('Plan'))
            r2_note = clean_str(r2.get('Passport No'))
            r2_fn, r2_sn = clean_str(r2.get('Client Name')), clean_str(r2.get('Client Surname'))
            r3_fn, r3_sn = clean_str(r3.get('Client Name')), clean_str(r3.get('Client Surname'))
            id_num = clean_str(r3.get('ID Number') or r2.get('ID Number'))

            # Relationship edits
            if r2_rel and r3_rel and r2_rel.lower() != r3_rel.lower():
                edits.relationship_changes.append(RelationshipChangeSpec(
                    pol_norm=pol_norm,
                    policy_number=r2_pol,
                    first_name=r3_fn,
                    last_name=r3_sn,
                    id_number=id_num,
                    old_relationship=r3_rel,
                    new_relationship=r2_rel,
                    r2_row=r2['_row'],
                ))

            # Plan edits & deceased flag
            if r2_plan != r3_plan:
                if 'deceased' in r2_plan.lower():
                    edits.manual_reviews.append({
                        'category': 'DECEASED_FLAG',
                        'policy_number': r2_pol,
                        'relationship': r2_rel,
                        'r3_value': f"{r3_fn} {r3_sn} | Plan: {r3_plan}",
                        'p12_value': '',
                        'r2_value': f"Plan={r2_plan}",
                        'note': f"Report 2 row {r2['_row']} marks member as deceased",
                        'recommended_action': 'Verify death / claim or cancel policy explicitly.',
                    })
                else:
                    plan_changes_for_pol.append((r3_plan, r2_plan, resolve_plan_alias(r2_plan), r2['_row']))

            # Passport No duplicate note
            if r2_note and ('dupplicat' in r2_note.lower() or 'duplicat' in r2_note.lower()):
                edits.manual_reviews.append({
                    'category': 'R2_DUPLICATE_NOTE',
                    'policy_number': r2_pol,
                    'relationship': r2_rel,
                    'r3_value': f"{r3_fn} {r3_sn} (ID: {id_num})",
                    'p12_value': '',
                    'r2_value': f"{r2_fn} {r2_sn} | Note: {r2_note}",
                    'note': f"Report 2 row {r2['_row']} flagged '{r2_note}'",
                    'recommended_action': 'Verify whether two rows with different DOBs are separate twins or a duplicate.',
                })

            # Name edit conflict check vs Policy 12
            if norm_name(r2_fn) != norm_name(r3_fn) or norm_name(r2_sn) != norm_name(r3_sn):
                p12_match = match_person_to_policy12(r2_pol, r3_fn, r3_sn, id_num, ins_index)
                if p12_match.ins_first or p12_match.ins_last:
                    p12_fn_norm = norm_name(p12_match.ins_first)
                    p12_sn_norm = norm_name(p12_match.ins_last)
                    if norm_name(r2_fn) != p12_fn_norm or norm_name(r2_sn) != p12_sn_norm:
                        edits.manual_reviews.append({
                            'category': 'R2_NAME_CONFLICT',
                            'policy_number': r2_pol,
                            'relationship': r2_rel,
                            'r3_value': f"{r3_fn} | {r3_sn} (ID: {id_num})",
                            'p12_value': f"{p12_match.ins_first} | {p12_match.ins_last}",
                            'r2_value': f"{r2_fn} | {r2_sn}" + (f" (Note: {r2_note})" if r2_note else ''),
                            'note': f"Report 2 row {r2['_row']} name edit differs from authoritative Policy 12",
                            'recommended_action': 'Policy 12 kept as authoritative; review spelling/reversal manually if needed.',
                        })

        if plan_changes_for_pol:
            # Group unique target plans per policy (expected 1 per policy)
            by_target: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
            for old_p, raw_new_p, canon_p, rnum in plan_changes_for_pol:
                by_target[canon_p].append((old_p, raw_new_p, rnum))
            for canon_p, items in by_target.items():
                edits.plan_changes.append(PlanChangeSpec(
                    pol_norm=pol_norm,
                    policy_number=sample_pol,
                    old_plan=items[0][0],
                    raw_new_plan=items[0][1],
                    canonical_plan=canon_p,
                    r2_rows=[x[2] for x in items],
                ))

    return edits


# ---------------------------------------------------------------------------
# Offline Report Builder & Excel Audit Workbook Writer
# ---------------------------------------------------------------------------

def build_offline_reconciliation(
    ins_index: PolicyInsuredIndex,
    r2_rows: list[dict[str, Any]],
    r3_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run full reconciliation logic in-memory across the three Excel files without DB access."""
    r2_edits = extract_report2_changes(r2_rows, r3_rows, ins_index)

    auto_fixes: list[dict[str, Any]] = []
    exceptions: list[dict[str, Any]] = list(r2_edits.manual_reviews)
    main_dep_audit: list[dict[str, Any]] = list(ins_index.removed_main_as_dep) + list(ins_index.kept_distinct_id_audit)

    # Index Report 2 actions by policy for annotating Cleaned_All_Members_Report
    plan_by_pol = {pc.pol_norm: pc for pc in r2_edits.plan_changes}
    rel_by_key: dict[tuple[str, str], RelationshipChangeSpec] = {}
    for rc in r2_edits.relationship_changes:
        rel_by_key[(rc.pol_norm, norm_id_13(rc.id_number) or '|'.join(sorted(name_token_set(rc.first_name, rc.last_name))))] = rc
        auto_fixes.append({
            'action': 'CHANGE_RELATIONSHIP',
            'policy_number': rc.policy_number,
            'relationship': rc.old_relationship,
            'id_number': rc.id_number,
            'old_value': rc.old_relationship,
            'new_value': rc.new_relationship,
            'source': f"Report 2 row {rc.r2_row} ({rc.first_name} {rc.last_name})",
            'status': 'PLANNED_OFFLINE',
        })
    for pc in r2_edits.plan_changes:
        auto_fixes.append({
            'action': 'CHANGE_PLAN',
            'policy_number': pc.policy_number,
            'relationship': 'Policy',
            'id_number': '',
            'old_value': pc.old_plan,
            'new_value': pc.canonical_plan,
            'source': f"Report 2 rows {pc.r2_rows} (raw: {pc.raw_new_plan})",
            'status': 'PLANNED_OFFLINE',
        })
    dup_remove_rows: set[int] = set()
    for dr in r2_edits.duplicate_removals:
        dup_remove_rows.add(dr.r3_row)
        auto_fixes.append({
            'action': 'REMOVE_R2_DUPLICATE_DEPENDENT',
            'policy_number': dr.policy_number,
            'relationship': dr.relationship,
            'id_number': dr.id_number,
            'old_value': f"{dr.first_name} {dr.last_name}",
            'new_value': 'REMOVED',
            'source': dr.reason,
            'status': 'PLANNED_OFFLINE',
        })

    # Inspect R3 rows for main-member-as-dependent and name matching
    r3_by_pol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in r3_rows:
        r3_by_pol[row['_pol']].append(row)

    r3_main_as_dep_rows: set[int] = set()
    for pol_norm, pol_rows in r3_by_pol.items():
        mains = [x for x in pol_rows if clean_str(x.get('Relationship Type')).lower() in MAIN_ROLE_LABELS]
        for dep in pol_rows:
            if clean_str(dep.get('Relationship Type')).lower() in MAIN_ROLE_LABELS:
                continue
            for m in mains:
                same, reason = is_same_person_as_main(
                    m.get('Client Name'), m.get('Client Surname'), m.get('ID Number'), m.get('Date Of Birth'),
                    dep.get('Client Name'), dep.get('Client Surname'), dep.get('ID Number'), dep.get('Date Of Birth'),
                )
                if same:
                    r3_main_as_dep_rows.add(dep['_row'])
                    audit_rec = {
                        'source': 'Report 3',
                        'policy_number': clean_str(dep.get('Policy Number')),
                        'pol_norm': pol_norm,
                        'excel_row': dep['_row'],
                        'relationship': clean_str(dep.get('Relationship Type')),
                        'first_name': clean_str(dep.get('Client Name')),
                        'last_name': clean_str(dep.get('Client Surname')),
                        'id_number': clean_str(dep.get('ID Number')),
                        'dob': clean_str(dep.get('Date Of Birth')),
                        'action': 'REMOVE_MAIN_AS_DEPENDENT',
                        'reason': reason,
                    }
                    main_dep_audit.append(audit_rec)
                    auto_fixes.append({
                        'action': 'REMOVE_MAIN_AS_DEPENDENT',
                        'policy_number': clean_str(dep.get('Policy Number')),
                        'relationship': clean_str(dep.get('Relationship Type')),
                        'id_number': clean_str(dep.get('ID Number')),
                        'old_value': f"{clean_str(dep.get('Client Name'))} {clean_str(dep.get('Client Surname'))}",
                        'new_value': 'REMOVED',
                        'source': f"Report 3 same as Main Member ({reason})",
                        'status': 'PLANNED_OFFLINE',
                    })
                    break
                elif reason == 'distinct_full_ids_keep':
                    m_set = name_token_set(m.get('Client Name'), m.get('Client Surname'))
                    d_set = name_token_set(dep.get('Client Name'), dep.get('Client Surname'))
                    if m_set and m_set == d_set:
                        main_dep_audit.append({
                            'source': 'Report 3',
                            'policy_number': clean_str(dep.get('Policy Number')),
                            'pol_norm': pol_norm,
                            'excel_row': dep['_row'],
                            'relationship': clean_str(dep.get('Relationship Type')),
                            'first_name': clean_str(dep.get('Client Name')),
                            'last_name': clean_str(dep.get('Client Surname')),
                            'id_number': clean_str(dep.get('ID Number')),
                            'dob': clean_str(dep.get('Date Of Birth')),
                            'action': 'KEPT_DISTINCT_ID',
                            'reason': 'distinct_full_ids_keep',
                        })

    cleaned_rows: list[dict[str, Any]] = []
    match_counts = Counter()

    for row in r3_rows:
        if row['_row'] in r3_main_as_dep_rows or row['_row'] in dup_remove_rows:
            continue

        pol_num = clean_str(row.get('Policy Number'))
        pol_key = row['_pol']
        rel = clean_str(row.get('Relationship Type'))
        fn = clean_str(row.get('Client Name'))
        sn = clean_str(row.get('Client Surname'))
        id_num = clean_str(row.get('ID Number'))
        is_main = rel.lower() in MAIN_ROLE_LABELS

        res = match_person_to_policy12(pol_num, fn, sn, id_num, ins_index)
        match_counts[res.status] += 1

        actions_taken: list[str] = []
        notes_list: list[str] = []

        out_row = {h: row.get(h) for h in REPORT_HEADERS}
        if res.is_swap:
            out_row['Client Name'] = res.target_first
            out_row['Client Surname'] = res.target_last
            action_name = 'SWAP_MAIN_NAME' if is_main else 'SWAP_DEPENDENT_NAME'
            actions_taken.append(action_name)
            notes_list.append(res.note)
            auto_fixes.append({
                'action': action_name,
                'policy_number': pol_num,
                'relationship': rel,
                'id_number': id_num,
                'old_value': f"{fn} | {sn}",
                'new_value': f"{res.target_first} | {res.target_last}",
                'source': f"Policy 12 ({res.status})",
                'status': 'PLANNED_OFFLINE',
            })
        elif res.needs_review:
            actions_taken.append(res.status)
            notes_list.append(res.note)
            exceptions.append({
                'category': res.status,
                'policy_number': pol_num,
                'relationship': rel,
                'r3_value': f"{fn} | {sn} (ID: {id_num})",
                'p12_value': (
                    f"{res.ins_first} | {res.ins_last} (ID: {res.ins_id}, Pol: {res.ins_policy})"
                    if (res.ins_first or res.ins_last)
                    else '; '.join(res.candidates)
                ),
                'r2_value': '',
                'note': res.note,
                'recommended_action': 'Verify member identity & spelling manually before updating Legacy Core.',
            })

        # Apply Report 2 relationship change on cleaned row
        rel_key = (pol_key, norm_id_13(id_num) or '|'.join(sorted(name_token_set(fn, sn))))
        if rel_key in rel_by_key and not is_main:
            rc = rel_by_key[rel_key]
            out_row['Relationship Type'] = rc.new_relationship
            actions_taken.append('CHANGE_RELATIONSHIP')
            notes_list.append(f"R2 rel: {rc.old_relationship} -> {rc.new_relationship}")

        # Apply Report 2 plan change on cleaned row
        if pol_key in plan_by_pol:
            pc = plan_by_pol[pol_key]
            out_row['Plan'] = pc.canonical_plan
            actions_taken.append('CHANGE_PLAN')
            notes_list.append(f"R2 plan: {pc.old_plan} -> {pc.canonical_plan}")

        out_row['Reconciliation_Action'] = ', '.join(actions_taken) if actions_taken else 'UNCHANGED'
        out_row['Reconciliation_Notes'] = ' | '.join(n for n in notes_list if n)
        cleaned_rows.append(out_row)

    summary = {
        'mode': 'OFFLINE_PREVIEW',
        'policy_insured_raw_rows': ins_index.raw_total_rows,
        'policy_insured_clean_rows': len(ins_index.all_clean_rows),
        'policy_insured_removed_main_as_dep': len(ins_index.removed_main_as_dep),
        'report3_rows': len(r3_rows),
        'report2_rows': len(r2_rows),
        'cleaned_report_rows': len(cleaned_rows),
        'auto_fixes_total': len(auto_fixes),
        'manual_reviews_total': len(exceptions),
        'match_counts': dict(match_counts),
        'action_counts': dict(Counter(x['action'] for x in auto_fixes)),
        'review_counts': dict(Counter(x['category'] for x in exceptions)),
    }

    return {
        'summary': summary,
        'auto_fixes': auto_fixes,
        'manual_reviews': exceptions,
        'main_dep_audit': main_dep_audit,
        'cleaned_rows': cleaned_rows,
    }


def _style_header_row(ws, row_idx: int, num_cols: int) -> None:
    fill = PatternFill(fill_type='solid', fgColor='1F4E78')
    font = Font(bold=True, color='FFFFFF')
    for c in range(1, num_cols + 1):
        cell = ws.cell(row=row_idx, column=c)
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(vertical='center', wrap_text=True)


def _auto_fit_columns(ws, start_row: int, max_width: int = 44) -> None:
    for col in range(1, ws.max_column + 1):
        letter = get_column_letter(col)
        longest = 10
        for r in range(start_row, ws.max_row + 1):
            val = ws.cell(r, col).value
            if val is not None:
                longest = max(longest, len(str(val)))
        ws.column_dimensions[letter].width = min(longest + 3, max_width)


def write_reconciliation_workbook(output_path: str | Path, report_data: dict[str, Any]) -> Path:
    """Write the 5-tab Excel reconciliation audit and preview workbook."""
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()
    summary = report_data['summary']

    # 1. Summary
    ws_sum = wb.active
    ws_sum.title = 'Summary'
    ws_sum.append(['Metric', 'Value'])
    _style_header_row(ws_sum, 1, 2)
    ws_sum.append(['Generated At', datetime.now().strftime('%Y-%m-%d %H:%M:%S')])
    ws_sum.append(['Execution Mode', summary.get('mode', '')])
    for key in (
        'scheme_name',
        'policy_insured_raw_rows',
        'policy_insured_clean_rows',
        'policy_insured_removed_main_as_dep',
        'report3_rows',
        'report2_rows',
        'cleaned_report_rows',
        'db_policies_processed',
        'auto_fixes_total',
        'manual_reviews_total',
    ):
        if key in summary:
            ws_sum.append([key, summary[key]])

    ws_sum.append([])
    ws_sum.append(['Action Breakdown', 'Count'])
    _style_header_row(ws_sum, ws_sum.max_row, 2)
    for k, v in sorted(summary.get('action_counts', {}).items()):
        ws_sum.append([k, v])

    ws_sum.append([])
    ws_sum.append(['Match Status Breakdown', 'Count'])
    _style_header_row(ws_sum, ws_sum.max_row, 2)
    for k, v in sorted(summary.get('match_counts', {}).items()):
        ws_sum.append([k, v])

    ws_sum.append([])
    ws_sum.append(['Manual Review Breakdown', 'Count'])
    _style_header_row(ws_sum, ws_sum.max_row, 2)
    for k, v in sorted(summary.get('review_counts', {}).items()):
        ws_sum.append([k, v])
    _auto_fit_columns(ws_sum, 1)

    # 2. Auto_Fixes
    ws_fix = wb.create_sheet('Auto_Fixes')
    fix_headers = ['Action', 'Policy Number', 'Relationship / Target', 'ID Number', 'Old Value', 'New Value', 'Source / Reason', 'Status']
    ws_fix.append(fix_headers)
    _style_header_row(ws_fix, 1, len(fix_headers))
    for item in report_data.get('auto_fixes', []):
        ws_fix.append([
            item.get('action', ''),
            item.get('policy_number', ''),
            item.get('relationship', ''),
            item.get('id_number', ''),
            item.get('old_value', ''),
            item.get('new_value', ''),
            item.get('source', ''),
            item.get('status', ''),
        ])
    ws_fix.freeze_panes = 'A2'
    _auto_fit_columns(ws_fix, 1)

    # 3. Manual_Review_Exceptions
    ws_rev = wb.create_sheet('Manual_Review_Exceptions')
    rev_headers = ['Category', 'Policy Number', 'Relationship', 'Report 3 / DB Value', 'Policy 12 Value / Candidates', 'Report 2 Value', 'Note', 'Recommended Action']
    ws_rev.append(rev_headers)
    _style_header_row(ws_rev, 1, len(rev_headers))
    for item in report_data.get('manual_reviews', []):
        ws_rev.append([
            item.get('category', ''),
            item.get('policy_number', ''),
            item.get('relationship', ''),
            item.get('r3_value', ''),
            item.get('p12_value', ''),
            item.get('r2_value', ''),
            item.get('note', ''),
            item.get('recommended_action', ''),
        ])
    ws_rev.freeze_panes = 'A2'
    _auto_fit_columns(ws_rev, 1)

    # 4. Main_As_Dependent_Audit
    ws_dup = wb.create_sheet('Main_As_Dependent_Audit')
    dup_headers = ['Source', 'Policy Number', 'Normalized Policy', 'Row / PK', 'Relationship', 'First Name', 'Last Name', 'ID Number', 'DOB', 'Action', 'Reason']
    ws_dup.append(dup_headers)
    _style_header_row(ws_dup, 1, len(dup_headers))
    for item in report_data.get('main_dep_audit', []):
        ws_dup.append([
            item.get('source', ''),
            item.get('policy_number', ''),
            item.get('pol_norm', ''),
            item.get('excel_row', item.get('pk', '')),
            item.get('relationship', ''),
            item.get('first_name', ''),
            item.get('last_name', ''),
            item.get('id_number', ''),
            item.get('dob', ''),
            item.get('action', ''),
            item.get('reason', ''),
        ])
    ws_dup.freeze_panes = 'A2'
    _auto_fit_columns(ws_dup, 1)

    # 5. Cleaned_All_Members_Report
    ws_clean = wb.create_sheet('Cleaned_All_Members_Report')
    clean_headers = REPORT_HEADERS + ['Reconciliation_Action', 'Reconciliation_Notes']
    ws_clean.append(clean_headers)
    _style_header_row(ws_clean, 1, len(clean_headers))
    for item in report_data.get('cleaned_rows', []):
        ws_clean.append([item.get(h, '') for h in clean_headers])
    ws_clean.freeze_panes = 'A2'
    _auto_fit_columns(ws_clean, 1, max_width=36)

    wb.save(out_path)
    return out_path
