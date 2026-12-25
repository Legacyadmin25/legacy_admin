from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from config.permissions import get_user_schemes, user_has_role
from settings_app.models import SchemeBillingInvoice, SystemBillingSettings

from .services_billing import (
    email_scheme_invoice,
    generate_monthly_invoices_for_all_schemes,
    normalize_billing_month,
    render_invoice_pdf_bytes,
)


def _is_billing_admin(user) -> bool:
    return bool(user.is_superuser or user_has_role(user, 'Administrator'))


def _parse_decimal(raw, fallback: Decimal) -> Decimal:
    try:
        val = Decimal(str(raw).strip())
        return val if val >= 0 else fallback
    except (InvalidOperation, ValueError, TypeError):
        return fallback


@login_required
def scheme_billing_hub(request):
    """Admin hub to configure monthly system fee rates, bank details, and manage scheme invoices."""
    if not _is_billing_admin(request.user):
        raise PermissionDenied('Only Administrators can manage Scheme System Billing.')

    cfg = SystemBillingSettings.get_solo()
    billing_month = normalize_billing_month(request.GET.get('month') or request.POST.get('billing_month'))
    month_param = billing_month.strftime('%Y-%m')

    if request.method == 'POST':
        action = (request.POST.get('action') or '').strip()

        if action == 'save_settings':
            cfg.monthly_system_fee = _parse_decimal(request.POST.get('monthly_system_fee'), cfg.monthly_system_fee)
            cfg.sms_unit_rate = _parse_decimal(request.POST.get('sms_unit_rate'), cfg.sms_unit_rate)
            cfg.whatsapp_auth_unit_rate = _parse_decimal(
                request.POST.get('whatsapp_auth_unit_rate'), cfg.whatsapp_auth_unit_rate
            )
            cfg.whatsapp_utility_unit_rate = _parse_decimal(
                request.POST.get('whatsapp_utility_unit_rate'), cfg.whatsapp_utility_unit_rate
            )
            try:
                due_day = int(request.POST.get('due_day_of_month') or cfg.due_day_of_month)
                cfg.due_day_of_month = max(1, min(31, due_day))
            except (TypeError, ValueError):
                pass
            cfg.show_dashboard_banner = request.POST.get('show_dashboard_banner') == 'on'
            cfg.company_name = (request.POST.get('company_name') or cfg.company_name).strip()
            cfg.company_registration = (request.POST.get('company_registration') or '').strip()
            cfg.vat_number = (request.POST.get('vat_number') or '').strip()
            cfg.billing_email = (request.POST.get('billing_email') or '').strip()
            cfg.billing_phone = (request.POST.get('billing_phone') or '').strip()
            cfg.bank_name = (request.POST.get('bank_name') or '').strip()
            cfg.account_holder = (request.POST.get('account_holder') or '').strip()
            cfg.account_number = (request.POST.get('account_number') or '').strip()
            cfg.branch_code = (request.POST.get('branch_code') or '').strip()
            cfg.account_type = (request.POST.get('account_type') or '').strip()
            cfg.invoice_notes = (request.POST.get('invoice_notes') or '').strip()
            cfg.save()
            messages.success(request, 'System billing rates and banking details updated.')
            return redirect(f'{request.path}?month={month_param}')

        if action == 'generate_month':
            stats = generate_monthly_invoices_for_all_schemes(billing_month)
            messages.success(
                request,
                f"Invoices generated for {billing_month:%B %Y}: "
                f"{stats['created']} created, {stats['updated']} refreshed, {stats['skipped_paid']} already paid/waived.",
            )
            return redirect(f'{request.path}?month={month_param}')

        invoice_id = request.POST.get('invoice_id')
        if invoice_id and action in ('mark_paid', 'mark_unpaid', 'waive', 'email_invoice'):
            invoice = get_object_or_404(SchemeBillingInvoice.objects.select_related('scheme'), pk=invoice_id)
            if action == 'mark_paid':
                invoice.status = 'PAID'
                invoice.paid_at = timezone.now()
                invoice.payment_reference = (request.POST.get('payment_reference') or invoice.payment_reference or invoice.invoice_number).strip()
                invoice.marked_by = request.user
                invoice.save(update_fields=['status', 'paid_at', 'payment_reference', 'marked_by', 'updated_at'])
                messages.success(request, f'Invoice {invoice.invoice_number} marked as PAID.')
            elif action == 'mark_unpaid':
                invoice.status = 'UNPAID'
                invoice.paid_at = None
                invoice.marked_by = request.user
                invoice.save(update_fields=['status', 'paid_at', 'marked_by', 'updated_at'])
                messages.info(request, f'Invoice {invoice.invoice_number} marked as UNPAID.')
            elif action == 'waive':
                invoice.status = 'WAIVED'
                invoice.marked_by = request.user
                invoice.save(update_fields=['status', 'marked_by', 'updated_at'])
                messages.info(request, f'Invoice {invoice.invoice_number} marked as WAIVED.')
            elif action == 'email_invoice':
                ok, msg = email_scheme_invoice(invoice, billing_settings=cfg)
                if ok:
                    messages.success(request, msg)
                else:
                    messages.error(request, msg)
            return redirect(f'{request.path}?month={month_param}')

    invoices = (
        SchemeBillingInvoice.objects.select_related('scheme', 'scheme__branch', 'marked_by')
        .filter(billing_month=billing_month)
        .order_by('scheme__name')
    )

    zero = Decimal('0.00')
    totals = invoices.aggregate(
        billed=Sum('total_amount'),
        paid=Sum('total_amount', filter=Q(status='PAID')),
        outstanding=Sum('total_amount', filter=Q(status='UNPAID')),
        sms_total=Sum('sms_total'),
        wa_auth_total=Sum('whatsapp_auth_total'),
        wa_util_total=Sum('whatsapp_utility_total'),
    )
    usage_total = (totals['sms_total'] or zero) + (totals['wa_auth_total'] or zero) + (totals['wa_util_total'] or zero)

    return render(
        request,
        'dashboard/scheme_billing_hub.html',
        {
            'billing': cfg,
            'billing_month': billing_month,
            'month_param': month_param,
            'invoices': invoices,
            'summary': {
                'billed': totals['billed'] or zero,
                'paid': totals['paid'] or zero,
                'outstanding': totals['outstanding'] or zero,
                'usage_total': usage_total,
            },
        },
    )


@login_required
def download_scheme_invoice_pdf(request, invoice_id):
    """Download a branded PDF copy of a scheme's monthly system invoice."""
    invoice = get_object_or_404(
        SchemeBillingInvoice.objects.select_related('scheme', 'scheme__branch'),
        pk=invoice_id,
    )
    if not _is_billing_admin(request.user):
        if not get_user_schemes(request.user).filter(pk=invoice.scheme_id).exists():
            raise PermissionDenied('You do not have permission to download this invoice.')

    pdf_bytes = render_invoice_pdf_bytes(invoice)
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{invoice.invoice_number}.pdf"'
    return response
