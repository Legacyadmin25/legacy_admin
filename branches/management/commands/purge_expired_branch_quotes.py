"""
Management command to delete expired BranchBookQuote records older than 3 months (90 days)
that have not been marked as taken up.

Usage:
  python manage.py purge_expired_branch_quotes --dry-run
  python manage.py purge_expired_branch_quotes
"""

from django.core.management.base import BaseCommand

from branches.services_quoting import purge_expired_quotes


class Command(BaseCommand):
    help = 'Delete expired (90+ day) BranchBookQuote records not marked as taken up.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview quotes that would be deleted without removing them.',
        )

    def handle(self, *args, **options):
        dry_run = bool(options['dry_run'])
        count, refs = purge_expired_quotes(dry_run=dry_run)
        mode = 'DRY-RUN' if dry_run else 'PURGED'
        if count == 0:
            self.stdout.write(f'[{mode}] No expired branch book quotes found.')
            return
        self.stdout.write(f'[{mode}] {count} expired branch book quote(s): {", ".join(refs[:25])}')
        if not dry_run:
            self.stdout.write(self.style.SUCCESS(f'Deleted {count} expired quote(s) and their row data.'))
