"""
Central PayFast Recurring Card Subscriptions & ITN service.

Supports a single merchant PayFast account shared across all Branches & Schemes
to collect recurring monthly funeral policy premiums.
"""

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import logging
from urllib.parse import quote_plus, urlencode

import requests
from django.conf import settings
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditLog
from members.models import Policy, PolicyNote
from payments.models import Payment, normalize_coverage_month

logger = logging.getLogger(__name__)

_CHECKOUT_SIGNER = TimestampSigner(salt='payfast-policy-checkout')
CHECKOUT_TOKEN_MAX_AGE = 14 * 86400  # 14 days
_ONCEOFF_SIGNER = TimestampSigner(salt='payfast-policy-onceoff')
ONCEOFF_TOKEN_MAX_AGE = 14 * 86400  # 14 days


def is_payfast_configured():
    return bool(
        (getattr(settings, 'PAYFAST_MERCHANT_ID', '') or '').strip()
        and (getattr(settings, 'PAYFAST_MERCHANT_KEY', '') or '').strip()
    )


def get_payfast_process_url():
    if getattr(settings, 'PAYFAST_SANDBOX', False):
        return 'https://sandbox.payfast.co.za/eng/process'
    return 'https://www.payfast.co.za/eng/process'


def get_payfast_validate_url():
    if getattr(settings, 'PAYFAST_SANDBOX', False):
        return 'https://sandbox.payfast.co.za/eng/query/validate'
    return 'https://www.payfast.co.za/eng/query/validate'


def get_payfast_api_base():
    return 'https://api.payfast.co.za'


def _site_base_url(request=None):
    if request is not None:
        return request.build_absolute_uri('/').rstrip('/')
    return (getattr(settings, 'SITE_URL', '') or 'https://legacyadmin.co.za').rstrip('/')


def generate_checkout_signature(ordered_pairs, passphrase=''):
    """
    Build PayFast checkout MD5 signature preserving exact parameter order.
    Empty values are skipped; values are URL-encoded with quote_plus.
    """
    parts = []
    for key, value in ordered_pairs:
        if key == 'signature':
            continue
        cleaned = str(value if value is not None else '').strip()
        if cleaned != '':
            parts.append(f'{key}={quote_plus(cleaned)}')

    clean_pass = (passphrase or '').strip()
    if clean_pass:
        parts.append(f'passphrase={quote_plus(clean_pass)}')

    param_string = '&'.join(parts)
    return hashlib.md5(param_string.encode('utf-8')).hexdigest().lower()


def verify_itn_signature(raw_items, received_signature, passphrase='', raw_body=''):
    """
    Verify incoming PayFast ITN MD5 signature.
    PayFast ITNs include ALL fields (even blank ones like custom_str4=) in exact
    incoming order. Checks official ITN formula (with blank keys), raw body minus
    signature, and non-empty-only checkout formula for full compatibility.
    """
    sig = (received_signature or '').strip().lower()
    if not sig:
        return False

    clean_pass = (passphrase or '').strip()

    # 1. Official PayFast ITN spec: keep ALL keys in incoming order (including empty '')
    all_parts = []
    for key, value in raw_items:
        if key == 'signature':
            continue
        cleaned = str(value if value is not None else '').strip()
        all_parts.append(f'{key}={quote_plus(cleaned)}')
    if clean_pass:
        all_parts.append(f'passphrase={quote_plus(clean_pass)}')
    itn_all_sig = hashlib.md5('&'.join(all_parts).encode('utf-8')).hexdigest().lower()
    if hmac.compare_digest(itn_all_sig, sig):
        return True

    # 2. Exact raw POST body (preserving original percent-encoding) with signature removed
    if raw_body:
        raw_parts = [p for p in raw_body.split('&') if p and not p.startswith('signature=')]
        if clean_pass:
            raw_parts.append(f'passphrase={quote_plus(clean_pass)}')
        raw_sig = hashlib.md5('&'.join(raw_parts).encode('utf-8')).hexdigest().lower()
        if hmac.compare_digest(raw_sig, sig):
            return True

    # 3. Non-empty fields only (fallback for simplified webhook tests)
    expected = generate_checkout_signature(raw_items, passphrase=passphrase)
    return hmac.compare_digest(expected, sig)


def generate_api_signature(params_dict, passphrase=''):
    """
    Generate PayFast REST API v1 signature (all header + body parameters sorted alphabetically).
    """
    clean_params = {}
    for key, value in (params_dict or {}).items():
        if key == 'passphrase' or value is None:
            continue
        s = str(value).strip()
        if s != '':
            clean_params[str(key)] = s

    clean_pass = (passphrase or '').strip()
    if clean_pass:
        clean_params['passphrase'] = clean_pass

    parts = [f'{k}={quote_plus(clean_params[k])}' for k in sorted(clean_params.keys())]
    param_string = '&'.join(parts)
    return hashlib.md5(param_string.encode('utf-8')).hexdigest().lower()


def validate_itn_with_payfast(raw_body):
    """
    Server-to-server ITN confirmation against PayFast /eng/query/validate.
    Strips the signature parameter per PayFast spec (with raw-body fallback).
    """
    if not getattr(settings, 'PAYFAST_VALIDATE_REMOTE', True):
        return True

    raw_text = raw_body.decode('utf-8', errors='replace') if isinstance(raw_body, bytes) else str(raw_body or '')
    stripped_text = '&'.join(p for p in raw_text.split('&') if p and not p.startswith('signature='))
    candidates = [stripped_text] if stripped_text else []
    if raw_text and raw_text not in candidates:
        candidates.append(raw_text)

    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
        'User-Agent': 'LegacyAdmin-PayFast/1.0',
    }
    validate_url = get_payfast_validate_url()
    last_resp = ''
    for payload_body in candidates:
        try:
            resp = requests.post(
                validate_url,
                data=payload_body.encode('utf-8'),
                headers=headers,
                timeout=10,
            )
            txt = (resp.text or '').strip()
            if resp.status_code == 200 and txt.upper() == 'VALID':
                return True
            last_resp = f'HTTP {resp.status_code}: {txt[:120]}'
        except Exception as exc:
            last_resp = str(exc)

    logger.warning('PayFast remote ITN validation rejected (%s)', last_resp or 'no response')
    return False


def make_payfast_checkout_token(policy):
    return _CHECKOUT_SIGNER.sign(str(policy.pk))


def resolve_payfast_checkout_token(signed_token, max_age=CHECKOUT_TOKEN_MAX_AGE):
    try:
        raw_pk = _CHECKOUT_SIGNER.unsign(signed_token, max_age=max_age)
        return Policy.objects.select_related('member', 'scheme', 'plan').filter(pk=int(raw_pk)).first()
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return None


def _normalize_onceoff_amount(policy, amount=None):
    if amount is None or str(amount).strip() == '':
        amount_dec = get_policy_monthly_amount(policy)
    else:
        amount_dec = Decimal(str(amount).strip()).quantize(Decimal('0.01'))
    if amount_dec < Decimal('5.00'):
        raise ValueError('PayFast once-off amount must be at least R5.00.')
    if amount_dec > Decimal('250000.00'):
        raise ValueError('PayFast once-off amount cannot exceed R250,000.00.')
    return amount_dec


def make_payfast_onceoff_token(policy, amount=None, note=''):
    amount_dec = _normalize_onceoff_amount(policy, amount=amount)
    clean_note = (note or '').strip()[:80]
    return _ONCEOFF_SIGNER.sign_object({'p': policy.pk, 'a': f'{amount_dec:.2f}', 'n': clean_note})


def resolve_payfast_onceoff_token(signed_token, max_age=ONCEOFF_TOKEN_MAX_AGE):
    try:
        data = _ONCEOFF_SIGNER.unsign_object(signed_token, max_age=max_age)
        if not isinstance(data, dict):
            return None
        policy_pk = int(data['p'])
        amount_dec = Decimal(str(data['a'])).quantize(Decimal('0.01'))
        if amount_dec < Decimal('5.00') or amount_dec > Decimal('250000.00'):
            return None
        policy = Policy.objects.select_related('member', 'scheme', 'plan').filter(pk=policy_pk).first()
        if not policy:
            return None
        return {
            'policy': policy,
            'amount': amount_dec,
            'note': str(data.get('n') or '').strip()[:80],
        }
    except (BadSignature, SignatureExpired, ValueError, TypeError, KeyError, InvalidOperation):
        return None


def get_policy_monthly_amount(policy):
    if not policy:
        return Decimal('0.00')
    amt = Decimal(str(policy.premium_amount or 0))
    if amt <= Decimal('0.00') and policy.plan_id:
        amt = Decimal(str(policy.plan.effective_retail_rate or policy.plan.premium or 0))
    return amt.quantize(Decimal('0.01'))


def compute_next_billing_date(policy, today=None):
    """
    Compute the next monthly PayFast billing date on/after next month using the
    policy's preferred debit day (clamped 1..28), defaulting to the 1st.
    """
    today = today or timezone.now().date()
    try:
        day = int(str(getattr(policy, 'debit_instruction_day', '') or '1').strip())
    except (TypeError, ValueError):
        day = 1
    day = max(1, min(day, 28))

    if today.month == 12:
        year, month = today.year + 1, 1
    else:
        year, month = today.year, today.month + 1
    return date(year, month, day)


def build_payfast_subscription_payload(policy, request=None):
    """
    Build signed ordered form fields to start a PayFast recurring monthly subscription
    (subscription_type=1, frequency=3, cycles=0).
    """
    merchant_id = (getattr(settings, 'PAYFAST_MERCHANT_ID', '') or '').strip()
    merchant_key = (getattr(settings, 'PAYFAST_MERCHANT_KEY', '') or '').strip()
    passphrase = (getattr(settings, 'PAYFAST_PASSPHRASE', '') or '').strip()

    base_url = _site_base_url(request)
    signed_token = make_payfast_checkout_token(policy)
    return_url = f"{base_url}{reverse('payments:payfast_return', args=[signed_token])}"
    cancel_url = f"{base_url}{reverse('payments:payfast_cancel', args=[signed_token])}"
    notify_url = f"{base_url}{reverse('payments:payfast_itn')}"

    member = getattr(policy, 'member', None)
    policy_ref = (policy.membership_number or policy.policy_number or f'POL-{policy.pk}')[:80]
    scheme_name = (policy.scheme.name if policy.scheme_id else 'Legacy Admin')[:80]
    plan_name = (policy.plan.name if policy.plan_id else 'Funeral Policy')[:80]

    amount_dec = get_policy_monthly_amount(policy)
    amount_str = f'{amount_dec:.2f}'
    billing_date = compute_next_billing_date(policy)

    email = (getattr(member, 'email', '') or '').strip()
    phone = (getattr(member, 'phone_number', '') or '').strip()

    raw_pairs = [
        ('merchant_id', merchant_id),
        ('merchant_key', merchant_key),
        ('return_url', return_url),
        ('cancel_url', cancel_url),
        ('notify_url', notify_url),
        ('name_first', (getattr(member, 'first_name', '') or '')[:100]),
        ('name_last', (getattr(member, 'last_name', '') or '')[:100]),
        ('email_address', email[:100]),
        ('cell_number', phone[:20]),
        ('m_payment_id', f'{policy_ref}-{policy.pk}'[:100]),
        ('amount', amount_str),
        ('item_name', f'{scheme_name} - {policy_ref}'[:100]),
        ('item_description', f'Monthly funeral cover ({plan_name})'[:255]),
        ('custom_str1', str(policy.pk)),
        ('custom_str2', policy_ref),
        ('custom_str3', scheme_name),
        ('subscription_type', '1'),
        ('billing_date', billing_date.isoformat()),
        ('recurring_amount', amount_str),
        ('frequency', '3'),
        ('cycles', '0'),
    ]

    ordered_pairs = [(k, str(v).strip()) for k, v in raw_pairs if v is not None and str(v).strip() != '']
    signature = generate_checkout_signature(ordered_pairs, passphrase=passphrase)
    ordered_pairs.append(('signature', signature))

    return {
        'process_url': get_payfast_process_url(),
        'fields': ordered_pairs,
        'amount': amount_dec,
        'billing_date': billing_date,
        'signed_token': signed_token,
    }


def build_payfast_onceoff_payload(policy, amount=None, note='', request=None, signed_token=None):
    """
    Build signed ordered form fields for a PayFast once-off payment
    (Instant EFT, Capitec Pay, Card, SnapScan, Zapper, Apple Pay, etc.).
    """
    merchant_id = (getattr(settings, 'PAYFAST_MERCHANT_ID', '') or '').strip()
    merchant_key = (getattr(settings, 'PAYFAST_MERCHANT_KEY', '') or '').strip()
    passphrase = (getattr(settings, 'PAYFAST_PASSPHRASE', '') or '').strip()

    amount_dec = _normalize_onceoff_amount(policy, amount=amount)
    clean_note = (note or '').strip()[:80]
    signed_token = signed_token or make_payfast_onceoff_token(policy, amount=amount_dec, note=clean_note)

    base_url = _site_base_url(request)
    return_url = f"{base_url}{reverse('payments:payfast_onceoff_return', args=[signed_token])}"
    cancel_url = f"{base_url}{reverse('payments:payfast_onceoff_cancel', args=[signed_token])}"
    notify_url = f"{base_url}{reverse('payments:payfast_itn')}"

    member = getattr(policy, 'member', None)
    policy_ref = (policy.membership_number or policy.policy_number or f'POL-{policy.pk}')[:80]
    scheme_name = (policy.scheme.name if policy.scheme_id else 'Legacy Admin')[:80]
    plan_name = (policy.plan.name if policy.plan_id else 'Funeral Policy')[:80]

    amount_str = f'{amount_dec:.2f}'
    email = (getattr(member, 'email', '') or '').strip()
    phone = (getattr(member, 'phone_number', '') or '').strip()

    raw_pairs = [
        ('merchant_id', merchant_id),
        ('merchant_key', merchant_key),
        ('return_url', return_url),
        ('cancel_url', cancel_url),
        ('notify_url', notify_url),
        ('name_first', (getattr(member, 'first_name', '') or '')[:100]),
        ('name_last', (getattr(member, 'last_name', '') or '')[:100]),
        ('email_address', email[:100]),
        ('cell_number', phone[:20]),
        ('m_payment_id', f'ONCE-{policy_ref}-{policy.pk}'[:100]),
        ('amount', amount_str),
        ('item_name', f'{scheme_name} - {policy_ref}'[:100]),
        ('item_description', f'Once-off payment ({clean_note or plan_name})'[:255]),
        ('custom_str1', str(policy.pk)),
        ('custom_str2', policy_ref),
        ('custom_str3', scheme_name),
        ('custom_str4', 'ONCEOFF'),
        ('custom_str5', clean_note),
    ]

    ordered_pairs = [(k, str(v).strip()) for k, v in raw_pairs if v is not None and str(v).strip() != '']
    signature = generate_checkout_signature(ordered_pairs, passphrase=passphrase)
    ordered_pairs.append(('signature', signature))

    return {
        'process_url': get_payfast_process_url(),
        'fields': ordered_pairs,
        'amount': amount_dec,
        'note': clean_note,
        'signed_token': signed_token,
    }


def call_payfast_subscription_api(token, action, payload=None):
    """
    Call PayFast Subscriptions REST API v1 for an existing subscription token:
    action in ('fetch', 'update', 'pause', 'unpause', 'cancel').
    """
    clean_token = (token or '').strip()
    if not clean_token:
        return False, 'Policy has no PayFast subscription token.'
    if not is_payfast_configured():
        return False, 'PayFast merchant credentials are not configured.'

    method_map = {
        'fetch': 'GET',
        'update': 'PATCH',
        'pause': 'PUT',
        'unpause': 'PUT',
        'cancel': 'PUT',
    }
    if action not in method_map:
        return False, f'Unsupported PayFast subscription action: {action}'

    merchant_id = (getattr(settings, 'PAYFAST_MERCHANT_ID', '') or '').strip()
    passphrase = (getattr(settings, 'PAYFAST_PASSPHRASE', '') or '').strip()

    sast_tz = dt_timezone(timedelta(hours=2))
    timestamp = datetime.now(sast_tz).replace(microsecond=0).isoformat()

    headers_for_sig = {
        'merchant-id': merchant_id,
        'version': 'v1',
        'timestamp': timestamp,
    }
    body = {k: str(v) for k, v in (payload or {}).items() if v is not None}

    sig_params = dict(headers_for_sig)
    sig_params.update(body)
    signature = generate_api_signature(sig_params, passphrase=passphrase)

    headers = {
        **headers_for_sig,
        'signature': signature,
    }
    url = f"{get_payfast_api_base()}/subscriptions/{clean_token}/{action}"
    if getattr(settings, 'PAYFAST_SANDBOX', False):
        url += '?testing=true'

    try:
        resp = requests.request(
            method_map[action],
            url,
            headers=headers,
            data=body if body else None,
            timeout=15,
        )
        if 200 <= resp.status_code < 300:
            try:
                return True, resp.json()
            except ValueError:
                return True, {'raw': resp.text}
        return False, f'PayFast API HTTP {resp.status_code}: {resp.text[:300]}'
    except Exception as exc:
        logger.warning('PayFast API %s failed for token %s: %s', action, clean_token, exc)
        return False, str(exc)


def cancel_payfast_subscription(policy):
    """Cancel an active or paused PayFast subscription when a policy is cancelled."""
    if not policy or not (policy.payfast_token or '').strip():
        return False, 'No PayFast token on policy.'
    ok, result = call_payfast_subscription_api(policy.payfast_token, 'cancel')
    if ok:
        policy.payfast_status = 'CANCELLED'
        policy.payfast_updated_at = timezone.now()
        policy.save(update_fields=['payfast_status', 'payfast_updated_at', 'updated_at'])
    return ok, result


def process_payfast_itn(policy, post_data):
    """
    Process a verified PayFast ITN payload atomically and idempotently.
    Handles both recurring subscription ITNs and once-off payment ITNs (custom_str4='ONCEOFF').
    Returns (handled_status: str, payment_obj_or_None).
    """
    pf_payment_id = (post_data.get('pf_payment_id') or '').strip()
    payment_status = (post_data.get('payment_status') or '').strip().upper()
    token = (post_data.get('token') or '').strip()
    raw_amount = (post_data.get('amount_gross') or post_data.get('amount') or '0').strip()
    raw_billing_date = (post_data.get('billing_date') or '').strip()
    is_onceoff = (post_data.get('custom_str4') or '').strip().upper() == 'ONCEOFF'
    onceoff_note = (post_data.get('custom_str5') or '').strip()

    try:
        amount_dec = Decimal(raw_amount).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        amount_dec = get_policy_monthly_amount(policy)

    parsed_billing = None
    if raw_billing_date:
        try:
            parsed_billing = date.fromisoformat(raw_billing_date[:10])
        except ValueError:
            parsed_billing = None

    with transaction.atomic():
        if is_onceoff:
            if payment_status == 'COMPLETE':
                ref_num = f'PF-{pf_payment_id}' if pf_payment_id else ''
                existing = (
                    Payment.objects.filter(policy=policy, reference_number=ref_num).first()
                    if ref_num
                    else None
                )
                if existing:
                    return 'DUPLICATE', existing

                pay_date = timezone.now().date()
                note_suffix = onceoff_note or pf_payment_id or 'ITN'
                payment = Payment.objects.create(
                    member=policy.member,
                    policy=policy,
                    amount=amount_dec,
                    date=pay_date,
                    payment_method='PAYFAST',
                    status='COMPLETED',
                    reference_number=ref_num or f'PF-ONCE-{policy.pk}-{pay_date.isoformat()}',
                    notes=f'PayFast once-off payment ({note_suffix})',
                )
                payment.create_default_allocation(coverage_month=normalize_coverage_month(pay_date))
                try:
                    policy.check_lapse_risk()
                except Exception:
                    pass

                reason_desc = f' ({onceoff_note})' if onceoff_note else ''
                PolicyNote.objects.create(
                    policy=policy,
                    content=f'PayFast once-off payment R{amount_dec:.2f} received{reason_desc} (Ref: {payment.reference_number}).',
                    category='billing',
                    priority='low',
                    tags='payfast,once-off,payment-received',
                )
                return 'COMPLETE', payment

            if payment_status == 'CANCELLED':
                PolicyNote.objects.create(
                    policy=policy,
                    content=f'PayFast once-off payment was cancelled by payer (ITN ref: {pf_payment_id or "N/A"}).',
                    category='billing',
                    priority='medium',
                    tags='payfast,once-off,payment-cancelled',
                )
                return 'CANCELLED', None

            failed_ref = f'PF-FAIL-{pf_payment_id}' if pf_payment_id else ''
            failed_payment = None
            if not (failed_ref and Payment.objects.filter(policy=policy, reference_number=failed_ref).exists()):
                failed_payment = Payment.objects.create(
                    member=policy.member,
                    policy=policy,
                    amount=amount_dec,
                    date=timezone.now().date(),
                    payment_method='PAYFAST',
                    status='FAILED',
                    reference_number=failed_ref or f'PF-ONCE-FAIL-{policy.pk}',
                    notes=f'PayFast once-off payment failed ({payment_status or "FAILED"})',
                )
            PolicyNote.objects.create(
                policy=policy,
                content=f'PayFast once-off payment failed ({payment_status or "FAILED"}, Ref: {pf_payment_id or "N/A"}).',
                category='billing',
                priority='high',
                is_important=True,
                tags='payfast,once-off,payment-failed',
            )
            return payment_status or 'FAILED', failed_payment

        if token and policy.payfast_token != token:
            policy.payfast_token = token

        if payment_status == 'COMPLETE':
            ref_num = f'PF-{pf_payment_id}' if pf_payment_id else ''
            existing = None
            if ref_num:
                existing = Payment.objects.filter(policy=policy, reference_number=ref_num).first()
            if existing:
                policy.payfast_status = 'ACTIVE'
                policy.payfast_updated_at = timezone.now()
                policy.save(update_fields=['payfast_token', 'payfast_status', 'payfast_updated_at', 'updated_at'])
                return 'DUPLICATE', existing

            pay_date = timezone.now().date()
            payment = Payment.objects.create(
                member=policy.member,
                policy=policy,
                amount=amount_dec,
                date=pay_date,
                payment_method='PAYFAST',
                status='COMPLETED',
                reference_number=ref_num or f'PF-{policy.pk}-{pay_date.isoformat()}',
                notes=f'PayFast recurring collection ({pf_payment_id or "ITN"})',
            )
            coverage_month = normalize_coverage_month(parsed_billing or pay_date)
            payment.create_default_allocation(coverage_month=coverage_month)

            policy.payment_method = 'PAYFAST'
            policy.payfast_status = 'ACTIVE'
            if pf_payment_id:
                policy.payfast_last_payment_id = pf_payment_id
            if parsed_billing:
                policy.payfast_billing_date = parsed_billing
            elif not policy.payfast_billing_date:
                policy.payfast_billing_date = compute_next_billing_date(policy)
            policy.payfast_updated_at = timezone.now()
            policy.save(
                update_fields=[
                    'payment_method',
                    'payfast_token',
                    'payfast_status',
                    'payfast_last_payment_id',
                    'payfast_billing_date',
                    'payfast_updated_at',
                    'updated_at',
                ]
            )
            try:
                policy.check_lapse_risk()
            except Exception:
                pass

            PolicyNote.objects.create(
                policy=policy,
                content=f'PayFast recurring payment R{amount_dec:.2f} received (Ref: {payment.reference_number}).',
                category='billing',
                priority='low',
                tags='payfast,payment-received',
            )
            return 'COMPLETE', payment

        if payment_status == 'CANCELLED':
            policy.payfast_status = 'CANCELLED'
            policy.payfast_updated_at = timezone.now()
            policy.save(update_fields=['payfast_token', 'payfast_status', 'payfast_updated_at', 'updated_at'])
            PolicyNote.objects.create(
                policy=policy,
                content=f'PayFast recurring card subscription cancelled (ITN ref: {pf_payment_id or "N/A"}).',
                category='billing',
                priority='high',
                tags='payfast,subscription-cancelled',
            )
            return 'CANCELLED', None

        # FAILED or other non-complete status
        policy.payfast_status = 'FAILED'
        policy.payfast_updated_at = timezone.now()
        policy.save(update_fields=['payfast_token', 'payfast_status', 'payfast_updated_at', 'updated_at'])
        failed_ref = f'PF-FAIL-{pf_payment_id}' if pf_payment_id else ''
        failed_payment = None
        if not (failed_ref and Payment.objects.filter(policy=policy, reference_number=failed_ref).exists()):
            failed_payment = Payment.objects.create(
                member=policy.member,
                policy=policy,
                amount=amount_dec,
                date=timezone.now().date(),
                payment_method='PAYFAST',
                status='FAILED',
                reference_number=failed_ref or f'PF-FAIL-{policy.pk}',
                notes=f'PayFast recurring collection failed ({payment_status or "FAILED"})',
            )
        PolicyNote.objects.create(
            policy=policy,
            content=f'PayFast recurring payment failed ({payment_status or "FAILED"}, Ref: {pf_payment_id or "N/A"}).',
            category='billing',
            priority='high',
            is_important=True,
            tags='payfast,payment-failed',
        )
        try:
            AuditLog.log_update(
                policy,
                changes={
                    'field': 'payfast_status',
                    'old_value': 'ACTIVE',
                    'new_value': 'FAILED',
                    'reason': f'PayFast ITN {payment_status}',
                },
            )
        except Exception:
            pass
        return payment_status or 'FAILED', failed_payment
