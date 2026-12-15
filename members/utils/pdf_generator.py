import logging
from io import BytesIO
from pathlib import Path

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.files.base import ContentFile
from django.template.loader import get_template
from django.utils import timezone

from members.services_policy_pricing import (
    recalculate_policy_pricing,
    sync_missing_included_dependent_covers,
)
from utils.easypay import ensure_valid_easypay_number, format_easypay_display, is_easypay_configured

logger = logging.getLogger(__name__)


def _get_weasyprint():
    try:
        from weasyprint import CSS, HTML
    except (ImportError, OSError) as exc:
        raise RuntimeError(
            'WeasyPrint is not installed or its system dependencies are unavailable.'
        ) from exc
    return HTML, CSS


def _resolve_file_uri(file_field):
    """Safely convert an existing Django FileField/ImageField to a file:// URI for WeasyPrint."""
    if not file_field:
        return None
    try:
        name = getattr(file_field, 'name', '')
        if not name:
            return None
        file_path = Path(file_field.path)
        if file_path.is_file() and file_path.stat().st_size > 0:
            return file_path.as_uri()
    except (ValueError, NotImplementedError, OSError):
        return None
    return None


def _compute_certificate_dates(policy):
    """Return consistent issue, 1st-of-following-month inception, and cover-effective dates."""
    plan = getattr(policy, 'plan', None)
    waiting_months = int(getattr(plan, 'waiting_period', 6) or 0) if plan else 6
    lapse_months = int(getattr(plan, 'lapse_period', 2) or 2) if plan else 2

    created_date = policy.created_at.date() if getattr(policy, 'created_at', None) else timezone.localdate()
    issue_date = policy.start_date or created_date
    expected_inception = issue_date.replace(day=1) + relativedelta(months=1)
    inception_date = policy.inception_date or expected_inception
    cover_date = policy.cover_date or (inception_date + relativedelta(months=waiting_months))

    return {
        'issue_date': issue_date,
        'inception_date': inception_date,
        'cover_date': cover_date,
        'waiting_months': waiting_months,
        'lapse_months': lapse_months,
    }


def _build_initials(name, default='LC'):
    words = [w for w in (name or '').strip().split() if w]
    if not words:
        return default
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def _fallback_pdf_bytes(policy, pricing):
    """Build a valid fallback PDF when WeasyPrint native libraries are unavailable."""
    dates = _compute_certificate_dates(policy)
    lines = [
        f'Policy Certificate: {policy.membership_number or policy.policy_number}',
        f'Main Member: {policy.member.full_name}',
        f'Scheme: {policy.scheme.name if policy.scheme else "N/A"}',
        f'Plan: {policy.plan.name if policy.plan else "N/A"}',
        f'Issue Date: {dates["issue_date"].strftime("%d %B %Y")}',
        f'Inception Date: {dates["inception_date"].strftime("%d %B %Y")}',
        f'Cover Effective Date: {dates["cover_date"].strftime("%d %B %Y")}',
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
    sync_missing_included_dependent_covers(policy)
    member = policy.member
    scheme = getattr(policy, 'scheme', None)
    plan = getattr(policy, 'plan', None)
    children = policy.dependents.filter(relationship='Child').order_by('first_name', 'last_name')
    extended_family = policy.dependents.filter(relationship='Extended Family').order_by('first_name', 'last_name')
    beneficiaries = policy.beneficiaries.all().order_by('id')
    spouse_present = bool((member.spouse_first_name or '').strip())
    pricing = recalculate_policy_pricing(policy, save=False)
    dates = _compute_certificate_dates(policy)
    easypay_configured = is_easypay_configured(scheme)
    easypay_number = ensure_valid_easypay_number(policy, save=True)
    easypay_display = format_easypay_display(easypay_number)

    scheme_logo_uri = None
    if scheme:
        scheme_logo_uri = _resolve_file_uri(getattr(scheme, 'logo', None))
        if not scheme_logo_uri and getattr(scheme, 'branch_id', None):
            scheme_logo_uri = _resolve_file_uri(getattr(scheme.branch, 'logo', None))

    underwriter_obj = None
    underwriter_logo_uri = None
    underwriter_fsp = ''
    uw_name = getattr(plan, 'underwriter', '') if plan else ''
    if uw_name:
        try:
            from settings_app.models import Underwriter
            underwriter_obj = Underwriter.objects.filter(name__iexact=uw_name.strip()).first()
            if underwriter_obj:
                underwriter_logo_uri = _resolve_file_uri(getattr(underwriter_obj, 'logo', None))
                underwriter_fsp = underwriter_obj.fsp_number or ''
        except Exception:
            pass

    member_addr_parts = [
        p for p in (
            getattr(member, 'physical_address_line_1', ''),
            getattr(member, 'physical_address_line_2', ''),
            getattr(member, 'physical_address_city', ''),
            getattr(member, 'physical_address_postal_code', ''),
            getattr(member, 'country_of_residence', ''),
        )
        if (p or '').strip()
    ]
    member_address = ', '.join(member_addr_parts) if member_addr_parts else '—'

    scheme_addr_parts = [
        p for p in (
            getattr(scheme, 'address', '') if scheme else '',
            getattr(scheme, 'city', '') if scheme else '',
            getattr(scheme, 'province', '') if scheme else '',
            getattr(scheme, 'postal_code', '') if scheme else '',
        )
        if (p or '').strip()
    ]
    scheme_address = ', '.join(scheme_addr_parts)

    scheme_bank_details = None
    if scheme and (getattr(scheme, 'account_no', '') or '').strip():
        scheme_bank_details = {
            'account_holder': scheme.name,
            'bank_name': scheme.bank.name if getattr(scheme, 'bank_id', None) else 'Nominated Scheme Account',
            'branch_code': (scheme.branch_code or (scheme.bank.branch_code if getattr(scheme, 'bank_id', None) else '') or '—'),
            'account_no': scheme.account_no.strip(),
            'account_type': scheme.account_type or 'Account',
        }
    elif scheme and getattr(scheme, 'branch_id', None) and (getattr(scheme.branch, 'account_no', '') or '').strip():
        branch = scheme.branch
        scheme_bank_details = {
            'account_holder': branch.name,
            'bank_name': branch.bank.name if getattr(branch, 'bank_id', None) else 'Nominated Branch Account',
            'branch_code': (branch.bank.branch_code if getattr(branch, 'bank_id', None) else '') or '—',
            'account_no': branch.account_no.strip(),
            'account_type': 'Account',
        }

    context = {
        'policy': policy,
        'member': member,
        'scheme': scheme,
        'plan': plan,
        'spouse_present': spouse_present,
        'children': children,
        'extended_family': extended_family,
        'beneficiaries': beneficiaries,
        'pricing': pricing,
        'total_cover': pricing['total_cover'],
        'total_premium': pricing['total_premium'],
        'issue_date': dates['issue_date'],
        'inception_date': dates['inception_date'],
        'cover_date': dates['cover_date'],
        'waiting_months': dates['waiting_months'],
        'lapse_months': dates['lapse_months'],
        'easypay_number': easypay_number,
        'easypay_display': easypay_display,
        'easypay_configured': easypay_configured,
        'scheme_logo_uri': scheme_logo_uri,
        'scheme_initials': _build_initials(scheme.name if scheme else getattr(settings, 'BRAND_NAME', 'Legacy Core')),
        'scheme_address': scheme_address,
        'scheme_bank_details': scheme_bank_details,
        'underwriter_obj': underwriter_obj,
        'underwriter_logo_uri': underwriter_logo_uri,
        'underwriter_fsp': underwriter_fsp,
        'member_address': member_address,
        'barcode_uri': _resolve_file_uri(getattr(policy, 'barcode', None)),
        'qr_code_uri': _resolve_file_uri(getattr(policy, 'qr_code', None)),
        'company_name': getattr(settings, 'COMPANY_NAME', 'Legacy Guard'),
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
            CSS(string='@page { size: A4; margin: 1.4cm 1.5cm 1.6cm 1.5cm; }', font_config=font_config),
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
