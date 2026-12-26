from datetime import date, datetime

from django import forms
from django.utils import timezone
from django.core.exceptions import ValidationError
from .models import Payment, PaymentReceipt, PaymentImport, ImportRecord
from .utils.policy_utils import get_billing_start_date


def _add_months(dt: date, offset: int) -> date:
    """Return the first day of the month shifted by `offset` months from `dt`."""
    total = (dt.year * 12 + (dt.month - 1)) + offset
    return date(total // 12, (total % 12) + 1, 1)


def _parse_month_value(value):
    """Parse a date or YYYY-MM / YYYY-MM-DD string into the 1st of that month, or None."""
    if isinstance(value, datetime):
        return value.date().replace(day=1)
    if isinstance(value, date):
        return value.replace(day=1)
    text = str(value or '').strip()
    if not text:
        return None
    for fmt in ('%Y-%m-%d', '%Y-%m'):
        try:
            return datetime.strptime(text, fmt).date().replace(day=1)
        except ValueError:
            continue
    return None


def get_next_unpaid_cover_month(paid_months=None, start_month=None) -> date:
    """
    Return the earliest unpaid cover month starting from `start_month`
    (defaults to LEGACYCORE_BILLING_START_DATE, i.e. 1 January 2027).
    """
    normalized_paid = {
        m for m in (_parse_month_value(val) for val in (paid_months or ())) if m
    }
    base = _parse_month_value(start_month) or get_billing_start_date().replace(day=1)
    for offset in range(24):
        candidate = _add_months(base, offset)
        if candidate not in normalized_paid:
            return candidate
    return base


def build_cover_month_choices(paid_months=None, anchor_month=None) -> list[tuple[str, str]]:
    """
    Build `<select>` choices for Cover Month from billing start through 14 months ahead.
    Marks months already allocated to this policy with `(Paid)`.
    """
    normalized_paid = {
        m for m in (_parse_month_value(val) for val in (paid_months or ())) if m
    }
    billing_start_month = get_billing_start_date().replace(day=1)
    today_month = _parse_month_value(anchor_month) or timezone.now().date().replace(day=1)
    first_month = max(billing_start_month, _add_months(today_month, -6))
    last_month = _add_months(max(today_month, billing_start_month), 14)

    choices: list[tuple[str, str]] = []
    cur = first_month
    while cur <= last_month:
        label = cur.strftime('%B %Y')
        if cur in normalized_paid:
            label = f'{label} (Paid)'
        choices.append((cur.strftime('%Y-%m-%d'), label))
        cur = _add_months(cur, 1)
    return choices


class PaymentForm(forms.ModelForm):
    coverage_month = forms.CharField(
        required=True,
        widget=forms.Select(attrs={'class': 'form-control'}),
    )

    class Meta:
        model = Payment
        fields = ['amount', 'date', 'payment_method', 'status', 'reference_number', 'notes']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
            'amount': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
            'payment_method': forms.Select(attrs={'class': 'form-control'}),
            'status': forms.Select(attrs={'class': 'form-control'}),
            'reference_number': forms.TextInput(attrs={'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
        }

    def __init__(self, *args, paid_months=None, **kwargs):
        super().__init__(*args, **kwargs)
        normalized_paid = {
            m for m in (_parse_month_value(val) for val in (paid_months or ())) if m
        }
        default_month = get_next_unpaid_cover_month(normalized_paid)
        init_val = _parse_month_value(self.initial.get('coverage_month')) or default_month

        choices = build_cover_month_choices(paid_months=normalized_paid)
        init_key = init_val.strftime('%Y-%m-%d')
        if init_key not in {k for k, _ in choices}:
            init_label = init_val.strftime('%B %Y')
            if init_val in normalized_paid:
                init_label = f'{init_label} (Paid)'
            choices.append((init_key, init_label))
            choices.sort(key=lambda pair: pair[0])

        self.fields['coverage_month'].widget.choices = choices
        self.fields['coverage_month'].initial = init_key
        self.initial['coverage_month'] = init_key
        self.fields['status'].initial = self.initial.get('status', 'COMPLETED')

    def clean_amount(self):
        amount = self.cleaned_data.get('amount')
        if amount <= 0:
            raise ValidationError("Payment amount must be greater than zero.")
        return amount

    def clean_date(self):
        dt = self.cleaned_data.get('date')
        if dt and dt > timezone.now().date():
            raise ValidationError("Payment date cannot be in the future.")
        return dt

    def clean_coverage_month(self):
        parsed = _parse_month_value(self.cleaned_data.get('coverage_month'))
        if not parsed:
            raise ValidationError('Select a valid cover month.')
        return parsed

class PaymentReceiptForm(forms.ModelForm):
    class Meta:
        model = PaymentReceipt
        fields = ['receipt_number']
        widgets = {
            'receipt_number': forms.TextInput(attrs={'class': 'form-control'}),
        }
    
    def clean_receipt_number(self):
        receipt_number = self.cleaned_data.get('receipt_number')
        if PaymentReceipt.objects.filter(receipt_number=receipt_number).exists():
            raise ValidationError("This receipt number already exists. Please use a unique number.")
        return receipt_number

class PaymentFilterForm(forms.Form):
    start_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'})
    )
    end_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'})
    )
    payment_method = forms.ChoiceField(
        required=False,
        choices=[('', 'All Methods')] + Payment.PAYMENT_METHODS,
        widget=forms.Select(attrs={'class': 'form-control'})
    )
    status = forms.ChoiceField(
        required=False,
        choices=[('', 'All Statuses')] + Payment.PAYMENT_STATUS,
        widget=forms.Select(attrs={'class': 'form-control'})
    )
    min_amount = forms.DecimalField(
        required=False,
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'placeholder': 'Min Amount'})
    )
    max_amount = forms.DecimalField(
        required=False,
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'placeholder': 'Max Amount'})
    )
    search = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Search by name, ID, DOB, policy or reference'})
    )

class PaymentImportForm(forms.ModelForm):
    class Meta:
        model = PaymentImport
        fields = ['import_type', 'file', 'notes']
        widgets = {
            'import_type': forms.Select(attrs={'class': 'form-control'}),
            'file': forms.FileInput(attrs={'class': 'form-control'}),
            'notes': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
        }
    
    def clean_file(self):
        file = self.cleaned_data.get('file')
        import_type = self.cleaned_data.get('import_type')
        
        if not file:
            return file
            
        # Validate file extension based on import type
        if import_type == 'EASYPAY':
            if not (file.name.endswith('.csv') or file.name.endswith('.txt')):
                raise ValidationError("EasyPay imports must be CSV or TXT files.")
        elif import_type == 'LINKSERV':
            if not (file.name.endswith('.xlsx') or file.name.endswith('.xls')):
                raise ValidationError("Linkserv imports must be Excel files.")
                
        return file
