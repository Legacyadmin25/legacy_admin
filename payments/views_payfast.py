from decimal import Decimal, InvalidOperation
import logging
from urllib.parse import parse_qsl, quote, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from audit.models import AuditLog
from config.permissions import filter_by_user_scope, is_read_only_user
from members.communications.sms_sender import normalize_phone_number
from members.models import Policy, PolicyNote
from payments.services_payfast import (
    build_payfast_onceoff_payload,
    build_payfast_subscription_payload,
    call_payfast_subscription_api,
    get_policy_monthly_amount,
    is_payfast_configured,
    make_payfast_checkout_token,
    make_payfast_onceoff_token,
    process_payfast_itn,
    resolve_payfast_checkout_token,
    resolve_payfast_onceoff_token,
    validate_itn_with_payfast,
    verify_itn_signature,
)

logger = logging.getLogger(__name__)


def payfast_checkout(request, signed_token):
    """
    Public signed checkout page that builds and submits the recurring subscription
    form to PayFast (/eng/process) for Visa/Mastercard authorization.
    """
    policy = resolve_payfast_checkout_token(signed_token)
    if not policy:
        return HttpResponseBadRequest('This PayFast card authorization link is invalid or has expired.')

    if not is_payfast_configured():
        return render(request, 'payments/payfast_checkout.html', {
            'policy': policy,
            'payfast_configured': False,
        }, status=503)

    checkout = build_payfast_subscription_payload(policy, request=request)
    if policy.payfast_status == 'NONE':
        policy.payfast_status = 'PENDING'
        policy.payfast_billing_date = checkout['billing_date']
        policy.payfast_updated_at = timezone.now()
        policy.save(update_fields=['payfast_status', 'payfast_billing_date', 'payfast_updated_at', 'updated_at'])

    return render(request, 'payments/payfast_checkout.html', {
        'policy': policy,
        'member': policy.member,
        'scheme': policy.scheme,
        'payfast_configured': True,
        'process_url': checkout['process_url'],
        'fields': checkout['fields'],
        'amount': checkout['amount'],
        'billing_date': checkout['billing_date'],
        'sandbox_mode': bool(getattr(settings, 'PAYFAST_SANDBOX', False)),
    })


@login_required
def payfast_start_for_policy(request, policy_id):
    """Staff shortcut redirecting into the signed PayFast checkout for a scoped policy."""
    qs = filter_by_user_scope(Policy.objects.all(), request.user, Policy)
    policy = get_object_or_404(qs, pk=policy_id)
    token = make_payfast_checkout_token(policy)
    return redirect('payments:payfast_checkout', signed_token=token)


@csrf_exempt
@require_POST
def payfast_itn(request):
    """
    PayFast Instant Transaction Notification (ITN) webhook.
    Validates signature, merchant_id, remote confirmation, and gross amount before recording payment.
    """
    raw_body = request.body.decode('utf-8', errors='replace') if request.body else ''
    raw_items = parse_qsl(raw_body, keep_blank_values=True) if raw_body else []
    if not raw_items and request.POST:
        raw_items = list(request.POST.items())
        raw_body = urlencode(raw_items)

    if not raw_items:
        return HttpResponseBadRequest('Empty PayFast ITN payload.')

    post_data = dict(raw_items)
    configured_merchant_id = (getattr(settings, 'PAYFAST_MERCHANT_ID', '') or '').strip()
    passphrase = (getattr(settings, 'PAYFAST_PASSPHRASE', '') or '').strip()

    if configured_merchant_id and (post_data.get('merchant_id') or '').strip() != configured_merchant_id:
        logger.warning('PayFast ITN merchant_id mismatch: %s', post_data.get('merchant_id'))
        return HttpResponseBadRequest('Invalid merchant_id.')

    if not verify_itn_signature(raw_items, post_data.get('signature', ''), passphrase=passphrase, raw_body=raw_body):
        logger.warning('PayFast ITN invalid signature for pf_payment_id=%s', post_data.get('pf_payment_id'))
        return HttpResponseBadRequest('Invalid PayFast signature.')

    if not validate_itn_with_payfast(raw_body):
        logger.warning('PayFast remote ITN validation rejected pf_payment_id=%s', post_data.get('pf_payment_id'))
        return HttpResponseBadRequest('PayFast ITN validation failed.')

    policy = None
    raw_policy_pk = (post_data.get('custom_str1') or '').strip()
    if raw_policy_pk.isdigit():
        policy = Policy.objects.select_related('member', 'scheme', 'plan').filter(pk=int(raw_policy_pk)).first()
    if policy is None:
        m_ref = (post_data.get('custom_str2') or '').strip()
        if m_ref:
            policy = Policy.objects.select_related('member', 'scheme', 'plan').filter(membership_number=m_ref).first()

    if policy is None:
        logger.warning('PayFast ITN policy not found (custom_str1=%s)', raw_policy_pk)
        return HttpResponseBadRequest('Policy not found.')

    payment_status = (post_data.get('payment_status') or '').strip().upper()
    is_onceoff = (post_data.get('custom_str4') or '').strip().upper() == 'ONCEOFF'
    if payment_status == 'COMPLETE':
        try:
            gross = Decimal((post_data.get('amount_gross') or '0').strip()).quantize(Decimal('0.01'))
        except (InvalidOperation, ValueError):
            return HttpResponseBadRequest('Invalid gross amount.')
        if is_onceoff:
            if gross <= Decimal('0.00'):
                logger.warning('PayFast once-off ITN invalid gross amount for policy %s: %s', policy.pk, gross)
                return HttpResponseBadRequest('Invalid payment amount.')
        else:
            expected = get_policy_monthly_amount(policy)
            if expected > Decimal('0.00') and abs(gross - expected) > Decimal('0.01'):
                logger.warning('PayFast ITN amount mismatch for policy %s: got %s expected %s', policy.pk, gross, expected)
                return HttpResponseBadRequest('Payment amount mismatch.')

    logger.info(
        'PayFast ITN received: pf_payment_id=%s status=%s policy=%s onceoff=%s',
        post_data.get('pf_payment_id'),
        payment_status,
        policy.pk,
        is_onceoff,
    )
    process_payfast_itn(policy, post_data)
    return HttpResponse('OK', status=200)


def _restore_public_policy_session(request, policy):
    """Re-authorize the applicant's session after returning from PayFast cross-origin checkout."""
    if not policy:
        return
    if policy.is_complete:
        request.session['completed_policy_id'] = policy.pk
    else:
        request.session['policy_id'] = policy.pk
    if policy.scheme_id:
        request.session['enrollment_scheme_id'] = policy.scheme_id
        if policy.scheme and policy.scheme.branch_id:
            request.session['enrollment_branch_id'] = policy.scheme.branch_id
    if policy.underwritten_by_id:
        request.session['enrollment_agent_id'] = policy.underwritten_by_id


def payfast_return(request, signed_token):
    policy = resolve_payfast_checkout_token(signed_token)
    if not policy:
        return HttpResponseBadRequest('Invalid return token.')
    _restore_public_policy_session(request, policy)
    return render(request, 'payments/payfast_result.html', {
        'policy': policy,
        'scheme': policy.scheme,
        'signed_token': signed_token,
        'outcome': 'success',
    })


def payfast_cancel(request, signed_token):
    policy = resolve_payfast_checkout_token(signed_token)
    if not policy:
        return HttpResponseBadRequest('Invalid cancel token.')
    _restore_public_policy_session(request, policy)
    return render(request, 'payments/payfast_result.html', {
        'policy': policy,
        'scheme': policy.scheme,
        'signed_token': signed_token,
        'outcome': 'cancelled',
        'retry_checkout_url': reverse('payments:payfast_checkout', args=[signed_token]),
    })


@login_required
@require_POST
def payfast_manage_subscription(request, policy_id, action):
    """
    Staff subscription actions (sync_amount, pause, unpause, cancel) via PayFast REST API v1.
    """
    if is_read_only_user(request.user):
        raise PermissionDenied('Read-only users cannot modify PayFast subscriptions.')

    qs = filter_by_user_scope(Policy.objects.select_related('member', 'scheme', 'plan'), request.user, Policy)
    policy = get_object_or_404(qs, pk=policy_id)
    redirect_url = f"{reverse('members:policy_detail', args=[policy.pk])}?tab=payment"

    if not policy.payfast_token:
        messages.error(request, 'This policy does not have an active PayFast card token yet.')
        return redirect(redirect_url)

    old_pf_status = policy.payfast_status
    if action == 'sync_amount':
        amount_cents = int((get_policy_monthly_amount(policy) * Decimal('100')).quantize(Decimal('1')))
        ok, resp_data = call_payfast_subscription_api(
            policy.payfast_token,
            'update',
            payload={'amount': amount_cents},
        )
        new_pf_status = old_pf_status
        note_msg = f"Synced PayFast recurring billing amount to R{get_policy_monthly_amount(policy):.2f}."
    elif action == 'pause':
        ok, resp_data = call_payfast_subscription_api(policy.payfast_token, 'pause', payload={'cycles': 1})
        new_pf_status = 'PAUSED'
        note_msg = 'Paused PayFast recurring card subscription for 1 cycle.'
    elif action == 'unpause':
        ok, resp_data = call_payfast_subscription_api(policy.payfast_token, 'unpause')
        new_pf_status = 'ACTIVE'
        note_msg = 'Unpaused PayFast recurring card subscription.'
    elif action == 'cancel':
        ok, resp_data = call_payfast_subscription_api(policy.payfast_token, 'cancel')
        new_pf_status = 'CANCELLED'
        note_msg = 'Cancelled PayFast recurring card subscription.'
    else:
        messages.error(request, 'Unknown PayFast action.')
        return redirect(redirect_url)

    if ok:
        policy.payfast_status = new_pf_status
        policy.payfast_updated_at = timezone.now()
        policy.save(update_fields=['payfast_status', 'payfast_updated_at', 'updated_at'])
        PolicyNote.objects.create(
            policy=policy,
            created_by=request.user,
            content=note_msg,
            category='billing',
            priority='medium',
            tags=f'payfast,{action}',
        )
        try:
            AuditLog.log_update(
                policy,
                user=request.user,
                request=request,
                changes={
                    'field': 'payfast_status',
                    'old_value': old_pf_status,
                    'new_value': new_pf_status,
                    'reason': note_msg,
                },
            )
        except Exception:
            pass
        messages.success(request, note_msg)
    else:
        messages.error(request, f'PayFast API request failed: {resp_data}')

    return redirect(redirect_url)


def _build_onceoff_whatsapp_url(policy, checkout_url, amount_dec, note=''):
    wa_digits = normalize_phone_number(
        policy.member.whatsapp_number or policy.member.phone_number or ''
    ).lstrip('+')
    if not wa_digits:
        return ''
    policy_ref = policy.membership_number or policy.policy_number or f'POL-{policy.pk}'
    reason_part = f' ({note})' if note else ''
    wa_msg = (
        f"Hi {policy.member.first_name}, please use this secure PayFast link to make your "
        f"once-off payment of R{amount_dec:.2f} for policy {policy_ref}{reason_part} "
        f"(Instant EFT, Capitec Pay, Card, SnapScan or Zapper): {checkout_url}"
    )
    return f"https://wa.me/{wa_digits}?text={quote(wa_msg)}"


@login_required
@require_POST
def payfast_create_onceoff_link(request, policy_id):
    """Generate a signed PayFast once-off payment link (with optional custom arrears amount) & WhatsApp URL."""
    if is_read_only_user(request.user):
        raise PermissionDenied('Read-only users cannot create PayFast payment links.')

    qs = filter_by_user_scope(Policy.objects.select_related('member', 'scheme', 'plan'), request.user, Policy)
    policy = get_object_or_404(qs, pk=policy_id)

    raw_amount = (request.POST.get('amount') or '').strip()
    note = (request.POST.get('note') or '').strip()[:80]
    try:
        token = make_payfast_onceoff_token(policy, amount=raw_amount or None, note=note)
        parsed = resolve_payfast_onceoff_token(token)
        amount_dec = parsed['amount']
    except (ValueError, InvalidOperation) as exc:
        return JsonResponse({'ok': False, 'error': str(exc) or 'Enter a valid Rand amount (minimum R5.00).'}, status=400)

    checkout_url = request.build_absolute_uri(reverse('payments:payfast_onceoff_checkout', args=[token]))
    whatsapp_url = _build_onceoff_whatsapp_url(policy, checkout_url, amount_dec, note=note)
    return JsonResponse({
        'ok': True,
        'checkout_url': checkout_url,
        'whatsapp_url': whatsapp_url,
        'amount': f'{amount_dec:.2f}',
        'note': note,
    })


def payfast_onceoff_checkout(request, signed_token):
    """Public signed checkout page for a PayFast once-off payment (Instant EFT, Capitec Pay, Card, etc.)."""
    resolved = resolve_payfast_onceoff_token(signed_token)
    if not resolved:
        return HttpResponseBadRequest('This PayFast payment link is invalid or has expired.')

    policy = resolved['policy']
    amount_dec = resolved['amount']
    note = resolved['note']

    if not is_payfast_configured():
        return render(request, 'payments/payfast_checkout.html', {
            'mode': 'onceoff',
            'policy': policy,
            'amount': amount_dec,
            'payment_note': note,
            'payfast_configured': False,
        }, status=503)

    checkout = build_payfast_onceoff_payload(
        policy, amount=amount_dec, note=note, request=request, signed_token=signed_token
    )
    return render(request, 'payments/payfast_checkout.html', {
        'mode': 'onceoff',
        'policy': policy,
        'member': policy.member,
        'scheme': policy.scheme,
        'payfast_configured': True,
        'process_url': checkout['process_url'],
        'fields': checkout['fields'],
        'amount': checkout['amount'],
        'payment_note': note,
        'sandbox_mode': bool(getattr(settings, 'PAYFAST_SANDBOX', False)),
    })


def payfast_onceoff_return(request, signed_token):
    resolved = resolve_payfast_onceoff_token(signed_token)
    if not resolved:
        return HttpResponseBadRequest('Invalid return token.')
    policy = resolved['policy']
    _restore_public_policy_session(request, policy)
    return render(request, 'payments/payfast_result.html', {
        'mode': 'onceoff',
        'policy': policy,
        'scheme': policy.scheme,
        'signed_token': signed_token,
        'amount': resolved['amount'],
        'payment_note': resolved['note'],
        'outcome': 'success',
    })


def payfast_onceoff_cancel(request, signed_token):
    resolved = resolve_payfast_onceoff_token(signed_token)
    if not resolved:
        return HttpResponseBadRequest('Invalid cancel token.')
    policy = resolved['policy']
    _restore_public_policy_session(request, policy)
    return render(request, 'payments/payfast_result.html', {
        'mode': 'onceoff',
        'policy': policy,
        'scheme': policy.scheme,
        'signed_token': signed_token,
        'amount': resolved['amount'],
        'payment_note': resolved['note'],
        'outcome': 'cancelled',
        'retry_checkout_url': reverse('payments:payfast_onceoff_checkout', args=[signed_token]),
    })
