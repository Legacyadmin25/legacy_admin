"""
Idempotent Django management command to set up MALOY FUNERAL PTY LTD under the TFSG branch:
  1. Creates (or reuses) the Scheme "MALOY FUNERAL PTY LTD" under TFSG.
  2. Creates (or syncs) the Scheme Manager user "Quinton Mac Pherson"
     (maloyfuneral@gmail.com / 0643575538), assigned to the scheme and TFSG branch.
  3. Allocates all active TFSG CLIENTELE master plans with:
       - UW & Binder rates copied verbatim from the master template
       - Wholesale Rate = round(Master Wholesale * (1 + markup_pct / 100))  [default +20%]
       - Initial Retail Rate = Maloy Wholesale Rate so the manager can add his own retail markup
       - Paid PlanMemberTier rows also marked up by +markup_pct (included R0.00 tiers stay R0.00)
     On re-runs, any custom retail selling price >= Maloy wholesale is preserved.

Usage (dry-run by default):
  python manage.py setup_maloy_funeral_scheme
  python manage.py setup_maloy_funeral_scheme --apply
  python manage.py setup_maloy_funeral_scheme --apply --reset-password
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from accounts.management.commands.import_tfsg_scheme_users import _generate_temp_password
from branches.models import Branch
from schemes.models import Plan, PlanTier, Scheme
from settings_app.models import Branch as LegacyBranch, PlanMemberTier, UserProfile


SCHEME_NAME = 'MALOY FUNERAL PTY LTD'
SCHEME_PREFIX = 'MALOY'
MANAGER_FIRST_NAME = 'Quinton'
MANAGER_LAST_NAME = 'Mac Pherson'
MANAGER_EMAIL = 'maloyfuneral@gmail.com'
MANAGER_PHONE = '0643575538'
ROLE_GROUP = 'Scheme Manager'
DEFAULT_WHOLESALE_MARKUP_PCT = Decimal('20')


def _q2(value: Decimal) -> Decimal:
    return Decimal(value or 0).quantize(Decimal('0.01'))


def calc_wholesale_with_markup(
    base_wholesale: Decimal,
    pct: Decimal = DEFAULT_WHOLESALE_MARKUP_PCT,
) -> Decimal:
    """Return round(base_wholesale * (1 + pct / 100)) rounded half-up to whole rand (.00)."""
    ws = _q2(base_wholesale)
    if ws <= Decimal('0.00'):
        return Decimal('0.00')
    factor = Decimal('1') + (Decimal(pct) / Decimal('100'))
    marked = (ws * factor).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    return _q2(marked)


def _load_clientele_masters(branch: Branch) -> list[Plan]:
    """Load and deduplicate active CLIENTELE master templates for the target branch."""
    masters_qs = (
        Plan.objects.select_related('scheme')
        .filter(is_master_template=True, is_active=True, underwriter__iexact='CLIENTELE')
        .filter(Q(master_branch=branch) | Q(scheme__branch=branch))
        .order_by('id')
    )
    master_candidates = list(masters_qs)
    if not master_candidates:
        master_candidates = list(
            Plan.objects.select_related('scheme')
            .filter(
                is_master_template=True,
                is_active=True,
                catalog_scope='global',
                underwriter__iexact='CLIENTELE',
            )
            .order_by('id')
        )
    if not master_candidates:
        raise CommandError(
            f'No active CLIENTELE master plans found for branch "{branch.name}".'
        )

    master_candidates.sort(
        key=lambda p: (
            0 if (p.scheme_id and 'master templates' in (p.scheme.name or '').lower()) else 1,
            p.pk,
        )
    )
    deduped: list[Plan] = []
    seen_keys: set[str] = set()
    for mp in master_candidates:
        code = (mp.template_code or '').strip().upper()
        name_key = (mp.name or '').strip().lower()
        dedup_key = f'CODE:{code}' if code else f'NAME:{name_key}'
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        deduped.append(mp)
    return deduped


def _find_existing_scheme_plan(
    source: Plan,
    by_master_id: dict[int, Plan],
    by_code: dict[str, list[Plan]],
    by_name: dict[str, Plan],
) -> Plan | None:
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
    return (
        by_master_id.get(source.pk)
        or (by_name.get(name_key) if name_key else None)
        or code_match
    )


class Command(BaseCommand):
    help = (
        'Create/sync MALOY FUNERAL PTY LTD under TFSG with Scheme Manager Quinton Mac Pherson '
        'and allocate all active CLIENTELE master plans at Clientele Wholesale + 20%.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--branch',
            default='TFSG',
            help='Target branch name or code (default: TFSG).',
        )
        parser.add_argument(
            '--markup-pct',
            default='20',
            help='Percentage added on top of Clientele wholesale rate (default: 20).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all changes to the database (default is dry-run with rollback).',
        )
        parser.add_argument(
            '--reset-password',
            action='store_true',
            help='When combined with --apply, issue a new temporary password for an existing user.',
        )

    def handle(self, *args, **options):
        branch_name = (options['branch'] or 'TFSG').strip()
        apply = bool(options['apply'])
        reset_password = bool(options['reset_password'])
        try:
            markup_pct = Decimal(str(options['markup_pct']).strip())
        except (InvalidOperation, ValueError) as exc:
            raise CommandError(f'Invalid --markup-pct value: {options["markup_pct"]!r}') from exc
        if markup_pct < Decimal('0'):
            raise CommandError('--markup-pct must be >= 0.')

        branch = (
            Branch.objects.filter(name__iexact=branch_name).first()
            or Branch.objects.filter(code__iexact=branch_name).first()
        )
        if not branch:
            available = list(Branch.objects.values_list('name', flat=True).order_by('name'))
            raise CommandError(f'Branch "{branch_name}" not found. Available branches: {available}')

        master_plans = _load_clientele_masters(branch)
        master_ids = [m.pk for m in master_plans]

        member_tiers_by_master: dict[int, list[PlanMemberTier]] = defaultdict(list)
        for t in PlanMemberTier.objects.filter(plan_id__in=master_ids).order_by('id'):
            member_tiers_by_master[t.plan_id].append(t)

        legacy_tiers_by_master: dict[int, list[PlanTier]] = defaultdict(list)
        for pt in PlanTier.objects.filter(plan_id__in=master_ids).order_by('id'):
            legacy_tiers_by_master[pt.plan_id].append(pt)

        legacy_branch = LegacyBranch.objects.filter(name__iexact=branch.name).first()
        User = get_user_model()
        mode = 'APPLY' if apply else 'DRY-RUN'

        self.stdout.write(
            self.style.NOTICE(
                f'=== MALOY FUNERAL Setup ({mode}) | Branch: {branch.name} (id={branch.pk}) '
                f'| Wholesale Markup: +{markup_pct}% | CLIENTELE Masters: {len(master_plans)} ==='
            )
        )

        scheme_status = ''
        user_status = ''
        temp_pw_display = ''
        created_plans = 0
        updated_plans = 0
        unchanged_plans = 0
        created_member_tiers = 0
        updated_member_tiers = 0
        created_legacy_tiers = 0
        sample_rows: list[tuple[str, str, Decimal, Decimal, Decimal, Decimal, Decimal]] = []

        with transaction.atomic():
            # 1. Scheme create / sync
            scheme = Scheme.objects.filter(name__iexact=SCHEME_NAME).first()
            if scheme is not None:
                if scheme.branch_id != branch.pk:
                    raise CommandError(
                        f'Scheme "{scheme.name}" already exists under branch '
                        f'"{scheme.branch.name}" (expected "{branch.name}").'
                    )
                s_fields: list[str] = []
                if not scheme.active:
                    scheme.active = True
                    s_fields.append('active')
                if not scheme.allow_direct_retail_pricing:
                    scheme.allow_direct_retail_pricing = True
                    s_fields.append('allow_direct_retail_pricing')
                for attr, val in (
                    ('prefix', SCHEME_PREFIX),
                    ('owner_first_name', MANAGER_FIRST_NAME),
                    ('owner_last_name', MANAGER_LAST_NAME),
                    ('email', MANAGER_EMAIL),
                    ('phone', MANAGER_PHONE),
                ):
                    if not (getattr(scheme, attr, '') or '').strip():
                        setattr(scheme, attr, val)
                        s_fields.append(attr)
                if s_fields:
                    scheme.save(update_fields=s_fields)
                    scheme_status = f'UPDATED ({", ".join(s_fields)})'
                else:
                    scheme_status = 'EXISTS (UNCHANGED)'
            else:
                scheme = Scheme.objects.create(
                    branch=branch,
                    name=SCHEME_NAME,
                    prefix=SCHEME_PREFIX,
                    registration_no='PENDING',
                    fsp_number='0',
                    owner_first_name=MANAGER_FIRST_NAME,
                    owner_last_name=MANAGER_LAST_NAME,
                    email=MANAGER_EMAIL,
                    phone=MANAGER_PHONE,
                    debit_order_no='PENDING',
                    account_no='PENDING',
                    allow_direct_retail_pricing=True,
                    active=True,
                )
                scheme_status = 'CREATED'

            # 2. Scheme Manager user create / sync
            group, _ = Group.objects.get_or_create(name=ROLE_GROUP)
            user = (
                User.objects.filter(Q(email__iexact=MANAGER_EMAIL) | Q(username__iexact=MANAGER_EMAIL))
                .order_by('id')
                .first()
            )
            if user is not None:
                u_fields: list[str] = []
                if not user.is_active:
                    user.is_active = True
                    u_fields.append('is_active')
                if user.branch_id is None:
                    user.branch = branch
                    u_fields.append('branch')
                if not (user.first_name or '').strip():
                    user.first_name = MANAGER_FIRST_NAME
                    u_fields.append('first_name')
                if not (user.last_name or '').strip():
                    user.last_name = MANAGER_LAST_NAME
                    u_fields.append('last_name')
                if not (user.phone or '').strip():
                    user.phone = MANAGER_PHONE
                    u_fields.append('phone')
                if reset_password:
                    temp_pw = _generate_temp_password(12)
                    user.set_password(temp_pw)
                    u_fields.append('password')
                    temp_pw_display = temp_pw if apply else '<GENERATED ON --apply>'
                    user_status = 'PASSWORD RESET'
                else:
                    temp_pw_display = '<UNCHANGED - EXISTING USER>'
                    user_status = 'UPDATED' if u_fields else 'EXISTS (SYNCED)'
                if u_fields:
                    user.save(update_fields=u_fields)
            else:
                temp_pw = _generate_temp_password(12)
                user = User(
                    username=MANAGER_EMAIL,
                    email=MANAGER_EMAIL,
                    first_name=MANAGER_FIRST_NAME,
                    last_name=MANAGER_LAST_NAME,
                    phone=MANAGER_PHONE,
                    branch=branch,
                    is_active=True,
                )
                user.set_password(temp_pw)
                user.save()
                temp_pw_display = temp_pw if apply else '<GENERATED ON --apply>'
                user_status = 'CREATED'

            user.groups.add(group)
            user.assigned_schemes.add(scheme)

            profile, _ = UserProfile.objects.get_or_create(user=user)
            if legacy_branch and profile.branch_id is None:
                profile.branch = legacy_branch
                profile.save(update_fields=['branch'])

            # 3. Allocate / sync active CLIENTELE master plans at Wholesale + markup_pct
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

            for source in master_plans:
                code = (source.template_code or '').strip().upper()
                eff_uw = _q2(source.effective_net_risk_rate)
                eff_binder = _q2(source.effective_binder_rate)
                base_ws = _q2(source.effective_wholesale_rate)
                maloy_ws = calc_wholesale_with_markup(base_ws, markup_pct)

                existing = _find_existing_scheme_plan(source, by_master_id, by_code, by_name)

                if existing is not None:
                    p_fields: list[str] = []
                    if existing.master_plan_id != source.pk:
                        existing.master_plan = source
                        p_fields.append('master_plan')
                    if existing.master_branch_id != branch.pk:
                        existing.master_branch = branch
                        p_fields.append('master_branch')
                    if code and not (existing.template_code or '').strip():
                        existing.template_code = code
                        p_fields.append('template_code')
                    if _q2(existing.main_uw_premium) != eff_uw:
                        existing.main_uw_premium = eff_uw
                        p_fields.append('main_uw_premium')
                    if _q2(existing.binder_rate) != eff_binder:
                        existing.binder_rate = eff_binder
                        p_fields.append('binder_rate')
                    if _q2(existing.wholesale_rate) != maloy_ws:
                        existing.wholesale_rate = maloy_ws
                        p_fields.append('wholesale_rate')

                    # Preserve custom retail price if >= new Maloy wholesale; only raise if below.
                    cur_retail = _q2(existing.effective_retail_rate)
                    if cur_retail < maloy_ws:
                        existing.premium = maloy_ws
                        existing.main_premium = maloy_ws
                        p_fields.extend(['premium', 'main_premium'])
                        final_retail = maloy_ws
                    else:
                        final_retail = cur_retail

                    if p_fields:
                        existing.save(update_fields=p_fields)
                        updated_plans += 1
                    else:
                        unchanged_plans += 1

                    # Sync PlanMemberTier rows
                    existing_tiers = {
                        (t.user_type, t.age_from, t.age_to, _q2(t.cover)): t
                        for t in PlanMemberTier.objects.filter(plan=existing)
                    }
                    for src_tier in member_tiers_by_master.get(source.pk, ()):
                        t_key = (src_tier.user_type, src_tier.age_from, src_tier.age_to, _q2(src_tier.cover))
                        src_t_ws = _q2(src_tier.wholesale_rate)
                        new_t_ws = calc_wholesale_with_markup(src_t_ws, markup_pct) if src_t_ws > 0 else Decimal('0.00')
                        cur_tier = existing_tiers.get(t_key)
                        if cur_tier is None:
                            new_t_prem = new_t_ws if new_t_ws > 0 else Decimal('0.00')
                            PlanMemberTier.objects.create(
                                plan=existing,
                                user_type=src_tier.user_type,
                                age_from=src_tier.age_from,
                                age_to=src_tier.age_to,
                                cover=src_tier.cover,
                                premium=new_t_prem,
                                underwriter_cover=src_tier.underwriter_cover,
                                underwriter_premium=src_tier.underwriter_premium,
                                binder_rate=src_tier.binder_rate,
                                wholesale_rate=new_t_ws,
                                extended_commission=src_tier.extended_commission,
                            )
                            created_member_tiers += 1
                        else:
                            t_fields: list[str] = []
                            if _q2(cur_tier.underwriter_premium) != _q2(src_tier.underwriter_premium):
                                cur_tier.underwriter_premium = src_tier.underwriter_premium
                                t_fields.append('underwriter_premium')
                            if _q2(cur_tier.binder_rate) != _q2(src_tier.binder_rate):
                                cur_tier.binder_rate = src_tier.binder_rate
                                t_fields.append('binder_rate')
                            if _q2(cur_tier.wholesale_rate) != new_t_ws:
                                cur_tier.wholesale_rate = new_t_ws
                                t_fields.append('wholesale_rate')
                            if new_t_ws > 0 and _q2(cur_tier.premium) < new_t_ws:
                                cur_tier.premium = new_t_ws
                                t_fields.append('premium')
                            if t_fields:
                                cur_tier.save(update_fields=t_fields)
                                updated_member_tiers += 1
                else:
                    final_retail = maloy_ws
                    new_plan = Plan.objects.create(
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
                        main_premium=maloy_ws,
                        premium=maloy_ws,
                        main_uw_cover=source.main_uw_cover,
                        main_uw_premium=eff_uw,
                        binder_rate=eff_binder,
                        wholesale_rate=maloy_ws,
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
                    created_plans += 1

                    mt_batch: list[PlanMemberTier] = []
                    for src_tier in member_tiers_by_master.get(source.pk, ()):
                        src_t_ws = _q2(src_tier.wholesale_rate)
                        new_t_ws = calc_wholesale_with_markup(src_t_ws, markup_pct) if src_t_ws > 0 else Decimal('0.00')
                        new_t_prem = new_t_ws if new_t_ws > 0 else Decimal('0.00')
                        mt_batch.append(
                            PlanMemberTier(
                                plan=new_plan,
                                user_type=src_tier.user_type,
                                age_from=src_tier.age_from,
                                age_to=src_tier.age_to,
                                cover=src_tier.cover,
                                premium=new_t_prem,
                                underwriter_cover=src_tier.underwriter_cover,
                                underwriter_premium=src_tier.underwriter_premium,
                                binder_rate=src_tier.binder_rate,
                                wholesale_rate=new_t_ws,
                                extended_commission=src_tier.extended_commission,
                            )
                        )
                    if mt_batch:
                        PlanMemberTier.objects.bulk_create(mt_batch, batch_size=200)
                        created_member_tiers += len(mt_batch)

                    lt_batch = [
                        PlanTier(
                            plan=new_plan,
                            user_type=pt.user_type,
                            age_from=pt.age_from,
                            age_to=pt.age_to,
                            cover_amount=pt.cover_amount,
                            premium_amount=pt.premium_amount,
                            uw_cover=pt.uw_cover,
                            uw_premium=pt.uw_premium,
                            tier_admin_fee=pt.tier_admin_fee,
                            description=pt.description,
                        )
                        for pt in legacy_tiers_by_master.get(source.pk, ())
                    ]
                    if lt_batch:
                        PlanTier.objects.bulk_create(lt_batch, batch_size=200)
                        created_legacy_tiers += len(lt_batch)

                if len(sample_rows) < 15:
                    sample_rows.append(
                        (code or '-', source.name, eff_uw, eff_binder, base_ws, maloy_ws, final_retail)
                    )

            scheme_id_display = scheme.pk
            if not apply:
                transaction.set_rollback(True)

        self.stdout.write(f'\nScheme: {SCHEME_NAME} (id={scheme_id_display}, branch={branch.name}) -> {scheme_status}')
        self.stdout.write(
            f'Manager [{user_status}]: {MANAGER_FIRST_NAME} {MANAGER_LAST_NAME} | '
            f'Role: {ROLE_GROUP} | Username/Email: {MANAGER_EMAIL} | '
            f'Phone: {MANAGER_PHONE} | Temporary Password: {temp_pw_display}'
        )
        self.stdout.write(
            f'Plans: created={created_plans}, updated={updated_plans}, unchanged={unchanged_plans} '
            f'| MemberTiers: created={created_member_tiers}, updated={updated_member_tiers} '
            f'| LegacyTiers: created={created_legacy_tiers}'
        )

        if sample_rows:
            self.stdout.write(f'\nSample plans (first {len(sample_rows)}):')
            self.stdout.write(
                f"{'CODE':<16} | {'PLAN NAME':<44} | {'UW':>7} | {'BINDER':>7} | "
                f"{'BASE WS':>8} | {'MALOY WS':>8} | {'RETAIL':>8}"
            )
            for code, pname, uw, binder, base_ws, maloy_ws, retail in sample_rows:
                self.stdout.write(
                    f'{code:<16} | {pname[:44]:<44} | {uw:>7.2f} | {binder:>7.2f} | '
                    f'{base_ws:>8.2f} | {maloy_ws:>8.2f} | {retail:>8.2f}'
                )

        if apply:
            self.stdout.write(
                self.style.SUCCESS(
                    f'\nAPPLIED: {SCHEME_NAME} configured under "{branch.name}" '
                    f'with {created_plans + updated_plans + unchanged_plans} CLIENTELE plans (+{markup_pct}% wholesale).'
                )
            )
        else:
            self.stdout.write(
                self.style.WARNING(
                    '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
                )
            )
