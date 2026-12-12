"""
South African registered banks, official 6-digit universal branch codes,
idempotent synchronization helpers, and reusable bank select widgets.
"""

from django import forms


# Official South African banks and universal EFT/debit-order branch codes:
# (canonical_name, universal_branch_code, legacy_aliases)
SOUTH_AFRICAN_BANKS = (
    ("ABSA", "632005", ("ABSA Bank", "Absa Bank", "ABSA Bank Limited")),
    ("Access Bank South Africa", "410105", ("Access Bank", "Grobank", "Bank of Athens", "South African Bank of Athens")),
    ("African Bank", "430000", ("African Bank Limited",)),
    ("Albaraka Bank", "800000", ("Al Baraka Bank", "Albaraka Bank Limited")),
    ("Bank Zero", "888000", ("Bank Zero Mutual Bank",)),
    ("Bidvest Bank", "462005", ("Bidvest Bank Limited",)),
    ("Capitec Bank", "470010", ("Capitec",)),
    ("Capitec Business (Mercantile)", "450105", ("Capitec Business", "Mercantile Bank", "Capitec Business Bank")),
    ("Citibank South Africa", "350005", ("Citibank", "Citibank N.A.")),
    ("Discovery Bank", "679000", ("Discovery",)),
    ("Finbond Mutual Bank", "589000", ("Finbond",)),
    ("FNB", "250655", ("First National Bank", "FNB (First National Bank)")),
    ("Grindrod Bank", "584000", ("Grindrod Bank Limited",)),
    ("Habib Overseas Bank", "700005", ("Habib Overseas Bank Limited",)),
    ("HBZ Bank", "570126", ("HBZ Bank Limited",)),
    ("HSBC Bank South Africa", "587000", ("HSBC Bank", "HSBC")),
    ("Investec Bank", "580105", ("Investec", "Investec Bank Limited")),
    ("J.P. Morgan Chase Bank", "432000", ("JP Morgan Chase Bank", "JPMorgan Chase", "JP Morgan")),
    ("Nedbank", "198765", ("Nedbank Limited",)),
    ("OM Bank (Old Mutual Bank)", "352000", ("OM Bank", "Old Mutual Bank", "OM Bank Limited")),
    ("Postbank (SA Post Bank)", "460005", ("SA Post Bank", "Postbank", "South African Postbank")),
    ("Rand Merchant Bank (RMB)", "261251", ("RMB",)),
    ("RMB Private Bank", "222026", ()),
    ("Sasfin Bank", "683000", ("Sasfin Bank Limited",)),
    ("Standard Bank", "051001", ("Standard Bank of South Africa",)),
    ("Standard Chartered Bank", "730020", ()),
    ("State Bank of India", "801000", ("SBI",)),
    ("TymeBank", "678910", ("Tyme Bank",)),
    ("Ubank", "431010", ("UBank",)),
)


def _alias_lookup_map():
    lookup = {}
    for canonical, code, aliases in SOUTH_AFRICAN_BANKS:
        lookup[canonical.lower()] = (canonical, code)
        for alias in aliases:
            lookup[alias.lower()] = (canonical, code)
    return lookup


def resolve_canonical_bank_name(raw_name):
    """Map a bank name or legacy alias to its canonical bank name."""
    cleaned = str(raw_name or "").strip()
    if not cleaned:
        return ""
    match = _alias_lookup_map().get(cleaned.lower())
    return match[0] if match else cleaned


def sync_south_african_banks(bank_model=None):
    """
    Idempotently seed/update all registered South African banks and their
    universal branch codes while preserving existing primary keys.
    Returns (created_count, updated_count).
    """
    if bank_model is None:
        from branches.models import Bank
        bank_model = Bank

    existing_rows = list(bank_model.objects.all().order_by("id"))
    by_lower_name = {}
    for obj in existing_rows:
        key = (obj.name or "").strip().lower()
        if key and key not in by_lower_name:
            by_lower_name[key] = obj

    created_count = 0
    updated_count = 0

    for canonical, branch_code, aliases in SOUTH_AFRICAN_BANKS:
        matched = by_lower_name.get(canonical.lower())
        if matched is None:
            for alias in aliases:
                matched = by_lower_name.get(alias.lower())
                if matched is not None:
                    break

        if matched is not None:
            update_fields = []
            if matched.name != canonical:
                matched.name = canonical
                update_fields.append("name")
            if matched.branch_code != branch_code:
                matched.branch_code = branch_code
                update_fields.append("branch_code")
            if update_fields:
                matched.save(update_fields=update_fields)
                updated_count += 1
        else:
            created_obj = bank_model.objects.create(name=canonical, branch_code=branch_code)
            by_lower_name[canonical.lower()] = created_obj
            created_count += 1

    return created_count, updated_count


class BankSelect(forms.Select):
    """
    Select widget that attaches data-branch-code="<universal_code>" onto every
    Bank option so frontend JS auto-populates branch codes reliably.
    """

    def render(self, name, value, attrs=None, renderer=None):
        from branches.models import Bank

        self._branch_codes = dict(Bank.objects.values_list("pk", "branch_code"))
        return super().render(name, value, attrs=attrs, renderer=renderer)

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs
        )
        raw_pk = getattr(value, "value", value)
        if raw_pk not in (None, ""):
            code_map = getattr(self, "_branch_codes", {})
            branch_code = code_map.get(raw_pk)
            if branch_code is None:
                try:
                    branch_code = code_map.get(int(raw_pk), "")
                except (TypeError, ValueError):
                    branch_code = ""
            if branch_code:
                option["attrs"]["data-branch-code"] = branch_code
        return option


def configure_bank_choice_field(field, widget_attrs=None):
    """
    Configure any Bank ModelChoiceField to list all banks alphabetically as
    '<Bank Name> (<code>)' with BankSelect rendering data-branch-code attributes.
    """
    from branches.models import Bank

    merged_attrs = dict(getattr(field.widget, "attrs", {}) or {})
    if widget_attrs:
        merged_attrs.update(widget_attrs)

    field.widget = BankSelect(attrs=merged_attrs)
    field.label_from_instance = (
        lambda bank: f"{bank.name} ({bank.branch_code})" if getattr(bank, "branch_code", "") else bank.name
    )
    field.queryset = Bank.objects.all().order_by("name")
    return field
