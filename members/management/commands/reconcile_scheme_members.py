"""
Django management command to reconcile Legacy Core scheme members against
Policy 12 (authoritative names/surnames) and All Members Report 2 (manual edits).

Usage (dry-run by default):
  python manage.py reconcile_scheme_members \
    --policy-insured path/to/policy-insured-12.xlsx \
    --report2 path/to/all-members-report-2.xlsx \
    --report3 path/to/all-members-report-3.xlsx \
    --scheme "Thusho's Undertakers CC" \
    --output-report reconciliation_output/thusho_reconciliation_report.xlsx

Pass `--apply` to persist changes atomically, or `--offline-report-only` to
generate the 5-tab Excel audit & preview workbook without accessing the database.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from members.models import Policy, PolicyNote, format_person_name
from members.services_policy_pricing import (
    calculate_age,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from members.services_reconciliation import (
    build_offline_reconciliation,
    clean_str,
    extract_report2_changes,
    is_same_person_as_main,
    load_all_members_report,
    load_policy_insured,
    match_person_to_policy12,
    name_token_set,
    name_word_counter,
    norm_digits,
    norm_id_13,
    norm_pol,
    write_reconciliation_workbook,
)
from schemes.models import Plan, Scheme


def _index_scheme_policies(scheme: Scheme) -> dict[str, Policy]:
    """Load and index all policies for a scheme by normalized policy number."""
    qs = (
        Policy.objects.filter(scheme=scheme)
        .select_related('member', 'plan', 'scheme')
        .prefetch_related('dependents')
    )
    by_pol: dict[str, Policy] = {}
    for policy in qs:
        primary = policy.policy_number or policy.unique_policy_number or policy.membership_number or ''
        primary_key = norm_pol(primary)
        if primary_key:
            by_pol[primary_key] = policy
        for alt in (policy.unique_policy_number, policy.membership_number):
            alt_key = norm_pol(alt)
            if alt_key and alt_key not in by_pol:
                by_pol[alt_key] = policy
    return by_pol


def _index_scheme_plans(scheme: Scheme) -> dict[str, Plan]:
    """Index scheme plans by normalized lowercase name, preferring active plans."""
    plans_by_name: dict[str, Plan] = {}
    for plan in Plan.objects.filter(scheme=scheme).order_by('-is_active', 'id'):
        key = re.sub(r'\s+', ' ', (plan.name or '').strip()).lower()
        if key and key not in plans_by_name:
            plans_by_name[key] = plan
    return plans_by_name


def _find_matching_dependent(deps, rc):
    """Locate a Dependent in Python by decrypted ID or name token set."""
    rc_digits = norm_digits(rc.id_number)
    rc_id13 = norm_id_13(rc_digits)
    rc_nset = name_token_set(rc.first_name, rc.last_name)

    if rc_digits:
        for dep in deps:
            dep_digits = norm_digits(dep.id_number)
            if not dep_digits:
                continue
            if len(rc_digits) >= 10 and len(dep_digits) >= 10 and rc_id13 == norm_id_13(dep_digits):
                return dep
            if rc_digits == dep_digits:
                return dep

    if rc_nset:
        for dep in deps:
            if name_token_set(dep.first_name, dep.last_name) == rc_nset:
                return dep
    return None


class Command(BaseCommand):
    help = 'Reconcile scheme members/policies against Policy 12 and All Members Report 2.'

    def add_arguments(self, parser):
        parser.add_argument('--policy-insured', required=True, help='Path to policy-insured-12.xlsx')
        parser.add_argument('--report2', required=True, help='Path to all-members-report-2.xlsx')
        parser.add_argument('--report3', required=True, help='Path to all-members-report-3.xlsx')
        parser.add_argument(
            '--scheme',
            default="Thusho's Undertakers CC",
            help='Target Scheme name in Legacy Core (case-insensitive)',
        )
        parser.add_argument(
            '--output-report',
            default='reconciliation_output/thusho_reconciliation_report.xlsx',
            help='Output Excel reconciliation report path',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            default=False,
            help='Persist reconciliation changes to the database (default is dry-run)',
        )
        parser.add_argument(
            '--offline-report-only',
            action='store_true',
            default=False,
            help='Generate the 5-tab reconciliation Excel report purely from the 3 workbooks without querying the DB',
        )

    def handle(self, *args, **options):
        p_ins = options['policy_insured']
        p_r2 = options['report2']
        p_r3 = options['report3']
        scheme_name = options['scheme']
        output_report = options['output_report']
        apply_changes = bool(options['apply'])
        offline_only = bool(options['offline_report_only'])

        ins_index = load_policy_insured(p_ins)
        r2_rows = load_all_members_report(p_r2, include_fills=True)
        r3_rows = load_all_members_report(p_r3, include_fills=False)

        if offline_only:
            report_data = build_offline_reconciliation(ins_index, r2_rows, r3_rows)
            out_path = write_reconciliation_workbook(output_report, report_data)
            self._print_summary(report_data['summary'], out_path)
            return

        scheme = Scheme.objects.filter(name__iexact=scheme_name).first()
        if not scheme:
            available = ', '.join(Scheme.objects.values_list('name', flat=True)) or '(none)'
            raise CommandError(f"Scheme '{scheme_name}' not found. Available schemes: {available}")

        # Start with offline diff/audit computation so Cleaned_All_Members_Report & R2 edits are included
        offline_preview = build_offline_reconciliation(ins_index, r2_rows, r3_rows)
        r2_edits = extract_report2_changes(r2_rows, r3_rows, ins_index)

        mode_label = 'APPLIED' if apply_changes else 'DRY_RUN'
        action_status = 'APPLIED' if apply_changes else 'PLANNED_DRY_RUN'

        auto_fixes: list[dict] = []
        manual_reviews: list[dict] = list(r2_edits.manual_reviews)
        main_dep_audit: list[dict] = list(ins_index.removed_main_as_dep) + list(ins_index.kept_distinct_id_audit)
        match_counts = Counter()

        def _execute_live_pass():
            db_policies = _index_scheme_policies(scheme)
            plans_by_name = _index_scheme_plans(scheme)
            unique_policies = list({p.pk: p for p in db_policies.values()}.values())

            deleted_dep_pks: set[int] = set()
            policies_needing_recalc: set[int] = set()
            policy_notes_acc: dict[int, list[str]] = defaultdict(list)

            # 1. Remove main-member-as-dependent duplicates in live DB
            for policy in unique_policies:
                member = policy.member
                pol_num = policy.policy_number or policy.unique_policy_number or policy.membership_number or ''
                pol_key = norm_pol(pol_num)
                for dep in list(policy.dependents.all()):
                    same, reason = is_same_person_as_main(
                        member.first_name, member.last_name, member.id_number, member.date_of_birth,
                        dep.first_name, dep.last_name, dep.id_number, dep.date_of_birth,
                    )
                    if same:
                        dep_pk = dep.pk
                        deleted_dep_pks.add(dep_pk)
                        policies_needing_recalc.add(policy.pk)
                        policy_notes_acc[policy.pk].append(
                            f"Removed duplicate dependent matching Main Member: {dep.first_name} {dep.last_name} ({reason})"
                        )
                        main_dep_audit.append({
                            'source': 'Live DB',
                            'policy_number': pol_num,
                            'pol_norm': pol_key,
                            'pk': dep_pk,
                            'relationship': dep.relationship,
                            'first_name': dep.first_name,
                            'last_name': dep.last_name,
                            'id_number': clean_str(dep.id_number),
                            'dob': clean_str(dep.date_of_birth),
                            'action': 'REMOVE_MAIN_AS_DEPENDENT',
                            'reason': reason,
                        })
                        auto_fixes.append({
                            'action': 'REMOVE_MAIN_AS_DEPENDENT',
                            'policy_number': pol_num,
                            'relationship': dep.relationship,
                            'id_number': clean_str(dep.id_number),
                            'old_value': f"{dep.first_name} {dep.last_name}",
                            'new_value': 'REMOVED',
                            'source': f"Live DB Dependent #{dep_pk} ({reason})",
                            'status': action_status,
                        })
                        if apply_changes:
                            dep.delete()
                    elif reason == 'distinct_full_ids_keep':
                        m_set = name_token_set(member.first_name, member.last_name)
                        d_set = name_token_set(dep.first_name, dep.last_name)
                        if m_set and m_set == d_set:
                            main_dep_audit.append({
                                'source': 'Live DB',
                                'policy_number': pol_num,
                                'pol_norm': pol_key,
                                'pk': dep.pk,
                                'relationship': dep.relationship,
                                'first_name': dep.first_name,
                                'last_name': dep.last_name,
                                'id_number': clean_str(dep.id_number),
                                'dob': clean_str(dep.date_of_birth),
                                'action': 'KEPT_DISTINCT_ID',
                                'reason': 'distinct_full_ids_keep',
                            })

            # 2. Remove Report 2 blank-ID duplicate dependents
            for dr in r2_edits.duplicate_removals:
                policy = db_policies.get(dr.pol_norm)
                if not policy:
                    continue
                surviving = [d for d in policy.dependents.all() if d.pk and d.pk not in deleted_dep_pks]
                target_words = name_word_counter(dr.first_name, dr.last_name)
                for dep in surviving:
                    if norm_digits(dep.id_number):
                        continue
                    if len(target_words) < 2 or name_word_counter(dep.first_name, dep.last_name) != target_words:
                        continue
                    has_id_twin = any(
                        other.pk != dep.pk
                        and bool(norm_digits(other.id_number))
                        and name_word_counter(other.first_name, other.last_name) == target_words
                        for other in surviving
                    )
                    if not has_id_twin:
                        continue
                    dep_pk = dep.pk
                    deleted_dep_pks.add(dep_pk)
                    policies_needing_recalc.add(policy.pk)
                    policy_notes_acc[policy.pk].append(
                        f"Removed Report 2 blank-ID duplicate dependent: {dep.first_name} {dep.last_name}"
                    )
                    auto_fixes.append({
                        'action': 'REMOVE_R2_DUPLICATE_DEPENDENT',
                        'policy_number': policy.policy_number or dr.policy_number,
                        'relationship': dep.relationship,
                        'id_number': '',
                        'old_value': f"{dep.first_name} {dep.last_name}",
                        'new_value': 'REMOVED',
                        'source': dr.reason,
                        'status': action_status,
                    })
                    if apply_changes:
                        dep.delete()
                    break

            # 3. Correct swapped names on Member (guarded against shared-Member double-swap) & Dependent
            handled_member_pks: set[int] = set()
            for policy in unique_policies:
                pol_num = policy.policy_number or policy.unique_policy_number or policy.membership_number or ''
                member = policy.member
                if member and member.pk not in handled_member_pks:
                    old_fn, old_ln = member.first_name, member.last_name
                    res = match_person_to_policy12(pol_num, old_fn, old_ln, member.id_number, ins_index)
                    match_counts[res.status] += 1
                    if res.is_ok:
                        handled_member_pks.add(member.pk)
                    elif res.is_swap:
                        handled_member_pks.add(member.pk)
                        new_fn = format_person_name(res.target_first)
                        new_ln = format_person_name(res.target_last)
                        if (old_fn, old_ln) != (new_fn, new_ln):
                            auto_fixes.append({
                                'action': 'SWAP_MAIN_NAME',
                                'policy_number': pol_num,
                                'relationship': 'A Main member',
                                'id_number': clean_str(member.id_number),
                                'old_value': f"{old_fn} | {old_ln}",
                                'new_value': f"{new_fn} | {new_ln}",
                                'source': f"Policy 12 ({res.status})",
                                'status': action_status,
                            })
                            policy_notes_acc[policy.pk].append(
                                f"Fixed Main Member name swap: '{old_fn} {old_ln}' -> '{new_fn} {new_ln}'"
                            )
                            if apply_changes:
                                member.first_name = new_fn
                                member.last_name = new_ln
                                member.save(update_fields=['first_name', 'last_name'])
                    elif res.needs_review:
                        manual_reviews.append({
                            'category': res.status,
                            'policy_number': pol_num,
                            'relationship': 'A Main member',
                            'r3_value': f"{old_fn} | {old_ln} (ID: {clean_str(member.id_number)})",
                            'p12_value': (
                                f"{res.ins_first} | {res.ins_last} (ID: {res.ins_id}, Pol: {res.ins_policy})"
                                if (res.ins_first or res.ins_last)
                                else '; '.join(res.candidates)
                            ),
                            'r2_value': '',
                            'note': res.note,
                            'recommended_action': 'Verify Main Member identity & spelling manually.',
                        })

                for dep in policy.dependents.all():
                    if not dep.pk or dep.pk in deleted_dep_pks:
                        continue
                    old_dfn, old_dln = dep.first_name, dep.last_name
                    dres = match_person_to_policy12(pol_num, old_dfn, old_dln, dep.id_number, ins_index)
                    match_counts[dres.status] += 1
                    if dres.is_swap:
                        new_dfn = format_person_name(dres.target_first)
                        new_dln = format_person_name(dres.target_last)
                        if (old_dfn, old_dln) != (new_dfn, new_dln):
                            auto_fixes.append({
                                'action': 'SWAP_DEPENDENT_NAME',
                                'policy_number': pol_num,
                                'relationship': dep.relationship,
                                'id_number': clean_str(dep.id_number),
                                'old_value': f"{old_dfn} | {old_dln}",
                                'new_value': f"{new_dfn} | {new_dln}",
                                'source': f"Policy 12 ({dres.status})",
                                'status': action_status,
                            })
                            policy_notes_acc[policy.pk].append(
                                f"Fixed Dependent name swap: '{old_dfn} {old_dln}' -> '{new_dfn} {new_dln}'"
                            )
                            if apply_changes:
                                dep.first_name = new_dfn
                                dep.last_name = new_dln
                                dep.save(update_fields=['first_name', 'last_name'])
                    elif dres.needs_review:
                        manual_reviews.append({
                            'category': dres.status,
                            'policy_number': pol_num,
                            'relationship': dep.relationship,
                            'r3_value': f"{old_dfn} | {old_dln} (ID: {clean_str(dep.id_number)})",
                            'p12_value': (
                                f"{dres.ins_first} | {dres.ins_last} (ID: {dres.ins_id}, Pol: {dres.ins_policy})"
                                if (dres.ins_first or dres.ins_last)
                                else '; '.join(dres.candidates)
                            ),
                            'r2_value': '',
                            'note': dres.note,
                            'recommended_action': 'Verify Dependent identity & spelling manually.',
                        })

            # 4. Apply Report 2 Relationship edits
            for rc in r2_edits.relationship_changes:
                policy = db_policies.get(rc.pol_norm)
                if not policy:
                    manual_reviews.append({
                        'category': 'POLICY_NOT_FOUND_IN_DB',
                        'policy_number': rc.policy_number,
                        'relationship': rc.new_relationship,
                        'r3_value': f"{rc.first_name} {rc.last_name}",
                        'p12_value': '',
                        'r2_value': f"{rc.old_relationship} -> {rc.new_relationship}",
                        'note': f"Policy {rc.policy_number} not found in DB scheme '{scheme.name}'",
                        'recommended_action': 'Check policy number in Legacy Core.',
                    })
                    continue
                surviving = [d for d in policy.dependents.all() if d.pk and d.pk not in deleted_dep_pks]
                dep = _find_matching_dependent(surviving, rc)
                if not dep:
                    manual_reviews.append({
                        'category': 'DEPENDENT_NOT_FOUND_IN_DB',
                        'policy_number': policy.policy_number or rc.policy_number,
                        'relationship': rc.new_relationship,
                        'r3_value': f"{rc.first_name} {rc.last_name} (ID: {rc.id_number})",
                        'p12_value': '',
                        'r2_value': f"{rc.old_relationship} -> {rc.new_relationship}",
                        'note': 'Target dependent for relationship update not found on DB policy',
                        'recommended_action': 'Review dependent relationship manually.',
                    })
                    continue
                if (dep.relationship or '').strip().lower() != rc.new_relationship.lower():
                    old_rel = dep.relationship
                    policies_needing_recalc.add(policy.pk)
                    policy_notes_acc[policy.pk].append(
                        f"Updated {dep.first_name} {dep.last_name} relationship: '{old_rel}' -> '{rc.new_relationship}'"
                    )
                    auto_fixes.append({
                        'action': 'CHANGE_RELATIONSHIP',
                        'policy_number': policy.policy_number or rc.policy_number,
                        'relationship': old_rel,
                        'id_number': clean_str(dep.id_number),
                        'old_value': old_rel,
                        'new_value': rc.new_relationship,
                        'source': f"Report 2 row {rc.r2_row}",
                        'status': action_status,
                    })
                    if apply_changes:
                        dep.relationship = rc.new_relationship
                        dep.save(update_fields=['relationship'])

            # 5. Apply Report 2 Plan changes
            for pc in r2_edits.plan_changes:
                policy = db_policies.get(pc.pol_norm)
                if not policy:
                    manual_reviews.append({
                        'category': 'POLICY_NOT_FOUND_IN_DB',
                        'policy_number': pc.policy_number,
                        'relationship': 'Policy',
                        'r3_value': pc.old_plan,
                        'p12_value': '',
                        'r2_value': pc.canonical_plan,
                        'note': f"Policy {pc.policy_number} not found in DB scheme '{scheme.name}'",
                        'recommended_action': 'Check policy number in Legacy Core.',
                    })
                    continue
                plan_key = re.sub(r'\s+', ' ', pc.canonical_plan.strip()).lower()
                new_plan = plans_by_name.get(plan_key)
                if not new_plan:
                    manual_reviews.append({
                        'category': 'PLAN_NOT_FOUND_IN_DB',
                        'policy_number': policy.policy_number or pc.policy_number,
                        'relationship': 'Policy',
                        'r3_value': policy.plan.name if policy.plan else pc.old_plan,
                        'p12_value': '',
                        'r2_value': f"{pc.raw_new_plan} -> {pc.canonical_plan}",
                        'note': f"Plan '{pc.canonical_plan}' not found on scheme '{scheme.name}'",
                        'recommended_action': 'Create or verify target Plan on the scheme, then re-run.',
                    })
                    continue
                if policy.plan_id != new_plan.pk:
                    old_plan_name = policy.plan.name if policy.plan else 'None'
                    policies_needing_recalc.add(policy.pk)
                    policy_notes_acc[policy.pk].append(
                        f"Changed Plan: '{old_plan_name}' -> '{new_plan.name}'"
                    )
                    auto_fixes.append({
                        'action': 'CHANGE_PLAN',
                        'policy_number': policy.policy_number or pc.policy_number,
                        'relationship': 'Policy',
                        'id_number': '',
                        'old_value': old_plan_name,
                        'new_value': new_plan.name,
                        'source': f"Report 2 rows {pc.r2_rows} (raw: {pc.raw_new_plan})",
                        'status': action_status,
                    })
                    if apply_changes:
                        policy.plan = new_plan
                        policy.save(update_fields=['plan', 'updated_at'])
                        for dep in policy.dependents.all():
                            if not dep.pk or dep.pk in deleted_dep_pks:
                                continue
                            tier_info = resolve_dependent_tier(
                                new_plan,
                                dep.relationship,
                                calculate_age(dep.date_of_birth),
                            )
                            dep.cover_amount = tier_info['cover_amount']
                            dep.premium_amount = tier_info['premium_amount']
                            dep.save(update_fields=['cover_amount', 'premium_amount'])

            # 6. Recalculate pricing (re-fetching fresh DB state) & record PolicyNotes
            if apply_changes:
                affected_pks = sorted(set(policies_needing_recalc) | set(policy_notes_acc.keys()))
                for pol_pk in affected_pks:
                    fresh_policy = (
                        Policy.objects.select_related('member', 'plan', 'scheme')
                        .prefetch_related('dependents')
                        .get(pk=pol_pk)
                    )
                    if pol_pk in policies_needing_recalc:
                        recalculate_policy_pricing(fresh_policy, save=True)
                    notes_for_pol = policy_notes_acc.get(pol_pk)
                    if notes_for_pol:
                        PolicyNote.objects.create(
                            policy=fresh_policy,
                            content='Legacy Core data reconciliation:\n- ' + '\n- '.join(notes_for_pol),
                            category='servicing',
                            priority='medium',
                            tags='reconciliation',
                        )

            return len(unique_policies)

        if apply_changes:
            with transaction.atomic():
                db_policies_processed = _execute_live_pass()
        else:
            db_policies_processed = _execute_live_pass()

        summary = {
            'mode': mode_label,
            'scheme_name': scheme.name,
            'policy_insured_raw_rows': ins_index.raw_total_rows,
            'policy_insured_clean_rows': len(ins_index.all_clean_rows),
            'policy_insured_removed_main_as_dep': len(ins_index.removed_main_as_dep),
            'report3_rows': len(r3_rows),
            'report2_rows': len(r2_rows),
            'cleaned_report_rows': len(offline_preview['cleaned_rows']),
            'db_policies_processed': db_policies_processed,
            'auto_fixes_total': len(auto_fixes),
            'manual_reviews_total': len(manual_reviews),
            'match_counts': dict(match_counts),
            'action_counts': dict(Counter(x['action'] for x in auto_fixes)),
            'review_counts': dict(Counter(x['category'] for x in manual_reviews)),
        }
        report_data = {
            'summary': summary,
            'auto_fixes': auto_fixes,
            'manual_reviews': manual_reviews,
            'main_dep_audit': main_dep_audit,
            'cleaned_rows': offline_preview['cleaned_rows'],
        }
        out_path = write_reconciliation_workbook(output_report, report_data)
        self._print_summary(summary, out_path)

    def _print_summary(self, summary: dict, out_path) -> None:
        self.stdout.write(self.style.SUCCESS(f"Reconciliation finished ({summary.get('mode')})"))
        self.stdout.write(f"  Output workbook : {out_path}")
        self.stdout.write(f"  Policy 12 rows  : raw={summary.get('policy_insured_raw_rows')}, clean={summary.get('policy_insured_clean_rows')}, removed_main_as_dep={summary.get('policy_insured_removed_main_as_dep')}")
        if 'db_policies_processed' in summary:
            self.stdout.write(f"  DB policies     : {summary.get('db_policies_processed')}")
        self.stdout.write(f"  Auto fixes      : {summary.get('auto_fixes_total')} -> {summary.get('action_counts')}")
        self.stdout.write(f"  Match breakdown : {summary.get('match_counts')}")
        self.stdout.write(f"  Manual reviews  : {summary.get('manual_reviews_total')} -> {summary.get('review_counts')}")
