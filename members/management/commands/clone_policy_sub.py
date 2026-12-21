"""
Django management command to clone an existing policy into a linked sub-policy
(e.g. SFSF0000237361 -> SFSF0000237361-1) on a specified Clientele plan group & cover,
automatically matching the Main Member's age band and repairing the base policy's
cover/premium from its assigned plan.

Usage (dry-run by default):
  python manage.py clone_policy_sub --policy SFSF0000237361 --cover 20000 --plan-group FAMILY
  python manage.py clone_policy_sub --policy SFSF0000237361 --cover 20000 --plan-group FAMILY --apply
"""

from __future__ import annotations

from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from import_data.management.commands.fix_tfsg_audit_issues import (
    CLIENTELE_GROUP_SPECS,
    _build_clientele_plan_spec,
    _sync_dependent_pricing,
)
from import_data.management.commands.fix_tfsg_maake_and_raise import _resolve_scheme_plan
from import_data.services_tfsg_import import _build_master_plan_index
from members.models import Beneficiary, Dependent, Member, Policy
from members.services_policy_pricing import calculate_age, recalculate_policy_pricing
from schemes.models import Scheme
from utils.easypay import generate_easypay_number_for_policy


def _find_policy(scheme: Scheme, pol_no: str) -> Policy | None:
    return (
        Policy.objects.select_related('member', 'plan', 'scheme', 'scheme__branch')
        .prefetch_related('dependents', 'beneficiaries')
        .filter(scheme=scheme)
        .filter(
            Q(policy_number__iexact=pol_no)
            | Q(membership_number__iexact=pol_no)
            | Q(unique_policy_number__iexact=pol_no)
        )
        .order_by('id')
        .first()
    )


def _clone_full_member(src: Member, include_spouse: bool = True) -> Member:
    kwargs = dict(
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
    if include_spouse:
        kwargs.update(
            spouse_first_name=src.spouse_first_name,
            spouse_last_name=src.spouse_last_name,
            spouse_id_number=src.spouse_id_number,
            spouse_date_of_birth=src.spouse_date_of_birth,
            spouse_gender=src.spouse_gender,
            spouse_phone_number=src.spouse_phone_number,
            spouse_email=src.spouse_email,
            spouse_passport_number=src.spouse_passport_number,
            spouse_nationality=src.spouse_nationality,
            spouse_country_of_birth=src.spouse_country_of_birth,
            spouse_country_of_residence=src.spouse_country_of_residence,
        )
    else:
        kwargs.update(
            spouse_first_name='',
            spouse_last_name='',
            spouse_id_number=None,
            spouse_date_of_birth=None,
            spouse_gender='',
            spouse_phone_number='',
            spouse_email='',
            spouse_passport_number=None,
            spouse_nationality=None,
            spouse_country_of_birth=None,
            spouse_country_of_residence=None,
        )
    return Member.objects.create(**kwargs)


class Command(BaseCommand):
    help = 'Clone an existing policy into a linked sub-policy (e.g. -1) on a target Clientele plan group & cover.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            default='SHEPSTONE FUNERAL SERVICE',
            help='Scheme name (exact iexact, fallback icontains). Default: SHEPSTONE FUNERAL SERVICE',
        )
        parser.add_argument(
            '--policy',
            required=True,
            help='Base policy number to clone (e.g. SFSF0000237361).',
        )
        parser.add_argument(
            '--suffix',
            default='-1',
            help='Suffix to append to the base policy number (default: -1).',
        )
        parser.add_argument(
            '--plan-group',
            default='FAMILY',
            choices=sorted(CLIENTELE_GROUP_SPECS.keys()),
            help='Target Clientele plan group (default: FAMILY).',
        )
        parser.add_argument(
            '--cover',
            type=int,
            default=20000,
            help='Target cover amount in Rands (default: 20000).',
        )
        parser.add_argument(
            '--main-only',
            action='store_true',
            help='Clone only the main member and beneficiaries (omit spouse and dependents). Automatically enabled for SINGLE MEMBER.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all changes to the database (default is dry-run with zero DB writes).',
        )

    def handle(self, *args, **options):
        scheme_query = (options['scheme'] or '').strip()
        base_pol_input = (options['policy'] or '').strip()
        suffix = (options['suffix'] or '-1').strip()
        plan_group = (options['plan_group'] or 'FAMILY').strip().upper()
        cover_int = int(options['cover'])
        main_only = bool(options['main_only']) or plan_group == 'SINGLE MEMBER'
        apply = bool(options['apply'])

        if plan_group not in CLIENTELE_GROUP_SPECS:
            raise CommandError(f'Unsupported plan group "{plan_group}".')
        if cover_int <= 0:
            raise CommandError('--cover must be a positive integer.')

        scheme = (
            Scheme.objects.select_related('branch').filter(name__iexact=scheme_query).first()
            or Scheme.objects.select_related('branch').filter(name__icontains=scheme_query).first()
        )
        if not scheme:
            raise CommandError(f'Scheme matching "{scheme_query}" not found.')

        base_policy = _find_policy(scheme, base_pol_input)
        if not base_policy:
            raise CommandError(f'Policy "{base_pol_input}" not found on scheme "{scheme.name}".')

        base_pol_no = (base_policy.policy_number or base_policy.membership_number or base_pol_input).strip()
        sub_pol_no = f'{base_pol_no}{suffix}'[:20]

        age = calculate_age(base_policy.member.date_of_birth)
        if age is not None and age >= 75:
            band = (75, 89)
        elif age is not None and 65 <= age <= 74:
            band = (65, 74)
        else:
            band = (18, 64)

        target_name, target_code = _build_clientele_plan_spec(plan_group, band, cover_int)
        master_by_code, master_by_name = _build_master_plan_index(scheme.branch)
        target_plan, plan_status = _resolve_scheme_plan(
            scheme,
            target_name,
            target_code,
            master_by_code,
            master_by_name,
            apply=apply,
        )

        existing_sub = _find_policy(scheme, sub_pol_no)
        mode = 'APPLIED' if apply else 'DRY_RUN'
        now_ts = timezone.now()
        base_deps = list(base_policy.dependents.all())
        base_bens = list(base_policy.beneficiaries.all())

        self.stdout.write(f'Running clone_policy_sub ({mode}) on scheme "{scheme.name}" ...')
        self.stdout.write(
            f'  Base policy : {base_pol_no} ({base_policy.member.full_name}, age={age}) '
            f'| plan={base_policy.plan.name if base_policy.plan_id else "(NONE)"} '
            f'| cover={base_policy.cover_amount} | prem={base_policy.premium_amount} '
            f'| deps={len(base_deps)} | bens={len(base_bens)}'
        )
        existing_info = (
            f' | existing_deps={existing_sub.dependents.count()}, '
            f'existing_bens={existing_sub.beneficiaries.count()}'
            if existing_sub is not None
            else ''
        )
        scope_info = ' | scope=MAIN_ONLY' if main_only else ''
        self.stdout.write(
            f'  Target clone: {sub_pol_no} -> {target_name} ({target_code}) [{plan_status}] '
            f'| action={"UPDATE_EXISTING" if existing_sub else "CREATE_CLONE"}{scope_info}{existing_info}'
        )

        def _execute():
            nonlocal existing_sub

            # Repair base policy cover/premium from its own assigned plan if present
            if base_policy.plan_id:
                expected_base = recalculate_policy_pricing(base_policy, save=False)
                if (
                    base_policy.cover_amount != expected_base['main_cover']
                    or base_policy.premium_amount != expected_base['total_premium']
                ):
                    self.stdout.write(
                        f'  [Base Repair] {base_pol_no}: cover {base_policy.cover_amount} -> {expected_base["main_cover"]}, '
                        f'prem {base_policy.premium_amount} -> {expected_base["total_premium"]}'
                    )
                    if apply:
                        base_policy.cover_amount = expected_base['main_cover']
                        base_policy.premium_amount = expected_base['total_premium']
                        base_policy.updated_at = now_ts
                        base_policy.save(update_fields=['cover_amount', 'premium_amount', 'updated_at'])

            if not apply or target_plan is None:
                return

            if existing_sub is None:
                cloned_member = _clone_full_member(base_policy.member, include_spouse=not main_only)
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
                    premium_amount=target_plan.effective_retail_rate or target_plan.premium or Decimal('0.00'),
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

                if not main_only:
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
                existing_sub = sub_policy
            else:
                existing_sub.plan = target_plan
                existing_sub.parent_policy = base_policy
                existing_sub.base_policy_number = base_pol_no
                existing_sub.cover_amount = target_plan.main_cover or Decimal(cover_int)
                existing_sub.premium_amount = target_plan.effective_retail_rate or target_plan.premium or Decimal('0.00')
                existing_sub.updated_at = now_ts
                existing_sub.save(
                    update_fields=[
                        'plan', 'parent_policy', 'base_policy_number',
                        'cover_amount', 'premium_amount', 'updated_at',
                    ]
                )
                # Copy spouse details and missing dependents unless cloning main-only
                deps_added = 0
                if not main_only:
                    src_m = base_policy.member
                    dst_m = existing_sub.member
                    if (
                        (src_m.spouse_first_name or src_m.spouse_last_name)
                        and not (dst_m.spouse_first_name or dst_m.spouse_last_name)
                    ):
                        spouse_fields = [
                            'spouse_first_name', 'spouse_last_name', 'spouse_id_number',
                            'spouse_date_of_birth', 'spouse_gender', 'spouse_phone_number',
                            'spouse_email', 'spouse_passport_number', 'spouse_nationality',
                            'spouse_country_of_birth', 'spouse_country_of_residence',
                        ]
                        for sf in spouse_fields:
                            setattr(dst_m, sf, getattr(src_m, sf))
                        dst_m.save(update_fields=spouse_fields)
                        self.stdout.write(
                            f'  [Spouse Sync] Copied spouse {src_m.spouse_first_name} {src_m.spouse_last_name} '
                            f'onto {existing_sub.policy_number}'
                        )

                    # Copy missing dependents from base policy
                    existing_dep_keys = {
                        (
                            (d.id_number or '').strip(),
                            (d.first_name or '').strip().lower(),
                            (d.last_name or '').strip().lower(),
                            d.date_of_birth,
                        )
                        for d in existing_sub.dependents.all()
                    }
                    for dep in base_deps:
                        dkey = (
                            (dep.id_number or '').strip(),
                            (dep.first_name or '').strip().lower(),
                            (dep.last_name or '').strip().lower(),
                            dep.date_of_birth,
                        )
                        if dkey in existing_dep_keys:
                            continue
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
                        existing_dep_keys.add(dkey)
                        deps_added += 1

                # Copy missing beneficiaries from base policy
                existing_ben_keys = {
                    (
                        (b.id_number or '').strip(),
                        (b.first_name or '').strip().lower(),
                        (b.last_name or '').strip().lower(),
                    )
                    for b in existing_sub.beneficiaries.all()
                }
                bens_added = 0
                for ben in base_bens:
                    bkey = (
                        (ben.id_number or '').strip(),
                        (ben.first_name or '').strip().lower(),
                        (ben.last_name or '').strip().lower(),
                    )
                    if bkey in existing_ben_keys:
                        continue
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
                    existing_ben_keys.add(bkey)
                    bens_added += 1

                if deps_added or bens_added:
                    self.stdout.write(
                        f'  [Family Sync] Added {deps_added} dependent(s) and {bens_added} beneficiary(ies) '
                        f'to {existing_sub.policy_number}'
                    )
                _sync_dependent_pricing(existing_sub, target_plan)

            self.stdout.write(
                f'  [Result] {existing_sub.policy_number}: cover={existing_sub.cover_amount}, '
                f'prem={existing_sub.premium_amount}, deps={existing_sub.dependents.count()}, '
                f'bens={existing_sub.beneficiaries.count()}'
            )

        if apply:
            with transaction.atomic():
                _execute()
        else:
            _execute()

        self.stdout.write(self.style.SUCCESS(f'clone_policy_sub finished ({mode})'))
