import json
import re
from datetime import timedelta
from decimal import Decimal
from dateutil.relativedelta import relativedelta

from urllib.parse import quote
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Avg, Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from audit.models import AuditLog
from config.permissions import filter_by_user_scope, get_user_accessible_schemes, is_read_only_user, user_has_role
from members.communications.models import EmailLog, SMSLog, WhatsAppLog
from members.communications.sms_sender import normalize_phone_number, send_bulksms
from members.services_data_quality import get_policy_data_issues
from members.services_main_member_replacement import (
    get_replacement_candidates,
    promote_to_main_member,
)
from members.services_policy_pricing import (
    _to_money,
    calculate_age,
    get_plan_tiers,
    get_remaining_allowances,
    normalize_child_tiers,
    plan_includes_extended_members,
    recalculate_policy_pricing,
    resolve_dependent_addition,
    resolve_dependent_tier,
    validate_dependent_allowance,
    sync_missing_included_dependent_covers,
)
from payments.models import Payment, calculate_agent_commission
from schemes.models import Plan, Scheme, SchemeSubBranch
from settings_app.models import Agent
from sms_templates.models import SMSTemplate
from utils.easypay import ensure_valid_easypay_number, format_easypay_display, is_easypay_configured

from .forms import (
    AddressEditForm,
    BeneficiaryForm,
    CommunicationForm,
    DependentForm,
    NotesForm,
    PaymentOptionsEditForm,
    PersonalDetailsEditForm,
    PolicyEditForm,
    SpouseEditForm,
)
from .models import Beneficiary, Dependent, Member, Policy, PolicyNote


def _normalized_digits(raw):
    digits = re.sub(r'\D+', '', str(raw or ''))
    if digits.startswith('00'):
        digits = digits[2:]
    if digits.startswith('0') and len(digits) == 10:
        return f'27{digits[1:]}'
    if len(digits) == 9 and not digits.startswith('0'):
        return f'27{digits}'
    if digits.startswith('270') and len(digits) == 12:
        return f'27{digits[3:]}'
    return digits


def _get_scheme_phone_digits(scheme):
    if not scheme:
        return set()
    out = set()
    for raw in (getattr(scheme, 'phone', ''),):
        d = _normalized_digits(raw)
        if len(d) >= 9:
            out.add(d)
    return out


def evaluate_member_phone_verification(policy):
    """Evaluate whether the policy's main member has a verified, non-scheme phone number."""
    member = getattr(policy, 'member', None)
    phone_raw = (getattr(member, 'phone_number', '') or '').strip() if member else ''
    wa_raw = (getattr(member, 'whatsapp_number', '') or '').strip() if member else ''
    phone_digits = _normalized_digits(phone_raw)
    wa_digits = _normalized_digits(wa_raw)
    scheme_digits = _get_scheme_phone_digits(getattr(policy, 'scheme', None))

    is_missing = len(phone_digits) < 9
    matches_scheme_phone = bool(
        (phone_digits and phone_digits in scheme_digits)
        or (wa_digits and wa_digits in scheme_digits)
    )
    verified_at = getattr(member, 'phone_verified_at', None) if member else None
    verified_by = getattr(member, 'phone_verified_by', None) if member else None
    is_verified = (
        bool(verified_at or getattr(policy, 'otp_confirmed', False))
        and not is_missing
        and not matches_scheme_phone
    )
    return {
        'is_missing': is_missing,
        'matches_scheme_phone': matches_scheme_phone,
        'is_verified': is_verified,
        'needs_verification': not is_verified,
        'verified_at': verified_at,
        'verified_by': verified_by,
        'phone_number': phone_raw,
        'whatsapp_number': wa_raw,
    }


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


def _can_delete_policy(user):
    """Only Superusers and Administrators can permanently delete a policy."""
    if not getattr(user, 'is_authenticated', False):
        return False
    if user.is_superuser:
        return True
    if is_read_only_user(user):
        return False
    return user_has_role(user, 'Administrator')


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
        '{easypay_number}': policy.easypay_number or 'Currently not available',
    }
    rendered = template_text or ''
    for token, val in replacements.items():
        rendered = rendered.replace(token, str(val))
    return rendered


def _mask_bank_account(value):
    raw = str(value or '').strip()
    if not raw:
        return ''
    if len(raw) >= 4:
        return f"****{raw[-4:]}"
    return '****'


def _format_audit_value(field_name, value):
    if value is None or value == '':
        return '—'
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if hasattr(value, 'strftime'):
        return value.strftime('%Y-%m-%d')
    if field_name == 'account_number':
        masked = _mask_bank_account(value)
        return masked or '—'
    if hasattr(value, 'full_name') and hasattr(value, 'surname'):
        return f"{value.full_name} {value.surname}".strip() or '—'
    if hasattr(value, 'name') and hasattr(value, 'branch_code'):
        return value.name or '—'
    s = str(value).strip()
    return s if s else '—'


def _format_member_address(member):
    parts = [
        (getattr(member, f, '') or '').strip()
        for f in (
            'physical_address_line_1',
            'physical_address_line_2',
            'physical_address_city',
            'physical_address_postal_code',
        )
    ]
    non_empty = [p for p in parts if p]
    return ', '.join(non_empty) if non_empty else '—'


def _log_policy_amendment(
    policy, user, request, field, old_value, new_value, note_text,
    reason='', needs_follow_up=False, extra_tags='',
):
    """Record an insurer-visible policy amendment in both PolicyNote and AuditLog."""
    if note_text:
        tags = 'insurer-amendment,policy-update'
        if extra_tags:
            tags = f"{tags},{extra_tags.strip(',')}"
        PolicyNote.objects.create(
            policy=policy,
            created_by=user,
            content=note_text,
            category='underwriting',
            priority='medium',
            needs_follow_up=bool(needs_follow_up),
            tags=tags,
        )
    try:
        from audit.models import AuditLog
        AuditLog.log_update(
            policy,
            user=user,
            request=request,
            changes={
                'field': field,
                'old_value': str(old_value or ''),
                'new_value': str(new_value or ''),
                'reason': str(reason or ''),
            },
        )
    except Exception:
        pass


def _scope_policy_edit_form(form, policy, user):
    """Scope scheme, plan, and referring agent dropdowns cleanly while preserving current values."""
    accessible_schemes = (
        Scheme.objects.all()
        if (user.is_superuser or user_has_role(user, 'Administrator'))
        else get_user_accessible_schemes(user)
    )
    if policy.scheme_id:
        accessible_schemes = Scheme.objects.filter(
            Q(pk__in=accessible_schemes.values_list('pk', flat=True)) | Q(pk=policy.scheme_id)
        )
    form.fields['scheme'].queryset = accessible_schemes.order_by('name')

    if policy.scheme_id:
        plan_q = Q(scheme_id=policy.scheme_id, is_active=True)
        agent_q = Q(scheme_id=policy.scheme_id)
    else:
        plan_q = Q(scheme__in=accessible_schemes, is_active=True)
        agent_q = Q(scheme__in=accessible_schemes)
    if policy.plan_id:
        plan_q |= Q(pk=policy.plan_id)
    if policy.underwritten_by_id:
        agent_q |= Q(pk=policy.underwritten_by_id)
    form.fields['plan'].queryset = Plan.objects.filter(plan_q).distinct().order_by('name')
    form.fields['underwritten_by'].queryset = Agent.objects.filter(agent_q).distinct().order_by('full_name', 'surname')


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
    _scope_policy_edit_form(policy_form, policy, request.user)
    payment_form = PaymentOptionsEditForm(instance=policy, prefix='payment')
    communication_form = CommunicationForm(prefix='comm')
    notes_form = NotesForm(prefix='notes')
    dep_form = DependentForm(prefix='dep')
    dep_form.fields['relationship'].required = True
    spouse_form = SpouseEditForm(instance=policy.member, prefix='spouse')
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
            personal_fields = list(PersonalDetailsEditForm.Meta.fields)
            old_personal = {
                f: _format_audit_value(f, getattr(policy.member, f, None))
                for f in personal_fields
            }
            personal_form = PersonalDetailsEditForm(request.POST, instance=policy.member, prefix='personal')
            if personal_form.is_valid():
                saved_member = personal_form.save()
                scheme_digits = _get_scheme_phone_digits(policy.scheme)
                new_phone_digits = _normalized_digits(saved_member.phone_number)
                new_wa_digits = _normalized_digits(saved_member.whatsapp_number)
                phone_matches_scheme = bool(
                    (new_phone_digits and new_phone_digits in scheme_digits)
                    or (new_wa_digits and new_wa_digits in scheme_digits)
                )
                old_phone_val = old_personal.get('phone_number', '—')
                new_phone_val = _format_audit_value('phone_number', saved_member.phone_number)
                if phone_matches_scheme:
                    if saved_member.phone_verified_at:
                        Member.objects.filter(pk=saved_member.pk).update(
                            phone_verified_at=None, phone_verified_by=None
                        )
                        saved_member.phone_verified_at = None
                        saved_member.phone_verified_by = None
                    messages.warning(
                        request,
                        "This phone number matches the scheme's own office number. "
                        "Please enter the client's personal cell/WhatsApp number.",
                    )
                elif len(new_phone_digits) >= 9 and (
                    old_phone_val != new_phone_val or not saved_member.phone_verified_at
                ):
                    now_ts = timezone.now()
                    Member.objects.filter(pk=saved_member.pk).update(
                        phone_verified_at=now_ts, phone_verified_by=request.user
                    )
                    saved_member.phone_verified_at = now_ts
                    saved_member.phone_verified_by = request.user
                for f in personal_fields:
                    old_val = old_personal.get(f, '—')
                    new_val = _format_audit_value(f, getattr(saved_member, f, None))
                    if old_val != new_val:
                        _log_policy_amendment(
                            policy,
                            request.user,
                            request,
                            field=f'member_{f}',
                            old_value=old_val,
                            new_value=new_val,
                            note_text=f"Member {f.replace('_', ' ')} changed from '{old_val}' to '{new_val}'.",
                            reason='Personal details updated on Policy Detail',
                        )
                messages.success(request, 'Personal details updated successfully.')
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=personal")
            active_tab = 'personal'

        elif 'save_address' in request.POST:
            old_addr = _format_member_address(policy.member)
            address_form = AddressEditForm(request.POST, instance=policy.member, prefix='address')
            if address_form.is_valid():
                saved_member = address_form.save()
                new_addr = _format_member_address(saved_member)
                if old_addr != new_addr:
                    _log_policy_amendment(
                        policy,
                        request.user,
                        request,
                        field='member_address',
                        old_value=old_addr,
                        new_value=new_addr,
                        note_text=f"Member address updated from '{old_addr}' to '{new_addr}'.",
                        reason='Address updated on Policy Detail',
                    )
                messages.success(request, 'Address details updated successfully.')
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=address")
            active_tab = 'address'

        elif 'save_spouse' in request.POST:
            had_spouse = bool((policy.member.spouse_first_name or '').strip())
            allowance_err = validate_dependent_allowance(
                policy,
                'Spouse',
                is_update=had_spouse,
                existing_relationship='Spouse' if had_spouse else None,
            )
            if allowance_err:
                messages.error(request, allowance_err)
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")
            old_spouse_name = f"{policy.member.spouse_first_name} {policy.member.spouse_last_name}".strip()
            old_premium = policy.premium_amount or 0
            spouse_form = SpouseEditForm(request.POST, instance=policy.member, prefix='spouse')
            if spouse_form.is_valid():
                member_obj = spouse_form.save()
                pricing = recalculate_policy_pricing(policy, save=True)
                new_spouse_name = f"{member_obj.spouse_first_name} {member_obj.spouse_last_name}".strip()
                override_used = bool(getattr(spouse_form, 'override_used', False))
                if member_obj.spouse_id_number:
                    id_label = member_obj.spouse_id_number
                elif member_obj.spouse_passport_number:
                    id_label = f"Passport {member_obj.spouse_passport_number}"
                elif override_used:
                    id_label = 'No ID/passport (override)'
                else:
                    id_label = 'No ID'
                new_label = f"{new_spouse_name} ({id_label})"
                override_note = (
                    f" Override reason: {spouse_form.override_reason}. ID/passport to be obtained."
                    if override_used else ''
                )
                _log_policy_amendment(
                    policy,
                    request.user,
                    request,
                    field='spouse_updated' if had_spouse else 'spouse_added',
                    old_value=old_spouse_name if had_spouse else 'None',
                    new_value=new_label,
                    note_text=(
                        f"Spouse {'updated' if had_spouse else 'added'}: {new_label}. "
                        f"Monthly premium adjusted from R{old_premium:.2f} to R{pricing['total_premium']:.2f}."
                        f"{override_note}"
                    ),
                    reason=(
                        spouse_form.override_reason if override_used
                        else (request.POST.get('spouse_reason') or 'Spouse amendment for insurer').strip()
                    ),
                    needs_follow_up=override_used,
                    extra_tags='spouse-no-id-override' if override_used else '',
                )
                messages.success(
                    request,
                    f"Spouse {new_spouse_name} {'updated' if had_spouse else 'added'} (Monthly premium: R{pricing['total_premium']:.2f}).",
                )
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")
            err_parts = []
            for field_name, field_errs in spouse_form.errors.items():
                label = (
                    spouse_form.fields[field_name].label
                    if field_name in spouse_form.fields and spouse_form.fields[field_name].label
                    else field_name.replace('_', ' ').title()
                )
                err_text = ', '.join(str(e) for e in field_errs)
                err_parts.append(err_text if field_name == '__all__' else f"{label}: {err_text}")
            if err_parts:
                messages.error(request, 'Could not save spouse details: ' + ' | '.join(err_parts))
            active_tab = 'dependents'

        elif 'remove_spouse' in request.POST:
            old_spouse_name = f"{policy.member.spouse_first_name} {policy.member.spouse_last_name}".strip()
            if old_spouse_name:
                old_premium = policy.premium_amount or 0
                member_obj = policy.member
                member_obj.spouse_first_name = ''
                member_obj.spouse_last_name = ''
                member_obj.spouse_id_number = None
                member_obj.spouse_passport_number = None
                member_obj.spouse_date_of_birth = None
                member_obj.spouse_gender = ''
                member_obj.spouse_phone_number = ''
                member_obj.spouse_email = ''
                member_obj.save()
                pricing = recalculate_policy_pricing(policy, save=True)
                _log_policy_amendment(
                    policy,
                    request.user,
                    request,
                    field='spouse_removed',
                    old_value=old_spouse_name,
                    new_value='Removed',
                    note_text=(
                        f"Spouse removed from policy: {old_spouse_name}. "
                        f"Monthly premium adjusted from R{old_premium:.2f} to R{pricing['total_premium']:.2f}."
                    ),
                    reason='Spouse removed from policy',
                )
                messages.success(request, f"Spouse {old_spouse_name} removed.")
            return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")

        elif 'save_dependent' in request.POST or 'update_dependent' in request.POST:
            is_update = 'update_dependent' in request.POST and editing_dependent is not None
            old_dep_summary = (
                f"{editing_dependent.first_name} {editing_dependent.last_name} ({editing_dependent.relationship})"
                if is_update
                else 'None'
            )
            old_premium = policy.premium_amount or 0
            form_obj = DependentForm(
                request.POST,
                instance=editing_dependent if is_update else None,
                prefix='edit_dep' if is_update else 'dep',
            )
            form_obj.fields['relationship'].required = True
            if form_obj.is_valid():
                dep = form_obj.save(commit=False)
                dep.policy = policy
                allowance_err = validate_dependent_allowance(
                    policy,
                    dep.relationship,
                    is_update=is_update,
                    existing_relationship=editing_dependent.relationship if is_update else None,
                )
                if allowance_err:
                    messages.error(request, allowance_err)
                    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")
                if dep.relationship == 'Spouse':
                    had_spouse = bool((policy.member.spouse_first_name or '').strip())
                    if had_spouse and not is_update:
                        messages.error(
                            request,
                            'A spouse is already recorded on this policy. Use "Edit Spouse" above to update their details.',
                        )
                        return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")
                    member_obj = policy.member
                    old_spouse_label = f"{member_obj.spouse_first_name} {member_obj.spouse_last_name}".strip()
                    member_obj.spouse_first_name = dep.first_name
                    member_obj.spouse_last_name = dep.last_name
                    member_obj.spouse_id_number = (dep.id_number or '').strip() or None
                    member_obj.spouse_date_of_birth = dep.date_of_birth
                    member_obj.spouse_gender = dep.gender or member_obj.spouse_gender or ''
                    member_obj.save()
                    if is_update and editing_dependent is not None:
                        editing_dependent.delete()
                    pricing = recalculate_policy_pricing(policy, save=True)
                    id_label = (
                        member_obj.spouse_id_number
                        or (f"Passport {member_obj.spouse_passport_number}" if member_obj.spouse_passport_number else 'No ID/passport (override)')
                    )
                    missing_id = not bool(member_obj.spouse_id_number or member_obj.spouse_passport_number)
                    new_spouse_name = f"{member_obj.spouse_first_name} {member_obj.spouse_last_name}".strip()
                    _log_policy_amendment(
                        policy,
                        request.user,
                        request,
                        field='spouse_updated' if had_spouse else 'spouse_added',
                        old_value=old_spouse_label if had_spouse else old_dep_summary,
                        new_value=f"{new_spouse_name} ({id_label})",
                        note_text=(
                            f"Spouse {'updated' if had_spouse else 'added'}: {new_spouse_name} ({id_label}). "
                            f"Monthly premium adjusted from R{old_premium:.2f} to R{pricing['total_premium']:.2f}."
                            + (" Added without ID/passport; please obtain ID/passport." if missing_id else '')
                        ),
                        reason='Spouse promoted from dependents list' if is_update else 'Spouse amendment for insurer',
                        needs_follow_up=missing_id,
                        extra_tags='spouse-no-id-override' if missing_id else '',
                    )
                    messages.success(
                        request,
                        f"Spouse {new_spouse_name} saved (Cover R{pricing.get('spouse_cover', 0):,.2f}, Monthly premium: R{pricing['total_premium']:.2f}).",
                    )
                    return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")
                tier_info = resolve_dependent_addition(
                    policy,
                    dep.relationship,
                    calculate_age(dep.date_of_birth),
                    selected_tier_id=request.POST.get('tier_id'),
                    selected_cover=request.POST.get('selected_cover'),
                    is_update=is_update,
                )
                dep.relationship = tier_info['effective_relationship']
                dep.cover_amount = tier_info['cover_amount']
                dep.premium_amount = tier_info['premium_amount']
                dep.save()
                pricing = recalculate_policy_pricing(policy, save=True)
                overflow_note = (
                    " (exceeded included children limit — charged at Extended Member rate)"
                    if tier_info.get('overflowed_from_child')
                    else ""
                )
                new_dep_summary = f"{dep.first_name} {dep.last_name} ({dep.relationship}, +R{dep.premium_amount:.2f}/mo)"
                _log_policy_amendment(
                    policy,
                    request.user,
                    request,
                    field='dependent_updated' if is_update else 'dependent_added',
                    old_value=old_dep_summary,
                    new_value=new_dep_summary,
                    note_text=(
                        f"Dependent {'updated' if is_update else 'added'}: {new_dep_summary}{overflow_note}. "
                        f"Monthly premium adjusted from R{old_premium:.2f} to R{pricing['total_premium']:.2f}."
                    ),
                    reason='Life amendment for insurer schedule',
                )
                messages.success(
                    request,
                    f"Dependent {dep.first_name} {dep.last_name} {'updated' if is_update else 'added'} ({dep.relationship} — Cover R{dep.cover_amount:,.2f}){overflow_note}.",
                )
                if tier_info.get('out_of_age_range') and tier_info.get('allowed_age_range'):
                    min_a, max_a = tier_info['allowed_age_range']
                    messages.warning(
                        request,
                        f"Note: {dep.first_name}'s age is outside this plan's {dep.relationship} age range ({min_a}–{max_a} yrs), so cover resolved to R{dep.cover_amount:,.2f}. Consider Extended Family if over 21.",
                    )
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")
            err_parts = []
            for field_name, field_errs in form_obj.errors.items():
                label = form_obj.fields[field_name].label if field_name in form_obj.fields and form_obj.fields[field_name].label else field_name.replace('_', ' ').title()
                err_text = ', '.join(str(e) for e in field_errs)
                err_parts.append(err_text if field_name == '__all__' else f"{label}: {err_text}")
            err_summary = '; '.join(err_parts) if err_parts else 'Please check the highlighted fields.'
            messages.error(
                request,
                f"Could not {'update' if is_update else 'add'} dependent: {err_summary}",
            )
            if is_update:
                edit_dep_form = form_obj
            else:
                dep_form = form_obj
            active_tab = 'dependents'

        elif 'delete_dep_id' in request.POST:
            dep_to_del = get_object_or_404(Dependent, pk=request.POST.get('delete_dep_id'), policy=policy)
            dep_name = f"{dep_to_del.first_name} {dep_to_del.last_name}".strip()
            dep_rel = dep_to_del.relationship
            old_premium = policy.premium_amount or 0
            dep_to_del.delete()
            pricing = recalculate_policy_pricing(policy, save=True)
            _log_policy_amendment(
                policy,
                request.user,
                request,
                field='dependent_removed',
                old_value=f"{dep_name} ({dep_rel})",
                new_value='Removed',
                note_text=(
                    f"Dependent removed from policy: {dep_name} ({dep_rel}). "
                    f"Monthly premium adjusted from R{old_premium:.2f} to R{pricing['total_premium']:.2f}."
                ),
                reason='Dependent removed from policy',
            )
            messages.success(request, f"Dependent {dep_name} removed.")
            return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=dependents")

        elif 'save_beneficiary' in request.POST or 'update_beneficiary' in request.POST:
            is_update = 'update_beneficiary' in request.POST and editing_beneficiary is not None
            old_ben_summary = (
                f"{editing_beneficiary.first_name} {editing_beneficiary.last_name} "
                f"({editing_beneficiary.relationship_to_main_member}, {editing_beneficiary.share}%)"
                if is_update
                else 'None'
            )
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
                new_ben_summary = (
                    f"{ben.first_name} {ben.last_name} "
                    f"({ben.relationship_to_main_member}, {ben.share}%)"
                )
                _log_policy_amendment(
                    policy,
                    request.user,
                    request,
                    field='beneficiary_updated' if is_update else 'beneficiary_added',
                    old_value=old_ben_summary,
                    new_value=new_ben_summary,
                    note_text=(
                        f"Beneficiary {'updated' if is_update else 'added'}: {new_ben_summary}."
                    ),
                    reason='Beneficiary updated on Policy Detail',
                )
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
            old_ben_summary = (
                f"{ben_to_del.first_name} {ben_to_del.last_name} "
                f"({ben_to_del.relationship_to_main_member}, {ben_to_del.share}%)"
            )
            ben_to_del.delete()
            _log_policy_amendment(
                policy,
                request.user,
                request,
                field='beneficiary_removed',
                old_value=old_ben_summary,
                new_value='Removed',
                note_text=f"Beneficiary removed from policy: {old_ben_summary}.",
                reason='Beneficiary removed on Policy Detail',
            )
            messages.success(request, f"Beneficiary {ben_name} removed.")
            return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=beneficiaries")

        elif 'save_policy' in request.POST:
            old_uw_num = policy.underwriter_policy_number
            old_status = policy.status
            old_plan_id = policy.plan_id
            old_plan_name = policy.plan.name if policy.plan else 'None'
            old_premium = policy.premium_amount or 0
            old_agent_id = policy.underwritten_by_id
            old_agent_name = (
                f"{policy.underwritten_by.full_name} {policy.underwritten_by.surname}".strip()
                if policy.underwritten_by
                else 'Direct / None'
            )
            amendment_reason = (request.POST.get('amendment_reason') or '').strip()

            policy_form = PolicyEditForm(request.POST, instance=policy, prefix='policy')
            _scope_policy_edit_form(policy_form, policy, request.user)
            if policy_form.is_valid():
                updated = policy_form.save(commit=False)
                plan_changed = bool(updated.plan_id and updated.plan_id != old_plan_id)
                updated.save()

                if plan_changed:
                    for dep in updated.dependents.all():
                        tier_info = resolve_dependent_tier(
                            updated.plan,
                            dep.relationship,
                            calculate_age(dep.date_of_birth),
                        )
                        dep.cover_amount = tier_info['cover_amount']
                        dep.premium_amount = tier_info['premium_amount']
                        dep.save(update_fields=['cover_amount', 'premium_amount'])
                    recalculate_policy_pricing(updated, save=True)
                    _log_policy_amendment(
                        updated,
                        request.user,
                        request,
                        field='plan_upgrade',
                        old_value=f"{old_plan_name} (R{old_premium:.2f})",
                        new_value=f"{updated.plan.name} (R{updated.premium_amount:.2f})",
                        note_text=(
                            f"Plan amended from '{old_plan_name}' (R{old_premium:.2f}) to "
                            f"'{updated.plan.name}' (R{updated.premium_amount:.2f})."
                            + (f" Reason: {amendment_reason}" if amendment_reason else '')
                        ),
                        reason=amendment_reason or 'Plan upgraded/amended on Policy Detail',
                    )

                if updated.underwriter_policy_number != old_uw_num:
                    _log_policy_amendment(
                        updated,
                        request.user,
                        request,
                        field='underwriter_policy_number',
                        old_value=old_uw_num or '',
                        new_value=updated.underwriter_policy_number or '',
                        note_text=(
                            f"Underwriter Policy No changed from '{old_uw_num or '—'}' to "
                            f"'{updated.underwriter_policy_number or '—'}'."
                        ),
                        reason=amendment_reason,
                    )

                if updated.status != old_status:
                    _log_policy_amendment(
                        updated,
                        request.user,
                        request,
                        field='status',
                        old_value=old_status,
                        new_value=updated.status,
                        note_text=f"Policy status changed from '{old_status}' to '{updated.status}'.",
                        reason=amendment_reason,
                    )

                if updated.underwritten_by_id != old_agent_id:
                    new_ag_name = (
                        f"{updated.underwritten_by.full_name} {updated.underwritten_by.surname}".strip()
                        if updated.underwritten_by
                        else 'Direct / None'
                    )
                    _log_policy_amendment(
                        updated,
                        request.user,
                        request,
                        field='referring_agent',
                        old_value=old_agent_name,
                        new_value=new_ag_name,
                        note_text=f"Referring agent updated from '{old_agent_name}' to '{new_ag_name}'.",
                        reason=amendment_reason or 'Referring agent updated on Policy Detail',
                    )

                messages.success(request, 'Policy details updated successfully.')
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=policy")
            active_tab = 'policy'

        elif 'save_payment' in request.POST:
            payment_fields = (
                'payment_method', 'bank', 'branch_code',
                'account_holder_name', 'account_number',
                'debit_instruction_day', 'eft_agreed',
            )
            old_payment = {
                f: _format_audit_value(f, getattr(policy, f, None))
                for f in payment_fields
            }
            payment_form = PaymentOptionsEditForm(request.POST, instance=policy, prefix='payment')
            if payment_form.is_valid():
                saved_policy = payment_form.save()
                for f in payment_fields:
                    old_val = old_payment.get(f, '—')
                    new_val = _format_audit_value(f, getattr(saved_policy, f, None))
                    if old_val != new_val:
                        audit_field = 'payment_method' if f == 'payment_method' else f'payment_{f}'
                        _log_policy_amendment(
                            saved_policy,
                            request.user,
                            request,
                            field=audit_field,
                            old_value=old_val,
                            new_value=new_val,
                            note_text=f"Payment {f.replace('_', ' ')} changed from '{old_val}' to '{new_val}'.",
                            reason='Payment details updated on Policy Detail',
                        )
                messages.success(request, 'Payment details updated successfully.')
                return redirect(f"{reverse('members:policy_detail', args=[policy.id])}?tab=payment")
            active_tab = 'payment'

        elif 'save_note' in request.POST or active_tab == 'notes':
            return add_policy_note(request, policy_id)

    if active_tab == 'dependents' and policy.plan_id:
        sync_missing_included_dependent_covers(policy)

    dependents = policy.dependents.all()
    beneficiaries = policy.beneficiaries.all()
    total_beneficiary_share = sum(int(b.share or 0) for b in beneficiaries)
    notes = policy.policy_notes.select_related('created_by').all()

    payment_stats = None
    easypay_display = ''
    easypay_configured = False
    scheme_bank_details = None
    payfast_configured = False
    payfast_checkout_url = ''
    payfast_whatsapp_url = ''
    payfast_onceoff_url = ''
    payfast_onceoff_whatsapp_url = ''
    payfast_onceoff_default_amount = Decimal('0.00')
    payfast_onceoff_create_url = ''
    payfast_sandbox = False
    if active_tab == 'payment':
        from payments.services_payfast import (
            get_policy_monthly_amount,
            is_payfast_configured,
            make_payfast_checkout_token,
            make_payfast_onceoff_token,
        )

        easypay_configured = is_easypay_configured(policy.scheme)
        easypay_number = ensure_valid_easypay_number(policy, save=True)
        easypay_display = format_easypay_display(easypay_number)
        payfast_configured = is_payfast_configured()
        payfast_sandbox = bool(getattr(settings, 'PAYFAST_SANDBOX', False))
        signed_pf_token = make_payfast_checkout_token(policy)
        payfast_checkout_url = request.build_absolute_uri(
            reverse('payments:payfast_checkout', args=[signed_pf_token])
        )
        wa_digits = normalize_phone_number(
            policy.member.whatsapp_number or policy.member.phone_number or ''
        ).lstrip('+')
        wa_msg = (
            f"Hi {policy.member.first_name}, please authorize your monthly funeral cover card payment "
            f"(Policy {policy.membership_number or policy.policy_number}, R{policy.premium_amount or 0:.2f}/mo) "
            f"via our secure PayFast link: {payfast_checkout_url}"
        )
        payfast_whatsapp_url = f"https://wa.me/{wa_digits}?text={quote(wa_msg)}" if wa_digits else ''

        payfast_onceoff_create_url = reverse('payments:payfast_create_onceoff_link', args=[policy.pk])
        payfast_onceoff_default_amount = get_policy_monthly_amount(policy)
        if payfast_onceoff_default_amount >= Decimal('5.00'):
            onceoff_token = make_payfast_onceoff_token(policy, amount=payfast_onceoff_default_amount)
            payfast_onceoff_url = request.build_absolute_uri(
                reverse('payments:payfast_onceoff_checkout', args=[onceoff_token])
            )
            policy_ref = policy.membership_number or policy.policy_number or f'POL-{policy.pk}'
            onceoff_wa_msg = (
                f"Hi {policy.member.first_name}, please use this secure PayFast link to make your "
                f"once-off payment of R{payfast_onceoff_default_amount:.2f} for policy {policy_ref} "
                f"(Instant EFT, Capitec Pay, Card, SnapScan or Zapper): {payfast_onceoff_url}"
            )
            payfast_onceoff_whatsapp_url = f"https://wa.me/{wa_digits}?text={quote(onceoff_wa_msg)}" if wa_digits else ''
        scheme = getattr(policy, 'scheme', None)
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
    can_delete_policy = _can_delete_policy(request.user)
    policy_delete_meta = None
    if can_delete_policy and active_tab == 'policy':
        claims_qs = policy.claims.all()
        policy_delete_meta = {
            'confirm_code': policy.membership_number or policy.policy_number or f'POL-{policy.pk}',
            'payments_count': policy.payments.count(),
            'dependents_count': policy.dependents.count(),
            'beneficiaries_count': policy.beneficiaries.count(),
            'notes_count': policy.policy_notes.count(),
            'claims_count': claims_qs.count(),
            'has_settled_claims': claims_qs.filter(status__in=['approved', 'paid']).exists(),
            'member_other_policies_count': policy.member.policies.exclude(pk=policy.pk).count(),
            'has_active_payfast': bool(policy.payfast_token and policy.payfast_status in ('ACTIVE', 'PAUSED')),
        }

    referring_agent = policy.underwritten_by
    referring_agent_commission = calculate_agent_commission(policy)
    if referring_agent:
        if referring_agent.commission_rand_value is not None:
            referring_agent_rule = f"R{referring_agent.commission_rand_value:.2f} fixed / policy"
        elif referring_agent.commission_percentage is not None:
            referring_agent_rule = f"{referring_agent.commission_percentage:g}% of retail premium"
        elif policy.plan and policy.plan.agent_commission:
            referring_agent_rule = f"R{policy.plan.agent_commission:.2f} (Plan default)"
        else:
            referring_agent_rule = "R0.00"
    else:
        referring_agent_rule = "—"

    dependent_tiers_json = '[]'
    if active_tab == 'dependents' and policy.plan_id:
        main_cov = _to_money(getattr(policy.plan, 'main_cover', 0) or 0)
        main_uw_cov = getattr(policy.plan, 'main_uw_cover', None)
        all_plan_tiers = get_plan_tiers(policy.plan)
        raw_child_tiers = [t for t in all_plan_tiers if t['canonical_role'] == 'Child']
        normalized_child = normalize_child_tiers(raw_child_tiers, main_cov, main_uw_cov)
        other_tiers = [
            t for t in all_plan_tiers
            if t['canonical_role'] != 'Child'
            and (t['canonical_role'] != 'Extended Family' or main_cov <= 0 or t['cover_decimal'] <= main_cov)
        ]
        if (
            main_cov > 0
            and not any(t['canonical_role'] == 'Extended Family' for t in other_tiers)
            and plan_includes_extended_members(policy.plan)
        ):
            ext_min_age = int(getattr(policy.plan, 'dependent_min_age', 0) or 0)
            ext_max_age = int(getattr(policy.plan, 'dependent_max_age', 99) or 99) or 99
            other_tiers.append({
                'id': None,
                'user_type': 'Extended',
                'canonical_role': 'Extended Family',
                'age_from': ext_min_age,
                'age_to': ext_max_age,
                'cover': float(main_cov),
                'premium': 0.0,
            })
        dep_tiers = [
            {
                'id': t.get('id'),
                'user_type': t['user_type'],
                'canonical_role': t['canonical_role'],
                'age_from': t['age_from'],
                'age_to': t['age_to'],
                'cover': t['cover'],
                'premium': t['premium'],
            }
            for t in (normalized_child + other_tiers)
        ]
        dependent_tiers_json = json.dumps(dep_tiers)

    spouse_present = bool((policy.member.spouse_first_name or '').strip())
    policy_pricing = recalculate_policy_pricing(policy, save=False)
    spouse_cover = policy_pricing.get('spouse_cover', Decimal('0.00'))
    spouse_extra_premium = policy_pricing.get('spouse_extra_premium', Decimal('0.00'))
    covered_dependents_count = len(dependents) + (1 if spouse_present else 0)

    scheme_sub_branches = (
        list(
            SchemeSubBranch.objects.filter(scheme=policy.scheme, is_active=True)
            .order_by('name')
            .values_list('name', flat=True)
        )
        if policy.scheme_id
        else []
    )
    if policy.member_branch and policy.member_branch not in scheme_sub_branches:
        scheme_sub_branches_options = list(scheme_sub_branches) + [policy.member_branch]
    else:
        scheme_sub_branches_options = scheme_sub_branches

    policy_data_issues = get_policy_data_issues(policy, dependents=dependents)
    policy_issue_tabs = {item['tab'] for item in policy_data_issues}
    policy_has_error_issues = any(item['severity'] == 'error' for item in policy_data_issues)

    replacement_candidates = get_replacement_candidates(policy)
    eligible_replacement_count = sum(1 for c in replacement_candidates if c['is_eligible'])
    preselect_promote = (request.GET.get('promote') or '').strip()
    if not preselect_promote:
        first_eligible = next((c['key'] for c in replacement_candidates if c['is_eligible']), '')
        preselect_promote = first_eligible
    replacement_plan_options = (
        list(
            Plan.objects.filter(
                scheme=policy.scheme,
                is_master_template=False,
                is_active=True,
            ).order_by('name')
        )
        if active_tab == 'policy' and policy.scheme_id
        else []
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
        'spouse_form': spouse_form,
        'ben_form': ben_form,
        'editing_dependent': editing_dependent,
        'edit_dep_form': edit_dep_form,
        'editing_beneficiary': editing_beneficiary,
        'edit_ben_form': edit_ben_form,
        'dependent_tiers_json': dependent_tiers_json,
        'editing_dependent_cover': float(editing_dependent.cover_amount) if editing_dependent and editing_dependent.cover_amount is not None else '',
        'plan_allowances': get_remaining_allowances(policy),
        'scheme_sub_branches': scheme_sub_branches_options,
        'policy_data_issues': policy_data_issues,
        'policy_issue_tabs': policy_issue_tabs,
        'policy_has_error_issues': policy_has_error_issues,
        'replacement_candidates': replacement_candidates,
        'eligible_replacement_count': eligible_replacement_count,
        'preselect_promote': preselect_promote,
        'replacement_plan_options': replacement_plan_options,
        'phone_verification': evaluate_member_phone_verification(policy),
        'referring_agent_commission': referring_agent_commission,
        'referring_agent_rule': referring_agent_rule,
        'total_beneficiary_share': total_beneficiary_share,
        'default_from_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@legacyadmin.co.za'),
        'notes': notes,
        'comms_logs': comms_logs,
        'sms_templates': rendered_sms_templates,
        'payment_stats': payment_stats,
        'easypay_display': easypay_display,
        'easypay_configured': easypay_configured,
        'scheme_bank_details': scheme_bank_details,
        'payfast_configured': payfast_configured,
        'payfast_checkout_url': payfast_checkout_url,
        'payfast_whatsapp_url': payfast_whatsapp_url,
        'payfast_onceoff_url': payfast_onceoff_url,
        'payfast_onceoff_whatsapp_url': payfast_onceoff_whatsapp_url,
        'payfast_onceoff_default_amount': payfast_onceoff_default_amount,
        'payfast_onceoff_create_url': payfast_onceoff_create_url,
        'payfast_sandbox': payfast_sandbox,
        'dependents': dependents,
        'spouse_present': spouse_present,
        'spouse_cover': spouse_cover,
        'spouse_extra_premium': spouse_extra_premium,
        'covered_dependents_count': covered_dependents_count,
        'beneficiaries': beneficiaries,
        'can_edit_policy': can_edit,
        'can_delete_policy': can_delete_policy,
        'policy_delete_meta': policy_delete_meta,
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

    if policy.status not in ('lapsed', 'cancelled', 'grace', 'draft'):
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
def promote_to_main_member_view(request, policy_id):
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to replace the main member on this policy.')

    policy_tab_url = f"{reverse('members:policy_detail', args=[policy.id])}?tab=policy"
    candidate_key = (request.POST.get('candidate_key') or '').strip()
    reason = (request.POST.get('replacement_reason') or '').strip()
    new_phone_number = (request.POST.get('new_phone_number') or '').strip()
    new_email = (request.POST.get('new_email') or '').strip()
    new_plan_id = (request.POST.get('new_plan_id') or '').strip()
    keep_surviving_spouse = request.POST.get('keep_surviving_spouse') == '1'

    if not reason:
        messages.error(request, 'Please provide a reason or death reference before promoting a main member.')
        return redirect(f"{policy_tab_url}#replace-main-member")

    new_plan = None
    if new_plan_id:
        new_plan = Plan.objects.filter(
            pk=new_plan_id,
            scheme_id=policy.scheme_id,
            is_master_template=False,
        ).first()
        if new_plan is None:
            messages.error(request, 'Selected plan was not found on this scheme.')
            return redirect(f"{policy_tab_url}#replace-main-member")

    try:
        result = promote_to_main_member(
            policy,
            candidate_key=candidate_key,
            user=request.user,
            request=request,
            reason=reason,
            phone_number=new_phone_number,
            email=new_email,
            new_plan=new_plan,
            keep_surviving_spouse_as_dependent=keep_surviving_spouse,
        )
    except ValidationError as exc:
        err_msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        messages.error(request, err_msg)
        return redirect(f"{policy_tab_url}#replace-main-member")

    messages.success(
        request,
        f"Main member updated: {result['old_name']} -> {result['new_name']} "
        f"(promoted from {result['source_role']}). Monthly premium: R{result['new_premium']:.2f}.",
    )
    if result.get('age_band_warning'):
        messages.warning(request, result['age_band_warning'])
    return redirect(policy_tab_url)


@login_required
@require_http_methods(['POST'])
def delete_policy(request, policy_id):
    """Permanently delete a policy (Superuser / Administrator only), with PayFast cleanup and audit log."""
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_delete_policy(request.user):
        raise PermissionDenied('Only Superusers and Administrators can permanently delete policies.')

    reason = (request.POST.get('delete_reason') or '').strip()
    typed_confirm = (request.POST.get('confirm_policy_number') or '').strip()
    valid_codes = {
        str(code).strip().upper()
        for code in (policy.membership_number, policy.policy_number, f'POL-{policy.pk}')
        if code and str(code).strip()
    }
    policy_tab_url = f"{reverse('members:policy_detail', args=[policy.id])}?tab=policy"

    if not reason:
        messages.error(request, 'Please provide a reason for permanently deleting this policy.')
        return redirect(policy_tab_url)

    if typed_confirm.upper() not in valid_codes:
        expected_code = policy.membership_number or policy.policy_number or f'POL-{policy.pk}'
        messages.error(
            request,
            f"Confirmation policy number did not match. Please type {expected_code} to confirm deletion.",
        )
        return redirect(policy_tab_url)

    if policy.claims.filter(status__in=['approved', 'paid']).exists():
        messages.error(
            request,
            'Policies with approved or paid claims cannot be permanently deleted. Cancel the policy instead.',
        )
        return redirect(policy_tab_url)

    if policy.payfast_token and policy.payfast_status in ('ACTIVE', 'PAUSED'):
        try:
            from payments.services_payfast import cancel_payfast_subscription
            ok, pf_msg = cancel_payfast_subscription(policy)
            if not ok:
                messages.warning(
                    request,
                    f"Could not auto-cancel PayFast subscription ({pf_msg}). Please verify cancellation in your PayFast Dashboard.",
                )
        except Exception as exc:
            messages.warning(
                request,
                f"Could not auto-cancel PayFast subscription ({exc}). Please verify cancellation in your PayFast Dashboard.",
            )

    policy_ref = policy.membership_number or policy.policy_number or f'POL-{policy.pk}'
    member = policy.member
    member_name = member.full_name if member else ''
    payments_count = policy.payments.count()
    dependents_count = policy.dependents.count()
    beneficiaries_count = policy.beneficiaries.count()
    notes_count = policy.policy_notes.count()
    claims_count = policy.claims.count()

    delete_claims = claims_count > 0 and request.POST.get('delete_claims') == '1'
    wants_delete_member = request.POST.get('delete_orphan_member') == '1'
    will_delete_member = False
    if wants_delete_member and member:
        other_policies_exist = member.policies.exclude(pk=policy.pk).exists()
        remaining_claims_exist = (
            member.claims.exclude(policy=policy).exists()
            if delete_claims
            else member.claims.exists()
        )
        will_delete_member = (not other_policies_exist) and (not remaining_claims_exist)

    for file_field in (policy.document, policy.qr_code, policy.barcode):
        try:
            if file_field and file_field.name:
                file_field.delete(save=False)
        except Exception:
            pass

    deleted_member = False
    with transaction.atomic():
        try:
            AuditLog._log(
                policy,
                AuditLog.ACTION_DELETE,
                user=request.user,
                request=request,
                changes={
                    'policy_number': policy_ref,
                    'member_name': member_name,
                    'scheme': policy.scheme.name if policy.scheme_id else '',
                    'plan': policy.plan.name if policy.plan_id else '',
                    'reason': reason,
                    'payments_deleted': payments_count,
                    'dependents_deleted': dependents_count,
                    'beneficiaries_deleted': beneficiaries_count,
                    'notes_deleted': notes_count,
                    'claims_deleted': claims_count if delete_claims else 0,
                    'deleted_member': will_delete_member,
                },
            )
        except Exception:
            pass

        if delete_claims:
            policy.claims.all().delete()
        policy.delete()

        if wants_delete_member and member and not member.policies.exists() and not member.claims.exists():
            member.delete()
            deleted_member = True

    msg = f"Policy {policy_ref} ({member_name}) was permanently deleted."
    if deleted_member:
        msg += " Orphan test member record was also removed."
    messages.success(request, msg)
    return redirect(reverse('members:find_policy'))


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
        allowance_err = validate_dependent_allowance(policy, dependent.relationship)
        if allowance_err:
            return JsonResponse({'success': False, 'error': allowance_err}, status=400)
        tier_info = resolve_dependent_addition(
            policy,
            dependent.relationship,
            calculate_age(dependent.date_of_birth),
            selected_tier_id=request.POST.get('tier_id'),
            selected_cover=request.POST.get('selected_cover'),
        )
        dependent.relationship = tier_info['effective_relationship']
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
            'overflowed_from_child': bool(tier_info.get('overflowed_from_child')),
            'cover_amount': float(dependent.cover_amount),
            'premium_amount': float(dependent.premium_amount),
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


@login_required
@require_http_methods(['POST'])
def verify_member_phone(request, policy_id):
    """Confirm or update a policyholder's contact number without sending any OTP."""
    policy = _get_scoped_policy_or_none(request, policy_id)
    if policy is None or not _can_mutate_policy(request.user):
        raise PermissionDenied('You do not have permission to update contact numbers for this policy.')

    member = policy.member
    action = (request.POST.get('action') or 'update').strip().lower()
    if action == 'confirm':
        new_phone = (member.phone_number or '').strip()
        new_wa = (member.whatsapp_number or '').strip()
    else:
        new_phone = (request.POST.get('phone_number') or '').strip()
        new_wa = (request.POST.get('whatsapp_number') or '').strip()

    phone_digits = _normalized_digits(new_phone)
    wa_digits = _normalized_digits(new_wa)
    scheme_digits = _get_scheme_phone_digits(policy.scheme)

    if len(phone_digits) < 9:
        messages.error(request, "Please enter a valid client cellphone number (at least 9 digits).")
        return redirect(reverse('members:policy_detail', args=[policy.id]))

    if phone_digits in scheme_digits or (wa_digits and wa_digits in scheme_digits):
        messages.error(
            request,
            "Please enter the client's own contact number — do not use the scheme's office number.",
        )
        return redirect(reverse('members:policy_detail', args=[policy.id]))

    old_phone = (member.phone_number or '').strip()
    old_wa = (member.whatsapp_number or '').strip()
    now_ts = timezone.now()

    member.phone_number = new_phone
    member.whatsapp_number = new_wa
    member.phone_verified_at = now_ts
    member.phone_verified_by = request.user
    member.save(update_fields=['phone_number', 'whatsapp_number', 'phone_verified_at', 'phone_verified_by'])

    if old_phone != new_phone:
        _log_policy_amendment(
            policy,
            request.user,
            request,
            field='member_phone_number',
            old_value=old_phone or '—',
            new_value=new_phone,
            note_text=f"Client phone verified and updated from '{old_phone or '—'}' to '{new_phone}'.",
            reason='Contact number verified on Policy Detail',
        )
    if old_wa != new_wa:
        _log_policy_amendment(
            policy,
            request.user,
            request,
            field='member_whatsapp_number',
            old_value=old_wa or '—',
            new_value=new_wa or '—',
            note_text=f"Client WhatsApp verified and updated from '{old_wa or '—'}' to '{new_wa or '—'}'.",
            reason='Contact number verified on Policy Detail',
        )
    if old_phone == new_phone and old_wa == new_wa:
        PolicyNote.objects.create(
            policy=policy,
            created_by=request.user,
            category='servicing',
            content=f"Client contact number ({new_phone}) confirmed as accurate (no OTP sent).",
        )

    messages.success(request, f"Client contact number verified ({new_phone}). No OTP was sent.")
    next_url = (request.POST.get('next') or '').strip()
    if next_url.startswith('/'):
        return redirect(next_url)
    return redirect(reverse('members:policy_detail', args=[policy.id]))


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
    current_month_start = timezone.localdate().replace(day=1)
    for i in range(11, -1, -1):
        month_start = current_month_start - relativedelta(months=i)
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
