"""
Services for LegacyCore monthly Scheme System Billing:
  - Usage aggregation from SMSLog & WhatsAppMessageLog
  - Idempotent monthly invoice generation/refresh (freezes PAID/WAIVED invoices)
  - Branded A4 PDF invoice rendering (WeasyPrint -> xhtml2pdf -> minimal PDF fallback)
  - Emailing PDF invoices to scheme contacts
"""

from __future__ import annotations

import calendar
import io
import logging
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.mail import EmailMessage
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from members.communications.models import SMSLog
from schemes.models import Scheme
from settings_app.models import SchemeBillingInvoice, SystemBillingSettings
from whatsapp_gateway.models import WhatsAppMessageLog

logger = logging.getLogger(__name__)

TWO_PLACES = Decimal('0.01')


def _round_money(value: Decimal) -> Decimal:
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def normalize_billing_month(value=None) -> date:
    """Convert 'YYYY-MM', 'YYYY-MM-DD', or date into first day of that month."""
    if isinstance(value, datetime):
        return value.date().replace(day=1)
    if isinstance(value, date):
        return value.replace(day=1)
    raw = (str(value or '')).strip()
    if raw:
        for fmt in ('%Y-%m', '%Y-%m-%d'):
            try:
                return datetime.strptime(raw, fmt).date().replace(day=1)
            except ValueError:
                continue
    return timezone.localdate().replace(day=1)


def compute_due_date(billing_month: date, due_day: int) -> date:
    month_start = normalize_billing_month(billing_month)
    last_day = calendar.monthrange(month_start.year, month_start.month)[1]
    safe_day = max(1, min(int(due_day or 7), last_day))
    return month_start.replace(day=safe_day)


def compute_scheme_usage_for_month(scheme: Scheme, billing_month: date) -> dict:
    """Return billable SMS and Meta WhatsApp message counts for a scheme & month."""
    month_start = normalize_billing_month(billing_month)
    next_month = month_start + relativedelta(months=1)

    sms_count = (
        SMSLog.objects.filter(
            Q(scheme=scheme) | Q(policy__scheme=scheme),
            status__iexact='SENT',
            sent_at__date__gte=month_start,
            sent_at__date__lt=next_month,
        )
        .distinct()
        .count()
    )

    wa_qs = WhatsAppMessageLog.objects.filter(
        Q(scheme=scheme) | Q(policy__scheme=scheme),
        status__in=['sent', 'delivered', 'read'],
        created_at__date__gte=month_start,
        created_at__date__lt=next_month,
    ).distinct()

    whatsapp_auth_count = wa_qs.filter(category='authentication').count()
    whatsapp_utility_count = wa_qs.filter(category='utility').count()

    return {
        'sms_count': sms_count,
        'whatsapp_auth_count': whatsapp_auth_count,
        'whatsapp_utility_count': whatsapp_utility_count,
    }


def generate_or_refresh_scheme_invoice(
    scheme: Scheme,
    billing_month: date,
    billing_settings: Optional[SystemBillingSettings] = None,
) -> tuple[Optional[SchemeBillingInvoice], bool]:
    """
    Create or refresh an UNPAID monthly invoice for the given scheme.
    - When `scheme.billing_paid_by_branch=True`, the base monthly system fee is R0.00
      (covered by the branch), while the scheme is STILL invoiced directly for its own
      SMS and WhatsApp usage whenever usage > R0.00.
    - If a branch-paid scheme has R0.00 total usage, any UNPAID invoice is deleted and `(None, False)` is returned.
    - Already PAID or WAIVED invoices are left untouched (returns `(invoice, False)`).
    """
    month_start = normalize_billing_month(billing_month)
    cfg = billing_settings or SystemBillingSettings.get_solo()

    existing = SchemeBillingInvoice.objects.filter(scheme=scheme, billing_month=month_start).first()
    if existing and existing.status in ('PAID', 'WAIVED'):
        return existing, False

    usage = compute_scheme_usage_for_month(scheme, month_start)
    base_fee = Decimal('0.00') if scheme.billing_paid_by_branch else _round_money(Decimal(cfg.monthly_system_fee))
    sms_rate = Decimal(cfg.sms_unit_rate)
    wa_auth_rate = Decimal(cfg.whatsapp_auth_unit_rate)
    wa_util_rate = Decimal(cfg.whatsapp_utility_unit_rate)

    sms_total = _round_money(Decimal(usage['sms_count']) * sms_rate)
    wa_auth_total = _round_money(Decimal(usage['whatsapp_auth_count']) * wa_auth_rate)
    wa_util_total = _round_money(Decimal(usage['whatsapp_utility_count']) * wa_util_rate)
    total_amount = _round_money(base_fee + sms_total + wa_auth_total + wa_util_total)
    due_date = compute_due_date(month_start, cfg.due_day_of_month)

    if scheme.billing_paid_by_branch and total_amount <= Decimal('0.00'):
        if existing:
            existing.delete()
        return None, False

    if existing:
        existing.due_date = due_date
        existing.base_system_fee = base_fee
        existing.sms_count = usage['sms_count']
        existing.sms_unit_rate = sms_rate
        existing.sms_total = sms_total
        existing.whatsapp_auth_count = usage['whatsapp_auth_count']
        existing.whatsapp_auth_unit_rate = wa_auth_rate
        existing.whatsapp_auth_total = wa_auth_total
        existing.whatsapp_utility_count = usage['whatsapp_utility_count']
        existing.whatsapp_utility_unit_rate = wa_util_rate
        existing.whatsapp_utility_total = wa_util_total
        existing.total_amount = total_amount
        existing.save(
            update_fields=[
                'due_date',
                'base_system_fee',
                'sms_count',
                'sms_unit_rate',
                'sms_total',
                'whatsapp_auth_count',
                'whatsapp_auth_unit_rate',
                'whatsapp_auth_total',
                'whatsapp_utility_count',
                'whatsapp_utility_unit_rate',
                'whatsapp_utility_total',
                'total_amount',
                'updated_at',
            ]
        )
        return existing, False

    invoice_number = f'LC-{month_start:%Y%m}-{scheme.pk:04d}'
    invoice = SchemeBillingInvoice.objects.create(
        scheme=scheme,
        billing_month=month_start,
        invoice_number=invoice_number,
        due_date=due_date,
        base_system_fee=base_fee,
        sms_count=usage['sms_count'],
        sms_unit_rate=sms_rate,
        sms_total=sms_total,
        whatsapp_auth_count=usage['whatsapp_auth_count'],
        whatsapp_auth_unit_rate=wa_auth_rate,
        whatsapp_auth_total=wa_auth_total,
        whatsapp_utility_count=usage['whatsapp_utility_count'],
        whatsapp_utility_unit_rate=wa_util_rate,
        whatsapp_utility_total=wa_util_total,
        total_amount=total_amount,
        status='UNPAID',
    )
    return invoice, True


def generate_monthly_invoices_for_all_schemes(billing_month: date) -> dict:
    """
    Generate/refresh invoices for all active non-DEMO schemes for the billing month.
    Schemes with `billing_paid_by_branch=True` have R0.00 system fee and are invoiced
    solely for their SMS & WhatsApp usage (skipped only when usage is R0.00).
    """
    month_start = normalize_billing_month(billing_month)
    cfg = SystemBillingSettings.get_solo()
    schemes = (
        Scheme.objects.select_related('branch')
        .filter(active=True)
        .exclude(branch__code='DEMO')
        .order_by('name')
    )
    stats = {
        'created': 0,
        'updated': 0,
        'skipped_paid': 0,
        'branch_paid_usage_billed': 0,
        'excluded_branch_paid': 0,
    }
    for scheme in schemes:
        existing_status = (
            SchemeBillingInvoice.objects.filter(scheme=scheme, billing_month=month_start)
            .values_list('status', flat=True)
            .first()
        )
        if existing_status in ('PAID', 'WAIVED'):
            stats['skipped_paid'] += 1
            continue
        inv, created = generate_or_refresh_scheme_invoice(scheme, month_start, billing_settings=cfg)
        if inv is None:
            stats['excluded_branch_paid'] += 1
            continue
        if created:
            stats['created'] += 1
        else:
            stats['updated'] += 1
        if scheme.billing_paid_by_branch:
            stats['branch_paid_usage_billed'] += 1
    return stats


def _build_minimal_pdf_fallback(invoice: SchemeBillingInvoice, cfg: SystemBillingSettings) -> bytes:
    """Generate a simple valid single-page PDF using ReportLab/stdlib fallback if HTML PDF engines are unavailable."""
    fee_label = (
        'LegacyCore Monthly System Fee (Covered by Branch)'
        if (invoice.base_system_fee == Decimal('0.00') and invoice.scheme.billing_paid_by_branch)
        else 'LegacyCore Monthly System Fee'
    )
    lines = [
        f'{cfg.company_name} - SYSTEM INVOICE',
        f'Invoice Number: {invoice.invoice_number}',
        f'Scheme: {invoice.scheme.name}',
        f'Billing Month: {invoice.billing_month:%B %Y}',
        f'Due Date: {invoice.due_date:%Y-%m-%d}',
        f'Status: {invoice.status}',
        '-' * 56,
        f'{fee_label}: R{invoice.base_system_fee:.2f}',
        f'SMS Messages ({invoice.sms_count} x R{invoice.sms_unit_rate:.2f}): R{invoice.sms_total:.2f}',
        f'WhatsApp Auth OTP ({invoice.whatsapp_auth_count} x R{invoice.whatsapp_auth_unit_rate:.2f}): R{invoice.whatsapp_auth_total:.2f}',
        f'WhatsApp Utility ({invoice.whatsapp_utility_count} x R{invoice.whatsapp_utility_unit_rate:.2f}): R{invoice.whatsapp_utility_total:.2f}',
        '-' * 56,
        f'TOTAL DUE: R{invoice.total_amount:.2f}',
        f'Bank: {cfg.bank_name} | Account: {cfg.account_number} | Branch: {cfg.branch_code}',
        f'Reference: {invoice.invoice_number}',
    ]
    def _esc(s: str) -> str:
        return s.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')

    stream_lines = ['BT', '/F1 11 Tf', '50 760 Td', '16 TL']
    for line in lines:
        stream_lines.append(f'({_esc(line)}) Tj T*')
    stream_lines.append('ET')
    content = '\n'.join(stream_lines).encode('latin-1', errors='replace')

    objs = [
        b'1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n',
        b'2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n',
        b'3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n',
        f'4 0 obj << /Length {len(content)} >> stream\n'.encode('ascii') + content + b'\nendstream endobj\n',
        b'5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n',
    ]
    buf = io.BytesIO()
    buf.write(b'%PDF-1.4\n')
    offsets = [0]
    for obj in objs:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode('ascii'))
    for off in offsets[1:]:
        buf.write(f'{off:010d} 00000 n \n'.encode('ascii'))
    buf.write(
        f'trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode('ascii')
    )
    return buf.getvalue()


def render_invoice_pdf_bytes(
    invoice: SchemeBillingInvoice,
    billing_settings: Optional[SystemBillingSettings] = None,
) -> bytes:
    """Render a branded A4 PDF invoice for the given SchemeBillingInvoice."""
    cfg = billing_settings or SystemBillingSettings.get_solo()
    html = render_to_string(
        'dashboard/billing_invoice_pdf.html',
        {'invoice': invoice, 'billing': cfg},
    )

    try:
        from members.utils.pdf_generator import _get_weasyprint
        from utils.pdf_fonts import get_weasyprint_font_config_and_css

        HTML, CSS = _get_weasyprint()
        font_config, font_css = get_weasyprint_font_config_and_css()
        return HTML(string=html, base_url=str(settings.BASE_DIR)).write_pdf(
            stylesheets=[CSS(string=font_css, font_config=font_config)],
            font_config=font_config,
        )
    except Exception as exc:
        logger.warning('WeasyPrint unavailable for invoice PDF (%s); trying xhtml2pdf fallback.', exc)

    try:
        from xhtml2pdf import pisa

        out = io.BytesIO()
        status = pisa.CreatePDF(html, dest=out)
        if not status.err:
            return out.getvalue()
    except Exception as exc:
        logger.warning('xhtml2pdf unavailable for invoice PDF (%s); using minimal PDF fallback.', exc)

    return _build_minimal_pdf_fallback(invoice, cfg)


def email_scheme_invoice(
    invoice: SchemeBillingInvoice,
    billing_settings: Optional[SystemBillingSettings] = None,
) -> tuple[bool, str]:
    """Email the invoice PDF to the scheme's configured email address."""
    cfg = billing_settings or SystemBillingSettings.get_solo()
    recipient = (invoice.scheme.email or '').strip()
    if not recipient:
        return False, f'Scheme "{invoice.scheme.name}" does not have an email address configured.'

    pdf_bytes = render_invoice_pdf_bytes(invoice, billing_settings=cfg)
    subject = f'Invoice {invoice.invoice_number} — {cfg.company_name} ({invoice.billing_month:%B %Y})'
    fee_note = (
        f'R{invoice.base_system_fee:,.2f} (Covered by Branch)'
        if (invoice.base_system_fee == Decimal('0.00') and invoice.scheme.billing_paid_by_branch)
        else f'R{invoice.base_system_fee:,.2f}'
    )
    body = (
        f'Dear {invoice.scheme.owner_full_name or invoice.scheme.name},\n\n'
        f'Please find attached your LegacyCore system invoice {invoice.invoice_number} '
        f'for {invoice.billing_month:%B %Y}.\n\n'
        f'Summary:\n'
        f'  • Monthly System Fee: {fee_note}\n'
        f'  • SMS Usage ({invoice.sms_count} × R{invoice.sms_unit_rate:.2f}): R{invoice.sms_total:,.2f}\n'
        f'  • WhatsApp Auth OTP ({invoice.whatsapp_auth_count} × R{invoice.whatsapp_auth_unit_rate:.2f}): R{invoice.whatsapp_auth_total:,.2f}\n'
        f'  • WhatsApp Utility ({invoice.whatsapp_utility_count} × R{invoice.whatsapp_utility_unit_rate:.2f}): R{invoice.whatsapp_utility_total:,.2f}\n'
        f'  • Total Due: R{invoice.total_amount:,.2f} (Due by {invoice.due_date:%d %B %Y})\n\n'
        f'Banking Details:\n'
        f'  Bank: {cfg.bank_name or "TBA"}\n'
        f'  Account Holder: {cfg.account_holder}\n'
        f'  Account Number: {cfg.account_number or "TBA"}\n'
        f'  Branch Code: {cfg.branch_code or "TBA"}\n'
        f'  Reference: {invoice.invoice_number}\n\n'
        f'{cfg.invoice_notes}\n\n'
        f'Kind regards,\n{cfg.company_name}'
    )

    try:
        email = EmailMessage(
            subject=subject,
            body=body,
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', cfg.billing_email or 'noreply@legacyadmin.co.za'),
            to=[recipient],
        )
        email.attach(f'{invoice.invoice_number}.pdf', pdf_bytes, 'application/pdf')
        email.send(fail_silently=False)
        invoice.emailed_at = timezone.now()
        invoice.save(update_fields=['emailed_at', 'updated_at'])
        return True, f'Invoice {invoice.invoice_number} emailed to {recipient}.'
    except Exception as exc:
        logger.exception('Failed to email invoice %s to %s', invoice.invoice_number, recipient)
        return False, f'Could not email invoice {invoice.invoice_number}: {exc}'
