"""
Django management command to allocate active branch Master Plans (e.g. CLIENTELE
under TFSG — Master Templates) to every sellable scheme in the target branch:
  - Links any existing unlinked scheme plans (matched by template_code or name)
    to their corresponding master plan without creating duplicates.
  - Bulk-creates any missing scheme plans with all rules, pricing tiers,
    PlanMemberTier rows, and PlanTier rows.

Usage (dry-run by default):
  python manage.py allocate_branch_master_plans --branch TFSG --underwriter CLIENTELE
  python manage.py allocate_branch_master_plans --branch TFSG --underwriter CLIENTELE --apply
  python manage.py allocate_branch_master_plans --branch TFSG --schemes "Amabinda,Maake" --apply
"""

from __future__ import annotations

from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from branches.models import Branch
from schemes.models import Plan, PlanTier, Scheme
from settings_app.models import PlanMemberTier


class Command(BaseCommand):
    help = 'Allocate active branch Master Plans (e.g. CLIENTELE) to all sellable schemes in a branch.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--branch',
            default='TFSG',
            help='Target branch name (default: TFSG).',
        )
        parser.add_argument(
            '--underwriter',
            default='CLIENTELE',
            help='Filter master plans by underwriter (default: CLIENTELE; pass ALL for every active master).',
        )
        parser.add_argument(
            '--schemes',
            default='',
            help='Optional comma-separated list of scheme names to limit allocation to.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all changes to the database (default is dry-run with zero DB writes).',
        )

    def handle(self, *args, **options):
        branch_name = (options['branch'] or 'TFSG').strip()
        underwriter_filter = (options['underwriter'] or 'CLIENTELE').strip()
        schemes_raw = (options['schemes'] or '').strip()
        apply = bool(options['apply'])

        branch = Branch.objects.filter(name__iexact=branch_name).first()
        if not branch:
            raise CommandError(f'Branch "{branch_name}" not found.')

        # 1. Load active master plans scoped to this branch (fallback to global if none).
        masters_qs = (
            Plan.objects.select_related('scheme')
            .filter(is_master_template=True, is_active=True)
            .filter(Q(master_branch=branch) | Q(scheme__branch=branch))
            .order_by('id')
        )
        if underwriter_filter.upper() != 'ALL':
            masters_qs = masters_qs.filter(underwriter__iexact=underwriter_filter)
        master_candidates = list(masters_qs)

        if not master_candidates:
            global_qs = (
                Plan.objects.select_related('scheme')
                .filter(is_master_template=True, is_active=True, catalog_scope='global')
                .order_by('id')
            )
            if underwriter_filter.upper() != 'ALL':
                global_qs = global_qs.filter(underwriter__iexact=underwriter_filter)
            master_candidates = list(global_qs)

        if not master_candidates:
            raise CommandError(
                f'No active master plans found for branch "{branch.name}" '
                f'(underwriter={underwriter_filter}).'
            )

        # 2. Deduplicate by (template_code or lower name), preferring Master Templates container schemes.
        master_candidates.sort(
            key=lambda p: (
                0 if (p.scheme_id and 'master templates' in (p.scheme.name or '').lower()) else 1,
                p.pk,
            )
        )
        master_plans: list[Plan] = []
        seen_keys: set[str] = set()
        for mp in master_candidates:
            code = (mp.template_code or '').strip().upper()
            name_key = (mp.name or '').strip().lower()
            dedup_key = f'CODE:{code}' if code else f'NAME:{name_key}'
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            master_plans.append(mp)

        # 3. Resolve target sellable schemes under this branch.
        master_scheme_ids = {m.scheme_id for m in master_plans if m.scheme_id}
        target_schemes_qs = (
            Scheme.objects.filter(branch=branch)
            .exclude(pk__in=master_scheme_ids)
            .exclude(name__icontains='Master Templates')
            .order_by('name')
        )
        target_schemes = list(target_schemes_qs)

        if schemes_raw:
            wanted = [s.strip() for s in schemes_raw.split(',') if s.strip()]
            by_lower = {s.name.strip().lower(): s for s in target_schemes}
            missing = [w for w in wanted if w.lower() not in by_lower]
            if missing:
                raise CommandError(
                    f'Scheme(s) not found under branch "{branch.name}": {", ".join(missing)}'
                )
            target_schemes = [by_lower[w.lower()] for w in wanted]

        if not target_schemes:
            raise CommandError(f'No sellable schemes found under branch "{branch.name}".')

        # 4. Preload master PlanMemberTier and PlanTier rows in 2 queries.
        master_ids = [m.pk for m in master_plans]
        member_tiers_by_master: dict[int, list[PlanMemberTier]] = defaultdict(list)
        for t in PlanMemberTier.objects.filter(plan_id__in=master_ids).order_by('id'):
            member_tiers_by_master[t.plan_id].append(t)

        legacy_tiers_by_master: dict[int, list[PlanTier]] = defaultdict(list)
        for pt in PlanTier.objects.filter(plan_id__in=master_ids).order_by('id'):
            legacy_tiers_by_master[pt.plan_id].append(pt)

        mode = 'APPLIED' if apply else 'DRY_RUN'
        self.stdout.write(
            f'Running allocate_branch_master_plans ({mode}) on branch "{branch.name}" '
            f'| underwriter={underwriter_filter} | master_plans={len(master_plans)} '
            f'| schemes={len(target_schemes)}'
        )

        total_created = 0
        total_linked = 0
        total_already_ok = 0
        total_member_tiers = 0
        total_legacy_tiers = 0

        for scheme in target_schemes:
            existing_plans = list(
                Plan.objects.filter(scheme=scheme, is_master_template=False).order_by('id')
            )
            by_master_id: dict[int, Plan] = {}
            by_code: dict[str, list[Plan]] = {}
            by_name: dict[str, Plan] = {}
            for ep in existing_plans:
                if ep.master_plan_id:
                    by_master_id.setdefault(ep.master_plan_id, ep)
                ep_code = (ep.template_code or '').strip().upper()
                if ep_code:
                    by_code.setdefault(ep_code, []).append(ep)
                ep_name = (ep.name or '').strip().lower()
                if ep_name:
                    by_name.setdefault(ep_name, ep)

            plans_to_link: list[Plan] = []
            new_plans_with_source: list[tuple[Plan, Plan]] = []
            scheme_already_ok = 0

            for source in master_plans:
                code = (source.template_code or '').strip().upper()
                name_key = (source.name or '').strip().lower()
                source_group = (source.plan_type_group or '').strip().lower()
                code_match = None
                if code:
                    for candidate in by_code.get(code, []):
                        cand_group = (candidate.plan_type_group or '').strip().lower()
                        if not cand_group or cand_group == source_group:
                            code_match = candidate
                            break
                existing = (
                    by_master_id.get(source.pk)
                    or (by_name.get(name_key) if name_key else None)
                    or code_match
                )
                if existing is not None:
                    if existing.master_plan_id != source.pk or existing.master_branch_id != branch.pk:
                        existing.master_plan = source
                        existing.master_branch = branch
                        if code and not (existing.template_code or '').strip():
                            existing.template_code = code
                        plans_to_link.append(existing)
                    else:
                        scheme_already_ok += 1
                    continue

                eff_binder = source.effective_binder_rate
                eff_wholesale = source.effective_wholesale_rate
                eff_retail = source.effective_retail_rate
                new_plan = Plan(
                    name=(source.name or '').strip(),
                    plan_type_group=source.plan_type_group,
                    template_code=code,
                    is_master_template=False,
                    is_wholesale=False,
                    catalog_scope='branch',
                    master_branch=branch,
                    master_plan=source,
                    description=source.description,
                    policy_type=source.policy_type,
                    scheme=scheme,
                    underwriter=source.underwriter,
                    min_age=source.min_age,
                    max_age=source.max_age,
                    main_cover=source.main_cover,
                    main_premium=eff_retail,
                    premium=eff_retail,
                    main_uw_cover=source.main_uw_cover,
                    main_uw_premium=source.main_uw_premium,
                    binder_rate=eff_binder,
                    wholesale_rate=eff_wholesale,
                    main_age_from=source.main_age_from,
                    main_age_to=source.main_age_to,
                    waiting_period=source.waiting_period,
                    lapse_period=source.lapse_period,
                    max_members=source.max_members,
                    dependent_min_age=source.dependent_min_age,
                    dependent_max_age=source.dependent_max_age,
                    spouses_allowed=source.spouses_allowed,
                    children_allowed=source.children_allowed,
                    extended_allowed=source.extended_allowed,
                    spouse_counts_as_extended=source.spouse_counts_as_extended,
                    total_extended_and_spouse_allowed=source.total_extended_and_spouse_allowed,
                    joining_fee=source.joining_fee,
                    admin_fee=source.admin_fee,
                    cash_payout=source.cash_payout,
                    agent_commission=source.agent_commission,
                    office_fee=source.office_fee,
                    scheme_fee=source.scheme_fee,
                    manager_fee=source.manager_fee,
                    loyalty_programme=source.loyalty_programme,
                    other_fees=source.other_fees,
                    service_fee=source.service_fee,
                    penalty_fee=source.penalty_fee,
                    terms_text=source.terms_text,
                    is_active=True,
                    is_diy_visible=source.is_diy_visible,
                )
                new_plans_with_source.append((new_plan, source))

            scheme_created = len(new_plans_with_source)
            scheme_linked = len(plans_to_link)
            scheme_mt_count = sum(len(member_tiers_by_master.get(src.pk, ())) for _, src in new_plans_with_source)
            scheme_lt_count = sum(len(legacy_tiers_by_master.get(src.pk, ())) for _, src in new_plans_with_source)

            if apply and (plans_to_link or new_plans_with_source):
                with transaction.atomic():
                    if plans_to_link:
                        Plan.objects.bulk_update(
                            plans_to_link,
                            ['master_plan', 'master_branch', 'template_code'],
                            batch_size=200,
                        )
                    if new_plans_with_source:
                        Plan.objects.bulk_create(
                            [p for p, _ in new_plans_with_source],
                            batch_size=200,
                        )
                        # Re-query created PKs safely for MariaDB/MySQL (no INSERT RETURNING).
                        created_master_ids = [src.pk for _, src in new_plans_with_source]
                        master_to_new_id = dict(
                            Plan.objects.filter(
                                scheme=scheme,
                                master_plan_id__in=created_master_ids,
                                is_master_template=False,
                            ).values_list('master_plan_id', 'id')
                        )

                        mt_to_create: list[PlanMemberTier] = []
                        lt_to_create: list[PlanTier] = []
                        for _, src in new_plans_with_source:
                            new_pid = master_to_new_id.get(src.pk)
                            if not new_pid:
                                continue
                            for tier in member_tiers_by_master.get(src.pk, ()):
                                mt_to_create.append(PlanMemberTier(
                                    plan_id=new_pid,
                                    user_type=tier.user_type,
                                    age_from=tier.age_from,
                                    age_to=tier.age_to,
                                    cover=tier.cover,
                                    premium=tier.premium,
                                    underwriter_cover=tier.underwriter_cover,
                                    underwriter_premium=tier.underwriter_premium,
                                    binder_rate=tier.binder_rate,
                                    wholesale_rate=tier.wholesale_rate,
                                    extended_commission=tier.extended_commission,
                                ))
                            for pt in legacy_tiers_by_master.get(src.pk, ()):
                                lt_to_create.append(PlanTier(
                                    plan_id=new_pid,
                                    user_type=pt.user_type,
                                    age_from=pt.age_from,
                                    age_to=pt.age_to,
                                    cover_amount=pt.cover_amount,
                                    premium_amount=pt.premium_amount,
                                    uw_cover=pt.uw_cover,
                                    uw_premium=pt.uw_premium,
                                    tier_admin_fee=pt.tier_admin_fee,
                                    description=pt.description,
                                ))
                        if mt_to_create:
                            PlanMemberTier.objects.bulk_create(mt_to_create, batch_size=500)
                        if lt_to_create:
                            PlanTier.objects.bulk_create(lt_to_create, batch_size=500)

            total_created += scheme_created
            total_linked += scheme_linked
            total_already_ok += scheme_already_ok
            total_member_tiers += scheme_mt_count
            total_legacy_tiers += scheme_lt_count

            self.stdout.write(
                f'  [{scheme.name}] created={scheme_created}, linked={scheme_linked}, already_ok={scheme_already_ok}'
            )

        self.stdout.write(self.style.SUCCESS(f'allocate_branch_master_plans finished ({mode})'))
        self.stdout.write(f'  Schemes processed : {len(target_schemes)}')
        self.stdout.write(f'  Master plans      : {len(master_plans)}')
        self.stdout.write(f'  Plans created     : {total_created}')
        self.stdout.write(f'  Plans linked      : {total_linked}')
        self.stdout.write(f'  Already linked    : {total_already_ok}')
        self.stdout.write(f'  Tiers created     : member={total_member_tiers}, legacy={total_legacy_tiers}')
