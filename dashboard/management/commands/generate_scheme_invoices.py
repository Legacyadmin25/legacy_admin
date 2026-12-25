"""
Generate monthly LegacyCore system invoices for all active non-DEMO schemes.

Usage:
  python manage.py generate_scheme_invoices --dry-run
  python manage.py generate_scheme_invoices --month 2026-12
  python manage.py generate_scheme_invoices --month 2026-12 --email
"""

from django.core.management.base import BaseCommand

from dashboard.services_billing import (
    email_scheme_invoice,
    generate_monthly_invoices_for_all_schemes,
    normalize_billing_month,
)
from schemes.models import Scheme
from settings_app.models import SchemeBillingInvoice, SystemBillingSettings


class Command(BaseCommand):
    help = 'Generate/refresh monthly system fee + SMS/WhatsApp usage invoices for active schemes.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--month',
            type=str,
            default='',
            help='Billing month in YYYY-MM format (defaults to current month).',
        )
        parser.add_argument(
            '--email',
            action='store_true',
            help='Email each unpaid invoice PDF to the scheme email address.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Preview how many schemes would be invoiced without writing to the database.',
        )

    def handle(self, *args, **options):
        billing_month = normalize_billing_month(options['month'])
        dry_run = bool(options['dry_run'])
        send_emails = bool(options['email'])

        if dry_run:
            base_qs = Scheme.objects.filter(active=True).exclude(branch__code='DEMO')
            count = base_qs.filter(billing_paid_by_branch=False).count()
            excluded = base_qs.filter(billing_paid_by_branch=True).count()
            cfg = SystemBillingSettings.get_solo()
            self.stdout.write(
                f'[DRY-RUN] Would generate/refresh {count} invoices for {billing_month:%B %Y} '
                f'({excluded} excluded (branch pays)) '
                f'(base R{cfg.monthly_system_fee:.2f}, SMS R{cfg.sms_unit_rate:.2f}, '
                f'WA Auth R{cfg.whatsapp_auth_unit_rate:.2f}, WA Util R{cfg.whatsapp_utility_unit_rate:.2f}).'
            )
            return

        stats = generate_monthly_invoices_for_all_schemes(billing_month)
        self.stdout.write(
            self.style.SUCCESS(
                f"Invoices for {billing_month:%B %Y}: "
                f"created={stats['created']}, updated={stats['updated']}, "
                f"skipped_paid={stats['skipped_paid']}, "
                f"excluded_branch_paid={stats['excluded_branch_paid']}"
            )
        )

        if send_emails:
            sent = 0
            failed = 0
            unpaid_qs = SchemeBillingInvoice.objects.select_related('scheme').filter(
                billing_month=billing_month,
                status='UNPAID',
            )
            for inv in unpaid_qs:
                ok, msg = email_scheme_invoice(inv)
                if ok:
                    sent += 1
                    self.stdout.write(f'  [EMAILED] {msg}')
                else:
                    failed += 1
                    self.stdout.write(self.style.WARNING(f'  [SKIPPED] {msg}'))
            self.stdout.write(f'Email summary: sent={sent}, skipped/failed={failed}')
