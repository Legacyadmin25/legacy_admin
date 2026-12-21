"""
Django management command to apply all approved CJ Funeral Undertakers audit fixes:

  1. Upgrade CJFU129 (3 Extended Family lives on SINGLE MEMBER) to CNT MEMBER + 6 PLAN - (18 - 64) - R15 000.
  2. Downgrade empty MEMBER + 6 / MEMBER + CHILDREN policies to CNT SINGLE MEMBER
     (CFU000027, CJFU78, CJFU78-1 [also R20k -> R15k], CJFU82, CJFU82-1) only when 0 dependents exist.
  3. Backfill the 3 active classified dependents from cj_digipol.xlsx onto CFU000013 (Tollie Kenneth Dlwati)
     and ensure CNT MEMBER + 6 PLAN - (75 - 89) - R30 000 (never adding main member or beneficiary as dependent).
  4. Backfill the 3 active classified family members onto CFU000036 (Derick Links: Spouse Roseline Links,
     Child D J Chirando Links, Extended Family Damiane Gushwine Links), upgrade CFU000036 to
     CNT MEMBER + 6 PLAN - (18 - 64) - R30 000, and clone CFU000036 -> CFU000036-1 on the exact same
     R30 000 plan with the same spouse, dependents, and beneficiaries (never adding beneficiaries as dependents).
  5. Move Pieter Goodwill Nero's 5 Active policies (ABC63, ABC64, CJFU62, CJFU62-1 [also R20k -> R15k], CJFU66)
     from (18 - 64) to (65 - 74), and fix CJFU90's swapped name, 12-digit ID, DOB, and gender.
  6. Fix the remaining 4 R45 000 over-split -1 sub-policies (CJFU139-1, CJFU140-1, CJFU161-1, CJFU168-1)
     from R20 000 to R15 000.
  7. Add missing main-only -1 splits for under-covered Single Member policies:
     - CFU000020 (R30 000) + CFU000020-1 (R20 000) = R50 000
     - CJFU106 (R30 000) + CJFU106-1 (R15 000) = R45 000

Cancelled / already-separately-insured extended lives are intentionally NOT added.
Beneficiaries are NEVER added as dependents.

Usage (dry-run by default):
  python manage.py fix_cj_funeral_audit
  python manage.py fix_cj_funeral_audit --apply
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from import_data.management.commands.fix_tfsg_audit_issues import (
    _build_clientele_plan_spec,
    _count_policy_dependents,
    _sync_dependent_pricing,
)
from import_data.management.commands.fix_tfsg_maake_and_raise import _resolve_scheme_plan
from import_data.services_tfsg_import import _build_master_plan_index
from members.management.commands.clone_policy_sub import _clone_full_member, _find_policy
from members.models import Beneficiary, Dependent, Policy
from members.services_policy_pricing import recalculate_policy_pricing
from schemes.models import Plan, Scheme
from utils.easypay import generate_easypay_number_for_policy

CFU000013_ACTIVE_DEPENDENTS: tuple[dict, ...] = (
    {
        'relationship': 'Extended Family',
        'first_name': 'Jane',
        'last_name': 'Dlwati',
        'id_number': '5910070190082',
        'date_of_birth': date(1959, 10, 7),
        'gender': 'Female',
    },
    {
        'relationship': 'Extended Family',
        'first_name': 'Seraa Betta',
        'last_name': 'Dlwati',
        'id_number': '9702040341085',
        'date_of_birth': date(1997, 2, 4),
        'gender': 'Female',
    },
    {
        'relationship': 'Child',
        'first_name': 'Melokuhle Warona Magnificen',
        'last_name': 'Dlwati',
        'id_number': '2408100673089',
        'date_of_birth': date(2024, 8, 10),
        'gender': 'Female',
    },
)

CFU000036_SPOUSE = {
    'first_name': 'Roseline',
    'last_name': 'Links',
    'id_number': '8004070478080',
    'date_of_birth': date(1980, 4, 7),
    'gender': 'Female',
}

CFU000036_ACTIVE_DEPENDENTS: tuple[dict, ...] = (
    {
        'relationship': 'Child',
        'first_name': 'D J Chirando',
        'last_name': 'Links',
        'id_number': '0901225875086',
        'date_of_birth': date(2009, 1, 22),
        'gender': 'Male',
    },
    {
        'relationship': 'Extended Family',
        'first_name': 'Damiane Gushwine',
        'last_name': 'Links',
        'id_number': '9603245536083',
        'date_of_birth': date(1996, 3, 24),
        'gender': 'Male',
    },
)

PHASE2_EMPTY_DOWNGRADES: tuple[tuple[str, str, tuple[int, int], int], ...] = (
    ('CFU000027', 'SINGLE MEMBER', (18, 64), 30000),
    ('CJFU78', 'SINGLE MEMBER', (18, 64), 30000),
    ('CJFU78-1', 'SINGLE MEMBER', (18, 64), 15000),
    ('CJFU82', 'SINGLE MEMBER', (18, 64), 30000),
    ('CJFU82-1', 'SINGLE MEMBER', (18, 64), 10000),
)

PHASE5_NERO_AGE_FIXES: tuple[tuple[str, str, tuple[int, int], int], ...] = (
    ('ABC63', 'SINGLE MEMBER', (65, 74), 20000),
    ('ABC64', 'SINGLE MEMBER', (65, 74), 30000),
    ('CJFU62', 'SINGLE MEMBER', (65, 74), 30000),
    ('CJFU62-1', 'SINGLE MEMBER', (65, 74), 15000),
    ('CJFU66', 'SINGLE MEMBER', (65, 74), 15000),
)

PHASE6_OVERSPLIT_SUBS: tuple[str, ...] = (
    'CJFU139-1',
    'CJFU140-1',
    'CJFU161-1',
    'CJFU168-1',
)

PHASE8_CANCELLED_EXT_MAIN_FIXES: tuple[dict, ...] = (
    {
        'policy_number': 'CJFU 0000022',
        'main': {
            'first_name': 'Syndey',
            'last_name': 'Sokhwena',
            'id_number': '8407035061083',
            'date_of_birth': date(1984, 7, 3),
            'gender': 'Male',
            'phone_number': '0796231246',
        },
        'remove_dep_ids': ('8407035061083', '8606040154086'),
        'target_plan': ('SINGLE MEMBER', (18, 64), 30000),
    },
    {
        'policy_number': 'CJFU 0000024',
        'main': {
            'first_name': 'Mafha',
            'last_name': 'Louw',
            'id_number': '0509256439084',
            'date_of_birth': date(2005, 9, 25),
            'gender': 'Female',
            'phone_number': '0823834605',
        },
        'remove_dep_ids': ('0509256439084', '8212106346086', '8411105163084', '9507141161088'),
        'target_plan': ('SINGLE MEMBER', (18, 64), 15000),
    },
    {
        'policy_number': 'CJFU 0000027',
        'main': {
            'first_name': 'Marisha',
            'last_name': 'Kakora',
            'id_number': '9202050165086',
            'date_of_birth': date(1992, 2, 5),
            'gender': 'Female',
            'phone_number': '0769020583',
        },
        'remove_dep_ids': ('9202050165086', '8701265554084', '8804240388089'),
        'target_plan': ('MEMBER + CHILDREN', (18, 64), 15000),
    },
)

PHASE8_SPOUSE_SWAPS: tuple[dict, ...] = (
    {
        'policy_number': 'CFU000012',
        'main': {
            'first_name': 'Maria',
            'last_name': 'Baartman',
            'id_number': '6303060157080',
            'date_of_birth': date(1963, 3, 6),
            'gender': 'Female',
            'phone_number': '0799104846',
        },
        'spouse': {
            'first_name': 'Ben',
            'last_name': 'Baartman',
            'id_number': '6703265699085',
            'date_of_birth': date(1967, 3, 26),
            'gender': 'Male',
        },
    },
    {
        'policy_number': 'CJFU 0000016',
        'main': {
            'first_name': 'Jacob',
            'last_name': 'Top',
            'id_number': '6505126073081',
            'date_of_birth': date(1965, 5, 12),
            'gender': 'Male',
            'phone_number': '0613387481',
        },
        'spouse': {
            'first_name': 'Lya',
            'last_name': 'Top',
            'id_number': '7201020634082',
            'date_of_birth': date(1972, 1, 2),
            'gender': 'Female',
        },
    },
    {
        'policy_number': 'CJOM0023',
        'main': {
            'first_name': 'Jacob',
            'last_name': 'Top',
            'id_number': '6505126073081',
            'date_of_birth': date(1965, 5, 12),
            'gender': 'Male',
            'phone_number': '0613387481',
        },
        'spouse': {
            'first_name': 'Lya',
            'last_name': 'Top',
            'id_number': '7201020634082',
            'date_of_birth': date(1972, 1, 2),
            'gender': 'Female',
        },
    },
)

PHASE8_CJFU91_SWAP = {
    'policy_number': 'CJFU91',
    'main': {
        'first_name': 'Toy',
        'last_name': 'Sandy',
        'id_number': '6504155229086',
        'date_of_birth': date(1965, 4, 15),
        'gender': 'Male',
    },
    'extended': {
        'relationship': 'Extended Family',
        'first_name': 'Ronel',
        'last_name': 'Sandy',
        'id_number': '9803100327087',
        'date_of_birth': date(1998, 3, 10),
        'gender': 'Female',
    },
}


def _clean_id(value: str | None) -> str:
    return re.sub(r'\D+', '', str(value or ''))


def _find_scheme_policy_flex(scheme: Scheme, pol_no: str) -> Policy | None:
    """Find policy by exact policy/membership number, falling back to space-normalized match."""
    pol = _find_policy(scheme, pol_no)
    if pol is not None:
        return pol
    compact = re.sub(r'\s+', '', (pol_no or '')).upper()
    pol = _find_policy(scheme, compact)
    if pol is not None:
        return pol
    for candidate in (
        Policy.objects.select_related('member', 'plan', 'scheme', 'scheme__branch')
        .prefetch_related('dependents', 'beneficiaries')
        .filter(scheme=scheme)
        .order_by('id')
    ):
        for field in (candidate.policy_number, candidate.membership_number, candidate.unique_policy_number):
            if field and re.sub(r'\s+', '', field).upper() == compact:
                return candidate
    return None


def _resolve_cached_plan(
    scheme: Scheme,
    group_key: str,
    band: tuple[int, int],
    cover_int: int,
    master_by_code: dict,
    master_by_name: dict,
    plan_cache: dict[tuple[int, str], Plan],
    *,
    apply: bool,
) -> tuple[Plan | None, str, str, str]:
    target_name, target_code = _build_clientele_plan_spec(group_key, band, cover_int)
    cache_key = (scheme.id, target_code)
    if cache_key in plan_cache:
        return plan_cache[cache_key], 'CACHED', target_name, target_code
    target_plan, plan_status = _resolve_scheme_plan(
        scheme,
        target_name,
        target_code,
        master_by_code,
        master_by_name,
        apply=apply,
    )
    if target_plan is not None:
        plan_cache[cache_key] = target_plan
    return target_plan, plan_status, target_name, target_code


def _assign_plan(
    policy: Policy,
    scheme: Scheme,
    group_key: str,
    band: tuple[int, int],
    cover_int: int,
    master_by_code: dict,
    master_by_name: dict,
    plan_cache: dict[tuple[int, str], Plan],
    *,
    apply: bool,
    now_ts,
) -> tuple[bool, str]:
    """Assign a Clientele plan to policy if plan/cover/premium differs. Returns (changed, log_desc)."""
    target_plan, plan_status, target_name, target_code = _resolve_cached_plan(
        scheme,
        group_key,
        band,
        cover_int,
        master_by_code,
        master_by_name,
        plan_cache,
        apply=apply,
    )
    cur_name = policy.plan.name if policy.plan_id else '(NONE)'
    same_plan = (
        policy.plan_id is not None
        and (
            (target_plan is not None and policy.plan_id == target_plan.id)
            or cur_name.strip().upper() == target_name.strip().upper()
        )
    )
    needs_update = not same_plan
    if same_plan and target_plan is not None:
        expected = recalculate_policy_pricing(policy, save=False)
        if (
            policy.cover_amount != expected['main_cover']
            or policy.premium_amount != expected['total_premium']
        ):
            needs_update = True

    if not needs_update:
        return False, f'{policy.policy_number}: already {target_name} ({target_code})'

    desc = (
        f'{policy.policy_number}: {cur_name} -> {target_name} ({target_code}) [{plan_status}]'
    )
    if apply and target_plan is not None:
        policy.plan = target_plan
        policy.cover_amount = target_plan.main_cover or Decimal(cover_int)
        policy.premium_amount = (
            target_plan.effective_retail_rate or target_plan.premium or Decimal('0.00')
        )
        policy.updated_at = now_ts
        policy.save(update_fields=['plan', 'cover_amount', 'premium_amount', 'updated_at'])
        _sync_dependent_pricing(policy, target_plan)
    return True, desc


def _ensure_dependent(policy: Policy, spec: dict, *, apply: bool) -> tuple[bool, str]:
    """Create a classified Dependent if missing, guarding against main member and beneficiaries."""
    spec_id = _clean_id(spec.get('id_number'))
    spec_first = (spec.get('first_name') or '').strip().lower()
    spec_last = (spec.get('last_name') or '').strip().lower()
    spec_dob = spec.get('date_of_birth')
    full_label = f"{spec['first_name']} {spec['last_name']}".strip()

    main_id = _clean_id(policy.member.id_number)
    if spec_id and main_id and spec_id == main_id:
        return False, f'SKIP {full_label}: matches main member ID'

    for ben in policy.beneficiaries.all():
        ben_id = _clean_id(ben.id_number)
        ben_name = (
            (ben.first_name or '').strip().lower(),
            (ben.last_name or '').strip().lower(),
        )
        if (spec_id and ben_id and spec_id == ben_id) or (
            spec_first and spec_last and (spec_first, spec_last) == ben_name
        ):
            return False, f'SKIP {full_label}: matches existing beneficiary (never add as dependent)'

    for dep in policy.dependents.all():
        dep_id = _clean_id(dep.id_number)
        if spec_id and dep_id and spec_id == dep_id:
            return False, f'already present: {full_label} ({spec_id})'
        dep_key = (
            (dep.first_name or '').strip().lower(),
            (dep.last_name or '').strip().lower(),
            dep.date_of_birth,
        )
        if dep_key == (spec_first, spec_last, spec_dob):
            return False, f'already present: {full_label}'

    if apply:
        Dependent.objects.create(
            policy=policy,
            relationship=spec['relationship'],
            first_name=spec['first_name'],
            last_name=spec['last_name'],
            id_number=spec.get('id_number') or '',
            date_of_birth=spec_dob,
            gender=spec.get('gender') or 'Other',
            cover_amount=Decimal('0.00'),
            premium_amount=Decimal('0.00'),
        )
    return True, f"ADD {spec['relationship']}: {full_label} (ID {spec.get('id_number') or ''})"


def _ensure_sub_clone(
    base_policy: Policy,
    scheme: Scheme,
    sub_pol_no: str,
    group_key: str,
    band: tuple[int, int],
    cover_int: int,
    include_family: bool,
    master_by_code: dict,
    master_by_name: dict,
    plan_cache: dict[tuple[int, str], Plan],
    *,
    apply: bool,
    now_ts,
) -> tuple[str, str]:
    """Create or sync a linked sub-policy clone. Returns (action_tag, description)."""
    base_pol_no = (base_policy.policy_number or base_policy.membership_number or '').strip()
    existing_sub = _find_policy(scheme, sub_pol_no)
    target_plan, plan_status, target_name, target_code = _resolve_cached_plan(
        scheme,
        group_key,
        band,
        cover_int,
        master_by_code,
        master_by_name,
        plan_cache,
        apply=apply,
    )
    base_deps = list(base_policy.dependents.all())
    base_bens = list(base_policy.beneficiaries.all())
    scope = 'WITH_FAMILY' if include_family else 'MAIN_ONLY'

    if existing_sub is None:
        desc = (
            f'{sub_pol_no} from {base_pol_no} -> {target_name} ({target_code}) '
            f'[{plan_status}, {scope}, deps={len(base_deps) if include_family else 0}, bens={len(base_bens)}]'
        )
        if not apply or target_plan is None:
            return 'CREATED', desc

        cloned_member = _clone_full_member(base_policy.member, include_spouse=include_family)
        sub_policy = Policy.objects.create(
            member=cloned_member,
            scheme=scheme,
            plan=target_plan,
            policy_number=sub_pol_no,
            membership_number=sub_pol_no,
            unique_policy_number=sub_pol_no,
            base_policy_number=base_pol_no,
            parent_policy=base_policy,
            member_branch=base_policy.member_branch,
            underwritten_by=base_policy.underwritten_by,
            servicing_notes=f'Cloned from {base_pol_no} for {target_name}.',
            status=base_policy.status,
            payment_method=base_policy.payment_method or 'EFT',
            eft_agreed=base_policy.eft_agreed,
            bank=base_policy.bank,
            branch_code=base_policy.branch_code,
            account_holder_name=base_policy.account_holder_name,
            account_number=base_policy.account_number,
            debit_instruction_day=base_policy.debit_instruction_day,
            inception_date=base_policy.inception_date,
            start_date=base_policy.start_date or base_policy.inception_date,
            cover_date=base_policy.cover_date,
            cover_amount=target_plan.main_cover or Decimal(cover_int),
            premium_amount=(
                target_plan.effective_retail_rate or target_plan.premium or Decimal('0.00')
            ),
            is_complete=True,
            created_at=now_ts,
            updated_at=now_ts,
        )
        prefix = (scheme.prefix or scheme.name[:3]).upper().replace(' ', '') or 'POL'
        sub_policy.uw_membership_number = f'{prefix}-{sub_policy.pk:06d}'
        ep_num = generate_easypay_number_for_policy(sub_policy)
        upd_fields = ['uw_membership_number']
        if ep_num:
            sub_policy.easypay_number = ep_num
            upd_fields.append('easypay_number')
        sub_policy.save(update_fields=upd_fields)

        if include_family:
            for dep in base_deps:
                Dependent.objects.create(
                    policy=sub_policy,
                    relationship=dep.relationship,
                    id_number=dep.id_number,
                    first_name=dep.first_name,
                    last_name=dep.last_name,
                    gender=dep.gender,
                    date_of_birth=dep.date_of_birth,
                    cover_amount=Decimal('0.00'),
                    premium_amount=Decimal('0.00'),
                )
        for ben in base_bens:
            Beneficiary.objects.create(
                policy=sub_policy,
                relationship_to_main_member=ben.relationship_to_main_member,
                id_number=ben.id_number,
                first_name=ben.first_name,
                last_name=ben.last_name,
                date_of_birth=ben.date_of_birth,
                gender=ben.gender,
                share=ben.share,
            )
        _sync_dependent_pricing(sub_policy, target_plan)
        return 'CREATED', desc

    # Existing sub-policy: check if plan/link/family/beneficiaries need syncing
    cur_plan_name = existing_sub.plan.name if existing_sub.plan_id else '(NONE)'
    same_plan = (
        existing_sub.plan_id is not None
        and (
            (target_plan is not None and existing_sub.plan_id == target_plan.id)
            or cur_plan_name.strip().upper() == target_name.strip().upper()
        )
    )
    needs_spouse_sync = False
    if include_family:
        src_m = base_policy.member
        dst_m = existing_sub.member
        needs_spouse_sync = bool(
            ((src_m.spouse_first_name or '').strip() or (src_m.spouse_last_name or '').strip())
            and not ((dst_m.spouse_first_name or '').strip() or (dst_m.spouse_last_name or '').strip())
        )

    existing_dep_keys = {
        (
            _clean_id(d.id_number),
            (d.first_name or '').strip().lower(),
            (d.last_name or '').strip().lower(),
            d.date_of_birth,
        )
        for d in existing_sub.dependents.all()
    }
    missing_deps = []
    if include_family:
        for dep in base_deps:
            dkey = (
                _clean_id(dep.id_number),
                (dep.first_name or '').strip().lower(),
                (dep.last_name or '').strip().lower(),
                dep.date_of_birth,
            )
            if dkey not in existing_dep_keys:
                missing_deps.append(dep)
                existing_dep_keys.add(dkey)

    existing_ben_keys = {
        (
            _clean_id(b.id_number),
            (b.first_name or '').strip().lower(),
            (b.last_name or '').strip().lower(),
        )
        for b in existing_sub.beneficiaries.all()
    }
    missing_bens = []
    for ben in base_bens:
        bkey = (
            _clean_id(ben.id_number),
            (ben.first_name or '').strip().lower(),
            (ben.last_name or '').strip().lower(),
        )
        if bkey not in existing_ben_keys:
            missing_bens.append(ben)
            existing_ben_keys.add(bkey)

    needs_link = (
        existing_sub.parent_policy_id != base_policy.id
        or (existing_sub.base_policy_number or '').strip() != base_pol_no
    )
    if not (not same_plan or needs_link or needs_spouse_sync or missing_deps or missing_bens):
        return 'UNCHANGED', f'{sub_pol_no}: already synced ({target_name})'

    desc = (
        f'{sub_pol_no} -> {target_name} ({target_code}) [{plan_status}, {scope}, '
        f'spouse_sync={needs_spouse_sync}, add_deps={len(missing_deps)}, add_bens={len(missing_bens)}]'
    )
    if not apply or target_plan is None:
        return 'UPDATED', desc

    existing_sub.plan = target_plan
    existing_sub.parent_policy = base_policy
    existing_sub.base_policy_number = base_pol_no
    existing_sub.cover_amount = target_plan.main_cover or Decimal(cover_int)
    existing_sub.premium_amount = (
        target_plan.effective_retail_rate or target_plan.premium or Decimal('0.00')
    )
    existing_sub.updated_at = now_ts
    existing_sub.save(
        update_fields=[
            'plan',
            'parent_policy',
            'base_policy_number',
            'cover_amount',
            'premium_amount',
            'updated_at',
        ]
    )

    if needs_spouse_sync:
        src_m = base_policy.member
        dst_m = existing_sub.member
        spouse_fields = [
            'spouse_first_name',
            'spouse_last_name',
            'spouse_id_number',
            'spouse_date_of_birth',
            'spouse_gender',
            'spouse_phone_number',
            'spouse_email',
            'spouse_passport_number',
            'spouse_nationality',
            'spouse_country_of_birth',
            'spouse_country_of_residence',
        ]
        for sf in spouse_fields:
            setattr(dst_m, sf, getattr(src_m, sf))
        dst_m.save(update_fields=spouse_fields)

    for dep in missing_deps:
        Dependent.objects.create(
            policy=existing_sub,
            relationship=dep.relationship,
            id_number=dep.id_number,
            first_name=dep.first_name,
            last_name=dep.last_name,
            gender=dep.gender,
            date_of_birth=dep.date_of_birth,
            cover_amount=Decimal('0.00'),
            premium_amount=Decimal('0.00'),
        )
    for ben in missing_bens:
        Beneficiary.objects.create(
            policy=existing_sub,
            relationship_to_main_member=ben.relationship_to_main_member,
            id_number=ben.id_number,
            first_name=ben.first_name,
            last_name=ben.last_name,
            date_of_birth=ben.date_of_birth,
            gender=ben.gender,
            share=ben.share,
        )
    _sync_dependent_pricing(existing_sub, target_plan)
    return 'UPDATED', desc


class Command(BaseCommand):
    help = 'Apply all approved CJ Funeral Undertakers audit fixes (dry-run by default).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            default='CJ Funeral Undertakers',
            help='Scheme name in LegacyCore (default: CJ Funeral Undertakers).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all updates to the database (default is dry-run with zero DB writes).',
        )

    def handle(self, *args, **options):
        scheme_query = (options['scheme'] or 'CJ Funeral Undertakers').strip()
        apply = bool(options['apply'])

        scheme = (
            Scheme.objects.select_related('branch').filter(name__iexact=scheme_query).first()
            or Scheme.objects.select_related('branch').filter(name__icontains=scheme_query).first()
        )
        if not scheme:
            raise CommandError(f'Scheme matching "{scheme_query}" not found.')

        master_by_code, master_by_name = _build_master_plan_index(scheme.branch)
        plan_cache: dict[tuple[int, str], Plan] = {}
        mode = 'APPLIED' if apply else 'DRY_RUN'
        now_ts = timezone.now()

        stats = {
            'phase1_cjfu129': 0,
            'phase2_downgraded': 0,
            'phase2_skipped_has_deps': 0,
            'phase3_deps_added': 0,
            'phase3_plan_updated': 0,
            'phase4_spouse_set': 0,
            'phase4_deps_added': 0,
            'phase4_plan_updated': 0,
            'phase4_clone': 'SKIPPED',
            'phase5_nero_updated': 0,
            'phase5_cjfu90_fixed': 0,
            'phase6_oversplit_fixed': 0,
            'phase7_base_updated': 0,
            'phase7_clones_created': 0,
            'phase7_clones_updated': 0,
            'phase8_mains_fixed': 0,
            'phase8_cancelled_deps_removed': 0,
            'phase8_plans_updated': 0,
            'missing_policies': 0,
        }

        self.stdout.write(f'Running fix_cj_funeral_audit ({mode}) on scheme "{scheme.name}" ...')

        def _execute():
            # Phase 1: Extended Lives on Single Plan (CJFU129)
            cjfu129 = _find_policy(scheme, 'CJFU129')
            if cjfu129 is None:
                stats['missing_policies'] += 1
                self.stdout.write(self.style.WARNING('  [Phase 1] CJFU129 not found -> skipped.'))
            else:
                changed, desc = _assign_plan(
                    cjfu129,
                    scheme,
                    'MEMBER + 6',
                    (18, 64),
                    15000,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if changed:
                    stats['phase1_cjfu129'] += 1
                self.stdout.write(f'  [Phase 1] {desc}')

            # Phase 2: Downgrade empty M+6 / M+CHILDREN plans to SINGLE MEMBER
            for pol_no, grp, band, cov in PHASE2_EMPTY_DOWNGRADES:
                pol = _find_policy(scheme, pol_no)
                if pol is None:
                    stats['missing_policies'] += 1
                    self.stdout.write(self.style.WARNING(f'  [Phase 2] {pol_no} not found -> skipped.'))
                    continue
                counts = _count_policy_dependents(pol)
                if counts != (0, 0, 0):
                    stats['phase2_skipped_has_deps'] += 1
                    self.stdout.write(
                        self.style.WARNING(
                            f'  [Phase 2] SKIP {pol_no}: has dependents (sp={counts[0]}, ch={counts[1]}, ex={counts[2]})'
                        )
                    )
                    continue
                changed, desc = _assign_plan(
                    pol,
                    scheme,
                    grp,
                    band,
                    cov,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if changed:
                    stats['phase2_downgraded'] += 1
                self.stdout.write(f'  [Phase 2] {desc}')

            # Phase 3: Backfill Active Classified Dependents on CFU000013
            cfu13 = _find_policy(scheme, 'CFU000013')
            if cfu13 is None:
                stats['missing_policies'] += 1
                self.stdout.write(self.style.WARNING('  [Phase 3] CFU000013 not found -> skipped.'))
            else:
                deps_added_13 = 0
                for spec in CFU000013_ACTIVE_DEPENDENTS:
                    added, d_desc = _ensure_dependent(cfu13, spec, apply=apply)
                    if added:
                        deps_added_13 += 1
                        stats['phase3_deps_added'] += 1
                    self.stdout.write(f'  [Phase 3] CFU000013 {d_desc}')

                if apply and deps_added_13:
                    cfu13 = _find_policy(scheme, 'CFU000013') or cfu13

                changed, p_desc = _assign_plan(
                    cfu13,
                    scheme,
                    'MEMBER + 6',
                    (75, 89),
                    30000,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if changed:
                    stats['phase3_plan_updated'] += 1
                elif apply and deps_added_13 and cfu13.plan_id:
                    _sync_dependent_pricing(cfu13, cfu13.plan)
                self.stdout.write(f'  [Phase 3] {p_desc}')

            # Phase 4: Fix CFU000036 Active Dependents & Clone CFU000036-1
            cfu36 = _find_policy(scheme, 'CFU000036')
            if cfu36 is None:
                stats['missing_policies'] += 1
                self.stdout.write(self.style.WARNING('  [Phase 4] CFU000036 not found -> skipped.'))
            else:
                m36 = cfu36.member
                spouse_id = _clean_id(CFU000036_SPOUSE['id_number'])
                has_spouse_on_member = bool(
                    (m36.spouse_first_name or '').strip() or (m36.spouse_last_name or '').strip()
                )
                has_spouse_dep = any(
                    (d.relationship or '').strip().lower() == 'spouse'
                    and _clean_id(d.id_number) == spouse_id
                    for d in cfu36.dependents.all()
                )
                if not has_spouse_on_member and not has_spouse_dep:
                    stats['phase4_spouse_set'] += 1
                    self.stdout.write(
                        f"  [Phase 4] CFU000036 SET SPOUSE: {CFU000036_SPOUSE['first_name']} "
                        f"{CFU000036_SPOUSE['last_name']} (ID {CFU000036_SPOUSE['id_number']})"
                    )
                    if apply:
                        m36.spouse_first_name = CFU000036_SPOUSE['first_name']
                        m36.spouse_last_name = CFU000036_SPOUSE['last_name']
                        m36.spouse_id_number = CFU000036_SPOUSE['id_number']
                        m36.spouse_date_of_birth = CFU000036_SPOUSE['date_of_birth']
                        m36.spouse_gender = CFU000036_SPOUSE['gender']
                        m36.save(
                            update_fields=[
                                'spouse_first_name',
                                'spouse_last_name',
                                'spouse_id_number',
                                'spouse_date_of_birth',
                                'spouse_gender',
                            ]
                        )
                else:
                    self.stdout.write('  [Phase 4] CFU000036 spouse already present.')

                deps_added_36 = 0
                for spec in CFU000036_ACTIVE_DEPENDENTS:
                    added, d_desc = _ensure_dependent(cfu36, spec, apply=apply)
                    if added:
                        deps_added_36 += 1
                        stats['phase4_deps_added'] += 1
                    self.stdout.write(f'  [Phase 4] CFU000036 {d_desc}')

                if apply and (deps_added_36 or stats['phase4_spouse_set']):
                    cfu36 = _find_policy(scheme, 'CFU000036') or cfu36

                changed, p_desc = _assign_plan(
                    cfu36,
                    scheme,
                    'MEMBER + 6',
                    (18, 64),
                    30000,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if changed:
                    stats['phase4_plan_updated'] += 1
                elif apply and (deps_added_36 or stats['phase4_spouse_set']) and cfu36.plan_id:
                    _sync_dependent_pricing(cfu36, cfu36.plan)
                self.stdout.write(f'  [Phase 4] {p_desc}')

                # Refresh queryset before cloning so newly added dependents/spouse are included
                if apply:
                    cfu36 = _find_policy(scheme, 'CFU000036') or cfu36
                clone_action, clone_desc = _ensure_sub_clone(
                    cfu36,
                    scheme,
                    'CFU000036-1',
                    'MEMBER + 6',
                    (18, 64),
                    30000,
                    True,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                stats['phase4_clone'] = clone_action
                self.stdout.write(f'  [Phase 4] CLONE ({clone_action}): {clone_desc}')

            # Phase 5: Age Band (18 - 64) -> (65 - 74) for Pieter Goodwill Nero & Fix CJFU90
            for pol_no, grp, band, cov in PHASE5_NERO_AGE_FIXES:
                pol = _find_policy(scheme, pol_no)
                if pol is None:
                    stats['missing_policies'] += 1
                    self.stdout.write(self.style.WARNING(f'  [Phase 5] {pol_no} not found -> skipped.'))
                    continue
                changed, desc = _assign_plan(
                    pol,
                    scheme,
                    grp,
                    band,
                    cov,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if changed:
                    stats['phase5_nero_updated'] += 1
                self.stdout.write(f'  [Phase 5] {desc}')

            cjfu90 = _find_policy(scheme, 'CJFU90')
            if cjfu90 is None:
                stats['missing_policies'] += 1
                self.stdout.write(self.style.WARNING('  [Phase 5] CJFU90 not found -> skipped.'))
            else:
                m90 = cjfu90.member
                target_90 = (
                    'Fransina',
                    'Phete',
                    '7207040259081',
                    date(1972, 7, 4),
                    'Female',
                )
                cur_90 = (
                    (m90.first_name or '').strip(),
                    (m90.last_name or '').strip(),
                    (m90.id_number or '').strip(),
                    m90.date_of_birth,
                    (m90.gender or '').strip(),
                )
                if cur_90 != target_90:
                    stats['phase5_cjfu90_fixed'] += 1
                    self.stdout.write(
                        f'  [Phase 5] CJFU90: {cur_90} -> {target_90}'
                    )
                    if apply:
                        m90.first_name = target_90[0]
                        m90.last_name = target_90[1]
                        m90.id_number = target_90[2]
                        m90.date_of_birth = target_90[3]
                        m90.gender = target_90[4]
                        m90.save(
                            update_fields=[
                                'first_name',
                                'last_name',
                                'id_number',
                                'date_of_birth',
                                'gender',
                            ]
                        )
                else:
                    self.stdout.write('  [Phase 5] CJFU90: already corrected.')

            # Phase 6: Remaining 4 R45 000 over-split -1 sub-policies (R20k -> R15k)
            for pol_no in PHASE6_OVERSPLIT_SUBS:
                pol = _find_policy(scheme, pol_no)
                if pol is None:
                    stats['missing_policies'] += 1
                    self.stdout.write(self.style.WARNING(f'  [Phase 6] {pol_no} not found -> skipped.'))
                    continue
                changed, desc = _assign_plan(
                    pol,
                    scheme,
                    'SINGLE MEMBER',
                    (18, 64),
                    15000,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if changed:
                    stats['phase6_oversplit_fixed'] += 1
                self.stdout.write(f'  [Phase 6] {desc}')

            # Phase 7: Missing -1 splits for under-covered Single Member policies
            for base_no, sub_no, base_cov, sub_cov in (
                ('CFU000020', 'CFU000020-1', 30000, 20000),
                ('CJFU106', 'CJFU106-1', 30000, 15000),
            ):
                base_pol = _find_policy(scheme, base_no)
                if base_pol is None:
                    stats['missing_policies'] += 1
                    self.stdout.write(self.style.WARNING(f'  [Phase 7] {base_no} not found -> skipped.'))
                    continue
                changed, p_desc = _assign_plan(
                    base_pol,
                    scheme,
                    'SINGLE MEMBER',
                    (18, 64),
                    base_cov,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if changed:
                    stats['phase7_base_updated'] += 1
                self.stdout.write(f'  [Phase 7] {p_desc}')

                if apply:
                    base_pol = _find_policy(scheme, base_no) or base_pol
                clone_action, clone_desc = _ensure_sub_clone(
                    base_pol,
                    scheme,
                    sub_no,
                    'SINGLE MEMBER',
                    (18, 64),
                    sub_cov,
                    False,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if clone_action == 'CREATED':
                    stats['phase7_clones_created'] += 1
                elif clone_action == 'UPDATED':
                    stats['phase7_clones_updated'] += 1
                self.stdout.write(f'  [Phase 7] CLONE ({clone_action}): {clone_desc}')

            # Phase 8A: Restore true Active Main Members & remove Cancelled Extendeds (CJFU 0000022/24/27)
            for spec in PHASE8_CANCELLED_EXT_MAIN_FIXES:
                pol_no = spec['policy_number']
                pol = _find_scheme_policy_flex(scheme, pol_no)
                if pol is None:
                    stats['missing_policies'] += 1
                    self.stdout.write(self.style.WARNING(f'  [Phase 8A] {pol_no} not found -> skipped.'))
                    continue
                main_spec = spec['main']
                main_id = _clean_id(main_spec['id_number'])
                remove_ids = {_clean_id(x) for x in spec['remove_dep_ids']}
                m = pol.member
                cur_phone = (m.phone_number or '').strip()
                target_phone = main_spec['phone_number'] if cur_phone in ('', '0000000000') else cur_phone
                main_changed = (
                    (m.first_name or '').strip() != main_spec['first_name']
                    or (m.last_name or '').strip() != main_spec['last_name']
                    or _clean_id(m.id_number) != main_id
                    or m.date_of_birth != main_spec['date_of_birth']
                    or (m.gender or '').strip() != main_spec['gender']
                    or cur_phone != target_phone
                )
                deps_to_remove = [d for d in pol.dependents.all() if _clean_id(d.id_number) in remove_ids]

                if main_changed:
                    stats['phase8_mains_fixed'] += 1
                    self.stdout.write(
                        f"  [Phase 8A] {pol.policy_number}: MAIN {m.first_name} {m.last_name} ({m.id_number}) "
                        f"-> {main_spec['first_name']} {main_spec['last_name']} ({main_spec['id_number']})"
                    )
                    if apply:
                        m.first_name = main_spec['first_name']
                        m.last_name = main_spec['last_name']
                        m.id_number = main_spec['id_number']
                        m.date_of_birth = main_spec['date_of_birth']
                        m.gender = main_spec['gender']
                        m.phone_number = target_phone
                        m.save(
                            update_fields=[
                                'first_name',
                                'last_name',
                                'id_number',
                                'date_of_birth',
                                'gender',
                                'phone_number',
                            ]
                        )

                if deps_to_remove:
                    stats['phase8_cancelled_deps_removed'] += len(deps_to_remove)
                    for d in deps_to_remove:
                        self.stdout.write(
                            f"  [Phase 8A] {pol.policy_number}: REMOVE dependent {d.first_name} {d.last_name} "
                            f"({d.relationship}, ID {d.id_number})"
                        )
                        if apply:
                            d.delete()

                if apply and (main_changed or deps_to_remove):
                    pol = _find_scheme_policy_flex(scheme, pol_no) or pol

                grp, band, cov = spec['target_plan']
                p_changed, p_desc = _assign_plan(
                    pol,
                    scheme,
                    grp,
                    band,
                    cov,
                    master_by_code,
                    master_by_name,
                    plan_cache,
                    apply=apply,
                    now_ts=now_ts,
                )
                if p_changed:
                    stats['phase8_plans_updated'] += 1
                elif apply and (main_changed or deps_to_remove) and pol.plan_id:
                    _sync_dependent_pricing(pol, pol.plan)
                self.stdout.write(f'  [Phase 8A] {p_desc}')

            # Phase 8B: Spouse-swapped Active policies (CFU000012, CJFU 0000016, CJOM0023)
            for spec in PHASE8_SPOUSE_SWAPS:
                pol_no = spec['policy_number']
                pol = _find_scheme_policy_flex(scheme, pol_no)
                if pol is None:
                    stats['missing_policies'] += 1
                    self.stdout.write(self.style.WARNING(f'  [Phase 8B] {pol_no} not found -> skipped.'))
                    continue
                main_spec = spec['main']
                spouse_spec = spec['spouse']
                main_id = _clean_id(main_spec['id_number'])
                spouse_id = _clean_id(spouse_spec['id_number'])
                m = pol.member
                cur_phone = (m.phone_number or '').strip()
                target_phone = main_spec['phone_number'] if cur_phone in ('', '0000000000') else cur_phone
                dup_spouse_deps = [
                    d
                    for d in pol.dependents.all()
                    if (d.relationship or '').strip().lower() == 'spouse'
                    and _clean_id(d.id_number) in (main_id, spouse_id)
                ]
                main_ok = (
                    (m.first_name or '').strip() == main_spec['first_name']
                    and (m.last_name or '').strip() == main_spec['last_name']
                    and _clean_id(m.id_number) == main_id
                    and m.date_of_birth == main_spec['date_of_birth']
                    and (m.gender or '').strip() == main_spec['gender']
                    and cur_phone == target_phone
                )
                spouse_ok = (
                    (m.spouse_first_name or '').strip() == spouse_spec['first_name']
                    and (m.spouse_last_name or '').strip() == spouse_spec['last_name']
                    and _clean_id(m.spouse_id_number) == spouse_id
                    and m.spouse_date_of_birth == spouse_spec['date_of_birth']
                    and (m.spouse_gender or '').strip() == spouse_spec['gender']
                )
                if main_ok and spouse_ok and not dup_spouse_deps:
                    self.stdout.write(f'  [Phase 8B] {pol.policy_number}: already corrected.')
                    continue

                stats['phase8_mains_fixed'] += 1
                self.stdout.write(
                    f"  [Phase 8B] {pol.policy_number}: SWAP MAIN {m.first_name} {m.last_name} -> "
                    f"{main_spec['first_name']} {main_spec['last_name']} | SPOUSE -> "
                    f"{spouse_spec['first_name']} {spouse_spec['last_name']}"
                )
                if apply:
                    m.first_name = main_spec['first_name']
                    m.last_name = main_spec['last_name']
                    m.id_number = main_spec['id_number']
                    m.date_of_birth = main_spec['date_of_birth']
                    m.gender = main_spec['gender']
                    m.phone_number = target_phone
                    m.spouse_first_name = spouse_spec['first_name']
                    m.spouse_last_name = spouse_spec['last_name']
                    m.spouse_id_number = spouse_spec['id_number']
                    m.spouse_date_of_birth = spouse_spec['date_of_birth']
                    m.spouse_gender = spouse_spec['gender']
                    m.save(
                        update_fields=[
                            'first_name',
                            'last_name',
                            'id_number',
                            'date_of_birth',
                            'gender',
                            'phone_number',
                            'spouse_first_name',
                            'spouse_last_name',
                            'spouse_id_number',
                            'spouse_date_of_birth',
                            'spouse_gender',
                        ]
                    )
                    for d in dup_spouse_deps:
                        d.delete()
                    pol = _find_scheme_policy_flex(scheme, pol_no) or pol
                    if pol.plan_id:
                        _sync_dependent_pricing(pol, pol.plan)

            # Phase 8C: CJFU91 Active Main <-> Extended swap (Toy Sandy <-> Ronel Sandy)
            cjfu91 = _find_scheme_policy_flex(scheme, PHASE8_CJFU91_SWAP['policy_number'])
            if cjfu91 is None:
                stats['missing_policies'] += 1
                self.stdout.write(self.style.WARNING('  [Phase 8C] CJFU91 not found -> skipped.'))
            else:
                main91 = PHASE8_CJFU91_SWAP['main']
                ext91 = PHASE8_CJFU91_SWAP['extended']
                main91_id = _clean_id(main91['id_number'])
                ext91_id = _clean_id(ext91['id_number'])
                m91 = cjfu91.member
                deps91 = list(cjfu91.dependents.all())
                toy_deps = [d for d in deps91 if _clean_id(d.id_number) == main91_id]
                ronel_deps = [d for d in deps91 if _clean_id(d.id_number) == ext91_id]
                main91_ok = (
                    (m91.first_name or '').strip() == main91['first_name']
                    and (m91.last_name or '').strip() == main91['last_name']
                    and _clean_id(m91.id_number) == main91_id
                    and m91.date_of_birth == main91['date_of_birth']
                    and (m91.gender or '').strip() == main91['gender']
                )
                if main91_ok and ronel_deps and not toy_deps:
                    self.stdout.write('  [Phase 8C] CJFU91: already corrected.')
                else:
                    stats['phase8_mains_fixed'] += 1
                    self.stdout.write(
                        f"  [Phase 8C] CJFU91: SWAP MAIN {m91.first_name} {m91.last_name} -> "
                        f"{main91['first_name']} {main91['last_name']} | EXTENDED -> "
                        f"{ext91['first_name']} {ext91['last_name']}"
                    )
                    if apply:
                        m91.first_name = main91['first_name']
                        m91.last_name = main91['last_name']
                        m91.id_number = main91['id_number']
                        m91.date_of_birth = main91['date_of_birth']
                        m91.gender = main91['gender']
                        m91.save(
                            update_fields=[
                                'first_name',
                                'last_name',
                                'id_number',
                                'date_of_birth',
                                'gender',
                            ]
                        )
                        if not ronel_deps and toy_deps:
                            d = toy_deps[0]
                            d.relationship = ext91['relationship']
                            d.first_name = ext91['first_name']
                            d.last_name = ext91['last_name']
                            d.id_number = ext91['id_number']
                            d.date_of_birth = ext91['date_of_birth']
                            d.gender = ext91['gender']
                            d.save(
                                update_fields=[
                                    'relationship',
                                    'first_name',
                                    'last_name',
                                    'id_number',
                                    'date_of_birth',
                                    'gender',
                                ]
                            )
                            for extra in toy_deps[1:]:
                                extra.delete()
                        else:
                            if not ronel_deps:
                                Dependent.objects.create(
                                    policy=cjfu91,
                                    relationship=ext91['relationship'],
                                    first_name=ext91['first_name'],
                                    last_name=ext91['last_name'],
                                    id_number=ext91['id_number'],
                                    date_of_birth=ext91['date_of_birth'],
                                    gender=ext91['gender'],
                                    cover_amount=Decimal('0.00'),
                                    premium_amount=Decimal('0.00'),
                                )
                            for extra in toy_deps:
                                extra.delete()
                        cjfu91 = _find_scheme_policy_flex(scheme, 'CJFU91') or cjfu91
                        if cjfu91.plan_id:
                            _sync_dependent_pricing(cjfu91, cjfu91.plan)

        if apply:
            with transaction.atomic():
                _execute()
        else:
            _execute()

        self.stdout.write(self.style.SUCCESS(f'fix_cj_funeral_audit finished ({mode})'))
        self.stdout.write(f"  Phase 1 CJFU129 upgraded    : {stats['phase1_cjfu129']}")
        self.stdout.write(
            f"  Phase 2 downgraded / skipped: {stats['phase2_downgraded']} / {stats['phase2_skipped_has_deps']}"
        )
        self.stdout.write(
            f"  Phase 3 CFU000013 deps/plan : +{stats['phase3_deps_added']} / {stats['phase3_plan_updated']}"
        )
        self.stdout.write(
            f"  Phase 4 CFU000036 sp/dp/pl  : +{stats['phase4_spouse_set']} / +{stats['phase4_deps_added']} "
            f"/ {stats['phase4_plan_updated']} | clone={stats['phase4_clone']}"
        )
        self.stdout.write(
            f"  Phase 5 Nero plans / CJFU90 : {stats['phase5_nero_updated']} / {stats['phase5_cjfu90_fixed']}"
        )
        self.stdout.write(f"  Phase 6 R45k splits fixed   : {stats['phase6_oversplit_fixed']}")
        self.stdout.write(
            f"  Phase 7 base / +sub / ~sub  : {stats['phase7_base_updated']} / "
            f"{stats['phase7_clones_created']} / {stats['phase7_clones_updated']}"
        )
        self.stdout.write(
            f"  Phase 8 mains/-deps/plans   : {stats['phase8_mains_fixed']} / "
            f"-{stats['phase8_cancelled_deps_removed']} / {stats['phase8_plans_updated']}"
        )
        if stats['missing_policies']:
            self.stdout.write(
                self.style.WARNING(f"  Missing policies skipped    : {stats['missing_policies']}")
            )
