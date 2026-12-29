"""
Idempotent Django management command to process the Maake (TFSG) deceased
and lapsed schedule:
  1. Remove deceased members from their plans:
     - If found as a Dependent: delete the dependent, log PolicyNote, recalculate pricing.
     - If found as Member.spouse_*: clear spouse fields, log PolicyNote, recalculate pricing.
     - If found as Main Member: promote a living adult (age >= 18) spouse/dependent/extended
       to Main Member (preferring spouse, then adults 18-64, then 65+), remove them from
       spouse/dependent rows, log PolicyNote, and recalculate pricing. If no living adult
       exists on the policy, mark the policy as 'claimed'.
  2. Mark the 36 listed Main Member policies (and linked sub-policies via base_policy_number)
     as status='lapsed' and lapse_warning='lapsed', logging a PolicyNote.

Usage (dry-run by default):
  python manage.py update_maake_deceased_and_lapsed
  python manage.py update_maake_deceased_and_lapsed --apply
  python manage.py update_maake_deceased_and_lapsed --scheme Maake --branch TFSG --apply
"""

from __future__ import annotations

import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from members.models import Dependent, Policy, PolicyNote
from members.services_policy_pricing import calculate_age, recalculate_policy_pricing
from schemes.models import Scheme


# (policy_number, member_type, first_name, last_name, id_number, dob_iso)
MAAKE_DECEASED: tuple[tuple[str, str, str, str, str, str], ...] = (
    ('MSFC-2025-002', 'Dependent', 'Nhlanhla', 'Cele', '9507035440085', '1995-07-03'),
    ('MSFC-2025-002', 'Dependent', 'Christina', 'Cele', '6910101818088', '1969-10-10'),
)

# (policy_number, first_name, last_name, id_number)
MAAKE_LAPSED: tuple[tuple[str, str, str, str], ...] = (
    ('MSFC-2025-007', 'Kgagudi Kagiso', 'Mphahlele', '9011135741088'),
    ('MSFC-2025-008', 'Martha Baby', 'Mahlaba', '7912160395082'),
    ('MSFC-2025-009', 'Victoria', 'Magalo', '8401210559086'),
    ('MSFC-2025-012', 'Shereena', 'MacNabe', '8406280072084'),
    ('MSFC-2025-023', 'Kgagudi Kagiso', 'Mphahlele', '9011135741088'),
    ('MSFC-2025-024', 'Kgagudi Kagiso', 'Mphahlele', '9011135741088'),
    ('MSFC-2025-027', 'Shereena', 'MacNabe', '8406280072084'),
    ('MSFC-2025-028', 'Shereena', 'MacNabe', '8406280072084'),
    ('MSFC-2025-036', 'Martha Mapule', 'Maluleka', '8005011030088'),
    ('MSFC-2025-038', 'Tebogo', 'Mafubedi', '9804015498088'),
    ('MSFC-2025-039', 'Jeffrey Mhlengi', 'Shezi', '8204135830087'),
    ('MSFC-2025-041', 'Reabetswe', 'Kgaphola', '8612210460089'),
    ('MSFC-2025-042', 'Busisiwe Portia', 'Rakwena', '7709071250087'),
    ('MSFC-2025-043', 'Raesetja Jane', 'Mokotedi', '7007080545088'),
    ('MSFC-2025-044', 'Lindela Mary', 'Thamae', '4112120235089'),
    ('MSFC-2025-045', 'Catherine Getrude', 'Tshikotshi', '7807030901087'),
    ('MSFC-2025-047', 'Mapula Elizabeth', 'Mogale', '9006201045083'),
    ('MSFC-2025-052', 'Peggy Dlamini', 'Mokonopi', '8104110677087'),
    ('MSFC-2025-053', 'Zandile Precious', 'Mazibuko', '0009270329080'),
    ('MSFC-2025-054', 'Thembisa Priscilla', 'Qafile', '8905021439080'),
    ('MSFC-2025-057', 'Johanna', 'Dikutle', '8312130750087'),
    ('MSFC-2025-058', 'Wellington Jabulani', 'Ndlovu', '7201285322084'),
    ('MSFC-2025-061', 'Zanele', 'Tobela', '9612240591084'),
    ('MSFC-2025-062', 'Katleho Fidalina', 'Moetsela', '6405060458085'),
    ('MSFC-2025-063', 'Katleho Fidalina', 'Moetsela', '6405060458085'),
    ('MSFC-2025-066', 'Mokgadi Happy', 'Mosomane', '9001041040089'),
    ('MSFC-2025-067', 'Euphenia', 'Hlongwane', '8902020804083'),
    ('MSFC-2025-069', 'Phindile Maureen', 'Madisha', '8605050710084'),
    ('MSFC-2025-074', 'Rosina', 'Setsile', '7607220347087'),
    ('MSFC-2025-075', 'Granny Mmatsatsi', 'Mashehla', '7906180810088'),
    ('MSFC-2025-077', 'Granny Mmatsatsi', 'Mashehla', '7906180810088'),
    ('MSFC-2025-087', 'Antoinette Lethabo', 'Mokone', '8310090868089'),
    ('MSFC-2025-135', 'Florah Ntebo', 'Kaposha', '7206160706087'),
    ('MSFC-2025-140', 'Tshepiso Gloria', 'Mataboge', '8904160660085'),
    ('MSFC-2025-146', 'Jesenta Kelebogile', 'Mocumi', '7108070863083'),
    ('MSFC-2025-188', 'Rosinah Gabasite', 'Kgosiejang', '5005170746089'),
)


def _clean_digits(value: str | None) -> str:
    return re.sub(r'\D', '', str(value or ''))


def _norm_name(value: str | None) -> str:
    return re.sub(r'\s+', ' ', str(value or '').strip()).lower()


def _person_matches(
    first_name: str | None,
    last_name: str | None,
    id_number: str | None,
    target_fn: str,
    target_ln: str,
    target_id: str,
) -> bool:
    t_digits = _clean_digits(target_id)
    p_digits = _clean_digits(id_number)
    if len(t_digits) == 13 and p_digits == t_digits:
        return True
    return _norm_name(first_name) == _norm_name(target_fn) and _norm_name(last_name) == _norm_name(target_ln)


def _resolve_scheme(scheme_query: str, branch_query: str) -> Scheme:
    qs = (
        Scheme.objects.select_related('branch')
        .filter(name__icontains=scheme_query)
        .exclude(name__icontains='Master Templates')
        .order_by('id')
    )
    if branch_query:
        qs = qs.filter(branch__name__icontains=branch_query)
    matches = list(qs)
    if not matches:
        raise CommandError(f'No scheme found matching "{scheme_query}" under branch "{branch_query}".')
    if len(matches) > 1:
        names = ', '.join(f'{s.name} (id={s.pk}, branch={s.branch.name if s.branch_id else None})' for s in matches)
        raise CommandError(f'Multiple schemes matched "{scheme_query}": {names}. Pass a more specific --scheme.')
    return matches[0]


def _clear_spouse_fields(member) -> None:
    member.spouse_first_name = ''
    member.spouse_last_name = ''
    member.spouse_id_number = ''
    member.spouse_date_of_birth = None
    member.spouse_gender = ''
    member.spouse_phone_number = ''
    member.spouse_email = ''
    member.save(
        update_fields=[
            'spouse_first_name',
            'spouse_last_name',
            'spouse_id_number',
            'spouse_date_of_birth',
            'spouse_gender',
            'spouse_phone_number',
            'spouse_email',
        ]
    )


def _find_adult_replacement(policy: Policy, deceased_ids: set[str]):
    """
    Find a living adult (age >= 18) on `policy` to replace a deceased main member.
    Priority:
      1. Living spouse on Member.spouse_* (age >= 18)
      2. Living Dependent (age >= 18), preferring 18-64 first, then 65+, then lowest id.
    Returns ('spouse', None, age) or ('dependent', dep, age) or (None, None, None).
    """
    member = policy.member
    if member and (member.spouse_first_name or '').strip():
        sp_digits = _clean_digits(member.spouse_id_number)
        sp_age = calculate_age(member.spouse_date_of_birth)
        if sp_digits not in deceased_ids and sp_age is not None and sp_age >= 18:
            return ('spouse', None, sp_age)

    candidates: list[tuple[int, int, Dependent, int]] = []
    for dep in policy.dependents.all().order_by('id'):
        dep_digits = _clean_digits(dep.id_number)
        if dep_digits and dep_digits in deceased_ids:
            continue
        dep_age = calculate_age(dep.date_of_birth)
        if dep_age is None or dep_age < 18:
            continue
        band_rank = 0 if dep_age <= 64 else 1
        candidates.append((band_rank, dep.pk, dep, dep_age))

    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]))
        _rank, _pk, chosen, age = candidates[0]
        return ('dependent', chosen, age)

    return (None, None, None)


def _policy_matches_number(policy: Policy, pol_no: str) -> bool:
    target = pol_no.strip().lower()
    for val in (
        policy.policy_number,
        policy.membership_number,
        policy.unique_policy_number,
        policy.base_policy_number,
    ):
        if (val or '').strip().lower() == target:
            return True
    return False


class Command(BaseCommand):
    help = 'Remove deceased members (promoting >=18 adult if main member) and mark lapsed policies on Maake (TFSG).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            default='Maake',
            help='Scheme name substring to target (default: "Maake").',
        )
        parser.add_argument(
            '--branch',
            default='TFSG',
            help='Branch name substring to target (default: "TFSG").',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes. Omit for a rolled-back dry-run preview.',
        )

    def handle(self, *args, **options):
        scheme_query = (options['scheme'] or 'Maake').strip()
        branch_query = (options['branch'] or 'TFSG').strip()
        apply = bool(options['apply'])
        scheme = _resolve_scheme(scheme_query, branch_query)

        mode = 'APPLY' if apply else 'DRY-RUN'
        branch_name = scheme.branch.name if scheme.branch_id else 'None'
        self.stdout.write(
            self.style.NOTICE(
                f'=== Maake Deceased & Lapsed Update ({mode}) | '
                f'Scheme: {scheme.name} (id={scheme.pk}, branch={branch_name}) ==='
            )
        )

        before_active = Policy.objects.filter(scheme=scheme, status='active').count()
        before_lapsed = Policy.objects.filter(scheme=scheme, status='lapsed').count()
        deceased_ids = {_clean_digits(row[4]) for row in MAAKE_DECEASED if len(_clean_digits(row[4])) == 13}

        deceased_logs: list[str] = []
        lapsed_updated = 0
        already_lapsed = 0
        unmatched_lapsed: list[str] = []
        lapsed_logs: list[str] = []

        with transaction.atomic():
            all_policies = list(
                Policy.objects.select_related('member', 'plan')
                .prefetch_related('dependents')
                .filter(scheme=scheme)
                .order_by('id')
            )

            # ── Phase 1: Remove Deceased Members ──────────────────────────────
            for pol_no, member_type, fn, ln, id_no, _dob_iso in MAAKE_DECEASED:
                prioritized = [p for p in all_policies if _policy_matches_number(p, pol_no)]
                others = [p for p in all_policies if p not in prioritized]
                search_order = prioritized + others

                found_any = False
                for pol in search_order:
                    member = pol.member

                    # 1a. Check Dependents
                    matched_deps = [
                        d for d in list(pol.dependents.all())
                        if _person_matches(d.first_name, d.last_name, d.id_number, fn, ln, id_no)
                    ]
                    for dep in matched_deps:
                        found_any = True
                        dep_label = f'{dep.full_name} ({dep.relationship}, ID={dep.id_number or "blank"})'
                        dep.delete()
                        if hasattr(pol, '_prefetched_objects_cache'):
                            pol._prefetched_objects_cache.pop('dependents', None)
                        PolicyNote.objects.create(
                            policy=pol,
                            content=f'Removed deceased dependent {dep_label} per Maake scheme update.',
                            category='servicing',
                            priority='high',
                            is_important=True,
                            tags='deceased,maake-update',
                        )
                        recalculate_policy_pricing(pol, save=True)
                        deceased_logs.append(
                            f'  [REMOVED DEPENDENT] {pol.effective_policy_number} | {dep_label} | new prem R{pol.premium_amount:.2f}'
                        )

                    # 1b. Check Spouse on Member.spouse_*
                    if member and (member.spouse_first_name or '').strip() and _person_matches(
                        member.spouse_first_name,
                        member.spouse_last_name,
                        member.spouse_id_number,
                        fn,
                        ln,
                        id_no,
                    ):
                        found_any = True
                        sp_label = f'{member.spouse_first_name} {member.spouse_last_name}'.strip()
                        _clear_spouse_fields(member)
                        PolicyNote.objects.create(
                            policy=pol,
                            content=f'Removed deceased spouse {sp_label} (ID={id_no}) per Maake scheme update.',
                            category='servicing',
                            priority='high',
                            is_important=True,
                            tags='deceased,maake-update',
                        )
                        recalculate_policy_pricing(pol, save=True)
                        deceased_logs.append(
                            f'  [CLEARED SPOUSE]    {pol.effective_policy_number} | {sp_label} ({id_no}) | new prem R{pol.premium_amount:.2f}'
                        )

                    # 1c. Check Main Member
                    if member and _person_matches(
                        member.first_name,
                        member.last_name,
                        member.id_number,
                        fn,
                        ln,
                        id_no,
                    ):
                        found_any = True
                        old_name = member.full_name
                        old_id = member.id_number or id_no
                        src, rep_dep, rep_age = _find_adult_replacement(pol, deceased_ids)
                        if src == 'spouse':
                            new_name = f'{member.spouse_first_name} {member.spouse_last_name}'.strip()
                            new_id = member.spouse_id_number or ''
                            member.first_name = member.spouse_first_name
                            member.last_name = member.spouse_last_name
                            member.id_number = member.spouse_id_number
                            member.date_of_birth = member.spouse_date_of_birth
                            if member.spouse_gender:
                                member.gender = member.spouse_gender
                            if member.spouse_phone_number:
                                member.phone_number = member.spouse_phone_number
                            if member.spouse_email:
                                member.email = member.spouse_email
                            _clear_spouse_fields(member)
                            member.save()
                            PolicyNote.objects.create(
                                policy=pol,
                                content=(
                                    f'Replaced deceased main member {old_name} ({old_id}) '
                                    f'with spouse {new_name} ({new_id}, age {rep_age}).'
                                ),
                                category='servicing',
                                priority='high',
                                is_important=True,
                                tags='deceased,main-replaced,maake-update',
                            )
                            recalculate_policy_pricing(pol, save=True)
                            deceased_logs.append(
                                f'  [REPLACED MAIN]     {pol.effective_policy_number} | '
                                f'{old_name} -> spouse {new_name} (age {rep_age})'
                            )
                        elif src == 'dependent' and rep_dep is not None:
                            new_name = rep_dep.full_name
                            new_id = rep_dep.id_number or ''
                            member.first_name = rep_dep.first_name
                            member.last_name = rep_dep.last_name
                            if rep_dep.id_number:
                                member.id_number = rep_dep.id_number
                            member.date_of_birth = rep_dep.date_of_birth
                            if rep_dep.gender:
                                member.gender = rep_dep.gender
                            member.save()
                            rep_dep.delete()
                            if hasattr(pol, '_prefetched_objects_cache'):
                                pol._prefetched_objects_cache.pop('dependents', None)
                            PolicyNote.objects.create(
                                policy=pol,
                                content=(
                                    f'Replaced deceased main member {old_name} ({old_id}) '
                                    f'with {new_name} ({new_id}, age {rep_age}).'
                                ),
                                category='servicing',
                                priority='high',
                                is_important=True,
                                tags='deceased,main-replaced,maake-update',
                            )
                            recalculate_policy_pricing(pol, save=True)
                            deceased_logs.append(
                                f'  [REPLACED MAIN]     {pol.effective_policy_number} | '
                                f'{old_name} -> {new_name} ({rep_dep.relationship}, age {rep_age})'
                            )
                        else:
                            if pol.status != 'claimed':
                                pol.status = 'claimed'
                                pol.lapse_warning = 'none'
                                pol.save(update_fields=['status', 'lapse_warning', 'updated_at'])
                            PolicyNote.objects.create(
                                policy=pol,
                                content=(
                                    f'Main member {old_name} ({old_id}) deceased; '
                                    'no living adult (18+) dependent available to replace. Marked as claimed.'
                                ),
                                category='servicing',
                                priority='high',
                                is_important=True,
                                tags='deceased,claimed,maake-update',
                            )
                            deceased_logs.append(
                                f'  [CLAIMED / NO 18+]  {pol.effective_policy_number} | {old_name} ({old_id})'
                            )

                if not found_any:
                    deceased_logs.append(
                        f'  [NOT FOUND / DONE]  {pol_no} | {fn} {ln} ({id_no}, {member_type})'
                    )

            # ── Phase 2: Mark Lapsed Policies ─────────────────────────────────
            note_text = 'Policy marked as lapsed per Maake scheme update.'
            for pol_no, fn, ln, id_no in MAAKE_LAPSED:
                matched = list(
                    Policy.objects.select_related('member')
                    .filter(scheme=scheme)
                    .filter(
                        Q(policy_number__iexact=pol_no)
                        | Q(membership_number__iexact=pol_no)
                        | Q(unique_policy_number__iexact=pol_no)
                        | Q(base_policy_number__iexact=pol_no)
                    )
                    .order_by('id')
                )
                if not matched:
                    # Look up ID-number hints in Python so production format differences are immediately visible
                    target_digits = _clean_digits(id_no)
                    hints = [
                        f'{p.effective_policy_number} ({p.member.full_name})'
                        for p in all_policies
                        if p.member and len(target_digits) == 13 and _clean_digits(p.member.id_number) == target_digits
                    ]
                    hint_str = f" | ID matches: {', '.join(hints)}" if hints else ''
                    unmatched_lapsed.append(f'  [UNMATCHED] {pol_no} | {fn} {ln} ({id_no}){hint_str}')
                    continue

                for pol in matched:
                    if pol.status == 'lapsed' and pol.lapse_warning == 'lapsed':
                        already_lapsed += 1
                        continue
                    old_status = pol.status
                    pol.status = 'lapsed'
                    pol.lapse_warning = 'lapsed'
                    pol.save(update_fields=['status', 'lapse_warning', 'updated_at'])
                    if not PolicyNote.objects.filter(policy=pol, content=note_text).exists():
                        PolicyNote.objects.create(
                            policy=pol,
                            content=note_text,
                            category='servicing',
                            priority='medium',
                            tags='lapsed,maake-update',
                        )
                    lapsed_updated += 1
                    lapsed_logs.append(
                        f'  [LAPSED] {pol.effective_policy_number:<16} | {pol.member.full_name:<28} | '
                        f'{old_status} -> lapsed'
                    )

            after_active = Policy.objects.filter(scheme=scheme, status='active').count()
            after_lapsed = Policy.objects.filter(scheme=scheme, status='lapsed').count()

            if not apply:
                transaction.set_rollback(True)

        self.stdout.write(f'\nDeceased actions ({len(deceased_logs)}):')
        for line in deceased_logs:
            self.stdout.write(line)

        self.stdout.write(
            f'\nLapsed updates: updated={lapsed_updated}, already_lapsed={already_lapsed}, '
            f'unmatched={len(unmatched_lapsed)}'
        )
        for line in lapsed_logs:
            self.stdout.write(line)
        if unmatched_lapsed:
            self.stdout.write(self.style.WARNING('\nUnmatched lapsed rows:'))
            for line in unmatched_lapsed:
                self.stdout.write(line)

        self.stdout.write(
            f'\nMaake status totals: active {before_active} -> {after_active} | '
            f'lapsed {before_lapsed} -> {after_lapsed}'
        )
        if apply:
            self.stdout.write(self.style.SUCCESS(f'\nAPPLIED updates on "{scheme.name}".'))
        else:
            self.stdout.write(
                self.style.WARNING('\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.')
            )
