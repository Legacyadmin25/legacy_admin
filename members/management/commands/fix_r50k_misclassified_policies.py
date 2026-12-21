"""
Idempotent Django management command to repair & split all 19 misclassified or
under-split R50 000 policies across:
  - Tumi Funeral Home (TFSG): 2 policies (tumi00024, TFIB40000127)
  - SHEPSTONE FUNERAL SERVICE (LGGS): 4 policies (SFSF0000237356, SFSF0000237357, SFSF0000237359, SFSF0000237361)
  - Koena (LGGS): 13 policies (KKL00013, KKL00048..55, KSG00014, KSG00029, KSG00046, KSG00047)

Each target policy is set to the authoritative Clientele R30 000 plan matching the
Main Member's age band, and its linked `-1` sub-policy is created (or updated) on the
matching Clientele R20 000 plan with authoritative cover/premium pricing.

Usage (dry-run by default):
  python manage.py fix_r50k_misclassified_policies
  python manage.py fix_r50k_misclassified_policies --schemes "SHEPSTONE FUNERAL SERVICE,Koena"
  python manage.py fix_r50k_misclassified_policies --apply
"""

from __future__ import annotations

from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from import_data.management.commands.fix_tfsg_audit_issues import (
    _build_clientele_plan_spec,
    _sync_dependent_pricing,
)
from import_data.management.commands.fix_tfsg_maake_and_raise import _resolve_scheme_plan
from import_data.services_tfsg_import import _build_master_plan_index
from members.management.commands.clone_policy_sub import _clone_full_member, _find_policy
from members.models import Beneficiary, Dependent, Policy
from members.services_policy_pricing import calculate_age, recalculate_policy_pricing
from schemes.models import Scheme
from utils.easypay import generate_easypay_number_for_policy

TARGET_POLICIES: list[tuple[str, str, str]] = [
    # Tumi Funeral Home (TFSG) — 2 under-split R50 000 policies (currently R30k only)
    ('Tumi Funeral Home', 'tumi00024', 'SINGLE MEMBER'),
    ('Tumi Funeral Home', 'TFIB40000127', 'SINGLE MEMBER'),
    # SHEPSTONE FUNERAL SERVICE (LGGS) — 3 misclassified R5k + 1 R50k family repair
    ('SHEPSTONE FUNERAL SERVICE', 'SFSF0000237356', 'SINGLE MEMBER'),
    ('SHEPSTONE FUNERAL SERVICE', 'SFSF0000237357', 'SINGLE MEMBER'),
    ('SHEPSTONE FUNERAL SERVICE', 'SFSF0000237359', 'SINGLE MEMBER'),
    ('SHEPSTONE FUNERAL SERVICE', 'SFSF0000237361', 'FAMILY'),
    # Koena (LGGS) — 13 misclassified R5k policies (originally R50 000)
    ('Koena', 'KKL00013', 'SINGLE MEMBER'),
    ('Koena', 'KKL00048', 'SINGLE MEMBER'),
    ('Koena', 'KKL00049', 'SINGLE MEMBER'),
    ('Koena', 'KKL00050', 'SINGLE MEMBER'),
    ('Koena', 'KKL00051', 'SINGLE MEMBER'),
    ('Koena', 'KKL00052', 'SINGLE MEMBER'),
    ('Koena', 'KKL00053', 'SINGLE MEMBER'),
    ('Koena', 'KKL00054', 'SINGLE MEMBER'),
    ('Koena', 'KKL00055', 'SINGLE MEMBER'),
    ('Koena', 'KSG00014', 'SINGLE MEMBER'),
    ('Koena', 'KSG00029', 'SINGLE MEMBER'),
    ('Koena', 'KSG00046', 'SINGLE MEMBER'),
    ('Koena', 'KSG00047', 'SINGLE MEMBER'),
]


def _resolve_age_band(policy: Policy) -> tuple[tuple[int, int], int | None]:
    age = calculate_age(policy.member.date_of_birth) if policy.member_id else None
    if age is not None:
        if age >= 75:
            return (75, 89), age
        if 65 <= age <= 74:
            return (65, 74), age
        return (18, 64), age

    if policy.plan_id:
        p_from = policy.plan.main_age_from or 18
        if p_from >= 75:
            return (75, 89), None
        if p_from >= 65:
            return (65, 74), None
    return (18, 64), None


class Command(BaseCommand):
    help = 'Split and repair all 19 misclassified/under-split R50 000 policies into R30 000 + R20 000 Clientele policies.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--schemes',
            default='',
            help='Optional comma-separated list of scheme names to limit processing.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all changes to the database (default is dry-run with zero DB writes).',
        )

    def handle(self, *args, **options):
        schemes_filter_raw = (options['schemes'] or '').strip()
        schemes_filter = {
            s.strip().lower() for s in schemes_filter_raw.split(',') if s.strip()
        }
        apply = bool(options['apply'])
        mode = 'APPLIED' if apply else 'DRY_RUN'
        now_ts = timezone.now()

        scheme_cache: dict[str, Scheme | None] = {}
        master_index_cache: dict[int, tuple[dict, dict]] = {}

        stats = {
            'processed': 0,
            'base_updated': 0,
            'subs_created': 0,
            'subs_updated': 0,
            'skipped_missing': 0,
        }

        self.stdout.write(f'Running fix_r50k_misclassified_policies ({mode}) ...')

        def _get_scheme(name: str) -> Scheme | None:
            key = name.lower()
            if key not in scheme_cache:
                scheme_cache[key] = (
                    Scheme.objects.select_related('branch').filter(name__iexact=name).first()
                    or Scheme.objects.select_related('branch').filter(name__icontains=name).first()
                )
            return scheme_cache[key]

        def _get_master_index(branch):
            if branch.pk not in master_index_cache:
                master_index_cache[branch.pk] = _build_master_plan_index(branch)
            return master_index_cache[branch.pk]

        def _process_one(scheme_name: str, pol_input: str, plan_group: str):
            scheme = _get_scheme(scheme_name)
            if not scheme:
                self.stdout.write(
                    self.style.WARNING(f'  [SKIP] Scheme "{scheme_name}" not found (policy {pol_input}).')
                )
                stats['skipped_missing'] += 1
                return

            base_policy = _find_policy(scheme, pol_input)
            if not base_policy:
                self.stdout.write(
                    self.style.WARNING(f'  [SKIP] Policy "{pol_input}" not found on "{scheme.name}".')
                )
                stats['skipped_missing'] += 1
                return

            stats['processed'] += 1
            base_pol_no = (base_policy.policy_number or base_policy.membership_number or pol_input).strip()
            sub_pol_no = f'{base_pol_no}-1'[:20]
            band, age = _resolve_age_band(base_policy)

            master_by_code, master_by_name = _get_master_index(scheme.branch)
            name_30k, code_30k = _build_clientele_plan_spec(plan_group, band, 30000)
            name_20k, code_20k = _build_clientele_plan_spec(plan_group, band, 20000)

            plan_30k, status_30k = _resolve_scheme_plan(
                scheme, name_30k, code_30k, master_by_code, master_by_name, apply=apply
            )
            plan_20k, status_20k = _resolve_scheme_plan(
                scheme, name_20k, code_20k, master_by_code, master_by_name, apply=apply
            )

            existing_sub = _find_policy(scheme, sub_pol_no)
            sub_action = 'UPDATE_SUB' if existing_sub else 'CREATE_SUB'
            old_plan_name = base_policy.plan.name if base_policy.plan_id else '(NONE)'
            old_cov = base_policy.cover_amount
            old_prem = base_policy.premium_amount
            member_name = base_policy.member.full_name if base_policy.member_id else ''

            self.stdout.write(
                f'  [{scheme.name}] {base_pol_no} ({member_name}, age={age}, band={band[0]}-{band[1]}): '
                f'{old_plan_name} (R{old_cov}/R{old_prem}) -> '
                f'BASE {name_30k} [{status_30k}] + {sub_pol_no} {name_20k} [{status_20k}] ({sub_action})'
            )

            if not apply:
                stats['base_updated'] += 1
                if existing_sub:
                    stats['subs_updated'] += 1
                else:
                    stats['subs_created'] += 1
                return

            if plan_30k is None or plan_20k is None:
                self.stdout.write(
                    self.style.WARNING(
                        f'    [SKIP_APPLY] Missing plan(s) for {base_pol_no}: 30k={plan_30k}, 20k={plan_20k}'
                    )
                )
                return

            base_deps = list(base_policy.dependents.all())
            base_bens = list(base_policy.beneficiaries.all())

            # Update base policy to R30 000 with authoritative pricing
            base_policy.plan = plan_30k
            base_policy.base_policy_number = base_pol_no
            base_policy.updated_at = now_ts
            base_policy.save(update_fields=['plan', 'base_policy_number', 'updated_at'])
            _sync_dependent_pricing(base_policy, plan_30k)
            recalculate_policy_pricing(base_policy, save=True)
            stats['base_updated'] += 1

            # Create or update linked -1 sub-policy on R20 000 with authoritative pricing
            if existing_sub is None:
                cloned_member = _clone_full_member(base_policy.member)
                sub_policy = Policy.objects.create(
                    member=cloned_member,
                    scheme=scheme,
                    plan=plan_20k,
                    policy_number=sub_pol_no,
                    membership_number=sub_pol_no,
                    unique_policy_number=sub_pol_no,
                    base_policy_number=base_pol_no,
                    parent_policy=base_policy,
                    member_branch=base_policy.member_branch,
                    underwritten_by=base_policy.underwritten_by,
                    servicing_notes=f'R50 000 split from {base_pol_no} onto {name_20k}.',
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
                    cover_amount=plan_20k.main_cover or Decimal('20000.00'),
                    premium_amount=plan_20k.effective_retail_rate or plan_20k.premium or Decimal('0.00'),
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
                _sync_dependent_pricing(sub_policy, plan_20k)
                recalculate_policy_pricing(sub_policy, save=True)
                stats['subs_created'] += 1
            else:
                existing_sub.plan = plan_20k
                existing_sub.parent_policy = base_policy
                existing_sub.base_policy_number = base_pol_no
                existing_sub.updated_at = now_ts
                existing_sub.save(
                    update_fields=['plan', 'parent_policy', 'base_policy_number', 'updated_at']
                )
                _sync_dependent_pricing(existing_sub, plan_20k)
                recalculate_policy_pricing(existing_sub, save=True)
                stats['subs_updated'] += 1

        def _run_all():
            for scheme_name, pol_no, plan_group in TARGET_POLICIES:
                if schemes_filter and scheme_name.lower() not in schemes_filter:
                    continue
                _process_one(scheme_name, pol_no, plan_group)

        if apply:
            with transaction.atomic():
                _run_all()
        else:
            _run_all()

        self.stdout.write(self.style.SUCCESS(f'fix_r50k_misclassified_policies finished ({mode})'))
        self.stdout.write(
            f'  Processed       : {stats["processed"]}\n'
            f'  Base updated    : {stats["base_updated"]}\n'
            f'  Subs created    : {stats["subs_created"]}\n'
            f'  Subs updated    : {stats["subs_updated"]}\n'
            f'  Skipped missing : {stats["skipped_missing"]}'
        )
