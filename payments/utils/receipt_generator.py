import logging
from datetime import datetime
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


def generate_payment_receipt_pdf(payment, receipt_number=''):
    """
    Generate an A4 PDF receipt for a Payment instance using WeasyPrint.
    Returns a Django ContentFile containing the PDF bytes.
    """
    member = payment.member
    policy = payment.policy
    scheme = policy.scheme if policy and policy.scheme_id else None
    branch = scheme.branch if scheme and scheme.branch_id else None
    allocations = list(payment.allocations.all())

    if not receipt_number:
        receipt_number = f"RCP-{payment.id}-{datetime.now().strftime('%Y%m%d%H%M%S')}"

    context = {
        'payment': payment,
        'member': member,
        'policy': policy,
        'scheme': scheme,
        'branch': branch,
        'allocations': allocations,
        'receipt_number': receipt_number,
        'generated_at': timezone.now(),
        'company_name': getattr(settings, 'COMPANY_NAME', 'Legacy Guard'),
        'company_address': getattr(settings, 'COMPANY_ADDRESS', 'South Africa'),
        'company_phone': getattr(settings, 'COMPANY_PHONE', ''),
        'company_email': getattr(settings, 'COMPANY_EMAIL', 'info@legacyguard.co.za'),
        'company_website': getattr(settings, 'COMPANY_WEBSITE', 'www.legacyguard.co.za'),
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
            CSS(string='@page { size: A4; margin: 1.5cm }', font_config=font_config),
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


def get_or_create_payment_receipt(payment, user=None):
    """Return the latest receipt with a valid PDF, or generate a new one."""
    existing = payment.receipts.order_by('-created_at').first()
    if existing and existing.pdf_file:
        try:
            if existing.pdf_file.storage.exists(existing.pdf_file.name):
                return existing
        except Exception:
            pass
    return create_payment_receipt(payment, user=user)


def send_receipt_email(receipt, email_address, user=None):
    """
    Email a PaymentReceipt PDF to the recipient and record an EmailLog entry.
    """
    payment = receipt.payment
    member = payment.member
    policy = payment.policy
    policy_ref = (
        (policy.membership_number or policy.policy_number)
        if policy
        else f"Payment #{payment.id}"
    )

    subject = f"Payment Receipt {receipt.receipt_number} - Policy {policy_ref}"
    body = (
        f"Dear {member.first_name} {member.last_name},\n\n"
        f"Thank you for your payment of R{payment.amount:.2f} received on {payment.date}.\n"
        f"Policy Number: {policy_ref}\n"
        f"Payment Method: {payment.get_payment_method_display()}\n"
        f"Reference: {payment.reference_number or '—'}\n\n"
        f"Your official PDF receipt ({receipt.receipt_number}) is attached to this email.\n\n"
        f"Best regards,\n"
        f"{getattr(settings, 'COMPANY_NAME', 'Legacy Guard')} Administration"
    )
    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'receipts@legacyguard.co.za')

    status = 'SENT'
    error_detail = ''
    try:
        email = EmailMessage(subject=subject, body=body, from_email=from_email, to=[email_address])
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
