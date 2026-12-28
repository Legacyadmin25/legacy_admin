"""
Idempotent Django management command to apply the 28 TFSG schemes' retail markup rules:
  - Plan retail rate = round(Wholesale * (1 + pct/100)) + R10.00 (ROUND_HALF_UP)
  - Paid extended add-on PlanMemberTier retail rate = round(Tier Wholesale * (1 + pct/100))
    (leaves included R0.00 Spouse/Child/Extended tiers untouched)
  - Syncs active Policy.premium_amount via recalculate_policy_pricing(policy, save=False)

Never modifies Underwriter Premium (main_uw_premium), Binder Rate (binder_rate),
or Wholesale Rate (wholesale_rate). Never touches schemes outside the target branch
or schemes not in the 28-scheme list.

Usage (dry-run by default):
  python manage.py apply_tfsg_scheme_retail_markups
  python manage.py apply_tfsg_scheme_retail_markups --apply
  python manage.py apply_tfsg_scheme_retail_markups --branch TFSG --apply
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from branches.models import Branch
from members.models import Policy
from members.services_policy_pricing import recalculate_policy_pricing
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


FLAT_ADDON = Decimal('10.00')

# (sheet_label, markup_pct, tuple_of_aliases)
TFSG_SCHEME_MARKUPS: tuple[tuple[str, int, tuple[str, ...]], ...] = (
    ('BOLOKANG', 40, ('bolokang', 'bolokang bahlakoana')),
    ('BUHLEBENKOSI', 50, ('buhlebenkosi',)),
    ('C & M', 50, ('c & m', 'c&m', 'c and m', 'c & m funerals')),
    ('JC RHODA', 50, ('jc rhoda', 'cj rhoda', 'rhoda')),
    ('ECCLISIA', 30, ('ecclisia', 'ecclesa', 'ecclesia')),
    ('GFS', 50, ('gfs', 'gfs funeral')),
    ('INFINITE GROWTH', 50, ('infinite growth',)),
    ('ISIDIMAH', 50, ('isidimah',)),
    ('KAMETSE', 40, ('kametse',)),
    ('KIMANE', 40, ('kimane',)),
    ('KOBO YA MAKOTI', 50, ('kobo ya makoti', 'kobo')),
    ('KWA MOHALE', 40, ('kwa mohale', 'kwamohale')),
    ('LESIDENG', 40, ('lesideng', 'lesiding')),
    ('MARWANE', 50, ('marwane',)),
    ('MAXXI', 50, ('maxxi',)),
    ('RABBONI', 50, ('rabboni',)),
    ('ROBINSON', 50, ('robinson',)),
    ('SAMMYS FUNERALS', 50, ('sammys funerals', "sammy's funerals", 'sammys', "sammy's", 'sammy')),
    ('SARALEE', 30, ('saralee', 'saraliee', 'saralie', 'sara lee', 'sara-lee', 'sara lie')),
    ('STUURMAN', 50, ('stuurman',)),
    ('TUMI FUNERAL HOUSE', 40, ('tumi funeral house', 'tumi')),
    ('UMDENI', 40, ('umdeni', 'umndeni', 'omdeni')),
    ('DIGNIFY', 40, ('dignify',)),
    ('DANDILION', 40, ('dandilion', 'dandelion')),
    ('KANANELO', 40, ('kananelo',)),
    ('APEX', 50, ('apex', 'apex memorial')),
    ('BMN FUNERALS', 40, ('bmn funerals', 'bmn funeral', 'bmn')),
    ('DEBT REVIEW', 50, ('debt review', 'debt removal')),
)


def _quantize_money(value: Decimal) -> Decimal:
    return Decimal(value or 0).quantize(Decimal('0.01'))


def _norm(text: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', (text or '').lower())


def calc_scheme_retail_rate(wholesale: Decimal, pct: int, flat_addon: Decimal = FLAT_ADDON) -> Decimal:
    """Return round(wholesale * (1 + pct/100)) + flat_addon using ROUND_HALF_UP."""
    ws = _quantize_money(wholesale)
    factor = Decimal('1') + (Decimal(pct) / Decimal('100'))
    marked = (ws * factor).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    return _quantize_money(marked + _quantize_money(flat_addon))


def _match_tfsg_scheme(schemes: list[Scheme], aliases: tuple[str, ...]) -> tuple[Scheme | None, list[Scheme]]:
    """
    Match a scheme by normalized exact -> prefix -> substring priority.
    Returns (matched_scheme, ambiguous_matches).
    """
    alias_norms = [_norm(a) for a in aliases if _norm(a)]
    normed = [(s, _norm(s.name)) for s in schemes]

    for matcher in (
        lambda s_norm, a_norm: s_norm == a_norm,
        lambda s_norm, a_norm: s_norm.startswith(a_norm),
        lambda s_norm, a_norm: a_norm in s_norm,
    ):
        hits: list[Scheme] = []
        seen_ids: set[int] = set()
        for a_norm in alias_norms:
            for s, s_norm in normed:
                if s.pk in seen_ids:
                    continue
                if matcher(s_norm, a_norm):
                    hits.append(s)
                    seen_ids.add(s.pk)
        if len(hits) == 1:
            return hits[0], []
        if len(hits) > 1:
            return None, hits

    return None, []


class Command(BaseCommand):
    help = (
        'Apply the 28 TFSG schemes retail markup rules (round(Wholesale * (1 + %)) + R10) '
        'across all plans (Clientele + RMA3 + paid extended tiers) and sync active policies.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--branch',
            default='TFSG',
            help='Target branch name or code (default: TFSG).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist updates to the database (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        branch_arg = (options['branch'] or 'TFSG').strip()
        apply = bool(options['apply'])
        mode = 'APPLY' if apply else 'DRY-RUN'

        branch = (
            Branch.objects.filter(name__iexact=branch_arg).first()
            or Branch.objects.filter(code__iexact=branch_arg).first()
            or Branch.objects.filter(name__icontains=branch_arg).first()
        )
        if not branch:
            raise CommandError(f'Branch "{branch_arg}" not found.')

        self.stdout.write(
            self.style.NOTICE(
                f'=== TFSG Scheme Retail Markups ({mode}) | Branch: {branch.name} (id={branch.pk}) ==='
            )
        )

        def _execute():
            schemes = list(
                Scheme.objects.filter(branch=branch)
                .exclude(name__icontains='Master Templates')
                .order_by('name', 'id')
            )

            matched_scheme_ids: set[int] = set()
            unmatched: list[str] = []
            ambiguous: list[tuple[str, list[str]]] = []

            tot_plans_updated = 0
            tot_plans_skipped_zero_ws = 0
            tot_tiers_updated = 0
            tot_policies_updated = 0

            self.stdout.write(
                f'{"SHEET LABEL":<20} | {"MATCHED DB SCHEME":<38} | {"RULE":<10} | '
                f'{"PLANS UPD":>10} | {"TIERS":>6} | {"POLS UPD":>8} | '
                f'{"ACT WS":>11} | {"RETAIL BEFORE":>13} | {"RETAIL AFTER":>12}'
            )

            for label, pct, aliases in TFSG_SCHEME_MARKUPS:
                scheme, ambig = _match_tfsg_scheme(schemes, aliases)
                if ambig:
                    ambiguous.append((label, [f'{s.pk}: {s.name}' for s in ambig]))
                    continue
                if not scheme:
                    unmatched.append(label)
                    continue
                if scheme.pk in matched_scheme_ids:
                    self.stdout.write(
                        self.style.WARNING(f'  [SKIP DUPLICATE] {label} also matched {scheme.name} (id={scheme.pk})')
                    )
                    continue
                matched_scheme_ids.add(scheme.pk)

                # Snapshot active retail total before updates
                active_qs = list(
                    Policy.objects.select_related('member', 'plan')
                    .prefetch_related('dependents')
                    .filter(scheme=scheme, status='active', plan__isnull=False)
                )
                act_retail_before = sum(
                    (_quantize_money(pol.premium_amount) for pol in active_qs),
                    Decimal('0.00'),
                )
                act_ws_total = sum(
                    (_quantize_money(pol.plan.effective_wholesale_rate) for pol in active_qs),
                    Decimal('0.00'),
                )

                plans = list(
                    Plan.objects.filter(scheme=scheme, is_master_template=False).order_by('id')
                )
                plans_updated = 0
                plans_skipped_zero_ws = 0
                tiers_updated = 0

                for plan in plans:
                    ws = _quantize_money(plan.effective_wholesale_rate)
                    if ws <= Decimal('0.00'):
                        plans_skipped_zero_ws += 1
                    else:
                        new_retail = calc_scheme_retail_rate(ws, pct, FLAT_ADDON)
                        cur_prem = _quantize_money(plan.premium)
                        cur_main_prem = _quantize_money(plan.main_premium)
                        if cur_prem != new_retail or cur_main_prem != new_retail:
                            plan.premium = new_retail
                            plan.main_premium = new_retail
                            plan.save(update_fields=['premium', 'main_premium'])
                            plans_updated += 1

                    # Paid extended add-on tiers ONLY (percentage markup without double-adding +R10)
                    for tier in PlanMemberTier.objects.filter(
                        plan=plan,
                        user_type__in=('Extended', 'Extended Child'),
                    ):
                        tier_ws = _quantize_money(tier.wholesale_rate)
                        if tier_ws <= Decimal('0.00'):
                            continue
                        new_tier_retail = calc_scheme_retail_rate(tier_ws, pct, Decimal('0.00'))
                        if _quantize_money(tier.premium) != new_tier_retail:
                            tier.premium = new_tier_retail
                            tier.save(update_fields=['premium'])
                            tiers_updated += 1

                # Re-fetch active policies with fresh plans to sync Policy.premium_amount
                fresh_active_qs = list(
                    Policy.objects.select_related('member', 'plan')
                    .prefetch_related('dependents')
                    .filter(scheme=scheme, status='active', plan__isnull=False)
                )
                policies_updated = 0
                act_retail_after = Decimal('0.00')
                for pol in fresh_active_qs:
                    pricing = recalculate_policy_pricing(pol, save=False)
                    new_pol_total = _quantize_money(pricing['total_premium'])
                    act_retail_after += new_pol_total
                    if _quantize_money(pol.premium_amount) != new_pol_total:
                        pol.premium_amount = new_pol_total
                        pol.save(update_fields=['premium_amount'])
                        policies_updated += 1

                tot_plans_updated += plans_updated
                tot_plans_skipped_zero_ws += plans_skipped_zero_ws
                tot_tiers_updated += tiers_updated
                tot_policies_updated += policies_updated

                db_label = f'{scheme.name[:31]} ({scheme.pk})'
                rule_label = f'+{pct}% + R10'
                plans_col = f'{plans_updated}/{len(plans)}'
                self.stdout.write(
                    f'{label:<20} | {db_label:<38} | {rule_label:<10} | '
                    f'{plans_col:>10} | {tiers_updated:>6} | {policies_updated:>8} | '
                    f'R{act_ws_total:>10.2f} | R{act_retail_before:>12.2f} | R{act_retail_after:>11.2f}'
                )

            self.stdout.write(
                f'\nTotals: matched_schemes={len(matched_scheme_ids)}/{len(TFSG_SCHEME_MARKUPS)}, '
                f'plans_updated={tot_plans_updated}, plans_skipped_zero_ws={tot_plans_skipped_zero_ws}, '
                f'ext_tiers_updated={tot_tiers_updated}, policies_updated={tot_policies_updated}'
            )

            if unmatched:
                self.stdout.write(
                    self.style.WARNING(f'Unmatched labels ({len(unmatched)}): {", ".join(unmatched)}')
                )
            if ambiguous:
                self.stdout.write(self.style.WARNING(f'Ambiguous labels ({len(ambiguous)}):'))
                for lbl, hits in ambiguous:
                    self.stdout.write(self.style.WARNING(f'  {lbl}: {", ".join(hits)}'))

            untouched = [s for s in schemes if s.pk not in matched_scheme_ids]
            if untouched:
                self.stdout.write(f'\nUntouched {branch.name} schemes ({len(untouched)}):')
                for s in untouched:
                    self.stdout.write(f'  id={s.pk:<4} | {s.name}')

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(
                self.style.SUCCESS(f'\nAPPLIED: {branch.name} scheme retail markups updated.')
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
