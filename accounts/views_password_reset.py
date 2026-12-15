"""Self-service password reset views supporting both Email links and BulkSMS 6-digit OTPs."""

import logging
import re

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth.views import PasswordResetConfirmView
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils.encoding import force_bytes
from django.utils.html import strip_tags
from django.utils.http import urlsafe_base64_encode
from django.views import View

from accounts.models import PasswordResetOTP
from legacyadmin.security import check_rate_limit, get_client_ip, is_honeypot_tripped
from members.communications.sms_sender import normalize_phone_number, send_bulksms
from settings_app.utils.validation import is_strong_password

logger = logging.getLogger(__name__)
User = get_user_model()

PASSWORD_STRENGTH_ERROR = (
    'Password must be at least 8 characters long and include uppercase, '
    'lowercase, number, and special character (@$!%*#?&).'
)


def _normalize_phone_digits(raw: str) -> str:
    """Strip non-digits and canonicalize SA 27... / 0... prefixes for comparison."""
    digits = re.sub(r'\D', '', str(raw or ''))
    if not digits:
        return ''
    if digits.startswith('27') and len(digits) == 11:
        return f'0{digits[2:]}'
    return digits


def _phone_variants(raw: str) -> list:
    """Return common SA phone formats for matching stored phone fields."""
    raw_clean = re.sub(r'[\s\-()]', '', str(raw or '').strip())
    if not raw_clean:
        return []
    variants = {raw_clean}
    norm = normalize_phone_number(raw_clean)
    if norm:
        variants.add(norm)
        variants.add(norm.lstrip('+'))
        if norm.startswith('+27'):
            variants.add(f'0{norm[3:]}')
    local_digits = _normalize_phone_digits(raw_clean)
    if local_digits:
        variants.add(local_digits)
        if local_digits.startswith('0') and len(local_digits) == 10:
            variants.add(f'27{local_digits[1:]}')
            variants.add(f'+27{local_digits[1:]}')
    return [v for v in variants if v]


def _get_user_phone(user) -> str:
    """Resolve the best mobile phone number for a user (User.phone, Agent, or UserProfile)."""
    if not user:
        return ''
    if getattr(user, 'phone', ''):
        return user.phone.strip()
    try:
        agent = user.agent
        if agent and getattr(agent, 'contact_number', ''):
            return agent.contact_number.strip()
    except (AttributeError, ObjectDoesNotExist):
        pass
    try:
        profile = user.userprofile
        if profile and getattr(profile, 'cell_no', ''):
            return profile.cell_no.strip()
    except (AttributeError, ObjectDoesNotExist):
        pass
    return ''


def _mask_phone(phone: str) -> str:
    """Mask phone number for confirmation display while keeping last 4 digits visible."""
    clean = (phone or '').strip()
    if len(clean) <= 4:
        return clean
    if clean.startswith('+27') and len(clean) >= 7:
        return f"+27 ••• ••• {clean[-4:]}"
    return f"{'•' * max(3, len(clean) - 4)}{clean[-4:]}"


def _find_active_user_by_identifier(identifier: str):
    """Find an active user matching username, email, or mobile phone number."""
    ident = (identifier or '').strip()
    if not ident:
        return None

    active_qs = User.objects.filter(is_active=True)
    user = active_qs.filter(Q(username__iexact=ident) | Q(email__iexact=ident)).first()
    if user:
        return user

    variants = _phone_variants(ident)
    target_digits = _normalize_phone_digits(ident)
    if not variants and not target_digits:
        return None

    user = active_qs.filter(
        Q(phone__in=variants) | Q(agent__contact_number__in=variants)
    ).first()
    if user:
        return user

    # Fallback: compare digit-normalized values in case numbers were formatted with spaces/dashes
    if target_digits:
        for candidate in active_qs.exclude(phone='').only('id', 'phone'):
            if _normalize_phone_digits(candidate.phone) == target_digits:
                return candidate
        for candidate in active_qs.filter(agent__isnull=False).select_related('agent').only('id', 'agent__contact_number'):
            if _normalize_phone_digits(candidate.agent.contact_number) == target_digits:
                return candidate
    return None


class StrongSetPasswordForm(SetPasswordForm):
    """Enforces Legacy Core password complexity rules on password reset confirm."""

    def clean_new_password1(self):
        password = self.cleaned_data.get('new_password1')
        if password and not is_strong_password(password):
            raise ValidationError(PASSWORD_STRENGTH_ERROR)
        return password


class PasswordResetRequestForm(forms.Form):
    """Form to request either an Email reset link or an SMS 6-digit OTP."""

    METHOD_CHOICES = [
        ('email', 'Email Reset Link (Free)'),
        ('sms', 'SMS 6-Digit OTP'),
    ]

    identifier = forms.CharField(
        max_length=150,
        label='Username, Email, or Cell Number',
    )
    method = forms.ChoiceField(
        choices=METHOD_CHOICES,
        initial='email',
    )


class SMSPasswordResetVerifyForm(forms.Form):
    """Form to verify a 6-digit SMS OTP and set a new password."""

    otp_code = forms.CharField(
        min_length=6,
        max_length=6,
        label='6-Digit SMS Code',
    )
    new_password1 = forms.CharField(
        widget=forms.PasswordInput,
        label='New Password',
    )
    new_password2 = forms.CharField(
        widget=forms.PasswordInput,
        label='Confirm New Password',
    )

    def clean_otp_code(self):
        code = re.sub(r'\s+', '', self.cleaned_data.get('otp_code') or '')
        if not (len(code) == 6 and code.isdigit()):
            raise ValidationError('Enter the 6-digit code sent via SMS.')
        return code

    def clean_new_password1(self):
        password = self.cleaned_data.get('new_password1')
        if password and not is_strong_password(password):
            raise ValidationError(PASSWORD_STRENGTH_ERROR)
        return password

    def clean(self):
        cleaned = super().clean()
        pw1 = cleaned.get('new_password1')
        pw2 = cleaned.get('new_password2')
        if pw1 and pw2 and pw1 != pw2:
            self.add_error('new_password2', 'Passwords do not match.')
        return cleaned


class CombinedPasswordResetRequestView(View):
    """Handles forgot-password requests via Email reset link or SMS 6-digit OTP."""

    template_name = 'accounts/auth/password_reset.html'

    def get(self, request):
        return render(request, self.template_name, {'form': PasswordResetRequestForm()})

    def post(self, request):
        if is_honeypot_tripped(request):
            return redirect(f"{reverse('accounts:password_reset_done')}?method=email")

        form = PasswordResetRequestForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {'form': form})

        identifier = form.cleaned_data['identifier'].strip()
        method = form.cleaned_data['method']
        client_ip = get_client_ip(request)

        ip_allowed, _, _ = check_rate_limit('pw_reset_ip', client_ip, 5, 900)
        id_allowed, _, _ = check_rate_limit('pw_reset_id', identifier.lower(), 3, 900)
        if not ip_allowed or not id_allowed:
            form.add_error(
                None,
                'Too many password reset requests. Please wait a few minutes and try again.',
            )
            return render(request, self.template_name, {'form': form}, status=429)

        user = _find_active_user_by_identifier(identifier)

        if method == 'sms':
            phone = _get_user_phone(user) if user else ''
            normalized_phone = normalize_phone_number(phone) if phone else ''
            if user and normalized_phone:
                _, raw_code = PasswordResetOTP.create_for_user(
                    user,
                    normalized_phone,
                    request_ip=client_ip,
                )
                sms_message = (
                    f"Legacy Core: Your password reset OTP is {raw_code}. "
                    "Valid for 10 minutes. Do not share this code."
                )
                try:
                    send_bulksms(normalized_phone, sms_message)
                except Exception:
                    logger.exception('Failed sending password reset SMS OTP for user_id=%s', user.pk)

            request.session['pw_reset_sms'] = {
                'user_id': user.pk if (user and normalized_phone) else None,
                'masked_phone': _mask_phone(normalized_phone) if normalized_phone else '',
            }
            return redirect('accounts:password_reset_sms_verify')

        # Email reset link flow (non-enumerating)
        if user and (user.email or '').strip():
            uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_url = request.build_absolute_uri(
                reverse('accounts:password_reset_confirm', kwargs={'uidb64': uidb64, 'token': token})
            )
            email_ctx = {
                'user': user,
                'reset_url': reset_url,
                'site_name': 'Legacy Core',
            }
            subject = ''.join(
                render_to_string('accounts/emails/password_reset_subject.txt', email_ctx).splitlines()
            ).strip()
            html_body = render_to_string('accounts/emails/password_reset_email.html', email_ctx)
            text_body = strip_tags(html_body)
            try:
                msg = EmailMultiAlternatives(
                    subject=subject,
                    body=text_body,
                    from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@legacyadmin.co.za'),
                    to=[user.email.strip()],
                )
                msg.attach_alternative(html_body, 'text/html')
                msg.send(fail_silently=False)
            except Exception:
                logger.exception('Failed sending password reset email for user_id=%s', user.pk)

        return redirect(f"{reverse('accounts:password_reset_done')}?method=email")


class SMSPasswordResetVerifyView(View):
    """Verifies 6-digit SMS OTP and updates the user's password."""

    template_name = 'accounts/auth/password_reset_sms_verify.html'

    def get(self, request):
        sms_state = request.session.get('pw_reset_sms')
        if not sms_state:
            return redirect('accounts:password_reset')
        return render(
            request,
            self.template_name,
            {
                'form': SMSPasswordResetVerifyForm(),
                'masked_phone': sms_state.get('masked_phone') or '',
            },
        )

    def post(self, request):
        sms_state = request.session.get('pw_reset_sms')
        if not sms_state:
            return redirect('accounts:password_reset')

        masked_phone = sms_state.get('masked_phone') or ''
        client_ip = get_client_ip(request)
        ip_allowed, _, _ = check_rate_limit('pw_reset_sms_verify_ip', client_ip, 10, 900)

        form = SMSPasswordResetVerifyForm(request.POST)
        if not ip_allowed:
            form.add_error(
                None,
                'Too many verification attempts. Please wait a few minutes and try again.',
            )
            return render(
                request,
                self.template_name,
                {'form': form, 'masked_phone': masked_phone},
                status=429,
            )

        if not form.is_valid():
            return render(
                request,
                self.template_name,
                {'form': form, 'masked_phone': masked_phone},
            )

        user_id = sms_state.get('user_id')
        user = User.objects.filter(pk=user_id, is_active=True).first() if user_id else None
        otp = (
            PasswordResetOTP.objects.filter(user=user, is_used=False)
            .order_by('-created_at')
            .first()
            if user
            else None
        )

        if not otp or otp.is_expired():
            form.add_error(None, 'The OTP code is invalid or has expired. Please request a new code.')
            return render(request, self.template_name, {'form': form, 'masked_phone': masked_phone})

        if otp.is_locked():
            form.add_error(None, 'Too many incorrect attempts. Please request a new OTP code.')
            return render(request, self.template_name, {'form': form, 'masked_phone': masked_phone})

        if not otp.verify_code(form.cleaned_data['otp_code']):
            if otp.is_locked():
                form.add_error(None, 'Too many incorrect attempts. Please request a new OTP code.')
            else:
                form.add_error('otp_code', 'Invalid OTP code. Please check the SMS and try again.')
            return render(request, self.template_name, {'form': form, 'masked_phone': masked_phone})

        otp.is_used = True
        otp.save(update_fields=['is_used'])
        user.set_password(form.cleaned_data['new_password1'])
        user.save(update_fields=['password'])
        request.session.pop('pw_reset_sms', None)
        return redirect('accounts:password_reset_complete')


class CustomPasswordResetConfirmView(PasswordResetConfirmView):
    """Email link confirmation view enforcing Legacy Core password complexity."""

    form_class = StrongSetPasswordForm
    template_name = 'accounts/auth/password_reset_confirm.html'
    success_url = reverse_lazy('accounts:password_reset_complete')
