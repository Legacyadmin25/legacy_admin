"""
Idempotent management command to:
1. Tidy TFIB50000575-* split sub-policy numbers under TFIB50000577 on Apex Memorial Solutions.
2. Re-match & allocate any UNMATCHED rows in PaidPolicyBatch #3 (e.g. after policy number renames).
3. Process the 50 unique paid Apex debit-order policies (deduplicated from 86 spreadsheet rows),
   skipping policies already allocated for the coverage month, skipping cancelled/claimed policies,
   allocating newly paid main policies + their active linked split sub-policies (-1/-2) at their
   own monthly plan retail premiums (no combined debit-order amount_override), and providing SA ID
   hints for any unmatched policy numbers.
4. Print a full Apex & Batch #3 allocation audit.

Usage (dry-run by default):
  python manage.py allocate_apex_additional_paid_policies
  python manage.py allocate_apex_additional_paid_policies --apply
  python manage.py allocate_apex_additional_paid_policies --month 2027-01 --batch3-id 3 --apply
"""

from datetime import datetime
from decimal import Decimal
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from members.models import Policy
from payments.models import (
    PaidPolicyBatch,
    PaidPolicyEntry,
    PaymentAllocation,
    normalize_coverage_month,
)
from payments.views_paid_policies import (
    _match_policy,
    allocate_batch_entry_with_sub_policies,
)
from reports.services import find_related_sub_policies
from schemes.models import Scheme

# 50 unique (user_ref, account_name, id_number, sheet_amount) rows deduplicated from 86 debit-order rows
APEX_ADDITIONAL_PAID_ROWS = [
    ('TFIB50000333', 'PETE GUMEDE', '5504165755089', 1090),
    ('TFIB50000334', 'GLORIA TSHABALALA', '5010200364085', 394),
    ('TFIB50000470', 'JOSEPH THOBELA V', '6709150267086', 375),
    ('TFIB50000562', 'DLAMINI BAHLEKILE', '6201010400081', 636),
    ('TFIB50000569', 'MKHONZA MKHULU HARMANS', '6207295429083', 1130),
    ('TFIB50000571', 'MPHUTHI LAZARUS MAJOLEFA', '6405155437085', 1130),
    ('TFIB50000598', 'SHABALALA NOMUSA OLGA', '6201020595086', 1130),
    ('TFIB50000604', 'NDLANGISA SIYABONGA C', '6309105407083', 1130),
    ('TFIB50000613', 'DUBE BONGINKOSI', '6205075334085', 1130),
    ('TFIB50000115', 'THANDANANI NYAWO', '6312295671088', 298),
    ('TFIB50000117', 'WELFRED MTHEMBU', '6211205608083', 412),
    ('TFIB50000124', 'JOHN NKOSI', '6301016372084', 412),
    ('TFIB50000127', 'BHEKUMUZI J MASEKO', '6309085504081', 412),
    ('TFIB50000130', 'MTHANDIKHANYA D MDLULI', '6408235401089', 412),
    ('TFIB50000132', 'MARINA R MCHUNU', '6312265438088', 412),
    ('TFIB50000133', 'MTHIMUHLE I SIBANYONI', '6107185517080', 412),
    ('TFIB50000135', 'MZWAMANDLA MVELASE', '6312025804082', 412),
    ('TFIB50000139', 'KHULEKANI Z MCHUNU', '6405085290083', 412),
    ('TFIB50000141', 'SIHLE I KHUMALO', '6312105644085', 412),
    ('TFIB50000143', 'ZWELAKHE W MOYANE', '6312205523080', 412),
    ('TFIB50000146', 'ALFRED MASONDO', '6306265440086', 412),
    ('TFIB50000151', 'NOMALANGA NONGOMA', '6412300863082', 412),
    ('TFIB50000155', 'NHLONIPHO A MAKHETHA', '6212135450083', 412),
    ('TFIB50000156', 'GEORGE MNIKELWA', '5205115221087', 336),
    ('TFIB50000158', 'NTOMBIFUTHI MAGWAZA', '5603130550086', 1869),
    ('TFIB50000161', 'SIBUSISIWE D KHUMALO', '5404240608082', 1846),
    ('TFIB50000251', 'EMPINI NTOMBELA', '5208015463080', 451),
    ('TFIB50000257', 'SBONELO COMO', '8402025650085', 336),
    ('TFIB50000259', 'MATTHEW PIKISO', '6003295296089', 335),
    ('TFIB50000325', 'VUSIMUZI ZONDI', '5001035321085', 394),
    ('TFIB50000327', 'PATRICK BUTHELEZI', '6310315499084', 412),
    ('TFIB50000328', 'MNIKELWA SHANGE', '6310015315085', 412),
    ('TFIB50000332', 'KAMATI MOTSHADI', '5202175159083', 1090),
    ('TFIB50000369', 'DLAMINI BHIYENI', '6402015408083', 412),
    ('TFIB50000371', 'GONQOBA MTHUTHUZELI', '6003065645085', 1090),
    ('TFIB50000373', 'GWALA JAMES', '6305255321082', 375),
    ('TFIB50000377', 'KHUZWAYO FANO', '6211055977083', 412),
    ('TFIB50000379', 'MADLALA MANINA', '6403040411084', 412),
    ('TFIB50000388', 'MELA DAVID', '6211015977082', 412),
    ('TFIB50000391', 'MNGUNI KOSANA', '6402015353081', 375),
    ('TFIB50000393', 'NKOSI JABULANI PAUL', '6305225356085', 412),
    ('TFIB50000271', 'SANDILE NCUBE', '8802086026086', 412),
    ('TFIB50000264', 'BEAUTY MCHUNU', '4211180118084', 348),
    ('TFIB50000267', 'NKOSIYAKHE DELENI', '4407290424087', 394),
    ('TFIB50000269', 'JABULANI VUNDLA', '6012055952088', 982),
    ('TFIB50000270', 'ZIMIZONKE KHUMALO', '4307140407086', 394),
    ('TFIB50000272', 'CYRIL VONGQONGO', '8407125886084', 412),
    ('TFIB50000273', 'LUNGELO NGWANE', '8908086630080', 375),
    ('TFIB50000275', 'MANDLA MAKHOBA', '4705095239083', 394),
    ('TFIB50000276', 'LUNGISANI SHANGASE', '8901236289089', 412),
]

OLD_PARENT_NO = 'TFIB50000575'
NEW_PARENT_NO = 'TFIB50000577'


def _digits_only(value: str) -> str:
    return re.sub(r'\D', '', value or '')


def _parse_coverage_month(value: str):
    raw = (value or '').strip()
    for fmt in ('%Y-%m', '%Y-%m-%d'):
        try:
            return normalize_coverage_month(datetime.strptime(raw, fmt).date())
        except ValueError:
            continue
    raise CommandError(f'Invalid --month value "{value}". Use YYYY-MM (e.g. 2027-01).')


class Command(BaseCommand):
    help = (
        'Tidy TFIB50000577 sub-policy numbers, re-match Batch #3 unmatched rows, '
        'and allocate newly paid Apex debit-order policies while skipping already-allocated ones.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to the database (default is dry-run with rollback).',
        )
        parser.add_argument(
            '--month',
            type=str,
            default='2027-01',
            help='Coverage month in YYYY-MM format (default: 2027-01).',
        )
        parser.add_argument(
            '--batch3-id',
            type=int,
            default=3,
            help='Optional PaidPolicyBatch ID to re-match UNMATCHED rows (default: 3).',
        )

    def handle(self, *args, **options):
        apply = bool(options['apply'])
        mode = 'APPLY' if apply else 'DRY-RUN'
        cover_month = _parse_coverage_month(options['month'])
        batch3_id = options['batch3_id']

        apex = Scheme.objects.select_related('branch').filter(name__icontains='Apex').first()
        if not apex:
            raise CommandError('Apex scheme not found (expected name containing "Apex").')

        self.stdout.write(
            self.style.NOTICE(
                f'=== Apex Additional Paid Policies ({mode}) | Scheme: {apex.name} (id={apex.pk}) '
                f'| Month: {cover_month:%Y-%m} ==='
            )
        )

        with transaction.atomic():
            # 1. Tidy TFIB50000575-* sub-policy numbers under TFIB50000577 (idempotent)
            self.stdout.write('\n=== 1. TIDY SUB-POLICY NUMBERS FOR TFIB50000577 ===')
            parent = (
                Policy.objects.filter(scheme=apex)
                .filter(
                    Q(policy_number__iexact=NEW_PARENT_NO)
                    | Q(membership_number__iexact=NEW_PARENT_NO)
                    | Q(unique_policy_number__iexact=NEW_PARENT_NO)
                )
                .order_by('pk')
                .first()
            )
            subs_renamed = 0
            if not parent:
                self.stdout.write(f'  [INFO] Parent policy {NEW_PARENT_NO} not found on {apex.name}; skipped.')
            else:
                subs_qs = (
                    Policy.objects.select_related('member')
                    .exclude(pk=parent.pk)
                    .filter(
                        Q(parent_policy=parent)
                        | Q(scheme_id=apex.pk, base_policy_number__iexact=NEW_PARENT_NO)
                    )
                    .order_by('pk')
                )
                sub_list = list(subs_qs)
                if not sub_list:
                    self.stdout.write(f'  [INFO] No linked sub-policies found for {NEW_PARENT_NO}.')
                for sub in sub_list:
                    old_sub = (sub.policy_number or sub.membership_number or '').strip()
                    if old_sub.upper().startswith(OLD_PARENT_NO):
                        new_sub = NEW_PARENT_NO + old_sub[len(OLD_PARENT_NO):]
                        conflict = (
                            Policy.objects.exclude(pk=sub.pk)
                            .filter(
                                Q(policy_number__iexact=new_sub)
                                | Q(membership_number__iexact=new_sub)
                                | Q(unique_policy_number__iexact=new_sub)
                            )
                            .first()
                        )
                        if conflict:
                            self.stdout.write(
                                f'  [SUB CONFLICT] {new_sub} already exists on Policy id={conflict.pk} — skipped {old_sub}'
                            )
                            continue
                        sub.policy_number = new_sub
                        sub.membership_number = new_sub
                        sub.unique_policy_number = new_sub
                        sub.base_policy_number = NEW_PARENT_NO
                        sub.updated_at = timezone.now()
                        sub.save(
                            update_fields=[
                                'policy_number',
                                'membership_number',
                                'unique_policy_number',
                                'base_policy_number',
                                'updated_at',
                            ]
                        )
                        subs_renamed += 1
                        self.stdout.write(f'  [SUB RENAMED] id={sub.pk} ({sub.member}): {old_sub} -> {new_sub}')
                    else:
                        self.stdout.write(f'  [SUB OK] id={sub.pk} ({sub.member}): {old_sub}')

            # 2. Re-match & allocate UNMATCHED rows in Batch #3
            batch3 = None
            batch_user = None
            rematched_count = 0
            self.stdout.write(f'\n=== 2. RE-MATCH & ALLOCATE UNMATCHED ROWS IN BATCH #{batch3_id} ===')
            if batch3_id is not None:
                batch3 = (
                    PaidPolicyBatch.objects.select_related('branch', 'scheme', 'created_by')
                    .filter(pk=batch3_id)
                    .first()
                )
            if not batch3:
                self.stdout.write(f'  [INFO] PaidPolicyBatch #{batch3_id} not found; skipped re-match step.')
            else:
                batch_user = batch3.created_by
                scope_qs = Policy.objects.select_related('member', 'scheme', 'plan')
                if batch3.branch_id:
                    scope_qs = scope_qs.filter(scheme__branch_id=batch3.branch_id)
                if batch3.scheme_id:
                    scope_qs = scope_qs.filter(scheme_id=batch3.scheme_id)

                already_matched_ids = set(
                    batch3.entries.filter(match_status='MATCHED', matched_policy__isnull=False).values_list(
                        'matched_policy_id', flat=True
                    )
                )
                unmatched_entries = list(batch3.entries.filter(match_status='UNMATCHED').order_by('pk'))
                if not unmatched_entries:
                    self.stdout.write('  [INFO] No UNMATCHED entries in Batch.')
                for entry in unmatched_entries:
                    pol, cov_cnt = _match_policy(entry.raw_policy_number, scope_qs)
                    if not pol:
                        continue
                    if pol.pk in already_matched_ids:
                        entry.matched_policy = pol
                        entry.match_status = 'DUPLICATE'
                        entry.policies_covered_count = cov_cnt
                        entry.notes = 'Duplicate policy in this batch'
                        entry.save(
                            update_fields=['matched_policy', 'match_status', 'policies_covered_count', 'notes']
                        )
                        self.stdout.write(f'  [DUPLICATE] {entry.raw_policy_number} -> {pol.effective_policy_number}')
                        continue

                    already_matched_ids.add(pol.pk)
                    entry.matched_policy = pol
                    entry.match_status = 'MATCHED'
                    entry.policies_covered_count = cov_cnt
                    entry.save(update_fields=['matched_policy', 'match_status', 'policies_covered_count'])
                    p_cnt, s_cnt, sk_cnt, details = allocate_batch_entry_with_sub_policies(
                        batch3, entry, user=batch_user
                    )
                    rematched_count += 1
                    self.stdout.write(
                        f'  [REMATCHED+ALLOC] {entry.raw_policy_number} -> {pol.effective_policy_number} '
                        f'({pol.member}) | main={p_cnt}, subs={s_cnt}, skipped={sk_cnt}'
                    )
                    for d in details:
                        role = 'MAIN' if d['is_primary'] else 'SUB '
                        amt = Decimal(d['amount'] or 0)
                        self.stdout.write(
                            f"      [{role}] {d['policy_no']} | {d['member_name']} | {d['plan_name']} | R{amt:.2f}"
                        )

            # 3. Process the 50 unique Apex debit-order rows
            self.stdout.write(
                f'\n=== 3. PROCESS {len(APEX_ADDITIONAL_PAID_ROWS)} UNIQUE APEX DEBIT-ORDER POLICIES ==='
            )
            apex_qs = Policy.objects.select_related('member', 'scheme', 'plan').filter(scheme=apex)
            all_apex_policies = list(apex_qs)

            # Build in-Python SA ID lookup because Member.id_number is an EncryptedCharField
            id_map: dict[str, list[Policy]] = {}
            for p in all_apex_policies:
                if p.member_id:
                    digits = _digits_only(p.member.id_number)
                    if digits:
                        id_map.setdefault(digits, []).append(p)

            allocated_ids = set(
                PaymentAllocation.objects.filter(
                    policy__scheme=apex,
                    coverage_month=cover_month,
                    allocation_status='ALLOCATED',
                ).values_list('policy_id', flat=True)
            )

            to_allocate: list[tuple[str, Policy, int, str, int]] = []
            seen_primary_ids: set[int] = set()
            skipped_already_paid = 0
            skipped_inactive = 0
            unmatched_rows: list[str] = []

            for ref, acct_name, id_no, sheet_amt in APEX_ADDITIONAL_PAID_ROWS:
                pol, _ = _match_policy(ref, apex_qs)
                if not pol:
                    id_digits = _digits_only(id_no)
                    hints = id_map.get(id_digits, []) if id_digits else []
                    if hints:
                        hint_txt = '; '.join(
                            f"{h.effective_policy_number} ({h.member.full_name}, status={h.status}, "
                            f"allocated={'YES' if h.pk in allocated_ids else 'NO'})"
                            for h in hints
                        )
                        self.stdout.write(
                            f'  [UNMATCHED] {ref} | {acct_name} | ID {id_no} | SheetAmt=R{sheet_amt} '
                            f'-> ID HINT: {hint_txt}'
                        )
                    else:
                        self.stdout.write(
                            f'  [UNMATCHED] {ref} | {acct_name} | ID {id_no} | SheetAmt=R{sheet_amt} '
                            f'-> No ID match on {apex.name}'
                        )
                    unmatched_rows.append(f'{ref} ({acct_name})')
                    continue

                if pol.status in ('cancelled', 'claimed'):
                    skipped_inactive += 1
                    self.stdout.write(
                        f'  [SKIP INACTIVE] {ref} -> {pol.effective_policy_number} | {pol.member} | status={pol.status}'
                    )
                    continue

                active_subs = [
                    s
                    for s in find_related_sub_policies(pol, candidate_queryset=apex_qs)
                    if s.pk != pol.pk and s.status not in ('cancelled', 'claimed', 'lapsed', 'draft')
                ]
                targets = [pol] + active_subs
                unallocated_targets = [t for t in targets if t.pk not in allocated_ids]

                if not unallocated_targets:
                    skipped_already_paid += 1
                    self.stdout.write(
                        f'  [SKIP ALREADY PAID] {ref} -> {pol.effective_policy_number} | {pol.member} '
                        f'({len(targets)} record(s) already allocated for {cover_month:%Y-%m})'
                    )
                    continue

                if pol.pk in seen_primary_ids:
                    skipped_already_paid += 1
                    self.stdout.write(
                        f'  [SKIP DUPLICATE REF] {ref} -> {pol.effective_policy_number} (already queued)'
                    )
                    continue

                seen_primary_ids.add(pol.pk)
                to_allocate.append((ref, pol, len(targets), acct_name, sheet_amt))

            new_batch = None
            new_main_count = 0
            new_sub_count = 0
            new_amount = Decimal('0.00')

            if to_allocate:
                new_batch = PaidPolicyBatch.objects.create(
                    coverage_month=cover_month,
                    branch=apex.branch,
                    scheme=apex,
                    payment_method='DEBIT_ORDER',
                    payment_date=timezone.now().date(),
                    source_name='Apex Additional Debit Order Paid List (50 unique)',
                    status='APPLIED',
                    applied_at=timezone.now(),
                    created_by=batch_user,
                )
                self.stdout.write(
                    f'\n  Created PaidPolicyBatch #{new_batch.pk} ({cover_month:%Y-%m}, DEBIT_ORDER) '
                    f'for {len(to_allocate)} unallocated polic(y/ies):'
                )
                for ref, pol, covered_count, acct_name, sheet_amt in to_allocate:
                    entry = PaidPolicyEntry.objects.create(
                        batch=new_batch,
                        raw_policy_number=ref,
                        normalized_base_number=Policy.extract_base_policy_number(ref),
                        matched_policy=pol,
                        match_status='MATCHED',
                        policies_covered_count=covered_count,
                        amount_override=None,
                        notes=f'Debit Order list (SheetAmt=R{sheet_amt}, {acct_name})',
                    )
                    p_cnt, s_cnt, sk_cnt, details = allocate_batch_entry_with_sub_policies(
                        new_batch, entry, user=batch_user
                    )
                    new_main_count += p_cnt
                    new_sub_count += s_cnt
                    for d in details:
                        amt = Decimal(d['amount'] or 0)
                        new_amount += amt
                        role = 'MAIN' if d['is_primary'] else 'SUB '
                        self.stdout.write(
                            f"    [{role}] {d['parent_policy_no']} -> {d['policy_no']} | "
                            f"{d['member_name']} | {d['plan_name']} | R{amt:.2f}"
                        )
                    if sk_cnt:
                        self.stdout.write(
                            f'    [INFO] {pol.effective_policy_number}: skipped {sk_cnt} already-allocated record(s)'
                        )
            else:
                self.stdout.write('\n  [INFO] No new unallocated Apex policies to allocate; no new batch created.')

            # 4. Full Audit Summary
            self.stdout.write(f'\n=== 4. BATCH #{batch3_id} & APEX ({cover_month:%Y-%m}) AUDIT SUMMARY ===')
            if batch3:
                b3_entries = list(batch3.entries.all())
                b3_matched = [e for e in b3_entries if e.match_status == 'MATCHED']
                b3_unmatched = [e for e in b3_entries if e.match_status == 'UNMATCHED']
                b3_dups = [e for e in b3_entries if e.match_status == 'DUPLICATE']
                self.stdout.write(
                    f'Batch #{batch3.pk} rows: total={len(b3_entries)} | MATCHED={len(b3_matched)} | '
                    f'UNMATCHED={len(b3_unmatched)} | DUPLICATE={len(b3_dups)} | rematched_now={rematched_count}'
                )
                if b3_unmatched:
                    self.stdout.write('Remaining UNMATCHED rows in Batch:')
                    for e in b3_unmatched:
                        self.stdout.write(f'  - {e.raw_policy_number} (notes: {e.notes})')

            self.stdout.write(
                f'Additional 50-list: AlreadyPaidSkipped={skipped_already_paid} | '
                f'NewMainAllocated={new_main_count} | NewSubsAllocated={new_sub_count} | '
                f'TotalNewAmount=R{new_amount:,.2f} | SkippedInactive={skipped_inactive} | '
                f'Unmatched={len(unmatched_rows)} | SubNumbersRenamed={subs_renamed}'
            )

            active_pols = list(
                Policy.objects.select_related('member', 'plan')
                .filter(scheme=apex, status='active')
                .order_by('policy_number', 'id')
            )
            alloc_qs = PaymentAllocation.objects.filter(
                policy__scheme=apex,
                coverage_month=cover_month,
                allocation_status='ALLOCATED',
            )
            final_alloc_ids = set(alloc_qs.values_list('policy_id', flat=True))
            alloc_total = alloc_qs.aggregate(total=Sum('allocated_amount'))['total'] or Decimal('0.00')

            paid_active = [p for p in active_pols if p.pk in final_alloc_ids]
            unpaid_active = [p for p in active_pols if p.pk not in final_alloc_ids]
            non_active_paid = alloc_qs.exclude(policy__status='active').count()

            self.stdout.write(
                f'\nApex ({apex.name}): active_policies={len(active_pols)} | '
                f'allocated_for_{cover_month:%Y-%m}={len(paid_active)} | '
                f'NOT_allocated={len(unpaid_active)} | non_active_allocated={non_active_paid}'
            )
            self.stdout.write(f'Total allocated amount for Apex ({cover_month:%Y-%m}): R{alloc_total:,.2f}')
            if unpaid_active:
                self.stdout.write(f'Active Apex policies NOT allocated for {cover_month:%Y-%m} ({len(unpaid_active)}):')
                for p in unpaid_active[:50]:
                    mname = p.member.full_name if p.member_id else ''
                    pname = p.plan.name if p.plan_id else 'NO PLAN'
                    self.stdout.write(f'  - {p.effective_policy_number} | {mname} | {pname}')
                if len(unpaid_active) > 50:
                    self.stdout.write(f'  ... and {len(unpaid_active) - 50} more')

            if not apply:
                transaction.set_rollback(True)

        if apply:
            self.stdout.write(self.style.SUCCESS('\nAPPLIED: Apex allocations and updates saved to database.'))
        else:
            self.stdout.write(self.style.WARNING('\nDRY-RUN COMPLETE (rolled back). Re-run with --apply to persist.'))
