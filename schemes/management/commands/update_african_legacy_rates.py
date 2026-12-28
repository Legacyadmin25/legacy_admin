"""
Idempotent Django management command to update African Legacy Burial Society's
Clientele retail rates from the approved rate sheets, cap 75-84 plans at age 84,
and create the 4 Single Member 85+ plans using the same CNTSM7584R* codes.

Never modifies (Cremation) plans or any other scheme.
Never creates 85+ Family plans (85+ is Single Member ONLY).

Usage (dry-run by default):
  python manage.py update_african_legacy_rates
  python manage.py update_african_legacy_rates --apply
  python manage.py update_african_legacy_rates --scheme "African Legacy" --apply
"""

from __future__ import annotations

import re
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from members.models import Policy
from members.services_policy_pricing import recalculate_policy_pricing
from schemes.management.commands.update_lggs_clientele_rates import LGGS_CLIENTELE_RATES
from schemes.models import Plan, Scheme
from schemes.services_plan_catalog import pull_plan_from_code, resolve_plan_by_code
from settings_app.models import PlanMemberTier


# (code, expected_name, age_from, age_to, cover_decimal, retail_decimal)
STANDARD_PLAN_UPDATES: tuple[tuple[str, str, int, int, Decimal, Decimal], ...] = (
    # Single Member (18-64)
    ('CNTSM1864R10K', 'CNT SINGLE MEMBER - (18 - 64) - R10 000', 18, 64, Decimal('10000.00'), Decimal('72.00')),
    ('CNTSM1864R15K', 'CNT SINGLE MEMBER - (18 - 64) - R15 000', 18, 64, Decimal('15000.00'), Decimal('97.00')),
    ('CNTSM1864R20K', 'CNT SINGLE MEMBER - (18 - 64) - R20 000', 18, 64, Decimal('20000.00'), Decimal('121.00')),
    ('CNTSM1864R30K', 'CNT SINGLE MEMBER - (18 - 64) - R30 000', 18, 64, Decimal('30000.00'), Decimal('168.00')),
    # Single Member (65-74)
    ('CNTSM6574R10K', 'CNT SINGLE MEMBER - (65 - 74) - R10 000', 65, 74, Decimal('10000.00'), Decimal('126.00')),
    ('CNTSM6574R15K', 'CNT SINGLE MEMBER - (65 - 74) - R15 000', 65, 74, Decimal('15000.00'), Decimal('170.00')),
    ('CNTSM6574R20K', 'CNT SINGLE MEMBER - (65 - 74) - R20 000', 65, 74, Decimal('20000.00'), Decimal('222.00')),
    ('CNTSM6574R30K', 'CNT SINGLE MEMBER - (65 - 74) - R30 000', 65, 74, Decimal('30000.00'), Decimal('312.00')),
    # Single Member (75-84) - capped at 84 and renamed from (75 - 89)
    ('CNTSM7584R10K', 'CNT SINGLE MEMBER - (75 - 84) - R10 000', 75, 84, Decimal('10000.00'), Decimal('165.00')),
    ('CNTSM7584R15K', 'CNT SINGLE MEMBER - (75 - 84) - R15 000', 75, 84, Decimal('15000.00'), Decimal('228.00')),
    ('CNTSM7584R20K', 'CNT SINGLE MEMBER - (75 - 84) - R20 000', 75, 84, Decimal('20000.00'), Decimal('298.00')),
    ('CNTSM7584R30K', 'CNT SINGLE MEMBER - (75 - 84) - R30 000', 75, 84, Decimal('30000.00'), Decimal('420.00')),
    # Family Plan (18-64)
    ('CNTFAM1864R10K', 'CNT FAMILY PLAN - (18 - 64) - R10 000', 18, 64, Decimal('10000.00'), Decimal('111.00')),
    ('CNTFAM1864R15K', 'CNT FAMILY PLAN - (18 - 64) - R15 000', 18, 64, Decimal('15000.00'), Decimal('162.00')),
    ('CNTFAM1864R20K', 'CNT FAMILY PLAN - (18 - 64) - R20 000', 18, 64, Decimal('20000.00'), Decimal('211.00')),
    ('CNTFAM1864R30K', 'CNT FAMILY PLAN - (18 - 64) - R30 000', 18, 64, Decimal('30000.00'), Decimal('312.00')),
    # Family Plan (65-74)
    ('CNTFAM6574R10K', 'CNT FAMILY PLAN - (65 - 74) - R10 000', 65, 74, Decimal('10000.00'), Decimal('179.00')),
    ('CNTFAM6574R15K', 'CNT FAMILY PLAN - (65 - 74) - R15 000', 65, 74, Decimal('15000.00'), Decimal('244.00')),
    ('CNTFAM6574R20K', 'CNT FAMILY PLAN - (65 - 74) - R20 000', 65, 74, Decimal('20000.00'), Decimal('311.00')),
    ('CNTFAM6574R30K', 'CNT FAMILY PLAN - (65 - 74) - R30 000', 65, 74, Decimal('30000.00'), Decimal('456.00')),
    # Family Plan (75-84) - capped at 84, NO 85+ Family plans
    ('CNTFAM7584R10K', 'CNT FAMILY PLAN - (75 - 84) - R10 000', 75, 84, Decimal('10000.00'), Decimal('228.00')),
    ('CNTFAM7584R15K', 'CNT FAMILY PLAN - (75 - 84) - R15 000', 75, 84, Decimal('15000.00'), Decimal('328.00')),
    ('CNTFAM7584R20K', 'CNT FAMILY PLAN - (75 - 84) - R20 000', 75, 84, Decimal('20000.00'), Decimal('425.00')),
    ('CNTFAM7584R30K', 'CNT FAMILY PLAN - (75 - 84) - R30 000', 75, 84, Decimal('30000.00'), Decimal('618.00')),
    # Family & Extended Family Plan -> Clientele Member + 9 (18-64)
    ('CNTM91864R10K', 'CNT MEMBER + 9 PLAN - (18 - 64) - R10 000', 18, 64, Decimal('10000.00'), Decimal('276.00')),
    ('CNTM91864R15K', 'CNT MEMBER + 9 PLAN - (18 - 64) - R15 000', 18, 64, Decimal('15000.00'), Decimal('400.00')),
    ('CNTM91864R20K', 'CNT MEMBER + 9 PLAN - (18 - 64) - R20 000', 18, 64, Decimal('20000.00'), Decimal('522.00')),
    ('CNTM91864R30K', 'CNT MEMBER + 9 PLAN - (18 - 64) - R30 000', 18, 64, Decimal('30000.00'), Decimal('753.00')),
    # Family & Extended Family Plan -> Clientele Member + 9 (65-74)
    ('CNTM96574R10K', 'CNT MEMBER + 9 PLAN - (65 - 74) - R10 000', 65, 74, Decimal('10000.00'), Decimal('420.00')),
    ('CNTM96574R15K', 'CNT MEMBER + 9 PLAN - (65 - 74) - R15 000', 65, 74, Decimal('15000.00'), Decimal('620.00')),
    ('CNTM96574R20K', 'CNT MEMBER + 9 PLAN - (65 - 74) - R20 000', 65, 74, Decimal('20000.00'), Decimal('814.00')),
    ('CNTM96574R30K', 'CNT MEMBER + 9 PLAN - (65 - 74) - R30 000', 65, 74, Decimal('30000.00'), Decimal('1208.00')),
)

# Single Member 85+ plans reusing the exact same CNTSM7584R* Clientele codes
SINGLE_MEMBER_85_PLUS_PLANS: tuple[tuple[str, str, Decimal, Decimal], ...] = (
    ('CNTSM7584R10K', 'CNT SINGLE MEMBER - (85+) - R10 000', Decimal('10000.00'), Decimal('480.00')),
    ('CNTSM7584R15K', 'CNT SINGLE MEMBER - (85+) - R15 000', Decimal('15000.00'), Decimal('715.00')),
    ('CNTSM7584R20K', 'CNT SINGLE MEMBER - (85+) - R20 000', Decimal('20000.00'), Decimal('949.00')),
    ('CNTSM7584R30K', 'CNT SINGLE MEMBER - (85+) - R30 000', Decimal('30000.00'), Decimal('1419.00')),
)


def _money(val) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal('0.01'))


def _rename_75_89_to_75_84(name: str) -> str:
    return re.sub(r'\(\s*75\s*-\s*89\s*\)', '(75 - 84)', name or '')


def _resolve_scheme(query: str) -> Scheme:
    matches = list(
        Scheme.objects.select_related('branch')
        .filter(name__icontains=query)
        .exclude(name__icontains='Master Templates')
        .order_by('id')
    )
    if not matches:
        raise CommandError(f'No scheme found matching "{query}".')
    if len(matches) > 1:
        names = ', '.join(f'{s.name} (id={s.pk})' for s in matches)
        raise CommandError(f'Multiple schemes matched "{query}": {names}. Pass a more specific --scheme.')
    return matches[0]


def _default_rates(code: str) -> tuple[Decimal, Decimal]:
    return LGGS_CLIENTELE_RATES.get(code.upper(), (Decimal('0.00'), Decimal('0.00')))


def _find_standard_plan(scheme: Scheme, code: str, expected_name: str) -> Plan | None:
    base_qs = (
        Plan.objects.filter(scheme=scheme, is_master_template=False)
        .exclude(name__icontains='cremation')
        .exclude(name__icontains='85+')
        .exclude(main_age_from__gte=85)
    )
    plan = base_qs.filter(template_code__iexact=code).order_by('id').first()
    if plan:
        return plan
    alt_7589 = expected_name.replace('(75 - 84)', '(75 - 89)')
    return (
        base_qs.filter(Q(name__iexact=expected_name) | Q(name__iexact=alt_7589))
        .order_by('id')
        .first()
    )


def _pull_or_create_standard_plan(
    scheme: Scheme,
    code: str,
    expected_name: str,
    age_from: int,
    age_to: int,
    cover: Decimal,
    retail: Decimal,
) -> Plan:
    uw_def, ws_def = _default_rates(code)
    master = resolve_plan_by_code(
        plan_code=code,
        branch=scheme.branch,
        underwriter='CLIENTELE',
        prefer_master=True,
    )
    if master and master.is_master_template:
        eff_ws = _money(master.effective_wholesale_rate) or ws_def
        try:
            plan = pull_plan_from_code(
                code,
                scheme,
                master_plan_id=master.pk,
                underwriter='CLIENTELE',
                name=expected_name,
                retail_premium=retail,
                wholesale_rate=eff_ws,
            )
            plan.main_age_from = age_from
            plan.main_age_to = age_to
            plan.main_cover = cover
            plan.main_uw_cover = cover
            plan.save(update_fields=['main_age_from', 'main_age_to', 'main_cover', 'main_uw_cover'])
            return plan
        except ValidationError:
            pass

    if code.startswith('CNTSM'):
        max_m, sp_a, ch_a, ex_a, sc_ext, tot_comb = 1, 0, 0, 0, False, 0
    elif code.startswith('CNTFAM'):
        max_m, sp_a, ch_a, ex_a, sc_ext, tot_comb = 8, 1, 6, 0, False, 0
    else:  # CNTM9
        max_m, sp_a, ch_a, ex_a, sc_ext, tot_comb = 10, 1, 6, 9, True, 9

    return Plan.objects.create(
        scheme=scheme,
        name=expected_name,
        template_code=code,
        underwriter='CLIENTELE',
        policy_type='cash',
        main_cover=cover,
        main_uw_cover=cover,
        main_uw_premium=uw_def,
        binder_rate=uw_def,
        wholesale_rate=ws_def,
        premium=retail,
        main_premium=retail,
        main_age_from=age_from,
        main_age_to=age_to,
        waiting_period=6,
        lapse_period=2,
        max_members=max_m,
        spouses_allowed=sp_a,
        children_allowed=ch_a,
        extended_allowed=ex_a,
        spouse_counts_as_extended=sc_ext,
        total_extended_and_spouse_allowed=tot_comb,
        is_active=True,
        is_master_template=False,
    )


def _clone_tiers(source: Plan | None, target: Plan) -> None:
    if not source or source.pk == target.pk:
        return
    if PlanMemberTier.objects.filter(plan=target).exists():
        return
    for t in PlanMemberTier.objects.filter(plan=source):
        PlanMemberTier.objects.create(
            plan=target,
            user_type=t.user_type,
            age_from=t.age_from,
            age_to=t.age_to,
            cover=t.cover,
            premium=t.premium,
            underwriter_cover=t.underwriter_cover,
            underwriter_premium=t.underwriter_premium,
            binder_rate=t.binder_rate,
            wholesale_rate=t.wholesale_rate,
            extended_commission=t.extended_commission,
        )


class Command(BaseCommand):
    help = (
        'Update African Legacy Burial Society Clientele retail rates, cap 75-84 plans at 84, '
        'and create the 4 Single Member 85+ plans reusing CNTSM7584R* codes.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            default='African Legacy',
            help='Scheme name substring to target (default: "African Legacy").',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes. Omit for a rolled-back dry-run preview.',
        )

    def handle(self, *args, **options):
        scheme_query = (options['scheme'] or 'African Legacy').strip()
        apply = bool(options['apply'])
        scheme = _resolve_scheme(scheme_query)

        mode = 'APPLY' if apply else 'DRY-RUN'
        branch_name = scheme.branch.name if scheme.branch_id else 'None'
        self.stdout.write(
            self.style.NOTICE(
                f'=== African Legacy Rate Update ({mode}) | '
                f'Scheme: {scheme.name} (id={scheme.pk}, branch={branch_name}) ==='
            )
        )

        created_count = 0
        updated_count = 0
        capped_extra_count = 0
        rma_deactivated = 0
        rma_total = 0
        policy_updates: list[str] = []
        report_rows: list[tuple[str, str, str, Decimal, Decimal, Decimal, Decimal, int, str]] = []
        touched_plans: list[Plan] = []
        sm_7584_by_code: dict[str, Plan] = {}

        with transaction.atomic():
            # 1. Standard 32 plans (12 SM + 12 FAM + 8 M9)
            for code, expected_name, age_from, age_to, cover, retail in STANDARD_PLAN_UPDATES:
                plan = _find_standard_plan(scheme, code, expected_name)
                uw_def, ws_def = _default_rates(code)

                if plan is None:
                    plan = _pull_or_create_standard_plan(
                        scheme, code, expected_name, age_from, age_to, cover, retail
                    )
                    old_ret = Decimal('0.00')
                    action = 'CREATED'
                    created_count += 1
                else:
                    old_ret = _money(plan.main_premium or plan.premium)
                    changed_fields: list[str] = []

                    if age_to == 84:
                        new_name = _rename_75_89_to_75_84(plan.name)
                        if new_name != plan.name:
                            plan.name = new_name
                            changed_fields.append('name')
                        if plan.main_age_from != 75:
                            plan.main_age_from = 75
                            changed_fields.append('main_age_from')
                        if plan.main_age_to != 84:
                            plan.main_age_to = 84
                            changed_fields.append('main_age_to')

                    if _money(plan.main_uw_premium) == Decimal('0.00') and uw_def > Decimal('0.00'):
                        plan.main_uw_premium = uw_def
                        changed_fields.append('main_uw_premium')
                    if _money(plan.binder_rate) == Decimal('0.00'):
                        plan.binder_rate = _money(plan.main_uw_premium) or uw_def
                        changed_fields.append('binder_rate')
                    if _money(plan.wholesale_rate) == Decimal('0.00') and ws_def > Decimal('0.00'):
                        plan.wholesale_rate = ws_def
                        changed_fields.append('wholesale_rate')

                    if _money(plan.premium) != retail:
                        plan.premium = retail
                        changed_fields.append('premium')
                    if _money(plan.main_premium) != retail:
                        plan.main_premium = retail
                        changed_fields.append('main_premium')
                    if not plan.is_active:
                        plan.is_active = True
                        changed_fields.append('is_active')

                    if changed_fields:
                        plan.save(update_fields=changed_fields)
                        action = 'UPDATED'
                        updated_count += 1
                    else:
                        action = 'OK'

                if code.startswith('CNTSM7584'):
                    sm_7584_by_code[code] = plan

                touched_plans.append(plan)
                active_cnt = Policy.objects.filter(scheme=scheme, plan=plan, status='active').count()
                report_rows.append((
                    code,
                    plan.name,
                    f'{plan.main_age_from}-{plan.main_age_to}',
                    _money(plan.main_uw_premium),
                    _money(plan.wholesale_rate),
                    old_ret,
                    _money(plan.main_premium or plan.premium),
                    active_cnt,
                    action,
                ))

            # 2. Cap any remaining non-cremation CNTSM7584* / CNTFAM7584* plans (e.g. R5K, R25K)
            handled_ids = {p.pk for p in touched_plans}
            extra_7584 = (
                Plan.objects.filter(scheme=scheme, is_master_template=False)
                .filter(Q(template_code__istartswith='CNTSM7584') | Q(template_code__istartswith='CNTFAM7584'))
                .exclude(name__icontains='cremation')
                .exclude(name__icontains='85+')
                .exclude(main_age_from__gte=85)
                .exclude(pk__in=handled_ids)
                .order_by('template_code', 'id')
            )
            for ep in extra_7584:
                cf: list[str] = []
                new_name = _rename_75_89_to_75_84(ep.name)
                if new_name != ep.name:
                    ep.name = new_name
                    cf.append('name')
                if ep.main_age_from != 75:
                    ep.main_age_from = 75
                    cf.append('main_age_from')
                if ep.main_age_to != 84:
                    ep.main_age_to = 84
                    cf.append('main_age_to')
                if cf:
                    ep.save(update_fields=cf)
                    capped_extra_count += 1

            # 3. Single Member 85+ plans (reusing exact same CNTSM7584R* codes)
            for code, plan_name, cover, retail in SINGLE_MEMBER_85_PLUS_PLANS:
                uw_def, ws_def = _default_rates(code)
                source = sm_7584_by_code.get(code)
                existing_85 = (
                    Plan.objects.filter(scheme=scheme, is_master_template=False, template_code__iexact=code)
                    .filter(Q(name__icontains='85+') | Q(main_age_from__gte=85))
                    .exclude(name__icontains='cremation')
                    .order_by('id')
                    .first()
                )
                if existing_85 is None:
                    plan_85 = Plan.objects.create(
                        scheme=scheme,
                        master_plan=source.master_plan if source else None,
                        name=plan_name,
                        template_code=code,
                        underwriter='CLIENTELE',
                        policy_type=source.policy_type if source else 'cash',
                        main_cover=cover,
                        main_uw_cover=cover,
                        main_uw_premium=_money(source.main_uw_premium) if source else uw_def,
                        binder_rate=_money(source.binder_rate) if (source and _money(source.binder_rate) > 0) else uw_def,
                        wholesale_rate=_money(source.wholesale_rate) if (source and _money(source.wholesale_rate) > 0) else ws_def,
                        premium=retail,
                        main_premium=retail,
                        main_age_from=85,
                        main_age_to=99,
                        waiting_period=source.waiting_period if source else 6,
                        lapse_period=source.lapse_period if source else 2,
                        max_members=1,
                        spouses_allowed=0,
                        children_allowed=0,
                        extended_allowed=0,
                        spouse_counts_as_extended=False,
                        total_extended_and_spouse_allowed=0,
                        is_active=True,
                        is_master_template=False,
                    )
                    _clone_tiers(source, plan_85)
                    old_ret = Decimal('0.00')
                    action = 'CREATED'
                    created_count += 1
                else:
                    plan_85 = existing_85
                    old_ret = _money(plan_85.main_premium or plan_85.premium)
                    cf_85: list[str] = []
                    if plan_85.name != plan_name:
                        plan_85.name = plan_name
                        cf_85.append('name')
                    if plan_85.main_age_from != 85:
                        plan_85.main_age_from = 85
                        cf_85.append('main_age_from')
                    if plan_85.main_age_to != 99:
                        plan_85.main_age_to = 99
                        cf_85.append('main_age_to')
                    if _money(plan_85.premium) != retail:
                        plan_85.premium = retail
                        cf_85.append('premium')
                    if _money(plan_85.main_premium) != retail:
                        plan_85.main_premium = retail
                        cf_85.append('main_premium')
                    if _money(plan_85.main_uw_premium) == Decimal('0.00') and uw_def > Decimal('0.00'):
                        plan_85.main_uw_premium = uw_def
                        cf_85.append('main_uw_premium')
                    if _money(plan_85.binder_rate) == Decimal('0.00'):
                        plan_85.binder_rate = _money(plan_85.main_uw_premium) or uw_def
                        cf_85.append('binder_rate')
                    if _money(plan_85.wholesale_rate) == Decimal('0.00') and ws_def > Decimal('0.00'):
                        plan_85.wholesale_rate = ws_def
                        cf_85.append('wholesale_rate')
                    if not plan_85.is_active:
                        plan_85.is_active = True
                        cf_85.append('is_active')
                    if cf_85:
                        plan_85.save(update_fields=cf_85)
                        action = 'UPDATED'
                        updated_count += 1
                    else:
                        action = 'OK'

                touched_plans.append(plan_85)
                active_cnt = Policy.objects.filter(scheme=scheme, plan=plan_85, status='active').count()
                report_rows.append((
                    code,
                    plan_85.name,
                    f'{plan_85.main_age_from}-{plan_85.main_age_to}',
                    _money(plan_85.main_uw_premium),
                    _money(plan_85.wholesale_rate),
                    old_ret,
                    _money(plan_85.main_premium or plan_85.premium),
                    active_cnt,
                    action,
                ))

            # 4. Deactivate and hide all RMA plans on African Legacy ONLY
            rma_qs = Plan.objects.filter(scheme=scheme, is_master_template=False).filter(
                Q(underwriter__icontains='rand mutual')
                | Q(underwriter__icontains='rma')
                | Q(template_code__istartswith='RMA')
                | Q(name__istartswith='RMA')
            )
            rma_total = rma_qs.count()
            rma_deactivated = rma_qs.filter(Q(is_active=True) | Q(is_diy_visible=True)).update(
                is_active=False,
                is_diy_visible=False,
            )

            # 5. Sync active policies attached to touched plans
            touched_ids = [p.pk for p in touched_plans]
            for policy in Policy.objects.select_related('member', 'plan').filter(
                scheme=scheme, plan_id__in=touched_ids, status='active'
            ):
                old_p = _money(policy.premium_amount)
                pricing = recalculate_policy_pricing(policy, save=True)
                new_p = _money(pricing['total_premium'])
                if old_p != new_p:
                    policy_updates.append(
                        f'  {policy.effective_policy_number} ({policy.member.full_name}): '
                        f'{policy.plan.name} | R{old_p:.2f} -> R{new_p:.2f}'
                    )

            if not apply:
                transaction.set_rollback(True)

        self.stdout.write(
            f'\nPlans: created={created_count}, updated={updated_count}, '
            f'extra_75_84_capped={capped_extra_count}, rma_deactivated={rma_deactivated} (of {rma_total}), '
            f'active_policies_repriced={len(policy_updates)}'
        )
        self.stdout.write(
            f"\n{'CODE':<15} | {'PLAN NAME':<42} | {'AGE':<5} | {'UW':>7} | {'WS':>7} | "
            f"{'OLD RET':>8} | {'NEW RET':>8} | {'POLS':>4} | STATUS"
        )
        for code, pname, age_lbl, uw, ws, old_r, new_r, pol_cnt, act in report_rows:
            self.stdout.write(
                f'{code:<15} | {pname:<42} | {age_lbl:<5} | {uw:>7.2f} | {ws:>7.2f} | '
                f'{old_r:>8.2f} | {new_r:>8.2f} | {pol_cnt:>4d} | {act}'
            )

        if policy_updates:
            self.stdout.write(f'\nActive policy premium updates ({len(policy_updates)}):')
            for line in policy_updates:
                self.stdout.write(line)

        if apply:
            self.stdout.write(
                self.style.SUCCESS(f'\nAPPLIED: 36 plans synced on "{scheme.name}" (no 85+ Family plans created).')
            )
        else:
            self.stdout.write(
                self.style.WARNING('\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.')
            )
