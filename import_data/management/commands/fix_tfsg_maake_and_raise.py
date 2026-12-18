"""
Django management command to fix the remaining 10 special policies in TFSG:
  1. Assign R15 000 Clientele plans to the 8 blank-plan policies in Maake.
  2. Split the 2 Old Mutual R60 000 policies in Raise Up Cover (2.PH00165, 3.PH00108)
     into 2 x R30 000 Clientele Single Member policies each (2.PH00165 + 2.PH00165-1,
     3.PH00108 + 3.PH00108-1), and remove the unused Old Mutual fallback plan.

Usage (dry-run by default):
  python manage.py fix_tfsg_maake_and_raise
  python manage.py fix_tfsg_maake_and_raise --apply
"""

from __future__ import annotations

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from branches.models import Branch
from import_data.services_tfsg_import import _build_master_plan_index
from members.models import Member, Policy
from members.services_policy_pricing import (
    attach_prefetched_plan_tiers,
    calculate_age,
    plan_includes_extended_members,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from schemes.models import Plan, Scheme
from schemes.services_plan_catalog import pull_plan_from_code
from utils.easypay import generate_easypay_number_for_policy

MAAKE_PLAN_FIXES: list[tuple[str, str, str]] = [
    ('MSFC-2025-115', 'CNT MEMBER + 9 PLAN - (18 - 64) - R15 000', 'CNTM91864R15K'),
    ('MSFC-2025-121', 'CNT MEMBER + 6 PLAN - (18 - 64) - R15 000', 'CNTM61864R15K'),
    ('MSFC-2025-126', 'CNT MEMBER + 9 PLAN - (18 - 64) - R15 000', 'CNTM91864R15K'),
    ('MSFC-2025-127', 'CNT MEMBER + 9 PLAN - (18 - 64) - R15 000', 'CNTM91864R15K'),
    ('MSFC-2025-128', 'CNT SINGLE MEMBER - (18 - 64) - R15 000', 'CNTSM1864R15K'),
    ('MSFC-2025-129', 'CNT MEMBER + 9 PLAN - (18 - 64) - R15 000', 'CNTM91864R15K'),
    ('MSFC-2025-130', 'CNT MEMBER + 6 PLAN - (18 - 64) - R15 000', 'CNTM61864R15K'),
    ('MSFC-2025-131', 'CNT MEMBER + 13 PLAN - (18 - 64) - R15 000', 'CNTM131864R15K'),
]

RAISE_SPLIT_POLICIES: tuple[str, ...] = ('2.PH00165', '3.PH00108')
RAISE_TARGET_PLAN_NAME = 'CNT SINGLE MEMBER - (18 - 64) - R30 000'
RAISE_TARGET_PLAN_CODE = 'CNTSM1864R30K'
OM_FALLBACK_PLAN_NAME = 'OM SINGLE MEMBER - (18 - 64) - R60 000'


def _find_scheme_policy(scheme: Scheme, pol_no: str) -> Policy | None:
    return (
        Policy.objects.select_related('member', 'plan', 'scheme')
        .prefetch_related('dependents')
        .filter(scheme=scheme)
        .filter(Q(membership_number__iexact=pol_no) | Q(policy_number__iexact=pol_no))
        .order_by('id')
        .first()
    )


def _resolve_scheme_plan(
    scheme: Scheme,
    plan_name: str,
    plan_code: str,
    master_by_code: dict[str, Plan],
    master_by_name: dict[str, Plan],
    *,
    apply: bool,
) -> tuple[Plan | None, str]:
    """Return (Plan_or_master_preview, status_label) for a scheme."""
    existing = (
        Plan.objects.filter(scheme=scheme)
        .filter(Q(name__iexact=plan_name) | Q(template_code__iexact=plan_code))
        .order_by('id')
        .first()
    )
    if existing is not None:
        return existing, 'EXISTING_SCHEME_PLAN'

    master = master_by_code.get(plan_code.upper()) or master_by_name.get(plan_name.lower())
    if master is None:
        raise CommandError(
            f'Could not find plan "{plan_name}" ({plan_code}) on scheme "{scheme.name}" '
            f'or in "{scheme.branch.name}" Master Templates.'
        )

    if not apply:
        return master, 'WOULD_PULL_FROM_MASTER'

    try:
        pulled = pull_plan_from_code(
            master.template_code or plan_code,
            scheme,
            master_plan_id=master.pk,
            name=plan_name or master.name,
        )
    except ValidationError as exc:
        raise CommandError(f'Failed pulling {plan_code} into {scheme.name}: {exc}') from exc
    return pulled, 'PULLED_FROM_MASTER'


def _clone_member(src: Member) -> Member:
    return Member.objects.create(
        title=src.title,
        first_name=src.first_name,
        last_name=src.last_name,
        id_number=src.id_number,
        passport_number=src.passport_number,
        gender=src.gender,
        date_of_birth=src.date_of_birth,
        phone_number=src.phone_number or '0000000000',
        whatsapp_number=src.whatsapp_number,
        email=src.email,
        marital_status=src.marital_status,
        nationality=src.nationality,
        country_of_birth=src.country_of_birth,
        country_of_residence=src.country_of_residence,
        physical_address_line_1=src.physical_address_line_1,
        physical_address_line_2=src.physical_address_line_2,
        physical_address_city=src.physical_address_city,
        physical_address_postal_code=src.physical_address_postal_code,
    )


class Command(BaseCommand):
    help = 'Fix the 8 Maake blank-plan policies (R15k) and split the 2 Raise Up Cover R60k OM policies into 2xR30k Clientele.'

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

        maake_scheme = Scheme.objects.filter(branch=branch, name__iexact='Maake').first()
        if not maake_scheme:
            raise CommandError(f'Scheme "Maake" not found under branch "{branch.name}".')

        raise_scheme = Scheme.objects.filter(branch=branch, name__iexact='Raise Up Cover').first()
        if not raise_scheme:
            raise CommandError(f'Scheme "Raise Up Cover" not found under branch "{branch.name}".')

        master_by_code, master_by_name = _build_master_plan_index(branch)
        mode = 'APPLIED' if apply else 'DRY_RUN'
        now_ts = timezone.now()

        maake_updated = 0
        raise_bases_updated = 0
        raise_subs_created = 0
        raise_subs_updated = 0
        om_plan_deleted = False

        self.stdout.write(f'Running fix_tfsg_maake_and_raise ({mode}) on branch "{branch.name}" ...')

        def _execute():
            nonlocal maake_updated, raise_bases_updated, raise_subs_created, raise_subs_updated, om_plan_deleted

            # 1. Maake: 8 blank-plan policies
            maake_plan_cache: dict[str, Plan] = {}
            for pol_no, plan_name, plan_code in MAAKE_PLAN_FIXES:
                policy = _find_scheme_policy(maake_scheme, pol_no)
                if policy is None:
                    raise CommandError(f'Maake policy "{pol_no}" not found in DB.')

                if plan_code in maake_plan_cache:
                    plan, plan_status = maake_plan_cache[plan_code], 'CACHED'
                else:
                    plan, plan_status = _resolve_scheme_plan(
                        maake_scheme,
                        plan_name,
                        plan_code,
                        master_by_code,
                        master_by_name,
                        apply=apply,
                    )
                    if plan is not None:
                        attach_prefetched_plan_tiers([plan])
                        maake_plan_cache[plan_code] = plan

                cur_plan_label = policy.plan.name if policy.plan_id else '(BLANK)'
                self.stdout.write(
                    f'  [Maake] {pol_no}: {cur_plan_label} -> {plan_name} ({plan_code}) [{plan_status}]'
                )
                maake_updated += 1

                if apply and plan is not None:
                    policy.plan = plan
                    policy.cover_amount = plan.main_cover
                    policy.premium_amount = plan.premium
                    policy.updated_at = now_ts
                    policy.save(update_fields=['plan', 'cover_amount', 'premium_amount', 'updated_at'])

                    for dep in policy.dependents.all():
                        dep_rel = 'Child' if (dep.relationship or '').strip().lower() == 'child' else 'Extended Family'
                        dep_cover = Decimal('0.00')
                        dep_prem = Decimal('0.00')
                        tier_info = resolve_dependent_tier(plan, dep_rel, calculate_age(dep.date_of_birth))
                        if (
                            tier_info.get('matched_tier')
                            or (dep_rel == 'Child' and not tier_info.get('out_of_age_range'))
                            or (
                                dep_rel == 'Extended Family'
                                and plan_includes_extended_members(plan)
                                and not tier_info.get('out_of_age_range')
                            )
                        ):
                            dep_cover = tier_info['cover_amount']
                            dep_prem = tier_info['premium_amount']
                        dep.cover_amount = dep_cover
                        dep.premium_amount = dep_prem
                        dep.save(update_fields=['cover_amount', 'premium_amount'])

                    recalculate_policy_pricing(policy, save=True)

            # 2. Raise Up Cover: Split 2 x R60,000 Old Mutual policies into 2 x R30,000 Clientele Single Member
            raise_plan, raise_plan_status = _resolve_scheme_plan(
                raise_scheme,
                RAISE_TARGET_PLAN_NAME,
                RAISE_TARGET_PLAN_CODE,
                master_by_code,
                master_by_name,
                apply=apply,
            )
            if raise_plan is not None:
                attach_prefetched_plan_tiers([raise_plan])

            for base_pol_no in RAISE_SPLIT_POLICIES:
                base_policy = _find_scheme_policy(raise_scheme, base_pol_no)
                if base_policy is None:
                    raise CommandError(f'Raise Up Cover policy "{base_pol_no}" not found in DB.')

                sub_pol_no = f'{base_pol_no}-1'
                sub_policy = _find_scheme_policy(raise_scheme, sub_pol_no)
                sub_action = 'UPDATE_EXISTING' if sub_policy is not None else 'CREATE_LINKED_SUB'
                cur_raise_plan = base_policy.plan.name if base_policy.plan_id else '(BLANK)'

                self.stdout.write(
                    f'  [Raise] {base_pol_no} ({base_policy.member.first_name} {base_policy.member.last_name}): '
                    f'{cur_raise_plan} -> 2x {RAISE_TARGET_PLAN_NAME} ({base_pol_no} + {sub_pol_no}) '
                    f'[{raise_plan_status}, {sub_action}]'
                )
                raise_bases_updated += 1
                if sub_policy is None:
                    raise_subs_created += 1
                else:
                    raise_subs_updated += 1

                if apply and raise_plan is not None:
                    base_note = (
                        f'Split from R60,000 Old Mutual into 2 x R30,000 Clientele Single Member '
                        f'(paired with {sub_pol_no}).'
                    )
                    base_policy.plan = raise_plan
                    base_policy.base_policy_number = base_pol_no
                    base_policy.cover_amount = raise_plan.main_cover
                    base_policy.premium_amount = raise_plan.premium
                    base_policy.servicing_notes = base_note
                    base_policy.updated_at = now_ts
                    base_policy.save(
                        update_fields=[
                            'plan',
                            'base_policy_number',
                            'cover_amount',
                            'premium_amount',
                            'servicing_notes',
                            'updated_at',
                        ]
                    )
                    recalculate_policy_pricing(base_policy, save=True)

                    sub_note = (
                        f'Split from R60,000 Old Mutual into 2 x R30,000 Clientele Single Member '
                        f'(linked to {base_pol_no}).'
                    )
                    if sub_policy is None:
                        cloned_member = _clone_member(base_policy.member)
                        sub_policy = Policy.objects.create(
                            member=cloned_member,
                            scheme=raise_scheme,
                            plan=raise_plan,
                            policy_number=sub_pol_no,
                            membership_number=sub_pol_no,
                            unique_policy_number=sub_pol_no,
                            base_policy_number=base_pol_no,
                            parent_policy=base_policy,
                            member_branch=base_policy.member_branch,
                            servicing_notes=sub_note,
                            status=base_policy.status,
                            payment_method=base_policy.payment_method or 'EFT',
                            eft_agreed=True,
                            inception_date=base_policy.inception_date,
                            start_date=base_policy.start_date or base_policy.inception_date,
                            cover_date=base_policy.cover_date,
                            cover_amount=raise_plan.main_cover,
                            premium_amount=raise_plan.premium,
                            is_complete=True,
                            created_at=now_ts,
                            updated_at=now_ts,
                        )
                        sub_policy.uw_membership_number = f'RAI-{sub_policy.pk:06d}'
                        ep_num = generate_easypay_number_for_policy(sub_policy)
                        upd_fields = ['uw_membership_number']
                        if ep_num:
                            sub_policy.easypay_number = ep_num
                            upd_fields.append('easypay_number')
                        sub_policy.save(update_fields=upd_fields)
                        recalculate_policy_pricing(sub_policy, save=True)
                    else:
                        sub_policy.plan = raise_plan
                        sub_policy.parent_policy = base_policy
                        sub_policy.base_policy_number = base_pol_no
                        sub_policy.cover_amount = raise_plan.main_cover
                        sub_policy.premium_amount = raise_plan.premium
                        sub_policy.servicing_notes = sub_note
                        sub_policy.updated_at = now_ts
                        sub_policy.save(
                            update_fields=[
                                'plan',
                                'parent_policy',
                                'base_policy_number',
                                'cover_amount',
                                'premium_amount',
                                'servicing_notes',
                                'updated_at',
                            ]
                        )
                        recalculate_policy_pricing(sub_policy, save=True)

            # 3. Clean up unused OM fallback plan on Raise Up Cover
            om_plan = Plan.objects.filter(scheme=raise_scheme, name__iexact=OM_FALLBACK_PLAN_NAME).first()
            if om_plan is not None:
                if apply:
                    if Policy.objects.filter(plan=om_plan).count() == 0:
                        om_plan.delete()
                        om_plan_deleted = True
                else:
                    om_plan_deleted = True

        if apply:
            with transaction.atomic():
                _execute()
        else:
            _execute()

        self.stdout.write(self.style.SUCCESS(f'fix_tfsg_maake_and_raise finished ({mode})'))
        self.stdout.write(f'  Maake policies updated      : {maake_updated}')
        self.stdout.write(f'  Raise base policies updated : {raise_bases_updated}')
        self.stdout.write(
            f'  Raise -1 sub-policies       : create={raise_subs_created}, update={raise_subs_updated}'
        )
        self.stdout.write(
            f'  Unused OM fallback plan     : {"deleted" if (apply and om_plan_deleted) else ("would delete" if om_plan_deleted else "not present")}'
        )
