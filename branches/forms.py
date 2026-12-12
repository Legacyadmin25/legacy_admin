from django import forms

from .banks import configure_bank_choice_field
from .models import Bank, Branch


class BranchForm(forms.ModelForm):
    bank = forms.ModelChoiceField(
        queryset=Bank.objects.all().order_by("name"),
        required=True,
    )

    class Meta:
        model = Branch
        fields = [
            "name", "code", "phone", "cell",
            "physical_address", "street", "town",
            "province", "region", "postal_code",
            "bank", "account_no",
        ]
        widgets = {
            "code": forms.TextInput(attrs={"readonly": "readonly"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        configure_bank_choice_field(
            self.fields["bank"],
            widget_attrs={"id": "id_bank", "class": "w-full px-3 py-2 border rounded bank-select"},
        )
        if self.instance and self.instance.pk and self.instance.bank:
            self.fields["bank"].initial = self.instance.bank
            if not (self.instance.code or "").strip():
                self.fields["code"].initial = self.instance.bank.branch_code

    def clean(self):
        cleaned = super().clean()
        bank = cleaned.get("bank")
        if bank and not (cleaned.get("code") or "").strip():
            cleaned["code"] = bank.branch_code
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        if instance.bank and not (instance.code or "").strip():
            instance.code = instance.bank.branch_code
        if commit:
            instance.save()
        return instance
