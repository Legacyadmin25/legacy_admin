import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .models import WhatsAppMessageLog, WhatsAppOptInLog
from .services import (
    is_whatsapp_configured,
    mark_phone_opted_out,
    normalize_sa_phone,
    send_text_message,
)

logger = logging.getLogger(__name__)

OPT_OUT_KEYWORDS = {'stop', 'unsubscribe', 'cancel'}
VALID_STATUS_UPDATES = {'queued', 'sent', 'delivered', 'read', 'failed'}


def verify_meta_signature(raw_body: bytes, signature_header: str) -> bool:
    """Verify Meta's X-Hub-Signature-256 HMAC-SHA256 header using META_WA_APP_SECRET."""
    app_secret = str(getattr(settings, 'META_WA_APP_SECRET', '') or '').strip()
    if not app_secret:
        logger.warning('META_WA_APP_SECRET is not configured; rejecting webhook signature.')
        return False
    if not signature_header or not signature_header.startswith('sha256='):
        return False

    received_sig = signature_header.split('sha256=', 1)[1].strip()
    expected_sig = hmac.new(
        app_secret.encode('utf-8'),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected_sig, received_sig)


def _extract_inbound_text(message: dict) -> str:
    msg_type = message.get('type')
    if msg_type == 'text':
        return str((message.get('text') or {}).get('body') or '').strip()
    if msg_type == 'button':
        return str((message.get('button') or {}).get('text') or '').strip()
    if msg_type == 'interactive':
        interactive = message.get('interactive') or {}
        if 'button_reply' in interactive:
            return str(interactive['button_reply'].get('title') or '').strip()
        if 'list_reply' in interactive:
            return str(interactive['list_reply'].get('title') or '').strip()
    return ''


def _process_status_update(status_obj: dict) -> None:
    wamid = str(status_obj.get('id') or '').strip()
    new_status = str(status_obj.get('status') or '').strip().lower()
    if not wamid or new_status not in VALID_STATUS_UPDATES:
        return

    log = WhatsAppMessageLog.objects.filter(wamid=wamid).first()
    if not log:
        logger.debug('Meta webhook status %s for unknown wamid=%s', new_status, wamid)
        return

    update_fields = ['status', 'updated_at']
    log.status = new_status

    errors = status_obj.get('errors') or []
    if errors:
        first_err = errors[0] if isinstance(errors[0], dict) else {}
        log.error_code = str(first_err.get('code') or '')[:64]
        err_title = first_err.get('title') or ''
        err_msg = first_err.get('message') or (first_err.get('error_data') or {}).get('details') or ''
        log.error_message = f'{err_title}: {err_msg}'.strip(': ')[:1000]
        update_fields.extend(['error_code', 'error_message'])

    log.save(update_fields=update_fields)


def _process_inbound_message(message: dict) -> None:
    sender_raw = str(message.get('from') or '').strip()
    if not sender_raw:
        return

    try:
        sender_e164 = normalize_sa_phone(sender_raw)
    except ValueError:
        logger.warning('Ignoring inbound WhatsApp message from invalid phone: %r', sender_raw)
        return

    text = _extract_inbound_text(message)
    normalized_cmd = text.strip().lower()

    if normalized_cmd in OPT_OUT_KEYWORDS:
        mark_phone_opted_out(sender_e164)
        logger.info('Processed WhatsApp opt-out (%s) for %s', normalized_cmd, sender_e164)
        if is_whatsapp_configured():
            send_text_message(
                sender_e164,
                (
                    'You have been unsubscribed from LegacyCore WhatsApp policy alerts. '
                    'Important policy notifications will continue via SMS or email.'
                ),
                template_label='opt_out_confirmation',
            )
        return

    # Automated desk reply for any non-STOP inbound message
    if is_whatsapp_configured():
        opt_in = WhatsAppOptInLog.objects.filter(phone_e164=sender_e164).order_by('-updated_at').first()
        scheme_hint = f' ({opt_in.scheme_name})' if opt_in and opt_in.scheme_name else ''
        send_text_message(
            sender_e164,
            (
                f'This is the automated LegacyCore policy administration desk{scheme_hint}. '
                'This number is not monitored for replies. Please contact your funeral parlour '
                'or scheme office directly for assistance. Reply STOP to opt out of WhatsApp alerts.'
            ),
            template_label='inbound_auto_reply',
        )


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def whatsapp_webhook(request):
    """Meta WhatsApp Cloud API webhook endpoint (`/webhooks/whatsapp/`)."""
    if not getattr(settings, 'META_WA_ENABLED', False):
        return HttpResponse('Not Found', content_type='text/plain', status=404)

    if request.method == 'GET':
        mode = request.GET.get('hub.mode', '')
        verify_token = request.GET.get('hub.verify_token', '')
        challenge = request.GET.get('hub.challenge', '')
        expected_token = str(getattr(settings, 'META_WA_VERIFY_TOKEN', '') or '').strip()

        if mode == 'subscribe' and expected_token and hmac.compare_digest(verify_token, expected_token):
            return HttpResponse(challenge, content_type='text/plain', status=200)
        return HttpResponse('Forbidden', content_type='text/plain', status=403)

    # POST: verify HMAC-SHA256 signature first
    raw_body = request.body
    signature = request.headers.get('X-Hub-Signature-256', '')
    if not verify_meta_signature(raw_body, signature):
        return HttpResponse('Invalid signature', content_type='text/plain', status=403)

    try:
        payload = json.loads(raw_body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'status': 'invalid_json'}, status=400)

    try:
        for entry in payload.get('entry') or []:
            for change in entry.get('changes') or []:
                value = change.get('value') or {}
                for status_obj in value.get('statuses') or []:
                    _process_status_update(status_obj)
                for inbound_msg in value.get('messages') or []:
                    _process_inbound_message(inbound_msg)
    except Exception:
        logger.exception('Unexpected error while processing Meta WhatsApp webhook payload')

    # Always acknowledge promptly with HTTP 200 so Meta does not retry indefinitely
    return JsonResponse({'status': 'ok'}, status=200)
