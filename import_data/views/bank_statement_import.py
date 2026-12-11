"""
Bank Statement Reconciliation Import & Commit Views.
Parses bank statement CSV rows, matches them against tenant-scoped Policies
(by policy_number, membership_number, uw_membership_number, underwriter_policy_number,
easypay_number, or embedded policy token in free-text bank narratives),
prevents duplicate postings, and atomically creates live Payment + PaymentAllocation records.
"""
import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View

from config.permissions import filter_by_user_scope
from import_data.forms import ImportForm
from import_data.models import BankReconciliationImport, BankReconciliationRowLog
from members.models import Policy
from payments.models import Payment, PaymentAllocation, infer_coverage_month_for_payment
from payments.utils.policy_utils import update_policy_status


def read_csv_lines(file_field):
    f = file_field.open('rb')
    try:
        text = f.read().decode('utf-8-sig', errors='replace')
    finally:
        f.close()
    return text.splitlines()


def _parse_tx_date(raw_val):
    raw = (raw_val or '').strip()
    if not raw:
        return None
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%Y/%m/%d', '%d-%m-%Y', '%m/%d/%Y'):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _parse_tx_amount(raw_val):
    cleaned = str(raw_val or '').replace('R', '').replace(',', '').replace(' ', '').strip()
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def match_bank_reference_to_policy(reference, description, scoped_policies_qs):
    """
    Match a bank statement reference or free-text narrative to a scoped Policy.
    Checks policy_number, membership_number, uw_membership_number,
    underwriter_policy_number, and easypay_number.
    """
    candidates = []
    ref_clean = (reference or '').strip()
    if ref_clean:
        candidates.append(ref_clean)

    # Extract alphanumeric/hyphenated policy-like tokens from reference & description
    combined = f"{ref_clean} {description or ''}".strip()
    for token in re.findall(r'\b[A-Z0-9][A-Z0-9\-/]{3,24}\b', combined.upper()):
        if token not in candidates:
            candidates.append(token)

    for candidate in candidates:
        policy = scoped_policies_qs.filter(
            Q(policy_number__iexact=candidate)
            | Q(membership_number__iexact=candidate)
            | Q(uw_membership_number__iexact=candidate)
            | Q(underwriter_policy_number__iexact=candidate)
            | Q(easypay_number__iexact=candidate)
        ).first()
        if policy:
            return policy, candidate

    return None, ref_clean


def _extract_row_fields(row):
    lower_map = {str(k or '').strip().lower(): (v or '').strip() for k, v in row.items()}
    tx_date_str = (
        lower_map.get('transaction_date')
        or lower_map.get('date')
        or lower_map.get('tx_date')
        or lower_map.get('payment_date')
        or ''
    )
    amount_str = (
        lower_map.get('amount')
        or lower_map.get('credit')
        or lower_map.get('value')
        or ''
    )
    reference = (
        lower_map.get('reference')
        or lower_map.get('policy_number')
        or lower_map.get('membership_number')
        or lower_map.get('ref')
        or ''
    )
    description = (
        lower_map.get('description')
        or lower_map.get('narrative')
        or lower_map.get('memo')
        or ''
    )
    return tx_date_str, amount_str, reference, description


@method_decorator(login_required, name='dispatch')
class BankStatementImportView(View):
    """
    Handles upload of bank statement CSV files, previews matched/unmatched rows,
    and stages the batch in session for confirmation.
    """
    template_name = 'import_data/bank_reconciliation_import.html'
    form_class = ImportForm

    def get(self, request):
        form = self.form_class()
        return render(request, self.template_name, {'form': form})

    def post(self, request):
        form = self.form_class(request.POST, request.FILES)
        if not form.is_valid():
            return render(request, self.template_name, {'form': form})

        uploaded = form.cleaned_data['csv_file']
        try:
            batch = BankReconciliationImport.objects.create(file=uploaded)
            lines = read_csv_lines(batch.file)
            reader = csv.DictReader(lines)

            scoped_policies = filter_by_user_scope(
                Policy.objects.select_related('member', 'scheme', 'plan'),
                request.user,
                Policy,
            )

            preview_rows = []
            matched_total = 0
            error_total = 0

            for idx, row in enumerate(reader, start=1):
                tx_date_str, amount_str, reference, description = _extract_row_fields(row)
                tx_date = _parse_tx_date(tx_date_str)
                amount = _parse_tx_amount(amount_str)

                errors = []
                if not tx_date:
                    errors.append('Invalid or missing transaction date')
                if amount is None or amount <= 0:
                    errors.append('Amount must be a positive number')

                policy = None
                matched_ref = reference
                if not errors:
                    policy, matched_ref = match_bank_reference_to_policy(reference, description, scoped_policies)
                    if not policy:
                        errors.append('No matching policy found for reference/description')

                if errors:
                    error_total += 1
                else:
                    matched_total += 1

                if idx <= 50:
                    preview_rows.append({
                        'row_number': idx,
                        'transaction_date': tx_date_str,
                        'amount': amount_str,
                        'reference': reference or matched_ref,
                        'description': description,
                        'policy': policy,
                        'status': 'error' if errors else 'ok',
                        'errors': errors,
                    })

            request.session['bank_reconciliation_batch'] = batch.id
            return render(request, 'import_data/bank_reconciliation_preview.html', {
                'batch': batch,
                'preview_rows': preview_rows,
                'matched_total': matched_total,
                'error_total': error_total,
            })
        except Exception as exc:
            messages.error(request, f"An error occurred while reading the bank file: {exc}")
            return render(request, self.template_name, {'form': form})


@method_decorator(login_required, name='dispatch')
class BankReconciliationPreviewView(View):
    """
    Reconcile a staged bank statement CSV into live Payment + PaymentAllocation records,
    skip duplicates, update policy statuses, and record BankReconciliationRowLog entries.
    """
    template_name = 'import_data/bank_reconciliation_preview.html'

    def get(self, request):
        batch_id = request.session.get('bank_reconciliation_batch')
        if not batch_id:
            return redirect('import_data:bank_statement_import')
        batch = get_object_or_404(BankReconciliationImport, id=batch_id)
        logs = batch.row_logs.all().order_by('row_number')
        return render(request, self.template_name, {'batch': batch, 'logs': logs, 'applied': logs.exists()})

    def post(self, request):
        batch_id = request.POST.get('batch_id') or request.session.get('bank_reconciliation_batch')
        batch = get_object_or_404(BankReconciliationImport, id=batch_id)

        lines = read_csv_lines(batch.file)
        reader = csv.DictReader(lines)
        scoped_policies = filter_by_user_scope(
            Policy.objects.select_related('member', 'scheme', 'scheme__branch', 'plan', 'underwritten_by'),
            request.user,
            Policy,
        )

        created_count = 0
        duplicate_count = 0
        error_count = 0
        logs = []

        with transaction.atomic():
            for idx, row in enumerate(reader, start=1):
                tx_date_str, amount_str, reference, description = _extract_row_fields(row)
                tx_date = _parse_tx_date(tx_date_str)
                amount = _parse_tx_amount(amount_str)

                errors = []
                if not tx_date:
                    errors.append('Invalid or missing transaction date')
                if amount is None or amount <= 0:
                    errors.append('Amount must be a positive number')

                if errors:
                    log = BankReconciliationRowLog.objects.create(
                        import_batch=batch,
                        row_number=idx,
                        transaction_date=tx_date_str[:50],
                        amount=amount_str[:50],
                        status='error',
                        error_message='; '.join(errors),
                    )
                    logs.append(log)
                    error_count += 1
                    continue

                policy, matched_ref = match_bank_reference_to_policy(reference, description, scoped_policies)
                if not policy:
                    log = BankReconciliationRowLog.objects.create(
                        import_batch=batch,
                        row_number=idx,
                        transaction_date=tx_date.isoformat(),
                        amount=f"{amount:.2f}",
                        status='error',
                        error_message=f"No matching policy found for '{reference or description}'",
                    )
                    logs.append(log)
                    error_count += 1
                    continue

                ext_ref = (reference or matched_ref or f"BANK-{batch.pk}-{idx}")[:100]
                duplicate_exists = Payment.objects.filter(
                    policy=policy,
                    date=tx_date,
                    amount=amount,
                    reference_number=ext_ref,
                    status='COMPLETED',
                ).exists()

                if duplicate_exists:
                    log = BankReconciliationRowLog.objects.create(
                        import_batch=batch,
                        row_number=idx,
                        transaction_date=tx_date.isoformat(),
                        amount=f"{amount:.2f}",
                        status='error',
                        error_message=f"Duplicate payment skipped (ref {ext_ref})",
                    )
                    logs.append(log)
                    duplicate_count += 1
                    continue

                payment = Payment.objects.create(
                    member=policy.member,
                    policy=policy,
                    amount=amount,
                    date=tx_date,
                    payment_method='BANK_TRANSFER',
                    status='COMPLETED',
                    reference_number=ext_ref,
                    notes=f"Bank reconciliation batch #{batch.pk}: {description}".strip(),
                    created_by=request.user,
                    ip_address=request.META.get('REMOTE_ADDR'),
                )
                coverage_month = infer_coverage_month_for_payment(payment)
                PaymentAllocation.objects.create(
                    payment=payment,
                    policy=policy,
                    member=policy.member,
                    coverage_month=coverage_month,
                    allocated_amount=amount,
                    allocation_status='ALLOCATED',
                    notes=f"Bank statement reconciliation batch #{batch.pk}",
                    created_by=request.user,
                )
                update_policy_status(policy)

                log = BankReconciliationRowLog.objects.create(
                    import_batch=batch,
                    row_number=idx,
                    transaction_date=tx_date.isoformat(),
                    amount=f"{amount:.2f}",
                    status='success',
                    error_message='',
                )
                logs.append(log)
                created_count += 1

        messages.success(
            request,
            f"Bank reconciliation complete: {created_count} payment(s) posted & allocated, "
            f"{duplicate_count} duplicate(s) skipped, {error_count} unmatched/error row(s).",
        )
        return render(request, self.template_name, {
            'batch': batch,
            'logs': logs,
            'applied': True,
            'created_count': created_count,
            'duplicate_count': duplicate_count,
            'error_count': error_count,
        })
