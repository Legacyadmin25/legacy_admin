from datetime import timedelta
from dateutil.relativedelta import relativedelta

from urllib.parse import quote
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.mail import EmailMessage
from django.db.models import Avg, Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from config.permissions import filter_by_user_scope, is_read_only_user, user_has_role
from members.communications.models import EmailLog, SMSLog, WhatsAppLog
from members.communications.sms_sender import normalize_phone_number, send_bulksms
from members.services_policy_pricing import (
    calculate_age,
    recalculate_policy_pricing,
    resolve_dependent_tier,
)
from payments.models import Payment
from sms_templates.models import SMSTemplate

from .forms import (
    AddressEditForm,
    BeneficiaryForm,
    CommunicationForm,
    DependentForm,
    NotesForm,
    PaymentOptionsEditForm,
    PersonalDetailsEditForm,
    PolicyEditForm,
)
from .models import Beneficiary, Dependent, Policy, PolicyNote


def _get_scoped_policy_or_none(request, policy_id):
    qs = Policy.objects.select_related('member', 'scheme', 'scheme__branch', 'plan', 'underwritten_by')
    policy = get_object_or_404(qs, id=policy_id)
    if request.user.is_superuser:
        return policy
    if not filter_by_user_scope(Policy.objects.filter(id=policy_id), request.user, Policy).exists():
        return None
    return policy


def _can_mutate_policy(user):
    if user.is_superuser:
        return True
    if is_read_only_user(user):
        return False
    return user_has_role(user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Internal Admin')


def _render_sms_template_text(template_text, policy):
    replacements = {
        '{member_name}': policy.member.full_name,
        '{first_name}': policy.member.first_name or '',
        '{last_name}': policy.member.last_name or '',
        '{policy_number}': policy.membership_number or policy.policy_number or '',
        '{uw_policy_number}': policy.underwriter_policy_number or policy.uw_membership_number or '',
        '{plan_name}': policy.plan.name if policy.plan else '',
        '{scheme_name}': policy.scheme.name if policy.scheme else '',
        '{premium}': f"R{(policy.premium_amount or (policy.plan.premium if policy.plan else 0)):.2f}",
        '{easypay_number}': policy.easypay_number or '',
    }
    rendered = template_text or ''
    for token, val in replacements.items():
        rendered = rendered.replace(token, str(val))
    return rendered


def _collect_policy_comms_logs(policy):
    """Merge SMS, Email, and WhatsApp logs linked to this policy (or matching member contact)."""
    member_phone = (policy.member.phone_number or '').strip()
    norm_phone = normalize_phone_number(member_phone) if member_phone else ''
    member_email = (policy.member.email or '').strip()

    sms_q = Q(policy=policy)
    if member_phone:
        sms_q |= Q(policy__isnull=True, phone_number__in=[member_phone, norm_phone])
    sms_logs = SMSLog.objects.filter(sms_q).select_related('sent_by')[:25]

    email_q = Q(policy=policy)
    if member_email:
        email_q |= Q(policy__isnull=True, to__iexact=member_email)
    email_logs = EmailLog.objects.filter(email_q).select_related('sent_by')[:25]

    wa_q = Q(policy=policy)
    if member_phone:
        wa_q |= Q(policy__isnull=True, phone_number__in=[member_phone, norm_phone])
    wa_logs = WhatsAppLog.objects.filter(wa_q).select_related('sent_by')[:25]

    combined = []
    for item in sms_logs:
        combined.append({
            'type': 'SMS',
            'recipient': item.phone_number,
            'subject': '',
            'body': item.message,
            'status': item.status,
            'detail': item.detail,
            'sent_at': item.sent_at,
            'sent_by': item.sent_by,
        })
    for item in email_logs:
        combined.append({
            'type': 'Email',
            'recipient': item.to,
            'subject': item.subject,
            'body': item.body,
            'status': item.status,
            'detail': item.error,
            'sent_at': item.sent_at,
            'sent_by': item.sent_by,
        })
    for item in wa_logs:
        wa_digits = ''.join(ch for ch in (item.phone_number or '') if ch.isdigit())
        if wa_digits.startswith('0') and len(wa_digits) == 10:
            wa_digits = '27' + wa_digits[1:]
        wa_url = f"https://wa.me/{wa_digits}?text={quote(item.message or '')}" if wa_digits else ''
        combined.append({
            'type': 'WhatsApp',
            'recipient': item.phone_number,
            'subject': '',
            'body': item.message,
            'status': item.status,
            'detail': item.error,
            'sent_at': item.sent_at,
            'sent_by': item.sent_by,
            'wa_url': wa_url,
        })
    combined.sort(key=lambda row: row['sent_at'], reverse=True)
    return combined[:40]


@login_required
def policy_detail(request, policy_id):
    """
    Main policy detail & servicing view handling all tabs:
    Personal, Address, Policy Details (with Underwriter Policy No & Cancel/Reinstate),
    Dependents, Beneficiaries, Payment Summary, Communications (BulkSMS/Email/WhatsApp),
    and Policy Notes.
    """
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None:
        messages.error(request, "You don't have permission to view this policy.")
        return redirect('members:find_policy')

    active_tab = request.GET.get('tab') or request.POST.get('tab') or 'personal'
    can_edit = _can_mutate_policy(request.user)

    personal_form = PersonalDetailsEditForm(instance=policy.member, prefix='personal')
    address_form = AddressEditForm(instance=policy.member, prefix='address')
    policy_form = PolicyEditForm(instance=policy, prefix='policy')
    payment_form = PaymentOptionsEditForm(instance=policy, prefix='payment')
    communication_form = CommunicationForm(prefix='comm')
    notes_form = NotesForm(prefix='notes')
    dep_form = DependentForm(prefix='dep')
    dep_form.fields['relationship'].required = True
    ben_form = BeneficiaryForm(prefix='ben', policy=policy)

    editing_dependent = None
    edit_dep_form = None
    edit_dep_id = request.GET.get('edit_dep_id') or request.POST.get('edit_dep_id')
    if edit_dep_id:
        editing_dependent = Dependent.objects.filter(pk=edit_dep_id, policy=policy).first()
        if editing_dependent:
            edit_dep_form = DependentForm(instance=editing_dependent, prefix='edit_dep')
            edit_dep_form.fields['relationship'].required = True

    editing_beneficiary = None
    edit_ben_form = None
    edit_ben_id = request.GET.get('edit_ben_id') or request.POST.get('edit_ben_id')
    if edit_ben_id:
        editing_beneficiary = Beneficiary.objects.filter(pk=edit_ben_id, policy=policy).first()
        if editing_beneficiary:
            edit_ben_form = BeneficiaryForm(instance=editing_beneficiary, prefix='edit_ben', policy=policy)

    if request.method == 'POST':
        if not can_edit:
            messages.error(request, 'Your account has read-only access and cannot modify policies.')
            return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab={active_tab}")

        if 'save_personal' in request.POST:
            personal_form = PersonalDetailsEditForm(request.POST, instance=policy.member, prefix='personal')
            if personal_form.is_valid():
                personal_form.save()
                messages.success(request, 'Personal details updated successfully.')
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=personal")
            active_tab = 'personal'

        elif 'save_address' in request.POST:
            address_form = AddressEditForm(request.POST, instance=policy.member, prefix='address')
            if address_form.is_valid():
                address_form.save()
                messages.success(request, 'Address details updated successfully.')
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=address")
            active_tab = 'address'

        elif 'save_dependent' in request.POST or 'update_dependent' in request.POST:
            is_update = 'update_dependent' in request.POST and editing_dependent is not None
            form_obj = DependentForm(
                request.POST,
                instance=editing_dependent if is_update else None,
                prefix='edit_dep' if is_update else 'dep',
            )
            form_obj.fields['relationship'].required = True
            if form_obj.is_valid():
                dep = form_obj.save(commit=False)
                dep.policy = policy
                tier_info = resolve_dependent_tier(
                    policy.plan,
                    dep.relationship,
                    calculate_age(dep.date_of_birth),
                )
                dep.cover_amount = tier_info['cover_amount']
                dep.premium_amount = tier_info['premium_amount']
                dep.save()
                recalculate_policy_pricing(policy, save=True)
                messages.success(
                    request,
                    f"Dependent {dep.first_name} {dep.last_name} {'updated' if is_update else 'added'}.",
                )
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")
            if is_update:
                edit_dep_form = form_obj
            else:
                dep_form = form_obj
            active_tab = 'dependents'

        elif 'delete_dep_id' in request.POST:
            dep_to_del = get_object_or_404(Dependent, pk=request.POST.get('delete_dep_id'), policy=policy)
            dep_name = f"{dep_to_del.first_name} {dep_to_del.last_name}".strip()
            dep_to_del.delete()
            recalculate_policy_pricing(policy, save=True)
            messages.success(request, f"Dependent {dep_name} removed.")
            return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")

        elif 'save_beneficiary' in request.POST or 'update_beneficiary' in request.POST:
            is_update = 'update_beneficiary' in request.POST and editing_beneficiary is not None
            form_obj = BeneficiaryForm(
                request.POST,
                instance=editing_beneficiary if is_update else None,
                prefix='edit_ben' if is_update else 'ben',
                policy=policy,
            )
            if form_obj.is_valid():
                ben = form_obj.save(commit=False)
                ben.policy = policy
                ben.save()
                messages.success(
                    request,
                    f"Beneficiary {ben.first_name} {ben.last_name} {'updated' if is_update else 'added'}.",
                )
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=beneficiaries")
            if is_update:
                edit_ben_form = form_obj
            else:
                ben_form = form_obj
            active_tab = 'beneficiaries'

        elif 'delete_ben_id' in request.POST:
            ben_to_del = get_object_or_404(Beneficiary, pk=request.POST.get('delete_ben_id'), policy=policy)
            ben_name = f"{ben_to_del.first_name} {ben_to_del.last_name}".strip()
            ben_to_del.delete()
            messages.success(request, f"Beneficiary {ben_name} removed.")
            return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=beneficiaries")

        elif 'save_policy' in request.POST:
            old_uw_num = policy.underwriter_policy_number
            old_status = policy.status
            old_plan_id = policy.plan_id
            policy_form = PolicyEditForm(request.POST, instance=policy, prefix='policy')
            if policy_form.is_valid():
                updated = policy_form.save(commit=False)
                if updated.plan_id and updated.plan_id != old_plan_id:
                    updated.cover_amount = updated.plan.main_cover or updated.cover_amount
                    updated.premium_amount = updated.plan.premium or updated.premium_amount
                updated.save()

                change_notes = []
                if updated.underwriter_policy_number != old_uw_num:
                    change_notes.append(
                        f"Underwriter Policy No changed from '{old_uw_num or '—'}' to '{updated.underwriter_policy_number or '—'}'."
                    )
                if updated.status != old_status:
                    change_notes.append(f"Policy status changed from '{old_status}' to '{updated.status}'.")
                if change_notes:
                    PolicyNote.objects.create(
                        policy=updated,
                        created_by=request.user,
                        content='\n'.join(change_notes),
                        category='underwriting' if updated.underwriter_policy_number != old_uw_num else 'servicing',
                        priority='medium',
                        tags='policy-update',
                    )
                    try:
                        from audit.models import AuditLog
                        if updated.underwriter_policy_number != old_uw_num:
                            AuditLog.log_update(
                                updated,
                                user=request.user,
                                request=request,
                                changes={
                                    'field': 'underwriter_policy_number',
                                    'old_value': old_uw_num or '',
                                    'new_value': updated.underwriter_policy_number or '',
                                },
                            )
                        if updated.status != old_status:
                            AuditLog.log_update(
                                updated,
                                user=request.user,
                                request=request,
                                changes={
                                    'field': 'status',
                                    'old_value': old_status,
                                    'new_value': updated.status,
                                },
                            )
                    except Exception:
                        pass

                messages.success(request, 'Policy details updated successfully.')
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=policy")
            active_tab = 'policy'

        elif 'save_payment' in request.POST:
            payment_form = PaymentOptionsEditForm(request.POST, instance=policy, prefix='payment')
            if payment_form.is_valid():
                payment_form.save()
                messages.success(request, 'Payment details updated successfully.')
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=payment")
            active_tab = 'payment'

        elif 'save_note' in request.POST or active_tab == 'notes':
            return add_policy_note(request, policy_id)

    dependents = policy.dependents.all()
    beneficiaries = policy.beneficiaries.all()
    total_beneficiary_share = sum(int(b.share or 0) for b in beneficiaries)
    notes = policy.policy_notes.select_related('created_by').all()

    payment_stats = None
    if active_tab == 'payment':
        payment_stats = calculate_payment_statistics(policy)
        policy.check_lapse_risk()

    comms_logs = []
    rendered_sms_templates = []
    if active_tab == 'communications':
        comms_logs = _collect_policy_comms_logs(policy)
        for tpl in SMSTemplate.objects.all().order_by('name'):
            rendered_sms_templates.append({
                'id': tpl.id,
                'name': tpl.name,
                'rendered': _render_sms_template_text(tpl.message, policy),
            })

    can_see_ai_summary = request.user.is_superuser or user_has_role(
        request.user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Internal Admin'
    )

    context = {
        'policy': policy,
        'member': policy.member,
        'active_tab': active_tab,
        'personal_form': personal_form,
        'address_form': address_form,
        'policy_form': policy_form,
        'payment_form': payment_form,
        'communication_form': communication_form,
        'notes_form': notes_form,
        'note_form': notes_form,
        'dep_form': dep_form,
        'ben_form': ben_form,
        'editing_dependent': editing_dependent,
        'edit_dep_form': edit_dep_form,
        'editing_beneficiary': editing_beneficiary,
        'edit_ben_form': edit_ben_form,
        'total_beneficiary_share': total_beneficiary_share,
        'default_from_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@legacyadmin.co.za'),
        'notes': notes,
        'comms_logs': comms_logs,
        'sms_templates': rendered_sms_templates,
        'payment_stats': payment_stats,
        'dependents': dependents,
        'beneficiaries': beneficiaries,
        'can_edit_policy': can_edit,
        'can_see_ai_summary': can_see_ai_summary,
        'is_superuser': request.user.is_superuser,
        'is_branch_owner': user_has_role(request.user, 'Branch Owner'),
        'is_scheme_admin': user_has_role(request.user, 'Scheme Manager'),
    }
    return render(request, 'members/find_policy/detail.html', context)


@login_required
@require_http_methods(['POST'])
def cancel_policy(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to cancel this policy.')

    reason = (request.POST.get('cancellation_reason') or '').strip()
    if not reason:
        messages.error(request, 'Please provide a cancellation reason.')
        return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=policy")

    policy.cancel(user=request.user, reason=reason)

    if request.POST.get('notify_sms') == '1' and policy.member.phone_number:
        sms_text = (
            f"Dear {policy.member.first_name}, your policy "
            f"{policy.membership_number or policy.policy_number} has been cancelled. "
            f"Contact our office if you require assistance."
        )
        log = send_bulksms(policy.member.phone_number, sms_text)
        log.policy = policy
        log.sent_by = request.user
        log.save(update_fields=['policy', 'sent_by'])

    messages.warning(request, f"Policy {policy.membership_number or policy.policy_number} has been cancelled.")
    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=policy")


@login_required
@require_http_methods(['POST'])
def reinstate_policy(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to reinstate this policy.')

    if policy.status not in ('lapsed', 'cancelled', 'grace'):
        messages.info(request, f"Policy is already {policy.get_status_display()}.")
        return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=policy")

    notes = (request.POST.get('reinstatement_notes') or '').strip()
    new_status = request.POST.get('new_status', 'active')
    if new_status not in ('active', 'waiting'):
        new_status = 'active'

    policy.reinstate(user=request.user, notes=notes, new_status=new_status)

    if request.POST.get('notify_sms') == '1' and policy.member.phone_number:
        sms_text = (
            f"Dear {policy.member.first_name}, your policy "
            f"{policy.membership_number or policy.policy_number} has been reinstated ({policy.get_status_display()})."
        )
        log = send_bulksms(policy.member.phone_number, sms_text)
        log.policy = policy
        log.sent_by = request.user
        log.save(update_fields=['policy', 'sent_by'])

    messages.success(request, f"Policy {policy.membership_number or policy.policy_number} has been reinstated.")
    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=policy")


@login_required
@require_http_methods(['POST'])
def add_policy_note(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to add notes to this policy.')

    # Accept either prefixed (notes-content) or unprefixed (content) POST payloads
    content = (request.POST.get('notes-content') or request.POST.get('content') or '').strip()
    if not content:
        messages.error(request, 'Note content cannot be empty.')
        return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=notes")

    category = (request.POST.get('notes-category') or request.POST.get('category') or 'general').strip()
    valid_categories = {c[0] for c in PolicyNote.CATEGORY_CHOICES}
    if category not in valid_categories:
        category = 'general'

    priority = (request.POST.get('notes-priority') or request.POST.get('priority') or 'medium').strip().lower()
    if priority not in ('low', 'medium', 'high'):
        priority = 'medium'

    tags = (request.POST.get('notes-tags') or request.POST.get('tags') or '').strip()
    is_important = bool(request.POST.get('notes-is_important') or request.POST.get('important'))
    needs_follow_up = bool(request.POST.get('notes-needs_follow_up') or request.POST.get('follow_up'))

    PolicyNote.objects.create(
        policy=policy,
        created_by=request.user,
        content=content,
        category=category,
        priority=priority,
        tags=tags,
        is_important=is_important,
        needs_follow_up=needs_follow_up,
    )
    messages.success(request, 'Policy note added.')
    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=notes")


@login_required
@require_http_methods(['POST'])
def delete_policy_note(request, policy_id, note_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to delete notes on this policy.')

    note = get_object_or_404(PolicyNote, pk=note_id, policy=policy)
    if note.created_by_id != request.user.id and not (
        request.user.is_superuser or user_has_role(request.user, 'Administrator', 'Branch Owner')
    ):
        raise PermissionDenied('You can only delete your own notes.')

    note.delete()
    messages.success(request, 'Note deleted.')
    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=notes")


@login_required
@require_http_methods(['POST'])
def send_policy_sms(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to send SMS for this policy.')

    to_number = (request.POST.get('to') or policy.member.phone_number or '').strip()
    message_text = (request.POST.get('message') or '').strip()

    if not to_number or not message_text:
        messages.error(request, 'Both recipient phone number and SMS message are required.')
        return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=communications")

    sms_log = send_bulksms(to_number, message_text)
    sms_log.policy = policy
    sms_log.sent_by = request.user
    sms_log.save(update_fields=['policy', 'sent_by'])

    if sms_log.status in ('SENT', 'TEST'):
        label = 'logged in test mode' if sms_log.status == 'TEST' else 'sent'
        messages.success(request, f"SMS {label} to {sms_log.phone_number}.")
    else:
        messages.error(request, f"SMS failed ({sms_log.detail or 'check BulkSMS credentials in .env'}).")

    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=communications")


@login_required
@require_http_methods(['POST'])
def send_policy_email(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to send email for this policy.')

    to_email = (request.POST.get('to') or policy.member.email or '').strip()
    subject = (request.POST.get('subject') or '').strip()
    body = (request.POST.get('body') or '').strip()
    attachment = request.FILES.get('attachment')

    if not to_email or not subject or not body:
        messages.error(request, 'Recipient email, subject, and message body are required.')
        return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=communications")

    status = 'SENT'
    error_detail = ''
    try:
        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@legacyadmin.co.za')
        email = EmailMessage(subject=subject, body=body, from_email=from_email, to=[to_email])
        if attachment:
            email.attach(attachment.name, attachment.read(), attachment.content_type)
        email.send(fail_silently=False)
        messages.success(request, f"Email sent to {to_email}.")
    except Exception as exc:
        status = 'FAILED'
        error_detail = str(exc)
        messages.error(request, f"Email failed to send: {exc}")

    EmailLog.objects.create(
        policy=policy,
        sent_by=request.user,
        to=to_email,
        subject=subject,
        body=body,
        status=status,
        error=error_detail,
    )
    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=communications")


@login_required
@require_http_methods(['POST'])
def send_policy_whatsapp(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to send WhatsApp for this policy.')

    to_number = normalize_phone_number((request.POST.get('to') or policy.member.whatsapp_number or policy.member.phone_number or '').strip())
    message_text = (request.POST.get('message') or '').strip()

    if not to_number or not message_text:
        messages.error(request, 'Both WhatsApp number and message are required.')
        return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=communications")

    account_sid = getattr(settings, 'TWILIO_ACCOUNT_SID', '')
    auth_token = getattr(settings, 'TWILIO_AUTH_TOKEN', '')
    wa_from = getattr(settings, 'TWILIO_PHONE_NUMBER', '')

    status = 'LOGGED'
    error_detail = ''
    if account_sid and auth_token and wa_from:
        try:
            import requests
            resp = requests.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json",
                auth=(account_sid, auth_token),
                data={
                    'From': f"whatsapp:{wa_from}",
                    'To': f"whatsapp:{to_number}",
                    'Body': message_text,
                },
                timeout=10,
            )
            resp.raise_for_status()
            status = 'SENT'
            messages.success(request, f"WhatsApp message sent to {to_number}.")
        except Exception as exc:
            status = 'FAILED'
            error_detail = str(exc)
            messages.error(request, f"WhatsApp send failed: {exc}")
    else:
        error_detail = 'Twilio WhatsApp not configured — logged for manual WhatsApp Web dispatch.'
        messages.info(request, f"WhatsApp message logged for {to_number} (Twilio not configured; use the WhatsApp Web button to open chat).")

    WhatsAppLog.objects.create(
        policy=policy,
        sent_by=request.user,
        phone_number=to_number,
        message=message_text,
        status=status,
        error=error_detail,
    )
    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=communications")


@login_required
@require_http_methods(['POST'])
def add_dependent(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        return JsonResponse({'success': False, 'error': 'Permission denied'}, status=403)

    form = DependentForm(request.POST)
    form.fields['relationship'].required = True
    if form.is_valid():
        dependent = form.save(commit=False)
        dependent.policy = policy
        tier_info = resolve_dependent_tier(
            policy.plan,
            dependent.relationship,
            calculate_age(dependent.date_of_birth),
        )
        dependent.cover_amount = tier_info['cover_amount']
        dependent.premium_amount = tier_info['premium_amount']
        dependent.save()
        recalculate_policy_pricing(policy, save=True)
        return JsonResponse({
            'success': True,
            'id': dependent.id,
            'full_name': f"{dependent.first_name} {dependent.last_name}".strip(),
            'id_number': dependent.id_number,
            'relationship': dependent.relationship,
            'date_of_birth': dependent.date_of_birth.strftime('%Y-%m-%d') if dependent.date_of_birth else '',
        })
    return JsonResponse({'success': False, 'errors': form.errors}, status=400)


@login_required
@require_http_methods(['POST'])
def add_beneficiary(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        return JsonResponse({'success': False, 'error': 'Permission denied'}, status=403)

    form = BeneficiaryForm(request.POST, policy=policy)
    if form.is_valid():
        beneficiary = form.save(commit=False)
        beneficiary.policy = policy
        beneficiary.save()
        return JsonResponse({
            'success': True,
            'id': beneficiary.id,
            'full_name': f"{beneficiary.first_name} {beneficiary.last_name}".strip(),
            'id_number': beneficiary.id_number,
            'relationship': beneficiary.relationship_to_main_member,
            'percentage': float(beneficiary.share),
        })
    return JsonResponse({'success': False, 'errors': form.errors}, status=400)


@login_required
def delete_dependent(request, policy_id, dep_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        messages.error(request, 'You do not have permission to delete this dependent.')
        return redirect('members:find_policy')

    dependent = get_object_or_404(Dependent, id=dep_id, policy=policy)
    dependent.delete()
    recalculate_policy_pricing(policy, save=True)
    messages.success(request, 'Dependent deleted successfully.')
    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")


@login_required
def delete_beneficiary(request, policy_id, ben_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        messages.error(request, "You don't have permission to delete this beneficiary.")
        return redirect('members:find_policy')

    beneficiary = get_object_or_404(Beneficiary, id=ben_id, policy=policy)
    beneficiary.delete()
    messages.success(request, f"Beneficiary {beneficiary.first_name} {beneficiary.last_name} has been deleted.")
    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=beneficiaries")


def calculate_payment_statistics(policy):
    payments = Payment.objects.filter(policy=policy)
    completed_payments = payments.filter(status='COMPLETED')
    total_paid = completed_payments.aggregate(Sum('amount'))['amount__sum'] or 0
    avg_payment = completed_payments.aggregate(Avg('amount'))['amount__avg'] or 0

    payment_methods = (
        completed_payments.values('payment_method')
        .annotate(count=Count('payment_method'))
        .order_by('-count')
    )
    most_used_method = payment_methods[0]['payment_method'] if payment_methods else 'N/A'

    last_payment = completed_payments.order_by('-date').first()
    last_payment_date = last_payment.date.strftime('%d %b %Y') if last_payment else 'N/A'

    payment_dates = list(completed_payments.order_by('date').values_list('date', flat=True))
    longest_gap = 0
    if len(payment_dates) > 1:
        gaps = [(payment_dates[i] - payment_dates[i - 1]).days for i in range(1, len(payment_dates))]
        longest_gap = max(gaps) if gaps else 0

    monthly_payments = []
    today = timezone.now().date()
    for i in range(12, 0, -1):
        month_start = (today - relativedelta(months=i)).replace(day=1)
        month_end = (month_start + relativedelta(months=1)) - timedelta(days=1)
        month_total = (
            completed_payments.filter(date__gte=month_start, date__lte=month_end)
            .aggregate(Sum('amount'))['amount__sum']
            or 0
        )
        monthly_payments.append({
            'month': month_start.strftime('%b %Y'),
            'amount': float(month_total),
        })

    return {
        'total_paid': float(total_paid),
        'avg_payment': float(avg_payment),
        'most_used_method': most_used_method,
        'last_payment_date': last_payment_date,
        'longest_gap': longest_gap,
        'monthly_payments': monthly_payments,
    }
