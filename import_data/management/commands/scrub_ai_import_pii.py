from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from import_data.models import BranchAIImportBatch
from import_data.services_privacy import scrub_committed_batch_pii


class Command(BaseCommand):
    help = (
        'Scrub plaintext PII (ID numbers, passports, DOB, phone, email, address, raw_payload) '
        'from historical AI Branch Import staging batches.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview how many staging rows would be scrubbed without modifying the database.',
        )
        parser.add_argument(
            '--all-rows',
            action='store_true',
            help='Also scrub unloaded/error rows and FAILED batches in addition to committed rows.',
        )
        parser.add_argument(
            '--older-than-days',
            type=int,
            default=None,
            help='Only process batches created at least N days ago.',
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get('dry_run'))
        all_rows = bool(options.get('all_rows'))
        older_than_days = options.get('older_than_days')

        statuses = ['COMMITTED', 'FAILED'] if all_rows else ['COMMITTED']
        qs = BranchAIImportBatch.objects.filter(status__in=statuses).order_by('id')
        if older_than_days is not None:
            cutoff = timezone.now() - timedelta(days=int(older_than_days))
            qs = qs.filter(created_at__lte=cutoff)

        batches = list(qs)
        total_scrubbed = 0
        total_raw_cleared = 0
        total_updated = 0

        for batch in batches:
            res = scrub_committed_batch_pii(
                batch,
                scrub_all_rows=all_rows,
                dry_run=dry_run,
            )
            total_scrubbed += res['rows_scrubbed']
            total_raw_cleared += res['raw_payloads_cleared']
            total_updated += res['rows_updated']

        mode = 'DRY_RUN' if dry_run else 'APPLIED'
        self.stdout.write(
            f'AI Import PII Scrub ({mode}): batches={len(batches)}, '
            f'rows_scrubbed={total_scrubbed}, raw_payloads_cleared={total_raw_cleared}, '
            f'rows_updated={total_updated}'
        )
