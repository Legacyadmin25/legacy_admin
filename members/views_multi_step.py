import json
import logging
from datetime import timedelta
from dateutil.relativedelta import relativedelta
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.mail import EmailMultiAlternatives, send_mail
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from django.views.decorators.http import require_POST
from django.views.generic import ListView

from branches.models import Bank
from config.permissions import filter_by_user_scope, get_user_schemes, is_read_only_user, user_has_role
from legacyadmin.security import check_rate_limit, get_client_ip, is_honeypot_tripped
from schemes.models import Plan, Scheme, SchemeSubBranch
from settings_app.models import Agent
from utils.easypay import ensure_valid_easypay_number, is_easypay_configured

from .communications.sms_sender import normalize_phone_number, send_otp_sms
from .forms import (
    BeneficiaryForm,
    DependentForm,
    OTPConfirmForm,
    PaymentOptionsForm,
    PersonalDetailsForm,
    PolicyDetailsForm,
    PolicySummaryForm,
    SpouseInfoForm,
)
from .models import Beneficiary, Dependent, Member, OtpVerification, Policy, PolicyNote
from .views_policy_detail import _get_scheme_phone_digits, _normalized_digits


def _resolve_capture_scheme_phone_digits(request, policy, public_context):
    """Collect normalized office phone digits for the active capture scheme(s)."""
    scheme_id = (public_context or {}).get('scheme_id')
    if scheme_id:
        scheme = Scheme.objects.filter(pk=scheme_id).first()
        return _get_scheme_phone_digits(scheme)
    if policy and policy.scheme_id:
        return _get_scheme_phone_digits(policy.scheme)
    if request.user.is_authenticated and not request.user.is_superuser:
        digits = set()
        for scheme in get_user_schemes(request.user).filter(active=True):
            digits.update(_get_scheme_phone_digits(scheme))
        return digits
    return set()
from .multi_step_utils import get_or_create_policy, validate_policy_step
from .services_policy_pricing import (
    _to_money,
    build_statutory_child_tier_specs,
    calculate_age,
    get_plan_retail_base_premium,
    get_plan_tiers,
    get_remaining_allowances,
    normalize_child_tiers,
    recalculate_policy_pricing,
    resolve_dependent_addition,
    resolve_dependent_tier,
)
from .services_policy_search import search_policies
from .utils.pdf_generator import generate_and_save_policy_document

logger = logging.getLogger(__name__)


def _get_public_enrollment_context(request):
    scheme_id = request.session.get('enrollment_scheme_id')
    agent_id = request.session.get('enrollment_agent_id')
    token = request.session.get('enrollment_token')
    return {
        'is_public_enrollment': bool(token and scheme_id),
        'scheme_id': scheme_id,
        'agent_id': agent_id,
    }


def _should_bypass_otp_for_request(request, policy) -> bool:
    """Bypass Step 7 OTP only for authenticated staff policy captures (never public/DIY enrollment)
    when the policy's scheme has bypass_otp enabled."""
    if not getattr(request.user, 'is_authenticated', False):
        return False
    public_ctx = _get_public_enrollment_context(request)
    if public_ctx['is_public_enrollment']:
        return False
    scheme = policy.scheme if (policy and policy.scheme_id) else None
    if not scheme and policy and policy.plan_id and getattr(policy.plan, 'scheme_id', None):
        scheme = policy.plan.scheme
    return bool(scheme and scheme.bypass_otp)


def _apply_public_link_context(policy, public_context):
    changed = False

    if public_context['scheme_id'] and policy.scheme_id != public_context['scheme_id']:
        policy.scheme_id = public_context['scheme_id']
        changed = True

    if public_context['agent_id'] and policy.underwritten_by_id != public_context['agent_id']:
        policy.underwritten_by_id = public_context['agent_id']
        changed = True

    return changed


def _mask_phone_number(phone_number):
    digits = ''.join(ch for ch in str(phone_number or '') if ch.isdigit())
    if len(digits) <= 4:
        return str(phone_number or '')
    return digits[-4:]


def _otp_has_expired(otp_verification):
    if not otp_verification.sent_at:
        return True
    return timezone.now() - otp_verification.sent_at > timedelta(minutes=15)


def _send_policy_otp(policy, otp_verification):
    """Generate a new OTP, send via Meta WhatsApp Cloud API (if configured),
    falling back to SMS and then email.
    Returns (success: bool, delivery_log, otp_code: str).
    """
    otp_code = otp_verification.generate_new_code()
    scheme_name = policy.scheme.name if policy.scheme_id else None
    plan_name = policy.plan.name if policy.plan_id else None

    # 1. Try Meta WhatsApp Cloud API (Authentication template `otp_verify`) when enabled
    try:
        from whatsapp_gateway.services import is_whatsapp_configured, send_otp as send_whatsapp_otp

        if is_whatsapp_configured():
            wa_phone = (policy.member.whatsapp_number or policy.member.phone_number or '').strip()
            if wa_phone:
                wa_log = send_whatsapp_otp(
                    wa_phone,
                    otp_code,
                    policy=policy,
                    scheme_name=scheme_name or '',
                )
                if wa_log.status == 'sent':
                    return True, wa_log, otp_code
    except Exception:
        pass

    # 2. Fallback to existing SMS + Email delivery
    sms_log = send_otp_sms(
        policy.member.phone_number,
        otp_code,
        scheme_name=scheme_name,
        plan_name=plan_name,
        premium_amount=policy.premium_amount,
        policy=policy,
        scheme=policy.scheme if policy.scheme_id else None,
    )

    if sms_log.status.upper() in ('SENT', 'TEST'):
        return True, sms_log, otp_code

    member = policy.member
    if member.email:
        try:
            product_line = f' ({plan_name})' if plan_name else ''
            scheme_line = f' with {scheme_name}' if scheme_name else ''
            send_mail(
                subject='Confirm Funeral Policy Application - OTP Code',
                message=(
                    f'Please confirm you are taking a funeral product{product_line}{scheme_line}.\n'
                    f'Your verification OTP is: {otp_code}\n'
                    f'This code is valid for 15 minutes. Do not share this code.'
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[member.email],
                fail_silently=False,
            )
            sms_log.detail = f'SMS failed; OTP sent via email to {member.email}'
            sms_log.save(update_fields=['detail'])
            return True, sms_log, otp_code
        except Exception as email_err:
            sms_log.detail = f'{sms_log.detail}; email fallback failed: {email_err}'
            sms_log.save(update_fields=['detail'])

    return False, sms_log, otp_code


def _build_scheme_initials(name: str, default: str = 'LC') -> str:
    words = [w for w in (name or '').strip().split() if w]
    if not words:
        return default
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def _base_wizard_context(request, policy, step):
    public_ctx = _get_public_enrollment_context(request)
    is_public_mode = bool(public_ctx['is_public_enrollment'] or not request.user.is_authenticated)

    scheme_obj = policy.scheme if (policy and policy.scheme_id) else None
    if not scheme_obj and public_ctx['scheme_id']:
        scheme_obj = Scheme.objects.filter(pk=public_ctx['scheme_id']).first()
    scheme_name = scheme_obj.name if scheme_obj else ''

    agent_obj = policy.underwritten_by if (policy and policy.underwritten_by_id) else None
    if not agent_obj and public_ctx['agent_id']:
        agent_obj = Agent.objects.filter(pk=public_ctx['agent_id']).first()
    agent_name = f"{agent_obj.full_name} {agent_obj.surname}".strip() if agent_obj else ''

    pricing = recalculate_policy_pricing(policy, save=False)
    allowances = get_remaining_allowances(policy) if policy and policy.plan_id else {
        'spouses_allowed': 0,
        'children_allowed': 0,
        'extended_allowed': 0,
        'spouse_present': False,
        'children_count': 0,
        'extended_count': 0,
        'children_remaining': 0,
        'extended_remaining': 0,
        'spouse_counts_as_extended': False,
    }

    return {
        'base_template': 'members/base_public_wizard.html' if is_public_mode else 'base.html',
        'step': step,
        'steps': range(1, 10),
        'policy': policy,
        'member': policy.member if policy else None,
        'pricing': pricing,
        'allowances': allowances,
        'otp_bypassed': _should_bypass_otp_for_request(request, policy),
        'public_enrollment': {
            'is_public': is_public_mode,
            'scheme': scheme_obj,
            'scheme_name': scheme_name,
            'scheme_initials': _build_scheme_initials(scheme_name),
            'agent_name': agent_name,
        },
    }


# ─── Step 1: Personal Details ─────────────────────────────────────────────────

def step1_personal(request):
    """Step 1: Collect personal details and create or update the draft member & policy."""
    if request.user.is_authenticated and request.GET.get('mode') == 'staff':
        for key in ('enrollment_token', 'enrollment_scheme_id', 'enrollment_branch_id', 'enrollment_agent_id', 'policy_id'):
            request.session.pop(key, None)

    policy = get_or_create_policy(request)
    public_context = _get_public_enrollment_context(request)
    member = policy.member if policy else None

    if request.method == 'POST':
        if not request.user.is_authenticated:
            if is_honeypot_tripped(request):
                logger.warning('Honeypot tripped on public step1_personal from IP %s', get_client_ip(request))
                return HttpResponse('Invalid submission.', status=400)
            allowed, _, retry_after = check_rate_limit(
                'public_step1',
                get_client_ip(request),
                int(getattr(settings, 'PUBLIC_SIGNUP_RATE_LIMIT', 15)),
                900,
            )
            if not allowed:
                resp = HttpResponse(
                    'Too many application attempts from your network. Please wait a few minutes and try again.',
                    status=429,
                )
                resp['Retry-After'] = str(retry_after)
                return resp

        post_data = request.POST.copy()
        if not (post_data.get('physical_address_line_1') or '').strip() and (post_data.get('street_address') or '').strip():
            post_data['physical_address_line_1'] = post_data.get('street_address', '').strip()
        if not (post_data.get('physical_address_line_2') or '').strip() and (post_data.get('province') or '').strip():
            post_data['physical_address_line_2'] = post_data.get('province', '').strip()
        if not (post_data.get('physical_address_city') or '').strip() and (post_data.get('city') or '').strip():
            post_data['physical_address_city'] = post_data.get('city', '').strip()
        if not (post_data.get('physical_address_postal_code') or '').strip() and (post_data.get('postal_code') or '').strip():
            post_data['physical_address_postal_code'] = post_data.get('postal_code', '').strip()

        form = PersonalDetailsForm(post_data, instance=member)
        scheme_phone_digits = _resolve_capture_scheme_phone_digits(request, policy, public_context)
        if form.is_valid():
            phone_digits = _normalized_digits(form.cleaned_data.get('phone_number'))
            wa_digits = _normalized_digits(form.cleaned_data.get('whatsapp_number'))
            if phone_digits and phone_digits in scheme_phone_digits:
                form.add_error(
                    'phone_number',
                    "Please enter the client's own cell number — do not use the scheme's office number.",
                )
            if wa_digits and wa_digits in scheme_phone_digits:
                form.add_error(
                    'whatsapp_number',
                    "Please enter the client's own WhatsApp number — do not use the scheme's office number.",
                )

        if form.is_valid():
            member = form.save(commit=False)
            member.save()

            if not policy or not policy.member:
                policy = get_or_create_policy(request, member.id)
            elif policy.member != member:
                policy.member = member

            if policy:
                _apply_public_link_context(policy, public_context)
                policy.save()
                request.session['policy_id'] = policy.id
                return redirect('members:step2_policy_details', pk=policy.pk)
    else:
        scheme_phone_digits = _resolve_capture_scheme_phone_digits(request, policy, public_context)
        initial_data = {}
        if member:
            initial_data = {
                'title': member.title,
                'first_name': member.first_name,
                'last_name': member.last_name,
                'id_number': member.id_number,
                'passport_number': member.passport_number,
                'gender': member.gender,
                'date_of_birth': member.date_of_birth,
                'phone_number': member.phone_number,
                'whatsapp_number': member.whatsapp_number,
                'email': member.email,
                'marital_status': member.marital_status,
                'physical_address_line_1': member.physical_address_line_1,
                'physical_address_line_2': member.physical_address_line_2,
                'physical_address_city': member.physical_address_city,
                'physical_address_postal_code': member.physical_address_postal_code,
                'nationality': member.nationality,
                'country_of_birth': member.country_of_birth,
                'country_of_residence': member.country_of_residence,
            }
        form = PersonalDetailsForm(initial=initial_data, instance=member)

    context = _base_wizard_context(request, policy, 1)
    context['form'] = form
    context['scheme_phone_digits_json'] = json.dumps(sorted(scheme_phone_digits))
    return render(request, 'members/step1_personal_address.html', context)


# ─── Step 2: Policy Details ──────────────────────────────────────────────────

@validate_policy_step
def step2_policy_details(request, policy):
    """Step 2: Select an age-eligible plan, lock retail base rate, and advance."""
    public_context = _get_public_enrollment_context(request)
    if _apply_public_link_context(policy, public_context):
        policy.save()

    age = calculate_age(policy.member.date_of_birth)
    if age is None:
        messages.error(request, 'Main member date of birth is required before selecting a plan.')
        return redirect('members:step1_personal')

    age_filtered_plans = Plan.objects.filter(
        is_active=True,
        is_master_template=False,
        main_age_from__lte=age,
        main_age_to__gte=age,
    )

    if public_context['is_public_enrollment']:
        schemes_qs = Scheme.objects.filter(pk=public_context['scheme_id'], active=True)
        plans_qs = age_filtered_plans.filter(
            scheme_id=public_context['scheme_id'],
            is_diy_visible=True,
        )
    elif not request.user.is_authenticated:
        schemes_qs = Scheme.objects.none()
        plans_qs = Plan.objects.none()
    elif request.user.is_superuser or user_has_role(request.user, 'Administrator'):
        schemes_qs = Scheme.objects.filter(active=True)
        plans_qs = age_filtered_plans.filter(scheme__in=schemes_qs)
    else:
        schemes_qs = get_user_schemes(request.user).filter(active=True)
        plans_qs = age_filtered_plans.filter(scheme__in=schemes_qs)

    plans_qs = plans_qs.select_related('scheme', 'master_plan').order_by('scheme__name', 'name')

    if request.method == 'POST':
        if 'back' in request.POST:
            return redirect('members:step1_personal')

        form = PolicyDetailsForm(request.POST, instance=policy, user=request.user)
        form.fields['scheme'].queryset = schemes_qs
        form.fields['plan'].queryset = plans_qs
        form.fields['plan'].required = True

        if form.is_valid():
            selected_plan = form.cleaned_data.get('plan')
            raw_posted_scheme = (request.POST.get('scheme') or '').strip()
            posted_scheme_id = int(raw_posted_scheme) if raw_posted_scheme.isdigit() else None
            if not selected_plan:
                form.add_error('plan', 'Please select a plan to continue.')
            elif posted_scheme_id is not None and selected_plan.scheme_id != posted_scheme_id:
                form.add_error('plan', 'Selected plan does not belong to the chosen scheme.')
            else:
                policy = form.save(commit=False)
                policy.plan = selected_plan
                policy.scheme = selected_plan.scheme
                _apply_public_link_context(policy, public_context)

                start = policy.start_date or timezone.now().date()
                policy.start_date = start
                first_next_month = (start.replace(day=1) + timedelta(days=32)).replace(day=1)
                waiting_months = int(selected_plan.waiting_period or 0)
                policy.inception_date = first_next_month
                policy.cover_date = first_next_month + relativedelta(months=waiting_months)

                policy.save()
                recalculate_policy_pricing(policy, save=True)

                scheme_digits = _get_scheme_phone_digits(policy.scheme)
                if scheme_digits and policy.member_id:
                    mem_phone_d = _normalized_digits(policy.member.phone_number)
                    mem_wa_d = _normalized_digits(policy.member.whatsapp_number)
                    if (mem_phone_d and mem_phone_d in scheme_digits) or (mem_wa_d and mem_wa_d in scheme_digits):
                        messages.warning(
                            request,
                            "Warning: this client's saved contact number matches the scheme's own office number. "
                            "Please update it to the client's personal cell/WhatsApp number.",
                        )

                if int(selected_plan.spouses_allowed or 0) == 0:
                    return redirect('members:step4_children_info', pk=policy.pk)
                return redirect('members:step3_spouse_info', pk=policy.pk)
    else:
        initial_data = {
            'scheme': policy.scheme,
            'plan': policy.plan,
            'member_branch': policy.member_branch,
            'start_date': policy.start_date or timezone.now().date(),
            'inception_date': policy.inception_date,
            'cover_date': policy.cover_date,
            'underwritten_by': policy.underwritten_by,
            'premium_amount': policy.premium_amount,
            'cover_amount': policy.cover_amount,
        }
        form = PolicyDetailsForm(initial=initial_data, instance=policy, user=request.user)
        form.fields['scheme'].queryset = schemes_qs
        form.fields['plan'].queryset = plans_qs

    plans_data = []
    plans_json_list = []
    for plan in plans_qs:
        raw_tiers = get_plan_tiers(plan)
        tiers_clean = [
            {
                'member_type': t['user_type'],
                'canonical_role': t['canonical_role'],
                'age_from': t['age_from'],
                'age_to': t['age_to'],
                'premium': t['premium'],
                'cover': t['cover'],
            }
            for t in raw_tiers
        ]
        retail_rate = float(get_plan_retail_base_premium(plan))
        cover_amt = float(plan.main_cover or 0)
        in_member_scheme = (
            True
            if not public_context['is_public_enrollment']
            else (plan.scheme_id == public_context['scheme_id'])
        )

        plans_data.append({
            'id': plan.id,
            'name': plan.name,
            'scheme_id': plan.scheme_id,
            'scheme_name': plan.scheme.name if plan.scheme_id else '',
            'underwriter': plan.display_underwriter,
            'description': plan.description or '',
            'premium': retail_rate,
            'cover_amount': cover_amt,
            'spouses_allowed': int(plan.spouses_allowed or 0),
            'children_allowed': int(plan.children_allowed or 0),
            'extended_allowed': int(plan.extended_allowed or 0),
            'spouse_counts_as_extended': bool(plan.spouse_counts_as_extended),
            'total_extended_and_spouse_allowed': int(plan.total_extended_and_spouse_allowed or 0),
            'policy_type': plan.policy_type,
            'waiting_period': plan.waiting_period,
            'in_member_scheme': in_member_scheme,
            'is_popular': getattr(plan, 'is_popular', False),
            'tiers': json.dumps(tiers_clean),
        })
        plans_json_list.append({
            'id': plan.id,
            'name': plan.name,
            'description': plan.description or '',
            'premium_amount': retail_rate,
            'cover_amount': cover_amt,
            'underwriter': plan.underwriter or '',
        })

    plan_counts_by_scheme = {}
    for item in plans_data:
        sid = item['scheme_id']
        plan_counts_by_scheme[sid] = plan_counts_by_scheme.get(sid, 0) + 1

    available_schemes = [
        {
            'id': s.id,
            'name': s.name,
            'plan_count': plan_counts_by_scheme.get(s.id, 0),
        }
        for s in schemes_qs.order_by('name')
    ]
    show_scheme_selector = (not public_context['is_public_enrollment']) and len(available_schemes) > 1
    valid_scheme_ids = {s['id'] for s in available_schemes}

    selected_scheme_id = None
    raw_scheme_param = (request.POST.get('scheme') or request.GET.get('scheme') or '').strip()
    if raw_scheme_param.isdigit():
        candidate_id = int(raw_scheme_param)
        if candidate_id in valid_scheme_ids:
            selected_scheme_id = candidate_id
    if selected_scheme_id is None and policy.scheme_id in valid_scheme_ids:
        selected_scheme_id = policy.scheme_id

    available_underwriters = sorted({p['underwriter'] for p in plans_data if p.get('underwriter')})
    show_underwriter_filter = len(available_underwriters) > 1
    show_plan_search = show_scheme_selector or show_underwriter_filter or len(plans_data) > 6

    scheme_sub_branches = list(
        SchemeSubBranch.objects.filter(scheme__in=schemes_qs, is_active=True)
        .order_by('scheme__name', 'name')
    )

    context = _base_wizard_context(request, policy, 2)
    context.update({
        'form': form,
        'member_age': age,
        'plans_data': plans_data,
        'plans_json': json.dumps(plans_json_list),
        'available_plans': plans_data,
        'available_schemes': available_schemes,
        'show_scheme_selector': show_scheme_selector,
        'selected_scheme_id': selected_scheme_id,
        'available_underwriters': available_underwriters,
        'show_underwriter_filter': show_underwriter_filter,
        'show_plan_search': show_plan_search,
        'scheme_sub_branches': scheme_sub_branches,
        'selected_member_branch': policy.member_branch or '',
    })
    return render(request, 'members/step2_policy_details.html', context)


# ─── Step 3: Spouse Information ─────────────────────────────────────────────

def _clear_member_spouse(member):
    member.spouse_first_name = ''
    member.spouse_last_name = ''
    member.spouse_id_number = ''
    member.spouse_date_of_birth = None
    member.spouse_gender = ''
    member.spouse_phone_number = ''
    member.spouse_email = ''
    member.spouse_passport_number = ''
    member.spouse_nationality = ''
    member.spouse_country_of_birth = ''
    member.spouse_country_of_residence = ''


@validate_policy_step
def step3_spouse_info(request, policy):
    """Step 3: Collect optional spouse information (auto-skips if spouses_allowed == 0)."""
    if not policy.plan_id:
        messages.warning(request, 'Please select a plan first.')
        return redirect('members:step2_policy_details', pk=policy.pk)

    spouses_allowed = int(policy.plan.spouses_allowed or 0)
    if spouses_allowed == 0:
        return redirect('members:step4_children_info', pk=policy.pk)

    if request.method == 'POST':
        if 'back' in request.POST:
            return redirect('members:step2_policy_details', pk=policy.pk)

        if 'skip_spouse' in request.POST:
            _clear_member_spouse(policy.member)
            policy.member.save()
            recalculate_policy_pricing(policy, save=True)
            messages.info(request, 'Spouse step skipped.')
            return redirect('members:step4_children_info', pk=policy.pk)

        form = SpouseInfoForm(request.POST, instance=policy.member)
        if form.is_valid():
            spouse_dob = form.cleaned_data.get('spouse_date_of_birth')
            spouse_age = calculate_age(spouse_dob)
            tier_check = resolve_dependent_tier(policy.plan, 'Spouse', spouse_age)
            if spouse_age is not None and tier_check['out_of_age_range']:
                min_a, max_a = tier_check['allowed_age_range']
                form.add_error(
                    'spouse_date_of_birth',
                    f'Spouse age ({spouse_age}) must be between {min_a} and {max_a} years for this plan.',
                )
            else:
                form.save()
                if getattr(form, 'override_used', False):
                    PolicyNote.objects.create(
                        policy=policy,
                        created_by=request.user if request.user.is_authenticated else None,
                        content=(
                            f"Spouse {policy.member.spouse_first_name} {policy.member.spouse_last_name} added without "
                            f"ID/passport (override). Reason: {form.override_reason}. Please obtain ID/passport."
                        ),
                        category='underwriting',
                        priority='medium',
                        needs_follow_up=True,
                        tags='spouse-no-id-override,insurer-amendment',
                    )
                recalculate_policy_pricing(policy, save=True)
                return redirect('members:step4_children_info', pk=policy.pk)
    else:
        form = SpouseInfoForm(instance=policy.member)

    spouse_tiers = [t for t in get_plan_tiers(policy.plan) if t['canonical_role'] == 'Spouse']
    spouse_present = bool((policy.member.spouse_first_name or '').strip())
    context = _base_wizard_context(request, policy, 3)
    context.update({
        'form': form,
        'spouses_allowed': spouses_allowed,
        'spouse_count': 1 if spouse_present else 0,
        'spouse_exists': spouse_present,
        'at_max_spouses': False,
        'spouse_tiers': spouse_tiers,
    })
    return render(request, 'members/step3_spouse_info.html', context)


# ─── Step 4: Children & Extended Family Information ─────────────────────────

@validate_policy_step
def step4_children_info(request, policy):
    """Step 4: Add children & extended family members using Plan Creator rates & age bands."""
    if not policy.plan_id:
        messages.warning(request, 'Please select a plan first.')
        return redirect('members:step2_policy_details', pk=policy.pk)

    allowances = get_remaining_allowances(policy)
    children = policy.dependents.filter(relationship='Child').order_by('first_name', 'last_name')
    extended_members = policy.dependents.filter(relationship='Extended Family').order_by('first_name', 'last_name')
    form = DependentForm()

    if request.method == 'POST':
        if 'next_step' in request.POST:
            recalculate_policy_pricing(policy, save=True)
            return redirect('members:step5_beneficiaries', pk=policy.pk)

        remove_dependent_id = request.POST.get('remove_dependent')
        if remove_dependent_id:
            dependent = get_object_or_404(Dependent, pk=remove_dependent_id, policy=policy)
            dependent.delete()
            recalculate_policy_pricing(policy, save=True)
            messages.success(request, 'Dependent removed successfully.')
            return redirect('members:step4_children_info', pk=policy.pk)

        relationship_map = {
            'add_child': ('Child', allowances['children_count'], allowances['children_allowed']),
            'add_extended': ('Extended Family', allowances['extended_count'], allowances['extended_allowed']),
        }
        action = next((name for name in relationship_map if name in request.POST), None)

        if action:
            relationship_name, current_count, allowed_count = relationship_map[action]
            can_overflow_child_to_extended = (
                relationship_name == 'Child'
                and allowances['children_allowed'] > 0
                and allowances['children_count'] >= allowances['children_allowed']
                and allowances['extended_remaining'] > 0
            )
            if allowed_count <= current_count and not can_overflow_child_to_extended:
                if (
                    relationship_name == 'Extended Family'
                    and allowances['spouse_counts_as_extended']
                    and allowances['spouse_present']
                ):
                    messages.error(
                        request,
                        f'This plan shares a combined cap of {allowances["total_extended_and_spouse_allowed"]} '
                        f'between Spouse and Extended Family (1 slot used by Spouse, {allowed_count} extended remaining).',
                    )
                else:
                    messages.error(
                        request,
                        f'This plan allows a maximum of {allowed_count} {relationship_name.lower()} dependents.',
                    )
            else:
                post_data = request.POST.copy()
                post_data['relationship'] = relationship_name
                form = DependentForm(post_data)
                if form.is_valid():
                    dep_dob = form.cleaned_data.get('date_of_birth')
                    dep_age = calculate_age(dep_dob)
                    tier_info = resolve_dependent_addition(
                        policy,
                        relationship_name,
                        dep_age,
                        selected_tier_id=request.POST.get('tier_id'),
                        selected_cover=request.POST.get('selected_cover'),
                    )
                    effective_rel = tier_info['effective_relationship']

                    if tier_info['out_of_age_range']:
                        min_a, max_a = tier_info['allowed_age_range']
                        err_msg = (
                            f'{effective_rel} age ({dep_age}) is outside the plan limit '
                            f'({min_a}–{max_a} years).'
                        )
                        form.add_error('date_of_birth', err_msg)
                        messages.error(request, err_msg)
                    else:
                        dependent = form.save(commit=False)
                        dependent.policy = policy
                        dependent.relationship = effective_rel
                        dependent.cover_amount = tier_info['cover_amount']
                        dependent.premium_amount = tier_info['premium_amount']
                        dependent.save()
                        recalculate_policy_pricing(policy, save=True)

                        if tier_info.get('overflowed_from_child'):
                            messages.success(
                                request,
                                f'Additional child exceeds the {allowances["children_allowed"]} included children limit '
                                f'and was added as Extended Family (+R{dependent.premium_amount:,.2f}/mo, '
                                f'Cover R{dependent.cover_amount:,.2f}).',
                            )
                        elif tier_info['is_included']:
                            messages.success(
                                request,
                                f'{effective_rel} added (Included — R0.00/mo, Cover R{dependent.cover_amount:,.2f}).',
                            )
                        else:
                            messages.success(
                                request,
                                f'{effective_rel} added (+R{dependent.premium_amount:,.2f}/mo, Cover R{dependent.cover_amount:,.2f}).',
                            )
                        return redirect('members:step4_children_info', pk=policy.pk)

    all_tiers = get_plan_tiers(policy.plan)
    main_cover = _to_money(getattr(policy.plan, 'main_cover', 0) or 0)
    raw_child_tiers = [t for t in all_tiers if t['canonical_role'] == 'Child']
    child_tiers = (
        normalize_child_tiers(
            raw_child_tiers,
            policy.plan.main_cover,
            getattr(policy.plan, 'main_uw_cover', None),
        )
        if (raw_child_tiers or allowances['children_allowed'] > 0)
        else []
    )

    extended_tiers = [
        t for t in all_tiers
        if t['canonical_role'] == 'Extended Family'
        and (main_cover <= 0 or t['cover_decimal'] <= main_cover)
    ]

    ext_groups_map = {}
    for t in extended_tiers:
        gkey = (t['user_type'], t['age_from'], t['age_to'])
        if gkey not in ext_groups_map:
            ext_groups_map[gkey] = {
                'user_type': t['user_type'],
                'age_from': t['age_from'],
                'age_to': t['age_to'],
                'options': [],
            }
        ext_groups_map[gkey]['options'].append(t)
    extended_tiers_grouped = list(ext_groups_map.values())
    for grp in extended_tiers_grouped:
        grp['options'].sort(key=lambda item: (item['cover'], item['premium']))

    visible_tiers = child_tiers + extended_tiers + [
        t for t in all_tiers if t['canonical_role'] not in ('Child', 'Extended Family')
    ]
    tiers_json = json.dumps([
        {
            'id': t.get('id'),
            'user_type': t['user_type'],
            'canonical_role': t['canonical_role'],
            'age_from': t['age_from'],
            'age_to': t['age_to'],
            'cover': t['cover'],
            'premium': t['premium'],
        }
        for t in visible_tiers
    ])

    default_tab = (
        'extended'
        if (allowances['children_allowed'] == 0 and allowances['extended_allowed'] > 0)
        else 'children'
    )

    context = _base_wizard_context(request, policy, 4)
    context.update({
        'form': form,
        'children': children,
        'extended_members': extended_members,
        'children_count': allowances['children_count'],
        'extended_count': allowances['extended_count'],
        'children_allowed': allowances['children_allowed'],
        'extended_allowed': allowances['extended_allowed'],
        'child_tiers': child_tiers,
        'extended_tiers': extended_tiers,
        'extended_tiers_grouped': extended_tiers_grouped,
        'main_member_cover': main_cover,
        'default_tab': default_tab,
        'tiers_json': tiers_json,
    })
    return render(request, 'members/step4_children_info.html', context)


# ─── Step 5: Beneficiaries ──────────────────────────────────────────────────

@validate_policy_step
def step5_beneficiaries(request, policy):
    """Step 5: Add beneficiaries totaling 100% benefit share."""
    beneficiaries = policy.beneficiaries.all().order_by('id')
    total_share = sum(b.share for b in beneficiaries)
    form = BeneficiaryForm(policy=policy)

    if request.method == 'POST':
        remove_id = request.POST.get('remove_beneficiary')
        if remove_id:
            beneficiary = get_object_or_404(Beneficiary, pk=remove_id, policy=policy)
            beneficiary.delete()
            messages.success(request, 'Beneficiary removed successfully.')
            return redirect('members:step5_beneficiaries', pk=policy.pk)

        if 'next_step' in request.POST:
            if not beneficiaries.exists():
                messages.error(request, 'Please add at least one beneficiary before continuing.')
            elif total_share != 100:
                messages.error(
                    request,
                    f'Total beneficiary share must equal 100% (currently {total_share}%).',
                )
            else:
                return redirect('members:step6_payment_options', pk=policy.pk)
        else:
            if beneficiaries.count() >= 5:
                messages.error(request, 'You can add a maximum of 5 beneficiaries.')
            else:
                form = BeneficiaryForm(request.POST, policy=policy)
                if form.is_valid():
                    beneficiary = form.save(commit=False)
                    beneficiary.policy = policy
                    beneficiary.save()
                    messages.success(request, 'Beneficiary added successfully.')
                    return redirect('members:step5_beneficiaries', pk=policy.pk)

    context = _base_wizard_context(request, policy, 5)
    context.update({
        'form': form,
        'beneficiaries': beneficiaries,
        'beneficiary_count': beneficiaries.count(),
        'total_share': total_share,
        'at_max_beneficiaries': beneficiaries.count() >= 5,
    })
    return render(request, 'members/step5_beneficiaries.html', context)


# ─── Step 6: Payment Options ────────────────────────────────────────────────

@validate_policy_step
def step6_payment_options(request, policy):
    """Step 6: Select EasyPay, Debit Order, or EFT with final itemized pricing."""
    pricing = recalculate_policy_pricing(policy, save=True)
    if policy.pk:
        ensure_valid_easypay_number(policy, save=True)

    allowed_methods = (
        policy.scheme.get_allowed_payment_methods()
        if policy.scheme_id and policy.scheme
        else ['EASYPAY', 'DEBIT_ORDER', 'EFT', 'PAYFAST']
    )
    easypay_ready = is_easypay_configured(policy.scheme) and ('EASYPAY' in allowed_methods)
    if easypay_ready:
        default_payment_method = 'EASYPAY'
    elif 'EFT' in allowed_methods:
        default_payment_method = 'EFT'
    else:
        default_payment_method = allowed_methods[0]

    if request.method == 'POST':
        form = PaymentOptionsForm(request.POST, instance=policy, allowed_methods=allowed_methods)
        if form.is_valid():
            policy = form.save(commit=False)
            if policy.payment_method == 'DEBIT_ORDER' and policy.bank_id and not policy.branch_code:
                policy.branch_code = policy.bank.branch_code
            policy.save()
            ensure_valid_easypay_number(policy, save=True)
            if _should_bypass_otp_for_request(request, policy):
                if not policy.otp_confirmed:
                    policy.otp_confirmed = True
                    policy.save(update_fields=['otp_confirmed', 'updated_at'])
                messages.info(request, 'OTP verification skipped for this scheme (staff capture).')
                return redirect('members:step8_policy_summary', pk=policy.pk)
            return redirect('members:step7_otp_verification', pk=policy.pk)
    else:
        form = PaymentOptionsForm(instance=policy, allowed_methods=allowed_methods)

    current_method = policy.payment_method if policy.payment_method in allowed_methods else default_payment_method

    context = _base_wizard_context(request, policy, 6)
    context.update({
        'form': form,
        'banks': Bank.objects.all().order_by('name'),
        'easypay_configured': is_easypay_configured(policy.scheme),
        'allowed_payment_methods': allowed_methods,
        'default_payment_method': current_method,
        'monthly_premium': pricing['total_premium'],
        'annual_premium': pricing['annual_premium'],
        'first_payment_date': policy.inception_date or timezone.now().date(),
    })
    return render(request, 'members/step6_payment_options.html', context)


# ─── Step 7: OTP Verification ───────────────────────────────────────────────

@validate_policy_step
def step7_otp_verification(request, policy):
    """Step 7: Verify OTP and Terms & Conditions consent for policy confirmation."""
    if _should_bypass_otp_for_request(request, policy):
        if not policy.otp_confirmed:
            policy.otp_confirmed = True
            policy.save(update_fields=['otp_confirmed', 'updated_at'])
        messages.info(request, 'OTP verification skipped for this scheme (staff capture).')
        return redirect('members:step8_policy_summary', pk=policy.pk)

    otp_verification, created = OtpVerification.objects.get_or_create(
        policy=policy,
        defaults={'code_hash': 'dummy'},
    )

    otp_sent = True
    otp_delivery_error = ''
    debug_otp = None

    if request.method == 'POST':
        form = OTPConfirmForm(request.POST)
        if form.is_valid():
            verify_allowed, _, _ = check_rate_limit(
                'otp_verify',
                f'{get_client_ip(request)}:{policy.pk}',
                10,
                900,
            )
            if not verify_allowed:
                messages.error(request, 'Too many OTP verification attempts. Please wait a few minutes and try again.')
            elif otp_verification.check_code(form.cleaned_data['otp_code']):
                policy.otp_confirmed = True
                policy.save(update_fields=['otp_confirmed', 'updated_at'])
                if getattr(settings, 'META_WA_ENABLED', False):
                    try:
                        from whatsapp_gateway.services import record_whatsapp_opt_in

                        opt_phone = (policy.member.whatsapp_number or policy.member.phone_number or '').strip()
                        if opt_phone:
                            record_whatsapp_opt_in(
                                member=policy.member,
                                phone=opt_phone,
                                scheme=policy.scheme if policy.scheme_id else None,
                                source='otp_application',
                                otp_verified=True,
                            )
                    except Exception:
                        pass
                return redirect('members:step8_policy_summary', pk=policy.pk)
            else:
                messages.error(request, 'Invalid or expired OTP code. Please try again.')
    else:
        form = OTPConfirmForm()

        if created or _otp_has_expired(otp_verification):
            otp_limit = 25 if request.user.is_authenticated else int(getattr(settings, 'OTP_SEND_RATE_LIMIT', 5))
            send_allowed, _, _ = check_rate_limit('otp_send', get_client_ip(request), otp_limit, 900)
            if not send_allowed:
                otp_sent = False
                otp_delivery_error = 'Too many OTP requests. Please wait a few minutes before requesting another code.'
                messages.error(request, otp_delivery_error)
            else:
                otp_sent, sms_log, otp_code_plain = _send_policy_otp(policy, otp_verification)
                if otp_sent:
                    messages.success(request, 'A verification code has been sent.')
                else:
                    otp_delivery_error = sms_log.detail or 'We could not send the verification code right now.'
                    messages.error(request, otp_delivery_error)
                    if settings.DEBUG:
                        debug_otp = otp_code_plain

    context = _base_wizard_context(request, policy, 7)
    context.update({
        'form': form,
        'otp_sent': otp_sent,
        'otp_delivery_error': otp_delivery_error,
        'masked_phone_number': _mask_phone_number(policy.member.phone_number),
        'debug_otp': debug_otp,
    })
    return render(request, 'members/step7_otp_verification.html', context)


@validate_policy_step
def resend_policy_otp(request, policy):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed.'}, status=405)

    otp_limit = 25 if request.user.is_authenticated else int(getattr(settings, 'OTP_SEND_RATE_LIMIT', 5))
    send_allowed, _, retry_after = check_rate_limit('otp_send', get_client_ip(request), otp_limit, 900)
    if not send_allowed:
        resp = JsonResponse({
            'success': False,
            'error': 'Too many OTP requests. Please wait a few minutes before trying again.',
        }, status=429)
        resp['Retry-After'] = str(retry_after)
        return resp

    otp_verification, _ = OtpVerification.objects.get_or_create(
        policy=policy,
        defaults={'code_hash': 'dummy'},
    )
    otp_sent, sms_log, _otp_plain = _send_policy_otp(policy, otp_verification)

    status_code = 200 if otp_sent else 400
    return JsonResponse({
        'success': otp_sent,
        'error': '' if otp_sent else (sms_log.detail or 'Unable to send OTP.'),
    }, status=status_code)


# ─── Step 8: Policy Summary ────────────────────────────────────────────────

@validate_policy_step
def step8_policy_summary(request, policy):
    """Step 8: Show full itemized policy summary and finalize submission + PDF generation."""
    pricing = recalculate_policy_pricing(policy, save=True)
    beneficiaries = policy.beneficiaries.all().order_by('id')
    dependents = policy.dependents.all().order_by('relationship', 'first_name')
    children = dependents.filter(relationship='Child')
    extended_members = dependents.filter(relationship='Extended Family')

    if request.method == 'POST':
        form = PolicySummaryForm(request.POST, instance=policy)
        if form.is_valid():
            policy = form.save(commit=False)
            policy.is_complete = True
            policy.save()
            request.session['completed_policy_id'] = policy.pk

            try:
                generate_and_save_policy_document(policy)
            except Exception as exc:
                logger.warning('Could not pre-generate policy PDF for %s: %s', policy.pk, exc)

            if policy.member.email:
                try:
                    send_policy_confirmation_email(policy, pricing=pricing)
                except Exception as exc:
                    logger.warning('Could not send confirmation email for policy %s: %s', policy.pk, exc)

            try:
                from whatsapp_gateway.services import maybe_send_policy_issued_whatsapp

                maybe_send_policy_issued_whatsapp(policy)
            except Exception as exc:
                logger.warning('Could not trigger policy PDF WhatsApp for policy %s: %s', policy.pk, exc)

            request.session.pop('policy_id', None)
            return redirect('members:step9_policy_confirmation', pk=policy.pk)
    else:
        form = PolicySummaryForm(instance=policy)

    context = _base_wizard_context(request, policy, 8)
    context.update({
        'form': form,
        'beneficiaries': beneficiaries,
        'dependents': dependents,
        'children': children,
        'extended_members': extended_members,
        'monthly_premium': pricing['total_premium'],
        'annual_premium': pricing['annual_premium'],
        'spouse_present': bool((policy.member.spouse_first_name or '').strip()),
        'beneficiaries_share_total': sum(b.share for b in beneficiaries),
    })
    return render(request, 'members/step8_policy_summary.html', context)


# ─── Step 9: Policy Confirmation ───────────────────────────────────────────

def step9_policy_confirmation(request, pk):
    """Step 9: Show completed application confirmation and Policy PDF download."""
    policy = get_object_or_404(Policy, pk=pk)
    session_authorized = (
        request.session.get('completed_policy_id') == policy.pk
        or request.session.get('policy_id') == policy.pk
    )
    if not session_authorized:
        pf_token = (request.GET.get('pf_token') or '').strip()
        if pf_token:
            from payments.services_payfast import resolve_payfast_checkout_token, resolve_payfast_onceoff_token

            resolved_pf = resolve_payfast_checkout_token(pf_token)
            if resolved_pf is None:
                onceoff_info = resolve_payfast_onceoff_token(pf_token)
                resolved_pf = onceoff_info['policy'] if onceoff_info else None
            if resolved_pf is not None and resolved_pf.pk == policy.pk:
                session_authorized = True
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

    if not request.user.is_authenticated and not session_authorized:
        messages.error(request, 'Please start or resume your own policy application.')
        return redirect('members:step1_personal')

    if not policy.is_complete:
        messages.warning(request, 'You must confirm your application summary first.')
        return redirect('members:step8_policy_summary', pk=policy.pk)

    if not policy.document:
        try:
            generate_and_save_policy_document(policy)
        except Exception as exc:
            logger.warning('Could not generate policy PDF on step 9 for %s: %s', policy.pk, exc)

    from payments.services_payfast import is_payfast_configured, make_payfast_checkout_token

    pricing = recalculate_policy_pricing(policy, save=False)
    dependents = policy.dependents.all().order_by('relationship', 'first_name')
    beneficiaries = policy.beneficiaries.all().order_by('id')

    payfast_checkout_url = ''
    if policy.payment_method == 'PAYFAST':
        payfast_checkout_url = reverse(
            'payments:payfast_checkout',
            args=[make_payfast_checkout_token(policy)],
        )

    start_another_url = reverse('members:step1_personal')
    if policy.underwritten_by_id:
        short_link = policy.underwritten_by.get_short_diy_link(request=request)
        if short_link:
            start_another_url = short_link

    context = _base_wizard_context(request, policy, 9)
    context.update({
        'dependents': dependents,
        'beneficiaries': beneficiaries,
        'monthly_premium': pricing['total_premium'],
        'annual_premium': pricing['annual_premium'],
        'spouse_present': bool((policy.member.spouse_first_name or '').strip()),
        'payfast_configured': is_payfast_configured(),
        'payfast_checkout_url': payfast_checkout_url,
        'start_another_url': start_another_url,
    })
    return render(request, 'members/step9_policy_confirmation.html', context)


# ─── Helper Functions ──────────────────────────────────────────────────────

def send_policy_confirmation_email(policy, pricing=None):
    """Send policy confirmation email to the member with a password-protected PDF when available."""
    if not policy.member.email:
        return False

    from members.utils.pdf_security import POPIA_PASSWORD_NOTICE, protect_policy_pdf_bytes

    pricing = pricing or recalculate_policy_pricing(policy, save=False)
    attached_pdf = None
    pdf_encrypted = False
    if getattr(policy, 'document', None):
        try:
            with policy.document.open('rb') as fh:
                raw_pdf_bytes = fh.read()
            if raw_pdf_bytes:
                attached_pdf, pdf_encrypted = protect_policy_pdf_bytes(raw_pdf_bytes, policy=policy)
        except Exception as exc:
            logger.warning('Could not read/protect policy PDF for confirmation email %s: %s', policy.pk, exc)

    subject = f'Your Policy #{policy.policy_number} Confirmation'
    email_context = {
        'policy': policy,
        'member': policy.member,
        'pricing': pricing,
        'pdf_attached': bool(attached_pdf),
        'pdf_encrypted': pdf_encrypted,
        'popia_password_notice': POPIA_PASSWORD_NOTICE,
    }
    html_message = render_to_string('members/email/policy_confirmation.html', email_context)
    plain_message = strip_tags(html_message)

    email = EmailMultiAlternatives(
        subject=subject,
        body=plain_message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[policy.member.email],
    )
    email.attach_alternative(html_message, 'text/html')
    if attached_pdf:
        email.attach(f'Policy_{policy.policy_number}.pdf', attached_pdf, 'application/pdf')
    email.send(fail_silently=False)
    return True


# ─── Incomplete Applications List ──────────────────────────────────────────


def _resolve_resume_step(policy):
    """Determine the next unfinished step (num, label, url) for an incomplete draft Policy."""
    if policy.otp_confirmed:
        return (8, 'Step 8: Summary', reverse('members:step8_policy_summary', args=[policy.pk]))

    payment_captured = (
        (policy.payment_method == 'EFT' and bool(policy.eft_agreed))
        or (policy.payment_method == 'DEBIT_ORDER' and bool((policy.account_number or '').strip()))
        or (policy.payment_method == 'EASYPAY' and bool((policy.easypay_number or '').strip()) and policy.beneficiaries.exists())
    )
    if payment_captured:
        if policy.scheme_id and getattr(policy.scheme, 'bypass_otp', False):
            return (8, 'Step 8: Summary', reverse('members:step8_policy_summary', args=[policy.pk]))
        return (7, 'Step 7: OTP', reverse('members:step7_otp_verification', args=[policy.pk]))

    if policy.beneficiaries.exists():
        return (6, 'Step 6: Payment', reverse('members:step6_payment_options', args=[policy.pk]))

    if policy.dependents.exists():
        return (5, 'Step 5: Beneficiaries', reverse('members:step5_beneficiaries', args=[policy.pk]))

    if policy.plan_id:
        spouses_allowed = getattr(policy.plan, 'spouses_allowed', 0) or 0
        spouse_present = bool((getattr(policy.member, 'spouse_first_name', '') or '').strip())
        if spouses_allowed == 0 or spouse_present:
            return (4, 'Step 4: Dependents', reverse('members:step4_children_info', args=[policy.pk]))
        return (3, 'Step 3: Spouse', reverse('members:step3_spouse_info', args=[policy.pk]))

    return (2, 'Step 2: Plan', reverse('members:step2_policy_details', args=[policy.pk]))


class IncompleteApplicationsList(LoginRequiredMixin, ListView):
    """Tenant-scoped drop-off & incomplete draft applications queue for staff follow-up."""
    model = Policy
    template_name = 'members/incomplete_applications.html'
    context_object_name = 'policies'
    paginate_by = 25

    def get_queryset(self):
        base_qs = filter_by_user_scope(
            Policy.objects.filter(
                is_complete=False,
                member__isnull=False,
            )
            .select_related('member', 'scheme', 'scheme__branch', 'plan', 'underwritten_by')
            .prefetch_related('dependents', 'beneficiaries'),
            self.request.user,
            Policy,
        )
        q = (self.request.GET.get('q') or '').strip()
        if q:
            base_qs, _ = search_policies(base_qs, q)
        return base_qs.order_by('-updated_at', '-id')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        q = (self.request.GET.get('q') or '').strip()
        drafts = list(context.get('policies') or [])

        for pol in drafts:
            step_num, step_label, resume_url = _resolve_resume_step(pol)
            pol.resume_step_num = step_num
            pol.resume_step_label = step_label
            pol.resume_url = resume_url

            raw_phone = (pol.member.whatsapp_number or pol.member.phone_number or '').strip()
            norm = normalize_phone_number(raw_phone) if raw_phone else ''
            digits = norm.lstrip('+') if norm else ''
            if digits:
                scheme_label = pol.scheme.name if pol.scheme_id else 'us'
                msg = quote(
                    f"Hi {pol.member.first_name}, we noticed you started your funeral policy "
                    f"application ({pol.policy_number}) with {scheme_label}. Let us know if you need help completing it."
                )
                pol.whatsapp_url = f"https://wa.me/{digits}?text={msg}"
            else:
                pol.whatsapp_url = ''

        can_delete = user.is_superuser or (
            not is_read_only_user(user)
            and user_has_role(user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Internal Admin')
        )
        context['title'] = 'Incomplete Applications'
        context['q'] = q
        context['total_incomplete'] = context['paginator'].count if context.get('paginator') else len(drafts)
        context['can_delete_drafts'] = can_delete
        return context


@login_required
@require_POST
def delete_incomplete_application(request, pk):
    """Delete an incomplete draft policy inside the user's tenant scope (never deletes completed policies)."""
    user = request.user
    can_delete = user.is_superuser or (
        not is_read_only_user(user)
        and user_has_role(user, 'Administrator', 'Branch Owner', 'Scheme Manager', 'Internal Admin')
    )
    if not can_delete:
        raise PermissionDenied('You do not have permission to discard incomplete applications.')

    scoped_drafts = filter_by_user_scope(
        Policy.objects.filter(pk=pk, is_complete=False),
        user,
        Policy,
    )
    draft = get_object_or_404(scoped_drafts, pk=pk)
    ref = draft.policy_number or f"Draft #{draft.pk}"
    draft.delete()
    messages.success(request, f"Incomplete application {ref} has been discarded.")
    return redirect('members:incomplete_applications')
