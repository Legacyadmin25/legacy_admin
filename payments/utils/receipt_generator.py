import base64
import logging
import mimetypes
from datetime import datetime
from decimal import Decimal
from io import BytesIO

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.mail import EmailMessage
from django.template.loader import get_template
from django.utils import timezone

from payments.models import PaymentReceipt

logger = logging.getLogger(__name__)


def _get_weasyprint():
    try:
        from weasyprint import CSS, HTML
    except ImportError as exc:
        raise RuntimeError(
            'WeasyPrint is not installed or its system dependencies are unavailable.'
        ) from exc
    return HTML, CSS


def _load_scheme_logo_data_uri(scheme) -> str:
    """Read scheme.logo safely and return a base64 data URI for WeasyPrint."""
    if not scheme or not getattr(scheme, 'logo', None):
        return ''
    try:
        if not scheme.logo.name:
            return ''
        with scheme.logo.open('rb') as fh:
            raw = fh.read()
        if not raw:
            return ''
        mime, _ = mimetypes.guess_type(scheme.logo.name)
        mime = mime or 'image/png'
        b64 = base64.b64encode(raw).decode('ascii')
        return f'data:{mime};base64,{b64}'
    except Exception:
        return ''


def _build_initials(name: str) -> str:
    words = [w for w in (name or '').replace('&', ' ').replace('-', ' ').split() if w]
    if not words:
        return 'LC'
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def _resolve_receipt_branding(scheme) -> dict:
    """
    Resolve receipt issuer branding strictly from the policyholder's Scheme.
    Never falls back to legacy info@legacyguard.co.za or internal branch codes.
    """
    if scheme:
        issuer_name = (scheme.name or '').strip() or getattr(settings, 'COMPANY_NAME', 'Legacy Core')
        issuer_email = (scheme.email or '').strip()
        issuer_phone = (scheme.phone or '').strip()
        province_label = ''
        if getattr(scheme, 'province', None):
            try:
                province_label = scheme.get_province_display() or ''
            except Exception:
                province_label = scheme.province or ''
        addr_parts = [
            (getattr(scheme, 'address', '') or '').strip(),
            (getattr(scheme, 'village', '') or '').strip(),
            (getattr(scheme, 'city', '') or '').strip(),
            province_label.strip(),
            (getattr(scheme, 'postal_code', '') or '').strip(),
        ]
        issuer_address = ', '.join(p for p in addr_parts if p)
        issuer_reg_no = (getattr(scheme, 'registration_no', '') or '').strip()
        issuer_fsp_no = (getattr(scheme, 'fsp_number', '') or '').strip()
        issuer_logo_data_uri = _load_scheme_logo_data_uri(scheme)
    else:
        issuer_name = getattr(settings, 'COMPANY_NAME', 'Legacy Core')
        issuer_email = (getattr(settings, 'COMPANY_EMAIL', '') or '').strip()
        issuer_phone = (getattr(settings, 'COMPANY_PHONE', '') or '').strip()
        issuer_address = (getattr(settings, 'COMPANY_ADDRESS', '') or '').strip()
        issuer_reg_no = ''
        issuer_fsp_no = ''
        issuer_logo_data_uri = ''

    return {
        'issuer_name': issuer_name,
        'issuer_initials': _build_initials(issuer_name),
        'issuer_logo_data_uri': issuer_logo_data_uri,
        'issuer_email': issuer_email,
        'issuer_phone': issuer_phone,
        'issuer_address': issuer_address,
        'issuer_reg_no': issuer_reg_no,
        'issuer_fsp_no': issuer_fsp_no,
    }


def _resolve_captured_by(payment) -> str:
    user = getattr(payment, 'created_by', None)
    if not user:
        return ''
    full = ''
    try:
        full = (user.get_full_name() or '').strip()
    except Exception:
        full = ''
    return full or getattr(user, 'username', '') or ''


def generate_payment_receipt_pdf(payment, receipt_number=''):
    """
    Generate a scheme-branded A4 PDF receipt for a Payment instance using WeasyPrint.
    Returns a Django ContentFile containing the PDF bytes.
    """
    member = payment.member
    policy = payment.policy
    scheme = policy.scheme if policy and policy.scheme_id else None
    allocations = list(payment.allocations.order_by('coverage_month', 'id'))
    branding = _resolve_receipt_branding(scheme)

    if not receipt_number:
        receipt_number = f"RCP-{payment.id}-{datetime.now().strftime('%Y%m%d%H%M%S')}"

    policy_ref = (
        (policy.membership_number or policy.policy_number or policy.unique_policy_number)
        if policy
        else f"PAY-{payment.id}"
    )

    cover_amount = Decimal('0.00')
    if policy:
        if policy.cover_amount and policy.cover_amount > 0:
            cover_amount = Decimal(policy.cover_amount)
        elif policy.plan_id and policy.plan and policy.plan.main_cover:
            cover_amount = Decimal(policy.plan.main_cover)

    context = {
        'payment': payment,
        'member': member,
        'policy': policy,
        'policy_ref': policy_ref,
        'cover_amount': cover_amount,
        'scheme': scheme,
        'allocations': allocations,
        'receipt_number': receipt_number,
        'generated_at': timezone.now(),
        'captured_by': _resolve_captured_by(payment),
        **branding,
    }

    template = get_template('payments/pdf/payment_receipt.html')
    html_string = template.render(context)
    HTML, CSS = _get_weasyprint()
    from utils.pdf_fonts import get_weasyprint_font_config_and_css
    font_config, font_css = get_weasyprint_font_config_and_css()

    pdf_buffer = BytesIO()
    HTML(string=html_string, base_url=str(settings.BASE_DIR)).write_pdf(
        pdf_buffer,
        stylesheets=[
            CSS(string='@page { size: A4; margin: 1.3cm 1.4cm; }', font_config=font_config),
            CSS(string=font_css, font_config=font_config),
        ],
        font_config=font_config,
        full_fonts=True,
    )
    pdf_buffer.seek(0)

    filename = f"receipt_{payment.id}_{datetime.now().strftime('%Y%m%d%H%M%S')}.pdf"
    return ContentFile(pdf_buffer.read(), name=filename)


def create_payment_receipt(payment, user=None):
    """
    Create a PaymentReceipt record and persist its generated PDF file.
    """
    try:
        receipt_number = f"RCP-{payment.id}-{datetime.now().strftime('%Y%m%d%H%M%S')}"
        pdf_content = generate_payment_receipt_pdf(payment, receipt_number=receipt_number)

        receipt = PaymentReceipt.objects.create(
            payment=payment,
            receipt_number=receipt_number,
            status='GENERATED',
            sent_by=user,
        )
        receipt.pdf_file.save(pdf_content.name, pdf_content, save=True)
        return receipt
    except Exception as exc:
        logger.error("Error creating payment receipt for payment #%s: %s", payment.id, exc)
        return None


def get_or_create_payment_receipt(payment, user=None, refresh_pdf=False):
    """
    Return the latest receipt with a valid PDF, or generate a new one.
    When `refresh_pdf=True`, re-render the PDF using the latest scheme branding and
    payment status while preserving the existing receipt number.
    """
    existing = payment.receipts.order_by('-created_at').first()
    if existing:
        if refresh_pdf:
            try:
                pdf_content = generate_payment_receipt_pdf(payment, receipt_number=existing.receipt_number)
                existing.pdf_file.save(pdf_content.name, pdf_content, save=True)
            except Exception as exc:
                logger.error("Error refreshing receipt PDF #%s: %s", existing.receipt_number, exc)
        if existing.pdf_file:
            try:
                if existing.pdf_file.storage.exists(existing.pdf_file.name):
                    return existing
            except Exception:
                pass
    return create_payment_receipt(payment, user=user)


def send_receipt_email(receipt, email_address, user=None):
    """
    Email a scheme-branded PaymentReceipt PDF to the recipient and record an EmailLog entry.
    """
    payment = receipt.payment
    member = payment.member
    policy = payment.policy
    scheme = policy.scheme if policy and policy.scheme_id else None
    branding = _resolve_receipt_branding(scheme)
    issuer_name = branding['issuer_name']
    issuer_email = branding['issuer_email']
    issuer_phone = branding['issuer_phone']
    issuer_fsp_no = branding['issuer_fsp_no']

    policy_ref = (
        (policy.membership_number or policy.policy_number)
        if policy
        else f"Payment #{payment.id}"
    )

    subject = f"Payment Receipt {receipt.receipt_number} - {issuer_name} (Policy {policy_ref})"
    contact_lines = []
    if issuer_phone:
        contact_lines.append(f"Tel: {issuer_phone}")
    if issuer_email:
        contact_lines.append(f"Email: {issuer_email}")
    if issuer_fsp_no:
        contact_lines.append(f"FSP No.: {issuer_fsp_no}")
    contact_footer = "\n".join(contact_lines)

    body = (
        f"Dear {member.first_name} {member.last_name},\n\n"
        f"Thank you for your payment of R{payment.amount:.2f} received on {payment.date}.\n"
        f"Policy Number: {policy_ref}\n"
        f"Payment Method: {payment.get_payment_method_display()}\n"
        f"Reference: {payment.reference_number or '—'}\n\n"
        f"Your official PDF receipt ({receipt.receipt_number}) is attached to this email.\n\n"
        f"Kind regards,\n"
        f"{issuer_name}"
        + (f"\n{contact_footer}" if contact_footer else "")
    )
    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@legacyadmin.co.za')
    reply_to = [issuer_email] if issuer_email else None

    status = 'SENT'
    error_detail = ''
    try:
        email = EmailMessage(
            subject=subject,
            body=body,
            from_email=from_email,
            to=[email_address],
            reply_to=reply_to,
        )
        if receipt.pdf_file:
            receipt.pdf_file.open('rb')
            pdf_bytes = receipt.pdf_file.read()
            receipt.pdf_file.close()
        else:
            pdf_bytes = generate_payment_receipt_pdf(payment, receipt_number=receipt.receipt_number).read()
        email.attach(f"Receipt_{receipt.receipt_number}.pdf", pdf_bytes, 'application/pdf')
        email.send(fail_silently=False)

        receipt.status = 'EMAILED'
        receipt.sent_to = email_address
        receipt.sent_at = timezone.now()
        if user:
            receipt.sent_by = user
        receipt.save()
        ok = True
    except Exception as exc:
        logger.error("Error sending receipt email #%s: %s", receipt.receipt_number, exc)
        status = 'FAILED'
        error_detail = str(exc)
        ok = False

    try:
        from members.communications.models import EmailLog
        EmailLog.objects.create(
            policy=policy,
            sent_by=user,
            to=email_address,
            subject=subject,
            body=body,
            status=status,
            error=error_detail,
        )
    except Exception:
        pass

    return ok


def get_whatsapp_link(phone_number, receipt_number):
    if not phone_number:
        return ''
    if phone_number.startswith('0'):
        phone_number = '+27' + phone_number[1:]
    phone_number = ''.join(c for c in phone_number if c.isdigit() or c == '+')
    clean = phone_number.lstrip('+')
    return f"https://wa.me/{clean}?text=Your%20payment%20receipt%20{receipt_number}%20is%20ready."
