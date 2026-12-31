import re
from datetime import datetime
from decimal import Decimal
from settings_app.utils.validation import is_strong_password
from django.core.exceptions import ObjectDoesNotExist, ValidationError

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.contrib.auth.models import User, Group
from django.forms import inlineformset_factory

from branches.banks import configure_bank_choice_field

from sms_templates.models import SMSTemplate

from .models import (
    SchemeDocument,
    Agent,
    Underwriter,
    Branch,
    UserGroup,
    PlanMemberTier,
    USER_TYPE_CHOICES,
    UserProfile,
    UnderwriterDocument,
)
from schemes.models import Plan as SchemePlan
from schemes.models import Scheme as SchemeModel, Plan as SchemePlan
from members.models import Policy


# ─── Scheme Forms ───────────────────────────────────────────────────────
class SchemeForm(forms.ModelForm):
    class Meta:
        model = SchemeModel
        fields = [
            'branch', 'name', 'prefix', 'registration_no', 'fsp_number',
            'owner_first_name', 'owner_last_name', 'email',
            'phone', 'logo', 'terms', 'debit_order_no', 'bank', 'branch_code',
            'account_no', 'account_type', 'easypay_biller_code',
            'address', 'city', 'province', 'postal_code',
            'allow_auto_policy_number', 'bypass_otp', 'allow_direct_retail_pricing',
            'allow_eft', 'allow_easypay', 'allow_debit_order', 'allow_payfast',
            'billing_paid_by_branch', 'active'
        ]
        widgets = {
            'address': forms.TextInput(attrs={'class': 'w-full px-4 py-2 border rounded'}),
            'city': forms.TextInput(attrs={'class': 'w-full px-4 py-2 border rounded'}),
            'province': forms.Select(attrs={'class': 'w-full px-4 py-2 border rounded'}),
            'postal_code': forms.TextInput(attrs={'class': 'w-full px-4 py-2 border rounded'}),
            'allow_auto_policy_number': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'bypass_otp': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-orange-600'}),
            'allow_direct_retail_pricing': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-emerald-600'}),
            'allow_eft': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'allow_easypay': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'allow_debit_order': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'allow_payfast': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-emerald-600'}),
            'billing_paid_by_branch': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-amber-600'}),
            'active': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'bank': forms.Select(attrs={'class': 'w-full px-4 py-2 border rounded'}),
            'branch_code': forms.TextInput(attrs={'class': 'w-full px-4 py-2 border rounded', 'readonly': True}),
            'account_no': forms.TextInput(attrs={'class': 'w-full px-4 py-2 border rounded'}),
            'account_type': forms.Select(attrs={'class': 'w-full px-4 py-2 border rounded'}),
        }
        
    def __init__(self, *args, **kwargs):
        from branches.models import Bank
        from schemes.constants import PROVINCE_CHOICES
        super().__init__(*args, **kwargs)
        
        # Set active field initial value
        if self.instance and self.instance.pk:
            self.fields['active'].initial = self.instance.active
        else:
            self.fields['active'].initial = True
        
        # Make fields not required by default, but keep required fields
        required_fields = ['branch', 'name', 'registration_no', 'fsp_number', 'email', 'phone']
        for field_name, field in self.fields.items():
            field.required = field_name in required_fields
            
        # Set up province choices
        self.fields['province'] = forms.ChoiceField(
            choices=PROVINCE_CHOICES,
            required=False,
            widget=forms.Select(attrs={'class': 'w-full px-4 py-2 border rounded'})
        )
        
        configure_bank_choice_field(
            self.fields['bank'],
            widget_attrs={
                'onchange': 'updateBranchCode(this)',
                'class': 'w-full px-4 py-2 border rounded bank-select',
            },
        )
        
        # Set initial branch code if bank is selected
        if self.instance and self.instance.bank:
            self.fields['branch_code'].initial = self.instance.bank.branch_code


class SchemeDocumentForm(forms.ModelForm):
    class Meta:
        model = SchemeDocument
        fields = ['name', 'file']


# ─── Agent Form ─────────────────────────────────────────────────────────
def luhn_checksum(id_number):
    def digits(n): return [int(d) for d in str(n)]
    digits_list = digits(id_number)
    odd = digits_list[-1::-2]
    even = digits_list[-2::-2]
    total = sum(odd)
    for d in even:
        total += sum(digits(d * 2))
    return total % 10 == 0

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from settings_app.models import Agent
from schemes.models import Scheme
from settings_app.utils.validation import luhn_checksum  # adjust if it's elsewhere

class AgentForm(forms.ModelForm):
    class Meta:
        model = Agent
        exclude = ['user', 'diy_token', 'diy_token_created']
        widgets = {
            'commission_percentage': forms.TextInput(attrs={'placeholder': '%'}),
            'commission_rand_value': forms.TextInput(),
            'address1': forms.TextInput(attrs={'class': 'form-control'}),
            'address2': forms.TextInput(attrs={'class': 'form-control'}),
            'address3': forms.TextInput(attrs={'class': 'form-control'}),
            'postal_code': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. 4001'}),
            'code': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Auto-generated if left blank'}),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)
        
        # Set required fields
        required_fields = ['full_name', 'surname', 'contact_number', 'email', 'scheme']
        for field_name in required_fields:
            if field_name in self.fields:
                self.fields[field_name].required = True
        
        # Make address fields required
        self.fields['address1'].required = True
        self.fields['address2'].required = True
        self.fields['address3'].required = True
        self.fields['postal_code'].required = False
        self.fields['postal_code'].label = 'Postal Code'

        # Add help text for required fields (Agent Code is optional & auto-generated if blank)
        for field_name, field in self.fields.items():
            if field.required:
                field.help_text = f"{field.help_text or ''} Required field.".strip()

        self.fields['code'].required = False
        self.fields['code'].label = 'Agent Code'
        self.fields['code'].help_text = 'Optional. Leave blank to auto-generate (e.g. RAPH-0001).'
        
        # Make ID number and passport number optional
        self.fields['id_number'].required = False
        self.fields['passport_number'].required = False
        
        # Add help text for ID number
        self.fields['id_number'].help_text = "Optional. If provided, must be a valid South African ID number."
        
        # Set default values for address fields if they're empty
        if not self.instance.pk:
            self.fields['address1'].initial = ''
            self.fields['address2'].initial = ''
            self.fields['address3'].initial = ''
            self.fields['postal_code'].initial = ''
            self.fields['code'].initial = ''

        if user and not (user.is_superuser or user_has_role(user, 'Administrator')):
            accessible_schemes = get_user_accessible_schemes(user)
            self.fields['scheme'].queryset = accessible_schemes
            if not self.instance.pk and accessible_schemes.count() == 1:
                self.fields['scheme'].initial = accessible_schemes.first()

    def clean_id_number(self):
        idn = (self.cleaned_data.get('id_number') or '').strip()
        if idn and (len(idn) != 13 or not idn.isdigit() or not luhn_checksum(idn)):
            raise ValidationError("Invalid South African ID number.")
        return idn if idn else None

    def clean_contact_number(self):
        contact = (self.cleaned_data.get('contact_number') or '').strip()
        if contact and (not contact.isdigit() or len(contact) != 10):
            raise ValidationError("Contact number must be exactly 10 digits.")
        return contact

    def clean_email(self):
        email = (self.cleaned_data.get('email') or '').strip()
        if email:
            validate_email(email)
        return email
        
    def save(self, commit=True):
        agent = super().save(commit=False)
        if commit:
            agent.save()
            self.save_m2m()
        return agent


# ─── Underwriter Form ───────────────────────────────────────────────────
class UnderwriterForm(forms.ModelForm):
    class Meta:
        model = Underwriter
        fields = [
            'name', 'fsp_number', 'contact_person', 'contact_number', 'email',
            'address1', 'address2', 'address3', 'postal_code', 'disclaimer', 'logo',
        ]
        labels = {
            'name': 'Name',
            'fsp_number': 'FSP Number',
            'contact_person': 'Contact Person',
            'contact_number': 'Contact Number',
            'email': 'Email',
            'address1': 'Address Line 1',
            'address2': 'Address Line 2',
            'address3': 'Address Line 3',
            'postal_code': 'Postal Code',
            'disclaimer': 'Disclaimer',
            'logo': 'Logo',
        }
        widgets = {
            'logo': forms.ClearableFileInput(),
        }

# ─── Underwriter Document Form ───────────────────────────────────────────────────
from .models import UnderwriterDocument  # Assuming you have an UnderwriterDocument model

class UnderwriterDocumentForm(forms.ModelForm):
    class Meta:
        model = UnderwriterDocument  # Replace with your actual model
        fields = ['name', 'document']  # Replace with your actual fields


# ─── Branch Form ────────────────────────────────────────────────────────
class BranchForm(forms.ModelForm):
    schemes = forms.ModelMultipleChoiceField(
        queryset=SchemeModel.objects.all(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Available Schemes",
        help_text="Select schemes owned by this branch"
    )

    class Meta:
        model = Branch
        fields = [
            'name', 'code', 'phone', 'cell',
            'physical_address', 'street', 'town',
            'province', 'region', 'postal_code',
            'schemes',
        ]
        labels = {
            'name': 'Branch Name',
            'code': 'Branch Code',
            'phone': 'Phone Number',
            'cell': 'Cell Number',
        }
        widgets = {
            f: forms.TextInput(attrs={'class': 'w-full px-4 py-2 border rounded'})
            for f in [
                'name', 'code', 'phone', 'cell',
                'physical_address', 'street', 'town',
                'province', 'region', 'postal_code'
            ]
        }


# ─── User Setup Form ────────────────────────────────────────────────────
from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from branches.models import Branch as EnrollmentBranch
from settings_app.models import Branch as LegacyBranch, UserProfile
from settings_app.utils.validation import is_strong_password
from config.permissions import CANONICAL_ROLE_HIERARCHY, get_user_accessible_schemes, user_has_role

User = get_user_model()


BRANCH_OWNER_ASSIGNABLE_ROLES = ('Scheme Manager', 'Internal Admin', 'Agent')


class SchemeBranchSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        if value:
            try:
                scheme = self.choices.queryset.get(pk=value)
            except Exception:
                scheme = None
            if scheme is not None:
                option['attrs']['data-branch-id'] = str(scheme.branch_id)
        return option

class UserSetupForm(forms.ModelForm):
    first_name = forms.CharField(label="Full Name")
    last_name  = forms.CharField(label="Surname")
    username   = forms.CharField(label="Username")

    password = forms.CharField(
        widget=forms.PasswordInput(render_value=True),
        help_text="Enter a password",
        required=False,
    )
    confirm_password = forms.CharField(
        widget=forms.PasswordInput(render_value=True),
        label="Confirm Password",
        help_text="Re-enter the password",
        required=False,
    )

    email = forms.EmailField(label="Email", required=True)
    is_active = forms.BooleanField(label="Active", required=False, initial=True)

    # ─── profile fields ─────────────────────
    id_number        = forms.CharField(required=False, label="ID / Passport")
    cell_no          = forms.CharField(required=True, label="Cell Number")
    physical_address = forms.CharField(required=False, label="Physical Address")
    street           = forms.CharField(required=False, label="Street")
    town             = forms.CharField(required=False, label="Town")
    province         = forms.CharField(required=False, label="Province")
    code             = forms.CharField(required=False, label="Postal Code")

    branch = forms.ModelChoiceField(
        queryset=EnrollmentBranch.objects.all().order_by('name'),
        empty_label="Select Branch",
        label="Branch"
    )

    assigned_scheme = forms.ModelChoiceField(
        queryset=SchemeModel.objects.filter(active=True).select_related('branch').order_by('name'),
        widget=SchemeBranchSelect,
        required=False,
        empty_label="Select branch first",
        label="Assigned Scheme"
    )

    generate_enrollment_link = forms.BooleanField(
        required=False,
        label="Generate client signup link after saving"
    )

    shorten_enrollment_link = forms.BooleanField(
        required=False,
        initial=True,
        label="Use a shorter share link"
    )

    is_agent_profile = forms.BooleanField(
        required=False,
        label="Create or update linked agent profile"
    )

    agent_scheme = forms.ModelChoiceField(
        queryset=SchemeModel.objects.filter(active=True).select_related('branch').order_by('name'),
        widget=SchemeBranchSelect,
        empty_label="Use assigned scheme",
        required=False,
        label="Agent Scheme"
    )

    agent_code = forms.CharField(
        required=False,
        max_length=20,
        label="Agent Code"
    )

    agent_commission_percentage = forms.DecimalField(
        required=False,
        max_digits=5,
        decimal_places=2,
        label="Agent Commission %"
    )

    agent_commission_rand_value = forms.DecimalField(
        required=False,
        max_digits=10,
        decimal_places=2,
        label="Agent Commission Amount"
    )

    agent_notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 3}),
        label="Agent Notes"
    )

    enrollment_scheme = forms.ModelChoiceField(
        queryset=SchemeModel.objects.filter(active=True).select_related('branch').order_by('name'),
        widget=SchemeBranchSelect,
        empty_label="Select branch first",
        required=False,
        label="Signup Link Scheme"
    )

    security_groups = forms.ModelMultipleChoiceField(
        queryset=Group.objects.all(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="What access does the user need?"
    )

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'username', 'password', 'email', 'is_active']

    @staticmethod
    def _match_enrollment_branch(legacy_branch):
        if not legacy_branch:
            return None

        if legacy_branch.code:
            matched = EnrollmentBranch.objects.filter(code=legacy_branch.code).first()
            if matched:
                return matched

        return EnrollmentBranch.objects.filter(name__iexact=legacy_branch.name).first()

    @staticmethod
    def _match_legacy_branch(enrollment_branch):
        if not enrollment_branch:
            return None

        if enrollment_branch.code:
            matched = LegacyBranch.objects.filter(code=enrollment_branch.code).first()
            if matched:
                return matched

        return LegacyBranch.objects.filter(name__iexact=enrollment_branch.name).first()

    @staticmethod
    def _sync_profile_fields(profile, values):
        profile_field_names = {field.name for field in profile._meta.fields}
        for field_name, value in values.items():
            if field_name in profile_field_names:
                setattr(profile, field_name, value)

    def __init__(self, *args, acting_user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.acting_user = acting_user
        self._is_branch_scoped = bool(
            acting_user
            and not (acting_user.is_superuser or user_has_role(acting_user, 'Administrator', 'Superuser'))
            and user_has_role(acting_user, 'Branch Owner')
        )
        self.acting_branch_id = getattr(acting_user, 'branch_id', None) if self._is_branch_scoped else None

        canonical_groups = []
        role_pool = BRANCH_OWNER_ASSIGNABLE_ROLES if self._is_branch_scoped else CANONICAL_ROLE_HIERARCHY
        for role_name in role_pool:
            group, _ = Group.objects.get_or_create(name=role_name)
            canonical_groups.append(group.pk)
        self.fields['security_groups'].queryset = Group.objects.filter(pk__in=canonical_groups).order_by('name')

        if self._is_branch_scoped:
            if self.acting_branch_id:
                self.fields['branch'].queryset = EnrollmentBranch.objects.filter(pk=self.acting_branch_id)
                self.fields['branch'].initial = acting_user.branch
                self.fields['branch'].empty_label = None
                branch_schemes = SchemeModel.objects.filter(
                    active=True,
                    branch_id=self.acting_branch_id,
                ).select_related('branch').order_by('name')
            else:
                self.fields['branch'].queryset = EnrollmentBranch.objects.none()
                branch_schemes = SchemeModel.objects.none()
            self.fields['assigned_scheme'].queryset = branch_schemes
            self.fields['agent_scheme'].queryset = branch_schemes
            self.fields['enrollment_scheme'].queryset = branch_schemes

        selected_branch_id = None
        if self.is_bound:
            selected_branch_id = self.data.get('branch') or (str(self.acting_branch_id) if self.acting_branch_id else None)
        elif self.acting_branch_id:
            selected_branch_id = str(self.acting_branch_id)

        self.fields['enrollment_scheme'].help_text = "The generated client signup link will open this scheme's enrollment flow."
        self.fields['generate_enrollment_link'].help_text = "Use the selected branch and scheme to generate a public enrollment link for this user or agent."
        self.fields['shorten_enrollment_link'].help_text = "Creates a shorter link through Bitly or TinyURL to make sharing easier."
        self.fields['is_agent_profile'].help_text = "Turn this on to keep the linked agent record in sync from this screen."
        self.fields['agent_scheme'].help_text = "If left blank, the assigned scheme will be used for the linked agent profile."

        # Prefill profile fields on edit
        if self.instance and self.instance.pk:
            if getattr(self.instance, 'branch', None):
                self.fields['branch'].initial = self.instance.branch

            # Prefill directly from User model fields first, then UserProfile fallback
            if getattr(self.instance, 'phone', ''):
                self.fields['cell_no'].initial = self.instance.phone
            if getattr(self.instance, 'address', ''):
                self.fields['physical_address'].initial = self.instance.address
            if getattr(self.instance, 'city', ''):
                self.fields['town'].initial = self.instance.city
            if getattr(self.instance, 'state', ''):
                self.fields['province'].initial = self.instance.state
            if getattr(self.instance, 'postal_code', ''):
                self.fields['code'].initial = self.instance.postal_code

            try:
                profile = self.instance.userprofile
                if not self.fields['branch'].initial:
                    self.fields['branch'].initial = self._match_enrollment_branch(profile.branch)
                for field_name in ('id_number', 'cell_no', 'physical_address', 'street', 'town', 'province', 'code'):
                    profile_val = getattr(profile, field_name, '')
                    if profile_val and not self.fields[field_name].initial:
                        self.fields[field_name].initial = profile_val
            except UserProfile.DoesNotExist:
                pass

            self.fields['assigned_scheme'].initial = self.instance.assigned_schemes.first()
            self.fields['security_groups'].initial = self.instance.groups.all()
            self.fields['is_active'].initial = self.instance.is_active

            try:
                agent = self.instance.agent
            except (AttributeError, ObjectDoesNotExist):
                agent = None
            if agent and not self.fields['cell_no'].initial and agent.contact_number:
                self.fields['cell_no'].initial = agent.contact_number
            if agent and agent.scheme:
                self.fields['enrollment_scheme'].initial = agent.scheme
            elif self.instance.assigned_schemes.count() == 1:
                self.fields['enrollment_scheme'].initial = self.instance.assigned_schemes.first()

            if agent:
                self.fields['is_agent_profile'].initial = True
                self.fields['agent_scheme'].initial = agent.scheme
                self.fields['agent_code'].initial = agent.code
                if not self.fields['code'].initial and agent.postal_code:
                    self.fields['code'].initial = agent.postal_code
                self.fields['agent_commission_percentage'].initial = agent.commission_percentage
                self.fields['agent_commission_rand_value'].initial = agent.commission_rand_value
                self.fields['agent_notes'].initial = agent.notes

        if not selected_branch_id and self.fields['branch'].initial:
            selected_branch_id = str(self.fields['branch'].initial.pk)

        for field_name, default_placeholder in (
            ('assigned_scheme', 'Select a scheme'),
            ('enrollment_scheme', 'Select scheme for signup link'),
            ('agent_scheme', 'Select scheme for linked agent'),
        ):
            widget = self.fields[field_name].widget
            widget.attrs['data-default-placeholder'] = default_placeholder
            widget.attrs['data-branch-placeholder'] = 'Select branch first'
            if not selected_branch_id:
                widget.attrs['disabled'] = 'disabled'
            elif 'disabled' in widget.attrs:
                del widget.attrs['disabled']

    def clean_email(self):
        email = (self.cleaned_data.get('email') or '').strip().lower()
        if not email:
            raise ValidationError("Email address is required so the user can reset their password.")
        qs = User.objects.filter(email__iexact=email)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError("A user with this email address already exists.")
        return email

    def clean_cell_no(self):
        raw = (self.cleaned_data.get('cell_no') or '').strip()
        digits = re.sub(r'\D', '', raw)
        if digits.startswith('27') and len(digits) == 11:
            normalized = f'0{digits[2:]}'
        elif digits.startswith('0') and len(digits) == 10:
            normalized = digits
        else:
            raise ValidationError(
                "Enter a valid 10-digit South African cell number (e.g. 0821234567 or +27821234567)."
            )

        qs = User.objects.exclude(pk=self.instance.pk) if (self.instance and self.instance.pk) else User.objects.all()
        variants = {normalized, f'27{normalized[1:]}', f'+27{normalized[1:]}'}
        if qs.filter(phone__in=variants).exists():
            raise ValidationError("A user with this cell number already exists.")
        for existing_phone in qs.exclude(phone='').values_list('phone', flat=True):
            ex_digits = re.sub(r'\D', '', str(existing_phone or ''))
            if ex_digits.startswith('27') and len(ex_digits) == 11:
                ex_digits = f'0{ex_digits[2:]}'
            if ex_digits == normalized:
                raise ValidationError("A user with this cell number already exists.")

        return normalized

    def clean_password(self):
        password = self.cleaned_data.get('password')
        if password and not is_strong_password(password):
            raise ValidationError(
                "Password must be at least 8 characters long and include uppercase, lowercase, number, and special character."
            )
        return password

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get("password")
        confirm = cleaned_data.get("confirm_password")
        branch = cleaned_data.get('branch')
        assigned_scheme = cleaned_data.get('assigned_scheme')
        generate_enrollment_link = cleaned_data.get('generate_enrollment_link')
        enrollment_scheme = cleaned_data.get('enrollment_scheme')
        is_agent_profile = cleaned_data.get('is_agent_profile')
        agent_scheme = cleaned_data.get('agent_scheme')
        selected_groups = cleaned_data.get('security_groups') or []

        if not is_agent_profile and any(group.name == 'Agent' for group in selected_groups):
            is_agent_profile = True
            cleaned_data['is_agent_profile'] = True

        if is_agent_profile:
            agent_group = Group.objects.filter(name='Agent').first()
            if agent_group and all(group.pk != agent_group.pk for group in selected_groups):
                cleaned_data['security_groups'] = Group.objects.filter(
                    pk__in=[group.pk for group in selected_groups] + [agent_group.pk]
                )
                selected_groups = cleaned_data['security_groups']

        if not (self.instance and self.instance.pk) and not password:
            self.add_error('password', 'Password is required when creating a new user.')

        if password and not confirm:
            self.add_error('confirm_password', 'Please confirm the password.')
        elif password and confirm and password != confirm:
            self.add_error("confirm_password", "Passwords do not match.")

        if self._is_branch_scoped:
            if not self.acting_branch_id:
                raise ValidationError("Your account must be assigned to a branch before adding or editing users.")
            if branch and branch.pk != self.acting_branch_id:
                self.add_error('branch', 'You can only add or manage users within your own branch.')
            if any(group.name not in BRANCH_OWNER_ASSIGNABLE_ROLES for group in selected_groups):
                self.add_error('security_groups', 'You can only assign Scheme Manager, Internal Admin, or Agent roles.')

        if branch and assigned_scheme and assigned_scheme.branch_id != branch.id:
            self.add_error('assigned_scheme', 'Selected scheme does not belong to the selected branch.')

        if generate_enrollment_link and not enrollment_scheme:
            if assigned_scheme:
                enrollment_scheme = assigned_scheme
                cleaned_data['enrollment_scheme'] = enrollment_scheme
            else:
                self.add_error('enrollment_scheme', 'Select the scheme to use for the generated signup link.')

        if enrollment_scheme and branch and enrollment_scheme.branch_id != branch.id:
            self.add_error('enrollment_scheme', 'Selected signup scheme does not belong to the selected branch.')

        if is_agent_profile and not agent_scheme:
            if assigned_scheme:
                cleaned_data['agent_scheme'] = assigned_scheme
                agent_scheme = assigned_scheme
            else:
                self.add_error('agent_scheme', 'Select the scheme to use for the linked agent profile.')

        if agent_scheme and branch and agent_scheme.branch_id != branch.id:
            self.add_error('agent_scheme', 'Selected agent scheme does not belong to the selected branch.')

        return cleaned_data

    def _sync_agent_profile(self, user):
        should_manage_agent = self.cleaned_data.get('is_agent_profile') or any(
            group.name == 'Agent' for group in self.cleaned_data.get('security_groups', [])
        )

        try:
            existing_agent = user.agent
        except (AttributeError, ObjectDoesNotExist):
            existing_agent = None

        if not should_manage_agent and not existing_agent:
            return

        agent = existing_agent or Agent(user=user)
        id_or_passport = (self.cleaned_data.get('id_number') or '').strip()
        agent.user = user
        agent.scheme = self.cleaned_data.get('agent_scheme') or self.cleaned_data.get('assigned_scheme')
        agent.full_name = self.cleaned_data.get('first_name', '').strip()
        agent.surname = self.cleaned_data.get('last_name', '').strip()
        agent.contact_number = self.cleaned_data.get('cell_no', '').strip()
        agent.email = self.cleaned_data.get('email', '').strip()
        agent.id_number = id_or_passport if id_or_passport.isdigit() and len(id_or_passport) == 13 else None
        agent.passport_number = id_or_passport if id_or_passport and agent.id_number is None else None
        agent.address1 = self.cleaned_data.get('physical_address', '').strip()
        agent.address2 = self.cleaned_data.get('street', '').strip()
        agent.address3 = self.cleaned_data.get('town', '').strip() or self.cleaned_data.get('province', '').strip()
        agent.postal_code = self.cleaned_data.get('code', '').strip()
        supplied_agent_code = (self.cleaned_data.get('agent_code') or '').strip()
        if supplied_agent_code:
            agent.code = supplied_agent_code
        elif existing_agent and (existing_agent.code or '').strip():
            agent.code = existing_agent.code
        agent.commission_percentage = self.cleaned_data.get('agent_commission_percentage')
        agent.commission_rand_value = self.cleaned_data.get('agent_commission_rand_value')
        agent.notes = self.cleaned_data.get('agent_notes', '').strip()
        agent.save()

    def save(self, commit=True):
        user = super().save(commit=False)
        pw = self.cleaned_data.get('password')
        if pw:
            user.set_password(pw)

        user.is_active = self.cleaned_data.get('is_active', True)
        user.branch = self.cleaned_data.get('branch')
        user.phone = (self.cleaned_data.get('cell_no') or '').strip()
        user.address = (self.cleaned_data.get('physical_address') or '').strip()
        user.city = (self.cleaned_data.get('town') or '').strip()
        user.state = (self.cleaned_data.get('province') or '').strip()
        user.postal_code = (self.cleaned_data.get('code') or '').strip()

        if commit:
            user.save()
            user.groups.set(self.cleaned_data['security_groups'])
            assigned_scheme = self.cleaned_data.get('assigned_scheme')
            user.assigned_schemes.set([assigned_scheme] if assigned_scheme else [])

            profile, _ = UserProfile.objects.get_or_create(user=user)
            self._sync_profile_fields(profile, {
                'branch': self._match_legacy_branch(self.cleaned_data['branch']),
                'id_number': self.cleaned_data['id_number'],
                'cell_no': self.cleaned_data['cell_no'],
                'physical_address': self.cleaned_data['physical_address'],
                'street': self.cleaned_data['street'],
                'town': self.cleaned_data['town'],
                'province': self.cleaned_data['province'],
                'code': self.cleaned_data['code'],
            })
            profile.save()
            self._sync_agent_profile(user)

        return user


# ─── SMS Template Form ──────────────────────────────────────────────────
class SMSTemplateForm(forms.ModelForm):
    class Meta:
        model = SMSTemplate
        fields = ['name', 'message']
        widgets = {
            'message': forms.Textarea(attrs={
                'rows': 3,
                'class': 'w-full px-4 py-2 border rounded resize-none'
            }),
        }


# ─── Group Select Form ──────────────────────────────────────────────────
class GroupSelectForm(forms.Form):
    group = forms.ModelChoiceField(
        queryset=UserGroup.objects.all(),
        label="Select Group",
        widget=forms.Select(attrs={'class':'w-full px-4 py-2 border rounded'})
    )


# ─── Plan Form ──────────────────────────────────────────────────────────
class PlanForm(forms.ModelForm):
    # Store the underwriter name directly on the plan model.
    underwriter = forms.ChoiceField(
        choices=[],
        label="Underwriter",
        required=False,
        widget=forms.Select(attrs={
            'class': 'w-full px-4 py-2 border rounded focus:ring',
        })
    )
    # Set default values for waiting period and lapse period
    waiting_period = forms.IntegerField(initial=6, help_text="Months before cover starts")
    lapse_period = forms.IntegerField(initial=2, help_text="Months before lapse")

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)

        underwriter_choices = [('', '— Select Underwriter —')]
        underwriter_choices.extend(
            (underwriter.name, underwriter.name)
            for underwriter in Underwriter.objects.order_by('name')
        )

        current_underwriter = getattr(self.instance, 'underwriter', '') if self.instance else ''
        if current_underwriter and all(value != current_underwriter for value, _ in underwriter_choices):
            underwriter_choices.append((current_underwriter, current_underwriter))

        self.fields['underwriter'].choices = underwriter_choices
        self.fields['underwriter'].initial = current_underwriter

        # Plan Code & Catalog Scope labels
        if 'template_code' in self.fields:
            self.fields['template_code'].label = 'Plan Code (Central Lookup)'
            self.fields['template_code'].required = False
        if 'plan_type_group' in self.fields:
            self.fields['plan_type_group'].label = 'Plan Type Group'
            self.fields['plan_type_group'].required = False
        if 'is_master_template' in self.fields:
            self.fields['is_master_template'].label = 'Central Master Plan Template'
            self.fields['is_master_template'].required = False
        if 'catalog_scope' in self.fields:
            self.fields['catalog_scope'].label = 'Master Plan Visibility Scope'
            self.fields['catalog_scope'].required = False
            # Branch Owners can ONLY create branch-isolated master plans (never global)
            if user is not None and not (user.is_superuser or user_has_role(user, 'Administrator')):
                self.fields['catalog_scope'].choices = [('branch', 'Branch-Specific (Own Branch Only)')]
                self.fields['catalog_scope'].initial = 'branch'
        if 'spouse_counts_as_extended' in self.fields:
            self.fields['spouse_counts_as_extended'].required = False
        if 'total_extended_and_spouse_allowed' in self.fields:
            self.fields['total_extended_and_spouse_allowed'].required = False

        # Clear 4-tier pricing labels
        if 'main_uw_premium' in self.fields:
            self.fields['main_uw_premium'].label = 'Net Risk Rate (Insurer Cost)'
        if 'binder_rate' in self.fields:
            self.fields['binder_rate'].label = 'Binder / Branch Buy Rate'
            self.fields['binder_rate'].required = False
        if 'wholesale_rate' in self.fields:
            self.fields['wholesale_rate'].label = 'Wholesale Rate (Scheme Cost)'
            self.fields['wholesale_rate'].required = False
        if 'main_premium' in self.fields:
            self.fields['main_premium'].label = 'Retail Rate (Client Premium)'

        # Role-gated pricing confidentiality:
        # - Executive / Finance: see all 4 tiers
        # - Branch Owner: hide Net Risk Rate (Insurer Cost); Binder Rate shown as Underwriting Rate
        # - Scheme Manager: hide Net Risk Rate & Binder Rate; Wholesale Rate read-only
        can_see_net_risk = True
        can_see_binder = True
        if user is not None and not user.is_superuser:
            can_see_net_risk = user_has_role(user, 'Administrator', 'Finance Officer', 'Compliance Auditor')
            can_see_binder = can_see_net_risk or user_has_role(user, 'Branch Owner')

        if not can_see_net_risk and 'main_uw_premium' in self.fields:
            self.fields.pop('main_uw_premium')
            if 'binder_rate' in self.fields:
                self.fields['binder_rate'].label = 'Underwriting Rate (Branch Cost)'
        if not can_see_binder and 'binder_rate' in self.fields:
            self.fields.pop('binder_rate')
            if 'wholesale_rate' in self.fields:
                self.fields['wholesale_rate'].widget.attrs['readonly'] = True
                self.fields['wholesale_rate'].widget.attrs['class'] = 'w-full px-4 py-2 border rounded bg-gray-100'

        if user is not None and not user.is_superuser and not user_has_role(user, 'Administrator'):
            self.fields['scheme'].queryset = get_user_accessible_schemes(user).order_by('name')

        # These values are derived from the main plan fields rendered in the UI.
        for field_name in ('premium', 'min_age', 'max_age'):
            self.fields[field_name].required = False

        if self.instance and self.instance.pk:
            self.fields['premium'].initial = self.instance.premium
            self.fields['min_age'].initial = self.instance.min_age
            self.fields['max_age'].initial = self.instance.max_age
        else:
            self.fields['premium'].initial = 0
            self.fields['min_age'].initial = 0
            self.fields['max_age'].initial = 100
    
    class Meta:
        model = SchemePlan
        fields = [
            # Plan Information
            'template_code', 'plan_type_group', 'name', 'description', 'policy_type', 'scheme', 'underwriter',

            # Policy Details & 4-Tier Pricing Ladder
            'main_cover', 'main_uw_cover',
            'main_uw_premium', 'binder_rate', 'wholesale_rate', 'main_premium',
            'main_age_from', 'main_age_to', 'waiting_period', 'lapse_period',
            'spouses_allowed', 'children_allowed', 'extended_allowed',
            'spouse_counts_as_extended', 'total_extended_and_spouse_allowed',

            # Fee Distribution
            'admin_fee', 'cash_payout', 'agent_commission', 'office_fee',
            'scheme_fee', 'manager_fee', 'loyalty_programme', 'other_fees',
            
            # Terms & Conditions
            'terms_text', 'terms_pdf',

            # Other Settings
            'is_active', 'is_diy_visible', 'is_master_template', 'catalog_scope',

            # Age range (if you want min/max age outside policy details)
            'min_age', 'max_age',

            # Premium (if you want it outside policy details)
            'premium',
        ]
        widgets = {
            'template_code': forms.TextInput(attrs={'class':'w-full px-4 py-2 border rounded font-mono uppercase', 'placeholder': 'e.g. CNTFAM1864R10K'}),
            'plan_type_group': forms.TextInput(attrs={'class':'w-full px-4 py-2 border rounded', 'placeholder': 'e.g. CLIENTELE FAMILY'}),
            'name': forms.TextInput(attrs={'class':'w-full px-4 py-2 border rounded'}),
            'description': forms.Textarea(attrs={'class':'w-full px-4 py-2 border rounded', 'rows': 2}),
            'policy_type': forms.Select(attrs={'class':'w-full border rounded'}),
            'catalog_scope': forms.Select(attrs={'class':'w-full border rounded'}),
            'premium': forms.NumberInput(attrs={'class':'w-full px-4 py-2 border rounded'}),
            'scheme': forms.Select(attrs={'class':'w-full border rounded'}),
            'min_age': forms.NumberInput(attrs={'class':'w-full px-4 py-2 border rounded'}),
            'max_age': forms.NumberInput(attrs={'class':'w-full px-4 py-2 border rounded'}),
            'terms_text': forms.Textarea(attrs={'class':'w-full px-4 py-2 border rounded', 'rows': 4}),
            'terms_pdf': forms.ClearableFileInput(attrs={'class':'w-full px-4 py-2'}),
            'is_diy_visible': forms.CheckboxInput(attrs={'class':'h-4 w-4 text-blue-600'}),
            'is_master_template': forms.CheckboxInput(attrs={'class':'h-4 w-4 text-indigo-600'}),
            'spouse_counts_as_extended': forms.CheckboxInput(attrs={'class':'h-4 w-4 text-amber-600'}),
        }

    def clean(self):
        cleaned = super().clean()
        name = cleaned.get("name")
        scheme = cleaned.get("scheme")

        if cleaned.get('premium') in (None, ''):
            cleaned['premium'] = cleaned.get('main_premium') or 0
        if cleaned.get('min_age') in (None, ''):
            cleaned['min_age'] = cleaned.get('main_age_from') if cleaned.get('main_age_from') is not None else 0
        if cleaned.get('max_age') in (None, ''):
            cleaned['max_age'] = cleaned.get('main_age_to') if cleaned.get('main_age_to') is not None else 100

        if name and scheme:
            qs = Plan.objects.filter(name=name, scheme=scheme)
            if self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise forms.ValidationError("A plan with this name already exists under the selected scheme.")

        return cleaned

    def save(self, commit=True):
        plan = super().save(commit=False)
        plan.premium = self.cleaned_data.get('premium') or self.cleaned_data.get('main_premium') or 0
        plan.min_age = self.cleaned_data.get('min_age')
        if plan.min_age in (None, ''):
            plan.min_age = self.cleaned_data.get('main_age_from') or 0
        plan.max_age = self.cleaned_data.get('max_age')
        if plan.max_age in (None, ''):
            plan.max_age = self.cleaned_data.get('main_age_to') or 100

        if commit:
            plan.save()
            self.save_m2m()
        return plan



# ─── Plan Member Tier ───────────────────────────────────────────────────
from django import forms
from django.core.exceptions import ValidationError
from settings_app.models import PlanMemberTier

USER_TYPE_CHOICES = [
    ('Main', 'Main Member'),
    ('Spouse', 'Spouse'),
    ('Child', 'Child'),
    ('Extended', 'Extended Family'),
]

class PlanMemberTierForm(forms.ModelForm):
    class Meta:
        model = PlanMemberTier
        fields = [
            'user_type', 'age_from', 'age_to',
            'cover', 'premium', 'underwriter_cover',
            'underwriter_premium'
        ]
        widgets = {
            'user_type': forms.Select(choices=USER_TYPE_CHOICES, attrs={'class':'w-full border rounded'}),
            'age_from': forms.NumberInput(attrs={'class':'w-full border rounded', 'min': 0}),
            'age_to': forms.NumberInput(attrs={'class':'w-full border rounded', 'min': 0}),
            'cover': forms.NumberInput(attrs={'class':'w-full border rounded', 'min': 0}),
            'premium': forms.NumberInput(attrs={'class':'w-full border rounded', 'min': 0}),
            'underwriter_cover': forms.NumberInput(attrs={'class':'w-full border rounded', 'min': 0}),
            'underwriter_premium': forms.NumberInput(attrs={'class':'w-full border rounded', 'min': 0}),
            
        }

    def clean(self):
        cleaned = super().clean()
        age_from = cleaned.get('age_from')
        age_to = cleaned.get('age_to')
        if age_from is not None and age_to is not None and age_from > age_to:
            raise ValidationError("Age 'from' must be less than or equal to age 'to'.")
        return cleaned


from django import forms
from django.forms import BaseInlineFormSet, inlineformset_factory
from django.core.exceptions import ValidationError
from schemes.models import Plan
from settings_app.models import PlanMemberTier
from settings_app.forms import PlanMemberTierForm  # adjust if it's in same file

class BasePlanMemberTierFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        
        # Check if we have at least one valid form
        if not any(form.is_valid() and form.cleaned_data and not form.cleaned_data.get('DELETE', False) 
                  for form in self.forms):
            return
            
        # Track user types to ensure we don't have duplicates for the same age range
        user_type_age_ranges = {}
        
        for form in self.forms:
            if self.can_delete and self._should_delete_form(form):
                continue
                
            if form.is_valid() and form.cleaned_data:
                user_type = form.cleaned_data.get('user_type')
                age_from = form.cleaned_data.get('age_from')
                age_to = form.cleaned_data.get('age_to')
                
                if not user_type or age_from is None or age_to is None:
                    continue
                    
                # Check for overlapping age ranges for the same user type
                key = user_type
                if key in user_type_age_ranges:
                    for existing_range in user_type_age_ranges[key]:
                        existing_from, existing_to = existing_range
                        
                        # Check if ranges overlap (modified to allow adjacent ranges)
                        # Allow ranges that only touch at endpoints (e.g., 0-1 and 1-5)
                        if (age_from < existing_to and age_to > existing_from):
                            form.add_error('age_from', 'Age ranges for the same user type cannot overlap')
                            break
                    
                    # Add this range
                    user_type_age_ranges[key].append((age_from, age_to))
                else:
                    user_type_age_ranges[key] = [(age_from, age_to)]
                    
                # Validate age range
                if age_from > age_to:
                    form.add_error('age_from', 'Age from must be less than or equal to age to')

PlanMemberTierFormSet = inlineformset_factory(
    SchemePlan,
    PlanMemberTier,
    form=PlanMemberTierForm,
    formset=BasePlanMemberTierFormSet,
    extra=8,  # Fixed number of empty forms for consistent UI
    can_delete=True  # Allow deletion of tiers
)


# ─── Plan Import Form ───────────────────────────────────────────────────
class PlanImportForm(forms.Form):
    scheme = forms.ModelChoiceField(
        queryset=SchemeModel.objects.all(),
        widget=forms.Select(attrs={'class':'w-full border rounded px-3 py-2'}),
        label="Target Scheme",
    )
    file = forms.FileField(
        widget=forms.ClearableFileInput(attrs={'class':'w-full'}),
        help_text=(
            "Upload CSV with columns: "
            "'name', 'description', 'policy_type', 'underwriter', 'main_cover', 'main_premium',"
            "main_uw_cover,main_uw_premium,main_age_from,main_age_to,"
            "admin_fee,cash_payout,agent_commission,office_fee,"
            "scheme_fee,manager_fee,loyalty_programme,other_fees,"
            "waiting_period,lapse_period,spouses_allowed,children_allowed,extended_allowed"
        ),
    )
