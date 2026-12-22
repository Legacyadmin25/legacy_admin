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
import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Q, prefetch_related_objects
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from branches.models import Branch
from config.permissions import (
    can_use_ai_branch_import,
    filter_by_user_scope,
    get_user_branches,
)
from import_data.models import BranchAIImportBatch, BranchAIImportRow, ImportLog
from import_data.services_privacy import scrub_committed_batch_pii
from members.models import Dependent, Member, Policy, format_person_name
from members.services_policy_pricing import (
    attach_prefetched_plan_tiers,
    calculate_age,
    plan_includes_extended_members,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from members.utils_public_enrollment import extract_dob_from_id, extract_gender_from_id
from reports.services import luhn_sa_id_valid, normalize_relationship, validate_insured_life
from schemes.models import Plan, Scheme, SchemeSubBranch
from schemes.services_plan_catalog import resolve_plan_by_code
from settings_app.models import AISettings
from settings_app.utils.ai_providers import (
    ai_extract_schedule_from_unstructured,
    ai_map_branch_columns,
    get_active_ai_config,
)
from utils.easypay import generate_easypay_number_for_policy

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


_EXCEL_PREFIX_RE = re.compile(r"^['‘’`\"=\ufeff\u200b]+")
_ID_NOISE_RE = re.compile(r"[\s\-_'`‘’\"\u00a0\u200b\ufeff]+")


def _clean_cell(val):
    if val is None:
        return ''
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    s = str(val).replace('\ufeff', '').replace('\u200b', '').strip()
    s = _EXCEL_PREFIX_RE.sub('', s).strip()
    if s.endswith('.0') and s[:-2].isdigit():
        s = s[:-2]
    return s


def _clean_sa_id(value):
    """Clean Excel apostrophes, spaces, dashes, scientific notation, and restore valid leading zeros."""
    raw = _clean_cell(value)
    if not raw:
        return ''
    cleaned = _ID_NOISE_RE.sub('', raw)
    if re.fullmatch(r'\d+(?:\.\d+)?[eE]\+\d+', cleaned):
        try:
            cleaned = f'{Decimal(cleaned):.0f}'
        except (InvalidOperation, ValueError):
            pass
    if cleaned.isdigit():
        if len(cleaned) == 12:
            candidate = '0' + cleaned
            if extract_dob_from_id(candidate) and luhn_sa_id_valid(candidate):
                return candidate
        elif 10 <= len(cleaned) <= 11:
            candidate = cleaned.zfill(13)
            if (
                extract_dob_from_id(candidate)
                and luhn_sa_id_valid(candidate)
                and candidate[10] in ('0', '1')
                and candidate[11] in ('8', '9')
            ):
                return candidate
    return cleaned


def _clean_phone(value):
    """Clean Excel apostrophes/formatting from phone numbers and restore missing leading zero on 9-digit SA mobile numbers."""
    raw = _clean_cell(value)
    if not raw:
        return ''
    cleaned = re.sub(r"[\s\-_'`‘’\"()\u00a0\u200b\ufeff]+", '', raw)
    if len(cleaned) == 9 and cleaned.isdigit() and cleaned[0] in ('6', '7', '8'):
        return '0' + cleaned
    return cleaned


def _clean_policy_no(value):
    """Strip Excel apostrophes and whitespace from policy numbers."""
    raw = _clean_cell(value)
    return raw.strip("'‘’`\" ").strip()


def _normalize_plan_text(text):
    """Normalize currency/thousands (R10 000 / 10k -> 10000) and punctuation for plan matching."""
    low = str(text or '').lower().strip()
    if not low:
        return ''
    low = re.sub(r'\br\s*(\d{1,3})\s+(\d{3})\b', r'\1\2', low)
    low = re.sub(r'\b(\d{1,3})[, ](\d{3})\b', r'\1\2', low)
    low = re.sub(r'\br\s*(\d+)\b', r'\1', low)
    low = re.sub(r'\b(\d+(?:\.\d+)?)\s*k\b', lambda m: str(int(float(m.group(1)) * 1000)), low)
    low = re.sub(r'[^a-z0-9]+', ' ', low)
    return re.sub(r'\s+', ' ', low).strip()


def _extract_plan_hints(text):
    """Extract structured attributes (cover amount, family category, underwriter, age band) from plan text."""
    raw = str(text or '').strip()
    norm = _normalize_plan_text(raw)

    age_band = None
    age_match = re.search(r'\((\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\)', raw, flags=re.IGNORECASE)
    if age_match:
        age_band = (int(age_match.group(1)), int(age_match.group(2)))

    cover = None
    for tok in re.findall(r'\b\d{4,6}\b', norm):
        val = int(tok)
        if 1000 <= val <= 250000 and val % 500 == 0:
            cover = Decimal(val)
            break

    family_type = ''
    raw_no_age = re.sub(r'\(\s*\d{1,2}\s*(?:-|–|to)\s*\d{1,2}\s*\)', ' ', raw.lower(), flags=re.IGNORECASE)
    norm_no_age = _normalize_plan_text(raw_no_age)
    plus_match = re.search(r'member\s*\+\s*(\d+)', raw_no_age)
    if not plus_match and 'single member' not in norm_no_age:
        m_num = re.search(r'\bmember\s+(\d{1,2})\b', norm_no_age)
        if m_num and int(m_num.group(1)) <= 16:
            plus_match = m_num
    if plus_match:
        family_type = f'member_{plus_match.group(1)}'
    elif 'single parent' in norm_no_age or 'children' in norm_no_age:
        family_type = 'single_parent'
    elif 'spouse' in norm_no_age:
        family_type = 'spouse'
    elif 'family' in norm_no_age:
        family_type = 'family'
    elif 'single' in norm_no_age:
        family_type = 'single'

    underwriter = ''
    for key, label in (
        ('clientele', 'clientele'),
        ('cnt', 'clientele'),
        ('rma', 'rma'),
        ('rand mutual', 'rma'),
        ('hollard', 'hollard'),
        ('guardrisk', 'guardrisk'),
        ('sanlam', 'sanlam'),
    ):
        if key in norm:
            underwriter = label
            break

    return {
        'norm': norm,
        'cover': cover,
        'age_band': age_band,
        'family_type': family_type,
        'underwriter': underwriter,
    }


def _get_live_branch_plans(branch, default_scheme=None):
    """
    Return ordered live plans for the target scheme (when `default_scheme` is given,
    ONLY that scheme's active non-master plans are returned; otherwise all live plans
    across the branch), plus lowercase name and uppercase code dicts.
    """
    if default_scheme is not None:
        base_qs = Plan.objects.filter(
            scheme=default_scheme,
            is_active=True,
            is_master_template=False,
        ).select_related('scheme').order_by('name')
        branch_plans = list(base_qs)
        if not branch_plans:
            branch_plans = list(
                Plan.objects.filter(scheme=default_scheme, is_active=True)
                .select_related('scheme')
                .order_by('name')
            )
    else:
        branch_plans = list(
            Plan.objects.filter(
                scheme__branch=branch,
                is_active=True,
                is_master_template=False,
            ).select_related('scheme').order_by('scheme__name', 'name')
        )
        if not branch_plans:
            branch_plans = list(
                Plan.objects.filter(scheme__branch=branch, is_active=True)
                .select_related('scheme')
                .order_by('scheme__name', 'name')
            )

    plans_by_lower = {}
    plans_by_code = {}
    for p in branch_plans:
        plans_by_lower.setdefault(p.name.strip().lower(), p)
        if p.template_code:
            plans_by_code.setdefault(p.template_code.strip().upper(), p)

    return branch_plans, plans_by_lower, plans_by_code


def _resolve_batch_target_scheme(batch):
    """Return `batch.default_scheme` or a single matching Scheme detected from staged batch rows."""
    if getattr(batch, 'default_scheme_id', None):
        return batch.default_scheme
    distinct_names = [
        (name or '').strip()
        for name in batch.rows.exclude(scheme_name='').values_list('scheme_name', flat=True).distinct()
        if (name or '').strip()
    ]
    if len(distinct_names) == 1:
        return Scheme.objects.filter(branch=batch.branch, name__iexact=distinct_names[0]).first()
    return None


def _parse_date_str(value):
    raw = _clean_cell(value)
    if not raw:
        return None
    cleaned = re.split(r'[T ]\d{2}:\d{2}:\d{2}', raw, maxsplit=1)[0].strip()
    for fmt in (
        '%Y-%m-%d',
        '%d/%m/%Y',
        '%Y/%m/%d',
        '%d-%m-%Y',
        '%d.%m.%Y',
        '%Y%m%d',
        '%d %b %Y',
        '%d %B %Y',
        '%d-%b-%Y',
        '%d-%b-%y',
        '%m/%d/%Y',
        '%b %d, %Y',
    ):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    if len(cleaned) >= 6 and any(ch in cleaned for ch in ('/', '-', '.', ' ')):
        try:
            from dateutil import parser as dateutil_parser
            return dateutil_parser.parse(cleaned, dayfirst=True).date()
        except Exception:
            pass
    return None


def _extract_dob_from_partial_id(id_number):
    """Extract DOB from at least 6 leading YYMMDD digits when a full 13-digit SA ID is unavailable."""
    raw = re.sub(r'\D', '', str(id_number or '').strip())
    if len(raw) < 6:
        return None
    yy = int(raw[:2])
    mm = int(raw[2:4])
    dd = int(raw[4:6])
    cur_yy = timezone.now().date().year % 100
    full_year = (2000 + yy) if yy <= cur_yy else (1900 + yy)
    try:
        parsed = date(full_year, mm, dd)
        if parsed <= timezone.now().date():
            return parsed
    except ValueError:
        return None
    return None


def _classify_staging_relationship(raw_rel, dob_obj=None, id_number=''):
    """
    Classify staged row relationship:
      - Main member & Spouse stay explicit
      - Explicit Child / Extended stay Child / Extended Family
      - Generic 'Dependent' rows classify by age: <= 21 -> Child, > 21 -> Extended Family
    """
    norm = normalize_relationship(raw_rel or '')
    low = norm.lower().strip()
    if low.startswith('main'):
        return 'Main member'
    if 'spouse' in low or 'partner' in low:
        return 'Spouse'
    if low == 'child':
        return 'Child'
    if low in ('extended', 'extended family', 'extended child', 'adult') or 'extend' in low:
        return 'Extended Family'

    eff_dob = dob_obj or _extract_dob_from_partial_id(id_number)
    age = calculate_age(eff_dob)
    if age is not None and age <= 21:
        return 'Child'
    return 'Extended Family'


def _parse_decimal_opt(value, max_digits=10):
    raw = str(value or '').replace('R', '').replace(',', '').replace(' ', '').replace('\xa0', '').strip()
    if not raw:
        return None
    try:
        val = Decimal(raw)
        limit = Decimal(10) ** max(1, int(max_digits) - 2)
        if not val.is_finite() or abs(val) >= limit:
            return None
        return val
    except (InvalidOperation, ValueError):
        return None


def _parse_cover_amount(value, max_digits=12):
    """
    Parse a funeral cover amount cell, handling:
      - Standard numbers & currency strings: '50000', 'R50 000', 'R50,000', '50\xa0000'
      - Dot thousands separators: '50.000', '30.000' -> 50000, 30000
      - 'k'/'K' suffixes: '50k', 'R30K' -> 50000, 30000
      - Shorthand thousands in cover columns: '50' -> 50000, '30' -> 30000 (when 1 <= val <= 250)
    """
    raw = str(value or '').replace('R', '').replace('r', '').replace(' ', '').replace('\xa0', '').strip()
    if not raw:
        return None

    multiplier = Decimal('1')
    if raw.lower().endswith('k'):
        raw = raw[:-1].strip()
        multiplier = Decimal('1000')
    elif re.fullmatch(r'\d{1,3}(?:\.\d{3})+', raw):
        raw = raw.replace('.', '')
    else:
        raw = raw.replace(',', '')

    if not raw:
        return None
    try:
        val = Decimal(raw) * multiplier
    except (InvalidOperation, ValueError):
        return None
    if not val.is_finite() or val < 0:
        return None
    if multiplier == Decimal('1') and Decimal('1') <= val <= Decimal('250'):
        val = val * Decimal('1000')
    limit = Decimal(10) ** max(1, int(max_digits) - 2)
    if abs(val) >= limit:
        return None
    return val.quantize(Decimal('0.01'))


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


def _fuzzy_match_plan(
    plan_name,
    plans_by_lower,
    plan_keys,
    plan_code='',
    plans_by_code=None,
    branch=None,
    member_age=None,
    cover_amount=None,
    candidate_plans=None,
    match_cache=None,
    preferred_underwriter='',
):
    """
    Match a policy row against existing Plans:
      1. Exact Plan Code (`template_code`) in the branch or central catalog
      2. Exact Plan Code entered directly into the `plan_name` cell
      3. Exact Plan Name (case-insensitive) or normalized plan text match
      4. Structured score match (Cover + Plan Family + Underwriter + Member Age)
      5. Fuzzy normalized Plan Name (rapidfuzz / difflib)
    """
    code_lookup = plans_by_code or {}
    clean_code = (plan_code or '').strip().upper()
    raw = (plan_name or '').strip()
    pref_uw = (preferred_underwriter or '').strip().lower()

    cache_key = None
    if match_cache is not None:
        cache_key = (
            clean_code,
            raw.lower(),
            member_age,
            str(cover_amount) if cover_amount is not None else '',
            pref_uw,
        )
        if cache_key in match_cache:
            return match_cache[cache_key]

    def _memo(result):
        if match_cache is not None and cache_key is not None:
            match_cache[cache_key] = result
        return result

    if clean_code:
        if clean_code in code_lookup:
            return _memo(code_lookup[clean_code])
        branch_id = getattr(branch, 'pk', None)
        central_cache = match_cache.setdefault('__central_code_cache__', {}) if match_cache is not None else None
        if central_cache is not None and (clean_code, branch_id) in central_cache:
            central = central_cache[(clean_code, branch_id)]
        else:
            central = resolve_plan_by_code(clean_code, branch=branch, prefer_master=False)
            if central_cache is not None:
                central_cache[(clean_code, branch_id)] = central
        if central:
            return _memo(central)

    if not raw and cover_amount is None:
        return _memo(None)
    if raw:
        raw_upper = raw.upper()
        if raw_upper in code_lookup:
            return _memo(code_lookup[raw_upper])

        raw_lower = raw.lower()
        if raw_lower in plans_by_lower:
            exact_cand = plans_by_lower[raw_lower]
            exact_cov = Decimal(exact_cand.main_cover or 0).quantize(Decimal('1'))
            cov_ok = (
                cover_amount is None
                or exact_cov == Decimal(cover_amount).quantize(Decimal('1'))
            )
            age_ok = (
                member_age is None
                or (exact_cand.main_age_from <= member_age <= exact_cand.main_age_to)
            )
            uw_ok = (
                not pref_uw
                or _extract_plan_hints(f"{exact_cand.plan_type_group} {exact_cand.name} {exact_cand.underwriter}")['underwriter'] == pref_uw
            )
            if cov_ok and age_ok and uw_ok:
                return _memo(exact_cand)

    norm_entry = match_cache.get('__norm_map__') if match_cache is not None else None
    if norm_entry is not None:
        norm_map, norm_keys, plans_pool = norm_entry
    else:
        plans_pool = list(candidate_plans) if candidate_plans is not None else list(plans_by_lower.values())
        norm_map = {}
        for p in plans_pool:
            nkey = getattr(p, '_cached_norm_name', None)
            if nkey is None:
                nkey = _normalize_plan_text(p.name)
                p._cached_norm_name = nkey
            if getattr(p, '_cached_plan_hints', None) is None:
                p._cached_plan_hints = _extract_plan_hints(f"{p.plan_type_group} {p.name} {p.underwriter}")
            if getattr(p, '_cached_cover_int', None) is None:
                p._cached_cover_int = Decimal(p.main_cover or 0).quantize(Decimal('1'))
            if nkey:
                norm_map.setdefault(nkey, p)
        norm_keys = list(norm_map.keys())
        if match_cache is not None:
            match_cache['__norm_map__'] = (norm_map, norm_keys, plans_pool)

    raw_hints = _extract_plan_hints(raw)
    if raw_hints['norm'] and raw_hints['norm'] in norm_map:
        norm_cand = norm_map[raw_hints['norm']]
        norm_cov = getattr(norm_cand, '_cached_cover_int', Decimal(norm_cand.main_cover or 0).quantize(Decimal('1')))
        cov_ok = cover_amount is None or norm_cov == Decimal(cover_amount).quantize(Decimal('1'))
        age_ok = member_age is None or (norm_cand.main_age_from <= member_age <= norm_cand.main_age_to)
        uw_ok = (
            not pref_uw
            or _extract_plan_hints(f"{norm_cand.plan_type_group} {norm_cand.name} {norm_cand.underwriter}")['underwriter'] == pref_uw
        )
        if cov_ok and age_ok and uw_ok:
            return _memo(norm_cand)

    eff_cover = raw_hints['cover'] if raw_hints['cover'] is not None else cover_amount
    eff_cover_int = Decimal(eff_cover).quantize(Decimal('1')) if eff_cover is not None else None
    eff_uw = raw_hints['underwriter'] or pref_uw
    if plans_pool and (eff_cover_int is not None or raw_hints['family_type'] or eff_uw):
        best_plan = None
        best_score = 0
        for p in plans_pool:
            p_hints = getattr(p, '_cached_plan_hints', None)
            if p_hints is None:
                p_hints = _extract_plan_hints(f"{p.plan_type_group} {p.name} {p.underwriter}")
                p._cached_plan_hints = p_hints
            p_cov = getattr(p, '_cached_cover_int', None)
            if p_cov is None:
                p_cov = Decimal(p.main_cover or 0).quantize(Decimal('1'))
                p._cached_cover_int = p_cov
            score = 0
            if eff_cover_int is not None and p_cov > 0:
                if eff_cover_int == p_cov:
                    score += 40
                else:
                    continue  # Wrong cover amount should never match structured cover hint
            if pref_uw and p_hints['underwriter'] and p_hints['underwriter'] != pref_uw:
                continue
            if raw_hints['family_type'] and p_hints['family_type']:
                if raw_hints['family_type'] == p_hints['family_type']:
                    score += 35
                else:
                    score -= 20
            if eff_uw and p_hints['underwriter']:
                if eff_uw == p_hints['underwriter']:
                    score += 20
                else:
                    score -= 15
            if member_age is not None and p.main_age_from <= member_age <= p.main_age_to:
                score += 20
            elif raw_hints['age_band'] and p_hints['age_band'] == raw_hints['age_band']:
                score += 20
            if score > best_score:
                best_score = score
                best_plan = p
        if best_plan and best_score >= 65:
            return _memo(best_plan)

    if not raw_hints['norm']:
        return _memo(None)

    # Normalized fuzzy fallback (rapidfuzz or difflib), cached per normalized plan string
    fuzzy_cache = match_cache.setdefault('__fuzzy_cache__', {}) if match_cache is not None else None
    if fuzzy_cache is not None and raw_hints['norm'] in fuzzy_cache:
        viable_keys = fuzzy_cache[raw_hints['norm']]
    else:
        try:
            from rapidfuzz import fuzz as rf_fuzz, process as rf_process
            results = rf_process.extract(raw_hints['norm'], norm_keys, scorer=rf_fuzz.token_sort_ratio, limit=5)
            viable_keys = [k for k, sc, _ in results if sc >= 76]
        except ImportError:
            viable_keys = get_close_matches(raw_hints['norm'], norm_keys, n=3, cutoff=0.72)
        if fuzzy_cache is not None:
            fuzzy_cache[raw_hints['norm']] = viable_keys

    if viable_keys and eff_cover_int is not None:
        filtered_keys = []
        for k in viable_keys:
            cand = norm_map[k]
            cand_cov = getattr(cand, '_cached_cover_int', None)
            if cand_cov is None:
                cand_cov = Decimal(cand.main_cover or 0).quantize(Decimal('1'))
                cand._cached_cover_int = cand_cov
            if cand_cov <= 0 or cand_cov == eff_cover_int:
                filtered_keys.append(k)
        viable_keys = filtered_keys

    if viable_keys:
        if member_age is not None:
            for k in viable_keys:
                cand = norm_map[k]
                if cand.main_age_from <= member_age <= cand.main_age_to:
                    return _memo(cand)
        return _memo(norm_map[viable_keys[0]])
    return _memo(None)


def _inherit_main_member_plans(rows):
    """Attach the main member's matched plan to dependent rows sharing the same policy when unmatched."""
    policy_plan_map = {}
    for r in rows:
        if (r.relationship_type or '').lower().startswith('main') and r.matched_plan_id and r.policy_number:
            pol_key = r.policy_number.strip().upper()
            scheme_key = (r.scheme_name or '').strip().lower()
            policy_plan_map.setdefault((scheme_key, pol_key), r.matched_plan)
            policy_plan_map.setdefault(('', pol_key), r.matched_plan)

    inherited = 0
    for r in rows:
        if not (r.relationship_type or '').lower().startswith('main') and not r.matched_plan_id and r.policy_number:
            pol_key = r.policy_number.strip().upper()
            scheme_key = (r.scheme_name or '').strip().lower()
            parent_plan = policy_plan_map.get((scheme_key, pol_key)) or policy_plan_map.get(('', pol_key))
            if parent_plan:
                r.matched_plan = parent_plan
                r.plan_name = parent_plan.name
                inherited += 1
    return inherited


def _split_overcap_clientele_rows(
    batch,
    rows,
    branch_plans,
    plans_by_lower,
    plan_keys,
    plans_by_code,
    match_cache=None,
):
    """
    Split Main Member rows whose requested cover exceeds Clientele's R30,000 single-policy cap
    (e.g. R50,000 -> primary policy on R30,000 + linked `-1` sub-policy on R20,000) when the
    row does not explicitly specify RMA / Rand Mutual and matching Clientele plans exist.

    Returns `(new_sibling_rows, split_count)`.
    """
    existing_main_pols = {
        (
            (r.scheme_name or '').strip().lower(),
            (r.policy_number or '').strip().upper(),
        )
        for r in rows
        if (r.relationship_type or '').lower().startswith('main') and (r.policy_number or '').strip()
    }

    deps_by_policy = {}
    for r in rows:
        if not (r.relationship_type or '').lower().startswith('main') and (r.policy_number or '').strip():
            key = ((r.scheme_name or '').strip().lower(), (r.policy_number or '').strip().upper())
            deps_by_policy.setdefault(key, []).append(r)

    new_rows = []
    split_count = 0

    for r in list(rows):
        if not (r.relationship_type or '').lower().startswith('main'):
            continue

        raw_payload = r.raw_payload if isinstance(r.raw_payload, dict) else {}
        raw_plan_text = (
            _clean_cell(raw_payload.get('plan_name'))
            or (r.plan_name or '')
        )
        raw_uw_text = f"{raw_plan_text} {_clean_cell(raw_payload.get('plan_code'))}".lower()
        if 'rma' in raw_uw_text or 'rand mutual' in raw_uw_text:
            continue

        # Determine requested cover from raw payload or staged cover
        raw_cover_val = _parse_cover_amount(raw_payload.get('underwriter_cover'), max_digits=12)
        staged_cover_val = _parse_cover_amount(r.underwriter_cover, max_digits=12)
        requested_cover = raw_cover_val if (raw_cover_val and raw_cover_val > Decimal('30000')) else staged_cover_val
        if not requested_cover or requested_cover <= Decimal('30000') or requested_cover > Decimal('60000'):
            continue

        base_pol = _clean_policy_no(r.policy_number)
        if not base_pol or re.search(r'-\d+$', base_pol):
            continue

        scheme_key = (r.scheme_name or '').strip().lower()
        sub_pol = f'{base_pol}-1'[:80]
        if (scheme_key, sub_pol.upper()) in existing_main_pols:
            continue

        dob_obj = _parse_date_str(r.date_of_birth) or _extract_dob_from_partial_id(r.id_number)
        member_age = calculate_age(dob_obj)

        split_1 = Decimal('30000.00')
        split_2 = (requested_cover - split_1).quantize(Decimal('0.01'))
        if split_2 <= Decimal('0.00'):
            continue

        plan_1 = _fuzzy_match_plan(
            raw_plan_text,
            plans_by_lower,
            plan_keys,
            plans_by_code=plans_by_code,
            branch=batch.branch,
            member_age=member_age,
            cover_amount=split_1,
            candidate_plans=branch_plans,
            match_cache=match_cache,
            preferred_underwriter='clientele',
        )
        plan_2 = _fuzzy_match_plan(
            raw_plan_text,
            plans_by_lower,
            plan_keys,
            plans_by_code=plans_by_code,
            branch=batch.branch,
            member_age=member_age,
            cover_amount=split_2,
            candidate_plans=branch_plans,
            match_cache=match_cache,
            preferred_underwriter='clientele',
        )
        if not plan_1 or not plan_2:
            continue

        # Update primary row to R30,000 Clientele plan
        r.matched_plan = plan_1
        r.plan_name = plan_1.name[:200]
        r.underwriter_cover = plan_1.main_cover or plan_1.main_uw_cover
        r.underwriter_premium = plan_1.main_uw_premium
        r.retail_premium = (
            plan_1.effective_retail_rate or plan_1.premium or plan_1.main_premium
        )

        # Create linked `-1` sub-policy row on remainder Clientele plan (e.g. R20,000)
        sub_payload = dict(raw_payload)
        sub_payload['split_from_policy'] = base_pol
        sub_payload['split_original_cover'] = str(requested_cover)
        sub_row = BranchAIImportRow(
            batch=batch,
            sheet_name=r.sheet_name,
            row_number=r.row_number,
            scheme_name=r.scheme_name,
            member_branch=r.member_branch,
            policy_number=sub_pol,
            underwriter_policy_number=r.underwriter_policy_number,
            relationship_type=r.relationship_type,
            first_name=r.first_name,
            last_name=r.last_name,
            id_number=r.id_number,
            passport_number=r.passport_number,
            gender=r.gender,
            date_of_birth=r.date_of_birth,
            phone_number=r.phone_number,
            email=r.email,
            address=r.address,
            city=r.city,
            province=r.province,
            postal_code=r.postal_code,
            plan_name=plan_2.name[:200],
            matched_plan=plan_2,
            underwriter_cover=plan_2.main_cover or plan_2.main_uw_cover,
            underwriter_premium=plan_2.main_uw_premium,
            retail_premium=(plan_2.effective_retail_rate or plan_2.premium or plan_2.main_premium),
            inception_date=r.inception_date,
            start_date=r.start_date,
            cover_date=r.cover_date,
            policy_status=r.policy_status,
            validation_status=r.validation_status,
            validation_notes=r.validation_notes,
            include_in_import=r.include_in_import,
            raw_payload=sub_payload,
        )
        new_rows.append(sub_row)
        existing_main_pols.add((scheme_key, sub_pol.upper()))
        split_count += 1

        # Clone dependents onto `-1` only when the plan covers dependents (not Single Member)
        allows_deps = (
            int(plan_2.spouses_allowed or 0) > 0
            or int(plan_2.children_allowed or 0) > 0
            or int(plan_2.extended_allowed or 0) > 0
        )
        if allows_deps:
            for dep_r in deps_by_policy.get((scheme_key, base_pol.upper()), []):
                dep_clone = BranchAIImportRow(
                    batch=batch,
                    sheet_name=dep_r.sheet_name,
                    row_number=dep_r.row_number,
                    scheme_name=dep_r.scheme_name,
                    member_branch=dep_r.member_branch,
                    policy_number=sub_pol,
                    underwriter_policy_number=dep_r.underwriter_policy_number,
                    relationship_type=dep_r.relationship_type,
                    first_name=dep_r.first_name,
                    last_name=dep_r.last_name,
                    id_number=dep_r.id_number,
                    passport_number=dep_r.passport_number,
                    gender=dep_r.gender,
                    date_of_birth=dep_r.date_of_birth,
                    phone_number=dep_r.phone_number,
                    email=dep_r.email,
                    address=dep_r.address,
                    city=dep_r.city,
                    province=dep_r.province,
                    postal_code=dep_r.postal_code,
                    plan_name=plan_2.name[:200],
                    matched_plan=plan_2,
                    underwriter_cover=dep_r.underwriter_cover,
                    underwriter_premium=dep_r.underwriter_premium,
                    retail_premium=dep_r.retail_premium,
                    inception_date=dep_r.inception_date,
                    start_date=dep_r.start_date,
                    cover_date=dep_r.cover_date,
                    policy_status=dep_r.policy_status,
                    validation_status=dep_r.validation_status,
                    validation_notes=dep_r.validation_notes,
                    include_in_import=dep_r.include_in_import,
                    raw_payload=dict(dep_r.raw_payload) if isinstance(dep_r.raw_payload, dict) else {},
                )
                new_rows.append(dep_clone)

    return new_rows, split_count


def _is_duplicate_of_main_member(row, main_ids, main_names, main_dobs=None):
    clean_id = _clean_sa_id(row.id_number)
    if clean_id and main_ids:
        return clean_id in main_ids
    row_dob = _parse_date_str(row.date_of_birth) or _extract_dob_from_partial_id(row.id_number)
    if row_dob and main_dobs and row_dob not in main_dobs:
        return False
    fn = (row.first_name or '').strip().lower()
    ln = (row.last_name or '').strip().lower()
    if fn and ln and (fn, ln) in main_names:
        return True
    return False


def _deduplicate_main_member_rows(rows):
    """
    If a Main Member also appears as a Dependent on the same policy, auto-exclude
    the duplicate Dependent row so they are imported once as Main Member only.
    Dependents who merely share the same name with a different ID number or DOB are preserved.
    """
    main_ids_by_pol = {}
    main_names_by_pol = {}
    main_dobs_by_pol = {}
    for r in rows:
        if (r.relationship_type or '').lower().startswith('main') and r.policy_number:
            pol_key = r.policy_number.strip().upper()
            clean_id = _clean_sa_id(r.id_number)
            if clean_id:
                main_ids_by_pol.setdefault(pol_key, set()).add(clean_id)
            fn = (r.first_name or '').strip().lower()
            ln = (r.last_name or '').strip().lower()
            if fn and ln:
                main_names_by_pol.setdefault(pol_key, set()).add((fn, ln))
            m_dob = _parse_date_str(r.date_of_birth) or _extract_dob_from_partial_id(r.id_number)
            if m_dob:
                main_dobs_by_pol.setdefault(pol_key, set()).add(m_dob)

    excluded = 0
    for r in rows:
        if (r.relationship_type or '').lower().startswith('main') or not r.policy_number:
            continue
        pol_key = r.policy_number.strip().upper()
        if _is_duplicate_of_main_member(
            r,
            main_ids_by_pol.get(pol_key, set()),
            main_names_by_pol.get(pol_key, set()),
            main_dobs=main_dobs_by_pol.get(pol_key, set()),
        ):
            r.include_in_import = False
            r.validation_status = 'WARNING'
            r.validation_notes = 'Auto-excluded: duplicate of Main Member on same policy'
            excluded += 1
    return excluded


def _sync_dependent_row_pricing(row):
    """Resolve dependent cover & extra monthly rate from `row.matched_plan` tiers."""
    if not row.matched_plan or (row.relationship_type or '').lower().startswith('main'):
        return
    if 'Auto-excluded:' in (row.validation_notes or ''):
        return
    dob_obj = _parse_date_str(row.date_of_birth) or _extract_dob_from_partial_id(row.id_number)
    dep_age = calculate_age(dob_obj)
    rel_low = (row.relationship_type or '').lower().strip()
    if rel_low.startswith('spouse'):
        tier_role = 'Spouse'
    elif rel_low == 'child':
        tier_role = 'Child'
    else:
        tier_role = 'Extended Family'

    tier_info = resolve_dependent_tier(
        row.matched_plan,
        tier_role,
        dep_age,
        selected_cover=row.underwriter_cover if tier_role == 'Extended Family' else None,
    )
    plan_includes_extended = plan_includes_extended_members(row.matched_plan)
    if (
        tier_info.get('matched_tier')
        or (tier_role in ('Child', 'Spouse') and not tier_info.get('out_of_age_range'))
        or (tier_role == 'Extended Family' and plan_includes_extended and not tier_info.get('out_of_age_range'))
    ):
        row.underwriter_cover = tier_info['cover_amount']
        row.retail_premium = tier_info['premium_amount']


def _attach_extended_cover_options(rows):
    """Attach `row.extended_cover_options` for Preview dropdowns on non-Main rows."""
    for row in rows:
        row.extended_cover_options = []
        if not row.matched_plan_id or (row.relationship_type or '').lower().startswith('main'):
            continue
        if 'Auto-excluded:' in (row.validation_notes or ''):
            continue
        rel_low = (row.relationship_type or '').lower().strip()
        if rel_low not in ('extended family', 'extended', 'extended child', 'dependent'):
            continue
        dob_obj = _parse_date_str(row.date_of_birth) or _extract_dob_from_partial_id(row.id_number)
        dep_age = calculate_age(dob_obj)
        tier_info = resolve_dependent_tier(
            row.matched_plan,
            'Extended Family',
            dep_age,
            selected_cover=row.underwriter_cover,
        )
        row.extended_cover_options = tier_info.get('available_tiers') or []


def _read_excel_sheets(uploaded_file, max_rows_per_sheet=25000):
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
        # Locate header row within first 10 rows and trim trailing empty columns
        for idx, row in enumerate(rows_iter, start=1):
            if idx > 10:
                break
            cleaned_cells = [_clean_cell(c) for c in row]
            non_empty = [c for c in cleaned_cells if c]
            joined = ' '.join(non_empty).lower()
            if len(non_empty) >= 3 and any(k in joined for k in ('policy', 'surname', 'name', 'id number', 'plan')):
                last_col = max(i for i, c in enumerate(cleaned_cells) if c)
                header_row = [cleaned_cells[i] or f'Col_{i+1}' for i in range(last_col + 1)]
                header_idx = idx
                break
        if not header_row:
            continue

        num_cols = len(header_row)
        records = []
        for offset, row in enumerate(rows_iter, start=header_idx + 1):
            if len(records) >= max_rows_per_sheet:
                break
            if not row:
                continue
            row_slice = row[:num_cols]
            if not any(_clean_cell(c) for c in row_slice):
                continue
            rec = {}
            for i, col_name in enumerate(header_row):
                rec[col_name] = _clean_cell(row_slice[i]) if i < len(row_slice) else ''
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


def _read_csv_file(uploaded_file, max_rows=25000):
    text = uploaded_file.read().decode('utf-8-sig', errors='replace')
    reader = csv.DictReader(io.StringIO(text))
    headers = [_clean_cell(h) for h in (reader.fieldnames or []) if _clean_cell(h)]
    records = []
    for idx, row in enumerate(reader, start=2):
        if len(records) >= max_rows:
            break
        if not any(_clean_cell(v) for v in row.values()):
            continue
        cleaned = {_clean_cell(k): _clean_cell(v) for k, v in row.items() if k and _clean_cell(k)}
        cleaned['__row_number__'] = idx
        records.append(cleaned)
    return [{'sheet_name': uploaded_file.name or 'CSV', 'headers': headers, 'records': records}] if records else []


def _stage_normalized_row(
    batch,
    sheet_name,
    row_number,
    mapped_vals,
    plans_by_lower,
    plan_keys,
    default_scheme_name='',
    plans_by_code=None,
    candidate_plans=None,
    match_cache=None,
):
    """Validate and create a BranchAIImportRow instance (unsaved, for bulk_create)."""
    id_number = _clean_sa_id(mapped_vals.get('id_number'))
    passport_number = _clean_cell(mapped_vals.get('passport_number'))
    dob_str = _clean_cell(mapped_vals.get('date_of_birth'))
    dob_obj = _parse_date_str(dob_str)
    if dob_obj:
        dob_str = dob_obj.isoformat()
    elif id_number and len(id_number) == 13 and id_number.isdigit():
        dob_obj = extract_dob_from_id(id_number)
        if dob_obj:
            dob_str = dob_obj.isoformat()
    if not dob_obj and id_number:
        dob_obj = _extract_dob_from_partial_id(id_number)
        if dob_obj and not dob_str:
            dob_str = dob_obj.isoformat()

    rel = _classify_staging_relationship(
        mapped_vals.get('relationship_type', 'Main member'),
        dob_obj=dob_obj,
        id_number=id_number,
    )
    first_name = _clean_cell(mapped_vals.get('first_name'))
    last_name = _clean_cell(mapped_vals.get('last_name'))
    # Handle single combined "Full Name" when surname column is absent
    if first_name and not last_name and ' ' in first_name:
        parts = first_name.split()
        first_name, last_name = ' '.join(parts[:-1]), parts[-1]
    first_name = format_person_name(first_name)
    last_name = format_person_name(last_name)

    gender = _clean_cell(mapped_vals.get('gender'))
    if not gender and id_number and len(id_number) == 13 and id_number.isdigit():
        g_code = extract_gender_from_id(id_number)
        gender = 'Male' if g_code == 'M' else ('Female' if g_code == 'F' else '')

    member_age = None
    if dob_obj:
        today = timezone.now().date()
        member_age = today.year - dob_obj.year - ((today.month, today.day) < (dob_obj.month, dob_obj.day))

    uw_cover = _parse_cover_amount(mapped_vals.get('underwriter_cover'), max_digits=12)
    uw_prem = _parse_decimal_opt(mapped_vals.get('underwriter_premium'), max_digits=10)
    retail_prem = _parse_decimal_opt(mapped_vals.get('retail_premium'), max_digits=10)

    plan_code = _clean_cell(mapped_vals.get('plan_code')).upper()
    raw_plan_name = _clean_cell(mapped_vals.get('plan_name'))
    plan_name = raw_plan_name
    is_rma_explicit = (
        'rma' in (raw_plan_name or '').lower()
        or 'rand mutual' in (raw_plan_name or '').lower()
        or 'rma' in plan_code.lower()
    )
    # Defer >R30k non-RMA Main Member rows so `_split_overcap_clientele_rows` can split into R30k + remainder
    defer_for_clientele_split = (
        rel.lower().startswith('main')
        and not is_rma_explicit
        and not plan_code
        and uw_cover is not None
        and Decimal('30000') < uw_cover <= Decimal('60000')
    )
    matched_plan = None if defer_for_clientele_split else _fuzzy_match_plan(
        plan_name,
        plans_by_lower,
        plan_keys,
        plan_code=plan_code,
        plans_by_code=plans_by_code,
        branch=batch.branch,
        member_age=member_age,
        cover_amount=uw_cover,
        candidate_plans=candidate_plans,
        match_cache=match_cache,
    )
    if matched_plan and not plan_name:
        plan_name = matched_plan.name

    if matched_plan:
        if rel.lower().startswith('main'):
            # Matched product rates/covers are authoritative; never keep wrong extracted values.
            uw_cover = matched_plan.main_cover or matched_plan.main_uw_cover
            uw_prem = matched_plan.main_uw_premium
            retail_prem = (
                matched_plan.effective_retail_rate
                or matched_plan.premium
                or matched_plan.main_premium
            )
        else:
            tier_role = 'Spouse' if rel.lower().startswith('spouse') else ('Child' if rel == 'Child' else 'Extended Family')
            tier_info = resolve_dependent_tier(
                matched_plan,
                tier_role,
                member_age,
                selected_cover=uw_cover if tier_role == 'Extended Family' else None,
            )
            if tier_info.get('matched_tier') or (tier_role in ('Child', 'Spouse') and not tier_info.get('out_of_age_range')):
                uw_cover = tier_info['cover_amount']
                retail_prem = tier_info['premium_amount']

    val_status, val_notes = validate_insured_life(
        relationship=rel,
        first_name=first_name,
        last_name=last_name,
        id_number=id_number,
        passport_number=passport_number,
        dob=dob_obj,
        plan_name=plan_name or (matched_plan.name if matched_plan else ''),
    )

    scheme_name = (
        batch.default_scheme.name
        if batch.default_scheme_id
        else (_clean_cell(mapped_vals.get('scheme_name')) or default_scheme_name)
    )
    policy_no = _clean_policy_no(mapped_vals.get('policy_number'))
    if not policy_no:
        val_status = 'ERROR'
        val_notes = (val_notes + '; ' if val_notes != 'OK' else '') + 'Missing Policy Number'

    raw_payload = {}
    if plan_code:
        raw_payload['plan_code'] = plan_code
    if raw_plan_name:
        raw_payload['__raw_plan_name__'] = raw_plan_name

    return BranchAIImportRow(
        batch=batch,
        sheet_name=sheet_name[:120],
        row_number=row_number,
        include_in_import=(val_status != 'ERROR'),
        scheme_name=scheme_name[:200],
        member_branch=_clean_cell(mapped_vals.get('member_branch'))[:120],
        policy_number=policy_no[:80],
        underwriter_policy_number=_clean_policy_no(mapped_vals.get('underwriter_policy_number'))[:100],
        relationship_type=rel[:50],
        first_name=first_name[:255],
        last_name=last_name[:255],
        id_number=id_number[:30],
        passport_number=passport_number[:50],
        date_of_birth=dob_str[:30],
        gender=gender[:20],
        phone_number=_clean_phone(mapped_vals.get('phone_number'))[:30],
        email=_clean_cell(mapped_vals.get('email'))[:255],
        address=_clean_cell(mapped_vals.get('address'))[:255],
        city=_clean_cell(mapped_vals.get('city'))[:100],
        province=_clean_cell(mapped_vals.get('province'))[:100],
        postal_code=_clean_cell(mapped_vals.get('postal_code'))[:20],
        inception_date=_clean_cell(mapped_vals.get('inception_date'))[:30],
        start_date=_clean_cell(mapped_vals.get('start_date'))[:30],
        cover_date=_clean_cell(mapped_vals.get('cover_date'))[:30],
        policy_status=_normalize_policy_status(mapped_vals.get('policy_status')),
        plan_name=plan_name[:200],
        matched_plan=matched_plan,
        underwriter_cover=uw_cover,
        underwriter_premium=uw_prem,
        retail_premium=retail_prem,
        validation_status=val_status,
        validation_notes=val_notes,
        raw_payload=raw_payload,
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
        branch_plans, plans_by_lower, plans_by_code = _get_live_branch_plans(branch, default_scheme=default_scheme)
        attach_prefetched_plan_tiers(branch_plans)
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
                    plan_match_cache = {}
                    staged = [
                        _stage_normalized_row(
                            batch, 'PDF Extract', idx, r.model_dump(),
                            plans_by_lower, plan_keys,
                            default_scheme_name=(default_scheme.name if default_scheme else '') or extracted.detected_scheme_name,
                            plans_by_code=plans_by_code,
                            candidate_plans=branch_plans,
                            match_cache=plan_match_cache,
                        )
                        for idx, r in enumerate(extracted.rows, start=1)
                    ]
                    _inherit_main_member_plans(staged)
                    _deduplicate_main_member_rows(staged)
                    for item in staged:
                        _sync_dependent_row_pricing(item)
                    BranchAIImportRow.objects.bulk_create(staged, batch_size=100)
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
                plan_match_cache = {}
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
                                candidate_plans=branch_plans,
                                match_cache=plan_match_cache,
                            )
                        )

                split_siblings, split_count = _split_overcap_clientele_rows(
                    batch,
                    staged_rows,
                    branch_plans,
                    plans_by_lower,
                    plan_keys,
                    plans_by_code,
                    match_cache=plan_match_cache,
                )
                if split_siblings:
                    staged_rows.extend(split_siblings)
                _inherit_main_member_plans(staged_rows)
                _deduplicate_main_member_rows(staged_rows)
                for item in staged_rows:
                    _sync_dependent_row_pricing(item)
                BranchAIImportRow.objects.bulk_create(staged_rows, batch_size=100)
                _recompute_batch_counts(batch)
                split_note = f' Auto-split {split_count} >R30,000 policy(ies) into 2 Clientele policies (-1).' if split_count else ''
                messages.success(
                    request,
                    f'Staged {len(staged_rows)} row(s) across {len(sheets)} sheet(s) using {provider_used} ({model_used}) in POPIA Zero-PII mode.{split_note}',
                )
                return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

            else:
                # Pasted Schedule Text: try tabular CSV/TSV first (Zero-PII), else AI text extraction
                lines = [ln for ln in pasted_text.splitlines() if ln.strip()]
                delimiter = '\t' if ('\t' in lines[0]) else (',' if ',' in lines[0] else None)
                if delimiter and len(lines) >= 2:
                    reader = csv.DictReader(io.StringIO(pasted_text), delimiter=delimiter)
                    headers = [_clean_cell(h) for h in (reader.fieldnames or []) if _clean_cell(h)]
                    records = [
                        {**{_clean_cell(k): _clean_cell(v) for k, v in r.items() if k and _clean_cell(k)}, '__row_number__': idx}
                        for idx, r in enumerate(reader, start=2)
                        if any(_clean_cell(v) for v in r.values())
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
                    plan_match_cache = {}
                    staged_rows = [
                        _stage_normalized_row(
                            batch, 'Pasted Table', rec['__row_number__'],
                            {c: rec.get(src, '') for c, src in mapping_obj.column_map.items()},
                            plans_by_lower, plan_keys,
                            default_scheme_name=default_scheme.name if default_scheme else mapping_obj.detected_scheme_name,
                            plans_by_code=plans_by_code,
                            candidate_plans=branch_plans,
                            match_cache=plan_match_cache,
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
                    plan_match_cache = {}
                    staged_rows = [
                        _stage_normalized_row(
                            batch, 'AI Extract', idx, r.model_dump(),
                            plans_by_lower, plan_keys,
                            default_scheme_name=(default_scheme.name if default_scheme else '') or extracted.detected_scheme_name,
                            plans_by_code=plans_by_code,
                            candidate_plans=branch_plans,
                            match_cache=plan_match_cache,
                        )
                        for idx, r in enumerate(extracted.rows, start=1)
                    ]

                split_siblings, split_count = _split_overcap_clientele_rows(
                    batch,
                    staged_rows,
                    branch_plans,
                    plans_by_lower,
                    plan_keys,
                    plans_by_code,
                    match_cache=plan_match_cache,
                )
                if split_siblings:
                    staged_rows.extend(split_siblings)
                _inherit_main_member_plans(staged_rows)
                _deduplicate_main_member_rows(staged_rows)
                for item in staged_rows:
                    _sync_dependent_row_pricing(item)
                BranchAIImportRow.objects.bulk_create(staged_rows, batch_size=100)
                _recompute_batch_counts(batch)
                split_note = f' Auto-split {split_count} >R30,000 policy(ies) into 2 Clientele policies (-1).' if split_count else ''
                messages.success(request, f'Staged {len(staged_rows)} row(s) for review.{split_note}')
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
    rows_qs = batch.rows.select_related('matched_plan__scheme')
    if status_filter in ('OK', 'WARNING', 'ERROR'):
        rows_qs = rows_qs.filter(validation_status=status_filter)

    target_scheme = _resolve_batch_target_scheme(batch)
    branch_plans, _, _ = _get_live_branch_plans(batch.branch, default_scheme=target_scheme)

    paginator = Paginator(rows_qs, 100)
    page_obj = paginator.get_page(request.GET.get('page'))
    preview_rows = list(page_obj.object_list)
    attach_prefetched_plan_tiers(branch_plans + [r.matched_plan for r in preview_rows if r.matched_plan_id])
    _attach_extended_cover_options(preview_rows)

    unmatched_counts = {}
    duplicate_main_count = 0
    dirty_id_count = 0
    excluded_rows_count = 0
    issues_export_count = 0
    for m_plan_id, pname, raw_id, v_status, v_notes, inc_flag in batch.rows.values_list(
        'matched_plan_id',
        'plan_name',
        'id_number',
        'validation_status',
        'validation_notes',
        'include_in_import',
    ).iterator(chunk_size=1000):
        if m_plan_id is None:
            label = (pname or '').strip()
            unmatched_counts[label] = unmatched_counts.get(label, 0) + 1
        if (v_notes or '').startswith('Auto-excluded:'):
            duplicate_main_count += 1
        s = (raw_id or '').strip()
        if s and _clean_sa_id(s) != s:
            dirty_id_count += 1
        if not inc_flag:
            excluded_rows_count += 1
        if v_status in ('ERROR', 'WARNING') or not inc_flag:
            issues_export_count += 1

    unmatched_plan_groups = [
        {
            'raw_label': label,
            'key': label or '__BLANK__',
            'display_label': label or '(No Plan Name)',
            'count': cnt,
        }
        for label, cnt in sorted(unmatched_counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    ]
    unmatched_rows_count = sum(unmatched_counts.values())
    scheme_count = len({p.scheme_id for p in branch_plans})
    branch_schemes = Scheme.objects.filter(branch=batch.branch, active=True).order_by('name')
    return render(request, 'import_data/branch_ai_import_preview.html', {
        'batch': batch,
        'rows': preview_rows,
        'page_obj': page_obj,
        'total_filtered': paginator.count,
        'status_filter': status_filter,
        'branch_plans': branch_plans,
        'branch_schemes': branch_schemes,
        'target_scheme': target_scheme,
        'show_scheme_in_plan_label': scheme_count > 1,
        'unmatched_plan_groups': unmatched_plan_groups,
        'unmatched_rows_count': unmatched_rows_count,
        'duplicate_main_count': duplicate_main_count,
        'dirty_id_count': dirty_id_count,
        'excluded_rows_count': excluded_rows_count,
        'issues_export_count': issues_export_count,
    })


def _revalidate_staged_row(row, preserve_include=False, force_plan_pricing=False):
    """Extract missing DOB/gender, run Col-Y validation, and fill missing pricing from matched_plan."""
    dob_obj = _parse_date_str(row.date_of_birth)
    if dob_obj:
        row.date_of_birth = dob_obj.isoformat()
    elif row.id_number and len(row.id_number) == 13 and row.id_number.isdigit():
        dob_obj = extract_dob_from_id(row.id_number)
        if dob_obj:
            row.date_of_birth = dob_obj.isoformat()
    if not dob_obj and row.id_number:
        dob_obj = _extract_dob_from_partial_id(row.id_number)
        if dob_obj and not (row.date_of_birth or '').strip():
            row.date_of_birth = dob_obj.isoformat()

    if not (row.gender or '').strip() and row.id_number and len(row.id_number) == 13 and row.id_number.isdigit():
        g_code = extract_gender_from_id(row.id_number)
        if g_code in ('M', 'F'):
            row.gender = 'Male' if g_code == 'M' else 'Female'

    if row.matched_plan:
        if (row.relationship_type or '').lower().startswith('main'):
            row.underwriter_cover = row.matched_plan.main_cover or row.matched_plan.main_uw_cover
            row.underwriter_premium = row.matched_plan.main_uw_premium
            row.retail_premium = (
                row.matched_plan.effective_retail_rate
                or row.matched_plan.premium
                or row.matched_plan.main_premium
            )
        else:
            _sync_dependent_row_pricing(row)

    if 'Auto-excluded:' in (row.validation_notes or ''):
        row.validation_status = 'WARNING'
        row.include_in_import = False
        return

    was_bypassed = (row.validation_notes or '').startswith('ID Bypassed:')
    val_status, val_notes = validate_insured_life(
        relationship=row.relationship_type,
        first_name=row.first_name,
        last_name=row.last_name,
        id_number=row.id_number,
        passport_number=row.passport_number,
        dob=dob_obj,
        plan_name=row.plan_name or (row.matched_plan.name if row.matched_plan else ''),
    )
    if not row.policy_number:
        val_status = 'ERROR'
        val_notes = (val_notes + '; ' if val_notes != 'OK' else '') + 'Missing Policy Number'

    if was_bypassed and val_status == 'ERROR' and row.policy_number:
        row.validation_status = 'WARNING'
        row.validation_notes = f"ID Bypassed: {val_notes}"[:255]
        row.include_in_import = True
        return

    row.validation_status = val_status
    row.validation_notes = val_notes
    if preserve_include:
        if val_status == 'ERROR':
            row.include_in_import = False
    else:
        row.include_in_import = (val_status != 'ERROR')


@login_required
@require_POST
def branch_ai_import_autoclean(request, batch_id):
    """Auto-clean IDs/phones/policy numbers, classify ages, exclude duplicate main rows, re-match plans, and re-validate."""
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    batch = get_object_or_404(
        BranchAIImportBatch.objects.select_related('branch', 'default_scheme'),
        pk=batch_id,
        branch__in=branches,
    )
    if batch.status == 'COMMITTED':
        messages.info(request, f'Batch #{batch.pk} has already been committed.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    target_scheme = _resolve_batch_target_scheme(batch)
    branch_plans, plans_by_lower, plans_by_code = _get_live_branch_plans(
        batch.branch, default_scheme=target_scheme
    )
    plan_keys = list(plans_by_lower.keys())

    rows = list(batch.rows.select_related('matched_plan').all())
    cleaned_ids = 0
    matched_plans = 0
    plan_match_cache = {}

    for row in rows:
        new_id = _clean_sa_id(row.id_number)
        if new_id != (row.id_number or ''):
            row.id_number = new_id[:30]
            cleaned_ids += 1
        row.phone_number = _clean_phone(row.phone_number)[:30]
        row.policy_number = _clean_policy_no(row.policy_number)[:80]
        row.underwriter_policy_number = _clean_policy_no(row.underwriter_policy_number)[:100]

        dob_obj = _parse_date_str(row.date_of_birth)
        if not dob_obj and row.id_number and len(row.id_number) == 13 and row.id_number.isdigit():
            dob_obj = extract_dob_from_id(row.id_number)
            if dob_obj:
                row.date_of_birth = dob_obj.isoformat()
        if not dob_obj and row.id_number:
            dob_obj = _extract_dob_from_partial_id(row.id_number)
            if dob_obj and not (row.date_of_birth or '').strip():
                row.date_of_birth = dob_obj.isoformat()

        row.relationship_type = _classify_staging_relationship(
            row.relationship_type,
            dob_obj=dob_obj,
            id_number=row.id_number,
        )[:50]
        if 'Auto-excluded:' in (row.validation_notes or ''):
            row.validation_notes = ''

        # Normalize shorthand covers (e.g. R50 -> R50000, R30 -> R30000) on existing staged rows
        if row.underwriter_cover is not None and Decimal('1') <= row.underwriter_cover <= Decimal('250'):
            normalized_cov = _parse_cover_amount(row.underwriter_cover, max_digits=12)
            if normalized_cov is not None:
                row.underwriter_cover = normalized_cov

        if not row.matched_plan_id:
            member_age = calculate_age(dob_obj)
            raw_code = ''
            if isinstance(row.raw_payload, dict):
                raw_code = _clean_cell(row.raw_payload.get('plan_code', ''))
            is_rma_explicit = (
                'rma' in (row.plan_name or '').lower()
                or 'rand mutual' in (row.plan_name or '').lower()
                or 'rma' in raw_code.lower()
            )
            defer_split = (
                (row.relationship_type or '').lower().startswith('main')
                and not is_rma_explicit
                and not raw_code
                and row.underwriter_cover is not None
                and Decimal('30000') < row.underwriter_cover <= Decimal('60000')
            )
            found_plan = None if defer_split else _fuzzy_match_plan(
                row.plan_name,
                plans_by_lower,
                plan_keys,
                plan_code=raw_code,
                plans_by_code=plans_by_code,
                branch=batch.branch,
                member_age=member_age,
                cover_amount=row.underwriter_cover,
                candidate_plans=branch_plans,
                match_cache=plan_match_cache,
            )
            if found_plan:
                row.matched_plan = found_plan
                if not row.plan_name:
                    row.plan_name = found_plan.name[:200]
                matched_plans += 1

    split_siblings, split_count = _split_overcap_clientele_rows(
        batch,
        rows,
        branch_plans,
        plans_by_lower,
        plan_keys,
        plans_by_code,
        match_cache=plan_match_cache,
    )
    matched_plans += split_count
    all_rows_for_inherit = rows + split_siblings
    inherited_count = _inherit_main_member_plans(all_rows_for_inherit)
    matched_plans += inherited_count
    excluded_dupes = _deduplicate_main_member_rows(all_rows_for_inherit)

    attach_prefetched_plan_tiers(branch_plans + [r.matched_plan for r in all_rows_for_inherit if r.matched_plan_id])

    try:
        with transaction.atomic():
            for row in rows:
                _revalidate_staged_row(row)
            BranchAIImportRow.objects.bulk_update(
                rows,
                [
                    'relationship_type', 'id_number', 'phone_number', 'policy_number',
                    'underwriter_policy_number', 'date_of_birth', 'gender',
                    'matched_plan', 'plan_name', 'underwriter_cover', 'underwriter_premium',
                    'retail_premium', 'validation_status', 'validation_notes', 'include_in_import',
                ],
                batch_size=100,
            )
            if split_siblings:
                for srow in split_siblings:
                    _revalidate_staged_row(srow)
                BranchAIImportRow.objects.bulk_create(split_siblings, batch_size=100)
            _recompute_batch_counts(batch)
    except Exception as exc:
        logger.exception('Auto-clean failed for batch %s', batch.pk)
        messages.error(request, f'Could not auto-clean Batch #{batch.pk}: {exc}')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    dupe_note = f' Auto-excluded {excluded_dupes} duplicate Main Member row(s).' if excluded_dupes else ''
    split_note = f' Split {split_count} >R30,000 policy(ies) into R30,000 + remainder (-1) Clientele policies.' if split_count else ''
    messages.success(
        request,
        f'Auto-cleaned {cleaned_ids} ID number(s), matched {matched_plans} plan(s), and re-validated {len(rows) + len(split_siblings)} row(s).{split_note}{dupe_note}',
    )
    return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)


@login_required
@require_POST
def branch_ai_import_bulk_map_plans(request, batch_id):
    """Map an entire group of unmatched legacy plan names (or all unmatched rows) to a live Plan in one click."""
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    batch = get_object_or_404(
        BranchAIImportBatch.objects.select_related('branch', 'default_scheme'),
        pk=batch_id,
        branch__in=branches,
    )
    if batch.status == 'COMMITTED':
        messages.info(request, f'Batch #{batch.pk} has already been committed.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    target_scheme = _resolve_batch_target_scheme(batch)
    branch_plans, _, _ = _get_live_branch_plans(batch.branch, default_scheme=target_scheme)
    plan_by_id = {p.pk: p for p in branch_plans}

    group_assignments = {}
    for key in request.POST:
        if key.startswith('raw_plan_key_'):
            suffix = key[len('raw_plan_key_'):]
            raw_key = request.POST.get(key, '')
            target_id = (request.POST.get(f'target_plan_{suffix}') or '').strip()
            if target_id.isdigit() and int(target_id) in plan_by_id:
                group_assignments[raw_key] = plan_by_id[int(target_id)]

    apply_all_id = (request.POST.get('apply_all_unmatched_plan') or '').strip()
    apply_all_plan = plan_by_id.get(int(apply_all_id)) if apply_all_id.isdigit() else None

    if not group_assignments and not apply_all_plan:
        messages.warning(request, 'Please choose at least one Target Plan before applying bulk mapping.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    unmatched_rows = list(batch.rows.filter(matched_plan__isnull=True))
    attach_prefetched_plan_tiers(branch_plans)
    updated_rows = []
    for row in unmatched_rows:
        row_key = (row.plan_name or '').strip() or '__BLANK__'
        chosen_plan = group_assignments.get(row_key) or apply_all_plan
        if not chosen_plan:
            continue
        row.matched_plan = chosen_plan
        row.plan_name = chosen_plan.name[:200]
        rel_low = (row.relationship_type or '').lower().strip()
        if rel_low.startswith('main') or rel_low not in ('extended family', 'extended', 'extended child', 'dependent'):
            row.underwriter_cover = None
        _revalidate_staged_row(row, force_plan_pricing=True)
        updated_rows.append(row)

    if updated_rows:
        try:
            with transaction.atomic():
                BranchAIImportRow.objects.bulk_update(
                    updated_rows,
                    [
                        'matched_plan', 'plan_name', 'date_of_birth', 'gender',
                        'underwriter_cover', 'underwriter_premium', 'retail_premium',
                        'validation_status', 'validation_notes', 'include_in_import',
                    ],
                    batch_size=100,
                )
                _recompute_batch_counts(batch)
            messages.success(request, f'Bulk-mapped {len(updated_rows)} row(s) to selected plan(s).')
        except Exception as exc:
            logger.exception('Bulk plan map failed for batch %s', batch.pk)
            messages.error(request, f'Could not bulk-map plans for Batch #{batch.pk}: {exc}')
    else:
        messages.info(request, 'No unmatched rows matched your selected plan assignments.')

    return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)


@login_required
@require_POST
def branch_ai_import_row_update(request, row_id):
    """HTMX endpoint to edit a staged row inline and immediately re-run Col-Y validation."""
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    row = get_object_or_404(
        BranchAIImportRow.objects.select_related('batch__branch', 'batch__default_scheme', 'matched_plan__scheme'),
        pk=row_id,
        batch__branch__in=branches,
    )
    if row.batch.status == 'COMMITTED':
        if request.headers.get('HX-Request') == 'true':
            target_scheme = _resolve_batch_target_scheme(row.batch)
            branch_plans, _, _ = _get_live_branch_plans(row.batch.branch, default_scheme=target_scheme)
            _attach_extended_cover_options([row])
            return render(request, 'import_data/partials/branch_ai_row.html', {
                'batch': row.batch,
                'row': row,
                'branch_plans': branch_plans,
                'show_scheme_in_plan_label': len({p.scheme_id for p in branch_plans}) > 1,
            })
        messages.info(request, f'Batch #{row.batch_id} has already been committed.')
        return redirect('import_data:branch_ai_import_preview', batch_id=row.batch_id)

    was_error = (row.validation_status == 'ERROR')
    old_id = _clean_sa_id(row.id_number)
    old_plan_id = row.matched_plan_id
    old_rel = (row.relationship_type or '').strip().lower()
    if 'row_edit_submitted' in request.POST:
        desired_include = request.POST.get('include_in_import') == 'on'
    elif 'include_in_import' in request.POST:
        desired_include = request.POST.get('include_in_import') == 'on'
    else:
        desired_include = row.include_in_import

    if 'scheme_name' in request.POST:
        row.scheme_name = _clean_cell(request.POST.get('scheme_name'))[:200]
    row.policy_number = _clean_policy_no(request.POST.get('policy_number') or row.policy_number)[:80]
    if 'relationship_type' in request.POST:
        raw_rel = (request.POST.get('relationship_type') or '').strip()
        if raw_rel:
            row.relationship_type = raw_rel[:50]
    if 'first_name' in request.POST:
        row.first_name = format_person_name(_clean_cell(request.POST.get('first_name')))[:255]
    if 'last_name' in request.POST:
        row.last_name = format_person_name(_clean_cell(request.POST.get('last_name')))[:255]
    if 'id_number' in request.POST:
        row.id_number = _clean_sa_id(request.POST.get('id_number'))[:30]

    id_changed = bool(row.id_number and row.id_number != old_id)
    synced_dob_from_id = False
    if id_changed and len(row.id_number) == 13 and row.id_number.isdigit():
        id_dob = extract_dob_from_id(row.id_number)
        if id_dob:
            row.date_of_birth = id_dob.isoformat()
            synced_dob_from_id = True
        id_g = extract_gender_from_id(row.id_number)
        if id_g in ('M', 'F'):
            row.gender = 'Male' if id_g == 'M' else 'Female'
    if not synced_dob_from_id and 'date_of_birth' in request.POST:
        raw_dob = _clean_cell(request.POST.get('date_of_birth'))
        parsed_dob = _parse_date_str(raw_dob)
        row.date_of_birth = (parsed_dob.isoformat() if parsed_dob else raw_dob)[:30]

    if 'plan_name' in request.POST:
        row.plan_name = _clean_cell(request.POST.get('plan_name'))[:200]
    if 'matched_plan' in request.POST:
        plan_id = (request.POST.get('matched_plan') or '').strip()
        if plan_id:
            row.matched_plan = Plan.objects.filter(pk=plan_id, scheme__branch=row.batch.branch).first()
            if row.matched_plan:
                row.plan_name = row.matched_plan.name[:200]
        else:
            row.matched_plan = None

    plan_changed = (row.matched_plan_id != old_plan_id)
    rel_changed = ((row.relationship_type or '').strip().lower() != old_rel)
    if plan_changed or rel_changed:
        row.underwriter_cover = None
        row.underwriter_premium = None
        row.retail_premium = None
    elif 'underwriter_cover' in request.POST:
        parsed_cov = _parse_decimal_opt(request.POST.get('underwriter_cover'))
        if parsed_cov is not None:
            row.underwriter_cover = parsed_cov

    # Clear prior auto-excluded flag before re-evaluating duplicate status
    if 'Auto-excluded:' in (row.validation_notes or ''):
        row.validation_notes = ''

    if not (row.relationship_type or '').lower().startswith('main') and row.policy_number:
        sibling_mains = row.batch.rows.filter(
            policy_number__iexact=row.policy_number,
            relationship_type__istartswith='main',
        ).exclude(pk=row.pk)
        m_ids = {_clean_sa_id(m.id_number) for m in sibling_mains if _clean_sa_id(m.id_number)}
        m_names = {
            ((m.first_name or '').strip().lower(), (m.last_name or '').strip().lower())
            for m in sibling_mains
            if (m.first_name or '').strip() and (m.last_name or '').strip()
        }
        m_dobs = {
            dob_val
            for m in sibling_mains
            for dob_val in (_parse_date_str(m.date_of_birth) or _extract_dob_from_partial_id(m.id_number),)
            if dob_val
        }
        if _is_duplicate_of_main_member(row, m_ids, m_names, main_dobs=m_dobs):
            row.validation_notes = 'Auto-excluded: duplicate of Main Member on same policy'

    _revalidate_staged_row(row, preserve_include=True, force_plan_pricing=(plan_changed or rel_changed))
    if 'Auto-excluded:' in (row.validation_notes or ''):
        row.include_in_import = False
    elif row.validation_status == 'ERROR':
        if 'row_edit_submitted' in request.POST and desired_include and row.policy_number:
            row.validation_status = 'WARNING'
            if not (row.validation_notes or '').startswith('ID Bypassed:'):
                row.validation_notes = f"ID Bypassed: {row.validation_notes}"[:255]
            row.include_in_import = True
        else:
            row.include_in_import = False
    elif was_error and row.validation_status in ('OK', 'WARNING'):
        row.include_in_import = True
    else:
        row.include_in_import = desired_include

    row.save()
    _recompute_batch_counts(row.batch)

    if request.headers.get('HX-Request') == 'true':
        target_scheme = _resolve_batch_target_scheme(row.batch)
        branch_plans, _, _ = _get_live_branch_plans(row.batch.branch, default_scheme=target_scheme)
        _attach_extended_cover_options([row])
        excluded_rows_count = row.batch.rows.filter(include_in_import=False).count()
        return render(request, 'import_data/partials/branch_ai_row.html', {
            'batch': row.batch,
            'row': row,
            'branch_plans': branch_plans,
            'show_scheme_in_plan_label': len({p.scheme_id for p in branch_plans}) > 1,
            'just_saved': True,
            'include_oob_counts': True,
            'excluded_rows_count': excluded_rows_count,
        })
    return redirect('import_data:branch_ai_import_preview', batch_id=row.batch_id)


@login_required
@require_POST
def branch_ai_import_row_delete(request, row_id):
    """Delete a single staged row from an uncommitted AI import batch."""
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    row = get_object_or_404(
        BranchAIImportRow.objects.select_related('batch__branch'),
        pk=row_id,
        batch__branch__in=branches,
    )
    batch = row.batch
    if batch.status == 'COMMITTED':
        if request.headers.get('HX-Request') == 'true':
            return HttpResponse('Batch already committed.', status=400)
        messages.info(request, f'Batch #{batch.pk} has already been committed.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    row.delete()
    _recompute_batch_counts(batch)
    excluded_rows_count = batch.rows.filter(include_in_import=False).count()

    if request.headers.get('HX-Request') == 'true':
        return render(request, 'import_data/partials/branch_ai_oob_counts.html', {
            'batch': batch,
            'excluded_rows_count': excluded_rows_count,
        })

    messages.success(request, 'Staged row removed from import batch.')
    return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)


@login_required
@require_POST
def branch_ai_import_delete_excluded(request, batch_id):
    """Remove all unchecked / excluded rows from an uncommitted staged import batch."""
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    batch = get_object_or_404(
        BranchAIImportBatch.objects.select_related('branch'),
        pk=batch_id,
        branch__in=branches,
    )
    if batch.status == 'COMMITTED':
        messages.info(request, f'Batch #{batch.pk} has already been committed.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    try:
        deleted_count, _ = batch.rows.filter(include_in_import=False).delete()
        _recompute_batch_counts(batch)
        if deleted_count:
            messages.success(request, f'Removed {deleted_count} excluded row(s) from Batch #{batch.pk}.')
        else:
            messages.info(request, 'No excluded rows to remove.')
    except Exception as exc:
        logger.exception('Delete excluded rows failed for batch %s', batch.pk)
        messages.error(request, f'Could not remove excluded rows from Batch #{batch.pk}: {exc}')
    return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)


@login_required
@require_POST
def branch_ai_import_bypass_id_errors(request, batch_id):
    """Allow importing rows flagged with invalid/incomplete ID numbers as bypassed warnings."""
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    batch = get_object_or_404(BranchAIImportBatch, pk=batch_id, branch__in=branches)
    if batch.status == 'COMMITTED':
        messages.info(request, f'Batch #{batch.pk} has already been committed.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    error_rows = list(
        batch.rows.filter(validation_status='ERROR')
        .exclude(policy_number='')
        .exclude(validation_notes__startswith='Auto-excluded:')
    )
    if not error_rows:
        messages.info(request, 'No eligible error rows with a policy number to bypass.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    for r in error_rows:
        r.validation_status = 'WARNING'
        if not (r.validation_notes or '').startswith('ID Bypassed:'):
            r.validation_notes = f"ID Bypassed: {r.validation_notes}"[:255]
        r.include_in_import = True

    try:
        BranchAIImportRow.objects.bulk_update(
            error_rows,
            ['validation_status', 'validation_notes', 'include_in_import'],
            batch_size=100,
        )
        _recompute_batch_counts(batch)
        messages.success(
            request,
            f'Bypassed ID validation on {len(error_rows)} row(s) — marked Included and ready to commit (verify IDs later in Find Policy).',
        )
    except Exception as exc:
        logger.exception('Bypass ID errors failed for batch %s', batch.pk)
        messages.error(request, f'Could not bypass ID errors for Batch #{batch.pk}: {exc}')
    return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)


def _safe_bulk_update(model_cls, objs, field_names, batch_size=100):
    """
    Batch-update model instances safely when fields include EncryptedCharField.
    django-encrypted-model-fields' get_db_prep_save encrypts str(Case(...)) during
    Django's ORM bulk_update(), so encrypted columns are updated via parameterized
    CASE SQL with each value encrypted beforehand while plain columns use bulk_update().
    """
    obj_list = [obj for obj in objs if getattr(obj, 'pk', None) is not None]
    if not obj_list or not field_names:
        return

    from encrypted_model_fields.fields import EncryptedMixin

    plain_fields = []
    enc_fields = []
    for fname in field_names:
        field = model_cls._meta.get_field(fname)
        if isinstance(field, EncryptedMixin):
            enc_fields.append(field)
        else:
            plain_fields.append(fname)

    if plain_fields:
        model_cls.objects.bulk_update(obj_list, plain_fields, batch_size=batch_size)

    if enc_fields:
        table = connection.ops.quote_name(model_cls._meta.db_table)
        pk_col = connection.ops.quote_name(model_cls._meta.pk.column)
        with connection.cursor() as cursor:
            for start in range(0, len(obj_list), batch_size):
                chunk = obj_list[start:start + batch_size]
                set_clauses = []
                params = []
                for field in enc_fields:
                    col = connection.ops.quote_name(field.column)
                    when_parts = []
                    for obj in chunk:
                        raw_val = getattr(obj, field.attname)
                        db_val = field.get_db_prep_save(raw_val, connection=connection)
                        when_parts.append('WHEN %s THEN %s')
                        params.extend([obj.pk, db_val])
                    set_clauses.append(
                        f"{col} = CASE {pk_col} {' '.join(when_parts)} ELSE {col} END"
                    )
                in_placeholders = ', '.join(['%s'] * len(chunk))
                params.extend(obj.pk for obj in chunk)
                sql = (
                    f"UPDATE {table} SET {', '.join(set_clauses)} "
                    f"WHERE {pk_col} IN ({in_placeholders})"
                )
                cursor.execute(sql, params)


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
    bypass_id_errors = request.POST.get('bypass_id_errors') == 'on'
    if 'commit_options_submitted' in request.POST:
        skip_errors = request.POST.get('skip_errors') == 'on'
    else:
        skip_errors = request.POST.get('skip_errors', 'on') == 'on'
    if bypass_id_errors:
        skip_errors = False
    commit_scheme_id = (request.POST.get('commit_scheme_id') or '').strip()

    forced_scheme = None
    if commit_scheme_id == '__multi__':
        forced_scheme = None
    elif commit_scheme_id:
        forced_scheme = Scheme.objects.filter(pk=commit_scheme_id, branch=batch.branch).first()
    elif batch.default_scheme_id:
        forced_scheme = batch.default_scheme

    if skip_errors:
        rows_qs = batch.rows.filter(include_in_import=True).exclude(validation_status='ERROR').select_related('matched_plan')
    else:
        rows_qs = (
            batch.rows.filter(
                Q(include_in_import=True)
                | (
                    Q(validation_status='ERROR')
                    & ~Q(policy_number='')
                    & ~Q(validation_notes__startswith='Auto-excluded:')
                )
            )
            .select_related('matched_plan')
        )

    rows = list(rows_qs)
    if not rows:
        messages.warning(request, 'No eligible rows selected to commit.')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    def _clip(val, max_len):
        s = '' if val is None else str(val).strip()
        return s[:max_len]

    def _next_unique_policy_number(candidate_raw, used_numbers):
        candidate = (candidate_raw or '').strip()[:20]
        if candidate and candidate not in used_numbers:
            used_numbers.add(candidate)
            return candidate
        while True:
            gen = f'POL-{uuid.uuid4().hex[:8].upper()}'
            if gen not in used_numbers:
                used_numbers.add(gen)
                return gen

    def _chunks(seq, size=500):
        items = list(seq)
        for idx in range(0, len(items), size):
            yield items[idx:idx + size]

    policies_created = 0
    policies_updated = 0
    dependents_created = 0
    dependents_updated = 0
    scheme_cache = {s.name.strip().lower(): s for s in Scheme.objects.filter(branch=batch.branch)}
    policy_lookup = {}

    def _get_or_create_scheme(name, matched_plan=None):
        if forced_scheme is not None:
            return forced_scheme
        clean_name = (name or '').strip()
        if not clean_name:
            if matched_plan and matched_plan.scheme_id:
                return matched_plan.scheme
            return batch.default_scheme
        low = clean_name.lower()
        if low in scheme_cache:
            return scheme_cache[low]
        existing = Scheme.objects.filter(name__iexact=clean_name).first()
        if existing:
            scheme_cache[low] = existing
            return existing
        if not auto_create_schemes:
            if matched_plan and matched_plan.scheme_id:
                return matched_plan.scheme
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

    plan_cache = {}

    def _get_or_create_plan(scheme, row):
        if row.matched_plan_id:
            return row.matched_plan
        if not scheme or not row.plan_name:
            return None
        key = (scheme.pk, row.plan_name.strip().lower())
        if key in plan_cache:
            return plan_cache[key]
        existing = Plan.objects.filter(scheme=scheme, name__iexact=row.plan_name.strip()).first()
        if existing:
            plan_cache[key] = existing
            return existing
        created = Plan.objects.create(
            scheme=scheme,
            name=row.plan_name.strip()[:100],
            premium=row.retail_premium or row.underwriter_premium or Decimal('0.00'),
            main_premium=row.retail_premium or row.underwriter_premium or Decimal('0.00'),
            main_cover=row.underwriter_cover or Decimal('0.00'),
            main_uw_cover=row.underwriter_cover or Decimal('0.00'),
            main_uw_premium=row.underwriter_premium or Decimal('0.00'),
            is_active=True,
        )
        plan_cache[key] = created
        return created

    main_rows = [r for r in rows if (r.relationship_type or '').lower().startswith('main')]
    dep_rows = [r for r in rows if not (r.relationship_type or '').lower().startswith('main')]

    try:
        with transaction.atomic():
            # Pre-resolve schemes & preload existing plans, sub-branches, policies, and used policy numbers
            row_schemes = {}
            target_schemes = {}
            for r in rows:
                s = _get_or_create_scheme(r.scheme_name, matched_plan=r.matched_plan)
                if s is not None:
                    row_schemes[r.pk] = s
                    target_schemes[s.pk] = s

            target_scheme_ids = list(target_schemes.keys())
            if target_scheme_ids:
                for p in Plan.objects.filter(scheme_id__in=target_scheme_ids).order_by('id'):
                    plan_cache.setdefault((p.scheme_id, (p.name or '').strip().lower()), p)

                existing_sub_branches = {}
                for sid, sname in SchemeSubBranch.objects.filter(scheme_id__in=target_scheme_ids).values_list('scheme_id', 'name'):
                    existing_sub_branches.setdefault(sid, set()).add((sname or '').strip().lower())

                new_sub_branches = []
                for r in main_rows:
                    s = row_schemes.get(r.pk)
                    clean_sb = _clip(r.member_branch, 120)
                    if s and clean_sb:
                        sb_set = existing_sub_branches.setdefault(s.pk, set())
                        if clean_sb.lower() not in sb_set:
                            sb_set.add(clean_sb.lower())
                            new_sub_branches.append(SchemeSubBranch(scheme=s, name=clean_sb))
                if new_sub_branches:
                    SchemeSubBranch.objects.bulk_create(new_sub_branches, batch_size=100)

                existing_policies_by_key = {}
                existing_policies_by_base = {}
                for ep in (
                    Policy.objects.select_related('member', 'plan', 'scheme')
                    .filter(scheme_id__in=target_scheme_ids)
                    .order_by('id')
                ):
                    if ep.membership_number:
                        existing_policies_by_key.setdefault((ep.scheme_id, ep.membership_number.strip().upper()), ep)
                    if ep.policy_number:
                        existing_policies_by_key.setdefault((ep.scheme_id, ep.policy_number.strip().upper()), ep)
                    if ep.base_policy_number:
                        existing_policies_by_base.setdefault((ep.scheme_id, ep.base_policy_number.strip().upper()), ep)
            else:
                existing_policies_by_key = {}
                existing_policies_by_base = {}

            used_policy_numbers = set(
                Policy.objects.exclude(policy_number__isnull=True).values_list('policy_number', flat=True)
            )
            all_tier_plans = list(plan_cache.values()) + [r.matched_plan for r in rows if r.matched_plan_id]
            attach_prefetched_plan_tiers(all_tier_plans)

            policies_to_reprice = {}
            members_to_update = {}
            policies_to_update = {}
            pending_new_items = []
            pending_new_by_key = {}
            now_ts = timezone.now()

            # Pass 1: Main Member Policies (upsert by membership/policy number within target scheme)
            for r in main_rows:
                scheme = row_schemes.get(r.pk)
                if not scheme:
                    continue
                plan = _get_or_create_plan(scheme, r)
                if plan is not None and getattr(plan, '_prefetched_plan_tiers', None) is None:
                    attach_prefetched_plan_tiers([plan])

                parsed_dob = _parse_date_str(r.date_of_birth) or _extract_dob_from_partial_id(r.id_number)
                dob = parsed_dob or date(1980, 1, 1)
                raw_pol_no = (r.policy_number or '').strip()
                pol_key = raw_pol_no.upper()
                base_no = _clip(Policy.extract_base_policy_number(raw_pol_no), 50)
                clean_sub_branch = _clip(r.member_branch, 120)

                is_id_bypassed = (
                    r.validation_status == 'ERROR'
                    or (r.validation_notes or '').startswith('ID Bypassed:')
                )
                servicing_note = (
                    f"Imported with ID bypass ({r.validation_notes}) — please verify client ID number."[:500]
                    if is_id_bypassed
                    else ''
                )

                existing_policy = (
                    policy_lookup.get((scheme.pk, pol_key))
                    or existing_policies_by_key.get((scheme.pk, pol_key))
                ) if pol_key else None

                # If same policy_number appears twice inside pending_new_items, update in place
                if existing_policy is None and pol_key and (scheme.pk, pol_key) in pending_new_by_key:
                    member, p_kwargs = pending_new_by_key[(scheme.pk, pol_key)]
                    if (r.first_name or '').strip():
                        member.first_name = format_person_name(_clip(r.first_name, 255))
                    if (r.last_name or '').strip():
                        member.last_name = format_person_name(_clip(r.last_name, 255))
                    incoming_id = _clip(r.id_number, 13) or None
                    if incoming_id:
                        member.id_number = incoming_id
                    if (r.passport_number or '').strip():
                        member.passport_number = _clip(r.passport_number, 20)
                    if (r.gender or '').strip():
                        member.gender = _normalize_gender(r.gender)
                    if parsed_dob:
                        member.date_of_birth = parsed_dob
                    incoming_phone = _clip(r.phone_number, 20)
                    if incoming_phone and incoming_phone != '0000000000':
                        member.phone_number = incoming_phone
                    if (r.email or '').strip():
                        member.email = _clip(r.email, 254)
                    if (r.address or '').strip():
                        member.physical_address_line_1 = _clip(r.address, 255)
                    if (r.city or '').strip():
                        member.physical_address_city = _clip(r.city, 100)
                    if (r.postal_code or '').strip():
                        member.physical_address_postal_code = _clip(r.postal_code, 10)
                    if plan is not None:
                        p_kwargs['plan'] = plan
                        p_kwargs['cover_amount'] = plan.main_cover or plan.main_uw_cover
                        p_kwargs['premium_amount'] = plan.effective_retail_rate or plan.premium or plan.main_premium
                    else:
                        if r.underwriter_cover is not None:
                            p_kwargs['cover_amount'] = r.underwriter_cover
                        if r.retail_premium is not None:
                            p_kwargs['premium_amount'] = r.retail_premium
                    continue

                if existing_policy is not None:
                    member = existing_policy.member
                    if (r.first_name or '').strip():
                        member.first_name = format_person_name(_clip(r.first_name, 255))
                    if (r.last_name or '').strip():
                        member.last_name = format_person_name(_clip(r.last_name, 255))
                    incoming_id = _clip(r.id_number, 13) or None
                    if incoming_id:
                        member.id_number = incoming_id
                    if (r.passport_number or '').strip():
                        member.passport_number = _clip(r.passport_number, 20)
                    if (r.gender or '').strip():
                        member.gender = _normalize_gender(r.gender)
                    if parsed_dob:
                        member.date_of_birth = parsed_dob
                    elif not member.date_of_birth:
                        member.date_of_birth = dob
                    incoming_phone = _clip(r.phone_number, 20)
                    if incoming_phone and incoming_phone != '0000000000':
                        member.phone_number = incoming_phone
                    elif not (member.phone_number or '').strip():
                        member.phone_number = '0000000000'
                    if (r.email or '').strip():
                        member.email = _clip(r.email, 254)
                    if (r.address or '').strip():
                        member.physical_address_line_1 = _clip(r.address, 255)
                    if (r.city or '').strip():
                        member.physical_address_city = _clip(r.city, 100)
                    if (r.postal_code or '').strip():
                        member.physical_address_postal_code = _clip(r.postal_code, 10)
                    members_to_update[member.pk] = member

                    if plan is not None:
                        existing_policy.plan = plan
                    existing_policy.membership_number = _clip(raw_pol_no, 50)
                    existing_policy.unique_policy_number = _clip(raw_pol_no, 50)
                    if (r.underwriter_policy_number or '').strip():
                        existing_policy.underwriter_policy_number = _clip(r.underwriter_policy_number, 100)
                    if base_no:
                        existing_policy.base_policy_number = base_no
                    if clean_sub_branch:
                        existing_policy.member_branch = clean_sub_branch
                    if servicing_note:
                        existing_policy.servicing_notes = servicing_note
                    elif existing_policy.servicing_notes and 'ID bypass' in existing_policy.servicing_notes and not is_id_bypassed:
                        existing_policy.servicing_notes = ''
                    if (r.policy_status or '').strip():
                        existing_policy.status = _normalize_policy_status(r.policy_status)
                    inc_dt = _parse_date_str(r.inception_date)
                    st_dt = _parse_date_str(r.start_date) or inc_dt
                    cov_dt = _parse_date_str(r.cover_date)
                    if inc_dt:
                        existing_policy.inception_date = inc_dt
                    if st_dt:
                        existing_policy.start_date = st_dt
                    if cov_dt:
                        existing_policy.cover_date = cov_dt
                    if plan is not None:
                        existing_policy.cover_amount = plan.main_cover or plan.main_uw_cover
                        existing_policy.premium_amount = plan.effective_retail_rate or plan.premium or plan.main_premium
                    else:
                        if r.underwriter_cover is not None:
                            existing_policy.cover_amount = r.underwriter_cover
                        if r.retail_premium is not None:
                            existing_policy.premium_amount = r.retail_premium
                    existing_policy.is_complete = True
                    existing_policy.updated_at = now_ts

                    if existing_policy.pk not in policies_to_update:
                        policies_updated += 1
                    policies_to_update[existing_policy.pk] = existing_policy
                    if pol_key:
                        policy_lookup[(scheme.pk, pol_key)] = existing_policy
                else:
                    member = Member(
                        first_name=format_person_name(_clip(r.first_name or 'Unknown', 255)) or 'Unknown',
                        last_name=format_person_name(_clip(r.last_name or 'Member', 255)) or 'Member',
                        id_number=_clip(r.id_number, 13) or None,
                        passport_number=_clip(r.passport_number, 20),
                        gender=_normalize_gender(r.gender),
                        date_of_birth=dob,
                        phone_number=_clip(r.phone_number, 20) or '0000000000',
                        email=_clip(r.email, 254),
                        physical_address_line_1=_clip(r.address, 255),
                        physical_address_city=_clip(r.city, 100),
                        physical_address_postal_code=_clip(r.postal_code, 10),
                    )
                    unique_pol_no = _next_unique_policy_number(raw_pol_no, used_policy_numbers)
                    eff_base_no = base_no or _clip(Policy.extract_base_policy_number(unique_pol_no), 50)
                    p_kwargs = {
                        'scheme': scheme,
                        'plan': plan,
                        'policy_number': unique_pol_no,
                        'membership_number': _clip(raw_pol_no, 50) or unique_pol_no,
                        'underwriter_policy_number': _clip(r.underwriter_policy_number, 100),
                        'unique_policy_number': _clip(raw_pol_no, 50) or unique_pol_no,
                        'base_policy_number': eff_base_no,
                        'member_branch': clean_sub_branch,
                        'servicing_notes': servicing_note,
                        'status': _normalize_policy_status(r.policy_status),
                        'payment_method': 'EFT',
                        'eft_agreed': True,
                        'inception_date': _parse_date_str(r.inception_date),
                        'start_date': _parse_date_str(r.start_date) or _parse_date_str(r.inception_date),
                        'cover_date': _parse_date_str(r.cover_date),
                        'cover_amount': (plan.main_cover or plan.main_uw_cover) if plan is not None else (r.underwriter_cover if r.underwriter_cover is not None else Decimal('0.00')),
                        'premium_amount': (plan.effective_retail_rate or plan.premium or plan.main_premium) if plan is not None else (r.retail_premium if r.retail_premium is not None else Decimal('0.00')),
                        'is_complete': True,
                    }
                    lookup_key = (scheme.pk, pol_key) if pol_key else None
                    pending_new_items.append((member, p_kwargs, lookup_key))
                    if lookup_key:
                        pending_new_by_key[lookup_key] = (member, p_kwargs)
                    policies_created += 1

            # Flush existing updates cleanly in chunks without Case() corruption on EncryptedCharField
            if members_to_update:
                member_update_fields = [
                    'first_name', 'last_name', 'id_number', 'passport_number',
                    'gender', 'date_of_birth', 'phone_number', 'email',
                    'physical_address_line_1', 'physical_address_city', 'physical_address_postal_code',
                ]
                _safe_bulk_update(
                    Member,
                    list(members_to_update.values()),
                    member_update_fields,
                    batch_size=100,
                )
            if policies_to_update:
                Policy.objects.bulk_update(
                    list(policies_to_update.values()),
                    [
                        'plan', 'membership_number', 'unique_policy_number',
                        'underwriter_policy_number', 'base_policy_number', 'member_branch',
                        'servicing_notes', 'status', 'inception_date', 'start_date',
                        'cover_date', 'cover_amount', 'premium_amount', 'is_complete', 'updated_at',
                    ],
                    batch_size=100,
                )
                for pol_obj in policies_to_update.values():
                    if pol_obj.plan_id:
                        policies_to_reprice[pol_obj.pk] = pol_obj

            # Flush new Members & Policies in bulk
            if pending_new_items:
                new_members = [item[0] for item in pending_new_items]
                if connection.features.can_return_rows_from_bulk_insert:
                    Member.objects.bulk_create(new_members, batch_size=100)
                else:
                    # Tag whatsapp_number temporarily so MariaDB/MySQL (without INSERT RETURNING)
                    # can bulk-insert Members in batches and resolve PKs cleanly.
                    tag_prefix = f'AI{uuid.uuid4().hex[:10]}'
                    for idx, m_obj in enumerate(new_members):
                        m_obj.whatsapp_number = f'{tag_prefix}{idx:06d}'
                    Member.objects.bulk_create(new_members, batch_size=100)
                    member_id_map = dict(
                        Member.objects.filter(
                            whatsapp_number__startswith=tag_prefix
                        ).values_list('whatsapp_number', 'id')
                    )
                    for m_obj in new_members:
                        m_obj.pk = m_obj.id = member_id_map[m_obj.whatsapp_number]
                        m_obj.whatsapp_number = ''
                    Member.objects.filter(whatsapp_number__startswith=tag_prefix).update(whatsapp_number='')

                new_policies = [
                    Policy(
                        member=m_obj,
                        created_at=now_ts,
                        updated_at=now_ts,
                        **p_kwargs,
                    )
                    for m_obj, p_kwargs, _ in pending_new_items
                ]
                Policy.objects.bulk_create(new_policies, batch_size=100)

                if not connection.features.can_return_rows_from_bulk_insert:
                    pol_id_map = {}
                    for pol_no_chunk in _chunks([p.policy_number for p in new_policies], 500):
                        for p_no, p_pk in Policy.objects.filter(
                            policy_number__in=pol_no_chunk
                        ).values_list('policy_number', 'id'):
                            if p_no:
                                pol_id_map[p_no.strip().upper()] = p_pk
                    for p in new_policies:
                        p.pk = p.id = pol_id_map[p.policy_number.strip().upper()]

                for p in new_policies:
                    prefix = 'POL'
                    if p.scheme and p.scheme.name:
                        prefix = p.scheme.name[:3].upper().replace(' ', '') or 'POL'
                    p.uw_membership_number = f'{prefix}-{p.pk:06d}'
                    generated_ep = generate_easypay_number_for_policy(p)
                    if generated_ep:
                        p.easypay_number = generated_ep
                Policy.objects.bulk_update(
                    new_policies,
                    ['uw_membership_number', 'easypay_number'],
                    batch_size=100,
                )

                for p, (_, _, lookup_key) in zip(new_policies, pending_new_items):
                    if lookup_key:
                        policy_lookup[lookup_key] = p
                        existing_policies_by_key.setdefault(lookup_key, p)
                    if p.base_policy_number:
                        existing_policies_by_base.setdefault((p.scheme_id, p.base_policy_number.strip().upper()), p)
                    if p.plan_id:
                        policies_to_reprice[p.pk] = p

            # Pass 2: Link -1/-2 and /1//2 sub-policies to their parent base policy
            sub_policies_to_link = []
            for (scheme_pk, pol_key), policy in policy_lookup.items():
                base_key = (policy.base_policy_number or '').strip().upper()
                if base_key and base_key != pol_key:
                    parent = (
                        policy_lookup.get((scheme_pk, base_key))
                        or existing_policies_by_key.get((scheme_pk, base_key))
                        or existing_policies_by_base.get((scheme_pk, base_key))
                    )
                    if parent and parent.pk != policy.pk and policy.parent_policy_id != parent.pk:
                        policy.parent_policy = parent
                        sub_policies_to_link.append(policy)
            if sub_policies_to_link:
                Policy.objects.bulk_update(sub_policies_to_link, ['parent_policy'], batch_size=100)

            # Pass 3: Dependents & Spouses attached to matching Policy (upsert in memory + bulk writes)
            dep_target_policies = {}
            dep_resolved = []
            for r in dep_rows:
                scheme = row_schemes.get(r.pk) or _get_or_create_scheme(r.scheme_name, matched_plan=r.matched_plan)
                pol_key = (r.policy_number or '').strip().upper()
                if not scheme or not pol_key:
                    continue
                policy = policy_lookup.get((scheme.pk, pol_key)) or existing_policies_by_key.get((scheme.pk, pol_key))
                if not policy:
                    continue
                dep_target_policies[policy.pk] = policy
                dep_resolved.append((r, policy))

            deps_by_id = {}
            deps_by_name = {}
            if dep_target_policies:
                attach_prefetched_plan_tiers([p.plan for p in dep_target_policies.values() if p.plan_id])
                for pol_id_chunk in _chunks(dep_target_policies.keys(), 500):
                    for ed in Dependent.objects.filter(policy_id__in=pol_id_chunk).order_by('id'):
                        clean_eid = _clean_sa_id(ed.id_number)
                        if clean_eid:
                            deps_by_id.setdefault((ed.policy_id, clean_eid), ed)
                        raw_eid = (ed.id_number or '').strip().lower()
                        if raw_eid:
                            deps_by_id.setdefault((ed.policy_id, raw_eid), ed)
                        deps_by_name.setdefault(
                            (ed.policy_id, (ed.first_name or '').strip().lower(), (ed.last_name or '').strip().lower()),
                            [],
                        ).append(ed)

            spouse_members_to_update = {}
            new_dependents = []
            updated_dependents = {}

            for r, policy in dep_resolved:
                # Defensive duplicate guard: skip if person is already Main Member on this policy
                main_m = policy.member
                main_ids = {_clean_sa_id(main_m.id_number)} if _clean_sa_id(main_m.id_number) else set()
                main_names = {((main_m.first_name or '').strip().lower(), (main_m.last_name or '').strip().lower())}
                main_dobs = {main_m.date_of_birth} if main_m.date_of_birth else set()
                if _is_duplicate_of_main_member(r, main_ids, main_names, main_dobs=main_dobs):
                    continue

                dep_dob = _parse_date_str(r.date_of_birth) or _extract_dob_from_partial_id(r.id_number) or date(2000, 1, 1)
                dep_age = calculate_age(dep_dob)
                rel_low = (r.relationship_type or '').lower().strip()

                if rel_low.startswith('spouse'):
                    had_spouse = bool((main_m.spouse_first_name or '').strip())
                    main_m.spouse_first_name = format_person_name(_clip(r.first_name or main_m.spouse_first_name or 'Unknown', 100)) or 'Unknown'
                    main_m.spouse_last_name = format_person_name(_clip(r.last_name or main_m.spouse_last_name or main_m.last_name, 100))
                    if (r.id_number or '').strip():
                        main_m.spouse_id_number = _clip(r.id_number, 13)
                    if (r.passport_number or '').strip():
                        main_m.spouse_passport_number = _clip(r.passport_number, 50)
                    main_m.spouse_date_of_birth = dep_dob
                    main_m.spouse_gender = _normalize_gender(r.gender)
                    spouse_members_to_update[main_m.pk] = main_m
                    if policy.plan_id:
                        sp_tier = resolve_dependent_tier(policy.plan, 'Spouse', dep_age)
                        if sp_tier.get('premium_amount', Decimal('0.00')) > 0:
                            policies_to_reprice[policy.pk] = policy
                    if had_spouse:
                        dependents_updated += 1
                    else:
                        dependents_created += 1
                    continue

                dep_rel = 'Child' if rel_low == 'child' else 'Extended Family'
                dep_cover = r.underwriter_cover if r.underwriter_cover is not None else Decimal('0.00')
                dep_prem = Decimal('0.00')
                if policy.plan_id:
                    tier_info = resolve_dependent_tier(
                        policy.plan,
                        dep_rel,
                        dep_age,
                        selected_cover=r.underwriter_cover if dep_rel == 'Extended Family' else None,
                    )
                    plan_includes_extended = plan_includes_extended_members(policy.plan)
                    if (
                        tier_info.get('matched_tier')
                        or (dep_rel == 'Child' and not tier_info.get('out_of_age_range'))
                        or (dep_rel == 'Extended Family' and plan_includes_extended and not tier_info.get('out_of_age_range'))
                    ):
                        dep_cover = tier_info['cover_amount']
                        dep_prem = tier_info['premium_amount']

                clean_dep_id = _clean_sa_id(r.id_number)
                dep_first = format_person_name(_clip(r.first_name or 'Unknown', 255)) or 'Unknown'
                dep_last = format_person_name(_clip(r.last_name or main_m.last_name or '', 255))
                raw_dep_id_13 = _clip(r.id_number, 13)

                existing_dep = None
                if clean_dep_id:
                    existing_dep = deps_by_id.get((policy.pk, clean_dep_id))
                if not existing_dep and raw_dep_id_13:
                    existing_dep = deps_by_id.get((policy.pk, raw_dep_id_13.lower()))
                if not existing_dep:
                    for cand_dep in deps_by_name.get((policy.pk, dep_first.lower(), dep_last.lower()), ()):
                        cand_clean_id = _clean_sa_id(cand_dep.id_number)
                        if clean_dep_id and cand_clean_id and clean_dep_id != cand_clean_id:
                            continue
                        if dep_dob and cand_dep.date_of_birth and dep_dob != cand_dep.date_of_birth:
                            continue
                        existing_dep = cand_dep
                        break

                if existing_dep is not None:
                    prev_dep_prem = existing_dep.premium_amount or Decimal('0.00')
                    existing_dep.relationship = dep_rel[:50]
                    existing_dep.first_name = dep_first
                    existing_dep.last_name = dep_last
                    if raw_dep_id_13:
                        existing_dep.id_number = raw_dep_id_13
                    existing_dep.gender = _normalize_gender(r.gender)
                    existing_dep.date_of_birth = dep_dob
                    existing_dep.cover_amount = dep_cover
                    existing_dep.premium_amount = dep_prem
                    if existing_dep.pk:
                        if existing_dep.pk not in updated_dependents:
                            dependents_updated += 1
                        updated_dependents[existing_dep.pk] = existing_dep
                    if dep_prem > 0 or prev_dep_prem > 0:
                        policies_to_reprice[policy.pk] = policy
                else:
                    new_dep = Dependent(
                        policy=policy,
                        relationship=dep_rel[:50],
                        first_name=dep_first,
                        last_name=dep_last,
                        id_number=raw_dep_id_13,
                        gender=_normalize_gender(r.gender),
                        date_of_birth=dep_dob,
                        cover_amount=dep_cover,
                        premium_amount=dep_prem,
                    )
                    new_dependents.append(new_dep)
                    if clean_dep_id:
                        deps_by_id[(policy.pk, clean_dep_id)] = new_dep
                    if raw_dep_id_13:
                        deps_by_id[(policy.pk, raw_dep_id_13.lower())] = new_dep
                    deps_by_name.setdefault(
                        (policy.pk, dep_first.lower(), dep_last.lower()),
                        [],
                    ).append(new_dep)
                    if dep_prem > 0:
                        policies_to_reprice[policy.pk] = policy
                    dependents_created += 1

            if spouse_members_to_update:
                spouse_update_fields = [
                    'spouse_first_name', 'spouse_last_name', 'spouse_id_number',
                    'spouse_passport_number', 'spouse_date_of_birth', 'spouse_gender',
                ]
                _safe_bulk_update(
                    Member,
                    list(spouse_members_to_update.values()),
                    spouse_update_fields,
                    batch_size=100,
                )
            if updated_dependents:
                dep_update_fields = [
                    'relationship', 'first_name', 'last_name', 'id_number',
                    'gender', 'date_of_birth', 'cover_amount', 'premium_amount',
                ]
                _safe_bulk_update(
                    Dependent,
                    list(updated_dependents.values()),
                    dep_update_fields,
                    batch_size=100,
                )
            if new_dependents:
                Dependent.objects.bulk_create(new_dependents, batch_size=100)

            if policies_to_reprice:
                reprice_list = list(policies_to_reprice.values())
                attach_prefetched_plan_tiers([pol.plan for pol in reprice_list if pol.plan_id])
                for pol_chunk in _chunks(reprice_list, 500):
                    prefetch_related_objects(pol_chunk, 'dependents')
                repriced_policies = []
                for pol_obj in reprice_list:
                    pricing = recalculate_policy_pricing(pol_obj, save=False)
                    pol_obj.premium_amount = pricing['total_premium']
                    pol_obj.cover_amount = pricing['main_cover']
                    pol_obj.updated_at = now_ts
                    repriced_policies.append(pol_obj)
                Policy.objects.bulk_update(
                    repriced_policies,
                    ['premium_amount', 'cover_amount', 'updated_at'],
                    batch_size=100,
                )

            total_policies_committed = policies_created + policies_updated
            total_dependents_committed = dependents_created + dependents_updated
            batch.status = 'COMMITTED'
            batch.committed_policies = total_policies_committed
            batch.committed_dependents = total_dependents_committed
            batch.committed_at = timezone.now()
            update_batch_fields = ['status', 'committed_policies', 'committed_dependents', 'committed_at']
            if forced_scheme is not None and batch.default_scheme_id != forced_scheme.pk:
                batch.default_scheme = forced_scheme
                update_batch_fields.append('default_scheme')
            batch.save(update_fields=update_batch_fields)

            ImportLog.objects.create(
                import_type='ai_branch',
                category='policy',
                subtype=f'ai_{batch.ai_provider_used}',
                filename=batch.source_filename or f'AI Batch #{batch.pk}',
                records_processed=len(rows),
                records_successful=total_policies_committed + total_dependents_committed,
                records_failed=max(0, len(rows) - (total_policies_committed + total_dependents_committed)),
                status='completed',
                created_by=request.user,
            )
            scrub_committed_batch_pii(batch, loaded_row_ids=[r.pk for r in rows])
    except Exception as exc:
        logger.exception('AI branch import commit failed for batch %s', batch.pk)
        messages.error(request, f'Could not commit Batch #{batch.pk}: {exc}')
        return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)

    messages.success(
        request,
        f'Committed Batch #{batch.pk} to {batch.branch.name}: '
        f'{policies_created} policy(s) created, {policies_updated} updated; '
        f'{dependents_created} dependent(s) created, {dependents_updated} updated.',
    )
    return redirect('import_data:branch_ai_import_preview', batch_id=batch.pk)


@login_required
def branch_ai_import_export_issues(request, batch_id):
    """
    Export an Excel (.xlsx) workbook of all rows that were not loaded (errors,
    excluded rows, orphan dependents without a parent policy) and rows loaded
    with warnings, formatted for easy editing and re-upload.
    """
    if not can_use_ai_branch_import(request.user):
        raise PermissionDenied('Permission denied.')

    branches = get_user_branches(request.user)
    batch = get_object_or_404(
        BranchAIImportBatch.objects.select_related('branch', 'default_scheme'),
        pk=batch_id,
        branch__in=branches,
    )

    all_rows = list(batch.rows.select_related('matched_plan').order_by('row_number', 'id'))
    target_scheme = _resolve_batch_target_scheme(batch)

    batch_main_pol_keys = set()
    for r in all_rows:
        is_main = (r.relationship_type or '').lower().startswith('main')
        if is_main and r.include_in_import and r.validation_status != 'ERROR' and r.policy_number:
            batch_main_pol_keys.add(r.policy_number.strip().upper())

    live_pol_qs = Policy.objects.filter(scheme=target_scheme) if target_scheme else Policy.objects.filter(scheme__branch=batch.branch)
    live_pol_keys = set()
    for m_no, p_no in live_pol_qs.values_list('membership_number', 'policy_number'):
        if m_no:
            live_pol_keys.add(m_no.strip().upper())
        if p_no:
            live_pol_keys.add(p_no.strip().upper())

    not_loaded_rows = []
    warning_rows = []
    ok_count = 0

    for r in all_rows:
        is_main = (r.relationship_type or '').lower().startswith('main')
        pol_key = (r.policy_number or '').strip().upper()
        notes_low = (r.validation_notes or '').lower()

        if not r.include_in_import:
            reason = r.validation_notes or 'Excluded / unchecked from import'
            if 'auto-excluded' in notes_low:
                load_status = 'Not Loaded — Auto-Excluded Duplicate'
            elif r.validation_status == 'ERROR':
                load_status = 'Not Loaded — Error (Skipped)'
            else:
                load_status = 'Not Loaded — Excluded'
            not_loaded_rows.append((r, load_status, reason))
            continue

        if r.validation_status == 'ERROR':
            if batch.status == 'COMMITTED' and pol_key and pol_key in live_pol_keys:
                warning_rows.append((r, 'Loaded (ID/Error Bypassed)', r.validation_notes or 'Imported with bypassed validation error'))
            else:
                not_loaded_rows.append((r, 'Not Loaded — Validation Error', r.validation_notes or 'Validation error'))
            continue

        if not is_main and (not pol_key or (pol_key not in batch_main_pol_keys and pol_key not in live_pol_keys)):
            reason = (
                (r.validation_notes + '; ' if r.validation_notes and r.validation_notes != 'OK' else '')
                + f"Parent policy '{r.policy_number or '(blank)'}' not found in batch or target scheme"
            )
            not_loaded_rows.append((r, 'Not Loaded — Parent Policy Not Found', reason))
            continue

        if r.validation_status == 'WARNING':
            load_status = 'Loaded with Warning' if batch.status == 'COMMITTED' else 'Will Load with Warning'
            warning_rows.append((r, load_status, r.validation_notes or 'Warning'))
            continue

        ok_count += 1

    headers = [
        'Scheme Name', 'Member Branch', 'Policy Number', 'Underwriter Policy Number',
        'Relationship Type', 'Full Names', 'Surname', 'ID Number', 'Passport Number',
        'Date Of Birth', 'Gender', 'Cellphone', 'Email', 'Address 1', 'City',
        'Province', 'Postal Code', 'Inception Date', 'Policy Status', 'Plan Name',
        'Underwriter Cover', 'Retail Premium', 'Load Status', 'Validation Status',
        'Warning / Error Reason', 'Source Sheet', 'Source Row',
    ]
    text_col_indices = {
        headers.index('ID Number') + 1,
        headers.index('Passport Number') + 1,
        headers.index('Cellphone') + 1,
        headers.index('Postal Code') + 1,
    }

    def _build_row_values(row_obj, load_status, reason):
        return [
            row_obj.scheme_name or '',
            row_obj.member_branch or '',
            row_obj.policy_number or '',
            row_obj.underwriter_policy_number or '',
            row_obj.relationship_type or '',
            row_obj.first_name or '',
            row_obj.last_name or '',
            row_obj.id_number or '',
            row_obj.passport_number or '',
            row_obj.date_of_birth or '',
            row_obj.gender or '',
            row_obj.phone_number or '',
            row_obj.email or '',
            row_obj.address or '',
            row_obj.city or '',
            row_obj.province or '',
            row_obj.postal_code or '',
            row_obj.inception_date or '',
            row_obj.policy_status or '',
            (row_obj.matched_plan.name if row_obj.matched_plan_id else row_obj.plan_name) or '',
            float(row_obj.underwriter_cover) if row_obj.underwriter_cover is not None else '',
            float(row_obj.retail_premium) if row_obj.retail_premium is not None else '',
            load_status,
            row_obj.validation_status or '',
            reason or '',
            row_obj.sheet_name or '',
            row_obj.row_number,
        ]

    def _write_issue_sheet(ws, entries, header_hex):
        ws.append(headers)
        header_fill = PatternFill(start_color=header_hex, end_color=header_hex, fill_type='solid')
        header_font = Font(color='FFFFFF', bold=True)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='left', vertical='center')

        for r_idx, (row_obj, load_status, reason) in enumerate(entries, start=2):
            vals = _build_row_values(row_obj, load_status, reason)
            for col_idx, val in enumerate(vals, start=1):
                c = ws.cell(row=r_idx, column=col_idx, value=val)
                if col_idx in text_col_indices:
                    c.number_format = '@'

        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{max(1, len(entries) + 1)}'
        for col_idx, col_name in enumerate(headers, start=1):
            max_len = len(col_name) + 3
            if col_name in ('Warning / Error Reason', 'Address 1', 'Plan Name', 'Load Status'):
                max_len = max(max_len, 34)
            elif col_name in ('ID Number', 'Policy Number', 'Full Names', 'Surname', 'Email'):
                max_len = max(max_len, 20)
            ws.column_dimensions[get_column_letter(col_idx)].width = min(max_len, 48)

    wb = Workbook()
    ws_not_loaded = wb.active
    ws_not_loaded.title = 'Not Loaded & Errors'
    _write_issue_sheet(ws_not_loaded, not_loaded_rows, '9F1239')

    ws_warnings = wb.create_sheet('Warnings')
    _write_issue_sheet(ws_warnings, warning_rows, 'B45309')

    ws_summary = wb.create_sheet('Summary')
    summary_rows = [
        ('AI Import Batch ID', batch.pk),
        ('Branch', batch.branch.name),
        ('Target Scheme', target_scheme.name if target_scheme else (batch.default_scheme.name if batch.default_scheme else 'Multi-Scheme')),
        ('Source Filename', batch.source_filename or ''),
        ('Batch Status', batch.get_status_display()),
        ('Total Staged Rows', len(all_rows)),
        ('Valid (OK)', ok_count),
        ('Warnings', len(warning_rows)),
        ('Not Loaded / Errors', len(not_loaded_rows)),
        ('Note', 'Fix the rows on the "Not Loaded & Errors" tab and re-upload into AI Branch Importer — existing policies update cleanly in place without creating duplicates.'),
    ]
    ws_summary.append(['Metric', 'Value'])
    sum_fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
    sum_font = Font(color='FFFFFF', bold=True)
    for c_idx in (1, 2):
        cell = ws_summary.cell(row=1, column=c_idx)
        cell.fill = sum_fill
        cell.font = sum_font
    for metric, val in summary_rows:
        ws_summary.append([metric, val])
    ws_summary.column_dimensions['A'].width = 26
    ws_summary.column_dimensions['B'].width = 90

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    resp = HttpResponse(
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    resp['Content-Disposition'] = f'attachment; filename="ai_import_batch_{batch.pk}_issues.xlsx"'
    return resp
