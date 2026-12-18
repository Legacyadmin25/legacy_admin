"""
Django management command to cleanly import all 39 existing TFSG schemes
from the TFSG Master Policy List CNT workbook.

Usage (dry-run by default):
  python manage.py import_tfsg_master \
    --file reconciliation_input/TFSG_Master_Policy_List_CNT.xlsx \
    --output-report reconciliation_output/tfsg_import_audit.xlsx

Pass `--apply` to persist changes atomically per scheme.
"""

from __future__ import annotations

import os

from django.core.management.base import BaseCommand, CommandError

from import_data.services_tfsg_import import (
    execute_tfsg_import,
    parse_tfsg_workbook,
    write_tfsg_audit_workbook,
)


class Command(BaseCommand):
    help = 'Parse, clean, audit, and import all 39 existing TFSG schemes from the TFSG Master workbook.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--file',
            required=True,
            help='Path to TFSG_Master_Policy_List_CNT.xlsx',
        )
        parser.add_argument(
            '--branch',
            default='TFSG',
            help='Target branch name in LegacyCore (default: TFSG)',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to database (default is dry-run with zero DB writes).',
        )
        parser.add_argument(
            '--schemes',
            default='',
            help='Optional comma-separated list of scheme or sheet names to restrict the run.',
        )
        parser.add_argument(
            '--output-report',
            default='reconciliation_output/tfsg_import_audit.xlsx',
            help='Output Excel audit workbook path.',
        )

    def handle(self, *args, **options):
        xlsx_path = options['file']
        if not os.path.exists(xlsx_path):
            raise CommandError(f'Input workbook not found: {xlsx_path}')

        branch_name = (options['branch'] or 'TFSG').strip()
        apply_changes = bool(options['apply'])
        raw_schemes = (options['schemes'] or '').strip()
        allowed_schemes = (
            {s.strip() for s in raw_schemes.split(',') if s.strip()}
            if raw_schemes
            else None
        )
        output_report = options['output_report']

        self.stdout.write(f'Parsing {xlsx_path} ...')
        parsed = parse_tfsg_workbook(xlsx_path, allowed_schemes=allowed_schemes)
        if not parsed.schemes:
            raise CommandError('No matching active TFSG schemes found in workbook.')

        try:
            summary = execute_tfsg_import(parsed, branch_name=branch_name, apply=apply_changes)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        report_abs = write_tfsg_audit_workbook(parsed, summary, output_report)

        totals = summary['totals']
        self.stdout.write(self.style.SUCCESS(f"TFSG Master Import finished ({summary['mode']})"))
        self.stdout.write(f"  Branch           : {summary['branch']}")
        self.stdout.write(f"  Active schemes   : {summary['schemes_count']}")
        self.stdout.write(f"  Skipped tabs     : {len(parsed.skipped_tabs)}")
        self.stdout.write(f"  Source policies  : {totals.get('source_policies', 0)}")
        self.stdout.write(f"  Source deps/sp   : {totals.get('source_dependents', 0)}")
        self.stdout.write(f"  Plans pulled     : {totals.get('plans_pulled', 0)}")
        self.stdout.write(f"  Plans fallback   : {totals.get('plans_fallback_created', 0)}")
        self.stdout.write(
            f"  Policies         : created={totals.get('policies_created', 0)}, "
            f"updated={totals.get('policies_updated', 0)}"
        )
        self.stdout.write(
            f"  Spouses          : created={totals.get('spouses_created', 0)}, "
            f"updated={totals.get('spouses_updated', 0)}"
        )
        self.stdout.write(
            f"  Dependents       : created={totals.get('dependents_created', 0)}, "
            f"updated={totals.get('dependents_updated', 0)}"
        )
        self.stdout.write(f"  Collisions fixed : {len(parsed.policy_collisions)}")
        self.stdout.write(f"  Dup ID events    : {len(parsed.duplicate_id_events)}")
        self.stdout.write(f"  Blank plan mains : {len(parsed.blank_plans)}")
        self.stdout.write(f"  OM plans         : {len(parsed.om_plans)}")
        self.stdout.write(f"  Audit workbook   : {report_abs}")
