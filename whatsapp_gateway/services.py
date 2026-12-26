"""
Meta WhatsApp Cloud API (v21.0+) service layer for LegacyCore.

Strictly transactional messaging:
- Authentication: OTP verification (`otp_verify`)
- Utility: Policy PDF delivery (`policy_issued_pdf`), payment receipts
  (`payment_received`), arrear reminders (`arrear_reminder`), and
  lapse warnings (`lapse_warning`).
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, BinaryIO, Optional, Union

import requests
from django.conf import settings
from django.utils import timezone

from .models import WhatsAppMessageLog, WhatsAppOptInLog

logger = logging.getLogger(__name__)

GRAPH_BASE_URL = 'https://graph.facebook.com'

TEMPLATE_OTP_VERIFY = 'otp_verify'
TEMPLATE_POLICY_ISSUED_PDF = 'policy_issued_pdf'
TEMPLATE_PAYMENT_RECEIVED = 'payment_received'
TEMPLATE_ARREAR_REMINDER = 'arrear_reminder'
TEMPLATE_LAPSE_WARNING = 'lapse_warning'


class WhatsAppConfigError(RuntimeError):
    """Raised when required Meta WhatsApp Cloud API credentials are missing."""


class WhatsAppAPIError(RuntimeError):
    """Raised when Meta Graph API returns an error response."""

    def __init__(self, message: str, error_code: str = '', status_code: Optional[int] = None):
        super().__init__(message)
        self.error_code = str(error_code or '')
        self.status_code = status_code


def _get_setting(name: str, default: Any = '') -> Any:
    return getattr(settings, name, default)


def is_whatsapp_configured() -> bool:
    """Return True when Meta WhatsApp Cloud API is enabled and has credentials."""
    enabled = bool(_get_setting('META_WA_ENABLED', False))
    phone_id = str(_get_setting('META_WA_PHONE_NUMBER_ID', '') or '').strip()
    token = str(_get_setting('META_WA_ACCESS_TOKEN', '') or '').strip()
    return enabled and bool(phone_id and token)


def normalize_sa_phone(phone: Optional[str], default_country_code: Optional[str] = None) -> str:
    """
    Convert South African phone numbers (`082...`, `+27 82...`, `2782...`, `0027...`)
    into strict digits-only E.164 format (`27821234567`).
    """
    if not phone:
        raise ValueError('Phone number is required.')

    raw = str(phone).strip()
    digits = re.sub(r'\D+', '', raw)
    if not digits:
        raise ValueError(f'Invalid phone number: {phone!r}')

    if digits.startswith('00'):
        digits = digits[2:]

    cc = re.sub(r'\D+', '', str(default_country_code or _get_setting('META_WA_DEFAULT_COUNTRY_CODE', '27') or '27'))

    if digits.startswith('0') and len(digits) == 10:
        digits = f'{cc}{digits[1:]}'
    elif len(digits) == 9 and not digits.startswith('0'):
        digits = f'{cc}{digits}'
    elif digits.startswith(f'{cc}0') and len(digits) == len(cc) + 10:
        # Handle accidental "+27 082..." input
        digits = f'{cc}{digits[len(cc) + 1:]}'

    if len(digits) < 10 or len(digits) > 15:
        raise ValueError(f'Phone number out of E.164 range after normalization: {phone!r} -> {digits!r}')

    return digits


def _resolve_policy_phone(policy) -> str:
    """Prefer explicit member whatsapp_number, falling back to phone_number."""
    member = getattr(policy, 'member', None)
    if not member:
        raise ValueError('Policy has no linked member.')
    raw = (getattr(member, 'whatsapp_number', '') or getattr(member, 'phone_number', '') or '').strip()
    return normalize_sa_phone(raw)


def _resolve_client_name(policy) -> str:
    member = getattr(policy, 'member', None)
    if not member:
        return 'Valued Client'
    full = f'{getattr(member, "first_name", "")} {getattr(member, "last_name", "")}'.strip()
    return full or 'Valued Client'


def _resolve_scheme_name(policy, scheme_name: str = '') -> str:
    if scheme_name and scheme_name.strip():
        return scheme_name.strip()
    scheme = getattr(policy, 'scheme', None) if policy is not None else None
    if scheme and getattr(scheme, 'name', ''):
        return scheme.name.strip()
    return str(_get_setting('BRAND_NAME', 'LegacyCore'))


def _format_currency(amount: Union[Decimal, float, int, str]) -> str:
    try:
        val = Decimal(str(amount))
        return f'R{val:,.2f}'
    except Exception:
        return str(amount)


def _format_date(value: Union[date, datetime, str]) -> str:
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d')
    if isinstance(value, date):
        return value.strftime('%Y-%m-%d')
    return str(value)


def is_phone_opted_out(phone_e164: str) -> bool:
    """Return True if this phone number has an active opt-out record."""
    return WhatsAppOptInLog.objects.filter(phone_e164=phone_e164, opted_out=True).exists()


def record_whatsapp_opt_in(
    *,
    phone: str,
    member=None,
    scheme=None,
    scheme_name: str = '',
    source: str = 'otp_application',
    otp_verified: bool = False,
) -> WhatsAppOptInLog:
    """Record or refresh explicit WhatsApp transactional opt-in consent."""
    phone_e164 = normalize_sa_phone(phone)
    resolved_scheme_name = (
        scheme_name.strip()
        if scheme_name
        else (scheme.name if scheme and getattr(scheme, 'name', '') else '')
    )

    existing = WhatsAppOptInLog.objects.filter(phone_e164=phone_e164, member=member).first()
    now = timezone.now()
    if existing:
        existing.source = source
        existing.otp_verified = existing.otp_verified or otp_verified
        existing.opted_out = False
        existing.opted_out_at = None
        existing.opted_in_at = now
        if scheme is not None:
            existing.scheme = scheme
        if resolved_scheme_name:
            existing.scheme_name = resolved_scheme_name
        existing.save(
            update_fields=[
                'source',
                'otp_verified',
                'opted_out',
                'opted_out_at',
                'opted_in_at',
                'scheme',
                'scheme_name',
                'updated_at',
            ]
        )
        return existing

    return WhatsAppOptInLog.objects.create(
        member=member,
        scheme=scheme,
        scheme_name=resolved_scheme_name,
        phone_e164=phone_e164,
        opted_in_at=now,
        source=source,
        otp_verified=otp_verified,
        opted_out=False,
    )


def mark_phone_opted_out(phone: str) -> int:
    """Mark a recipient opted out across all consent rows (creating one if absent)."""
    phone_e164 = normalize_sa_phone(phone)
    now = timezone.now()
    qs = WhatsAppOptInLog.objects.filter(phone_e164=phone_e164)
    if qs.exists():
        return qs.update(opted_out=True, opted_out_at=now, updated_at=now)

    WhatsAppOptInLog.objects.create(
        phone_e164=phone_e164,
        source='webhook_opt_out',
        otp_verified=False,
        opted_out=True,
        opted_out_at=now,
    )
    return 1


def _auth_headers() -> dict:
    token = str(_get_setting('META_WA_ACCESS_TOKEN', '') or '').strip()
    if not token:
        raise WhatsAppConfigError('META_WA_ACCESS_TOKEN is not configured.')
    return {'Authorization': f'Bearer {token}'}


def _endpoint_url(suffix: str) -> str:
    phone_id = str(_get_setting('META_WA_PHONE_NUMBER_ID', '') or '').strip()
    if not phone_id:
        raise WhatsAppConfigError('META_WA_PHONE_NUMBER_ID is not configured.')
    api_version = str(_get_setting('META_WA_API_VERSION', 'v21.0') or 'v21.0').strip()
    return f'{GRAPH_BASE_URL}/{api_version}/{phone_id}/{suffix.lstrip("/")}'


def _extract_meta_error(response: requests.Response) -> tuple[str, str]:
    try:
        data = response.json()
        err = data.get('error') or {}
        code = str(err.get('code') or response.status_code)
        subcode = err.get('error_subcode')
        parts = []
        base_msg = err.get('message') or ''
        if base_msg:
            parts.append(str(base_msg))
        if subcode is not None:
            parts.append(f'subcode={subcode}')
        user_title = err.get('error_user_title')
        user_msg = err.get('error_user_msg')
        if user_title:
            parts.append(str(user_title))
        if user_msg and str(user_msg) != str(base_msg):
            parts.append(str(user_msg))
        details = (err.get('error_data') or {}).get('details')
        if details:
            parts.append(f'details={details}')
        msg = ' | '.join(parts) if parts else response.text[:500]
        return code, str(msg)[:1000]
    except Exception:
        return str(response.status_code), (response.text or 'Unknown Meta API error')[:500]


def upload_media(
    file_path_or_bytes: Union[str, Path, bytes, BinaryIO],
    mime_type: str = 'application/pdf',
    filename: str = 'policy.pdf',
) -> str:
    """
    Upload a PDF policy schedule (or other supported media) to Meta's `/media` endpoint
    and return the resulting `media_id`.
    """
    if isinstance(file_path_or_bytes, (str, Path)):
        path = Path(file_path_or_bytes)
        file_bytes = path.read_bytes()
        if filename == 'policy.pdf' and path.name:
            filename = path.name
    elif isinstance(file_path_or_bytes, bytes):
        file_bytes = file_path_or_bytes
    elif hasattr(file_path_or_bytes, 'read'):
        file_bytes = file_path_or_bytes.read()
    else:
        raise TypeError('file_path_or_bytes must be a file path, bytes, or binary stream.')

    url = _endpoint_url('media')
    timeout = int(_get_setting('META_WA_TIMEOUT_SECONDS', 15))
    response = requests.post(
        url,
        headers=_auth_headers(),
        data={'messaging_product': 'whatsapp', 'type': mime_type},
        files={'file': (filename, file_bytes, mime_type)},
        timeout=timeout,
    )
    if not response.ok:
        code, msg = _extract_meta_error(response)
        logger.error('Meta WhatsApp media upload failed (%s): %s', code, msg)
        raise WhatsAppAPIError(msg, error_code=code, status_code=response.status_code)

    data = response.json()
    media_id = str(data.get('id') or '').strip()
    if not media_id:
        raise WhatsAppAPIError('Meta /media response did not contain a media id.')
    return media_id


def send_template_message(
    phone: str,
    template_name: str,
    language_code: str = 'en',
    components: Optional[list] = None,
    policy=None,
    scheme_name: str = '',
    *,
    category: str = 'utility',
    billing_cycle: str = '',
    bypass_opt_out: bool = False,
) -> WhatsAppMessageLog:
    """
    Send a Meta WhatsApp Cloud API template message, persisting a `WhatsAppMessageLog`
    row immediately and recording the Meta `wamid` (or error details).
    """
    phone_e164 = normalize_sa_phone(phone)
    resolved_scheme = _resolve_scheme_name(policy, scheme_name)

    payload: dict[str, Any] = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': phone_e164,
        'type': 'template',
        'template': {
            'name': template_name,
            'language': {'code': language_code},
        },
    }
    if components:
        payload['template']['components'] = components

    log = WhatsAppMessageLog.objects.create(
        policy=policy,
        client_phone=phone_e164,
        scheme_name=resolved_scheme,
        template_name=template_name,
        category=category,
        billing_cycle=billing_cycle or '',
        status='queued',
        payload_json=payload,
    )

    # Respect STOP / opt-out strictly for all non-OTP utility notifications.
    allow_even_if_opted_out = bypass_opt_out or category == 'authentication'
    if not allow_even_if_opted_out and is_phone_opted_out(phone_e164):
        log.status = 'skipped_opt_out'
        log.error_message = 'Recipient opted out of WhatsApp utility notifications.'
        log.save(update_fields=['status', 'error_message', 'updated_at'])
        logger.info('Skipped WhatsApp template %s to %s (opted out).', template_name, phone_e164)
        return log

    try:
        url = _endpoint_url('messages')
        headers = {**_auth_headers(), 'Content-Type': 'application/json'}
        timeout = int(_get_setting('META_WA_TIMEOUT_SECONDS', 15))
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
    except (WhatsAppConfigError, requests.RequestException) as exc:
        log.status = 'failed'
        log.error_code = 'CLIENT_ERROR'
        log.error_message = str(exc)[:1000]
        log.save(update_fields=['status', 'error_code', 'error_message', 'updated_at'])
        logger.warning('WhatsApp send failed for %s (%s): %s', phone_e164, template_name, exc)
        return log

    if response.ok:
        data = response.json()
        messages_list = data.get('messages') or []
        wamid = str(messages_list[0].get('id', '')) if messages_list else ''
        log.wamid = wamid
        log.status = 'sent'
        log.save(update_fields=['wamid', 'status', 'updated_at'])
        return log

    err_code, err_msg = _extract_meta_error(response)
    log.status = 'failed'
    log.error_code = err_code[:64]
    log.error_message = err_msg[:1000]
    log.save(update_fields=['status', 'error_code', 'error_message', 'updated_at'])
    logger.error('Meta WhatsApp API error (%s) for %s: %s', err_code, phone_e164, err_msg)
    return log


def send_text_message(
    phone: str,
    body_text: str,
    *,
    policy=None,
    scheme_name: str = '',
    template_label: str = 'inbound_auto_reply',
) -> WhatsAppMessageLog:
    """
    Send a free-form text reply inside an active 24-hour customer service window
    (used exclusively by the webhook handler for STOP confirmation / desk redirect).
    """
    phone_e164 = normalize_sa_phone(phone)
    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': phone_e164,
        'type': 'text',
        'text': {'preview_url': False, 'body': body_text},
    }
    log = WhatsAppMessageLog.objects.create(
        policy=policy,
        client_phone=phone_e164,
        scheme_name=_resolve_scheme_name(policy, scheme_name),
        template_name=template_label,
        category='utility',
        status='queued',
        payload_json=payload,
    )
    try:
        url = _endpoint_url('messages')
        headers = {**_auth_headers(), 'Content-Type': 'application/json'}
        timeout = int(_get_setting('META_WA_TIMEOUT_SECONDS', 15))
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
    except (WhatsAppConfigError, requests.RequestException) as exc:
        log.status = 'failed'
        log.error_code = 'CLIENT_ERROR'
        log.error_message = str(exc)[:1000]
        log.save(update_fields=['status', 'error_code', 'error_message', 'updated_at'])
        return log

    if response.ok:
        data = response.json()
        messages_list = data.get('messages') or []
        log.wamid = str(messages_list[0].get('id', '')) if messages_list else ''
        log.status = 'sent'
        log.save(update_fields=['wamid', 'status', 'updated_at'])
        return log

    err_code, err_msg = _extract_meta_error(response)
    log.status = 'failed'
    log.error_code = err_code[:64]
    log.error_message = err_msg[:1000]
    log.save(update_fields=['status', 'error_code', 'error_message', 'updated_at'])
    return log


# ─── High-Level Transactional Helpers ────────────────────────────────────────

def send_otp(
    phone: str,
    otp_code: str,
    *,
    policy=None,
    scheme_name: str = '',
    language_code: str = 'en',
) -> WhatsAppMessageLog:
    """
    Send a one-time verification code via Meta Authentication template `otp_verify`.
    Body {{1}} = otp_code; Copy-code URL button {{1}} = otp_code.
    """
    code_str = str(otp_code).strip()
    components = [
        {
            'type': 'body',
            'parameters': [{'type': 'text', 'text': code_str}],
        },
        {
            'type': 'button',
            'sub_type': 'url',
            'index': '0',
            'parameters': [{'type': 'text', 'text': code_str}],
        },
    ]
    return send_template_message(
        phone=phone,
        template_name=TEMPLATE_OTP_VERIFY,
        language_code=language_code,
        components=components,
        policy=policy,
        scheme_name=scheme_name,
        category='authentication',
        bypass_opt_out=True,
    )


def send_policy_document(
    policy,
    pdf_bytes_or_path: Union[str, Path, bytes, BinaryIO],
    scheme_name: str = '',
    *,
    language_code: str = 'en',
) -> WhatsAppMessageLog:
    """
    Upload the policy PDF to Meta `/media` and send Utility template `policy_issued_pdf`.
    Header: PDF document.
    Body: {{1}} client name, {{2}} scheme name, {{3}} policy number, {{4}} plan name.
    """
    phone_e164 = _resolve_policy_phone(policy)
    resolved_scheme = _resolve_scheme_name(policy, scheme_name)
    policy_number = getattr(policy, 'effective_policy_number', None) or getattr(policy, 'policy_number', '') or f'POL-{policy.pk}'
    plan_name = policy.plan.name if getattr(policy, 'plan_id', None) and policy.plan else 'Funeral Plan'
    filename = f'Policy_{re.sub(r"[^A-Za-z0-9_-]+", "_", str(policy_number))}.pdf'

    # Short-circuit before uploading media if recipient has already opted out
    if is_phone_opted_out(phone_e164):
        return send_template_message(
            phone=phone_e164,
            template_name=TEMPLATE_POLICY_ISSUED_PDF,
            language_code=language_code,
            components=[],
            policy=policy,
            scheme_name=resolved_scheme,
            category='utility',
        )

    try:
        from members.utils.pdf_security import protect_policy_pdf_bytes, read_pdf_source_bytes

        raw_pdf_bytes, detected_name = read_pdf_source_bytes(pdf_bytes_or_path)
        upload_name = detected_name if (filename == 'policy.pdf' and detected_name) else filename
        protected_bytes, _ = protect_policy_pdf_bytes(raw_pdf_bytes, policy=policy)
        media_id = upload_media(protected_bytes, mime_type='application/pdf', filename=upload_name)
    except (WhatsAppConfigError, WhatsAppAPIError, OSError, requests.RequestException) as exc:
        return WhatsAppMessageLog.objects.create(
            policy=policy,
            client_phone=phone_e164,
            scheme_name=resolved_scheme,
            template_name=TEMPLATE_POLICY_ISSUED_PDF,
            category='utility',
            status='failed',
            error_code=getattr(exc, 'error_code', 'MEDIA_UPLOAD_ERROR')[:64],
            error_message=str(exc)[:1000],
            payload_json={'filename': filename},
        )

    components = [
        {
            'type': 'header',
            'parameters': [
                {
                    'type': 'document',
                    'document': {'id': media_id, 'filename': filename},
                }
            ],
        },
        {
            'type': 'body',
            'parameters': [
                {'type': 'text', 'text': _resolve_client_name(policy)},
                {'type': 'text', 'text': resolved_scheme},
                {'type': 'text', 'text': str(policy_number)},
                {'type': 'text', 'text': str(plan_name)},
            ],
        },
    ]
    return send_template_message(
        phone=phone_e164,
        template_name=TEMPLATE_POLICY_ISSUED_PDF,
        language_code=language_code,
        components=components,
        policy=policy,
        scheme_name=resolved_scheme,
        category='utility',
    )


def send_payment_received(
    policy,
    amount: Union[Decimal, float, int, str],
    reference: str,
    scheme_name: str = '',
    *,
    language_code: str = 'en',
    billing_cycle: str = '',
) -> WhatsAppMessageLog:
    """
    Send Utility template `payment_received`.
    Body: {{1}} client name, {{2}} scheme name, {{3}} policy number,
          {{4}} formatted amount, {{5}} payment reference.
    """
    phone_e164 = _resolve_policy_phone(policy)
    resolved_scheme = _resolve_scheme_name(policy, scheme_name)
    policy_number = getattr(policy, 'effective_policy_number', None) or getattr(policy, 'policy_number', '') or f'POL-{policy.pk}'
    components = [
        {
            'type': 'body',
            'parameters': [
                {'type': 'text', 'text': _resolve_client_name(policy)},
                {'type': 'text', 'text': resolved_scheme},
                {'type': 'text', 'text': str(policy_number)},
                {'type': 'text', 'text': _format_currency(amount)},
                {'type': 'text', 'text': str(reference or 'N/A')},
            ],
        }
    ]
    return send_template_message(
        phone=phone_e164,
        template_name=TEMPLATE_PAYMENT_RECEIVED,
        language_code=language_code,
        components=components,
        policy=policy,
        scheme_name=resolved_scheme,
        category='utility',
        billing_cycle=billing_cycle,
    )


def send_arrear_reminder(
    policy,
    amount_due: Union[Decimal, float, int, str],
    due_date: Union[date, datetime, str],
    scheme_name: str = '',
    *,
    language_code: str = 'en',
    billing_cycle: str = '',
) -> WhatsAppMessageLog:
    """
    Send Utility template `arrear_reminder`.
    Body: {{1}} client name, {{2}} scheme name, {{3}} policy number,
          {{4}} formatted amount due, {{5}} due date (YYYY-MM-DD).
    """
    phone_e164 = _resolve_policy_phone(policy)
    resolved_scheme = _resolve_scheme_name(policy, scheme_name)
    policy_number = getattr(policy, 'effective_policy_number', None) or getattr(policy, 'policy_number', '') or f'POL-{policy.pk}'
    components = [
        {
            'type': 'body',
            'parameters': [
                {'type': 'text', 'text': _resolve_client_name(policy)},
                {'type': 'text', 'text': resolved_scheme},
                {'type': 'text', 'text': str(policy_number)},
                {'type': 'text', 'text': _format_currency(amount_due)},
                {'type': 'text', 'text': _format_date(due_date)},
            ],
        }
    ]
    return send_template_message(
        phone=phone_e164,
        template_name=TEMPLATE_ARREAR_REMINDER,
        language_code=language_code,
        components=components,
        policy=policy,
        scheme_name=resolved_scheme,
        category='utility',
        billing_cycle=billing_cycle,
    )


def send_lapse_warning(
    policy,
    days_remaining: int,
    scheme_name: str = '',
    *,
    language_code: str = 'en',
    billing_cycle: str = '',
) -> WhatsAppMessageLog:
    """
    Send Utility template `lapse_warning`.
    Body: {{1}} client name, {{2}} scheme name, {{3}} policy number,
          {{4}} days remaining in grace period.
    """
    phone_e164 = _resolve_policy_phone(policy)
    resolved_scheme = _resolve_scheme_name(policy, scheme_name)
    policy_number = getattr(policy, 'effective_policy_number', None) or getattr(policy, 'policy_number', '') or f'POL-{policy.pk}'
    components = [
        {
            'type': 'body',
            'parameters': [
                {'type': 'text', 'text': _resolve_client_name(policy)},
                {'type': 'text', 'text': resolved_scheme},
                {'type': 'text', 'text': str(policy_number)},
                {'type': 'text', 'text': str(max(0, int(days_remaining)))},
            ],
        }
    ]
    return send_template_message(
        phone=phone_e164,
        template_name=TEMPLATE_LAPSE_WARNING,
        language_code=language_code,
        components=components,
        policy=policy,
        scheme_name=resolved_scheme,
        category='utility',
        billing_cycle=billing_cycle,
    )


# ─── Gated Automated Trigger Helpers ─────────────────────────────────────────

def maybe_send_policy_issued_whatsapp(policy) -> Optional[WhatsAppMessageLog]:
    """
    Send the issued policy PDF via WhatsApp when `META_WA_AUTO_SEND_POLICY_PDF=True`.
    Fault-tolerant and deduplicated per policy so confirmation never fails.
    """
    if not getattr(settings, 'META_WA_AUTO_SEND_POLICY_PDF', False):
        return None
    if not is_whatsapp_configured():
        return None
    if not policy or not getattr(policy, 'document', None):
        return None

    already_sent = WhatsAppMessageLog.objects.filter(
        policy=policy,
        template_name=TEMPLATE_POLICY_ISSUED_PDF,
        status__in=['queued', 'sent', 'delivered', 'read'],
    ).exists()
    if already_sent:
        return None

    try:
        with policy.document.open('rb') as fh:
            pdf_bytes = fh.read()
        if not pdf_bytes:
            return None
        return send_policy_document(policy, pdf_bytes)
    except Exception as exc:
        logger.warning('Could not auto-send policy PDF WhatsApp for policy %s: %s', getattr(policy, 'pk', None), exc)
        return None


def maybe_send_payment_receipt_whatsapp(
    payment,
    reference: str = '',
    billing_cycle: str = '',
) -> Optional[WhatsAppMessageLog]:
    """
    Send a payment confirmation via WhatsApp when `META_WA_AUTO_SEND_PAYMENT_RECEIPT=True`
    and the payment status is `COMPLETED`. Fault-tolerant so payment recording never fails.
    """
    if not getattr(settings, 'META_WA_AUTO_SEND_PAYMENT_RECEIPT', False):
        return None
    if not is_whatsapp_configured():
        return None
    if not payment or getattr(payment, 'status', '') != 'COMPLETED' or not getattr(payment, 'policy_id', None):
        return None

    resolved_ref = (reference or getattr(payment, 'reference_number', '') or f'PMT-{payment.pk}').strip()
    try:
        return send_payment_received(
            payment.policy,
            amount=payment.amount,
            reference=resolved_ref,
            billing_cycle=billing_cycle,
        )
    except Exception as exc:
        logger.warning('Could not auto-send payment receipt WhatsApp for payment %s: %s', getattr(payment, 'pk', None), exc)
        return None
