"""
Django management command to apply all approved Rest of Life (LGGS) audit fixes:

  Phase 1: Rename malformed policy number '2020-01-01' -> '2020/1' (Roselinah Hlatshwayo).
  Phase 2: Reclassify the 7 children who turned 21 from 'Child' -> 'Extended Family'.
  Phase 3: Apply 7 direct plan corrections:
           - 4 over-tiered CNTM9 -> CNTM6 downgrades (saves R220/mo)
           - 1 age-band upgrade (963/23 -> CNTM67584R20K)
           - 2 capacity upgrades after Phase 2 (872/2 -> CNTM96574R15K, 130/24 -> CNTM131864R20K)
  Phase 4: Split 21 active CNTM6 policies with 1-2 extendeds where separate policies are cheaper
           (32 new linked -1/-2 Single Member sub-policies; saves R1,603/mo).

Intentionally untouched:
  - Prince Masombuka on 00504/24 (invalid ID 0691235990087, age 20 in supplied data)
  - 7 under-21 extendeds on 2007/25, 1080/24, 151/17, 2031/25, 2024/25 (overflow beyond 6 children)
  - All 85+ extendeds (Clientele 75-89 band allows up to age 99)
  - Thomas. Maphangela on 00504/24 (NO ID NO COVER - left for scheme follow-up)

Usage (dry-run by default):
  python manage.py fix_rest_of_life_audit
  python manage.py fix_rest_of_life_audit --apply
  python manage.py fix_rest_of_life_audit --scheme "Rest of Life" --apply
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import re

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from members.models import Dependent, Member, Policy
from reports.services import get_plan_rate_breakdown
from schemes.models import Plan, Scheme
from schemes.services_plan_catalog import (
    normalize_plan_code,
    pull_plan_from_code,
    resolve_plan_by_code,
)


PHASE1_RENAME_OLD = '2020-01-01'
PHASE1_RENAME_NEW = '2020/1'

# (policy_number, first_name, last_name, id_number)
PHASE2_CHILDREN_TO_EXTENDED: tuple[tuple[str, str, str, str], ...] = (
    ('10035/23', 'Vusi.P', 'Manganye', '0512185583089'),
    ('1051/24-B', 'Surprise', 'Mlangeni', '0505226223087'),
    ('1051/24-B', 'Dimkatso', 'Mahlangu', '0509181015082'),
    ('872/2', 'Sphiwe', 'Sambo', '0512185756081'),
    ('130/24', 'Pearl', 'Masango', '0512180389086'),
    ('00470/22', 'Ntokozo', 'Mnguni', '0512265855084'),
    ('963/23', 'Mthokozisi', 'Nyathikazi', '0512235314089'),
)

# (policy_number, target_plan_code, reason)
PHASE3_DIRECT_PLAN_FIXES: tuple[tuple[str, str, str], ...] = (
    ('10025/23', 'CNTM61864R15K', 'Over-tiered CNTM9 -> CNTM6 (6 extendeds)'),
    ('742/21', 'CNTM61864R15K', 'Over-tiered CNTM9 -> CNTM6 (6 extendeds)'),
    ('311/18', 'CNTM61864R15K', 'Over-tiered CNTM9 -> CNTM6 (6 extendeds)'),
    ('870/21', 'CNTM61864R20K', 'Over-tiered CNTM9 -> CNTM6 (6 extendeds)'),
    ('963/23', 'CNTM67584R20K', 'Main member turned 75 (65-74 -> 75-89)'),
    ('872/2', 'CNTM96574R15K', 'Capacity upgrade after 21yo reclass (7 extendeds)'),
    ('130/24', 'CNTM131864R20K', 'Capacity upgrade after 21yo reclass (10 extendeds)'),
)

# Each entry: (parent_policy_no, parent_target_code, [(new_pol_no, first, last, id_number, plan_code), ...])
PHASE4_SPLITS: tuple[tuple[str, str, tuple[tuple[str, str, str, str, str], ...]], ...] = (
    ('0037/23', 'CNTMC1864R15K', (
        ('0037/23-1', 'Portia', 'Mshugwana', '9610301187081', 'CNTSM1864R15K'),
        ('0037/23-2', 'Mantwa', 'Sithole', '8710051234082', 'CNTSM1864R15K'),
    )),
    ('010/15', 'CNTSM6574R15K', (
        ('010/15-1', 'Solly', 'Mabena', '8203305806087', 'CNTSM1864R15K'),
        ('010/15-2', 'Bathabile', 'Mabena', '9312030216089', 'CNTSM1864R15K'),
    )),
    ('062/16', 'CNTSM7584R15K', (
        ('062/16-1', 'Jackie.Sello', 'Baloyi', '8802205373088', 'CNTSM1864R15K'),
        ('062/16-2', 'Micheal', 'Thapelo', '9012015396084', 'CNTSM1864R15K'),
    )),
    ('10021/23', 'CNTMC1864R20K', (
        ('10021/23-1', 'Popi', 'Mnguni', '6210280259085', 'CNTSM1864R20K'),
        ('10021/23-2', 'Sindi', 'Mnguni', '9003301047085', 'CNTSM1864R20K'),
    )),
    ('10046/24', 'CNTMC1864R10K', (
        ('10046/24-1', 'Langa.Edwin', 'Nkosi', '7210025620087', 'CNTSM1864R10K'),
    )),
    ('1057/24', 'CNTMC1864R25K', (
        ('1057/24-1', 'Davd.K', 'Maselela', '8212085501081', 'CNTSM1864R25K'),
    )),
    ('1071/24', 'CNTMC1864R20K', (
        ('1071/24-1', 'Nonkululeko', 'Nkosi', '9007241080080', 'CNTSM1864R20K'),
        ('1071/24-2', 'Prudence', 'Nkosi', '9312251394086', 'CNTSM1864R20K'),
    )),
    ('1083/25', 'CNTMC1864R15K', (
        ('1083/25-1', 'Petrus.L', 'Magana', '8304095329080', 'CNTSM1864R15K'),
        ('1083/25-2', 'Pulane.M', 'Magana', '4501130192084', 'CNTSM7584R15K'),
    )),
    ('1087/25', 'CNTMC1864R10K', (
        ('1087/25-1', 'Ndleleni.E', 'Dlamini', '7906095504081', 'CNTSM1864R10K'),
    )),
    ('120/23', 'CNTSM7584R15K', (
        ('120/23-1', 'Manie', 'Vilakazi', '7106240623081', 'CNTSM1864R15K'),
    )),
    ('2008/25', 'CNTSM7584R15K', (
        ('2008/25-1', 'Annah.Nomas', 'Vunati', '8505241063080', 'CNTSM1864R15K'),
        ('2008/25-2', 'Lerato', 'Rampedi', '0406171127086', 'CNTSM1864R15K'),
    )),
    ('2026/25', 'CNTSM1864R20K', (
        ('2026/25-1', 'Nomsa', 'Mbonani', '0509211125083', 'CNTSM1864R20K'),
    )),
    ('2029/25', 'CNTSM1864R20K', (
        ('2029/25-1', 'Hendrick', 'Mozima', '6809115605089', 'CNTSM1864R20K'),
        ('2029/25-2', 'Sphiwe', 'Mozima', '9603065736086', 'CNTSM1864R20K'),
    )),
    ('2071/26', 'CNTMC1864R20K', (
        ('2071/26-1', 'Welcome', 'Mabuza', '9801116022080', 'CNTSM1864R20K'),
        ('2071/26-2', 'William', 'Mabuza', '8904196022086', 'CNTSM1864R20K'),
    )),
    ('400/23', 'CNTMC1864R10K', (
        ('400/23-1', 'Ripfumelo', 'Dibakwane', '9509141255084', 'CNTSM1864R10K'),
    )),
    ('764/20', 'CNTMC1864R15K', (
        ('764/20-1', 'Miemie', 'Madumeja', '8502022385089', 'CNTSM1864R15K'),
        ('764/20-2', 'Martha', 'Madumeja', '0412091353083', 'CNTSM1864R15K'),
    )),
    ('778/22', 'CNTSM1864R15K', (
        ('778/22-1', 'Rose', 'Mtau', '7005052169085', 'CNTSM1864R15K'),
        ('778/22-2', 'Jim', 'Tau', '6710075354082', 'CNTSM1864R15K'),
    )),
    ('900/21', 'CNTSM1864R15K', (
        ('900/21-1', 'Siyabonga', 'Mahlangu', '0306165610081', 'CNTSM1864R15K'),
    )),
    ('943/22', 'CNTMC6574R10K', (
        ('943/22-1', 'Thulani.Eric', 'Themba', '8307045064087', 'CNTSM1864R10K'),
    )),
    ('950/21', 'CNTSM1864R15K', (
        ('950/21-1', 'Londiwe', 'Ngomane', '9401060577088', 'CNTSM1864R15K'),
    )),
    ('956/23', 'CNTSM1864R15K', (
        ('956/23-1', 'Sello', 'Mafulako', '8405205404083', 'CNTSM1864R15K'),
    )),
)

_PLAN_PREFIX_TO_NAME = {
    'CNTSM': 'CNT SINGLE MEMBER',
    'CNTMC': 'CNT MEMBER + CHILDREN PLAN',
    'CNTMS': 'CNT MEMBER + SPOUSE PLAN',
    'CNTFAM': 'CNT FAMILY PLAN',
    'CNTM6': 'CNT MEMBER + 6 PLAN',
    'CNTM9': 'CNT MEMBER + 9 PLAN',
    'CNTM13': 'CNT MEMBER + 13 PLAN',
    'CNTM15': 'CNT MEMBER + 15 PLAN',
}
_BAND_TO_LABEL = {
    '1864': '(18 - 64)',
    '6574': '(65 - 74)',
    '7584': '(75 - 89)',
}


def _plan_code_to_name(plan_code: str) -> str:
    code = normalize_plan_code(plan_code)
    m = re.match(r'^(CNTSM|CNTMC|CNTMS|CNTFAM|CNTM6|CNTM9|CNTM13|CNTM15)(1864|6574|7584)R(\d+)K$', code)
    if not m:
        return ''
    prefix, band, cov_k = m.group(1), m.group(2), int(m.group(3))
    return f'{_PLAN_PREFIX_TO_NAME[prefix]} - {_BAND_TO_LABEL[band]} - R{cov_k} 000'


def _clean_digits(value: str | None) -> str:
    return re.sub(r'\D', '', str(value or ''))


def _norm_name(value: str | None) -> str:
    return re.sub(r'\s+', ' ', str(value or '').strip()).lower()


def _parse_sa_id_meta(raw_id: str | None) -> tuple[date | None, str | None]:
    digits = _clean_digits(raw_id)
    if len(digits) != 13:
        return (None, None)
    yy, mm, dd = int(digits[0:2]), int(digits[2:4]), int(digits[4:6])
    today = date.today()
    year = (2000 + yy) if yy <= (today.year % 100) else (1900 + yy)
    dob = None
    try:
        dob = date(year, mm, dd)
        if dob > today:
            dob = date(1900 + yy, mm, dd)
    except ValueError:
        dob = None
    gender = 'Male' if int(digits[6:10]) >= 5000 else 'Female'
    return (dob, gender)


def _find_policy(scheme: Scheme, policy_no: str) -> Policy | None:
    return (
        Policy.objects.select_related('member', 'plan', 'scheme', 'underwritten_by')
        .filter(scheme=scheme)
        .filter(Q(policy_number__iexact=policy_no) | Q(membership_number__iexact=policy_no))
        .order_by('id')
        .first()
    )


def _find_dependent(policy: Policy, first_name: str, last_name: str, id_number: str) -> Dependent | None:
    """Match dependent in Python because Dependent.id_number is encrypted."""
    deps = list(policy.dependents.all().order_by('id'))
    target_digits = _clean_digits(id_number)
    if len(target_digits) == 13:
        for dep in deps:
            if _clean_digits(dep.id_number) == target_digits:
                return dep
    target_fn = _norm_name(first_name)
    target_ln = _norm_name(last_name)
    for dep in deps:
        if _norm_name(dep.first_name) == target_fn and _norm_name(dep.last_name) == target_ln:
            return dep
    return None


def _scheme_active_totals(scheme: Scheme) -> tuple[int, Decimal, Decimal, Decimal]:
    pols = list(Policy.objects.select_related('plan').filter(scheme=scheme, status='active'))
    tot_uw = Decimal('0.00')
    tot_ws = Decimal('0.00')
    tot_ret = Decimal('0.00')
    for pol in pols:
        breakdown = get_plan_rate_breakdown(pol.plan, pol)
        tot_uw += breakdown['underwriter_premium']
        tot_ws += breakdown['wholesale_amount']
        tot_ret += breakdown['retail_premium']
    return len(pols), tot_uw, tot_ws, tot_ret


def _resolve_scheme_plan(scheme: Scheme, plan_code: str, cache: dict[str, Plan]) -> tuple[Plan, bool]:
    """
    Return (plan, pulled_from_master) for `plan_code` on `scheme`.
    Uses wholesale rate as retail rate when pulling from branch master templates so
    Rest of Life's Retail == Wholesale pricing is preserved.
    """
    code = normalize_plan_code(plan_code)
    if code in cache:
        return cache[code], False

    existing = (
        Plan.objects.filter(scheme=scheme, is_master_template=False, template_code__iexact=code)
        .order_by('id')
        .first()
    )
    if not existing:
        std_name = _plan_code_to_name(code)
        if std_name:
            existing = (
                Plan.objects.filter(scheme=scheme, is_master_template=False, name__iexact=std_name)
                .order_by('id')
                .first()
            )
    if existing:
        cache[code] = existing
        return existing, False

    master = resolve_plan_by_code(
        plan_code=code,
        branch=scheme.branch,
        underwriter='CLIENTELE',
        prefer_master=True,
    )
    if not master:
        master = resolve_plan_by_code(
            plan_code=code,
            branch=scheme.branch,
            prefer_master=True,
        )
    if not master:
        raise CommandError(
            f'Plan code "{code}" not found on scheme "{scheme.name}" '
            f'or in branch "{scheme.branch.name}" master templates.'
        )

    eff_ws = master.effective_wholesale_rate
    try:
        pulled = pull_plan_from_code(
            code,
            scheme,
            master_plan_id=master.pk,
            retail_premium=eff_ws,
            wholesale_rate=eff_ws,
        )
    except ValidationError as exc:
        raise CommandError(f'Failed pulling plan "{code}" into "{scheme.name}": {exc}') from exc

    cache[code] = pulled
    return pulled, True


def _apply_plan_to_policy(policy: Policy, target_plan: Plan) -> tuple[bool, int]:
    target_cover = Decimal(target_plan.main_cover or 0).quantize(Decimal('0.01'))
    target_prem = Decimal(target_plan.effective_retail_rate or 0).quantize(Decimal('0.01'))

    cur_cover = Decimal(policy.cover_amount or 0).quantize(Decimal('0.01'))
    cur_prem = Decimal(policy.premium_amount or 0).quantize(Decimal('0.01'))

    changed = (policy.plan_id != target_plan.pk) or (cur_cover != target_cover) or (cur_prem != target_prem)
    if changed:
        policy.plan = target_plan
        policy.cover_amount = target_cover
        policy.premium_amount = target_prem
        policy.save(update_fields=['plan', 'cover_amount', 'premium_amount', 'updated_at'])

    zeroed = (
        Dependent.objects.filter(policy=policy)
        .exclude(premium_amount=Decimal('0.00'))
        .update(premium_amount=Decimal('0.00'))
    )
    return changed, zeroed


class Command(BaseCommand):
    help = 'Apply all approved Rest of Life (LGGS) policy & dependent audit fixes.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            default='Rest of Life',
            help='Scheme name or ID to target (default: "Rest of Life").',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to the database (default is dry-run with rollback).',
        )

    def _resolve_scheme(self, identifier: str) -> Scheme:
        raw = str(identifier or '').strip()
        if raw.isdigit():
            scheme = Scheme.objects.select_related('branch').filter(pk=int(raw)).first()
            if scheme:
                return scheme
        scheme = Scheme.objects.select_related('branch').filter(name__iexact=raw).first()
        if not scheme:
            scheme = Scheme.objects.select_related('branch').filter(name__icontains=raw).first()
        if not scheme:
            raise CommandError(f'Scheme "{identifier}" not found.')
        return scheme

    def handle(self, *args, **options):
        scheme = self._resolve_scheme(options['scheme'])
        apply = bool(options['apply'])
        mode = 'APPLY' if apply else 'DRY-RUN'

        self.stdout.write(self.style.NOTICE(
            f'=== Rest of Life Audit Fix ({mode}) | Scheme: {scheme.name} '
            f'(id={scheme.pk}, branch={scheme.branch.name}) ==='
        ))

        def _execute():
            before_cnt, before_uw, before_ws, before_ret = _scheme_active_totals(scheme)
            plan_cache: dict[str, Plan] = {}
            plans_pulled: list[str] = []

            def get_plan(code: str) -> Plan:
                plan, pulled = _resolve_scheme_plan(scheme, code, plan_cache)
                if pulled:
                    plans_pulled.append(f'{code} ({plan.name}, WS/Ret R{plan.effective_retail_rate:.2f})')
                return plan

            # Phase 1: Rename '2020-01-01' -> '2020/1'
            renamed_count = 0
            old_pol = _find_policy(scheme, PHASE1_RENAME_OLD)
            new_pol_exists = _find_policy(scheme, PHASE1_RENAME_NEW)
            if old_pol and not new_pol_exists:
                old_pol.policy_number = PHASE1_RENAME_NEW
                old_pol.membership_number = PHASE1_RENAME_NEW
                old_pol.unique_policy_number = PHASE1_RENAME_NEW
                old_pol.base_policy_number = Policy.extract_base_policy_number(PHASE1_RENAME_NEW)
                old_pol.save(update_fields=[
                    'policy_number',
                    'membership_number',
                    'unique_policy_number',
                    'base_policy_number',
                    'updated_at',
                ])
                renamed_count = 1
                self.stdout.write(
                    f'  [PHASE 1] Renamed {PHASE1_RENAME_OLD} -> {PHASE1_RENAME_NEW} '
                    f'({old_pol.member.full_name})'
                )
            elif new_pol_exists:
                self.stdout.write(f'  [PHASE 1] Already renamed: {PHASE1_RENAME_NEW} exists.')
            else:
                self.stdout.write(self.style.WARNING(
                    f'  [PHASE 1] Missing policy {PHASE1_RENAME_OLD} and {PHASE1_RENAME_NEW}.'
                ))

            # Phase 2: Reclassify 7 children who turned 21 -> Extended Family
            reclassified_count = 0
            reclass_already = 0
            reclass_missing = []
            for pol_no, fn, ln, id_no in PHASE2_CHILDREN_TO_EXTENDED:
                pol = _find_policy(scheme, pol_no)
                if not pol:
                    reclass_missing.append(f'{pol_no} ({fn} {ln}): policy missing')
                    continue
                dep = _find_dependent(pol, fn, ln, id_no)
                if not dep:
                    reclass_missing.append(f'{pol_no} ({fn} {ln}): dependent missing')
                    continue
                target_cover = Decimal(pol.cover_amount or 0).quantize(Decimal('0.01'))
                cur_cover = Decimal(dep.cover_amount or 0).quantize(Decimal('0.01'))
                cur_prem = Decimal(dep.premium_amount or 0).quantize(Decimal('0.01'))
                if (
                    dep.relationship == 'Extended Family'
                    and cur_prem == Decimal('0.00')
                    and cur_cover == target_cover
                ):
                    reclass_already += 1
                    continue
                old_rel = dep.relationship
                dep.relationship = 'Extended Family'
                dep.premium_amount = Decimal('0.00')
                dep.cover_amount = target_cover
                dep.save(update_fields=['relationship', 'premium_amount', 'cover_amount'])
                reclassified_count += 1
                self.stdout.write(
                    f'  [PHASE 2] {pol_no}: {dep.first_name} {dep.last_name} '
                    f'({old_rel} -> Extended Family, cover R{target_cover:.2f})'
                )

            # Phase 3: Direct plan corrections (7 active policies)
            direct_updated = 0
            direct_already = 0
            direct_missing = []
            dep_prems_zeroed = 0
            for pol_no, target_code, reason in PHASE3_DIRECT_PLAN_FIXES:
                pol = _find_policy(scheme, pol_no)
                if not pol:
                    direct_missing.append(f'{pol_no} -> {target_code}')
                    continue
                target_plan = get_plan(target_code)
                old_plan_name = pol.plan.name if pol.plan_id else 'None'
                old_prem = Decimal(pol.premium_amount or 0).quantize(Decimal('0.01'))
                changed, zeroed = _apply_plan_to_policy(pol, target_plan)
                dep_prems_zeroed += zeroed
                if changed:
                    direct_updated += 1
                    self.stdout.write(
                        f'  [PHASE 3] {pol_no} ({pol.member.full_name}): '
                        f'{old_plan_name} (R{old_prem:.2f}) -> {target_plan.name} '
                        f'(R{target_plan.effective_retail_rate:.2f}) | {reason}'
                    )
                else:
                    direct_already += 1

            # Phase 4: Split 21 active CNTM6 policies (32 extended sub-policies)
            parents_updated = 0
            parents_already = 0
            parents_missing = []
            splits_created = 0
            splits_synced = 0
            deps_removed = 0
            split_deps_missing = []

            for parent_no, parent_target_code, ext_specs in PHASE4_SPLITS:
                parent_pol = _find_policy(scheme, parent_no)
                if not parent_pol:
                    parents_missing.append(parent_no)
                    continue

                base_no = parent_pol.base_policy_number or parent_pol.policy_number or parent_no
                parent_member = parent_pol.member

                for new_pol_no, fn, ln, id_no, split_code in ext_specs:
                    split_plan = get_plan(split_code)
                    split_cover = Decimal(split_plan.main_cover or 0).quantize(Decimal('0.01'))
                    split_prem = Decimal(split_plan.effective_retail_rate or 0).quantize(Decimal('0.01'))

                    existing_sub = _find_policy(scheme, new_pol_no)
                    if existing_sub:
                        sub_changed = (
                            existing_sub.plan_id != split_plan.pk
                            or Decimal(existing_sub.cover_amount or 0).quantize(Decimal('0.01')) != split_cover
                            or Decimal(existing_sub.premium_amount or 0).quantize(Decimal('0.01')) != split_prem
                            or existing_sub.parent_policy_id != parent_pol.pk
                            or existing_sub.base_policy_number != base_no
                        )
                        if sub_changed:
                            existing_sub.plan = split_plan
                            existing_sub.cover_amount = split_cover
                            existing_sub.premium_amount = split_prem
                            existing_sub.parent_policy = parent_pol
                            existing_sub.base_policy_number = base_no
                            existing_sub.save(update_fields=[
                                'plan',
                                'cover_amount',
                                'premium_amount',
                                'parent_policy',
                                'base_policy_number',
                                'updated_at',
                            ])
                        splits_synced += 1
                    else:
                        dep = _find_dependent(parent_pol, fn, ln, id_no)
                        if not dep:
                            split_deps_missing.append(f'{parent_no} -> {new_pol_no} ({fn} {ln})')
                            continue

                        id_dob, id_gender = _parse_sa_id_meta(dep.id_number or id_no)
                        dob = dep.date_of_birth or id_dob or date(2000, 1, 1)
                        gender = dep.gender or id_gender or 'Female'
                        clean_id = _clean_digits(dep.id_number) or _clean_digits(id_no)

                        new_member = Member.objects.create(
                            first_name=dep.first_name or fn,
                            last_name=dep.last_name or ln,
                            id_number=clean_id,
                            date_of_birth=dob,
                            gender=gender,
                            phone_number=(parent_member.phone_number or '0000000000'),
                            physical_address_line_1=parent_member.physical_address_line_1 or '',
                            physical_address_line_2=parent_member.physical_address_line_2 or '',
                            physical_address_city=parent_member.physical_address_city or '',
                            physical_address_postal_code=parent_member.physical_address_postal_code or '',
                        )

                        Policy.objects.create(
                            member=new_member,
                            scheme=scheme,
                            plan=split_plan,
                            policy_number=new_pol_no,
                            membership_number=new_pol_no,
                            unique_policy_number=new_pol_no,
                            base_policy_number=base_no,
                            parent_policy=parent_pol,
                            member_branch=parent_pol.member_branch or '',
                            inception_date=parent_pol.inception_date,
                            start_date=parent_pol.start_date,
                            cover_date=parent_pol.cover_date,
                            payment_method=parent_pol.payment_method or 'EFT',
                            underwritten_by=parent_pol.underwritten_by,
                            status='active',
                            is_complete=True,
                            cover_amount=split_cover,
                            premium_amount=split_prem,
                        )
                        splits_created += 1
                        self.stdout.write(
                            f'  [PHASE 4 SPLIT] {new_pol_no} ({new_member.full_name}) '
                            f'-> {split_plan.name} (R{split_prem:.2f}) | parent={parent_no}'
                        )

                    # Always remove the split extended dependent row(s) if still attached to parent
                    dep_to_remove = _find_dependent(parent_pol, fn, ln, id_no)
                    if dep_to_remove:
                        removed, _ = Dependent.objects.filter(pk=dep_to_remove.pk).delete()
                        deps_removed += removed

                parent_target_plan = get_plan(parent_target_code)
                old_p_name = parent_pol.plan.name if parent_pol.plan_id else 'None'
                old_p_prem = Decimal(parent_pol.premium_amount or 0).quantize(Decimal('0.01'))
                changed, zeroed = _apply_plan_to_policy(parent_pol, parent_target_plan)
                dep_prems_zeroed += zeroed
                if changed:
                    parents_updated += 1
                    self.stdout.write(
                        f'  [PHASE 4 PARENT] {parent_no} ({parent_member.full_name}): '
                        f'{old_p_name} (R{old_p_prem:.2f}) -> {parent_target_plan.name} '
                        f'(R{parent_target_plan.effective_retail_rate:.2f})'
                    )
                else:
                    parents_already += 1

            after_cnt, after_uw, after_ws, after_ret = _scheme_active_totals(scheme)

            self.stdout.write('')
            self.stdout.write('--- Summary ---')
            self.stdout.write(f'Plans pulled from {scheme.branch.name} master templates: {len(plans_pulled)}')
            for line in plans_pulled:
                self.stdout.write(f'  + {line}')
            self.stdout.write(f'Phase 1 renamed (2020-01-01 -> 2020/1): {renamed_count}')
            self.stdout.write(
                f'Phase 2 children reclassified to Extended Family: '
                f'updated={reclassified_count}, already_ok={reclass_already}, missing={len(reclass_missing)}'
            )
            for msg in reclass_missing:
                self.stdout.write(self.style.WARNING(f'  ! {msg}'))
            self.stdout.write(
                f'Phase 3 direct plan corrections: '
                f'updated={direct_updated}, already_ok={direct_already}, missing={len(direct_missing)}'
            )
            for msg in direct_missing:
                self.stdout.write(self.style.WARNING(f'  ! {msg}'))
            self.stdout.write(
                f'Phase 4 splits: parents_updated={parents_updated}, parents_already_ok={parents_already}, '
                f'parents_missing={len(parents_missing)}, splits_created={splits_created}, '
                f'splits_synced={splits_synced}, dependent_rows_removed={deps_removed}, '
                f'missing_split_deps={len(split_deps_missing)}'
            )
            for msg in parents_missing:
                self.stdout.write(self.style.WARNING(f'  ! Missing parent policy: {msg}'))
            for msg in split_deps_missing:
                self.stdout.write(self.style.WARNING(f'  ! Missing split dependent: {msg}'))
            self.stdout.write(f'Dependent premiums zeroed: {dep_prems_zeroed}')
            self.stdout.write('')
            self.stdout.write(
                f'Active Policies: {before_cnt} -> {after_cnt} ({after_cnt - before_cnt:+d})'
            )
            self.stdout.write(
                f'Underwriter Premium: R{before_uw:,.2f} -> R{after_uw:,.2f} (R{after_uw - before_uw:+,.2f})'
            )
            self.stdout.write(
                f'Wholesale Premium:   R{before_ws:,.2f} -> R{after_ws:,.2f} (R{after_ws - before_ws:+,.2f})'
            )
            self.stdout.write(
                f'Retail Premium:      R{before_ret:,.2f} -> R{after_ret:,.2f} (R{after_ret - before_ret:+,.2f})'
            )

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(self.style.SUCCESS(
                '\nAPPLIED: Rest of Life audit fixes persisted.'
            ))
        else:
            with transaction.atomic():
                _execute()
                transaction.set_rollback(True)
            self.stdout.write(self.style.WARNING(
                '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
            ))
