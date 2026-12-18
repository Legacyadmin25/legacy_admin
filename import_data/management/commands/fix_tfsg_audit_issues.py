"""
Django management command to apply all approved TFSG full-audit cleanup fixes:

  1. Add missing Lesiding Granite & tombstone policy LGS002 (Mano Leboo + 6 named dependents).
  2. Re-add dropped Male twin child (M Mokgatla, DOB 2016-04-08) on Buhlebenkosi policy F023.
  3. Delete confirmed duplicate u* policies in Songiwe Group that have a matching SG* policy
     with the same Main Member SA ID (preserving SG* policies and unique u000022 & u000032).
  4. Apply 9 valid 13-digit SA IDs recovered from raw Drive files (1 Main Member + 8 Dependents)
     and sync their date_of_birth and gender.
  5. Clear fake placeholder ...0000000 SA IDs (preserving/backfilling DOB) and corrupt
     Excel-truncated Passport No values (Dandelion E+(Truncate/CheckID)).
  6. Rename 9 auto-generated POL-* policy numbers (8 Dignify Funeral Solutions, 1 Manase)
     to clean scheme-prefixed policy numbers.
  7. Auto-fix TFSG Clientele plans to match covered member relationships/counts and Main Member
     age bands (routing age >= 75, including > 89, into 75 - 89; preserving underage/corrupt DOBs
     and 1980-01-01 placeholder DOBs with a warning).

Usage (dry-run by default):
  python manage.py fix_tfsg_audit_issues
  python manage.py fix_tfsg_audit_issues --apply
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from branches.models import Branch
from import_data.management.commands.fix_tfsg_maake_and_raise import (
    _find_scheme_policy,
    _resolve_scheme_plan,
)
from import_data.services_tfsg_import import _build_master_plan_index, _parse_6digit_yymmdd
from import_data.views.ai_branch_import import _clean_sa_id
from members.models import Dependent, Member, Policy
from members.services_policy_pricing import (
    attach_prefetched_plan_tiers,
    calculate_age,
    plan_includes_extended_members,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from members.utils import luhn_check
from members.utils_public_enrollment import extract_dob_from_id, extract_gender_from_id
from schemes.models import Plan, Scheme
from utils.easypay import generate_easypay_number_for_policy

LESIDING_SCHEME_NAME = 'Lesiding Granite & tombstone'
LESIDING_PLAN_NAME = 'CNT MEMBER + 6 PLAN - (18 - 64) - R10 000'
LESIDING_PLAN_CODE = 'CNTM61864R10K'
LESIDING_MAIN_ID = '8104120542084'

LESIDING_LGS002_DEPENDENTS: tuple[dict, ...] = (
    {
        'relationship': 'Extended Family',
        'first_name': 'Shimi',
        'last_name': 'Leboo',
        'id_number': '7801106197084',
        'date_of_birth': date(1978, 1, 10),
        'gender': 'Male',
    },
    {
        'relationship': 'Child',
        'first_name': 'Kamohelo',
        'last_name': 'Leboo',
        'id_number': '0909171495080',
        'date_of_birth': date(2009, 9, 17),
        'gender': 'Female',
    },
    {
        'relationship': 'Child',
        'first_name': 'Lebogang',
        'last_name': 'Leboo',
        'id_number': '1009155453087',
        'date_of_birth': date(2010, 9, 15),
        'gender': 'Male',
    },
    {
        'relationship': 'Child',
        'first_name': 'Koketso',
        'last_name': 'Leboo',
        'id_number': '',
        'date_of_birth': date(2008, 1, 5),
        'gender': 'Other',
    },
    {
        'relationship': 'Extended Family',
        'first_name': 'Dudu',
        'last_name': 'Baitsomedi',
        'id_number': '6308025339087',
        'date_of_birth': date(1963, 8, 2),
        'gender': 'Male',
    },
    {
        'relationship': 'Extended Family',
        'first_name': 'Boteboe',
        'last_name': 'Baitsomedi',
        'id_number': '5808205976088',
        'date_of_birth': date(1958, 8, 20),
        'gender': 'Male',
    },
)

RECOVERED_MAIN_IDS: tuple[tuple[str, str, str, str, str], ...] = (
    ('Marwane', 'MAR00043', 'Motlagomang', 'Mothobi', '4810040578088'),
)

RECOVERED_DEPENDENT_IDS: tuple[tuple[str, str, str, str, str], ...] = (
    ('Rabboni Funeral Services', 'RFS0000042', 'Monki', 'Mohlakoana', '0512051176083'),
    ('Rabboni Funeral Services', 'RFS0000046', 'Mafusi Patricia', 'Mpele', '1112090151087'),
    ('Rabboni Funeral Services', 'RFS0000046', 'Mothibedi Patrick', 'Radebe', '0806105700082'),
    ('Kobo ya Makoti Burial Society', 'TFIB50000555', 'Goitseona', 'Tsele', '2401186350086'),
    ('Sodinga Funeral', 'SFS12', 'Ndomelela', 'Mejana', '9810245972081'),
    ('Sodinga Funeral', 'SFS12', 'Ayandisa', 'Mejana', '0001255375089'),
    ('Songiwe Group', 'SG000024', 'Cebo', 'Tom', '7712225715088'),
    ('Songiwe Group', 'SG000097', 'Tulani', 'Mehlomakhulu', '6006206110083'),
)

POL_RENAME_MAP: dict[tuple[str, str], str] = {
    ('Dignify Funeral Solutions', '7510110537082'): 'DFS-TFSG-000014',
    ('Dignify Funeral Solutions', '5410100376082'): 'DFS-TFSG-000018',
    ('Dignify Funeral Solutions', '9211175999089'): 'DFS-TFSG-000019',
    ('Dignify Funeral Solutions', '4712280655081'): 'DFS-TFSG-000021',
    ('Dignify Funeral Solutions', '4302080465087'): 'DFS-TFSG-000022',
    ('Dignify Funeral Solutions', '9504110933084'): 'DFS-TFSG-000023',
    ('Dignify Funeral Solutions', '0002095641086'): 'DFS-TFSG-000024',
    ('Dignify Funeral Solutions', '9203166335084'): 'DFS-TFSG-000025',
    ('Manase', '8207125758089'): 'MAN-ABC2',
}

_PLACEHOLDER_ZERO_RE = re.compile(r'^\d{6}0000000$')
_CORRUPT_PASSPORT_RE = re.compile(r'E\+|Truncate|Check\s*ID', re.IGNORECASE)
_SONGIWE_U_RE = re.compile(r'^[uU]\d+(-\d+)?$')

CLIENTELE_GROUP_SPECS: dict[str, tuple[str, str]] = {
    'SINGLE MEMBER': ('SINGLE MEMBER', 'CNTSM'),
    'MEMBER + SPOUSE': ('MEMBER + SPOUSE PLAN', 'CNTMS'),
    'MEMBER + CHILDREN': ('MEMBER + CHILDREN PLAN', 'CNTMC'),
    'FAMILY': ('FAMILY PLAN', 'CNTFAM'),
    'MEMBER + 6': ('MEMBER + 6 PLAN', 'CNTM6'),
    'MEMBER + 9': ('MEMBER + 9 PLAN', 'CNTM9'),
    'MEMBER + 13': ('MEMBER + 13 PLAN', 'CNTM13'),
    'MEMBER + 15': ('MEMBER + 15 PLAN', 'CNTM15'),
}
_GROUP_PARSE_ORDER = (
    'MEMBER + 15',
    'MEMBER + 13',
    'MEMBER + 9',
    'MEMBER + 6',
    'MEMBER + SPOUSE',
    'MEMBER + CHILDREN',
    'FAMILY',
    'SINGLE MEMBER',
)
_EXTENDED_CAPS = {
    'MEMBER + 6': 6,
    'MEMBER + 9': 9,
    'MEMBER + 13': 13,
    'MEMBER + 15': 15,
}


def _sync_dependent_pricing(policy: Policy, plan: Plan) -> None:
    """Recompute dependent cover/premium tiers and overall policy pricing."""
    attach_prefetched_plan_tiers([plan])
    for dep in policy.dependents.all():
        rel_low = (dep.relationship or '').strip().lower()
        if rel_low == 'spouse':
            dep_rel = 'Spouse'
        elif rel_low == 'child':
            dep_rel = 'Child'
        else:
            dep_rel = 'Extended Family'
        dep_cover = Decimal('0.00')
        dep_prem = Decimal('0.00')
        tier_info = resolve_dependent_tier(plan, dep_rel, calculate_age(dep.date_of_birth))
        if (
            tier_info.get('matched_tier')
            or (dep_rel in ('Child', 'Spouse') and not tier_info.get('out_of_age_range'))
            or (
                dep_rel == 'Extended Family'
                and plan_includes_extended_members(plan)
                and not tier_info.get('out_of_age_range')
            )
        ):
            dep_cover = tier_info['cover_amount']
            dep_prem = tier_info['premium_amount']
        if dep.cover_amount != dep_cover or dep.premium_amount != dep_prem:
            dep.cover_amount = dep_cover
            dep.premium_amount = dep_prem
            dep.save(update_fields=['cover_amount', 'premium_amount'])
    recalculate_policy_pricing(policy, save=True)


def _parse_clientele_plan(plan_name: str) -> tuple[str, tuple[int, int], int] | None:
    """Extract (group_key, (age_lo, age_hi), cover_int) from a CNT plan name."""
    pu = (plan_name or '').strip().upper()
    if not pu.startswith('CNT '):
        return None
    age_match = re.search(r'\((\d+)\s*-\s*(\d+)\)', pu)
    cov_match = re.search(r'R\s*([\d\s]+)$', pu)
    if not age_match or not cov_match:
        return None
    cov_digits = re.sub(r'\s+', '', cov_match.group(1))
    if not cov_digits.isdigit():
        return None
    group_key = next((k for k in _GROUP_PARSE_ORDER if k in pu), None)
    if not group_key:
        return None
    return group_key, (int(age_match.group(1)), int(age_match.group(2))), int(cov_digits)


def _build_clientele_plan_spec(group_key: str, band: tuple[int, int], cover_int: int) -> tuple[str, str]:
    """Return canonical (plan_name, template_code) for a Clientele group, age band, and cover."""
    label, code_prefix = CLIENTELE_GROUP_SPECS[group_key]
    band_code = '7584' if band == (75, 89) else f'{band[0]}{band[1]}'
    cov_k = f'R{cover_int // 1000}K' if cover_int % 1000 == 0 else f'R{cover_int}'
    cov_formatted = f'R{cover_int:,}'.replace(',', ' ')
    plan_name = f'CNT {label} - ({band[0]} - {band[1]}) - {cov_formatted}'
    plan_code = f'{code_prefix}{band_code}{cov_k}'
    return plan_name, plan_code


def _extract_valid_13_digits(value: str | None) -> str:
    digits = _clean_sa_id(value or '')
    return digits if (len(digits) == 13 and digits.isdigit() and luhn_check(digits)) else ''


def _count_policy_dependents(policy: Policy) -> tuple[int, int, int]:
    """Return (spouses, children, extended) counting both Member.spouse_* and Dependent rows without double-counting."""
    spouses = 0
    children = 0
    extended = 0
    spouse_keys: set[tuple[str, str]] = set()
    member = policy.member
    if (member.spouse_first_name or '').strip() or (member.spouse_last_name or '').strip():
        spouses = 1
        spouse_keys.add((
            (member.spouse_first_name or '').strip().lower(),
            (member.spouse_last_name or '').strip().lower(),
        ))

    for dep in policy.dependents.all():
        rel = (dep.relationship or '').strip().lower()
        if rel == 'spouse':
            dk = ((dep.first_name or '').strip().lower(), (dep.last_name or '').strip().lower())
            if dk not in spouse_keys:
                spouses += 1
                spouse_keys.add(dk)
        elif rel == 'child':
            children += 1
        else:
            extended += 1
    return spouses, children, extended


class Command(BaseCommand):
    help = 'Apply all approved TFSG full-audit cleanup fixes across policies, members, IDs, and Clientele plans.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--branch',
            default='TFSG',
            help='Target branch name in LegacyCore (default: TFSG)',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all updates to the database (default is dry-run with zero DB writes).',
        )

    def handle(self, *args, **options):
        branch_name = (options['branch'] or 'TFSG').strip()
        apply = bool(options['apply'])

        branch = Branch.objects.filter(name__iexact=branch_name).first()
        if not branch:
            raise CommandError(f'Branch "{branch_name}" not found.')

        schemes_by_lower = {
            s.name.strip().lower(): s
            for s in Scheme.objects.filter(branch=branch).select_related('branch')
        }
        master_by_code, master_by_name = _build_master_plan_index(branch)
        mode = 'APPLIED' if apply else 'DRY_RUN'
        now_ts = timezone.now()

        stats = {
            'lgs002_added': 0,
            'f023_twin_added': 0,
            'songiwe_u_deleted': 0,
            'songiwe_u_kept': 0,
            'ids_recovered': 0,
            'placeholders_cleared': 0,
            'passports_cleaned': 0,
            'pol_renamed': 0,
            'plans_fixed': 0,
            'age_warnings': 0,
        }

        self.stdout.write(f'Running fix_tfsg_audit_issues ({mode}) on branch "{branch.name}" ...')

        def _execute():
            # Phase 1: Add missing Lesiding Granite & tombstone LGS002 (Mano Leboo + 6 named dependents)
            lesiding = schemes_by_lower.get(LESIDING_SCHEME_NAME.lower())
            if lesiding is not None:
                existing_lgs2 = _find_scheme_policy(lesiding, 'LGS002')
                if existing_lgs2 is None:
                    for pol in Policy.objects.select_related('member').filter(scheme=lesiding):
                        if _clean_sa_id(pol.member.id_number or '') == LESIDING_MAIN_ID:
                            existing_lgs2 = pol
                            break

                if existing_lgs2 is None:
                    lgs_plan, plan_status = _resolve_scheme_plan(
                        lesiding,
                        LESIDING_PLAN_NAME,
                        LESIDING_PLAN_CODE,
                        master_by_code,
                        master_by_name,
                        apply=apply,
                    )
                    self.stdout.write(
                        f'  [Phase 1: LGS002] ADD Lesiding LGS002 Mano Leboo (ID {LESIDING_MAIN_ID}) '
                        f'+ {len(LESIDING_LGS002_DEPENDENTS)} dependents -> {LESIDING_PLAN_NAME} [{plan_status}]'
                    )
                    stats['lgs002_added'] += 1
                    if apply and lgs_plan is not None:
                        member = Member.objects.create(
                            first_name='Mano',
                            last_name='Leboo',
                            id_number=LESIDING_MAIN_ID,
                            date_of_birth=date(1981, 4, 12),
                            gender='Female',
                            phone_number='0000000000',
                        )
                        policy = Policy.objects.create(
                            member=member,
                            scheme=lesiding,
                            plan=lgs_plan,
                            policy_number='LGS002',
                            membership_number='LGS002',
                            unique_policy_number='LGS002',
                            base_policy_number='LGS002',
                            status='Active',
                            payment_method='EFT',
                            eft_agreed=True,
                            inception_date=date(2026, 6, 1),
                            start_date=date(2026, 6, 1),
                            cover_date=date(2026, 6, 1),
                            cover_amount=lgs_plan.main_cover or Decimal('10000.00'),
                            premium_amount=lgs_plan.premium or Decimal('0.00'),
                            is_complete=True,
                            created_at=now_ts,
                            updated_at=now_ts,
                        )
                        policy.uw_membership_number = f'LES-{policy.pk:06d}'
                        ep_num = generate_easypay_number_for_policy(policy)
                        upd = ['uw_membership_number']
                        if ep_num:
                            policy.easypay_number = ep_num
                            upd.append('easypay_number')
                        policy.save(update_fields=upd)

                        for dep_spec in LESIDING_LGS002_DEPENDENTS:
                            Dependent.objects.create(policy=policy, **dep_spec)
                        _sync_dependent_pricing(policy, lgs_plan)
                else:
                    self.stdout.write('  [Phase 1: LGS002] Already present -> skipped.')

            # Phase 2: Re-add dropped Male twin child on Buhlebenkosi F023
            buh = schemes_by_lower.get('buhlebenkosi')
            if buh is not None:
                f023 = _find_scheme_policy(buh, 'F023')
                if f023 is not None:
                    has_male_twin = f023.dependents.filter(
                        first_name__iexact='M',
                        last_name__iexact='Mokgatla',
                        relationship='Child',
                        gender='Male',
                        date_of_birth=date(2016, 4, 8),
                    ).exists()
                    if not has_male_twin:
                        self.stdout.write(
                            '  [Phase 2: F023 Twin] ADD Child M Mokgatla (Male, DOB 2016-04-08) on Buhlebenkosi F023'
                        )
                        stats['f023_twin_added'] += 1
                        if apply:
                            Dependent.objects.create(
                                policy=f023,
                                relationship='Child',
                                first_name='M',
                                last_name='Mokgatla',
                                id_number='',
                                date_of_birth=date(2016, 4, 8),
                                gender='Male',
                            )
                            if f023.plan_id:
                                _sync_dependent_pricing(f023, f023.plan)
                    else:
                        self.stdout.write('  [Phase 2: F023 Twin] Male twin already present -> skipped.')

            # Phase 3: Delete Songiwe Group duplicate u* policies that match an SG* policy by Main Member SA ID
            songiwe = schemes_by_lower.get('songiwe group')
            if songiwe is not None:
                song_policies = list(
                    Policy.objects.select_related('member')
                    .filter(scheme=songiwe)
                    .order_by('id')
                )
                sg_by_id: dict[str, list[Policy]] = {}
                for pol in song_policies:
                    pno = (pol.policy_number or pol.membership_number or '').strip()
                    if pno.upper().startswith('SG'):
                        idn = _extract_valid_13_digits(pol.member.id_number)
                        if idn:
                            sg_by_id.setdefault(idn, []).append(pol)

                for pol in song_policies:
                    pno = (pol.policy_number or pol.membership_number or '').strip()
                    if not _SONGIWE_U_RE.match(pno):
                        continue
                    idn = _extract_valid_13_digits(pol.member.id_number)
                    if idn and idn in sg_by_id:
                        matched_sg = sg_by_id[idn][0].policy_number or sg_by_id[idn][0].membership_number
                        self.stdout.write(
                            f'  [Phase 3: Songiwe u*] DELETE {pno} ({pol.member.full_name}, ID {idn}) '
                            f'-> duplicate of {matched_sg}'
                        )
                        stats['songiwe_u_deleted'] += 1
                        if apply:
                            member = pol.member
                            pol_pk = pol.pk
                            pol.delete()
                            if not member.policies.exclude(pk=pol_pk).exists():
                                member.delete()
                    else:
                        stats['songiwe_u_kept'] += 1
                        self.stdout.write(
                            f'  [Phase 3: Songiwe u*] KEEP unique {pno} ({pol.member.full_name})'
                        )

            # Phase 4: Apply recovered valid SA IDs from raw Drive files
            for sch_name, pol_no, first_name, last_name, valid_id in RECOVERED_MAIN_IDS:
                sch = schemes_by_lower.get(sch_name.lower())
                if sch is None:
                    continue
                pol = _find_scheme_policy(sch, pol_no)
                if pol is None:
                    continue
                cur_id = _clean_sa_id(pol.member.id_number or '')
                if cur_id != valid_id:
                    self.stdout.write(
                        f'  [Phase 4: Recover Main ID] {sch.name} {pol_no} ({first_name} {last_name}): '
                        f'{cur_id or "(blank)"} -> {valid_id}'
                    )
                    stats['ids_recovered'] += 1
                    if apply:
                        member = pol.member
                        member.id_number = valid_id
                        dob = extract_dob_from_id(valid_id)
                        if dob:
                            member.date_of_birth = dob
                        gender = extract_gender_from_id(valid_id)
                        if gender in ('Male', 'Female'):
                            member.gender = gender
                        member.save(update_fields=['id_number', 'date_of_birth', 'gender'])

            for sch_name, pol_no, first_name, last_name, valid_id in RECOVERED_DEPENDENT_IDS:
                sch = schemes_by_lower.get(sch_name.lower())
                if sch is None:
                    continue
                pol = _find_scheme_policy(sch, pol_no)
                if pol is None:
                    continue
                target_dep = None
                for dep in pol.dependents.all():
                    if (
                        (dep.first_name or '').strip().lower() == first_name.lower()
                        and (dep.last_name or '').strip().lower() == last_name.lower()
                    ):
                        target_dep = dep
                        break
                if target_dep is None:
                    continue
                cur_id = _clean_sa_id(target_dep.id_number or '')
                if not (len(cur_id) == 13 and luhn_check(cur_id)):
                    self.stdout.write(
                        f'  [Phase 4: Recover Dep ID] {sch.name} {pol_no} ({first_name} {last_name}): '
                        f'{cur_id or "(blank)"} -> {valid_id}'
                    )
                    stats['ids_recovered'] += 1
                    if apply:
                        target_dep.id_number = valid_id
                        dob = extract_dob_from_id(valid_id)
                        if dob:
                            target_dep.date_of_birth = dob
                        gender = extract_gender_from_id(valid_id)
                        if gender in ('Male', 'Female'):
                            target_dep.gender = gender
                        target_dep.save(update_fields=['id_number', 'date_of_birth', 'gender'])

            # Phase 5: Clear fake ...0000000 placeholder IDs and corrupt Dandelion passport values
            branch_policies = list(
                Policy.objects.select_related('scheme', 'member', 'plan')
                .prefetch_related('dependents')
                .filter(scheme__branch=branch)
                .order_by('scheme__name', 'id')
            )
            seen_member_ids: set[int] = set()
            for pol in branch_policies:
                member = pol.member
                if member.pk not in seen_member_ids:
                    seen_member_ids.add(member.pk)
                    m_upd: list[str] = []
                    m_id = _clean_sa_id(member.id_number or '')
                    if _PLACEHOLDER_ZERO_RE.match(m_id):
                        if not member.date_of_birth:
                            parsed_dob = _parse_6digit_yymmdd(m_id[:6])
                            if parsed_dob:
                                member.date_of_birth = parsed_dob
                                m_upd.append('date_of_birth')
                        self.stdout.write(
                            f'  [Phase 5: Clear Placeholder] {pol.scheme.name} {pol.policy_number} '
                            f'Main {member.full_name}: {m_id} -> (blank)'
                        )
                        member.id_number = ''
                        m_upd.append('id_number')
                        stats['placeholders_cleared'] += 1

                    sp_id = _clean_sa_id(member.spouse_id_number or '')
                    if _PLACEHOLDER_ZERO_RE.match(sp_id):
                        if not member.spouse_date_of_birth:
                            parsed_dob = _parse_6digit_yymmdd(sp_id[:6])
                            if parsed_dob:
                                member.spouse_date_of_birth = parsed_dob
                                m_upd.append('spouse_date_of_birth')
                        self.stdout.write(
                            f'  [Phase 5: Clear Placeholder] {pol.scheme.name} {pol.policy_number} '
                            f'Spouse {member.spouse_first_name} {member.spouse_last_name}: {sp_id} -> (blank)'
                        )
                        member.spouse_id_number = ''
                        m_upd.append('spouse_id_number')
                        stats['placeholders_cleared'] += 1

                    m_pass = (member.passport_number or '').strip()
                    if m_pass and _CORRUPT_PASSPORT_RE.search(m_pass):
                        self.stdout.write(
                            f'  [Phase 5: Clean Passport] {pol.scheme.name} {pol.policy_number} '
                            f'Main {member.full_name}: "{m_pass}" -> (blank)'
                        )
                        member.passport_number = ''
                        m_upd.append('passport_number')
                        stats['passports_cleaned'] += 1

                    sp_pass = (member.spouse_passport_number or '').strip()
                    if sp_pass and _CORRUPT_PASSPORT_RE.search(sp_pass):
                        self.stdout.write(
                            f'  [Phase 5: Clean Passport] {pol.scheme.name} {pol.policy_number} '
                            f'Spouse {member.spouse_first_name}: "{sp_pass}" -> (blank)'
                        )
                        member.spouse_passport_number = ''
                        m_upd.append('spouse_passport_number')
                        stats['passports_cleaned'] += 1

                    if apply and m_upd:
                        member.save(update_fields=m_upd)

                for dep in pol.dependents.all():
                    d_id = _clean_sa_id(dep.id_number or '')
                    if _PLACEHOLDER_ZERO_RE.match(d_id):
                        d_upd = ['id_number']
                        if not dep.date_of_birth:
                            parsed_dob = _parse_6digit_yymmdd(d_id[:6])
                            if parsed_dob:
                                dep.date_of_birth = parsed_dob
                                d_upd.append('date_of_birth')
                        self.stdout.write(
                            f'  [Phase 5: Clear Placeholder] {pol.scheme.name} {pol.policy_number} '
                            f'{dep.relationship} {dep.full_name}: {d_id} -> (blank)'
                        )
                        dep.id_number = ''
                        stats['placeholders_cleared'] += 1
                        if apply:
                            dep.save(update_fields=d_upd)

            # Phase 6: Rename 9 auto-generated POL-* policy numbers to clean scheme-prefixed numbers
            used_policy_numbers = {
                pn.strip().upper()
                for pn in Policy.objects.exclude(policy_number__isnull=True).values_list('policy_number', flat=True)
                if pn and pn.strip()
            }
            for pol in branch_policies:
                cur_pno = (pol.policy_number or '').strip()
                if not cur_pno.startswith('POL-'):
                    continue
                idn = _clean_sa_id(pol.member.id_number or '')
                target_pno = POL_RENAME_MAP.get((pol.scheme.name.strip(), idn))
                if not target_pno:
                    continue
                if target_pno.upper() in used_policy_numbers:
                    raise CommandError(
                        f'Cannot rename {cur_pno} to {target_pno}: target policy_number already exists.'
                    )
                used_policy_numbers.discard(cur_pno.upper())
                used_policy_numbers.add(target_pno.upper())
                self.stdout.write(
                    f'  [Phase 6: Rename POL-*] {pol.scheme.name}: {cur_pno} -> {target_pno} '
                    f'({pol.member.full_name})'
                )
                stats['pol_renamed'] += 1
                if apply:
                    pol.policy_number = target_pno
                    pol.unique_policy_number = target_pno
                    pol.updated_at = now_ts
                    pol.save(update_fields=['policy_number', 'unique_policy_number', 'updated_at'])

            # Phase 7: Auto-fix ALL TFSG Clientele plans to match covered members & Main Member age band
            plan_cache: dict[tuple[int, str], Plan] = {}
            for pol in branch_policies:
                if not pol.plan_id:
                    continue
                parsed_plan = _parse_clientele_plan(pol.plan.name)
                if parsed_plan is None:
                    continue
                cur_grp, cur_band, cov_int = parsed_plan
                member = pol.member
                age = calculate_age(member.date_of_birth)
                is_default_dob = (not (member.id_number or '').strip()) and member.date_of_birth == date(1980, 1, 1)

                target_band = cur_band
                if age is None or age < 18 or is_default_dob:
                    if age is not None and not (cur_band[0] <= age <= cur_band[1]):
                        stats['age_warnings'] += 1
                        self.stdout.write(
                            self.style.WARNING(
                                f'  [Phase 7: Skip Age Warning] {pol.scheme.name} {pol.policy_number} '
                                f'({member.full_name}): age={age}, dob={member.date_of_birth}, plan={pol.plan.name}'
                            )
                        )
                else:
                    if 18 <= age <= 64:
                        target_band = (18, 64)
                    elif 65 <= age <= 74:
                        target_band = (65, 74)
                    else:
                        # Clientele uses 75 - 89 rates for age >= 75 (including > 89)
                        target_band = (75, 89)

                spouses, children, extended = _count_policy_dependents(pol)
                target_grp = cur_grp
                if extended > 0:
                    if extended <= 6:
                        req_grp = 'MEMBER + 6'
                    elif extended <= 9:
                        req_grp = 'MEMBER + 9'
                    elif extended <= 13:
                        req_grp = 'MEMBER + 13'
                    else:
                        req_grp = 'MEMBER + 15'
                    if _EXTENDED_CAPS.get(cur_grp, 0) < extended:
                        target_grp = req_grp
                else:
                    if cur_grp == 'SINGLE MEMBER' and (spouses > 0 or children > 0):
                        if spouses > 0 and children > 0:
                            target_grp = 'FAMILY'
                        elif spouses > 0:
                            target_grp = 'MEMBER + SPOUSE'
                        else:
                            target_grp = 'MEMBER + CHILDREN'
                    elif cur_grp == 'MEMBER + SPOUSE' and children > 0:
                        target_grp = 'FAMILY'
                    elif cur_grp == 'MEMBER + CHILDREN' and spouses > 0:
                        target_grp = 'FAMILY'

                if (target_grp, target_band) == (cur_grp, cur_band):
                    continue

                target_name, target_code = _build_clientele_plan_spec(target_grp, target_band, cov_int)
                cache_key = (pol.scheme_id, target_code)
                if cache_key in plan_cache:
                    target_plan, plan_status = plan_cache[cache_key], 'CACHED'
                else:
                    target_plan, plan_status = _resolve_scheme_plan(
                        pol.scheme,
                        target_name,
                        target_code,
                        master_by_code,
                        master_by_name,
                        apply=apply,
                    )
                    if target_plan is not None:
                        attach_prefetched_plan_tiers([target_plan])
                        plan_cache[cache_key] = target_plan

                self.stdout.write(
                    f'  [Phase 7: Plan Fix] {pol.scheme.name} {pol.policy_number} '
                    f'(age={age}, {spouses}Sp/{children}Ch/{extended}Ex): '
                    f'{pol.plan.name} -> {target_name} ({target_code}) [{plan_status}]'
                )
                stats['plans_fixed'] += 1

                if apply and target_plan is not None:
                    pol.plan = target_plan
                    if target_plan.main_cover and target_plan.main_cover > 0:
                        pol.cover_amount = target_plan.main_cover
                    pol.premium_amount = target_plan.premium
                    pol.updated_at = now_ts
                    pol.save(update_fields=['plan', 'cover_amount', 'premium_amount', 'updated_at'])
                    _sync_dependent_pricing(pol, target_plan)

        if apply:
            with transaction.atomic():
                _execute()
        else:
            _execute()

        self.stdout.write(self.style.SUCCESS(f'fix_tfsg_audit_issues finished ({mode})'))
        for label, key in (
            ('Lesiding LGS002 added       ', 'lgs002_added'),
            ('Buhlebenkosi F023 twin added', 'f023_twin_added'),
            ('Songiwe u* dups deleted     ', 'songiwe_u_deleted'),
            ('Songiwe u* unique kept      ', 'songiwe_u_kept'),
            ('Valid SA IDs recovered      ', 'ids_recovered'),
            ('Placeholder 0000000 cleared ', 'placeholders_cleared'),
            ('Corrupt passports cleaned   ', 'passports_cleaned'),
            ('POL-* collisions renamed    ', 'pol_renamed'),
            ('Clientele plans fixed       ', 'plans_fixed'),
            ('Age-warning policies skipped', 'age_warnings'),
        ):
            self.stdout.write(f'  {label}: {stats[key]}')
