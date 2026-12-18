"""
POPIA staging-data privacy helpers for AI-Assisted Branch Imports.

After a staged BranchAIImportBatch is committed into encrypted Member / Policy /
Dependent tables, sensitive identifiers and contact details on the staging
BranchAIImportRow records are masked/cleared to minimize plaintext PII retention.
"""
from typing import Iterable, Optional

from import_data.models import BranchAIImportRow


def mask_identifier_last4(value: Optional[str]) -> str:
    """
    Mask an ID or passport string, keeping only the trailing 4 characters
    (e.g. '9001015009087' -> '*********9087'). Idempotent if already masked.
    """
    val = str(value or '').strip()
    if not val:
        return ''
    if '*' in val:
        return val
    if len(val) > 4:
        return ('*' * (len(val) - 4)) + val[-4:]
    return '*' * len(val)


def scrub_committed_batch_pii(
    batch,
    loaded_row_ids: Optional[Iterable[int]] = None,
    scrub_all_rows: bool = False,
    dry_run: bool = False,
) -> dict:
    """
    Scrub plaintext PII from staging BranchAIImportRow records on a batch.

    - For committed/loaded rows (or all rows when scrub_all_rows=True):
      masks id_number and passport_number to last-4, and clears date_of_birth,
      phone_number, email, address, and raw_payload.
    - For unloaded/error rows when scrub_all_rows=False:
      clears raw_payload immediately while keeping structured fields so
      'Export Not Loaded & Errors' continues to help staff fix rejected rows.
    """
    rows = list(
        BranchAIImportRow.objects.filter(batch=batch).only(
            'id',
            'include_in_import',
            'validation_status',
            'id_number',
            'passport_number',
            'date_of_birth',
            'phone_number',
            'email',
            'address',
            'raw_payload',
        )
    )
    loaded_id_set = set(loaded_row_ids) if loaded_row_ids is not None else None

    rows_to_update = []
    rows_scrubbed = 0
    raw_payloads_cleared = 0

    for row in rows:
        if scrub_all_rows:
            is_loaded = True
        elif loaded_id_set is not None:
            is_loaded = row.pk in loaded_id_set
        else:
            is_loaded = bool(row.include_in_import and row.validation_status != 'ERROR')

        changed = False
        if row.raw_payload:
            row.raw_payload = {}
            raw_payloads_cleared += 1
            changed = True

        if is_loaded:
            row_pii_changed = False
            masked_id = mask_identifier_last4(row.id_number)
            if masked_id != (row.id_number or ''):
                row.id_number = masked_id
                row_pii_changed = True
            masked_passport = mask_identifier_last4(row.passport_number)
            if masked_passport != (row.passport_number or ''):
                row.passport_number = masked_passport
                row_pii_changed = True
            for field in ('date_of_birth', 'phone_number', 'email', 'address'):
                if getattr(row, field, ''):
                    setattr(row, field, '')
                    row_pii_changed = True
            if row_pii_changed:
                rows_scrubbed += 1
                changed = True

        if changed:
            rows_to_update.append(row)

    if rows_to_update and not dry_run:
        BranchAIImportRow.objects.bulk_update(
            rows_to_update,
            [
                'id_number',
                'passport_number',
                'date_of_birth',
                'phone_number',
                'email',
                'address',
                'raw_payload',
            ],
            batch_size=100,
        )

    return {
        'rows_scrubbed': rows_scrubbed,
        'raw_payloads_cleared': raw_payloads_cleared,
        'rows_updated': len(rows_to_update),
    }
