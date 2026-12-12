import logging
from io import BytesIO

from django.conf import settings
from django.core.files.base import ContentFile
from django.template.loader import get_template

from members.services_policy_pricing import recalculate_policy_pricing

logger = logging.getLogger(__name__)


def _get_weasyprint():
    try:
        from weasyprint import CSS, HTML
    except (ImportError, OSError) as exc:
        raise RuntimeError(
            'WeasyPrint is not installed or its system dependencies are unavailable.'
        ) from exc
    return HTML, CSS


def _fallback_pdf_bytes(policy, pricing):
    """Build a valid fallback PDF when WeasyPrint native libraries are unavailable."""
    lines = [
        f'Policy Certificate: {policy.policy_number}',
        f'Policyholder: {policy.member.full_name}',
        f'Plan: {policy.plan.name if policy.plan else "N/A"}',
        f'Base Retail Premium: R {pricing["base_premium"]:.2f}',
        f'Extended / Additional Premium: R {pricing["dependents_extra_premium"]:.2f}',
        f'Total Monthly Premium: R {pricing["total_premium"]:.2f}',
        f'Total Family Cover: R {pricing["total_cover"]:.2f}',
    ]
    safe = lambda s: s.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    text_ops = ['BT', '/F1 12 Tf', '50 760 Td', '16 TL']
    for idx, line in enumerate(lines):
        if idx == 0:
            text_ops.append(f'({safe(line)}) Tj')
        else:
            text_ops.append(f'T* ({safe(line)}) Tj')
    text_ops.append('ET')
    stream = '\n'.join(text_ops).encode('latin-1', errors='replace')

    objs = [
        b'1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n',
        b'2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n',
        b'3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n',
        f'4 0 obj << /Length {len(stream)} >>\nstream\n'.encode('ascii') + stream + b'\nendstream endobj\n',
        b'5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n',
    ]

    pdf = BytesIO()
    pdf.write(b'%PDF-1.4\n')
    offsets = []
    for obj in objs:
        offsets.append(pdf.tell())
        pdf.write(obj)
    xref_pos = pdf.tell()
    pdf.write(f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode('ascii'))
    for off in offsets:
        pdf.write(f'{off:010d} 00000 n \n'.encode('ascii'))
    pdf.write(f'trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF'.encode('ascii'))
    return pdf.getvalue()


def generate_policy_document(policy):
    """Generate a PDF policy document for a Policy instance and return ContentFile."""
    member = policy.member
    children = policy.dependents.filter(relationship='Child').order_by('first_name', 'last_name')
    extended_family = policy.dependents.filter(relationship='Extended Family').order_by('first_name', 'last_name')
    beneficiaries = policy.beneficiaries.all().order_by('id')
    spouse_present = bool((member.spouse_first_name or '').strip())
    pricing = recalculate_policy_pricing(policy, save=False)

    context = {
        'policy': policy,
        'member': member,
        'spouse_present': spouse_present,
        'children': children,
        'extended_family': extended_family,
        'beneficiaries': beneficiaries,
        'pricing': pricing,
        'total_cover': pricing['total_cover'],
        'total_premium': pricing['total_premium'],
        'MEDIA_URL': settings.MEDIA_URL,
    }

    template = get_template('members/pdf/policy_document.html')
    html_string = template.render(context)
    filename = f'LegacyPolicy_{policy.policy_number}.pdf'

    try:
        HTML, CSS = _get_weasyprint()
        from utils.pdf_fonts import get_weasyprint_font_config_and_css, pdf_has_embedded_fonts
        font_config, font_css = get_weasyprint_font_config_and_css()

        stylesheets = [
            CSS(string='@page { size: A4; margin: 2cm; }', font_config=font_config),
            CSS(string=font_css, font_config=font_config),
        ]
        pdf_file = BytesIO()
        HTML(string=html_string, base_url=str(settings.BASE_DIR)).write_pdf(
            pdf_file,
            stylesheets=stylesheets,
            font_config=font_config,
            full_fonts=True,
        )
        pdf_bytes = pdf_file.getvalue()
        if not pdf_has_embedded_fonts(pdf_bytes):
            logger.warning('Generated WeasyPrint PDF for %s appears to contain no embedded font objects.', policy.policy_number)
        return ContentFile(pdf_bytes, name=filename)
    except (RuntimeError, OSError, ImportError) as exc:
        logger.warning('WeasyPrint unavailable (%s); trying xhtml2pdf/minimal fallback.', exc)
        try:
            from xhtml2pdf import pisa
            pdf_file = BytesIO()
            result = pisa.CreatePDF(html_string, dest=pdf_file, encoding='UTF-8')
            if not result.err:
                return ContentFile(pdf_file.getvalue(), name=filename)
        except Exception:
            pass
        return ContentFile(_fallback_pdf_bytes(policy, pricing), name=filename)


def generate_and_save_policy_document(policy):
    """Generate and persist the PDF document on Policy.document, replacing any stale file."""
    try:
        pdf_content = generate_policy_document(policy)
        old_name = policy.document.name if policy.document else ''
        storage = policy.document.storage if policy.document else None
        if old_name and storage:
            try:
                storage.delete(old_name)
            except Exception:
                pass
        policy.document = pdf_content
        policy.save(update_fields=['document'])
        return True
    except Exception as exc:
        logger.error('Error generating policy document for %s: %s', getattr(policy, 'pk', '?'), exc)
        return False
