from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from branches.models import Bank, Branch
from import_data.models import BranchAIImportBatch, BranchAIImportRow
from import_data.views.ai_branch_import import (
    _parse_cover_amount,
    _split_overcap_clientele_rows,
    _stage_normalized_row,
)
from schemes.models import Plan, Scheme

User = get_user_model()


class AIImportCoverParsingAndR50kSplitTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Saraliee Funeral Services',
            prefix='SFS',
            registration_no='REG-SFS',
            fsp_number='FSP-SFS',
            email='sfs@example.com',
            phone='0110000099',
            debit_order_no='DO-SFS',
            account_no='1000099',
        )

        # Clientele Single Member plans (18-64 and 65-74)
        self.cnt_sm_18_20 = Plan.objects.create(
            scheme=self.scheme,
            name='CNT SINGLE MEMBER - (18 - 64) - R20 000',
            plan_type_group='CLIENTELE SINGLE MEMBERS',
            template_code='CNTSM1864R20K',
            underwriter='CLIENTELE',
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('30.00'),
            binder_rate=Decimal('33.00'),
            wholesale_rate=Decimal('67.00'),
            premium=Decimal('90.00'),
            main_premium=Decimal('90.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=0,
            is_active=True,
        )
        self.cnt_sm_18_30 = Plan.objects.create(
            scheme=self.scheme,
            name='CNT SINGLE MEMBER - (18 - 64) - R30 000',
            plan_type_group='CLIENTELE SINGLE MEMBERS',
            template_code='CNTSM1864R30K',
            underwriter='CLIENTELE',
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('45.00'),
            binder_rate=Decimal('50.00'),
            wholesale_rate=Decimal('99.00'),
            premium=Decimal('130.00'),
            main_premium=Decimal('130.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=0,
            is_active=True,
        )
        self.cnt_sm_65_30 = Plan.objects.create(
            scheme=self.scheme,
            name='CNT SINGLE MEMBER - (65 - 74) - R30 000',
            plan_type_group='CLIENTELE SINGLE MEMBERS',
            template_code='CNTSM6574R30K',
            underwriter='CLIENTELE',
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('106.00'),
            binder_rate=Decimal('117.00'),
            wholesale_rate=Decimal('151.00'),
            premium=Decimal('190.00'),
            main_premium=Decimal('190.00'),
            main_age_from=65,
            main_age_to=74,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=0,
            is_active=True,
        )
        # RMA3 R50k plan also exists on the same scheme (must NOT hijack non-RMA Clientele R50k split!)
        self.rma_sm_18_50 = Plan.objects.create(
            scheme=self.scheme,
            name='RMA3 SINGLE MEMBER - (18 - 64) - R50 000',
            plan_type_group='RMA3 SINGLE MEMBERS',
            template_code='RMA3SM1864R50K',
            underwriter='RAND MUTUAL ASSURANCE',
            main_cover=Decimal('50000.00'),
            main_uw_cover=Decimal('50000.00'),
            main_uw_premium=Decimal('132.49'),
            binder_rate=Decimal('172.00'),
            wholesale_rate=Decimal('172.00'),
            premium=Decimal('220.00'),
            main_premium=Decimal('220.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=0,
            children_allowed=0,
            extended_allowed=20,
            is_active=True,
        )

        self.admin_group, _ = Group.objects.get_or_create(name='Administrator')
        self.user = User.objects.create_superuser(
            username='sfs_admin', email='sfs_admin@example.com', password='Password123!'
        )
        self.user.groups.add(self.admin_group)

    def test_parse_cover_amount_handles_shorthand_dots_and_k_suffix(self):
        self.assertEqual(_parse_cover_amount('50'), Decimal('50000.00'))
        self.assertEqual(_parse_cover_amount('R30'), Decimal('30000.00'))
        self.assertEqual(_parse_cover_amount('50.000'), Decimal('50000.00'))
        self.assertEqual(_parse_cover_amount('R30.000'), Decimal('30000.00'))
        self.assertEqual(_parse_cover_amount('50k'), Decimal('50000.00'))
        self.assertEqual(_parse_cover_amount('R50 000'), Decimal('50000.00'))
        self.assertEqual(_parse_cover_amount('R30,000'), Decimal('30000.00'))

    def test_stage_and_autoclean_matches_by_age_cover_and_splits_r50k(self):
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            source_type='xlsx',
            source_filename='saraliee.xlsx',
            created_by=self.user,
        )

        # Simulate already-staged Saraliee rows with shorthand R50 and R30 and unmatched 'Single Member'
        BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=2,
            scheme_name=self.scheme.name,
            policy_number='1',
            relationship_type='Main member',
            first_name='Eva',
            last_name='Baartman',
            id_number='8402240243089',
            date_of_birth='1984-02-24',
            plan_name='Single Member',
            matched_plan=None,
            underwriter_cover=Decimal('50.00'),
            raw_payload={'plan_name': 'Single Member', 'underwriter_cover': '50.000'},
        )
        BranchAIImportRow.objects.create(
            batch=batch,
            sheet_name='Sheet1',
            row_number=3,
            scheme_name=self.scheme.name,
            policy_number='2',
            relationship_type='Main member',
            first_name='Abraham',
            last_name='Klip',
            id_number='5802275144086',
            date_of_birth='1958-02-27',
            plan_name='Single Member',
            matched_plan=None,
            underwriter_cover=Decimal('30.00'),
            raw_payload={'plan_name': 'Single Member', 'underwriter_cover': '30.000'},
        )

        self.client.force_login(self.user)
        resp = self.client.post(reverse('import_data:branch_ai_import_autoclean', args=[batch.pk]))
        self.assertEqual(resp.status_code, 302)

        # Policy 1 (age 42, R50k) -> split into Policy 1 (CNT 18-64 R30k) + Policy 1-1 (CNT 18-64 R20k)
        row1 = BranchAIImportRow.objects.get(batch=batch, policy_number='1')
        row1_sub = BranchAIImportRow.objects.get(batch=batch, policy_number='1-1')
        self.assertEqual(row1.matched_plan_id, self.cnt_sm_18_30.pk)
        self.assertEqual(row1.underwriter_cover, Decimal('30000.00'))
        self.assertEqual(row1_sub.matched_plan_id, self.cnt_sm_18_20.pk)
        self.assertEqual(row1_sub.underwriter_cover, Decimal('20000.00'))
        self.assertEqual(row1_sub.first_name, 'Eva')

        # Policy 2 (age 68, R30k) -> matched to CNT 65-74 R30k
        row2 = BranchAIImportRow.objects.get(batch=batch, policy_number='2')
        self.assertEqual(row2.matched_plan_id, self.cnt_sm_65_30.pk)
        self.assertEqual(row2.underwriter_cover, Decimal('30000.00'))

        # Re-running Auto-Clean is idempotent (no duplicate 1-1)
        self.client.post(reverse('import_data:branch_ai_import_autoclean', args=[batch.pk]))
        self.assertEqual(BranchAIImportRow.objects.filter(batch=batch).count(), 3)
