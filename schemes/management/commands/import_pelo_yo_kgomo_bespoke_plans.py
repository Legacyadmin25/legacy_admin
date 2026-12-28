"""
Idempotent management command to create/update the 9 bespoke Clientele-backed plans
ONLY on the "Pelo yo Kgomo" scheme with the scheme's exact plan names, client payouts,
retail rates, and confirmed Clientele mappings.

Because these plans are standalone scheme plans (is_master_template=False, master_plan=None):
  - They do NOT appear on any other scheme or in the Central Master Catalog.
  - They are NOT overwritten by allocate_branch_master_plans or
    update_lggs_clientele_rates / update_tfsg_clientele_rates.

Usage (dry-run by default):
  python manage.py import_pelo_yo_kgomo_bespoke_plans
  python manage.py import_pelo_yo_kgomo_bespoke_plans --apply
  python manage.py import_pelo_yo_kgomo_bespoke_plans --scheme <id_or_name> --apply
"""

from __future__ import annotations

from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Q

from members.models import Policy
from members.services_policy_pricing import build_statutory_child_tier_specs
from schemes.management.commands.update_lggs_clientele_rates import LGGS_CLIENTELE_RATES
from schemes.management.commands.update_tfsg_clientele_rates import TFSG_CLIENTELE_RATES
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


PLAN_TYPE_GROUP = 'PELO YO KGOMO BESPOKE'

# Tuple layout:
# (name, template_code, client_cover, uw_cover, retail_rate,
#  min_age, max_age, max_members, spouses_allowed, children_allowed)
PELO_YO_KGOMO_BESPOKE_PLANS: tuple[
    tuple[str, str, Decimal, Decimal, Decimal, int, int, int, int, int], ...
] = (
    (
        'BRONS FAMILY CASH PLAN - (18 - 64) - R10 000',
        'CNTFAM1864R10K',
        Decimal('10000.00'),
        Decimal('10000.00'),
        Decimal('135.00'),
        18, 64, 8, 1, 6,
    ),
    (
        'INKOMO FAMILY CASH PLAN - (18 - 64) - R14 000',
        'CNTFAM1864R20K',
        Decimal('14000.00'),
        Decimal('20000.00'),
        Decimal('185.00'),
        18, 64, 8, 1, 6,
    ),
    (
        'INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R30 000',
        'CNTSM1864R30K',
        Decimal('30000.00'),
        Decimal('30000.00'),
        Decimal('350.00'),
        18, 64, 1, 0, 0,
    ),
    (
        'OM BRONS SINGLE PARENT CASH PLAN - (18 - 64) - R10 000',
        'CNTFAM1864R10K',
        Decimal('10000.00'),
        Decimal('10000.00'),
        Decimal('85.00'),
        18, 64, 7, 0, 6,
    ),
    (
        'OM INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R40 000',
        'CNTSM1864R30K+CNTSM1864R10K',
        Decimal('40000.00'),
        Decimal('40000.00'),
        Decimal('450.00'),
        18, 64, 1, 0, 0,
    ),
    (
        'OM INKOMO SINGLE PARENT CASH PLAN - (18 - 64) - R14 000',
        'CNTFAM1864R20K',
        Decimal('14000.00'),
        Decimal('20000.00'),
        Decimal('186.00'),
        18, 64, 7, 0, 6,
    ),
    (
        'OM SINGLE MEMBER PENSIONER F1 GROCERY - (85+) - R7 500',
        'CNTSM7584R10K',
        Decimal('7500.00'),
        Decimal('10000.00'),
        Decimal('200.00'),
        85, 99, 1, 0, 0,
    ),
    (
        'YSTER FAMILY CASH PLAN - (18 - 64) - R8 000',
        'CNTFAM1864R10K',
        Decimal('8000.00'),
        Decimal('10000.00'),
        Decimal('85.00'),
        18, 64, 8, 1, 6,
    ),
    (
        'YSTER SINGLE PARENT CASH PLAN - (18 - 64) - R8 000',
        'CNTFAM1864R10K',
        Decimal('8000.00'),
        Decimal('10000.00'),
        Decimal('75.00'),
        18, 64, 7, 0, 6,
    ),
)


def _quantize_money(value: Decimal) -> Decimal:
    return Decimal(value or 0).quantize(Decimal('0.01'))


def _resolve_target_scheme(identifier: str) -> Scheme:
    raw = (identifier or 'Pelo yo Kgomo').strip()
    if raw.isdigit():
        scheme = Scheme.objects.select_related('branch').filter(pk=int(raw)).first()
        if not scheme:
            raise CommandError(f'No scheme found with ID={raw}.')
        return scheme

    exact_matches = list(
        Scheme.objects.select_related('branch').filter(name__iexact=raw).order_by('id')
    )
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        listing = ', '.join(
            f'{s.pk}: {s.name} ({s.branch.name if s.branch_id else "No Branch"})'
            for s in exact_matches
        )
        raise CommandError(
            f'Multiple schemes matched "{raw}" exactly ({listing}). Re-run with --scheme <id>.'
        )

    for needle in (raw, 'pelo'):
        partial_matches = list(
            Scheme.objects.select_related('branch').filter(name__icontains=needle).order_by('id')
        )
        if len(partial_matches) == 1:
            return partial_matches[0]
        if len(partial_matches) > 1:
            listing = ', '.join(
                f'{s.pk}: {s.name} ({s.branch.name if s.branch_id else "No Branch"})'
                for s in partial_matches
            )
            raise CommandError(
                f'Multiple schemes matched "{needle}" ({listing}). Re-run with --scheme <id>.'
            )

    raise CommandError(f'No scheme found matching "{raw}".')


def _resolve_clientele_cost_rates(branch, template_code: str) -> tuple[Decimal, Decimal, Decimal]:
    """
    Resolve summed (underwriter_premium, binder_rate, wholesale_rate) for `template_code`
    (supporting '+' combo codes such as 'CNTSM1864R30K+CNTSM1864R10K').
    """
    parts = [p.strip().upper() for p in (template_code or '').split('+') if p.strip()]
    if not parts:
        raise CommandError(f'Empty template_code supplied: {template_code!r}')

    branch_tag = f'{getattr(branch, "name", "") or ""} {getattr(branch, "code", "") or ""}'.upper()
    is_tfsg = 'TFSG' in branch_tag

    tot_uw = Decimal('0.00')
    tot_binder = Decimal('0.00')
    tot_ws = Decimal('0.00')

    for part in parts:
        mp = None
        if branch is not None:
            mp = (
                Plan.objects.filter(
                    is_master_template=True,
                    underwriter__iexact='CLIENTELE',
                    template_code__iexact=part,
                )
                .filter(Q(master_branch=branch) | Q(scheme__branch=branch))
                .order_by('id')
                .first()
            )
        if mp is not None:
            uw = _quantize_money(mp.main_uw_premium)
            binder = _quantize_money(mp.effective_binder_rate)
            ws = _quantize_money(mp.effective_wholesale_rate)
        elif is_tfsg:
            rates = TFSG_CLIENTELE_RATES.get(part)
            if not rates:
                raise CommandError(f'Clientele rate not found for TFSG code "{part}".')
            uw, binder, ws = (_quantize_money(v) for v in rates)
        else:
            rates = LGGS_CLIENTELE_RATES.get(part)
            if not rates:
                raise CommandError(f'Clientele rate not found for LGGS code "{part}".')
            uw, ws = (_quantize_money(v) for v in rates)
            binder = uw

        tot_uw += uw
        tot_binder += binder
        tot_ws += ws

    return _quantize_money(tot_uw), _quantize_money(tot_binder), _quantize_money(tot_ws)


def _sync_plan_member_tiers(plan: Plan, spouses_allowed: int, children_allowed: int) -> None:
    """Sync Spouse / Child / Extended PlanMemberTier rows cleanly for a bespoke plan."""
    PlanMemberTier.objects.filter(plan=plan, user_type__in=('Extended', 'Extended Child')).delete()

    if spouses_allowed > 0:
        existing_spouses = list(
            PlanMemberTier.objects.filter(plan=plan, user_type='Spouse').order_by('id')
        )
        if existing_spouses:
            sp_tier = existing_spouses[0]
            if len(existing_spouses) > 1:
                PlanMemberTier.objects.filter(
                    pk__in=[t.pk for t in existing_spouses[1:]]
                ).delete()
            sp_tier.age_from = 18
            sp_tier.age_to = 99
            sp_tier.cover = plan.main_cover
            sp_tier.underwriter_cover = plan.main_uw_cover
            sp_tier.underwriter_premium = Decimal('0.00')
            sp_tier.binder_rate = Decimal('0.00')
            sp_tier.wholesale_rate = Decimal('0.00')
            sp_tier.premium = Decimal('0.00')
            sp_tier.save()
        else:
            PlanMemberTier.objects.create(
                plan=plan,
                user_type='Spouse',
                age_from=18,
                age_to=99,
                cover=plan.main_cover,
                underwriter_cover=plan.main_uw_cover,
                underwriter_premium=Decimal('0.00'),
                binder_rate=Decimal('0.00'),
                wholesale_rate=Decimal('0.00'),
                premium=Decimal('0.00'),
            )
    else:
        PlanMemberTier.objects.filter(plan=plan, user_type='Spouse').delete()

    PlanMemberTier.objects.filter(plan=plan, user_type='Child').delete()
    if children_allowed > 0:
        child_specs = build_statutory_child_tier_specs(plan.main_cover, plan.main_uw_cover)
        PlanMemberTier.objects.bulk_create([
            PlanMemberTier(
                plan=plan,
                user_type='Child',
                age_from=spec['age_from'],
                age_to=spec['age_to'],
                cover=spec['cover_decimal'],
                underwriter_cover=spec['uw_cover_decimal'],
                underwriter_premium=Decimal('0.00'),
                binder_rate=Decimal('0.00'),
                wholesale_rate=Decimal('0.00'),
                premium=Decimal('0.00'),
            )
            for spec in child_specs
        ])


class Command(BaseCommand):
    help = (
        'Create or update the 9 bespoke Clientele-backed plans ONLY on the '
        'Pelo yo Kgomo scheme with exact plan names, cover payouts, and retail rates.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            type=str,
            default='Pelo yo Kgomo',
            help='Target scheme name or numeric ID (default: Pelo yo Kgomo).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to the database (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        scheme = _resolve_target_scheme(options['scheme'])
        apply = bool(options['apply'])
        mode = 'APPLY' if apply else 'DRY-RUN'
        branch_label = scheme.branch.name if scheme.branch_id else 'No Branch'

        self.stdout.write(
            self.style.NOTICE(
                f'=== Pelo yo Kgomo Bespoke Plans Import ({mode}) | '
                f'Scheme: {scheme.name} (id={scheme.pk}, branch={branch_label}) ==='
            )
        )

        def _execute():
            created_count = 0
            updated_count = 0
            processed_plans: list[Plan] = []
            bespoke_names_lower = {row[0].strip().lower() for row in PELO_YO_KGOMO_BESPOKE_PLANS}

            for (
                plan_name,
                code,
                client_cover,
                uw_cover,
                retail_rate,
                min_age,
                max_age,
                max_members,
                spouses_allowed,
                children_allowed,
            ) in PELO_YO_KGOMO_BESPOKE_PLANS:
                uw_prem, binder_rate, ws_rate = _resolve_clientele_cost_rates(scheme.branch, code)
                if retail_rate < ws_rate:
                    raise CommandError(
                        f'Retail rate R{retail_rate:.2f} for "{plan_name}" ({code}) '
                        f'is below Wholesale rate R{ws_rate:.2f}.'
                    )

                dep_max_age = 99 if (spouses_allowed > 0 or children_allowed > 0) else 0
                fields = {
                    'scheme': scheme,
                    'name': plan_name,
                    'plan_type_group': PLAN_TYPE_GROUP,
                    'template_code': code,
                    'underwriter': 'CLIENTELE',
                    'is_master_template': False,
                    'master_plan': None,
                    'master_branch': scheme.branch,
                    'catalog_scope': 'branch',
                    'is_wholesale': False,
                    'is_active': True,
                    'is_diy_visible': True,
                    'policy_type': 'cash',
                    'main_cover': client_cover,
                    'main_uw_cover': uw_cover,
                    'main_uw_premium': uw_prem,
                    'binder_rate': binder_rate,
                    'wholesale_rate': ws_rate,
                    'premium': retail_rate,
                    'main_premium': retail_rate,
                    'min_age': min_age,
                    'max_age': max_age,
                    'main_age_from': min_age,
                    'main_age_to': max_age,
                    'dependent_min_age': 0,
                    'dependent_max_age': dep_max_age,
                    'max_members': max_members,
                    'spouses_allowed': spouses_allowed,
                    'children_allowed': children_allowed,
                    'extended_allowed': 0,
                    'total_extended_and_spouse_allowed': 0,
                    'spouse_counts_as_extended': False,
                    'waiting_period': 6,
                    'lapse_period': 2,
                }

                existing = (
                    Plan.objects.filter(
                        scheme=scheme,
                        is_master_template=False,
                        name__iexact=plan_name,
                    )
                    .order_by('id')
                    .first()
                )
                if existing is not None:
                    for key, value in fields.items():
                        setattr(existing, key, value)
                    existing.save()
                    plan_obj = existing
                    updated_count += 1
                else:
                    plan_obj = Plan.objects.create(**fields)
                    created_count += 1

                _sync_plan_member_tiers(plan_obj, spouses_allowed, children_allowed)
                processed_plans.append(plan_obj)

            active_counts = {
                row['plan_id']: row['cnt']
                for row in Policy.objects.filter(scheme=scheme, status='active', plan__in=processed_plans)
                .values('plan_id')
                .annotate(cnt=Count('id'))
            }

            self.stdout.write(
                f'Plans processed: created={created_count}, updated={updated_count}, total={len(processed_plans)}'
            )
            self.stdout.write(
                f'{"CODE":<28} | {"PLAN NAME":<56} | {"CLIENT COV":>10} | {"UW COV":>10} | '
                f'{"UW":>7} | {"BINDER":>7} | {"WS":>7} | {"RETAIL":>7} | {"MARKUP":>7} | {"S/C/E":<7} | {"ACTIVE":>6}'
            )
            for p in processed_plans:
                uw = _quantize_money(p.main_uw_premium)
                binder = _quantize_money(p.binder_rate)
                ws = _quantize_money(p.wholesale_rate)
                retail = _quantize_money(p.premium)
                markup = retail - ws
                act_cnt = active_counts.get(p.pk, 0)
                sce = f'{p.spouses_allowed}/{p.children_allowed}/{p.extended_allowed}'
                self.stdout.write(
                    f'{p.template_code:<28} | {p.name:<56} | '
                    f'R{Decimal(p.main_cover or 0):>9.2f} | R{Decimal(p.main_uw_cover or 0):>9.2f} | '
                    f'R{uw:>6.2f} | R{binder:>6.2f} | R{ws:>6.2f} | R{retail:>6.2f} | R{markup:>6.2f} | '
                    f'{sce:<7} | {act_cnt:>6}'
                )

            other_active_plans = [
                p
                for p in Plan.objects.filter(scheme=scheme, is_master_template=False)
                .annotate(active_cnt=Count('policy', filter=Q(policy__status='active')))
                .filter(active_cnt__gt=0)
                .order_by('name', 'id')
                if (p.name or '').strip().lower() not in bespoke_names_lower
            ]
            if other_active_plans:
                self.stdout.write(
                    f'\nOther existing plans on "{scheme.name}" with active policies ({len(other_active_plans)}):'
                )
                for op in other_active_plans:
                    self.stdout.write(
                        f'  id={op.pk:<5} | {op.template_code or "-":<28} | {op.name:<50} | '
                        f'active={op.active_cnt} | Retail R{_quantize_money(op.premium)}'
                    )

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(
                self.style.SUCCESS(
                    f'\nAPPLIED: {len(PELO_YO_KGOMO_BESPOKE_PLANS)} bespoke Clientele plans '
                    f'imported ONLY into "{scheme.name}".'
                )
            )
        else:
            with transaction.atomic():
                _execute()
                transaction.set_rollback(True)
            self.stdout.write(
                self.style.WARNING(
                    '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
                )
            )
