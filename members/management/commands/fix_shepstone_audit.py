from datetime import date
from decimal import Decimal
import re

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from members.models import Dependent, Policy, PolicyNote, format_person_name
from members.services_policy_pricing import (
    calculate_age,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from schemes.models import Plan, Scheme


def _norm_text(value):
    return re.sub(r'\s+', ' ', str(value or '').strip()).lower()


def _to_money(value):
    return Decimal(value or 0).quantize(Decimal('0.01'))


DEPS_TO_ADD = [
    # (policy_no, relationship, first_name, last_name, id_number, date_of_birth, gender)
    ('LGS000205', 'Extended Family', 'Aiden', 'Pillay', '9901035260082', date(1999, 1, 3), 'Male'),
    ('LGS000298', 'Child', 'Joash', 'Solomon', '0506205906080', date(2005, 6, 20), 'Male'),
    ('LGS000298', 'Child', 'Isabella', 'Solomon', '0605291146088', date(2006, 5, 29), 'Female'),
    ('SFS000825', 'Child', 'Kiara', 'Naidu', '0705820489080', date(2007, 5, 1), 'Female'),
    ('GFS184', 'Child', 'Leche', 'Naicker', '1110140365087', date(2011, 10, 14), 'Female'),
    ('GFS184', 'Child', 'Aiden', 'Naicker', '0903035226088', date(2009, 3, 3), 'Male'),
]

SPOUSE_FIXES = [
    ('GFS188', {'id_number': '0002090311081', 'dob': date(2000, 2, 9), 'gender': 'Female'}),
    ('SFS936', {'id_number': '4610155141080', 'dob': date(1946, 10, 15), 'gender': 'Male'}),
    ('SFS920', {'first_name': 'Umawathie', 'last_name': 'Matura'}),
    ('SFS761', {'id_number': '6204250074087', 'dob': date(1962, 4, 25), 'gender': 'Female'}),
    ('SFS000800', {'id_number': '5003260693089', 'dob': date(1950, 3, 26), 'gender': 'Female'}),
]

SFSF200_CHILD_RECLASSIFICATIONS = [
    ('Zaneal', 'Byrne', '1609081276088'),
    ('Zendaya Zaliyah', 'Gouws', '1911121456088'),
    ('Trevonne', 'Byrne', '2007215857080'),
    ('Zaiden Andrea', 'Gouws', '2411165604080'),
    ('Zairon Anele', 'Gouws', '2603306069088'),
]

DEPENDENT_FIXES = [
    # Plan composition & adult-as-Child fixes
    {
        'policy': 'SFS945',
        'first_name': 'Viyal',
        'last_name': 'Naidoo',
        'id_numbers': ('9402185158085',),
        'updates': {'relationship': 'Extended Family'},
    },
    {
        'policy': 'SFS945',
        'first_name': 'Sarncia Kria',
        'last_name': 'Naidoo',
        'id_numbers': ('11140396083', '0011140396083'),
        'updates': {
            'relationship': 'Extended Family',
            'id_number': '0011140396083',
            'date_of_birth': date(2000, 11, 14),
            'gender': 'Female',
        },
    },
    *[
        {
            'policy': 'SFSF0000200',
            'first_name': fname,
            'last_name': lname,
            'id_numbers': (idn,),
            'updates': {'relationship': 'Child'},
        }
        for fname, lname, idn in SFSF200_CHILD_RECLASSIFICATIONS
    ],
    {
        'policy': 'GFS170',
        'first_name': 'Melokuhle Pinky',
        'last_name': 'Gumede',
        'id_numbers': ('8012050511085',),
        'updates': {'relationship': 'Extended Family'},
    },
    {
        'policy': 'SFS951',
        'first_name': 'Liezelle',
        'last_name': 'Naicker',
        'id_numbers': ('8307280117087',),
        'updates': {'relationship': 'Extended Family'},
    },
    {
        'policy': 'SFS951',
        'first_name': 'Kassandra',
        'last_name': 'Choonilall',
        'id_numbers': ('9511130193086',),
        'updates': {'relationship': 'Extended Family'},
    },
    {
        'policy': 'GFS191',
        'first_name': 'Dineshree',
        'last_name': 'Kanthan',
        'id_numbers': ('10220187081', '0010220187081'),
        'updates': {
            'relationship': 'Extended Family',
            'id_number': '0010220187081',
            'date_of_birth': date(2000, 10, 22),
            'gender': 'Female',
        },
    },
    {
        'policy': 'SFS964',
        'first_name': 'Cailin',
        'last_name': 'Govender',
        'id_numbers': ('0209300098081',),
        'updates': {'relationship': 'Extended Family'},
    },
    {
        'policy': 'SFS927',
        'first_name': 'Ashkaar',
        'last_name': 'Behari',
        'id_numbers': ('0406235852083',),
        'updates': {'relationship': 'Extended Family'},
    },
    # Leading-zero ID fixes on 2000-born dependents
    {
        'policy': 'SFS000015',
        'first_name': 'Kaylean',
        'last_name': 'Pillay',
        'id_numbers': ('12020674086', '0012020674086'),
        'updates': {'id_number': '0012020674086'},
    },
    {
        'policy': 'GFS137',
        'first_name': 'Revash',
        'last_name': 'Pooran',
        'id_numbers': ('3185261082', '0003185261082'),
        'updates': {'id_number': '0003185261082'},
    },
    # DOB vs ID fixes on dependents
    {
        'policy': 'LGS000316',
        'first_name': 'Munnuamah Aroomugam',
        'last_name': 'Govender',
        'id_numbers': ('5808070076081', '5807070076081'),
        'updates': {'id_number': '5807070076081', 'date_of_birth': date(1958, 7, 7)},
    },
    {
        'policy': 'LGS000205',
        'first_name': 'Mala Devi',
        'last_name': 'Persad',
        'id_numbers': ('', '6405090203089'),
        'updates': {'id_number': '6405090203089', 'date_of_birth': date(1964, 5, 9)},
    },
    # Cross-referenced Luhn-valid ID fixes from sister policies
    {
        'policy': 'LGS000031',
        'first_name': 'Sodhala',
        'last_name': 'Naicker',
        'id_numbers': ('6504033188085', '6504030188085'),
        'updates': {'id_number': '6504030188085'},
    },
    {
        'policy': 'SFS000894',
        'first_name': 'Vigia',
        'last_name': 'Van Vollenhoven',
        'id_numbers': ('651015', '5509180196086'),
        'updates': {
            'id_number': '5509180196086',
            'date_of_birth': date(1955, 9, 18),
            'gender': 'Female',
        },
    },
]

POLICY_PLAN_UPDATES = [
    ('SFS945', 'CNT MEMBER + 6 PLAN - (75 - 89) - R30 000'),
    ('GFS170', 'CNT MEMBER + 6 PLAN - (65 - 74) - R30 000'),
    ('SFS927', 'CNT MEMBER + 6 PLAN - (18 - 64) - R30 000'),
    ('SFSF0000237', 'CNT SINGLE MEMBER - (75 - 89) - R30 000'),
    ('SFSF0000237342', 'CNT SINGLE MEMBER - (75 - 89) - R30 000'),
    ('LGS000160', 'CNT MEMBER + 6 PLAN - (75 - 89) - R30 000'),
    ('SFS000825', 'CNT FAMILY PLAN - (18 - 64) - R30 000'),
    ('GFS184', 'CNT MEMBER + CHILDREN PLAN - (18 - 64) - R30 000'),
]

MAIN_MEMBER_FIXES = [
    ('SFSF0000237', {'first_name': 'Siegfried Elizabeth', 'last_name': 'Robertson'}),
    ('SFSF0000237342', {'first_name': 'Basuthmuni', 'last_name': 'Dasruth'}),
    ('GFS107', {'id_number': '0011090296085'}),
    ('GFS137/1', {'id_number': '0003185261082'}),
    ('LEG1002', {'id_number': '0008105416088'}),
    ('LGS000258', {'date_of_birth': date(1948, 10, 8)}),
    ('LGS000270', {'id_number': '6402120049087'}),
]

SPOUSE_DOB_FIXES = [
    ('LGS000049', {'dob': date(1969, 2, 11)}),
    ('LGS000319', {'dob': date(1958, 7, 7)}),
    ('LGS000207', {'dob': date(1964, 5, 9)}),
]

REBAND_BY_OLDEST_MAP = [
    ('GFS111', 'CNT MEMBER + SPOUSE PLAN - (65 - 74) - R30 000'),
    ('LGS000060', 'CNT MEMBER + SPOUSE PLAN - (65 - 74) - R30 000'),
    ('LGS000218', 'CNT MEMBER + SPOUSE PLAN - (65 - 74) - R30 000'),
    ('SFS312', 'CNT FAMILY PLAN - (75 - 89) - R30 000'),
    ('2570', 'CNT MEMBER + 6 PLAN - (65 - 74) - R30 000'),
    ('LGS000168', 'CNT MEMBER + 6 PLAN - (65 - 74) - R30 000'),
    ('LGS000316', 'CNT MEMBER + 6 PLAN - (65 - 74) - R30 000'),
    ('SFS000873', 'CNT MEMBER + 6 PLAN - (65 - 74) - R30 000'),
    ('LEG1005', 'CNT MEMBER + 6 PLAN - (75 - 89) - R30 000'),
    ('SFS964', 'CNT MEMBER + 6 PLAN - (75 - 89) - R30 000'),
    ('LGS000059', 'CNT MEMBER + 6 PLAN - (75 - 89) - R30 000'),
    ('LGS000035', 'CNT MEMBER + 6 PLAN - (75 - 89) - R20 000'),
]


class Command(BaseCommand):
    help = (
        'Idempotently apply all verified Shepstone audit fixes (missing dependents, '
        'spouse & main member ID/name/DOB fixes, plan composition & age-band fixes). '
        'Runs as DRY_RUN unless --apply is passed.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist fixes to the database (default is DRY_RUN preview).',
        )
        parser.add_argument(
            '--reband-by-oldest',
            action='store_true',
            help='Also upgrade the 12 policies where a Spouse or Extended Family member is older than the Main Member band.',
        )
        parser.add_argument(
            '--cancel-dup-sfs9611111',
            action='store_true',
            help='Cancel the blank-date duplicate Single Member policy SFS9611111 (now enabled by default).',
        )
        parser.add_argument(
            '--keep-dup-sfs9611111',
            action='store_true',
            help='Skip cancelling the blank-date duplicate Single Member policy SFS9611111.',
        )

    def find_policy(self, scheme_qs, pol_no):
        return (
            Policy.objects.select_related('member', 'plan', 'scheme')
            .filter(scheme__in=scheme_qs)
            .filter(
                Q(membership_number__iexact=pol_no)
                | Q(policy_number__iexact=pol_no)
                | Q(unique_policy_number__iexact=pol_no)
            )
            .first()
        )

    def find_plan(self, scheme, plan_name):
        plan = Plan.objects.filter(scheme=scheme, name__iexact=plan_name).first()
        if not plan and getattr(scheme, 'branch_id', None):
            plan = Plan.objects.filter(scheme__branch=scheme.branch, name__iexact=plan_name).first()
        return plan

    def find_dependent(self, policy, first_name='', last_name='', id_numbers=()):
        id_candidates = {str(x).strip() for x in id_numbers if str(x or '').strip()}
        target_first = _norm_text(first_name)
        target_last = _norm_text(last_name)
        deps = list(policy.dependents.all())

        for dep in deps:
            dep_id = str(dep.id_number or '').strip()
            if dep_id and dep_id in id_candidates:
                return dep

        for dep in deps:
            if _norm_text(dep.first_name) == target_first and _norm_text(dep.last_name) == target_last:
                return dep
        return None

    def reprice_dependent(self, policy, dep, apply=False):
        if not policy.plan:
            return False
        age = calculate_age(dep.date_of_birth)
        tier = resolve_dependent_tier(policy.plan, dep.relationship, age)
        target_cover = _to_money(tier.get('cover_amount', Decimal('0.00')))
        if target_cover <= Decimal('0.00') and dep.relationship != 'Child':
            fallback = policy.plan.main_uw_cover or policy.plan.main_cover or Decimal('0.00')
            target_cover = _to_money(fallback)

        current_cover = _to_money(dep.cover_amount)
        if target_cover > Decimal('0.00') and current_cover != target_cover:
            dep.cover_amount = target_cover
            if apply and dep.pk:
                dep.save(update_fields=['cover_amount'])
            return True
        return False

    def apply_spouse_fix(self, policy, fixes, apply=False):
        member = policy.member
        changed_targets = []

        if any([member.spouse_first_name, member.spouse_last_name, member.spouse_id_number, member.spouse_date_of_birth]):
            member_changed = False
            if 'first_name' in fixes:
                target_fn = format_person_name(fixes['first_name'])
                if (member.spouse_first_name or '') != target_fn:
                    member.spouse_first_name = target_fn
                    member_changed = True
            if 'last_name' in fixes:
                target_ln = format_person_name(fixes['last_name'])
                if (member.spouse_last_name or '') != target_ln:
                    member.spouse_last_name = target_ln
                    member_changed = True
            if 'id_number' in fixes and (member.spouse_id_number or '').strip() != fixes['id_number']:
                member.spouse_id_number = fixes['id_number']
                member_changed = True
            if 'dob' in fixes and member.spouse_date_of_birth != fixes['dob']:
                member.spouse_date_of_birth = fixes['dob']
                member_changed = True
            if 'gender' in fixes and (member.spouse_gender or '') != fixes['gender']:
                member.spouse_gender = fixes['gender']
                member_changed = True

            if member_changed:
                if apply:
                    member.save()
                changed_targets.append('Member.spouse_*')

        for sp in policy.dependents.filter(relationship__iexact='Spouse'):
            dep_changed = False
            if 'first_name' in fixes:
                target_fn = format_person_name(fixes['first_name'])
                if (sp.first_name or '') != target_fn:
                    sp.first_name = target_fn
                    dep_changed = True
            if 'last_name' in fixes:
                target_ln = format_person_name(fixes['last_name'])
                if (sp.last_name or '') != target_ln:
                    sp.last_name = target_ln
                    dep_changed = True
            if 'id_number' in fixes and (sp.id_number or '').strip() != fixes['id_number']:
                sp.id_number = fixes['id_number']
                dep_changed = True
            if 'dob' in fixes and sp.date_of_birth != fixes['dob']:
                sp.date_of_birth = fixes['dob']
                dep_changed = True
            if 'gender' in fixes and (sp.gender or '') != fixes['gender']:
                sp.gender = fixes['gender']
                dep_changed = True

            if dep_changed:
                if apply:
                    sp.save()
                changed_targets.append(f'Dependent#{sp.pk}')

        return changed_targets

    def handle(self, *args, **options):
        apply = bool(options.get('apply'))
        reband_by_oldest = bool(options.get('reband_by_oldest'))
        cancel_dup = not bool(options.get('keep_dup_sfs9611111'))

        schemes = Scheme.objects.filter(name__icontains='SHEPSTONE')
        if not schemes.exists():
            self.stdout.write('[SKIP] No Shepstone scheme found.')
            return

        counts = {'changed': 0, 'already_ok': 0, 'skipped': 0}
        policies_to_reprice = {}

        def record_reprice(pol):
            if pol and pol.pk:
                policies_to_reprice[pol.pk] = pol

        def run_fixes():
            # 1. Policy plan updates (applied first so added/updated dependents price against target plan)
            plan_updates = list(POLICY_PLAN_UPDATES)
            if reband_by_oldest:
                plan_updates.extend(REBAND_BY_OLDEST_MAP)

            for pol_no, target_plan_name in plan_updates:
                pol = self.find_policy(schemes, pol_no)
                if not pol:
                    self.stdout.write(f'[SKIP] Plan update: policy {pol_no} not found')
                    counts['skipped'] += 1
                    continue
                if pol.plan and _norm_text(pol.plan.name) == _norm_text(target_plan_name):
                    self.stdout.write(f'[ALREADY OK] {pol_no}: plan already {target_plan_name}')
                    counts['already_ok'] += 1
                    continue
                target_plan = self.find_plan(pol.scheme, target_plan_name)
                if not target_plan:
                    self.stdout.write(f'[SKIP] Plan update {pol_no}: target plan "{target_plan_name}" not found')
                    counts['skipped'] += 1
                    continue
                old_name = pol.plan.name if pol.plan else 'None'
                pol.plan = target_plan
                if apply:
                    pol.save(update_fields=['plan', 'updated_at'])
                record_reprice(pol)
                self.stdout.write(f'[CHANGE] {pol_no}: plan "{old_name}" -> "{target_plan.name}"')
                counts['changed'] += 1

            # 2. Missing dependents
            for pol_no, rel, fname, lname, idn, dob, gender in DEPS_TO_ADD:
                base_pol = self.find_policy(schemes, pol_no)
                pol = policies_to_reprice.get(getattr(base_pol, 'pk', None)) or base_pol
                if not pol:
                    self.stdout.write(f'[SKIP] Add dependent: policy {pol_no} not found')
                    counts['skipped'] += 1
                    continue
                existing = self.find_dependent(pol, fname, lname, (idn,))
                if existing:
                    self.stdout.write(f'[ALREADY OK] {pol_no}: {fname} {lname} already exists')
                    counts['already_ok'] += 1
                else:
                    dep = Dependent(
                        policy=pol,
                        relationship=rel,
                        first_name=fname,
                        last_name=lname,
                        id_number=idn,
                        date_of_birth=dob,
                        gender=gender,
                        cover_amount=Decimal('0.00'),
                        premium_amount=Decimal('0.00'),
                    )
                    self.reprice_dependent(pol, dep, apply=False)
                    if apply:
                        dep.save()
                    record_reprice(pol)
                    self.stdout.write(f'[CHANGE] {pol_no}: add {fname} {lname} ({rel}, ID={idn}, cover={dep.cover_amount})')
                    counts['changed'] += 1

                if pol_no == 'SFS000825' and fname == 'Kiara' and apply:
                    if not PolicyNote.objects.filter(policy=pol, tags__icontains='kiara-id-verify').exists():
                        PolicyNote.objects.create(
                            policy=pol,
                            content=(
                                'Kiara Naidu added as Child using worksheet ID 0705820489080 '
                                '(invalid day "82" in digits 5-6) and placeholder DOB 2007-05-01. '
                                'Please verify and update her exact SA ID / DOB from her birth certificate.'
                            ),
                            category='underwriting',
                            priority='medium',
                            is_important=True,
                            needs_follow_up=True,
                            tags='kiara-id-verify,data-quality',
                        )

            # 3. Spouse fixes
            for pol_no, fixes in SPOUSE_FIXES + SPOUSE_DOB_FIXES:
                pol = self.find_policy(schemes, pol_no)
                if not pol:
                    self.stdout.write(f'[SKIP] Spouse fix: policy {pol_no} not found')
                    counts['skipped'] += 1
                    continue
                targets = self.apply_spouse_fix(pol, fixes, apply=apply)
                if targets:
                    record_reprice(pol)
                    self.stdout.write(f'[CHANGE] {pol_no}: update spouse {fixes} ({", ".join(targets)})')
                    counts['changed'] += 1
                else:
                    self.stdout.write(f'[ALREADY OK] {pol_no}: spouse already matches {fixes}')
                    counts['already_ok'] += 1

            # 3, 4, 6, 7 (dependents). Dependent updates
            for spec in DEPENDENT_FIXES:
                pol_no = spec['policy']
                pol = policies_to_reprice.get(getattr(self.find_policy(schemes, pol_no), 'pk', None)) or self.find_policy(schemes, pol_no)
                if not pol:
                    self.stdout.write(f'[SKIP] Dependent fix: policy {pol_no} not found')
                    counts['skipped'] += 1
                    continue
                dep = self.find_dependent(pol, spec['first_name'], spec['last_name'], spec['id_numbers'])
                if not dep:
                    self.stdout.write(f'[SKIP] Dependent fix {pol_no}: "{spec["first_name"]} {spec["last_name"]}" not found')
                    counts['skipped'] += 1
                    continue
                dep_changed = False
                for field, val in spec['updates'].items():
                    curr = getattr(dep, field)
                    if curr != val:
                        setattr(dep, field, val)
                        dep_changed = True
                cover_changed = self.reprice_dependent(pol, dep, apply=False)
                if dep_changed or cover_changed:
                    if apply:
                        dep.save()
                    record_reprice(pol)
                    self.stdout.write(
                        f'[CHANGE] {pol_no}: dependent {dep.first_name} {dep.last_name} -> {spec["updates"]} (cover={dep.cover_amount})'
                    )
                    counts['changed'] += 1
                else:
                    self.stdout.write(
                        f'[ALREADY OK] {pol_no}: dependent {dep.first_name} {dep.last_name} already fixed'
                    )
                    counts['already_ok'] += 1

            # 5, 6, 7 (main member). Main member updates
            for pol_no, fixes in MAIN_MEMBER_FIXES:
                pol = self.find_policy(schemes, pol_no)
                if not pol:
                    self.stdout.write(f'[SKIP] Main member fix: policy {pol_no} not found')
                    counts['skipped'] += 1
                    continue
                m = pol.member
                m_changed = False
                if 'first_name' in fixes:
                    target_fn = format_person_name(fixes['first_name'])
                    if (m.first_name or '') != target_fn:
                        m.first_name = target_fn
                        m_changed = True
                if 'last_name' in fixes:
                    target_ln = format_person_name(fixes['last_name'])
                    if (m.last_name or '') != target_ln:
                        m.last_name = target_ln
                        m_changed = True
                if 'id_number' in fixes and (m.id_number or '').strip() != fixes['id_number']:
                    m.id_number = fixes['id_number']
                    m_changed = True
                if 'date_of_birth' in fixes and m.date_of_birth != fixes['date_of_birth']:
                    m.date_of_birth = fixes['date_of_birth']
                    m_changed = True

                if m_changed:
                    if apply:
                        m.save()
                    self.stdout.write(f'[CHANGE] {pol_no}: main member -> {fixes}')
                    counts['changed'] += 1
                else:
                    self.stdout.write(f'[ALREADY OK] {pol_no}: main member already matches {fixes}')
                    counts['already_ok'] += 1

            # Optional: cancel blank-date duplicate Single Member policy SFS9611111
            if cancel_dup:
                dup_pol = self.find_policy(schemes, 'SFS9611111')
                if not dup_pol:
                    self.stdout.write('[SKIP] Duplicate cancel: policy SFS9611111 not found')
                    counts['skipped'] += 1
                elif dup_pol.status == 'cancelled':
                    self.stdout.write('[ALREADY OK] SFS9611111 already cancelled')
                    counts['already_ok'] += 1
                else:
                    if apply:
                        dup_pol.cancel(
                            reason='Duplicate blank-date Single Member policy (active record on SFSF0000237355).',
                        )
                    self.stdout.write('[CHANGE] SFS9611111: cancel blank-date duplicate policy')
                    counts['changed'] += 1

            # Reprice all modified policies & dependents under final plans
            repriced_count = 0
            for pol in policies_to_reprice.values():
                if hasattr(pol, '_prefetched_objects_cache'):
                    pol._prefetched_objects_cache.clear()
                for dep in pol.dependents.all():
                    if self.reprice_dependent(pol, dep, apply=apply):
                        repriced_count += 1
                pricing = recalculate_policy_pricing(pol, save=False)
                new_cover = _to_money(pricing['main_cover'])
                new_prem = _to_money(pricing['total_premium'])
                if _to_money(pol.cover_amount) != new_cover or _to_money(pol.premium_amount) != new_prem:
                    if apply:
                        recalculate_policy_pricing(pol, save=True)
                    repriced_count += 1

            if not reband_by_oldest:
                self.stdout.write(
                    f'[INFO] {len(REBAND_BY_OLDEST_MAP)} policies have a Spouse/Extended member older than '
                    'the Main Member plan band (not changed; pass --reband-by-oldest to upgrade).'
                )

            mode = 'APPLIED' if apply else 'DRY_RUN'
            self.stdout.write(
                f'Shepstone Audit Fix ({mode}): changed={counts["changed"]}, '
                f'already_ok={counts["already_ok"]}, skipped={counts["skipped"]}, '
                f'repriced_items={repriced_count}'
            )

        if apply:
            with transaction.atomic():
                run_fixes()
        else:
            run_fixes()
