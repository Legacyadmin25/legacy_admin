"""
Idempotent, dry-run-by-default Django management command to audit active policies across
all schemes (after cancellations / deceased removals), adjust plans to fit the remaining
living household, and split policies with 1-2 adult extended members into linked Single
Member sub-policies whenever splitting is strictly cheaper.

Strictly preserves each policy's existing Underwriter, Plan Family (CNT / RMA3),
Policy Type, and Cover Amount. Skips bespoke-linked plans and deactivated families (OMCNT).

Usage (dry-run by default):
  python manage.py optimize_all_schemes_plans
  python manage.py optimize_all_schemes_plans --output-xlsx /tmp/all_schemes_optimization.xlsx
  python manage.py optimize_all_schemes_plans --scheme "Rest of Life" --apply
  python manage.py optimize_all_schemes_plans --apply
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from members.models import Dependent, Member, Policy, PolicyNote
from members.services_main_member_replacement import derive_dob_from_sa_id
from members.services_policy_pricing import calculate_age, recalculate_policy_pricing
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


CENT = Decimal('0.01')
ZERO = Decimal('0.00')


def _q2(val) -> Decimal:
    return Decimal(str(val or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def _get_plan_underwriter(plan: Plan | None) -> str:
    if not plan:
        return ''
    uw = getattr(plan, 'insurer_underwriter', None) or ''
    if not uw and plan.master_plan_id:
        uw = plan.master_plan.underwriter or ''
    if not uw:
        uw = plan.underwriter or ''
    return uw.strip().upper()


def _get_plan_family(plan: Plan | None) -> str:
    if not plan:
        return ''
    name_up = (plan.name or '').strip().upper()
    code_up = (plan.template_code or '').strip().upper()
    if name_up.startswith('OMCNT'):
        return 'OMCNT'
    if code_up.startswith('RMA3') or name_up.startswith('RMA3'):
        return 'RMA3'
    if code_up.startswith('CNT') or name_up.startswith('CNT'):
        return 'CNT'
    return ''


_SPECIAL_PLAN_KEYWORDS = ('cremation', 'grocery', 'tombstone', 'after tears', 'cashback', 'bespoke')


def _is_custom_or_special_plan(plan: Plan | None) -> bool:
    if not plan:
        return True
    if plan.is_bespoke_linked:
        return True
    name_low = (plan.name or '').strip().lower()
    return any(k in name_low for k in _SPECIAL_PLAN_KEYWORDS)


def _allowance_excess(plan: Plan, spouse_count: int, children_count: int, ext_count: int) -> int:
    return (
        max(0, int(plan.spouses_allowed or 0) - spouse_count)
        + max(0, int(plan.children_allowed or 0) - children_count)
        + max(0, int(plan.extended_allowed or 0) - ext_count)
    )


def _get_paid_extended_tiers(plan: Plan) -> list[PlanMemberTier]:
    tiers = getattr(plan, '_prefetched_member_tiers', None)
    if tiers is None:
        tiers = list(PlanMemberTier.objects.filter(plan=plan))
    out: list[PlanMemberTier] = []
    for t in tiers:
        ut = (t.user_type or '').strip().lower()
        if ('ext' in ut or 'parent' in ut or 'member' in ut) and ut not in ('main', 'main member', 'spouse', 'child'):
            if _q2(t.wholesale_rate) > ZERO:
                out.append(t)
    return out


def _match_extended_tier(
    ext_tiers: list[PlanMemberTier],
    ext_age: int | None,
    target_cover: Decimal,
) -> PlanMemberTier | None:
    if not ext_tiers:
        return None
    if ext_age is not None:
        age_hits = [t for t in ext_tiers if int(t.age_from or 0) <= ext_age <= int(t.age_to or 99)]
    else:
        age_hits = list(ext_tiers)
    if not age_hits:
        return None
    exact = [t for t in age_hits if _q2(t.cover) == target_cover]
    if exact:
        return sorted(exact, key=lambda t: (_q2(t.premium or t.wholesale_rate), _q2(t.wholesale_rate), t.pk))[0]
    higher = [t for t in age_hits if _q2(t.cover) > target_cover]
    if higher:
        return sorted(higher, key=lambda t: (_q2(t.cover), _q2(t.premium or t.wholesale_rate), t.pk))[0]
    return sorted(age_hits, key=lambda t: (-_q2(t.cover), _q2(t.premium or t.wholesale_rate), t.pk))[0]


def _classify_household(policy: Policy, default_cover: Decimal) -> dict:
    member = policy.member
    main_dob = (member.date_of_birth if member else None) or derive_dob_from_sa_id(
        member.id_number if member else ''
    )
    main_age = calculate_age(main_dob) if main_dob else None

    spouse_count = 1 if (member and (member.spouse_first_name or '').strip()) else 0
    children_count = 0
    extended_deps: list[dict] = []

    for dep in policy.dependents.all().order_by('id'):
        rel_low = (dep.relationship or '').strip().lower()
        dep_dob = dep.date_of_birth or derive_dob_from_sa_id(dep.id_number)
        dep_age = calculate_age(dep_dob) if dep_dob else None
        dep_cover = _q2(dep.cover_amount) if _q2(dep.cover_amount) > ZERO else default_cover

        if 'spouse' in rel_low and spouse_count == 0:
            spouse_count = 1
        elif 'child' in rel_low and (dep_age is None or dep_age <= 21):
            children_count += 1
        else:
            extended_deps.append({
                'dep': dep,
                'dob': dep_dob,
                'age': dep_age,
                'cover': dep_cover,
            })

    return {
        'main_age': main_age,
        'spouse_count': spouse_count,
        'children_count': children_count,
        'extended_deps': extended_deps,
    }


def _evaluate_plan(
    plan: Plan,
    *,
    main_age: int | None,
    spouse_count: int,
    children_count: int,
    extended_deps: list[dict],
) -> tuple[Decimal, Decimal, Decimal] | None:
    """
    If `plan` fits the given household, return (total_retail, total_wholesale, total_uw).
    Otherwise return None.
    """
    age_from = int(plan.main_age_from or 0)
    age_to = int(plan.main_age_to or 0)
    if main_age is not None and age_to > 0 and not (age_from <= main_age <= age_to):
        return None

    sp_allowed = int(plan.spouses_allowed or 0)
    ch_allowed = int(plan.children_allowed or 0)
    ext_allowed = int(plan.extended_allowed or 0)
    total_ext_sp = int(plan.total_extended_and_spouse_allowed or 0)

    if spouse_count > sp_allowed:
        return None
    if children_count > ch_allowed:
        return None

    ext_ret = ZERO
    ext_ws = ZERO
    ext_uw = ZERO
    ext_cnt = len(extended_deps)

    if ext_cnt > 0:
        paid_tiers = _get_paid_extended_tiers(plan)
        if paid_tiers:
            if ext_allowed > 0 and ext_cnt > ext_allowed:
                return None
            plan_cover = _q2(plan.main_cover)
            for ext in extended_deps:
                target_cov = ext['cover']
                if plan_cover > ZERO and target_cov > plan_cover:
                    target_cov = plan_cover
                tier = _match_extended_tier(paid_tiers, ext['age'], target_cov)
                if tier is None:
                    return None
                t_ws = _q2(tier.wholesale_rate or ZERO)
                t_ret = _q2(tier.premium or t_ws)
                t_uw = _q2(tier.underwriter_premium or ZERO)
                ext_ret += t_ret
                ext_ws += t_ws
                ext_uw += t_uw
        elif ext_allowed > 0 or total_ext_sp > 0:
            if total_ext_sp > 0 and getattr(plan, 'spouse_counts_as_extended', False):
                if (spouse_count + ext_cnt) > total_ext_sp:
                    return None
            elif ext_allowed > 0 and ext_cnt > ext_allowed:
                return None
            elif total_ext_sp > 0 and ext_cnt > total_ext_sp:
                return None
        else:
            return None

    base_ret = _q2(plan.effective_retail_rate)
    base_ws = _q2(plan.effective_wholesale_rate)
    base_uw = _q2(plan.effective_net_risk_rate)
    return (base_ret + ext_ret, base_ws + ext_ws, base_uw + ext_uw)


def _is_single_member_plan(plan: Plan) -> bool:
    if int(plan.spouses_allowed or 0) != 0 or int(plan.children_allowed or 0) != 0:
        return False
    ext_allowed = int(plan.extended_allowed or 0)
    if ext_allowed == 0:
        return True
    # RMA3 Single Member plans allow paid extended add-ons (extended_allowed > 0)
    return bool(_get_paid_extended_tiers(plan))


def _allocate_sub_policy_number(base_no: str, existing_numbers: set[str]) -> str:
    clean_base = re.sub(r'\s+', '', (base_no or 'POL').strip()) or 'POL'
    for idx in range(1, 100):
        suffix = f'-{idx}'
        max_base_len = max(1, 20 - len(suffix))
        candidate = f'{clean_base[:max_base_len]}{suffix}'
        if candidate.upper() not in existing_numbers:
            existing_numbers.add(candidate.upper())
            return candidate
    raise CommandError(f'Could not generate unique sub-policy number for base "{base_no}".')


def _export_report_workbook(
    output_path: Path,
    scheme_rows: list[dict],
    change_rows: list[dict],
    mode: str,
) -> None:
    wb = Workbook()
    navy = PatternFill(fill_type='solid', fgColor='1B365D')
    hdr_font = Font(bold=True, size=10, color='FFFFFF')
    normal = Font(size=10, color='0F172A')

    ws_sum = wb.active
    ws_sum.title = 'Scheme Summary'
    sum_headers = [
        'Scheme', 'Branch', 'Active Policies', 'Direct Changes', 'Splits',
        'Sub-Policies Added', 'Skipped Bespoke/Inactive',
        'Before WS', 'After WS', 'WS Delta',
        'Before Retail', 'After Retail', 'Retail Delta',
    ]
    for col, h in enumerate(sum_headers, start=1):
        c = ws_sum.cell(row=1, column=col, value=h)
        c.fill = navy
        c.font = hdr_font
        c.alignment = Alignment(horizontal='center' if col >= 3 else 'left', vertical='center')
    for idx, sr in enumerate(scheme_rows, start=2):
        vals = [
            sr['scheme_name'], sr['branch_name'], sr['active'], sr['direct_changes'],
            sr['splits'], sr['subs_created'], sr['skipped'],
            float(sr['before_ws']), float(sr['after_ws']), float(sr['after_ws'] - sr['before_ws']),
            float(sr['before_ret']), float(sr['after_ret']), float(sr['after_ret'] - sr['before_ret']),
        ]
        for col, v in enumerate(vals, start=1):
            cell = ws_sum.cell(row=idx, column=col, value=v)
            cell.font = normal
            if col >= 8:
                cell.number_format = '"R "#,##0.00'
    ws_sum.freeze_panes = 'A2'
    for col_idx in range(1, len(sum_headers) + 1):
        ws_sum.column_dimensions[get_column_letter(col_idx)].width = 28 if col_idx == 1 else 16

    ws_chg = wb.create_sheet(title=f'Proposed Changes ({mode})'[:31])
    chg_headers = [
        'Scheme', 'Policy No', 'Main Member', 'Action', 'Underwriter',
        'Old Plan', 'New Plan(s)', 'Before WS', 'After WS',
        'Before Retail', 'After Retail', 'Retail Delta', 'Notes',
    ]
    for col, h in enumerate(chg_headers, start=1):
        c = ws_chg.cell(row=1, column=col, value=h)
        c.fill = navy
        c.font = hdr_font
    for idx, cr in enumerate(change_rows, start=2):
        vals = [
            cr['scheme_name'], cr['policy_no'], cr['member_name'], cr['action'],
            cr['underwriter'], cr['old_plan'], cr['new_plan'],
            float(cr['before_ws']), float(cr['after_ws']),
            float(cr['before_ret']), float(cr['after_ret']),
            float(cr['after_ret'] - cr['before_ret']), cr['notes'],
        ]
        for col, v in enumerate(vals, start=1):
            cell = ws_chg.cell(row=idx, column=col, value=v)
            cell.font = normal
            if col in (8, 9, 10, 11, 12):
                cell.number_format = '"R "#,##0.00'
    ws_chg.freeze_panes = 'A2'
    for col_idx, w in enumerate((26, 16, 24, 14, 20, 34, 40, 13, 13, 13, 13, 13, 36), start=1):
        ws_chg.column_dimensions[get_column_letter(col_idx)].width = w

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)


class Command(BaseCommand):
    help = (
        'Audit active policies across all schemes, adjust plans to fit current household size, '
        'and split 1-2 adult extended members into separate linked sub-policies when strictly cheaper '
        '(preserving the same underwriter and plan family).'
    )

    def add_arguments(self, parser):
        parser.add_argument('--branch', default='', help='Optional branch name substring filter.')
        parser.add_argument('--scheme', default='', help='Optional scheme name substring or ID filter.')
        parser.add_argument(
            '--max-split-extended',
            type=int,
            default=2,
            help='Maximum number of extended members eligible to split into sub-policies (default: 2).',
        )
        parser.add_argument(
            '--no-upgrades',
            action='store_true',
            help='Only apply cost-saving downgrades & splits; report age-band/capacity upgrades without changing them.',
        )
        parser.add_argument(
            '--output-xlsx',
            default='',
            help='Optional Excel path to save the Scheme Summary + Proposed Changes report.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all changes (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        branch_filter = (options['branch'] or '').strip()
        scheme_filter = (options['scheme'] or '').strip()
        max_split = max(0, int(options['max_split_extended']))
        no_upgrades = bool(options['no_upgrades'])
        output_xlsx = (options['output_xlsx'] or '').strip()
        apply = bool(options['apply'])
        mode = 'APPLY' if apply else 'DRY-RUN'

        schemes_qs = (
            Scheme.objects.select_related('branch')
            .exclude(name__icontains='Master Templates')
            .order_by('branch__name', 'name')
        )
        if branch_filter:
            schemes_qs = schemes_qs.filter(branch__name__icontains=branch_filter)
        if scheme_filter:
            if scheme_filter.isdigit():
                schemes_qs = schemes_qs.filter(pk=int(scheme_filter))
            else:
                schemes_qs = schemes_qs.filter(name__icontains=scheme_filter)

        schemes = list(schemes_qs)
        if not schemes:
            raise CommandError('No matching schemes found.')

        self.stdout.write(
            self.style.NOTICE(
                f'=== Optimize All Schemes Plans ({mode}) | Schemes: {len(schemes)} '
                f'| max_split_extended={max_split} ==='
            )
        )

        scheme_summaries: list[dict] = []
        change_details: list[dict] = []

        existing_numbers: set[str] = set()
        for pn, mn in Policy.objects.values_list('policy_number', 'membership_number'):
            if pn:
                existing_numbers.add(pn.strip().upper())
            if mn:
                existing_numbers.add(mn.strip().upper())

        with transaction.atomic():
            for scheme in schemes:
                active_policies = list(
                    Policy.objects.select_related('member', 'plan', 'plan__master_plan', 'underwritten_by')
                    .prefetch_related('dependents')
                    .filter(scheme=scheme, status='active')
                    .order_by('id')
                )
                if not active_policies:
                    continue

                scheme_plans = list(
                    Plan.objects.select_related('master_plan')
                    .filter(scheme=scheme, is_master_template=False, is_active=True)
                    .order_by('id')
                )
                tier_map: dict[int, list[PlanMemberTier]] = defaultdict(list)
                if scheme_plans:
                    for t in PlanMemberTier.objects.filter(plan_id__in=[p.pk for p in scheme_plans]).order_by('id'):
                        tier_map[t.plan_id].append(t)
                for p in scheme_plans:
                    p._prefetched_member_tiers = tier_map.get(p.pk, [])

                plans_by_group: dict[tuple[str, str, str], list[Plan]] = defaultdict(list)
                for p in scheme_plans:
                    uw = _get_plan_underwriter(p)
                    fam = _get_plan_family(p)
                    if uw and fam and not _is_custom_or_special_plan(p):
                        plans_by_group[(uw, fam, p.policy_type or 'cash')].append(p)

                summary = {
                    'scheme_name': scheme.name,
                    'branch_name': scheme.branch.name if scheme.branch_id else '',
                    'active': len(active_policies),
                    'direct_changes': 0,
                    'splits': 0,
                    'subs_created': 0,
                    'skipped': 0,
                    'before_ws': ZERO,
                    'after_ws': ZERO,
                    'before_ret': ZERO,
                    'after_ret': ZERO,
                }

                for pol in active_policies:
                    cur_plan = pol.plan
                    if not cur_plan:
                        summary['skipped'] += 1
                        continue

                    cur_uw = _get_plan_underwriter(cur_plan)
                    cur_fam = _get_plan_family(cur_plan)
                    cur_type = cur_plan.policy_type or 'cash'
                    cur_cover = _q2(cur_plan.main_cover or pol.cover_amount)

                    # Current effective cost (including any paid extended dependent tiers)
                    cur_base_ws = _q2(cur_plan.effective_wholesale_rate)
                    cur_base_ret = _q2(cur_plan.effective_retail_rate)
                    cur_ext_ws = ZERO
                    cur_ext_ret = ZERO
                    cur_paid_tiers = _get_paid_extended_tiers(cur_plan)
                    hh = _classify_household(pol, cur_cover)
                    if cur_paid_tiers and hh['extended_deps']:
                        for ext in hh['extended_deps']:
                            tier = _match_extended_tier(
                                cur_paid_tiers,
                                ext['age'],
                                min(ext['cover'], cur_cover) if cur_cover > ZERO else ext['cover'],
                            )
                            if tier is not None:
                                cur_ext_ws += _q2(tier.wholesale_rate or ZERO)
                                cur_ext_ret += _q2(tier.premium or tier.wholesale_rate or ZERO)

                    pol_before_ws = cur_base_ws + cur_ext_ws
                    pol_before_ret = cur_base_ret + cur_ext_ret
                    summary['before_ws'] += pol_before_ws
                    summary['before_ret'] += pol_before_ret

                    # Protect bespoke / special plans & deactivated OMCNT family
                    if (
                        not cur_uw
                        or cur_fam not in ('CNT', 'RMA3')
                        or _is_custom_or_special_plan(cur_plan)
                        or not cur_plan.is_active
                    ):
                        summary['skipped'] += 1
                        summary['after_ws'] += pol_before_ws
                        summary['after_ret'] += pol_before_ret
                        continue

                    group_plans = plans_by_group.get((cur_uw, cur_fam, cur_type), [])
                    same_cover_plans = [p for p in group_plans if _q2(p.main_cover) == cur_cover]
                    if not same_cover_plans:
                        summary['skipped'] += 1
                        summary['after_ws'] += pol_before_ws
                        summary['after_ret'] += pol_before_ret
                        continue

                    # 1. Best single-policy option (same UW, same family, same cover)
                    # Ranked by ACTUAL WHOLESALE COST first (then UW, tightest allowance fit, retail, pk)
                    # so un-marked-up Family plans never beat custom-priced Single Member plans!
                    best_single = None
                    best_single_key = None
                    for cand in same_cover_plans:
                        res = _evaluate_plan(
                            cand,
                            main_age=hh['main_age'],
                            spouse_count=hh['spouse_count'],
                            children_count=hh['children_count'],
                            extended_deps=hh['extended_deps'],
                        )
                        if res is None:
                            continue
                        tot_ret, tot_ws, tot_uw = res
                        excess = _allowance_excess(cand, hh['spouse_count'], hh['children_count'], len(hh['extended_deps']))
                        sort_key = (tot_ws, tot_uw, excess, tot_ret, cand.pk)
                        if best_single_key is None or sort_key < best_single_key:
                            best_single_key = sort_key
                            best_single = (cand, tot_ret, tot_ws, tot_uw)

                    # 2. Best split option (when 1..max_split adult extendeds with valid DOB)
                    best_split = None
                    ext_deps = hh['extended_deps']
                    if 1 <= len(ext_deps) <= max_split and all(
                        e['age'] is not None and e['age'] >= 18 and e['dob'] is not None
                        for e in ext_deps
                    ):
                        best_parent = None
                        best_parent_key = None
                        for cand in same_cover_plans:
                            res = _evaluate_plan(
                                cand,
                                main_age=hh['main_age'],
                                spouse_count=hh['spouse_count'],
                                children_count=hh['children_count'],
                                extended_deps=[],
                            )
                            if res is None:
                                continue
                            p_ret, p_ws, p_uw = res
                            p_excess = _allowance_excess(cand, hh['spouse_count'], hh['children_count'], 0)
                            p_key = (p_ws, p_uw, p_excess, p_ret, cand.pk)
                            if best_parent_key is None or p_key < best_parent_key:
                                best_parent_key = p_key
                                best_parent = (cand, p_ret, p_ws, p_uw)

                        single_pool = [p for p in group_plans if _is_single_member_plan(p)]
                        split_entries = []
                        split_possible = best_parent is not None
                        if split_possible:
                            for ext in ext_deps:
                                ext_cov = ext['cover'] if ext['cover'] > ZERO else cur_cover
                                matching_ext_plans = [
                                    sp for sp in single_pool if _q2(sp.main_cover) == ext_cov
                                ]
                                best_ext_plan = None
                                best_ext_key = None
                                for sp in matching_ext_plans:
                                    res = _evaluate_plan(
                                        sp,
                                        main_age=ext['age'],
                                        spouse_count=0,
                                        children_count=0,
                                        extended_deps=[],
                                    )
                                    if res is None:
                                        continue
                                    e_ret, e_ws, e_uw = res
                                    e_key = (e_ws, e_uw, e_ret, sp.pk)
                                    if best_ext_key is None or e_key < best_ext_key:
                                        best_ext_key = e_key
                                        best_ext_plan = (sp, e_ret, e_ws, e_uw)
                                if best_ext_plan is None:
                                    split_possible = False
                                    break
                                split_entries.append((ext, best_ext_plan[0], best_ext_plan[1], best_ext_plan[2]))

                        if split_possible and best_parent is not None:
                            sp_ret = best_parent[1] + sum((e[2] for e in split_entries), ZERO)
                            sp_ws = best_parent[2] + sum((e[3] for e in split_entries), ZERO)
                            ref_ws = best_single[2] if best_single is not None else pol_before_ws
                            if sp_ws < ref_ws:
                                best_split = (best_parent[0], best_parent[1], best_parent[2], split_entries, sp_ret, sp_ws)

                    if best_split is not None:
                        parent_plan, _p_ret, _p_ws, split_entries, after_ret, after_ws = best_split
                        base_no = (pol.base_policy_number or pol.policy_number or pol.membership_number or f'POL{pol.pk}').strip()
                        parent_member = pol.member
                        sub_labels = []

                        for ext_info, ext_plan, ext_ret, _ext_ws in split_entries:
                            dep = ext_info['dep']
                            new_pol_no = _allocate_sub_policy_number(base_no, existing_numbers)
                            new_member = Member.objects.create(
                                first_name=dep.first_name,
                                last_name=dep.last_name,
                                id_number=dep.id_number or None,
                                date_of_birth=ext_info['dob'],
                                gender=dep.gender or 'Female',
                                phone_number=(parent_member.phone_number if parent_member else '') or '0000000000',
                                physical_address_line_1=(parent_member.physical_address_line_1 if parent_member else '') or '',
                                physical_address_line_2=(parent_member.physical_address_line_2 if parent_member else '') or '',
                                physical_address_city=(parent_member.physical_address_city if parent_member else '') or '',
                                physical_address_postal_code=(parent_member.physical_address_postal_code if parent_member else '') or '',
                            )
                            new_pol = Policy.objects.create(
                                member=new_member,
                                scheme=scheme,
                                plan=ext_plan,
                                policy_number=new_pol_no,
                                membership_number=new_pol_no,
                                unique_policy_number=new_pol_no,
                                base_policy_number=base_no,
                                parent_policy=pol,
                                member_branch=pol.member_branch or '',
                                inception_date=pol.inception_date,
                                start_date=pol.start_date,
                                cover_date=pol.cover_date,
                                payment_method=pol.payment_method or 'EFT',
                                underwritten_by=pol.underwritten_by,
                                status='active',
                                is_complete=True,
                                cover_amount=_q2(ext_plan.main_cover),
                                premium_amount=ext_ret,
                            )
                            recalculate_policy_pricing(new_pol, save=True)
                            PolicyNote.objects.create(
                                policy=new_pol,
                                category='servicing',
                                priority='medium',
                                tags='plan-optimization,split-sub-policy',
                                content=(
                                    f'Split from policy {pol.effective_policy_number} onto '
                                    f'{ext_plan.name} (R{ext_ret:.2f}/mo) for lower total household premium.'
                                ),
                            )
                            dep.delete()
                            sub_labels.append(f'{new_pol_no}: {ext_plan.template_code or ext_plan.name} (R{ext_ret:.2f})')

                        if hasattr(pol, '_prefetched_objects_cache'):
                            pol._prefetched_objects_cache.pop('dependents', None)

                        old_plan_name = cur_plan.name
                        pol.plan = parent_plan
                        pol.updated_at = timezone.now()
                        pol.save(update_fields=['plan', 'updated_at'])
                        recalculate_policy_pricing(pol, save=True)
                        PolicyNote.objects.create(
                            policy=pol,
                            category='servicing',
                            priority='medium',
                            tags='plan-optimization,split-parent',
                            content=(
                                f'Split {len(split_entries)} extended member(s) into separate sub-policy(ies): '
                                f'{"; ".join(sub_labels)}. Plan changed: {old_plan_name} -> {parent_plan.name}. '
                                f'Household retail: R{pol_before_ret:.2f} -> R{after_ret:.2f}.'
                            ),
                        )

                        summary['splits'] += 1
                        summary['subs_created'] += len(split_entries)
                        summary['after_ws'] += after_ws
                        summary['after_ret'] += after_ret
                        change_details.append({
                            'scheme_name': scheme.name,
                            'policy_no': pol.effective_policy_number,
                            'member_name': parent_member.full_name if parent_member else '',
                            'action': f'SPLIT (+{len(split_entries)})',
                            'underwriter': cur_uw,
                            'old_plan': old_plan_name,
                            'new_plan': f'{parent_plan.name} + {"; ".join(sub_labels)}',
                            'before_ws': pol_before_ws,
                            'after_ws': after_ws,
                            'before_ret': pol_before_ret,
                            'after_ret': after_ret,
                            'notes': f'Saves R{pol_before_ret - after_ret:.2f}/mo retail',
                        })
                    elif best_single is not None and best_single[0].pk != cur_plan.pk:
                        target_plan, after_ret, after_ws, after_uw = best_single
                        cur_fits = _evaluate_plan(
                            cur_plan,
                            main_age=hh['main_age'],
                            spouse_count=hh['spouse_count'],
                            children_count=hh['children_count'],
                            extended_deps=hh['extended_deps'],
                        ) is not None
                        is_cheaper = (
                            (after_ws < pol_before_ws)
                            or (after_ws == pol_before_ws and after_uw < _q2(cur_plan.effective_net_risk_rate))
                            or (after_ws == pol_before_ws and after_ret < pol_before_ret)
                        )
                        is_upgrade_needed = (not cur_fits) and (after_ws > pol_before_ws)
                        if is_upgrade_needed and no_upgrades:
                            summary['skipped'] += 1
                            summary['after_ws'] += pol_before_ws
                            summary['after_ret'] += pol_before_ret
                        elif (not cur_fits) or is_cheaper:
                            old_plan_name = cur_plan.name
                            pol.plan = target_plan
                            pol.updated_at = timezone.now()
                            pol.save(update_fields=['plan', 'updated_at'])
                            recalculate_policy_pricing(pol, save=True)
                            reason_txt = 'Current plan no longer fits household' if not cur_fits else 'Cheaper plan fits household'
                            PolicyNote.objects.create(
                                policy=pol,
                                category='servicing',
                                priority='medium',
                                tags='plan-optimization',
                                content=(
                                    f'Plan adjusted ({reason_txt}): {old_plan_name} (R{pol_before_ret:.2f}) '
                                    f'-> {target_plan.name} (R{after_ret:.2f}). Underwriter unchanged ({cur_uw}).'
                                ),
                            )
                            summary['direct_changes'] += 1
                            summary['after_ws'] += after_ws
                            summary['after_ret'] += after_ret
                            change_details.append({
                                'scheme_name': scheme.name,
                                'policy_no': pol.effective_policy_number,
                                'member_name': pol.member.full_name if pol.member_id else '',
                                'action': 'PLAN CHANGE',
                                'underwriter': cur_uw,
                                'old_plan': old_plan_name,
                                'new_plan': target_plan.name,
                                'before_ws': pol_before_ws,
                                'after_ws': after_ws,
                                'before_ret': pol_before_ret,
                                'after_ret': after_ret,
                                'notes': reason_txt,
                            })
                        else:
                            summary['after_ws'] += pol_before_ws
                            summary['after_ret'] += pol_before_ret
                    else:
                        summary['after_ws'] += pol_before_ws
                        summary['after_ret'] += pol_before_ret

                scheme_summaries.append(summary)

            # Build Excel report BEFORE rolling back dry-run
            if output_xlsx:
                _export_report_workbook(Path(output_xlsx), scheme_summaries, change_details, mode)
                self.stdout.write(self.style.SUCCESS(f'Report Excel written to: {output_xlsx}'))

            if not apply:
                transaction.set_rollback(True)

        # Print per-scheme summary table
        self.stdout.write('')
        self.stdout.write(
            f"{'SCHEME':<32} | {'BR':<5} | {'ACT':>4} | {'CHG':>3} | {'SPLT':>4} | {'SKIP':>4} | "
            f"{'WS DELTA':>10} | {'RET DELTA':>10}"
        )
        self.stdout.write('-' * 98)
        tot_act = tot_chg = tot_spl = tot_subs = tot_skip = 0
        tot_bws = tot_aws = tot_bret = tot_aret = ZERO
        for s in scheme_summaries:
            tot_act += s['active']
            tot_chg += s['direct_changes']
            tot_spl += s['splits']
            tot_subs += s['subs_created']
            tot_skip += s['skipped']
            tot_bws += s['before_ws']
            tot_aws += s['after_ws']
            tot_bret += s['before_ret']
            tot_aret += s['after_ret']
            if s['direct_changes'] or s['splits'] or len(scheme_summaries) <= 30:
                self.stdout.write(
                    f"{s['scheme_name'][:32]:<32} | {s['branch_name'][:5]:<5} | {s['active']:>4} | "
                    f"{s['direct_changes']:>3} | {s['splits']:>4} | {s['skipped']:>4} | "
                    f"R{s['after_ws'] - s['before_ws']:>9.2f} | R{s['after_ret'] - s['before_ret']:>9.2f}"
                )
        self.stdout.write('-' * 98)
        self.stdout.write(
            f"{'TOTAL ALL SCHEMES':<32} | {'':<5} | {tot_act:>4} | {tot_chg:>3} | "
            f"{tot_spl:>4} | {tot_skip:>4} | R{tot_aws - tot_bws:>9.2f} | R{tot_aret - tot_bret:>9.2f}"
        )
        self.stdout.write(
            f'\nTotals: Active={tot_act}, DirectChanges={tot_chg}, Splits={tot_spl} (+{tot_subs} sub-policies), '
            f'SkippedBespoke/Inactive={tot_skip}'
        )
        self.stdout.write(f'Wholesale: R{tot_bws:,.2f} -> R{tot_aws:,.2f} (R{tot_aws - tot_bws:+,.2f})')
        self.stdout.write(f'Retail:    R{tot_bret:,.2f} -> R{tot_aret:,.2f} (R{tot_aret - tot_bret:+,.2f})')

        if change_details:
            self.stdout.write(f'\nProposed / Applied Changes (showing up to 60 of {len(change_details)}):')
            for cr in change_details[:60]:
                self.stdout.write(
                    f"  [{cr['action']:<11}] {cr['scheme_name']} | {cr['policy_no']} ({cr['member_name']}) | "
                    f"{cr['underwriter']} | {cr['old_plan']} (R{cr['before_ret']:.2f}) -> "
                    f"{cr['new_plan']} (R{cr['after_ret']:.2f})"
                )

        if apply:
            self.stdout.write(self.style.SUCCESS('\nAPPLIED: All plan optimizations and splits saved.'))
        else:
            self.stdout.write(self.style.WARNING('\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'))
