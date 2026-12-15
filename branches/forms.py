from django import forms

from .banks import configure_bank_choice_field
from .models import Bank, Branch


class BranchForm(forms.ModelForm):
    bank = forms.ModelChoiceField(
        queryset=Bank.objects.all().order_by("name"),
        required=True,
    )
    bank_branch_code = forms.CharField(
        required=False,
        label="Bank Universal Branch Code",
        widget=forms.TextInput(
            attrs={
                "readonly": "readonly",
                "id": "id_bank_branch_code",
                "placeholder": "Auto-filled from selected bank",
            }
        ),
    )

    class Meta:
        model = Branch
        fields = [
            "name", "code", "phone", "cell",
            "physical_address", "street", "town",
            "province", "region", "postal_code",
            "bank", "bank_branch_code", "account_no",
        ]
        labels = {
            "code": "Branch Code",
        }
        widgets = {
            "code": forms.TextInput(attrs={"placeholder": "e.g. LGGS, TFSG"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        configure_bank_choice_field(
            self.fields["bank"],
            widget_attrs={"id": "id_bank", "class": "w-full px-3 py-2 border rounded bank-select"},
        )
        if self.instance and self.instance.pk and self.instance.bank:
            self.fields["bank"].initial = self.instance.bank
            self.fields["bank_branch_code"].initial = self.instance.bank.branch_code

    def clean(self):
        cleaned = super().clean()
        cleaned["code"] = (cleaned.get("code") or "").strip()
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.code = (instance.code or "").strip()
        if commit:
            instance.save()
        return instance
