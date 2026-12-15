from django.test import TestCase
from django.contrib.auth.models import Group
from django.urls import reverse

from accounts.models import User
from .banks import SOUTH_AFRICAN_BANKS, resolve_canonical_bank_name, sync_south_african_banks
from .forms import BranchForm
from .models import Branch, Bank
from members.forms import PaymentOptionsEditForm
from schemes.forms import SchemeForm as SchemesAppSchemeForm
from schemes.onboarding.models import BranchSchemeOnboarding
from settings_app.forms import SchemeForm as SettingsAppSchemeForm

class BranchSetupTestCase(TestCase):

    def setUp(self):
        bank = Bank.objects.create(name="Test Bank", branch_code="12345")
        Branch.objects.create(
            name="Test Branch",
            bank=bank,
            location="Test Location",
            code="BR001",
            phone="1234567890",
            cell="0987654321"
        )

    def test_branch_creation(self):
        branch = Branch.objects.get(name="Test Branch")
        self.assertEqual(branch.location, "Test Location")
        self.assertEqual(branch.phone, "1234567890")
        self.assertEqual(branch.cell, "0987654321")


class BranchOnboardingLinkTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='Bank A', branch_code='12345')
        self.branch = Branch.objects.create(name='Branch A', bank=self.bank)

        self.user = User.objects.create_user(username='branchowner', password='pass1234', branch=self.branch)
        group, _ = Group.objects.get_or_create(name='Branch Owner')
        self.user.groups.add(group)

    def test_create_onboarding_link_disabled_by_flag(self):
        self.client.login(username='branchowner', password='pass1234')
        url = reverse('branches:create_scheme_onboarding_link', kwargs={'branch_id': self.branch.id})
        response = self.client.post(url, {'expires_days': 7})
        self.assertEqual(response.status_code, 403)

    def test_create_onboarding_link_enabled(self):
        self.client.login(username='branchowner', password='pass1234')
        with self.settings(FEATURE_FLAGS={'SCHEME_SELF_ONBOARDING': True}):
            url = reverse('branches:create_scheme_onboarding_link', kwargs={'branch_id': self.branch.id})
            response = self.client.post(url, {'expires_days': 7})
            self.assertEqual(response.status_code, 302)
            self.assertTrue(
                BranchSchemeOnboarding.objects.filter(branch=self.branch).exists()
            )


class SouthAfricanBanksSeedAndWidgetTests(TestCase):
    def test_migration_seeded_all_south_african_banks_and_universal_codes(self):
        expected = {name: code for name, code, _ in SOUTH_AFRICAN_BANKS}
        self.assertEqual(len(expected), 29)
        for name, code in expected.items():
            bank = Bank.objects.filter(name=name).first()
            self.assertIsNotNone(bank, f"Missing seeded bank: {name}")
            self.assertEqual(bank.branch_code, code, f"Wrong branch code for {name}")

        self.assertEqual(Bank.objects.get(name="Discovery Bank").branch_code, "679000")
        self.assertEqual(Bank.objects.get(name="Bank Zero").branch_code, "888000")
        self.assertEqual(Bank.objects.get(name="OM Bank (Old Mutual Bank)").branch_code, "352000")
        self.assertEqual(Bank.objects.get(name="Capitec Business (Mercantile)").branch_code, "450105")
        self.assertEqual(Bank.objects.get(name="Access Bank South Africa").branch_code, "410105")
        self.assertEqual(Bank.objects.get(name="Ubank").branch_code, "431010")

    def test_sync_upgrades_legacy_aliases_preserving_primary_keys(self):
        # Remove modern names and insert legacy alias rows to simulate pre-upgrade production DB
        Bank.objects.filter(name__in=["TymeBank", "Access Bank South Africa"]).delete()
        legacy_tyme = Bank.objects.create(name="Tyme Bank", branch_code="678910")
        legacy_athens = Bank.objects.create(name="Bank of Athens", branch_code="410506")

        created, updated = sync_south_african_banks()
        self.assertEqual(created, 0)
        self.assertEqual(updated, 2)

        legacy_tyme.refresh_from_db()
        legacy_athens.refresh_from_db()
        self.assertEqual(legacy_tyme.name, "TymeBank")
        self.assertEqual(legacy_tyme.branch_code, "678910")
        self.assertEqual(legacy_athens.name, "Access Bank South Africa")
        self.assertEqual(legacy_athens.branch_code, "410105")

        # Second run is completely idempotent
        created2, updated2 = sync_south_african_banks()
        self.assertEqual((created2, updated2), (0, 0))
        self.assertEqual(resolve_canonical_bank_name("First National Bank"), "FNB")
        self.assertEqual(resolve_canonical_bank_name("Old Mutual Bank"), "OM Bank (Old Mutual Bank)")

    def test_branch_scheme_and_policy_forms_render_branch_code_data_attributes(self):
        for form_cls in (BranchForm, SchemesAppSchemeForm, SettingsAppSchemeForm, PaymentOptionsEditForm):
            rendered = str(form_cls()["bank"])
            self.assertIn('data-branch-code="632005"', rendered)
            self.assertIn("ABSA (632005)", rendered)
            self.assertIn('data-branch-code="888000"', rendered)
            self.assertIn("Bank Zero (888000)", rendered)
            self.assertIn('data-branch-code="352000"', rendered)
            self.assertIn("OM Bank (Old Mutual Bank) (352000)", rendered)

    def test_branch_form_preserves_company_code_separate_from_bank_branch_code(self):
        fnb = Bank.objects.get(name="FNB")
        form = BranchForm(
            data={
                "name": "LGGS Head Office",
                "code": "LGGS",
                "bank": str(fnb.pk),
                "account_no": "62000123456",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.code, "LGGS")
        self.assertNotEqual(saved.code, fnb.branch_code)

        edit_form = BranchForm(instance=saved)
        self.assertEqual(edit_form.fields["bank_branch_code"].initial, fnb.branch_code)
        self.assertEqual(edit_form["code"].value(), "LGGS")
