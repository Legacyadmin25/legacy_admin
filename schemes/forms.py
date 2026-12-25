from django import forms
from .models import Scheme
from branches.banks import configure_bank_choice_field
from branches.models import Bank

class SchemeForm(forms.ModelForm):
    class Meta:
        model = Scheme
        fields = [
            'branch', 'name', 'prefix', 'registration_no', 'fsp_number',
            'owner_first_name', 'owner_last_name',
            'logo', 'terms',
            'bank', 'branch_code', 'account_no', 'account_type', 'easypay_biller_code',
            'address', 'city', 'province', 'postal_code',
            'allow_auto_policy_number', 'bypass_otp', 'allow_direct_retail_pricing',
            'allow_eft', 'allow_easypay', 'allow_debit_order', 'allow_payfast',
            'billing_paid_by_branch', 'active',
            'phone', 'email',
        ]
        widgets = {
            'terms': forms.Textarea(attrs={'rows': 3, 'class': 'w-full px-4 py-2 border rounded'}),
            'allow_auto_policy_number': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'bypass_otp': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-orange-600'}),
            'allow_direct_retail_pricing': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-emerald-600'}),
            'allow_eft': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'allow_easypay': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'allow_debit_order': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'allow_payfast': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-emerald-600'}),
            'billing_paid_by_branch': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-amber-600'}),
            'active': forms.CheckboxInput(attrs={'class': 'form-checkbox h-5 w-5 text-blue-600'}),
            'bank': forms.Select(attrs={'class': 'w-full px-4 py-2 border rounded bank-select'}),
            'branch_code': forms.TextInput(attrs={'class': 'w-full px-4 py-2 border rounded bg-gray-100', 'readonly': True}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        
        # Configure alphabetically ordered SA banks with data-branch-code attributes
        configure_bank_choice_field(
            self.fields['bank'],
            widget_attrs={'class': 'w-full px-4 py-2 border rounded bank-select'},
        )
        
        # Set initial values
        if self.instance:
            # If bank is not set but bank_name exists, try to find a matching bank
            if not self.instance.bank and hasattr(self.instance, 'bank_name') and self.instance.bank_name:
                try:
                    bank = Bank.objects.filter(name__iexact=self.instance.bank_name).first()
                    if bank:
                        self.instance.bank = bank
                        self.initial['bank'] = bank.id
                        self.initial['branch_code'] = bank.branch_code
                except Exception as e:
                    print(f"Error setting initial bank: {e}")
            
            # Set branch code from bank if available
            if self.instance.bank:
                self.initial['branch_code'] = self.instance.bank.branch_code
    
    def clean(self):
        cleaned_data = super().clean()
        bank = cleaned_data.get('bank')
        
        # Update branch code when bank is selected
        if bank:
            cleaned_data['branch_code'] = bank.branch_code
        
        return cleaned_data
    
    def save(self, commit=True):
        instance = super().save(commit=False)
        
        # Ensure branch_code is set from bank
        if instance.bank:
            instance.branch_code = instance.bank.branch_code
        
        if commit:
            instance.save()
        
        return instance


class SchemeProfileForm(forms.ModelForm):
    """Self-service form allowing Scheme Managers to update branding, contact info, address, bank details, and terms."""

    ALLOWED_LOGO_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}
    MAX_LOGO_BYTES = 5 * 1024 * 1024

    class Meta:
        model = Scheme
        fields = [
            'logo',
            'owner_first_name', 'owner_last_name',
            'phone', 'email', 'extra_email',
            'address', 'city', 'village', 'province', 'postal_code', 'country',
            'bank', 'branch_code', 'account_no', 'account_type',
            'terms',
        ]
        widgets = {
            'logo': forms.FileInput(attrs={
                'accept': 'image/png,image/jpeg,image/webp,image/gif',
                'class': 'block w-full text-sm text-slate-200 file:mr-4 file:rounded-lg file:border-0 file:bg-blue-600 file:px-4 file:py-2 file:text-xs file:font-semibold file:text-white hover:file:bg-blue-500 cursor-pointer',
            }),
            'owner_first_name': forms.TextInput(attrs={'placeholder': 'e.g. Thabo'}),
            'owner_last_name': forms.TextInput(attrs={'placeholder': 'e.g. Mokoena'}),
            'phone': forms.TextInput(attrs={'placeholder': 'e.g. 0821234567'}),
            'email': forms.EmailInput(attrs={'placeholder': 'e.g. info@scheme.co.za'}),
            'extra_email': forms.EmailInput(attrs={'placeholder': 'Optional secondary email'}),
            'address': forms.TextInput(attrs={'placeholder': 'Street address / building'}),
            'city': forms.TextInput(attrs={'placeholder': 'Town / City'}),
            'village': forms.TextInput(attrs={'placeholder': 'Suburb / Village (optional)'}),
            'postal_code': forms.TextInput(attrs={'placeholder': 'e.g. 2000'}),
            'country': forms.TextInput(attrs={'placeholder': 'South Africa'}),
            'branch_code': forms.TextInput(attrs={'readonly': True, 'placeholder': 'Auto-filled from bank'}),
            'account_no': forms.TextInput(attrs={'placeholder': 'e.g. 62012345678'}),
            'terms': forms.Textarea(attrs={'rows': 4, 'placeholder': 'Scheme policy terms & client notices (optional)'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        configure_bank_choice_field(
            self.fields['bank'],
            widget_attrs={'class': 'bank-select'},
        )
        self.fields['account_no'].required = False
        self.fields['account_type'].required = False
        if self.instance and self.instance.bank_id:
            self.initial['branch_code'] = self.instance.bank.branch_code

    def clean(self):
        cleaned_data = super().clean()
        bank = cleaned_data.get('bank')
        if bank:
            cleaned_data['branch_code'] = bank.branch_code
        if not (cleaned_data.get('account_no') or '').strip() and self.instance and self.instance.pk:
            cleaned_data['account_no'] = self.instance.account_no
        if not cleaned_data.get('account_type') and self.instance and self.instance.pk:
            cleaned_data['account_type'] = self.instance.account_type
        return cleaned_data

    def clean_logo(self):
        logo = self.cleaned_data.get('logo')
        if not logo or not hasattr(logo, 'name'):
            return logo
        import os
        ext = os.path.splitext(logo.name)[1].lower()
        if ext and ext not in self.ALLOWED_LOGO_EXTENSIONS:
            raise forms.ValidationError('Please upload a PNG, JPG, WebP, or GIF image file.')
        size = getattr(logo, 'size', 0) or 0
        if size > self.MAX_LOGO_BYTES:
            raise forms.ValidationError('Logo image must be 5 MB or smaller.')
        return logo
