"""
Import the 23 Agape-only Old Mutual (OMCNT) special-rate plans directly into the Agape scheme.

These plans intentionally share Clientele Policy Type Codes (underwriter='CLIENTELE')
but have scheme-specific names ("OMCNT ...") and special rates ONLY for Agape.
They are imported as standalone live scheme plans (is_master_template=False, master_plan=None)
so they:
  - Do NOT appear on any other scheme or in the Central Master Catalog.
  - Do NOT overwrite Agape's regular Clientele ("CNT ...") plans.
  - Are NOT overwritten by future update_lggs_clientele_rates / update_tfsg_clientele_rates runs.

Note: Source Row 16 ("OLD MUTUAL MEMBER + SPOUSE", 65-74, R15 000) intentionally keeps
"CNTFAM6574R15K" so the branch reports under the cheaper Clientele Family code while
Agape pays Wholesale R214. Both Member+Spouse and Family plans remain distinct (matched
by exact name) and exact per-row member rules are enforced after import so Member+Spouse
keeps Spouse-only rules (spouses_allowed=1, children_allowed=0).

Usage:
  python manage.py import_agape_old_mutual_plans                # dry-run (rolls back)
  python manage.py import_agape_old_mutual_plans --apply        # persist to DB
  python manage.py import_agape_old_mutual_plans --scheme 12 --apply
  python manage.py import_agape_old_mutual_plans --binder-pct 10 --apply
"""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import io

import openpyxl
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from schemes.models import Plan, Scheme
from schemes.services_plan_excel import import_executive_master_workbook
from settings_app.models import PlanMemberTier

# Tuple layout:
# (plan_type_group, plan_name, code, uw_prem, wholesale_rate, cover,
#  min_age, max_age, max_members, dep_min_age, dep_max_age, spouses_allowed, children_allowed)
AGAPE_OLD_MUTUAL_PLANS = [
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (18 - 64) - R10 000', 'CNTSM1864R10K', '15', '25', 10000, 18, 64, 1, 0, 0, 0, 0),
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (18 - 64) - R15 000', 'CNTSM1864R15K', '22', '38', 15000, 18, 64, 1, 0, 0, 0, 0),
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (18 - 64) - R20 000', 'CNTSM1864R20K', '30', '51', 20000, 18, 64, 1, 0, 0, 0, 0),
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (18 - 64) - R30 000', 'CNTSM1864R30K', '45', '76', 30000, 18, 64, 1, 0, 0, 0, 0),
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (65 - 74) - R10 000', 'CNTSM6574R10K', '35', '58', 10000, 65, 74, 1, 0, 0, 0, 0),
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (65 - 74) - R15 000', 'CNTSM6574R15K', '53', '107', 15000, 65, 74, 1, 0, 0, 0, 0),
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (65 - 74) - R20 000', 'CNTSM6574R20K', '72', '106', 20000, 65, 74, 1, 0, 0, 0, 0),
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (65 - 74) - R30 000', 'CNTSM6574R30K', '106', '214', 30000, 65, 74, 1, 0, 0, 0, 0),
    ('OLD MUTUAL SINGLE MEMBERS', 'OMCNT SINGLE MEMBER - (75 - 89) - R15 000', 'CNTSM7584R15K', '53', '181', 15000, 75, 99, 1, 0, 0, 0, 0),
    ('OLD MUTUAL MEMBER + CHILDREN', 'OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R10 000', 'CNTMC1864R10K', '21', '34', 10000, 18, 64, 7, 0, 99, 0, 6),
    ('OLD MUTUAL MEMBER + CHILDREN', 'OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R15 000', 'CNTMC1864R15K', '28', '51', 15000, 18, 64, 7, 0, 99, 0, 6),
    ('OLD MUTUAL MEMBER + CHILDREN', 'OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R20 000', 'CNTMC1864R20K', '42', '68', 20000, 18, 64, 7, 0, 99, 0, 6),
    ('OLD MUTUAL MEMBER + CHILDREN', 'OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R30 000', 'CNTMC1864R30K', '62', '102', 30000, 18, 64, 7, 0, 99, 0, 6),
    ('OLD MUTUAL MEMBER + CHILDREN', 'OMCNT MEMBER + CHILDREN PLAN - (65 - 74) - R15 000', 'CNTMC6574R15K', '96', '120', 15000, 65, 74, 7, 0, 99, 0, 6),
    # Intentionally kept on CNTFAM1864* (cheaper Family UW code; Agape pays UIS Member+Spouse Wholesale R48/R72/R96)
    ('OLD MUTUAL MEMBER + SPOUSE', 'OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R10 000', 'CNTFAM1864R10K', '29', '48', 10000, 18, 64, 2, 0, 99, 1, 0),
    ('OLD MUTUAL MEMBER + SPOUSE', 'OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R15 000', 'CNTFAM1864R15K', '46', '72', 15000, 18, 64, 2, 0, 99, 1, 0),
    ('OLD MUTUAL MEMBER + SPOUSE', 'OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R20 000', 'CNTFAM1864R20K', '65', '96', 20000, 18, 64, 2, 0, 99, 1, 0),
    # Intentionally kept on "CNTFAM6574R15K" (cheaper Family underwriter code; Agape pays Wholesale R214)
    ('OLD MUTUAL MEMBER + SPOUSE', 'OMCNT MEMBER + SPOUSE PLAN - (65 - 74) - R15 000', 'CNTFAM6574R15K', '98', '214', 15000, 65, 74, 2, 0, 99, 1, 0),
    ('OLD MUTUAL FAMILY', 'OMCNT FAMILY PLAN - (18 - 64) - R10 000', 'CNTFAM1864R10K', '29', '53', 10000, 18, 64, 8, 0, 99, 1, 6),
    ('OLD MUTUAL FAMILY', 'OMCNT FAMILY PLAN - (18 - 64) - R15 000', 'CNTFAM1864R15K', '46', '79', 15000, 18, 64, 8, 0, 99, 1, 6),
    ('OLD MUTUAL FAMILY', 'OMCNT FAMILY PLAN - (18 - 64) - R20 000', 'CNTFAM1864R20K', '65', '106', 20000, 18, 64, 8, 0, 99, 1, 6),
    ('OLD MUTUAL FAMILY', 'OMCNT FAMILY PLAN - (18 - 64) - R30 000', 'CNTFAM1864R30K', '95', '159', 30000, 18, 64, 8, 0, 99, 1, 6),
    ('OLD MUTUAL FAMILY', 'OMCNT FAMILY PLAN - (65 - 74) - R15 000', 'CNTFAM6574R15K', '83', '227', 15000, 65, 74, 8, 0, 99, 1, 6),
]


def _resolve_target_scheme(identifier: str) -> Scheme:
    raw = (identifier or 'Agape').strip()
    if raw.isdigit():
        scheme = Scheme.objects.select_related('branch').filter(pk=int(raw)).first()
        if not scheme:
            raise CommandError(f'No scheme found with ID={raw}.')
        return scheme

    exact_matches = list(Scheme.objects.select_related('branch').filter(name__iexact=raw).order_by('id'))
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        listing = ', '.join(f'{s.pk}: {s.name} ({s.branch.name if s.branch_id else "No Branch"})' for s in exact_matches)
        raise CommandError(f'Multiple schemes matched "{raw}" exactly ({listing}). Re-run with --scheme <id>.')

    partial_matches = list(Scheme.objects.select_related('branch').filter(name__icontains=raw).order_by('id'))
    if len(partial_matches) == 1:
        return partial_matches[0]
    if len(partial_matches) > 1:
        listing = ', '.join(f'{s.pk}: {s.name} ({s.branch.name if s.branch_id else "No Branch"})' for s in partial_matches)
        raise CommandError(f'Multiple schemes matched "{raw}" ({listing}). Re-run with --scheme <id>.')

    raise CommandError(f'No scheme found matching "{raw}". Pass --scheme <id> or exact scheme name.')


def _build_agape_workbook_bytes(binder_pct: Decimal) -> bytes:
    wb = openpyxl.Workbook()

    ws_fields = wb.active
    ws_fields.title = 'Policy Fields'
    ws_fields.append([
        'Plan Type',
        'Policy Type Name',
        'Policy Type Code',
        'Underwriter Premium',
        'Binder / Branch Rate',
        'Wholesale Rate',
        'Monthly Premium',
        'Joining Fee',
        'Waiting Period (months)',
        'Maximum Members',
        'Payout Type',
        'Underwriter Cover Amount',
        'Cover Amount',
        'Policy Holder Minimum Age',
        'Policy Holder Maximum Age',
        'Dependent Minimum Age',
        'Dependent Holder Maximum Age',
        'Underwriter',
        'Enable for Online Applications',
        'Terms and Conditions (Optional)',
        'Admin Fee',
        'Agent Commission',
        'Scheme Fee',
        'Manager Fee',
        'Office Fee',
        'Loyalty Programme Fee',
        'Other Fees',
        'Service Fee',
        'Penalty Fee',
        'Cash Payout',
        'Lapse Period',
    ])

    ws_rules = wb.create_sheet('Plan Rules')
    ws_rules.append([
        'Plan Type',
        'Policy Type Name',
        'Policy Type Code',
        'Main Member',
        'Spouse',
        'Children',
        'Extended',
        'No of Extended Allowed',
        'No of Children Allowed',
        'No of Spouse Allowed',
        'Spouse Counts as Member on Plan Same as Extended',
        'Total Extended and Spouse Allowed',
    ])

    for (
        plan_type,
        name,
        code,
        uw_str,
        ws_str,
        cover,
        min_age,
        max_age,
        max_members,
        dep_min_age,
        dep_max_age,
        spouses_allowed,
        children_allowed,
    ) in AGAPE_OLD_MUTUAL_PLANS:
        uw_dec = Decimal(uw_str).quantize(Decimal('0.01'))
        ws_dec = Decimal(ws_str).quantize(Decimal('0.01'))
        if binder_pct > Decimal('0'):
            binder_dec = (uw_dec * (Decimal('1') + binder_pct / Decimal('100'))).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
        else:
            binder_dec = uw_dec

        ws_fields.append([
            plan_type,
            name,
            code,
            float(uw_dec),
            float(binder_dec),
            float(ws_dec),
            '',  # Monthly Premium defaults to Wholesale Rate on create (custom retail preserved on re-import)
            0,
            6,
            max_members,
            'STANDARD',
            cover,
            cover,
            min_age,
            max_age,
            dep_min_age,
            dep_max_age,
            'CLIENTELE',
            'NO',
            '',
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            2,
        ])

        ws_rules.append([
            plan_type,
            name,
            code,
            'Allowed',
            'Allowed' if spouses_allowed > 0 else 'Not Allowed',
            'Allowed' if children_allowed > 0 else 'Not Allowed',
            'Not Allowed',
            0,
            children_allowed,
            spouses_allowed,
            'NO',
            0,
        ])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class Command(BaseCommand):
    help = 'Import the Agape-only Old Mutual (OMCNT) special-rate plans directly into the Agape scheme.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            type=str,
            default='Agape',
            help='Target scheme name or numeric ID (default: Agape).',
        )
        parser.add_argument(
            '--binder-pct',
            type=str,
            default='0',
            help='Optional percentage added to UW premium for binder_rate (default: 0, binder_rate = UW premium).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to the database (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        scheme = _resolve_target_scheme(options['scheme'])
        apply = bool(options['apply'])

        try:
            binder_pct = Decimal(str(options['binder_pct'] or '0').strip())
        except (InvalidOperation, ValueError):
            raise CommandError(f'Invalid --binder-pct value: {options["binder_pct"]}')
        if binder_pct < Decimal('0'):
            raise CommandError('--binder-pct cannot be negative.')

        mode = 'APPLY' if apply else 'DRY-RUN'
        branch_label = scheme.branch.name if scheme.branch_id else 'No Branch'
        self.stdout.write(
            self.style.NOTICE(
                f'=== Agape Old Mutual (OMCNT) Import ({mode}) | '
                f'Scheme: {scheme.name} (id={scheme.pk}, branch={branch_label}) | '
                f'binder_pct={binder_pct}% ==='
            )
        )

        wb_bytes = _build_agape_workbook_bytes(binder_pct)

        def _execute():
            # Snapshot existing custom retail prices for these exact OMCNT plans so re-imports preserve them.
            omcnt_names = [row[1] for row in AGAPE_OLD_MUTUAL_PLANS]
            retail_snapshots = {}
            for existing in Plan.objects.filter(
                scheme=scheme,
                is_master_template=False,
                name__in=omcnt_names,
            ):
                old_ws = Decimal(existing.wholesale_rate or 0).quantize(Decimal('0.01'))
                old_retail = Decimal(existing.main_premium or existing.premium or 0).quantize(Decimal('0.01'))
                if old_retail > old_ws:
                    retail_snapshots[(existing.name or '').strip().lower()] = old_retail

            # If an earlier run saved Member+Spouse under CNTMS6574R15K, update its code in place
            # so re-running never creates a duplicate plan.
            Plan.objects.filter(
                scheme=scheme,
                is_master_template=False,
                name='OMCNT MEMBER + SPOUSE PLAN - (65 - 74) - R15 000',
                template_code__iexact='CNTMS6574R15K',
            ).update(template_code='CNTFAM6574R15K')

            result = import_executive_master_workbook(
                io.BytesIO(wb_bytes),
                target_scheme=scheme,
                catalog_scope='branch',
                direct_to_scheme=True,
                update_existing=True,
            )

            if result.get('errors'):
                for err in result['errors']:
                    self.stderr.write(f'  ERROR: {err}')
                raise CommandError('Import encountered row errors; aborting.')

            # Enforce exact per-row member rules by plan name (since Member+Spouse and Family
            # intentionally share CNTFAM6574R15K and Tab 2 Plan Rules are keyed by code alone).
            rules_by_name = {
                row[1].strip().lower(): (row[11], row[12])
                for row in AGAPE_OLD_MUTUAL_PLANS
            }
            for plan_obj in Plan.objects.filter(
                scheme=scheme,
                is_master_template=False,
                name__in=omcnt_names,
            ):
                sp_allowed, ch_allowed = rules_by_name[(plan_obj.name or '').strip().lower()]
                if (
                    plan_obj.spouses_allowed != sp_allowed
                    or plan_obj.children_allowed != ch_allowed
                    or plan_obj.extended_allowed != 0
                    or plan_obj.total_extended_and_spouse_allowed != 0
                ):
                    plan_obj.spouses_allowed = sp_allowed
                    plan_obj.children_allowed = ch_allowed
                    plan_obj.extended_allowed = 0
                    plan_obj.total_extended_and_spouse_allowed = 0
                    plan_obj.save(update_fields=[
                        'spouses_allowed',
                        'children_allowed',
                        'extended_allowed',
                        'total_extended_and_spouse_allowed',
                    ])

                # Ensure every plan with spouses_allowed > 0 has an included R0.00 Spouse tier,
                # and drop any stale Child tiers on Member+Spouse plans (children_allowed == 0).
                if sp_allowed > 0:
                    sp_min = max(18, int(plan_obj.dependent_min_age or 18))
                    sp_max = max(sp_min, int(plan_obj.dependent_max_age or 99))
                    sp_tier, _ = PlanMemberTier.objects.get_or_create(
                        plan=plan_obj,
                        user_type='Spouse',
                        defaults={
                            'age_from': sp_min,
                            'age_to': sp_max,
                            'cover': plan_obj.main_cover,
                            'underwriter_cover': plan_obj.main_uw_cover,
                            'underwriter_premium': Decimal('0.00'),
                            'binder_rate': Decimal('0.00'),
                            'wholesale_rate': Decimal('0.00'),
                            'premium': Decimal('0.00'),
                        },
                    )
                    if (
                        sp_tier.underwriter_premium != Decimal('0.00')
                        or sp_tier.binder_rate != Decimal('0.00')
                        or sp_tier.wholesale_rate != Decimal('0.00')
                        or sp_tier.premium != Decimal('0.00')
                        or sp_tier.cover != plan_obj.main_cover
                        or sp_tier.underwriter_cover != plan_obj.main_uw_cover
                    ):
                        sp_tier.age_from = sp_min
                        sp_tier.age_to = sp_max
                        sp_tier.cover = plan_obj.main_cover
                        sp_tier.underwriter_cover = plan_obj.main_uw_cover
                        sp_tier.underwriter_premium = Decimal('0.00')
                        sp_tier.binder_rate = Decimal('0.00')
                        sp_tier.wholesale_rate = Decimal('0.00')
                        sp_tier.premium = Decimal('0.00')
                        sp_tier.save()
                if ch_allowed == 0:
                    PlanMemberTier.objects.filter(plan=plan_obj, user_type='Child').delete()

            # Restore preserved custom retail prices where still >= new wholesale_rate.
            restored_retail = 0
            for plan_obj in Plan.objects.filter(
                scheme=scheme,
                is_master_template=False,
                name__in=omcnt_names,
            ).order_by('id'):
                key = (plan_obj.name or '').strip().lower()
                snap = retail_snapshots.get(key)
                new_ws = Decimal(plan_obj.wholesale_rate or 0).quantize(Decimal('0.01'))
                if snap is not None and snap >= new_ws:
                    plan_obj.premium = snap
                    plan_obj.main_premium = snap
                    plan_obj.save(update_fields=['premium', 'main_premium'])
                    restored_retail += 1

            # Deactivate all Old Mutual plans on Agape so no new internal or DIY policies can be captured on them.
            old_mutual_qs = Plan.objects.filter(
                scheme=scheme,
                is_master_template=False,
            ).filter(
                Q(name__in=omcnt_names)
                | Q(name__istartswith='OMCNT ')
                | Q(name__icontains='OLD MUTUAL')
                | Q(plan_type_group__icontains='OLD MUTUAL')
                | Q(underwriter__icontains='OLD MUTUAL')
            )
            deactivated_count = old_mutual_qs.update(is_active=False, is_diy_visible=False)

            imported_plans = list(
                Plan.objects.filter(
                    scheme=scheme,
                    is_master_template=False,
                    name__in=omcnt_names,
                ).order_by('id')
            )

            self.stdout.write(
                f'Plans processed: created={result["created"]}, updated={result["updated"]}, '
                f'rules_matched={result["rules_matched"]}, custom_retail_preserved={restored_retail}, '
                f'deactivated_old_mutual={deactivated_count}'
            )
            self.stdout.write(f'Imported plans ({len(imported_plans)}):')
            for p in imported_plans:
                self.stdout.write(
                    f'  {p.template_code:<15} | {p.name:<52} | '
                    f'UW R{Decimal(p.main_uw_premium or 0):>6.2f} | '
                    f'Binder R{Decimal(p.binder_rate or 0):>6.2f} | '
                    f'WS R{Decimal(p.wholesale_rate or 0):>6.2f} | '
                    f'Retail R{Decimal(p.main_premium or p.premium or 0):>6.2f} | '
                    f'S={p.spouses_allowed} C={p.children_allowed} E={p.extended_allowed} | '
                    f'Active={"Yes" if p.is_active else "No"} DIY={"Yes" if p.is_diy_visible else "No"}'
                )

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(self.style.SUCCESS(
                f'\nAPPLIED: {len(AGAPE_OLD_MUTUAL_PLANS)} Agape Old Mutual (OMCNT) plans imported ONLY into "{scheme.name}".'
            ))
        else:
            with transaction.atomic():
                _execute()
                transaction.set_rollback(True)
            self.stdout.write(self.style.WARNING(
                '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
            ))
