"""Services for Branch Book Quoting: template generation, parsing, rule matching, retention & Excel export."""

from __future__ import annotations

from collections import defaultdict
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import io
import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from branches.models import Branch, BranchBookQuote, BranchBookQuoteRow
from members.services_main_member_replacement import derive_dob_from_sa_id
from members.services_policy_pricing import calculate_age
from schemes.models import Plan
from settings_app.models import PlanMemberTier


RETENTION_DAYS = 90
CENT = Decimal('0.01')
ZERO = Decimal('0.00')


def _q2(val) -> Decimal:
    return Decimal(str(val or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def apply_markup_pct(amount: Decimal, markup_pct: Decimal) -> Decimal:
    amt = _q2(amount)
    pct = Decimal(str(markup_pct or 0))
    if amt <= ZERO or pct <= ZERO:
        return amt
    factor = Decimal('1') + (pct / Decimal('100'))
    return _q2((amt * factor).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def mask_sa_id(raw_id: str | None) -> str:
    """Return masked 13-digit SA ID (e.g. 700101******1) or blank so raw PII is never stored."""
    digits = re.sub(r'\D', '', str(raw_id or '').strip())
    if len(digits) == 13:
        return f'{digits[:6]}******{digits[-1]}'
    return ''


def purge_expired_quotes(branch: Branch | None = None, *, dry_run: bool = False) -> tuple[int, list[str]]:
    """
    Delete non-taken-up BranchBookQuote records whose 90-day retention window has elapsed.
    Returns (count, list_of_reference_codes).
    """
    qs = BranchBookQuote.objects.filter(status='quoted', expires_at__lte=timezone.now())
    if branch is not None:
        qs = qs.filter(branch=branch)
    refs = list(qs.values_list('reference_code', flat=True))
    count = len(refs)
    if count and not dry_run:
        qs.delete()
    return count, refs


def get_branch_master_plans_with_tiers(branch: Branch) -> list[Plan]:
    """
    Load active master templates scoped to `branch` (fallback to global active masters),
    deduplicated by (underwriter, code/name), with `plan._prefetched_member_tiers` attached.
    """
    candidates = list(
        Plan.objects.select_related('scheme')
        .filter(is_master_template=True, is_active=True)
        .filter(Q(master_branch=branch) | Q(scheme__branch=branch))
        .order_by('id')
    )
    if not candidates:
        candidates = list(
            Plan.objects.select_related('scheme')
            .filter(is_master_template=True, is_active=True, catalog_scope='global')
            .order_by('id')
        )

    candidates.sort(
        key=lambda p: (
            0 if (p.scheme_id and 'master templates' in (p.scheme.name or '').lower()) else 1,
            p.pk,
        )
    )
    deduped: list[Plan] = []
    seen_keys: set[tuple[str, str]] = set()
    for mp in candidates:
        uw = (mp.underwriter or '').strip().upper() or 'UNASSIGNED'
        code = (mp.template_code or '').strip().upper()
        key = (uw, f'CODE:{code}' if code else f'NAME:{(mp.name or "").strip().lower()}')
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(mp)

    tier_map: dict[int, list[PlanMemberTier]] = defaultdict(list)
    if deduped:
        for t in PlanMemberTier.objects.filter(plan_id__in=[p.pk for p in deduped]).order_by('id'):
            tier_map[t.plan_id].append(t)
    for mp in deduped:
        mp._prefetched_member_tiers = tier_map.get(mp.pk, [])
    return deduped


def get_branch_underwriters(branch: Branch) -> list[dict]:
    """Return distinct underwriters and their waiting periods from branch master plans."""
    masters = get_branch_master_plans_with_tiers(branch)
    grouped: dict[str, dict] = {}
    for mp in masters:
        uw = (mp.underwriter or '').strip() or 'Unassigned'
        key = uw.upper()
        entry = grouped.setdefault(key, {'underwriter': uw, 'waiting_periods': set(), 'plan_count': 0})
        entry['waiting_periods'].add(int(mp.waiting_period or 0))
        entry['plan_count'] += 1
    result = []
    for entry in sorted(grouped.values(), key=lambda x: x['underwriter'].upper()):
        result.append({
            'underwriter': entry['underwriter'],
            'waiting_periods': sorted(entry['waiting_periods']),
            'plan_count': entry['plan_count'],
        })
    return result


def build_quote_template_workbook() -> Workbook:
    """Build a styled copy-paste / upload Excel template for prospective book quoting."""
    wb = Workbook()
    navy_fill = PatternFill(fill_type='solid', fgColor='1B365D')
    sub_fill = PatternFill(fill_type='solid', fgColor='EEF2F7')
    zebra_fill = PatternFill(fill_type='solid', fgColor='F8FAFC')
    hdr_font = Font(bold=True, size=11, color='FFFFFF')
    title_font = Font(bold=True, size=13, color='1B365D')
    normal_font = Font(size=10, color='0F172A')
    thin = Side(style='thin', color='CBD5E1')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws = wb.active
    ws.title = 'Quote Data'
    headers = ['Policy Number', 'Member Type', 'Name', 'Surname', 'ID Number', 'Date of Birth', 'Cover Amount']
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.fill = navy_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal='left', vertical='center')
        cell.border = border
    ws.row_dimensions[1].height = 24

    samples = [
        ('POL-001', 'Main Member', 'John', 'Mokoena', '8005145000081', '1980-05-14', 15000),
        ('POL-001', 'Spouse', 'Mary', 'Mokoena', '8208220000082', '1982-08-22', 15000),
        ('POL-001', 'Child', 'Lerato', 'Mokoena', '', '2012-03-10', 15000),
        ('POL-001', 'Extended Family', 'Gogo', 'Mokoena', '5411010000084', '1954-11-01', 15000),
        ('POL-002', 'Main Member', 'David', 'Ndlovu', '6002195000085', '1960-02-19', 20000),
        ('POL-003', 'Main Member', 'Sarah', 'Dlamini', '9107040000086', '1991-07-04', 10000),
    ]
    for r_idx, vals in enumerate(samples, start=2):
        for c_idx, val in enumerate(vals, start=1):
            cell = ws.cell(row=r_idx, column=c_idx, value=val)
            cell.font = normal_font
            cell.border = border
            if r_idx % 2 == 1:
                cell.fill = zebra_fill
            if c_idx == 7:
                cell.number_format = '"R "#,##0'
            elif c_idx in (5, 6):
                cell.number_format = '@'

    ws.freeze_panes = 'A2'
    for col_idx, width in enumerate((18, 18, 18, 20, 18, 16, 16), start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    ws_info = wb.create_sheet(title='Instructions')
    ws_info['A1'] = 'Legacy Core — Branch Book Quote Template'
    ws_info['A1'].font = title_font
    ws_info['A1'].fill = sub_fill
    ws_info.merge_cells('A1:B1')
    ws_info.row_dimensions[1].height = 28

    instructions = [
        ('How to Use', 'Replace the sample rows on the "Quote Data" sheet and either upload this .xlsx/.csv file OR copy-paste the rows directly into the Book Quoting tab.'),
        ('Columns', 'Policy Number | Member Type | Name | Surname | ID Number | Date of Birth | Cover Amount'),
        ('Member Type', 'Accepted values: Main Member, Spouse, Child, Extended Family (variations like Main, Dep, Parent, Mother, Father, Brother, Sister are recognized automatically). If left blank on dependent rows, age 0–21 is automatically classified as Child and over 21 as Extended Family.'),
        ('ID Number', 'Optional when Date of Birth is provided. Accepts a 13-digit SA ID number (stored as text in Excel and auto-masked on save — raw IDs are never stored).'),
        ('Date of Birth', 'Optional when a 13-digit SA ID is provided. Accepts a Date of Birth (YYYY-MM-DD or DD/MM/YYYY) or an integer Age (e.g. 42).'),
        ('Automatic Rules', 'Blank Member Type rows aged 0–21 are classified as Child and over 21 as Extended Family. Children aged over 21 are automatically reclassified as Extended Family. Extra spouses beyond 1 are counted as Extended Family. If an exact cover band is unavailable, the next higher cover band is used and flagged.'),
        ('Retention (POPIA)', 'Quotes not marked as Taken Up are automatically deleted after 3 months (90 days). Raw 13-digit SA ID numbers are masked immediately when quoted.'),
    ]
    for idx, (label, text) in enumerate(instructions, start=3):
        c1 = ws_info.cell(row=idx, column=1, value=label)
        c2 = ws_info.cell(row=idx, column=2, value=text)
        c1.font = Font(bold=True, size=10, color='1B365D')
        c2.font = normal_font
        c2.alignment = Alignment(wrap_text=True, vertical='top')
        c1.alignment = Alignment(vertical='top')
        ws_info.row_dimensions[idx].height = 36
    ws_info.column_dimensions['A'].width = 22
    ws_info.column_dimensions['B'].width = 88

    return wb


def _parse_money(raw) -> Decimal:
    s = str(raw or '').strip()
    if not s:
        return ZERO
    s = re.sub(r'[Rr\s,]', '', s)
    if s.lower().endswith('k') and re.fullmatch(r'\d+(?:\.\d+)?k', s.lower()):
        return _q2(Decimal(s[:-1]) * Decimal('1000'))
    try:
        return _q2(Decimal(s))
    except (InvalidOperation, ValueError):
        return ZERO


def _parse_dob_or_age(raw) -> tuple[date | None, int | None, str]:
    """Return (dob, age, masked_id)."""
    if raw is None:
        return None, None, ''
    if isinstance(raw, datetime):
        dob = raw.date()
        return dob, calculate_age(dob), ''
    if isinstance(raw, date):
        return raw, calculate_age(raw), ''

    text = str(raw).strip().lstrip("'").strip()
    if not text:
        return None, None, ''

    # 13-digit SA ID
    digits = re.sub(r'\D', '', text)
    if len(digits) == 13:
        dob = derive_dob_from_sa_id(digits)
        return dob, (calculate_age(dob) if dob else None), mask_sa_id(digits)

    # Plain integer age
    if re.fullmatch(r'\d{1,3}', text):
        age_val = int(text)
        if 0 <= age_val <= 115:
            return None, age_val, ''

    # Date formats
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%Y/%m/%d', '%d-%m-%Y', '%Y-%m-%d %H:%M:%S', '%m/%d/%Y', '%m-%d-%Y'):
        try:
            dob = datetime.strptime(text, fmt).date()
            return dob, calculate_age(dob), ''
        except ValueError:
            continue

    return None, None, ''


def _normalize_role(raw: str) -> str:
    low = re.sub(r'\s+', ' ', str(raw or '').strip().lower())
    if not low:
        return ''
    if any(k in low for k in ('main', 'principal', 'policyholder', 'a main')):
        return 'main'
    if any(k in low for k in ('spouse', 'wife', 'husband', 'partner')):
        return 'spouse'
    if any(k in low for k in ('child', 'son', 'daughter', 'minor', 'dependant child')):
        return 'child'
    return 'extended'


_HEADER_ALIASES = {
    'policy': ('policy number', 'policy no', 'policy #', 'policy_no', 'policy_number', 'membership no', 'membership number', 'pol no', 'ref'),
    'role': ('member type', 'role', 'relationship', 'relation', 'member_type', 'type'),
    'full_name': ('full name', 'fullname', 'fullnames', 'member name', 'names'),
    'first_name': ('first name', 'firstname', 'first_name', 'first names', 'given name', 'name'),
    'last_name': ('last name', 'lastname', 'last_name', 'surname', 'family name'),
    'id_number': ('id number', 'id no', 'id_number', 'sa id', 'id', 'identity number', 'id number or dob', 'id/dob'),
    'dob': ('date of birth', 'dob', 'date_of_birth', 'birth date', 'birthdate'),
    'age': ('age', 'current age'),
    'cover': ('cover amount', 'cover', 'sum assured', 'benefit', 'payout', 'uw cover', 'uw cover amount'),
}


def _detect_header_map(row_vals: list[str]) -> dict[str, int] | None:
    normed = [re.sub(r'\s+', ' ', str(v or '').strip().lower()) for v in row_vals]
    col_map: dict[str, int] = {}
    for idx, cell in enumerate(normed):
        if not cell:
            continue
        for field, aliases in _HEADER_ALIASES.items():
            if field in col_map:
                continue
            if cell in aliases or any(cell == a for a in aliases):
                col_map[field] = idx
                break
    if 'policy' in col_map or 'cover' in col_map or ('role' in col_map and ('id_number' in col_map or 'dob' in col_map)):
        return col_map
    return None


def _extract_raw_rows(*, raw_text: str = '', uploaded_file=None) -> list[list]:
    if uploaded_file is not None:
        name = (getattr(uploaded_file, 'name', '') or '').lower()
        data = uploaded_file.read()
        if name.endswith(('.xlsx', '.xlsm')):
            wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            ws = wb['Quote Data'] if 'Quote Data' in wb.sheetnames else wb.active
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            wb.close()
            return rows
        text = data.decode('utf-8-sig', errors='replace')
        sample = text[:2048]
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t') if sample else csv.excel
        return list(csv.reader(io.StringIO(text), dialect))

    text = (raw_text or '').strip()
    if not text:
        return []
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    delim = '\t' if '\t' in lines[0] else (';' if ';' in lines[0] else ',')
    return list(csv.reader(io.StringIO('\n'.join(lines)), delimiter=delim))


def parse_quote_input(*, raw_text: str = '', uploaded_file=None) -> list[dict]:
    """
    Parse pasted TSV/CSV text or uploaded .xlsx/.csv file into grouped policy specs.
    Raises ValidationError when no usable rows are found.
    """
    raw_rows = _extract_raw_rows(raw_text=raw_text, uploaded_file=uploaded_file)
    non_empty = [r for r in raw_rows if any(c is not None and str(c).strip() != '' for c in r)]
    if not non_empty:
        raise ValidationError('Please paste policy rows or upload an Excel/CSV file.')

    header_map = _detect_header_map([str(c or '') for c in non_empty[0]])
    data_rows = non_empty[1:] if header_map is not None else non_empty
    if header_map is None:
        max_cols = max((len(r) for r in data_rows), default=0)
        if max_cols >= 7:
            header_map = {'policy': 0, 'role': 1, 'first_name': 2, 'last_name': 3, 'id_number': 4, 'dob': 5, 'cover': 6}
        elif max_cols == 6:
            header_map = {'policy': 0, 'role': 1, 'first_name': 2, 'last_name': 3, 'id_number': 4, 'cover': 5}
        else:
            header_map = {'policy': 0, 'role': 1, 'full_name': 2, 'id_number': 3, 'cover': 4}

    if not data_rows:
        raise ValidationError('No policy data rows found below the header row.')

    def _get(row, field):
        idx = header_map.get(field)
        if idx is None or idx >= len(row):
            return ''
        return row[idx]

    grouped: dict[str, dict] = {}
    order: list[str] = []
    today = timezone.localdate()

    for row_idx, row in enumerate(data_rows, start=1):
        pol_ref = str(_get(row, 'policy') or '').strip()
        if not pol_ref:
            pol_ref = f'ROW-{row_idx}'
        key = pol_ref.upper()

        role = _normalize_role(_get(row, 'role'))
        full_name = str(_get(row, 'full_name') or '').strip()
        if not full_name:
            fn = str(_get(row, 'first_name') or '').strip()
            ln = str(_get(row, 'last_name') or '').strip()
            full_name = f'{fn} {ln}'.strip()

        id_raw = _get(row, 'id_number')
        dob_raw = _get(row, 'dob')
        age_raw = _get(row, 'age')

        dob_id, age_id, masked_id = _parse_dob_or_age(id_raw)
        dob_col, age_col, masked_dob = _parse_dob_or_age(dob_raw)
        masked_id = masked_id or masked_dob
        future_dob_fixed = False
        if dob_col is not None and dob_col > today and dob_id is not None and dob_id <= today:
            dob = dob_id
            age = age_id
            future_dob_fixed = True
        elif (
            dob_col is not None
            and dob_id is not None
            and dob_id <= today
            and dob_col.year == dob_id.year
            and dob_col.month == dob_id.day
            and dob_col.day == dob_id.month
        ):
            # Excel US/SA locale swapped day & month — prefer the valid SA ID DOB
            dob = dob_id
            age = age_id
        else:
            dob = dob_col if dob_col is not None else dob_id
            age = age_col if age_col is not None else age_id
        if age is None and age_raw:
            _, age, _ = _parse_dob_or_age(age_raw)

        cover = _parse_money(_get(row, 'cover'))

        if key not in grouped:
            grouped[key] = {
                'policy_ref': pol_ref,
                'rows': [],
            }
            order.append(key)

        grouped[key]['rows'].append({
            'role': role,
            'full_name': full_name,
            'masked_id': masked_id,
            'dob': dob,
            'age': age,
            'cover': cover,
            'future_dob_fixed': future_dob_fixed,
        })

    policies: list[dict] = []
    for key in order:
        bucket = grouped[key]
        rows = bucket['rows']

        # Pass 1: select explicit Main Member first regardless of row order; else first row
        main_idx = next((i for i, r in enumerate(rows) if r['role'] == 'main'), None)
        parse_notes: list[str] = []
        if main_idx is None:
            main_idx = 0
            if len(rows) > 1:
                parse_notes.append('No explicit Main Member row; used first row as Main Member.')

        main_row = rows[main_idx]
        main_cov = main_row['cover'] if main_row['cover'] > ZERO else ZERO
        spouse_count = 0
        children_count = 0
        extended_members: list[dict] = []
        auto_child_count = 0
        any_future_dob_fixed = any(r['future_dob_fixed'] for r in rows)

        # Pass 2: classify all other rows
        for i, r in enumerate(rows):
            if i == main_idx:
                continue
            r_role = r['role']
            r_age = r['age']
            r_cover = r['cover']
            if r_role == 'spouse':
                if spouse_count == 0:
                    spouse_count = 1
                else:
                    extended_members.append({'age': r_age, 'cover': float(r_cover or main_cov)})
                    parse_notes.append('Extra spouse counted as Extended Family.')
            elif r_role == 'child':
                if r_age is not None and r_age > 21:
                    extended_members.append({'age': r_age, 'cover': float(r_cover or main_cov)})
                    parse_notes.append(f'Child age {r_age} (>21) reclassified as Extended Family.')
                else:
                    children_count += 1
            elif r_role == '':
                if r_age is not None and 0 <= r_age <= 21:
                    children_count += 1
                    auto_child_count += 1
                else:
                    extended_members.append({'age': r_age, 'cover': float(r_cover)})
            else:
                # Explicit extended, or a second 'main' row on the same policy
                extended_members.append({'age': r_age, 'cover': float(r_cover)})

        if auto_child_count > 0:
            parse_notes.append(f'{auto_child_count} blank-type dependent(s) age <= 21 auto-classified as Child.')
        if any_future_dob_fixed:
            parse_notes.append('Future Date of Birth corrected from SA ID.')

        if main_cov <= ZERO:
            for ext in extended_members:
                if ext['cover'] > 0:
                    main_cov = _q2(ext['cover'])
                    break

        # Default extended cover to main requested cover when blank
        for ext in extended_members:
            if not ext['cover'] or ext['cover'] <= 0:
                ext['cover'] = float(main_cov)

        policies.append({
            'policy_ref': bucket['policy_ref'],
            'main_member_name': main_row['full_name'],
            'main_id_masked': main_row['masked_id'],
            'main_dob': main_row['dob'],
            'main_age': main_row['age'],
            'requested_cover': main_cov,
            'spouse_count': spouse_count,
            'children_count': children_count,
            'extended_members': extended_members,
            'parse_notes': parse_notes,
        })

    if not policies:
        raise ValidationError('No valid policies could be parsed from the supplied data.')
    return policies


def _get_paid_extended_tiers(plan: Plan) -> list[PlanMemberTier]:
    tiers = getattr(plan, '_prefetched_member_tiers', None)
    if tiers is None:
        tiers = list(PlanMemberTier.objects.filter(plan=plan))
    out = []
    for t in tiers:
        ut = (t.user_type or '').strip().lower()
        if ('ext' in ut or 'parent' in ut or 'member' in ut) and ut not in ('main', 'main member', 'spouse', 'child'):
            if _q2(t.wholesale_rate) > ZERO:
                out.append(t)
    return out


def _match_extended_tier(ext_tiers: list[PlanMemberTier], ext_age: int | None, target_cover: Decimal) -> PlanMemberTier | None:
    if not ext_tiers:
        return None
    if ext_age is not None:
        age_hits = [t for t in ext_tiers if int(t.age_from or 0) <= ext_age <= int(t.age_to or 99)]
    else:
        age_hits = list(ext_tiers)
    if not age_hits:
        return None
    # Exact cover, else smallest >= target, else largest <= target
    exact = [t for t in age_hits if _q2(t.cover) == target_cover]
    if exact:
        return sorted(exact, key=lambda t: (_q2(t.wholesale_rate), t.pk))[0]
    higher = [t for t in age_hits if _q2(t.cover) > target_cover]
    if higher:
        return sorted(higher, key=lambda t: (_q2(t.cover), _q2(t.wholesale_rate), t.pk))[0]
    return sorted(age_hits, key=lambda t: (-_q2(t.cover), _q2(t.wholesale_rate), t.pk))[0]


def evaluate_policy_against_plans(
    policy_spec: dict,
    plans: list[Plan],
    *,
    markup_pct: Decimal = ZERO,
) -> dict | None:
    """
    Find the cheapest eligible master plan in `plans` for `policy_spec`.
    Returns a pricing dict or None if no plan in `plans` is eligible.
    """
    main_age = policy_spec.get('main_age')
    req_cover = _q2(policy_spec.get('requested_cover') or ZERO)
    spouse_cnt = int(policy_spec.get('spouse_count') or 0)
    children_cnt = int(policy_spec.get('children_count') or 0)
    ext_members = list(policy_spec.get('extended_members') or [])
    ext_cnt = len(ext_members)

    best = None
    best_sort = None

    for plan in plans:
        age_from = int(plan.main_age_from or 0)
        age_to = int(plan.main_age_to or 0)
        if main_age is not None and age_to > 0 and not (age_from <= main_age <= age_to):
            continue

        plan_cover = _q2(plan.main_cover or ZERO)
        if req_cover > ZERO and plan_cover < req_cover:
            continue

        sp_allowed = int(plan.spouses_allowed or 0)
        ch_allowed = int(plan.children_allowed or 0)
        ext_allowed = int(plan.extended_allowed or 0)
        total_ext_sp = int(plan.total_extended_and_spouse_allowed or 0)
        paid_ext_tiers = _get_paid_extended_tiers(plan)

        notes: list[str] = []
        if req_cover > ZERO and plan_cover > req_cover:
            notes.append(f'Cover rounded up from R{req_cover:,.0f} to R{plan_cover:,.0f}.')

        if spouse_cnt > sp_allowed:
            continue
        if children_cnt > ch_allowed:
            continue

        ext_binder_total = ZERO
        ext_ws_total = ZERO

        if ext_cnt > 0:
            if paid_ext_tiers:
                if ext_allowed > 0 and ext_cnt > ext_allowed:
                    continue
                failed_ext = False
                for ext in ext_members:
                    ext_age = ext.get('age')
                    ext_cov = _q2(ext.get('cover') or plan_cover)
                    if plan_cover > ZERO and ext_cov > plan_cover:
                        ext_cov = plan_cover
                    tier = _match_extended_tier(paid_ext_tiers, ext_age, ext_cov)
                    if tier is None:
                        failed_ext = True
                        break
                    t_bnd = _q2(tier.binder_rate or tier.underwriter_premium or ZERO)
                    t_ws_raw = _q2(tier.wholesale_rate or ZERO)
                    t_ws = apply_markup_pct(t_ws_raw, markup_pct)
                    ext_binder_total += t_bnd
                    ext_ws_total += t_ws
                if failed_ext:
                    continue
            elif ext_allowed > 0 or total_ext_sp > 0:
                if total_ext_sp > 0 and getattr(plan, 'spouse_counts_as_extended', False):
                    if (spouse_cnt + ext_cnt) > total_ext_sp:
                        continue
                elif ext_allowed > 0 and ext_cnt > ext_allowed:
                    continue
                elif total_ext_sp > 0 and ext_cnt > total_ext_sp:
                    continue
            else:
                continue

        base_bnd = _q2(plan.effective_binder_rate)
        base_ws_raw = _q2(plan.effective_wholesale_rate)
        base_ws = apply_markup_pct(base_ws_raw, markup_pct)
        total_bnd = base_bnd + ext_binder_total
        total_ws = base_ws + ext_ws_total
        cover_diff = plan_cover - req_cover if req_cover > ZERO else ZERO

        sort_key = (total_ws, cover_diff, plan_cover, plan.pk)
        if best_sort is None or sort_key < best_sort:
            best_sort = sort_key
            best = {
                'plan': plan,
                'underwriter': (plan.underwriter or '').strip() or 'Unassigned',
                'plan_code': (plan.template_code or '').strip(),
                'plan_name': (plan.name or '').strip(),
                'waiting_period': int(plan.waiting_period or 0),
                'matched_cover': plan_cover,
                'base_binder_rate': base_bnd,
                'base_wholesale_rate': base_ws,
                'extended_binder_total': ext_binder_total,
                'extended_wholesale_total': ext_ws_total,
                'total_binder_rate': total_bnd,
                'total_wholesale_rate': total_ws,
                'branch_margin': total_ws - total_bnd,
                'notes': notes,
            }

    return best


def run_book_quote(
    quote: BranchBookQuote,
    parsed_policies: list[dict] | None = None,
) -> BranchBookQuote:
    """
    Evaluate all policies in `quote` across every active (underwriter, waiting_period)
    plan group on `quote.branch`, persist the comparison table and selected rows.
    """
    if parsed_policies is None:
        parsed_policies = [
            {
                'policy_ref': r.policy_ref,
                'main_member_name': r.main_member_name,
                'main_id_masked': r.main_id_masked,
                'main_dob': r.main_dob,
                'main_age': r.main_age,
                'requested_cover': _q2(r.requested_cover),
                'spouse_count': int(r.spouse_count or 0),
                'children_count': int(r.children_count or 0),
                'extended_members': list(r.extended_members_json or []),
                'parse_notes': [],
            }
            for r in quote.rows.all().order_by('row_order', 'id')
        ]

    masters = get_branch_master_plans_with_tiers(quote.branch)
    groups: dict[tuple[str, int], list[Plan]] = defaultdict(list)
    group_display_name: dict[tuple[str, int], str] = {}
    for mp in masters:
        uw_name = (mp.underwriter or '').strip() or 'Unassigned'
        wp = int(mp.waiting_period or 0)
        gkey = (uw_name.upper(), wp)
        groups[gkey].append(mp)
        group_display_name[gkey] = uw_name

    markup_pct = Decimal(str(quote.markup_pct or 0))
    uw_mode = quote.underwriter_mode
    selected_uw = (quote.selected_underwriter or '').strip().upper()
    wp_pref = str(quote.waiting_period_preference or 'any').strip()

    def _group_matches_filter(gkey: tuple[str, int]) -> bool:
        g_uw, g_wp = gkey
        if uw_mode == 'specific' and selected_uw and g_uw != selected_uw:
            return False
        if wp_pref in ('3', '6') and g_wp != int(wp_pref):
            return False
        return True

    comparison_buckets: dict[tuple[str, int], dict] = {
        gkey: {
            'underwriter': group_display_name[gkey],
            'waiting_period': gkey[1],
            'quoted': 0,
            'unquoted': 0,
            'total_binder': ZERO,
            'total_wholesale': ZERO,
            'total_margin': ZERO,
        }
        for gkey in sorted(groups.keys())
    }
    auto_bucket = {
        'underwriter': 'Cheapest Mix (Auto)',
        'waiting_period': None,
        'quoted': 0,
        'unquoted': 0,
        'total_binder': ZERO,
        'total_wholesale': ZERO,
        'total_margin': ZERO,
    }

    new_rows: list[BranchBookQuoteRow] = []
    tot_policies = len(parsed_policies)
    tot_lives = 0
    quoted_cnt = 0
    unquoted_cnt = 0
    tot_binder = ZERO
    tot_ws = ZERO

    for idx, spec in enumerate(parsed_policies, start=1):
        ext_members = list(spec.get('extended_members') or [])
        ext_cnt = len(ext_members)
        lives = 1 + int(spec.get('spouse_count') or 0) + int(spec.get('children_count') or 0) + ext_cnt
        tot_lives += lives

        options_by_group: dict[tuple[str, int], dict] = {}
        all_alternatives: list[dict] = []

        for gkey, gplans in sorted(groups.items()):
            res = evaluate_policy_against_plans(spec, gplans, markup_pct=markup_pct)
            bucket = comparison_buckets[gkey]
            if res is not None:
                options_by_group[gkey] = res
                bucket['quoted'] += 1
                bucket['total_binder'] += res['total_binder_rate']
                bucket['total_wholesale'] += res['total_wholesale_rate']
                bucket['total_margin'] += res['branch_margin']
                all_alternatives.append({
                    'underwriter': res['underwriter'],
                    'waiting_period': res['waiting_period'],
                    'plan_code': res['plan_code'],
                    'plan_name': res['plan_name'],
                    'total_wholesale_rate': f"{res['total_wholesale_rate']:.2f}",
                    'total_binder_rate': f"{res['total_binder_rate']:.2f}",
                })
            else:
                bucket['unquoted'] += 1

        if options_by_group:
            cheapest_any = min(
                options_by_group.values(),
                key=lambda r: (r['total_wholesale_rate'], r['matched_cover'], r['plan'].pk),
            )
            auto_bucket['quoted'] += 1
            auto_bucket['total_binder'] += cheapest_any['total_binder_rate']
            auto_bucket['total_wholesale'] += cheapest_any['total_wholesale_rate']
            auto_bucket['total_margin'] += cheapest_any['branch_margin']
        else:
            auto_bucket['unquoted'] += 1

        filtered_options = [res for gkey, res in options_by_group.items() if _group_matches_filter(gkey)]
        chosen = (
            min(filtered_options, key=lambda r: (r['total_wholesale_rate'], r['matched_cover'], r['plan'].pk))
            if filtered_options
            else None
        )

        row_notes = list(spec.get('parse_notes') or [])
        if chosen is not None:
            row_notes.extend(chosen['notes'])
            if spec.get('main_age') is None:
                row_notes.append('Missing main member age/DOB — please verify age band.')
            row_status = 'warning' if row_notes else 'quoted'
            quoted_cnt += 1
            tot_binder += chosen['total_binder_rate']
            tot_ws += chosen['total_wholesale_rate']
            new_rows.append(
                BranchBookQuoteRow(
                    quote=quote,
                    row_order=idx,
                    policy_ref=spec['policy_ref'],
                    main_member_name=spec.get('main_member_name') or '',
                    main_id_masked=spec.get('main_id_masked') or '',
                    main_dob=spec.get('main_dob'),
                    main_age=spec.get('main_age'),
                    requested_cover=_q2(spec.get('requested_cover')),
                    spouse_count=int(spec.get('spouse_count') or 0),
                    children_count=int(spec.get('children_count') or 0),
                    extended_count=ext_cnt,
                    extended_members_json=ext_members,
                    matched_plan=chosen['plan'],
                    matched_underwriter=chosen['underwriter'],
                    matched_plan_code=chosen['plan_code'],
                    matched_plan_name=chosen['plan_name'],
                    matched_waiting_period=chosen['waiting_period'],
                    matched_cover=chosen['matched_cover'],
                    base_binder_rate=chosen['base_binder_rate'],
                    base_wholesale_rate=chosen['base_wholesale_rate'],
                    extended_binder_total=chosen['extended_binder_total'],
                    extended_wholesale_total=chosen['extended_wholesale_total'],
                    total_binder_rate=chosen['total_binder_rate'],
                    total_wholesale_rate=chosen['total_wholesale_rate'],
                    branch_margin=chosen['branch_margin'],
                    status=row_status,
                    notes=' | '.join(row_notes),
                    alternatives_json=sorted(
                        all_alternatives,
                        key=lambda a: Decimal(a['total_wholesale_rate']),
                    ),
                )
            )
        else:
            unquoted_cnt += 1
            if spec.get('requested_cover', ZERO) <= ZERO:
                row_notes.append('No cover amount provided.')
            elif not options_by_group:
                row_notes.append('No eligible plan found for this age / cover / family composition.')
            else:
                row_notes.append('No eligible plan matches selected underwriter / waiting period filter.')
            new_rows.append(
                BranchBookQuoteRow(
                    quote=quote,
                    row_order=idx,
                    policy_ref=spec['policy_ref'],
                    main_member_name=spec.get('main_member_name') or '',
                    main_id_masked=spec.get('main_id_masked') or '',
                    main_dob=spec.get('main_dob'),
                    main_age=spec.get('main_age'),
                    requested_cover=_q2(spec.get('requested_cover')),
                    spouse_count=int(spec.get('spouse_count') or 0),
                    children_count=int(spec.get('children_count') or 0),
                    extended_count=ext_cnt,
                    extended_members_json=ext_members,
                    status='unquoted',
                    notes=' | '.join(row_notes),
                    alternatives_json=sorted(
                        all_alternatives,
                        key=lambda a: Decimal(a['total_wholesale_rate']),
                    ),
                )
            )

    comparison_list = []
    for b in comparison_buckets.values():
        comparison_list.append({
            'underwriter': b['underwriter'],
            'waiting_period': b['waiting_period'],
            'quoted': b['quoted'],
            'unquoted': b['unquoted'],
            'total_binder': f"{b['total_binder']:.2f}",
            'total_wholesale': f"{b['total_wholesale']:.2f}",
            'total_margin': f"{b['total_margin']:.2f}",
        })
    if len(comparison_list) > 1:
        comparison_list.append({
            'underwriter': auto_bucket['underwriter'],
            'waiting_period': None,
            'quoted': auto_bucket['quoted'],
            'unquoted': auto_bucket['unquoted'],
            'total_binder': f"{auto_bucket['total_binder']:.2f}",
            'total_wholesale': f"{auto_bucket['total_wholesale']:.2f}",
            'total_margin': f"{auto_bucket['total_margin']:.2f}",
        })

    with transaction.atomic():
        quote.total_policies = tot_policies
        quote.total_lives = tot_lives
        quote.quoted_policies = quoted_cnt
        quote.unquoted_policies = unquoted_cnt
        quote.total_monthly_binder = tot_binder
        quote.total_monthly_wholesale = tot_ws
        quote.total_monthly_branch_margin = tot_ws - tot_binder
        quote.comparison_summary_json = comparison_list
        quote.save()

        quote.rows.all().delete()
        BranchBookQuoteRow.objects.bulk_create(new_rows, batch_size=250)

    return quote


def build_quote_export_workbook(
    quote: BranchBookQuote,
    *,
    include_branch_costs: bool = False,
) -> Workbook:
    """
    Export quote summary & policy schedule to Excel.
    - include_branch_costs=False (Proposal): strictly hides Binder / Branch Margin / Net Risk.
    - include_branch_costs=True (Internal): includes Branch Buy (Binder) & Branch Margin (never Net Risk).
    """
    wb = Workbook()
    navy_fill = PatternFill(fill_type='solid', fgColor='1B365D')
    slate_fill = PatternFill(fill_type='solid', fgColor='2E5077')
    sub_fill = PatternFill(fill_type='solid', fgColor='EEF2F7')
    zebra_fill = PatternFill(fill_type='solid', fgColor='F8FAFC')
    hdr_font = Font(bold=True, size=11, color='FFFFFF')
    title_font = Font(bold=True, size=14, color='FFFFFF')
    sec_font = Font(bold=True, size=11, color='1B365D')
    bold_font = Font(bold=True, size=10, color='0F172A')
    normal_font = Font(size=10, color='0F172A')
    thin = Side(style='thin', color='CBD5E1')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # Sheet 1: Quote Summary
    ws = wb.active
    ws.title = 'Quote Summary'
    ws.merge_cells('A1:F1')
    c1 = ws['A1']
    c1.value = (
        f'{quote.branch.name} — BOOK QUOTE SUMMARY ({quote.reference_code})'
        + (' [INTERNAL]' if include_branch_costs else ' [PROPOSAL]')
    )
    c1.fill = navy_fill
    c1.font = title_font
    c1.alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 30

    meta_rows = [
        ('Prospect Name', quote.prospect_name),
        ('Quote Reference', quote.reference_code),
        ('Branch', quote.branch.name),
        ('Quote Date', quote.created_at.strftime('%Y-%m-%d') if quote.created_at else ''),
        ('Valid Until (3 Months)', quote.expires_at.strftime('%Y-%m-%d') if quote.expires_at else ''),
        ('Status', quote.get_status_display()),
        ('Underwriter Selection', quote.selected_underwriter if quote.underwriter_mode == 'specific' else 'Cheapest Option (Auto-Compare)'),
        ('Waiting Period Preference', quote.get_waiting_period_preference_display()),
        ('Total Policies / Lives', f'{quote.total_policies} / {quote.total_lives}'),
        ('Quoted / Unable to Quote', f'{quote.quoted_policies} / {quote.unquoted_policies}'),
        ('Monthly Quoted Total', float(quote.total_monthly_wholesale)),
    ]
    if include_branch_costs:
        meta_rows.append(('Branch Buy Total', float(quote.total_monthly_binder)))
        meta_rows.append(('Monthly Branch Margin', float(quote.total_monthly_branch_margin)))

    row_ptr = 3
    for label, val in meta_rows:
        lc = ws.cell(row=row_ptr, column=1, value=label)
        vc = ws.cell(row=row_ptr, column=2, value=val)
        lc.font = bold_font
        lc.fill = sub_fill
        lc.border = border
        vc.font = normal_font
        vc.border = border
        if isinstance(val, float):
            vc.number_format = '"R "#,##0.00'
            vc.font = bold_font
        row_ptr += 1

    # Comparison table
    row_ptr += 1
    ws.merge_cells(start_row=row_ptr, start_column=1, end_row=row_ptr, end_column=(6 if include_branch_costs else 4))
    sc = ws.cell(row=row_ptr, column=1, value='UNDERWRITER & WAITING PERIOD COMPARISON')
    sc.font = sec_font
    sc.fill = sub_fill
    row_ptr += 1

    comp_headers = ['Option', 'Waiting Period', 'Quoted / Unquoted', 'Monthly Quote Total']
    if include_branch_costs:
        comp_headers.extend(['Branch Buy Total', 'Branch Margin'])
    for col_idx, h in enumerate(comp_headers, start=1):
        hc = ws.cell(row=row_ptr, column=col_idx, value=h)
        hc.fill = slate_fill
        hc.font = hdr_font
        hc.border = border
    row_ptr += 1

    for comp in quote.comparison_summary_json or []:
        wp_txt = f"{comp['waiting_period']} Months" if comp.get('waiting_period') is not None else 'Best per Policy'
        vals = [
            comp.get('underwriter', ''),
            wp_txt,
            f"{comp.get('quoted', 0)} / {comp.get('unquoted', 0)}",
            float(comp.get('total_wholesale', 0)),
        ]
        if include_branch_costs:
            vals.extend([float(comp.get('total_binder', 0)), float(comp.get('total_margin', 0))])
        for col_idx, v in enumerate(vals, start=1):
            cell = ws.cell(row=row_ptr, column=col_idx, value=v)
            cell.font = normal_font
            cell.border = border
            if col_idx >= 4:
                cell.number_format = '"R "#,##0.00'
        row_ptr += 1

    # Plan breakdown
    rows_list = list(quote.rows.all().order_by('row_order', 'id'))
    plan_summary: dict[tuple, dict] = {}
    for r in rows_list:
        if r.status == 'unquoted':
            continue
        pk = (r.matched_underwriter, r.matched_waiting_period, r.matched_plan_code, r.matched_plan_name)
        b = plan_summary.setdefault(pk, {'count': 0, 'total': ZERO, 'binder': ZERO})
        b['count'] += 1
        b['total'] += _q2(r.total_wholesale_rate)
        b['binder'] += _q2(r.total_binder_rate)

    row_ptr += 1
    ws.merge_cells(start_row=row_ptr, start_column=1, end_row=row_ptr, end_column=(6 if include_branch_costs else 5))
    pc = ws.cell(row=row_ptr, column=1, value='PLAN BREAKDOWN SUMMARY')
    pc.font = sec_font
    pc.fill = sub_fill
    row_ptr += 1

    plan_headers = ['Option', 'Waiting Period', 'Plan Code', 'Plan Name', 'Policies', 'Monthly Total']
    for col_idx, h in enumerate(plan_headers, start=1):
        hc = ws.cell(row=row_ptr, column=col_idx, value=h)
        hc.fill = slate_fill
        hc.font = hdr_font
        hc.border = border
    row_ptr += 1

    for (uw, wp, code, pname), b in sorted(plan_summary.items()):
        vals = [uw, f'{wp} Months' if wp is not None else '', code, pname, b['count'], float(b['total'])]
        for col_idx, v in enumerate(vals, start=1):
            cell = ws.cell(row=row_ptr, column=col_idx, value=v)
            cell.font = normal_font
            cell.border = border
            if col_idx == 6:
                cell.number_format = '"R "#,##0.00'
        row_ptr += 1

    for col_idx, width in enumerate((26, 20, 18, 42, 16, 18), start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # Sheet 2: Policy Schedule
    ws_pol = wb.create_sheet(title='Policy Schedule')
    sched_headers = [
        'Policy Ref', 'Main Member', 'ID (Masked)', 'Age', 'Spouse', 'Children', 'Extended',
        'Requested Cover', 'Option', 'Waiting Period', 'Plan Code', 'Plan Name',
        'Matched Cover', 'Base Monthly Rate', 'Extended Add-on', 'Total Monthly Quote',
    ]
    if include_branch_costs:
        sched_headers.extend(['Branch Buy Total', 'Branch Margin'])
    sched_headers.extend(['Status', 'Notes'])

    for col_idx, h in enumerate(sched_headers, start=1):
        hc = ws_pol.cell(row=1, column=col_idx, value=h)
        hc.fill = navy_fill
        hc.font = hdr_font
        hc.border = border
    ws_pol.row_dimensions[1].height = 24

    for r_idx, r in enumerate(rows_list, start=2):
        vals = [
            r.policy_ref,
            r.main_member_name,
            r.main_id_masked,
            r.main_age,
            r.spouse_count,
            r.children_count,
            r.extended_count,
            float(r.requested_cover),
            r.matched_underwriter,
            f'{r.matched_waiting_period} Months' if r.matched_waiting_period is not None else '',
            r.matched_plan_code,
            r.matched_plan_name,
            float(r.matched_cover),
            float(r.base_wholesale_rate),
            float(r.extended_wholesale_total),
            float(r.total_wholesale_rate),
        ]
        if include_branch_costs:
            vals.extend([float(r.total_binder_rate), float(r.branch_margin)])
        vals.extend([r.get_status_display(), r.notes])

        for c_idx, val in enumerate(vals, start=1):
            cell = ws_pol.cell(row=r_idx, column=c_idx, value=val)
            cell.font = normal_font
            cell.border = border
            if r_idx % 2 == 1:
                cell.fill = zebra_fill
            if c_idx in (8, 13, 14, 15, 16) or (include_branch_costs and c_idx in (17, 18)):
                cell.number_format = '"R "#,##0.00'

    ws_pol.freeze_panes = 'A2'
    ws_pol.auto_filter.ref = f'A1:{get_column_letter(len(sched_headers))}{max(2, len(rows_list) + 1)}'
    for col_idx in range(1, len(sched_headers) + 1):
        ws_pol.column_dimensions[get_column_letter(col_idx)].width = 16 if col_idx not in (2, 12, len(sched_headers)) else 28

    return wb
