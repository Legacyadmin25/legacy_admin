"""
Central Plan Code & Rules Registry Service.

Provides one canonical point to:
  1. Resolve plans and underwriting rules by standardized Plan Code (`Plan.template_code`)
     with strict per-branch & per-underwriter isolation
  2. Return strictly role-gated rule & pricing payloads (never leaking Net Risk / Binder rates)
  3. Pull / clone an exact Central Master Plan (by master_plan_id or code + underwriter + branch)
     into any Scheme
  4. Sync updated underwriting/eligibility rules from a Master Plan to derived Scheme plans
     without overwriting the Scheme's client-facing Retail Selling Price
"""
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q

from config.permissions import get_user_schemes, user_has_role
from schemes.models import Plan, PlanTier
from settings_app.models import PlanMemberTier


def normalize_plan_code(code):
    return (code or '').strip().upper()


def _pricing_visibility(user):
    if user is None:
        return True, True
    if user.is_superuser or user_has_role(user, 'Administrator', 'Finance Officer', 'Compliance Auditor'):
        return True, True
    if user_has_role(user, 'Branch Owner'):
        return False, True
    return False, False


def _is_global_catalog_viewer(user):
    return user is None or user.is_superuser or user_has_role(
        user, 'Administrator', 'Finance Officer', 'Compliance Auditor'
    )


def _branch_isolation_q(branch_id):
    """
    A branch may ONLY access:
      - Explicitly Global master templates (`is_master_template=True, catalog_scope='global'`)
      - Plans owned by its own branch (`master_branch_id=branch_id` or `scheme__branch_id=branch_id`)
    NEVER another branch's branch-specific master plans or binder rates.
    """
    q = Q(is_master_template=True, catalog_scope='global')
    if branch_id:
        q |= Q(master_branch_id=branch_id) | Q(scheme__branch_id=branch_id)
    return q


def can_user_access_catalog_plan(user, plan):
    """Strict RBAC & cross-branch isolation check for a catalog / master Plan."""
    if _is_global_catalog_viewer(user):
        return True
    if user_has_role(user, 'Branch Owner'):
        if plan.is_master_template and plan.catalog_scope == 'global':
            return True
        user_branch_id = getattr(user, 'branch_id', None)
        if not user_branch_id:
            return False
        plan_branch_id = plan.master_branch_id or (plan.scheme.branch_id if plan.scheme_id else None)
        return plan_branch_id == user_branch_id
    # Scheme Managers / others may only see plans inside their own assigned schemes
    return get_user_schemes(user).filter(pk=plan.scheme_id).exists()


def get_central_catalog_plans(
    user=None,
    search='',
    underwriter='',
    branch_id=None,
    plan_type_group='',
    master_only=False,
):
    """
    Return catalog plans that have a Plan Code (`template_code`), strictly isolated by role & branch.
    """
    qs = Plan.objects.select_related('scheme', 'scheme__branch', 'master_branch', 'master_plan').exclude(template_code='')

    if not _is_global_catalog_viewer(user):
        if user_has_role(user, 'Branch Owner'):
            qs = qs.filter(_branch_isolation_q(getattr(user, 'branch_id', None)))
        else:
            qs = qs.filter(scheme__in=get_user_schemes(user))

    if branch_id:
        b_str = str(branch_id).strip().lower()
        if b_str == 'global':
            qs = qs.filter(catalog_scope='global', is_master_template=True)
        elif b_str.isdigit():
            b_pk = int(b_str)
            qs = qs.filter(Q(master_branch_id=b_pk) | Q(scheme__branch_id=b_pk))

    if master_only:
        qs = qs.filter(Q(is_master_template=True) | Q(is_wholesale=True))

    if search:
        term = search.strip()
        qs = qs.filter(
            Q(template_code__icontains=term)
            | Q(name__icontains=term)
            | Q(plan_type_group__icontains=term)
            | Q(description__icontains=term)
            | Q(scheme__name__icontains=term)
            | Q(underwriter__icontains=term)
        )

    if underwriter:
        qs = qs.filter(underwriter__iexact=underwriter.strip())

    if plan_type_group:
        qs = qs.filter(plan_type_group__iexact=plan_type_group.strip())

    return qs.order_by('-is_master_template', 'catalog_scope', 'underwriter', 'template_code', 'name')


def resolve_plan_by_code(
    plan_code='',
    scheme=None,
    branch=None,
    underwriter='',
    prefer_master=False,
    master_plan_id=None,
    user=None,
):
    """
    Resolve a Plan by exact `master_plan_id` or standardized Plan Code (`template_code`),
    strictly enforcing per-branch isolation and optional Underwriter matching.
    """
    branch_id = getattr(branch, 'pk', branch) if branch is not None else None
    if not branch_id and scheme is not None:
        branch_id = getattr(scheme, 'branch_id', None)

    if master_plan_id:
        plan = Plan.objects.select_related('scheme', 'scheme__branch', 'master_branch', 'master_plan').filter(
            pk=master_plan_id
        ).first()
        if not plan:
            return None
        if user is not None and not can_user_access_catalog_plan(user, plan):
            raise PermissionDenied('You do not have access to this branch master plan.')
        is_exec_admin = user is not None and (user.is_superuser or user_has_role(user, 'Administrator'))
        if branch_id and plan.catalog_scope != 'global' and not is_exec_admin:
            plan_branch_id = plan.master_branch_id or (plan.scheme.branch_id if plan.scheme_id else None)
            if plan_branch_id and plan_branch_id != branch_id:
                raise PermissionDenied('This master plan is isolated to a different branch.')
        return plan

    code = normalize_plan_code(plan_code)
    if not code:
        return None

    base = Plan.objects.select_related('scheme', 'scheme__branch', 'master_branch', 'master_plan').filter(
        template_code__iexact=code
    )
    if underwriter:
        base = base.filter(underwriter__iexact=underwriter.strip())

    # Apply strict role/branch isolation so one branch NEVER resolves another branch's private master plan
    if user is not None and not _is_global_catalog_viewer(user):
        if user_has_role(user, 'Branch Owner'):
            base = base.filter(_branch_isolation_q(getattr(user, 'branch_id', None)))
        else:
            base = base.filter(scheme__in=get_user_schemes(user))
    elif branch_id:
        base = base.filter(_branch_isolation_q(branch_id))

    active = base.filter(is_active=True)

    if prefer_master:
        if branch_id:
            match = active.filter(
                is_master_template=True,
                catalog_scope='branch',
            ).filter(Q(master_branch_id=branch_id) | Q(scheme__branch_id=branch_id)).first()
            if match:
                return match
        match = active.filter(is_master_template=True, catalog_scope='global').first()
        if match:
            return match
        match = active.filter(is_master_template=True).first()
        if match:
            return match
        if branch_id:
            match = active.filter(is_wholesale=True).filter(
                Q(master_branch_id=branch_id) | Q(scheme__branch_id=branch_id)
            ).first()
            if match:
                return match
        match = active.filter(is_wholesale=True).first()
        if match:
            return match
        if scheme is not None:
            match = active.filter(scheme=scheme).first()
            if match:
                return match
        return active.first() or base.first()

    # Operational lookup (scheme -> own branch -> global master)
    if scheme is not None:
        match = active.filter(scheme=scheme).first()
        if match:
            return match
    if branch_id:
        match = active.filter(
            Q(master_branch_id=branch_id) | Q(scheme__branch_id=branch_id)
        ).order_by('-is_master_template', '-is_wholesale', 'id').first()
        if match:
            return match
    match = active.filter(is_master_template=True, catalog_scope='global').first()
    if match:
        return match
    return active.first() or base.first()


def get_plan_rules_payload(plan, user=None):
    """
    Build a structured dictionary of a plan's rules and member tiers,
    strictly filtered by the caller's role confidentiality tier.
    """
    can_see_net_risk, can_see_binder = _pricing_visibility(user)
    eff_branch = plan.effective_branch

    payload = {
        'id': plan.pk,
        'template_code': plan.template_code or '',
        'name': plan.name,
        'plan_type_group': plan.plan_type_group or '',
        'description': plan.description or '',
        'policy_type': plan.policy_type or 'service',
        'scheme_id': plan.scheme_id,
        'scheme_name': plan.scheme.name if plan.scheme_id else '',
        'catalog_scope': plan.catalog_scope,
        'branch_id': eff_branch.pk if eff_branch else None,
        'branch_name': eff_branch.name if eff_branch else 'Global',
        'is_master_template': bool(plan.is_master_template),
        'is_wholesale': bool(plan.is_wholesale),
        'is_active': bool(plan.is_active),
        'is_diy_visible': bool(plan.is_diy_visible),
        # Rules & Eligibility
        'main_cover': f'{Decimal(plan.main_cover or 0):.2f}',
        'main_uw_cover': f'{Decimal(plan.main_uw_cover or 0):.2f}',
        'main_age_from': int(plan.main_age_from or 0),
        'main_age_to': int(plan.main_age_to or 100),
        'min_age': int(plan.min_age or 0),
        'max_age': int(plan.max_age or 100),
        'dependent_min_age': int(plan.dependent_min_age or 0),
        'dependent_max_age': int(plan.dependent_max_age or 99),
        'waiting_period': int(plan.waiting_period or 0),
        'lapse_period': int(plan.lapse_period or 2),
        'max_members': int(plan.max_members or 0),
        'spouses_allowed': int(plan.spouses_allowed or 0),
        'children_allowed': int(plan.children_allowed or 0),
        'extended_allowed': int(plan.extended_allowed or 0),
        'spouse_counts_as_extended': bool(plan.spouse_counts_as_extended),
        'total_extended_and_spouse_allowed': int(plan.total_extended_and_spouse_allowed or 0),
        'joining_fee': f'{Decimal(plan.joining_fee or 0):.2f}',
        'terms_text': plan.terms_text or '',
        # Pricing visible to all authorized roles (Wholesale floor + Retail)
        'wholesale_rate': f'{plan.effective_wholesale_rate:.2f}',
        'main_premium': f'{plan.effective_retail_rate:.2f}',
        'retail_rate': f'{plan.effective_retail_rate:.2f}',
        'scheme_markup': f'{plan.scheme_markup:.2f}',
    }

    if can_see_binder:
        payload.update({
            'underwriter': plan.underwriter or '',
            'binder_rate': f'{plan.effective_binder_rate:.2f}',
            'branch_markup': f'{plan.branch_markup:.2f}',
            'admin_fee': f'{Decimal(plan.admin_fee or 0):.2f}',
            'cash_payout': f'{Decimal(plan.cash_payout or 0):.2f}',
            'agent_commission': f'{Decimal(plan.agent_commission or 0):.2f}',
            'office_fee': f'{Decimal(plan.office_fee or 0):.2f}',
            'scheme_fee': f'{Decimal(plan.scheme_fee or 0):.2f}',
            'manager_fee': f'{Decimal(plan.manager_fee or 0):.2f}',
            'loyalty_programme': f'{Decimal(plan.loyalty_programme or 0):.2f}',
            'other_fees': f'{Decimal(plan.other_fees or 0):.2f}',
        })

    if can_see_net_risk:
        payload.update({
            'main_uw_premium': f'{plan.effective_net_risk_rate:.2f}',
            'executive_spread': f'{plan.executive_spread:.2f}',
        })

    # Member Tiers (PlanMemberTier first, fallback to PlanTier)
    tiers_list = []
    member_tiers = list(PlanMemberTier.objects.filter(plan=plan).order_by('user_type', 'age_from'))
    if member_tiers:
        for t in member_tiers:
            tier_row = {
                'source': 'member_tier',
                'id': t.pk,
                'user_type': t.user_type,
                'age_from': int(t.age_from),
                'age_to': int(t.age_to),
                'cover': f'{Decimal(t.cover or 0):.2f}',
                'underwriter_cover': f'{Decimal(t.underwriter_cover or 0):.2f}',
                'wholesale_rate': f'{Decimal(t.wholesale_rate or 0):.2f}',
                'premium': f'{Decimal(t.premium or 0):.2f}',
            }
            if can_see_binder:
                tier_row['binder_rate'] = f'{Decimal(t.binder_rate or 0):.2f}'
            if can_see_net_risk:
                tier_row['underwriter_premium'] = f'{Decimal(t.underwriter_premium or 0):.2f}'
            tiers_list.append(tier_row)
    else:
        for t in PlanTier.objects.filter(plan=plan).order_by('user_type', 'age_from'):
            tier_row = {
                'source': 'plan_tier',
                'id': t.pk,
                'user_type': t.get_user_type_display(),
                'age_from': int(t.age_from),
                'age_to': int(t.age_to),
                'cover': f'{Decimal(t.cover_amount or 0):.2f}',
                'underwriter_cover': f'{Decimal(t.uw_cover or 0):.2f}',
                'wholesale_rate': f'{(Decimal(t.uw_premium or 0) + Decimal(t.tier_admin_fee or 0)):.2f}',
                'premium': f'{Decimal(t.premium_amount or 0):.2f}',
            }
            if can_see_net_risk:
                tier_row['underwriter_premium'] = f'{Decimal(t.uw_premium or 0):.2f}'
            tiers_list.append(tier_row)

    payload['tiers'] = tiers_list
    return payload


@transaction.atomic
def pull_plan_from_code(
    plan_code,
    target_scheme,
    *,
    master_plan_id=None,
    underwriter='',
    name=None,
    retail_premium=None,
    wholesale_rate=None,
    binder_rate=None,
    user=None,
    request=None,
):
    """
    Pull a Central Master Plan (by exact `master_plan_id` or `plan_code` + branch + underwriter)
    and all its rules & member tiers into `target_scheme`, strictly isolating per-branch masters.
    """
    code = normalize_plan_code(plan_code)
    source = resolve_plan_by_code(
        plan_code=code,
        branch=target_scheme.branch,
        underwriter=underwriter,
        prefer_master=True,
        master_plan_id=master_plan_id,
        user=user,
    )
    if not source:
        raise ValidationError(f'No accessible master plan found with Plan Code "{code}".')

    resolved_code = source.template_code or code
    target_name = (name or source.name).strip()
    if Plan.objects.filter(scheme=target_scheme, name__iexact=target_name).exists():
        raise ValidationError(
            f'A plan named "{target_name}" already exists under {target_scheme.name}. '
            f'Choose a different name or edit the existing plan.'
        )

    eff_binder = Decimal(binder_rate) if binder_rate is not None else source.effective_binder_rate
    eff_wholesale = Decimal(wholesale_rate) if wholesale_rate is not None else source.effective_wholesale_rate
    eff_retail = Decimal(retail_premium) if retail_premium is not None else source.effective_retail_rate

    if eff_wholesale < eff_binder and eff_binder > 0:
        raise ValidationError(
            f'Wholesale rate (R{eff_wholesale:.2f}) cannot be below the Binder / Branch rate (R{eff_binder:.2f}).'
        )
    if eff_retail < eff_wholesale:
        raise ValidationError(
            f'Retail selling price (R{eff_retail:.2f}) cannot be below the Wholesale cost (R{eff_wholesale:.2f}).'
        )

    new_plan = Plan.objects.create(
        name=target_name,
        plan_type_group=source.plan_type_group,
        template_code=resolved_code,
        is_master_template=False,
        is_wholesale=False,
        catalog_scope='branch',
        master_branch=target_scheme.branch,
        master_plan=source,
        description=source.description,
        policy_type=source.policy_type,
        scheme=target_scheme,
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

    for tier in PlanMemberTier.objects.filter(plan=source):
        PlanMemberTier.objects.create(
            plan=new_plan,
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
        )

    for pt in PlanTier.objects.filter(plan=source):
        PlanTier.objects.create(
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

    try:
        from audit.models import AuditLog
        AuditLog.log_create(
            new_plan,
            user=user,
            request=request,
        )
    except Exception:
        pass

    return new_plan


@transaction.atomic
def sync_plan_rules_from_master(plan, *, sync_tiers=False, user=None, request=None):
    """
    Sync standardized underwriting & eligibility rules from `plan.master_plan`
    (or matching central `template_code` within branch/global scope) onto `plan`,
    strictly preserving the scheme's retail selling price (`premium` / `main_premium`).
    """
    master = Plan.objects.filter(pk=plan.master_plan_id).first() if plan.master_plan_id else None
    if not master and plan.template_code:
        candidate = resolve_plan_by_code(
            plan.template_code,
            branch=plan.scheme.branch if plan.scheme_id else None,
            underwriter=plan.underwriter or '',
            prefer_master=True,
            user=user,
        )
        if candidate and candidate.pk != plan.pk:
            master = candidate

    if not master or master.pk == plan.pk:
        raise ValidationError('This plan is not linked to a central master plan code.')

    if user is not None and not can_user_access_catalog_plan(user, master):
        raise PermissionDenied('You do not have access to sync from this master plan.')

    preserve_bespoke = plan.is_bespoke_linked
    master_uw_cov = Decimal(master.main_uw_cover or master.main_cover or 0)

    rule_fields = [
        'plan_type_group',
        'description',
        'policy_type',
        'underwriter',
        'main_cover',
        'main_uw_cover',
        'main_age_from',
        'main_age_to',
        'min_age',
        'max_age',
        'dependent_min_age',
        'dependent_max_age',
        'waiting_period',
        'lapse_period',
        'max_members',
        'spouses_allowed',
        'children_allowed',
        'extended_allowed',
        'spouse_counts_as_extended',
        'total_extended_and_spouse_allowed',
        'joining_fee',
        'terms_text',
    ]
    if preserve_bespoke:
        omitted = {'description', 'policy_type'}
        if Decimal(plan.main_cover or 0) <= master_uw_cov or master_uw_cov <= Decimal('0'):
            omitted.add('main_cover')
        rule_fields = [f for f in rule_fields if f not in omitted]

    changes = {}
    for field in rule_fields:
        old_val = getattr(plan, field)
        new_val = getattr(master, field)
        if old_val != new_val:
            changes[field] = {'old': str(old_val), 'new': str(new_val)}
            setattr(plan, field, new_val)

    if plan.master_plan_id != master.pk:
        plan.master_plan = master
    if not plan.template_code and master.template_code:
        plan.template_code = master.template_code

    plan.save()

    tiers_synced = 0
    if sync_tiers:
        client_cover_cap = Decimal(plan.main_cover or 0)
        for mt in PlanMemberTier.objects.filter(plan=master):
            target_client_cover = Decimal(mt.cover or 0)
            if preserve_bespoke and client_cover_cap > Decimal('0'):
                target_client_cover = min(target_client_cover, client_cover_cap)
            existing = PlanMemberTier.objects.filter(
                plan=plan,
                user_type=mt.user_type,
                age_from=mt.age_from,
                age_to=mt.age_to,
            ).first()
            if existing:
                # Update cover/UW rules, preserve scheme retail premium & bespoke cap
                existing.cover = target_client_cover
                existing.underwriter_cover = mt.underwriter_cover
                existing.underwriter_premium = mt.underwriter_premium
                existing.binder_rate = mt.binder_rate
                if existing.wholesale_rate == 0:
                    existing.wholesale_rate = mt.wholesale_rate
                existing.save()
            else:
                PlanMemberTier.objects.create(
                    plan=plan,
                    user_type=mt.user_type,
                    age_from=mt.age_from,
                    age_to=mt.age_to,
                    cover=target_client_cover,
                    premium=mt.premium,
                    underwriter_cover=mt.underwriter_cover,
                    underwriter_premium=mt.underwriter_premium,
                    binder_rate=mt.binder_rate,
                    wholesale_rate=mt.wholesale_rate,
                    extended_commission=mt.extended_commission,
                )
            tiers_synced += 1

    if changes:
        try:
            from audit.models import AuditLog
            AuditLog.log_update(
                plan,
                user=user,
                request=request,
                changes={**changes, 'synced_from_master_id': master.pk, 'tiers_synced': tiers_synced},
            )
        except Exception:
            pass

    return {'updated_fields': list(changes.keys()), 'tiers_synced': tiers_synced, 'master': master}
