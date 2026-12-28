"""
Django management command to import all 127 RMA3 policies (145 insured lives)
for the Dela Vida scheme from the verified combined cash-up & onboarding dataset.

Embedded data applies all confirmed user rules:
  - DV000... (96 policies): status='active', sheet Inception Date (Aug/Sep 2026),
    cover_date=2027-01-01.
  - DVDEC... (31 policies): status='active', start_date=inception_date=cover_date=2027-01-01.
  - DVDEC012 (Dina Smit, age 79, R15,000) is NOT created as a separate policy;
    she is attached as an Extended Family dependent under DVDEC009
    (Christina Esterhuizen, R30,000, RMA3SM1864R30K).
  - DV000109 (Bosman Bosman, age 76, R20,000) is placed on RMA3SM6574R20K as Main Member.
  - Blank/zero Extended Family cover values match the policy's Main Member cover,
    capped at RMA3's R30,000 extended maximum (DVDEC022 Abraham Titus -> R30,000).
  - Spouses are stored strictly on Member.spouse_* (no duplicate Spouse Dependent rows).
  - Children use statutory SA child cover bands (0-21) with R0.00 add-on premium.
  - Corrupt/swapped sheet DOBs are corrected from SA IDs where valid.

Usage (dry-run by default):
  python manage.py import_dela_vida_rma3_policies
  python manage.py import_dela_vida_rma3_policies --apply
  python manage.py import_dela_vida_rma3_policies --scheme "Dela Vida" --apply
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from members.models import Dependent, Member, Policy
from members.services_policy_pricing import (
    calculate_age,
    get_statutory_child_cover,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from schemes.management.commands.import_rma3_catalog import (
    RMA3_EXTENDED_ADDONS,
    RMA3_UNDERWRITER,
)
from schemes.models import Plan, Scheme
from schemes.services_plan_catalog import (
    normalize_plan_code,
    pull_plan_from_code,
    resolve_plan_by_code,
)
from settings_app.models import PlanMemberTier

CENT = Decimal('0.01')

_PREFIX_TO_NAME = {
    'RMA3SM': 'RMA3 SINGLE MEMBER',
    'RMA3SP': 'RMA3 SINGLE PARENT PLAN',
    'RMA3MS': 'RMA3 MEMBER & SPOUSE PLAN',
    'RMA3FAM': 'RMA3 FAMILY PLAN',
}
_BAND_TO_LABEL = {
    '1864': '(18 - 64)',
    '6574': '(65 - 74)',
}


def _plan_code_to_name(plan_code: str) -> str:
    code = normalize_plan_code(plan_code)
    m = re.match(r'^(RMA3SM|RMA3SP|RMA3MS|RMA3FAM)(1864|6574)R(\d+)K$', code)
    if not m:
        return ''
    prefix, band, cov_k = m.group(1), m.group(2), int(m.group(3))
    return f'{_PREFIX_TO_NAME[prefix]} - {_BAND_TO_LABEL[band]} - R{cov_k} 000'


def _clean_digits(value: str | None) -> str:
    return re.sub(r'\D', '', str(value or ''))


def _norm_name(value: str | None) -> str:
    return re.sub(r'\s+', ' ', str(value or '').strip()).lower()


def _to_money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def _lookup_rma3_extended_rates(age: int | None, cover: Decimal) -> tuple[Decimal, Decimal]:
    """Return (underwriter_premium, wholesale_rate) from canonical RMA3_EXTENDED_ADDONS."""
    if age is None:
        return Decimal('0.00'), Decimal('0.00')
    cov_int = int(cover.quantize(Decimal('1')))
    for age_from, age_to, _code_age, rows in RMA3_EXTENDED_ADDONS:
        if age_from <= age <= age_to:
            for row_cov, _label, _suffix, uw, ws in rows:
                if row_cov == cov_int:
                    return _to_money(uw), _to_money(ws)
    return Decimal('0.00'), Decimal('0.00')


def _ensure_extended_tiers(plan: Plan) -> int:
    """Guarantee extended_allowed >= 20 and RMA3 extended PlanMemberTier rows exist on `plan`."""
    if int(plan.extended_allowed or 0) < 20:
        plan.extended_allowed = 20
        plan.save(update_fields=['extended_allowed'])

    existing_ext = list(
        PlanMemberTier.objects.filter(
            plan=plan,
            user_type__in=('Extended', 'Extended Family', 'Extended Child', 'Adult'),
        )
    )
    if existing_ext:
        return 0

    created = 0
    master_ext = []
    if plan.master_plan_id:
        master_ext = list(
            PlanMemberTier.objects.filter(
                plan_id=plan.master_plan_id,
                user_type__in=('Extended', 'Extended Family', 'Extended Child', 'Adult'),
            )
        )
    if master_ext:
        for mt in master_ext:
            PlanMemberTier.objects.create(
                plan=plan,
                user_type=mt.user_type,
                age_from=mt.age_from,
                age_to=mt.age_to,
                cover=mt.cover,
                premium=mt.premium,
                underwriter_cover=mt.underwriter_cover,
                underwriter_premium=mt.underwriter_premium,
                binder_rate=mt.binder_rate,
                wholesale_rate=mt.wholesale_rate,
                extended_commission=mt.extended_commission,
            )
            created += 1
    else:
        for age_from, age_to, _code_age, rows in RMA3_EXTENDED_ADDONS:
            for row_cov, _label, _suffix, uw, ws in rows:
                cov_dec = _to_money(row_cov)
                uw_dec = _to_money(uw)
                ws_dec = _to_money(ws)
                PlanMemberTier.objects.create(
                    plan=plan,
                    user_type='Extended',
                    age_from=age_from,
                    age_to=age_to,
                    cover=cov_dec,
                    premium=ws_dec,
                    underwriter_cover=cov_dec,
                    underwriter_premium=uw_dec,
                    binder_rate=uw_dec,
                    wholesale_rate=ws_dec,
                )
                created += 1

    # Invalidate cached tiers so resolve_dependent_tier picks up newly created rows.
    plan._prefetched_plan_tiers = None
    return created


def _resolve_rma3_plan(
    scheme: Scheme,
    plan_code: str,
    cache: dict[str, Plan],
    needs_extended: bool = False,
) -> tuple[Plan, bool]:
    code = normalize_plan_code(plan_code)
    if code in cache:
        plan = cache[code]
        if needs_extended:
            _ensure_extended_tiers(plan)
        return plan, False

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

    pulled = False
    if existing:
        plan = existing
    else:
        master = resolve_plan_by_code(
            plan_code=code,
            branch=scheme.branch,
            underwriter=RMA3_UNDERWRITER,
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
                f'RMA3 plan code "{code}" not found on scheme "{scheme.name}" '
                f'or in branch "{scheme.branch.name}" master templates.'
            )
        eff_ws = master.effective_wholesale_rate
        try:
            plan = pull_plan_from_code(
                code,
                scheme,
                master_plan_id=master.pk,
                underwriter=RMA3_UNDERWRITER,
                retail_premium=eff_ws,
                wholesale_rate=eff_ws,
            )
            pulled = True
        except ValidationError as exc:
            raise CommandError(f'Failed pulling plan "{code}" into "{scheme.name}": {exc}') from exc

    if needs_extended:
        _ensure_extended_tiers(plan)

    cache[code] = plan
    return plan, pulled


def _find_existing_policy(scheme: Scheme, pol_no: str) -> Policy | None:
    return (
        Policy.objects.select_related('member', 'plan', 'scheme')
        .filter(scheme=scheme)
        .filter(Q(policy_number__iexact=pol_no) | Q(membership_number__iexact=pol_no))
        .order_by('id')
        .first()
    )


def _find_existing_dependent(
    policy: Policy,
    relationship: str,
    first_name: str,
    last_name: str,
    id_number: str,
) -> Dependent | None:
    """Match dependent in Python because Dependent.id_number is encrypted."""
    deps = list(policy.dependents.filter(relationship=relationship).order_by('id'))
    target_digits = _clean_digits(id_number)
    if len(target_digits) >= 12:
        for dep in deps:
            if _clean_digits(dep.id_number) == target_digits:
                return dep
    target_fn = _norm_name(first_name)
    target_ln = _norm_name(last_name)
    for dep in deps:
        if _norm_name(dep.first_name) == target_fn and _norm_name(dep.last_name) == target_ln:
            return dep
    return None


def _resolve_scheme(scheme_query: str) -> Scheme:
    qs = (
        Scheme.objects.select_related('branch')
        .filter(name__icontains=scheme_query)
        .exclude(name__icontains='Master Templates')
        .order_by('id')
    )
    matches = list(qs)
    if not matches:
        raise CommandError(f'No scheme found matching "{scheme_query}".')
    if len(matches) > 1:
        names = ', '.join(f'{s.name} (id={s.pk})' for s in matches)
        raise CommandError(
            f'Multiple schemes matched "{scheme_query}": {names}. Please pass a more specific --scheme.'
        )
    return matches[0]


DELA_VIDA_POLICIES = (
    {
        'policy_number': 'DV000176',
        'plan_code': 'RMA3SM6574R50K',
        'main_cover': 50000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Siena',
        'last_name': 'Mangate',
        'id_number': '6008220664087',
        'dob': '1960-08-22',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000177',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Abraham',
        'last_name': 'Cloete',
        'id_number': '7903305194084',
        'dob': '1979-03-30',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000178',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Mina',
        'last_name': 'Witbooi',
        'id_number': '7706140253084',
        'dob': '1977-06-14',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000179',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Daniel',
        'last_name': 'Ndlovu',
        'id_number': '7103075809082',
        'dob': '1971-03-07',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000180',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Charlie',
        'last_name': 'Benson',
        'id_number': '8602055811082',
        'dob': '1986-02-05',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000181',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Gerhard',
        'last_name': 'Brand',
        'id_number': '9106275689087',
        'dob': '1991-06-27',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000183',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Lelia',
        'last_name': 'Hunters',
        'id_number': '7010140109085',
        'dob': '1970-10-14',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000184',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Geraldine',
        'last_name': 'Mqotha',
        'id_number': '8304150059085',
        'dob': '1983-04-15',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000185',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Joysie',
        'last_name': 'Barends',
        'id_number': '8001280231085',
        'dob': '1980-01-28',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000186',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Rosina',
        'last_name': 'Phetlo',
        'id_number': '7609140272080',
        'dob': '1976-09-14',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000187',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Morne',
        'last_name': 'De Wee',
        'id_number': '8105085193083',
        'dob': '1981-05-08',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000188',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Vinesa',
        'last_name': 'Mess',
        'id_number': '9203250302081',
        'dob': '1992-03-25',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000189',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Amelda',
        'last_name': 'Rooi',
        'id_number': '8508161298082',
        'dob': '1985-08-16',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000190',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Rhonalee',
        'last_name': 'Bidi',
        'id_number': '7802080212089',
        'dob': '1978-02-08',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000194',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Gert',
        'last_name': 'Swartz',
        'id_number': '8307155234082',
        'dob': '1983-07-15',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000195',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Flip',
        'last_name': 'Louw',
        'id_number': '7208256017080',
        'dob': '1972-08-25',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000196',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Johannes',
        'last_name': 'Williams',
        'id_number': '7801155108081',
        'dob': '1978-01-15',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000197',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Alethea',
        'last_name': 'De Koker',
        'id_number': '7910100167082',
        'dob': '1979-10-10',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000200',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Morne',
        'last_name': 'De Wee',
        'id_number': '8105085193083',
        'dob': '1981-05-08',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000201',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Amelda',
        'last_name': 'Rooi',
        'id_number': '8508161298082',
        'dob': '1985-08-16',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000203',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Mark',
        'last_name': 'Hendricks',
        'id_number': '6502235206080',
        'dob': '1965-02-23',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000206',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Sunella',
        'last_name': 'Price',
        'id_number': '6609170202081',
        'dob': '1966-09-17',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000207',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Thokozile',
        'last_name': 'Katze',
        'id_number': '6409170784083',
        'dob': '1964-09-17',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000214',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Piet',
        'last_name': 'Louw',
        'id_number': '6211065227081',
        'dob': '1962-11-06',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000215',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Sara',
        'last_name': 'Links',
        'id_number': '6905160864082',
        'dob': '1969-05-16',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000216',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Lena',
        'last_name': 'Manel',
        'id_number': '7712110158089',
        'dob': '1977-12-11',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000001',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Abraham',
        'last_name': 'Carolus',
        'id_number': '6702085118086',
        'dob': '1967-02-08',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000003',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Dirk',
        'last_name': 'Van Rooi',
        'id_number': '7403235125084',
        'dob': '1974-03-23',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000004',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Klaas',
        'last_name': 'Maroetsie',
        'id_number': '6607095243081',
        'dob': '1966-07-09',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000005',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'George',
        'last_name': 'Janse',
        'id_number': '7205075115087',
        'dob': '1972-05-07',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000006',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Charlton',
        'last_name': 'Philander',
        'id_number': '9410025221088',
        'dob': '1994-10-02',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000007',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Amartiens',
        'last_name': 'Hoorniet',
        'id_number': '8712145388080',
        'dob': '1987-12-14',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000010',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Nobomvu',
        'last_name': 'Mei',
        'id_number': '8502280947083',
        'dob': '1985-02-28',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000011',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Mona',
        'last_name': 'Malgas',
        'id_number': '780816088086',
        'dob': '1978-08-16',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000012',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Gerard',
        'last_name': 'Fredricks',
        'id_number': '7501085206084',
        'dob': '1975-01-08',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000013',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Tembeka',
        'last_name': 'Busakwe',
        'id_number': '7004260722084',
        'dob': '1970-04-26',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000014',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Sarah',
        'last_name': 'Swarts',
        'id_number': '9803181157080',
        'dob': '1998-03-18',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000015',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Anna',
        'last_name': 'Abrahams',
        'id_number': '9607021303089',
        'dob': '1996-07-02',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000016',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Abraham',
        'last_name': 'Siff',
        'id_number': '6305035219085',
        'dob': '1963-05-03',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000020',
        'plan_code': 'RMA3SM1864R10K',
        'main_cover': 10000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Piet',
        'last_name': 'Louw',
        'id_number': '6708065495089',
        'dob': '1967-08-06',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000022',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Lizelle',
        'last_name': 'Hendriks',
        'id_number': '8308120113085',
        'dob': '1983-08-12',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000035',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Marshall',
        'last_name': 'Greeff',
        'id_number': '0701256144083',
        'dob': '2007-01-25',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000038',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Anna-Marie',
        'last_name': 'Osch',
        'id_number': '8301270301082',
        'dob': '1983-01-27',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000041',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Anna-Marie',
        'last_name': 'Servon',
        'id_number': '8812010430080',
        'dob': '1988-12-01',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000042',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Lizelle',
        'last_name': 'Hendriks',
        'id_number': '8308120113085',
        'dob': '1983-08-12',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000045',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Neville',
        'last_name': 'Prins',
        'id_number': '7406085208082',
        'dob': '1974-06-08',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000046',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Tryntjie',
        'last_name': 'Isak',
        'id_number': '6808080097082',
        'dob': '1968-08-08',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000047',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Justin',
        'last_name': 'George',
        'id_number': '9002056047084',
        'dob': '1990-02-05',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000049',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Anthea Nancy',
        'last_name': 'Hendriks',
        'id_number': '9110080440082',
        'dob': '1991-10-08',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000050',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Kebitseng Martha',
        'last_name': 'Moitse',
        'id_number': '7110120322086',
        'dob': '1971-10-12',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000051',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Sam',
        'last_name': 'Busak',
        'id_number': '7112095640088',
        'dob': '1971-12-09',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000053',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Peter',
        'last_name': 'Witbooi',
        'id_number': '7707255169016',
        'dob': '1977-07-25',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000056',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Ronel',
        'last_name': 'De Bruin',
        'id_number': '8911010175081',
        'dob': '1989-11-01',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000059',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Rabie Robert',
        'last_name': 'Phete',
        'id_number': '7112045606080',
        'dob': '1971-12-04',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000065',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Ronel Rolene',
        'last_name': 'Springbok',
        'id_number': '8702130201083',
        'dob': '1987-02-13',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000067',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Lena',
        'last_name': 'Lena',
        'id_number': '6406200801085',
        'dob': '1964-06-20',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000073',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Klaas',
        'last_name': 'Andreas',
        'id_number': '7212155858081',
        'dob': '1972-12-15',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000074',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Andy William',
        'last_name': 'Beukes',
        'id_number': '7512165234086',
        'dob': '1975-12-16',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000076',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Klaas',
        'last_name': 'Andreas',
        'id_number': '7212155858081',
        'dob': '1972-12-15',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000085',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Abraham',
        'last_name': 'Cloete',
        'id_number': '7903305194084',
        'dob': '1979-03-30',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000089',
        'plan_code': 'RMA3SM6574R10K',
        'main_cover': 10000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Siena',
        'last_name': 'Mangate',
        'id_number': '6008220664087',
        'dob': '1960-08-22',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000091',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Andre',
        'last_name': 'Lang',
        'id_number': '9812035558088',
        'dob': '1998-12-03',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000094',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Jacobs',
        'last_name': 'Jacobs',
        'id_number': '9101210346083',
        'dob': '1991-01-21',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000095',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Servan',
        'last_name': 'Servan',
        'id_number': '8812010430080',
        'dob': '1988-12-01',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000096',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Papier',
        'last_name': 'Papier',
        'id_number': '9107115281085',
        'dob': '1991-07-11',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000100',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Bosman',
        'last_name': 'Bosman',
        'id_number': '6510285832087',
        'dob': '1965-10-28',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000101',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Adolf',
        'last_name': 'Adolf',
        'id_number': '6201255790089',
        'dob': '1962-01-25',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000104',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Paulsen',
        'last_name': 'Paulsen',
        'id_number': '6301160002081',
        'dob': '1963-01-16',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000105',
        'plan_code': 'RMA3SM1864R10K',
        'main_cover': 10000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Paulsen',
        'last_name': 'Paulsen',
        'id_number': '8004030217081',
        'dob': '1980-04-03',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000108',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Isaks',
        'last_name': 'Isaks',
        'id_number': '6808080097082',
        'dob': '1968-08-08',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000111',
        'plan_code': 'RMA3FAM6574R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Roos',
        'last_name': 'Roos',
        'id_number': '6105070260089',
        'dob': '1961-05-07',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000113',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Cloete',
        'last_name': 'Cloete',
        'id_number': '9803230431080',
        'dob': '1998-03-23',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000116',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Scheepers',
        'last_name': 'Scheepers',
        'id_number': '9307175069087',
        'dob': '1993-07-17',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000118',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Stuurman',
        'last_name': 'Stuurman',
        'id_number': '6312295660081',
        'dob': '1963-12-29',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000119',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Jansen',
        'last_name': 'Jansen',
        'id_number': '8111175119087',
        'dob': '1981-11-17',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000121',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Scheepers',
        'last_name': 'Scheepers',
        'id_number': '9707125332081',
        'dob': '1997-07-12',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000122',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Kroon',
        'last_name': 'Kroon',
        'id_number': '6704255773088',
        'dob': '1967-04-25',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000123',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Martha',
        'last_name': 'Minnies',
        'id_number': '7501041365081',
        'dob': '1975-01-04',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000124',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Olyn',
        'last_name': 'Olyn',
        'id_number': '0608180979080',
        'dob': '2006-08-18',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000125',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Swartz',
        'last_name': 'Swartz',
        'id_number': '0001085516084',
        'dob': '2000-01-08',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000126',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Dyushu',
        'last_name': 'Dyushu',
        'id_number': '7302095617083',
        'dob': '1973-02-09',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000127',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Andreas',
        'last_name': 'Andreas',
        'id_number': '7605205166084',
        'dob': '1976-05-20',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000131',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Olyn',
        'last_name': 'Olyn',
        'id_number': '7511295705080',
        'dob': '1975-11-29',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000132',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Vister',
        'last_name': 'Vister',
        'id_number': '2080205938086',
        'dob': '2002-08-02',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000133',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Matlhare',
        'last_name': 'Matlhare',
        'id_number': '6707160434084',
        'dob': '1967-07-16',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000134',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Buffel',
        'last_name': 'Buffel',
        'id_number': '8001045187085',
        'dob': '1980-01-04',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000135',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Vister',
        'last_name': 'Vister',
        'id_number': '9801170974085',
        'dob': '1998-01-17',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000136',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Olyn',
        'last_name': 'Olyn',
        'id_number': '0003266058084',
        'dob': '2000-03-26',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000193',
        'plan_code': 'RMA3FAM6574R30K',
        'main_cover': 30000,
        'start_date': '2026-09-01',
        'cover_date': '2027-01-01',
        'first_name': 'Frankline',
        'last_name': 'Van Wyk',
        'id_number': '6107075167087',
        'dob': '1961-07-07',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': ('Anna', 'Magrietha', '7109240201089', '1971-09-24', 'Female'),
        'children': (('Shelby', 'Van Wyk', '1705090515084', '2017-05-09', 'Female'), ('Enzo', 'Bok', '2104096395080', '2021-04-09', 'Male')),
        'extended': (('Elrico', 'Van Wyk', '9303266115087', '1993-03-26', 'Male', 30000), ('Sushmita', 'Van Wyk', '9509301117082', '1995-09-30', 'Female', 30000)),
    },
    {
        'policy_number': 'DV000048',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Andrew',
        'last_name': 'Abrahams',
        'id_number': '9408116251087',
        'dob': '1994-08-11',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000061',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Hendrik',
        'last_name': 'Titus',
        'id_number': '7510055053087',
        'dob': '1975-10-05',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000066',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Denzel',
        'last_name': 'Bosman',
        'id_number': '8804095407083',
        'dob': '1988-04-09',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000069',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Julien',
        'last_name': 'Micheal',
        'id_number': '8105160206081',
        'dob': '1981-05-16',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000083',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Gedion',
        'last_name': 'Rooi',
        'id_number': '8105155050087',
        'dob': '1981-05-15',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000087',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Natasha',
        'last_name': 'Andreas',
        'id_number': '8311150206087',
        'dob': '1983-11-15',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DV000109',
        'plan_code': 'RMA3SM6574R20K',
        'main_cover': 20000,
        'start_date': '2026-08-01',
        'cover_date': '2027-01-01',
        'first_name': 'Bosman',
        'last_name': 'Bosman',
        'id_number': '5008150161089',
        'dob': '1950-08-15',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC001',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Andries',
        'last_name': 'Van Wyk',
        'id_number': '7608235594085',
        'dob': '1976-08-23',
        'gender': 'Male',
        'phone': '0826958670',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC002',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Roos',
        'last_name': 'Foster',
        'id_number': '7802160945087',
        'dob': '1978-02-16',
        'gender': 'Female',
        'phone': '0661386394',
        'city': 'Richmond',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC003',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Roos',
        'last_name': 'Foster',
        'id_number': '7802160945087',
        'dob': '1978-02-16',
        'gender': 'Female',
        'phone': '0644797361',
        'city': 'Richmond',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC004',
        'plan_code': 'RMA3SM1864R35K',
        'main_cover': 35000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Mary',
        'last_name': 'Titus',
        'id_number': '8902230287087',
        'dob': '1989-02-23',
        'gender': 'Female',
        'phone': '0641093839',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC005',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Dirk',
        'last_name': 'Oliphant',
        'id_number': '6802126375081',
        'dob': '1968-02-12',
        'gender': 'Male',
        'phone': '0719898654',
        'city': 'Richmond',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC006',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Eva',
        'last_name': 'Baartman',
        'id_number': '8402240243089',
        'dob': '1984-02-24',
        'gender': 'Female',
        'phone': '0748801530',
        'city': 'Douglas',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC007',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Sarah',
        'last_name': 'Swarts',
        'id_number': '9803181157080',
        'dob': '1998-03-18',
        'gender': 'Female',
        'phone': '0615532641',
        'city': 'Douglas',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC008',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Willem',
        'last_name': 'Vis',
        'id_number': '7810045252082',
        'dob': '1978-10-04',
        'gender': 'Male',
        'phone': '0745370914',
        'city': 'Douglas',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (('Sarah', 'Mkontwana', '5104070046086', '1951-04-07', 'Female', 30000),),
    },
    {
        'policy_number': 'DVDEC009',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Christina',
        'last_name': 'Esterhuizen',
        'id_number': '7905050139081',
        'dob': '1979-05-05',
        'gender': 'Female',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (('Dina', 'Smit', '4706300159082', '1947-06-30', 'Female', 15000),),
    },
    {
        'policy_number': 'DVDEC010',
        'plan_code': 'RMA3SM6574R15K',
        'main_cover': 15000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Rachel',
        'last_name': 'Swartz',
        'id_number': '6009050197081',
        'dob': '1960-09-05',
        'gender': 'Female',
        'phone': '0665344428',
        'city': 'Ashkam',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC011',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Jan',
        'last_name': 'Abekornie',
        'id_number': '8704225228088',
        'dob': '1987-04-22',
        'gender': 'Male',
        'phone': '0664635041',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC013',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Marrie',
        'last_name': 'Visser',
        'id_number': '6611020983084',
        'dob': '1966-11-02',
        'gender': 'Female',
        'phone': '0744665673',
        'city': 'Hopetown',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC014',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Piet',
        'last_name': 'Kordom',
        'id_number': '6601115173089',
        'dob': '1966-01-11',
        'gender': 'Male',
        'phone': '0663494437',
        'city': 'Louisvaleweg',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC015',
        'plan_code': 'RMA3SM1864R15K',
        'main_cover': 15000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Nadia',
        'last_name': 'Keet',
        'id_number': '8608100095084',
        'dob': '1986-08-10',
        'gender': 'Female',
        'phone': '0663494437',
        'city': 'Louisvaleweg',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC016',
        'plan_code': 'RMA3MS1864R20K',
        'main_cover': 20000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Christo',
        'last_name': 'Keet',
        'id_number': '8011195160089',
        'dob': '1980-11-19',
        'gender': 'Male',
        'phone': '0663494437',
        'city': 'Louisvaleweg',
        'province': 'Northern Cape',
        'spouse': ('Mariska', 'Kordom', '8712150998088', '1987-12-15', 'Female'),
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC017',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Elmien',
        'last_name': 'Blaauw',
        'id_number': '9506190161080',
        'dob': '1995-06-19',
        'gender': 'Female',
        'phone': '0609612196',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (('Mienna', 'De Wee', '4903190040080', '1949-03-19', 'Female', 30000),),
    },
    {
        'policy_number': 'DVDEC018',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Joseph',
        'last_name': 'Beukes',
        'id_number': '8102046545084',
        'dob': '1981-02-04',
        'gender': 'Male',
        'phone': '0660386627',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC019',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Lorraine',
        'last_name': 'Van Staden',
        'id_number': '7009010657082',
        'dob': '1970-09-01',
        'gender': 'Female',
        'phone': '0731129664',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (('Lya', 'Mahema', '5005050988082', '1950-05-05', 'Female', 25000), ('Johanna', 'Mahema', '5008090276088', '1950-08-09', 'Female', 25000)),
    },
    {
        'policy_number': 'DVDEC020',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Abraham',
        'last_name': 'Carollus',
        'id_number': '6702085118086',
        'dob': '1967-02-08',
        'gender': 'Male',
        'phone': '0826939343',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC021',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Harriet',
        'last_name': 'Eksteen',
        'id_number': '7907120243083',
        'dob': '1979-07-12',
        'gender': 'Female',
        'phone': '0793532621',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC022',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Senita',
        'last_name': 'Bromkamp',
        'id_number': '9007120381088',
        'dob': '1990-07-12',
        'gender': 'Female',
        'phone': '0790791339',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (('Abraham', 'Titus', '4709185164086', '1947-09-18', 'Male', 30000),),
    },
    {
        'policy_number': 'DVDEC023',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Eva',
        'last_name': 'Blaauw',
        'id_number': '6608230157087',
        'dob': '1966-08-23',
        'gender': 'Female',
        'phone': '0634502344',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC024',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Sharon',
        'last_name': 'Bok',
        'id_number': '7505140159089',
        'dob': '1975-05-14',
        'gender': 'Female',
        'phone': '0614788511',
        'city': 'Rietfontein',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC025',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Gerhardus',
        'last_name': 'Morris',
        'id_number': '7103215155081',
        'dob': '1971-03-21',
        'gender': 'Male',
        'phone': '0610060610',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC026',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Annunciata',
        'last_name': 'Majavie',
        'id_number': '6304140042086',
        'dob': '1963-04-14',
        'gender': 'Female',
        'phone': '0814822473',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC027',
        'plan_code': 'RMA3SM1864R50K',
        'main_cover': 50000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Elys',
        'last_name': 'Andreas',
        'id_number': '8710220314088',
        'dob': '1987-10-22',
        'gender': 'Female',
        'phone': '0610060610',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC028',
        'plan_code': 'RMA3SM1864R25K',
        'main_cover': 25000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Jaco',
        'last_name': 'Richards',
        'id_number': '8012115234087',
        'dob': '1980-12-11',
        'gender': 'Male',
        'phone': '0790791339',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC029',
        'plan_code': 'RMA3SM6574R20K',
        'main_cover': 20000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Francina',
        'last_name': 'Booysen',
        'id_number': '5911030158086',
        'dob': '1959-11-03',
        'gender': 'Female',
        'phone': '0790791339',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC030',
        'plan_code': 'RMA3SM1864R40K',
        'main_cover': 40000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Ruben',
        'last_name': 'Farrel',
        'id_number': '7211285098089',
        'dob': '1972-11-28',
        'gender': 'Male',
        'phone': '0790791339',
        'city': 'Upington',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC031',
        'plan_code': 'RMA3SM1864R30K',
        'main_cover': 30000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Sussana',
        'last_name': 'Mienies',
        'id_number': '7409091662086',
        'dob': '1974-09-09',
        'gender': 'Female',
        'phone': '0630154045',
        'city': '',
        'province': 'Northern Cape',
        'spouse': None,
        'children': (),
        'extended': (),
    },
    {
        'policy_number': 'DVDEC032',
        'plan_code': 'RMA3SM1864R20K',
        'main_cover': 20000,
        'start_date': '2027-01-01',
        'cover_date': '2027-01-01',
        'first_name': 'Bradwille',
        'last_name': 'Grensville',
        'id_number': '9101255109081',
        'dob': '1991-01-25',
        'gender': 'Male',
        'phone': '',
        'city': '',
        'province': '',
        'spouse': None,
        'children': (),
        'extended': (('Koba', 'Van Wyk', '5611130832081', '1956-11-13', 'Female', 20000), ('Ragel', 'Saxton', '5008160050082', '1950-08-16', 'Female', 20000), ('Mietjie', 'Matthews', '6109100204083', '1961-09-10', 'Female', 20000), ('Lya', 'Kruger', '6210130305088', '1962-10-13', 'Female', 20000), ('Prins', 'Grensville', '5001075021082', '1950-01-07', 'Male', 20000), ('Christien', 'Grensville', '5411300210089', '1954-11-30', 'Female', 20000)),
    },
)


class Command(BaseCommand):
    help = 'Import the verified 127 RMA3 policies (145 insured lives) into the Dela Vida scheme.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            default='Dela Vida',
            help='Scheme name substring to target (default: "Dela Vida").',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes. Omit for a rolled-back dry-run preview.',
        )

    def handle(self, *args, **options):
        scheme_query = (options['scheme'] or '').strip()
        apply = bool(options['apply'])
        scheme = _resolve_scheme(scheme_query)

        mode = 'APPLY' if apply else 'DRY-RUN'
        branch_name = scheme.branch.name if scheme.branch_id else 'None'
        self.stdout.write(
            self.style.NOTICE(
                f'=== Dela Vida RMA3 Policy Import ({mode}) | '
                f'Scheme: {scheme.name} (id={scheme.pk}, branch={branch_name}) ==='
            )
        )

        # Pre-check that none of these policy numbers belong to a DIFFERENT scheme.
        all_pol_nos = [row['policy_number'] for row in DELA_VIDA_POLICIES]
        conflicts = list(
            Policy.objects.select_related('scheme')
            .filter(policy_number__in=all_pol_nos)
            .exclude(scheme=scheme)
        )
        if conflicts:
            sample = ', '.join(
                f'{c.policy_number} (scheme={c.scheme.name if c.scheme_id else None})'
                for c in conflicts[:10]
            )
            raise CommandError(
                f'{len(conflicts)} policy number(s) already exist on another scheme: {sample}'
            )

        plan_cache: dict[str, Plan] = {}
        pulled_plans: list[str] = []
        created_policies = 0
        updated_policies = 0
        created_deps = 0
        updated_deps = 0
        plan_counts: Counter[str] = Counter()
        extended_summary: list[tuple[str, str, int | None, Decimal, Decimal, Decimal, Decimal]] = []

        tot_base_uw = Decimal('0.00')
        tot_base_ws = Decimal('0.00')
        tot_base_ret = Decimal('0.00')
        tot_ext_uw = Decimal('0.00')
        tot_ext_ws = Decimal('0.00')
        tot_ext_ret = Decimal('0.00')
        tot_spouses = 0
        tot_children = 0
        tot_extended = 0

        with transaction.atomic():
            for entry in DELA_VIDA_POLICIES:
                pol_no = entry['policy_number']
                plan_code = entry['plan_code']
                main_cover = _to_money(entry['main_cover'])
                start_dt = date.fromisoformat(entry['start_date'])
                cover_dt = date.fromisoformat(entry['cover_date'])
                dob_dt = date.fromisoformat(entry['dob'])
                needs_ext = bool(entry['extended'])

                plan, pulled = _resolve_rma3_plan(
                    scheme, plan_code, plan_cache, needs_extended=needs_ext
                )
                if pulled:
                    pulled_plans.append(f'{plan_code} ({plan.name})')

                existing_policy = _find_existing_policy(scheme, pol_no)
                if existing_policy and existing_policy.member_id:
                    member = existing_policy.member
                else:
                    member = Member()

                member.first_name = entry['first_name']
                member.last_name = entry['last_name']
                member.id_number = entry['id_number']
                member.date_of_birth = dob_dt
                member.gender = entry['gender']
                if entry['phone']:
                    member.phone_number = entry['phone']
                elif not member.pk:
                    member.phone_number = ''
                if entry['city']:
                    member.physical_address_city = entry['city']
                if entry['province']:
                    member.physical_address_line_2 = entry['province']

                spouse = entry['spouse']
                if spouse:
                    sp_fn, sp_ln, sp_id, sp_dob, sp_gender = spouse
                    member.spouse_first_name = sp_fn
                    member.spouse_last_name = sp_ln
                    member.spouse_id_number = sp_id
                    member.spouse_date_of_birth = date.fromisoformat(sp_dob)
                    member.spouse_gender = sp_gender
                    tot_spouses += 1
                member.save()

                if existing_policy:
                    policy = existing_policy
                    updated_policies += 1
                else:
                    policy = Policy(
                        member=member,
                        scheme=scheme,
                        policy_number=pol_no,
                        payment_method='EFT',
                    )
                    created_policies += 1

                policy.member = member
                policy.scheme = scheme
                policy.plan = plan
                policy.membership_number = pol_no
                policy.unique_policy_number = pol_no
                policy.base_policy_number = Policy.extract_base_policy_number(pol_no)
                policy.status = 'active'
                policy.is_complete = True
                policy.start_date = start_dt
                policy.inception_date = start_dt
                policy.cover_date = cover_dt
                policy.cover_amount = main_cover
                policy.save()

                # Children (statutory cover, R0.00 add-on premium)
                for ch_fn, ch_ln, ch_id, ch_dob, ch_gender in entry['children']:
                    ch_dob_dt = date.fromisoformat(ch_dob)
                    ch_age = calculate_age(ch_dob_dt)
                    stat_cover, _label = get_statutory_child_cover(main_cover, ch_age)
                    ch_cover = stat_cover if stat_cover is not None else main_cover
                    dep = _find_existing_dependent(policy, 'Child', ch_fn, ch_ln, ch_id)
                    if dep is None:
                        dep = Dependent(policy=policy, relationship='Child')
                        created_deps += 1
                    else:
                        updated_deps += 1
                    dep.first_name = ch_fn
                    dep.last_name = ch_ln
                    dep.id_number = ch_id
                    dep.date_of_birth = ch_dob_dt
                    dep.gender = ch_gender
                    dep.cover_amount = ch_cover
                    dep.premium_amount = Decimal('0.00')
                    dep.save()
                    tot_children += 1

                # Extended Family (priced via RMA3 extended tiers)
                for ex_fn, ex_ln, ex_id, ex_dob, ex_gender, ex_cov_int in entry['extended']:
                    ex_dob_dt = date.fromisoformat(ex_dob)
                    ex_age = calculate_age(ex_dob_dt)
                    ex_cov = _to_money(ex_cov_int)
                    tier_info = resolve_dependent_tier(
                        plan, 'Extended Family', ex_age, selected_cover=ex_cov
                    )
                    uw_ext, ws_ext = _lookup_rma3_extended_rates(ex_age, ex_cov)
                    if tier_info.get('matched_tier') is not None and not tier_info.get('out_of_age_range'):
                        ex_prem = _to_money(tier_info['premium_amount'])
                    else:
                        ex_prem = ws_ext

                    dep = _find_existing_dependent(policy, 'Extended Family', ex_fn, ex_ln, ex_id)
                    if dep is None:
                        dep = Dependent(policy=policy, relationship='Extended Family')
                        created_deps += 1
                    else:
                        updated_deps += 1
                    dep.first_name = ex_fn
                    dep.last_name = ex_ln
                    dep.id_number = ex_id
                    dep.date_of_birth = ex_dob_dt
                    dep.gender = ex_gender
                    dep.cover_amount = ex_cov
                    dep.premium_amount = ex_prem
                    dep.save()

                    tot_extended += 1
                    tot_ext_uw += uw_ext
                    tot_ext_ws += ws_ext
                    tot_ext_ret += ex_prem
                    extended_summary.append(
                        (pol_no, f'{ex_fn} {ex_ln}', ex_age, ex_cov, ex_prem, uw_ext, ws_ext)
                    )

                pricing = recalculate_policy_pricing(policy, save=True)
                plan_counts[plan_code] += 1
                tot_base_uw += _to_money(plan.main_uw_premium or 0)
                tot_base_ws += _to_money(plan.effective_wholesale_rate or 0)
                tot_base_ret += _to_money(pricing['base_premium'])

            if not apply:
                transaction.set_rollback(True)

        total_policies = len(DELA_VIDA_POLICIES)
        total_lives = total_policies + tot_spouses + tot_children + tot_extended

        self.stdout.write(
            f'Policies: created={created_policies}, updated={updated_policies}, total={total_policies}'
        )
        self.stdout.write(
            f'Dependents: created={created_deps}, updated={updated_deps} '
            f'(Children={tot_children}, Extended={tot_extended})'
        )
        self.stdout.write(
            f'Insured lives: {total_lives} '
            f'({total_policies} Main, {tot_spouses} Spouses, {tot_children} Children, {tot_extended} Extended)'
        )
        if pulled_plans:
            self.stdout.write(f'Pulled missing plans ({len(pulled_plans)}): ' + ', '.join(pulled_plans))

        self.stdout.write('\nPlan breakdown:')
        for code in sorted(plan_counts):
            p = plan_cache[code]
            self.stdout.write(
                f'  {plan_counts[code]:3d} x {code:<16} | {p.name:<40} | '
                f'UW R{_to_money(p.main_uw_premium):>7} | WS R{_to_money(p.effective_wholesale_rate):>7} | '
                f'Retail R{_to_money(p.effective_retail_rate):>7}'
            )

        self.stdout.write(f'\nExtended Family add-ons ({len(extended_summary)}):')
        for pol_no, full_name, age, cov, prem, uw_e, ws_e in extended_summary:
            self.stdout.write(
                f'  {pol_no:<9} | {full_name:<22} | age={str(age):>2} | '
                f'Cover R{cov:>9} | UW R{uw_e:>7} | WS R{ws_e:>7} | Add-on R{prem:>7}'
            )

        self.stdout.write('\nMonthly Totals (Active Dela Vida Import):')
        self.stdout.write(
            f'  Base:     UW R{tot_base_uw:>10.2f} | WS R{tot_base_ws:>10.2f} | Retail R{tot_base_ret:>10.2f}'
        )
        self.stdout.write(
            f'  Extended: UW R{tot_ext_uw:>10.2f} | WS R{tot_ext_ws:>10.2f} | Retail R{tot_ext_ret:>10.2f}'
        )
        self.stdout.write(
            f'  TOTAL:    UW R{(tot_base_uw + tot_ext_uw):>10.2f} | '
            f'WS R{(tot_base_ws + tot_ext_ws):>10.2f} | '
            f'Retail R{(tot_base_ret + tot_ext_ret):>10.2f}'
        )

        if apply:
            self.stdout.write(
                self.style.SUCCESS(
                    f'\nAPPLIED: {total_policies} policies ({total_lives} insured lives) saved to "{scheme.name}".'
                )
            )
        else:
            self.stdout.write(
                self.style.WARNING(
                    '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
                )
            )
