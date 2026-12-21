from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from branches.models import Bank, Branch
from import_data.models import BranchAIImportBatch, BranchAIImportRow
from import_data.views.ai_branch_import import _revalidate_staged_row, _stage_normalized_row
from members.models import Beneficiary, Dependent, Member, Policy
from schemes.models import Plan, Scheme


class AIAuthoritativePricingAndCloneTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='admin_clone',
            password='password123',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(self.user)

        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)
        self.master_scheme = Scheme.objects.create(
            branch=self.branch,
            name='LGGS — Master Templates',
            prefix='LGGSM',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='master@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='SHEPSTONE FUNERAL SERVICE',
            prefix='SFS',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='shepstone@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self.master_fam20 = Plan.objects.create(
            scheme=self.master_scheme,
            master_branch=self.branch,
            is_master_template=True,
            catalog_scope='branch',
            name='CNT FAMILY PLAN - (18 - 64) - R20 000',
            template_code='CNTFAM1864R20K',
            underwriter='CLIENTELE',
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('65.00'),
            wholesale_rate=Decimal('125.00'),
            premium=Decimal('125.00'),
            main_premium=Decimal('125.00'),
            spouses_allowed=1,
            children_allowed=6,
            is_active=True,
        )
        self.plan_fam20 = Plan.objects.create(
            scheme=self.scheme,
            master_plan=self.master_fam20,
            name='CNT FAMILY PLAN - (18 - 64) - R20 000',
            template_code='CNTFAM1864R20K',
            underwriter='CLIENTELE',
            main_cover=Decimal('20000.00'),
            main_uw_cover=Decimal('20000.00'),
            main_uw_premium=Decimal('65.00'),
            wholesale_rate=Decimal('125.00'),
            premium=Decimal('125.00'),
            main_premium=Decimal('125.00'),
            spouses_allowed=1,
            children_allowed=6,
            is_active=True,
        )
        self.plan_fam30 = Plan.objects.create(
            scheme=self.scheme,
            name='CNT FAMILY PLAN - (18 - 64) - R30 000',
            template_code='CNTFAM1864R30K',
            underwriter='CLIENTELE',
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            main_uw_premium=Decimal('95.00'),
            wholesale_rate=Decimal('183.00'),
            premium=Decimal('183.00'),
            main_premium=Decimal('183.00'),
            spouses_allowed=1,
            children_allowed=6,
            is_active=True,
        )

    def test_ai_import_enforces_matched_plan_cover_and_premium_over_wrong_extracted_values(self):
        batch = BranchAIImportBatch.objects.create(
            branch=self.branch,
            default_scheme=self.scheme,
            created_by=self.user,
            source_filename='test.xlsx',
            status='STAGED',
        )
        plans_by_lower = {
            self.plan_fam20.name.lower(): self.plan_fam20,
            self.plan_fam30.name.lower(): self.plan_fam30,
        }
        plans_by_code = {
            self.plan_fam20.template_code: self.plan_fam20,
            self.plan_fam30.template_code: self.plan_fam30,
        }
        mapped_vals = {
            'scheme_name': self.scheme.name,
            'policy_number': 'SFSF999001',
            'relationship_type': 'Main Member',
            'first_name': 'Thabo',
            'last_name': 'Mokoena',
            'id_number': '8501015009086',
            'date_of_birth': '1985-01-01',
            'gender': 'Male',
            'phone_number': '0821112222',
            'plan_name': 'CNT FAMILY PLAN - (18 - 64) - R20 000',
            'plan_code': 'CNTFAM1864R20K',
            # Intentionally wrong extracted cover & premium (like AI pulling R50k / R999)
            'underwriter_cover': '50000.00',
            'underwriter_premium': '999.00',
            'retail_premium': '999.00',
            'policy_status': 'Active',
        }
        staged = _stage_normalized_row(
            batch=batch,
            sheet_name='Sheet1',
            row_number=2,
            mapped_vals=mapped_vals,
            plans_by_lower=plans_by_lower,
            plan_keys=list(plans_by_lower.keys()),
            default_scheme_name=self.scheme.name,
            plans_by_code=plans_by_code,
            candidate_plans=[self.plan_fam20, self.plan_fam30],
        )
        staged.save()
        self.assertEqual(staged.matched_plan, self.plan_fam20)
        self.assertEqual(staged.underwriter_cover, Decimal('20000.00'))
        self.assertEqual(staged.underwriter_premium, Decimal('65.00'))
        self.assertEqual(staged.retail_premium, Decimal('125.00'))

        # Simulate stale wrong values saved directly onto staged row before revalidate & commit
        staged.underwriter_cover = Decimal('50000.00')
        staged.underwriter_premium = Decimal('999.00')
        staged.retail_premium = Decimal('999.00')
        staged.save()

        _revalidate_staged_row(staged)
        self.assertEqual(staged.underwriter_cover, Decimal('20000.00'))
        self.assertEqual(staged.underwriter_premium, Decimal('65.00'))
        self.assertEqual(staged.retail_premium, Decimal('125.00'))

        # Even if DB row still had stale wrong values at commit time, commit enforces matched_plan rates
        BranchAIImportRow.objects.filter(pk=staged.pk).update(
            underwriter_cover=Decimal('50000.00'),
            retail_premium=Decimal('999.00'),
            include_in_import=True,
        )
        resp = self.client.post(
            reverse('import_data:branch_ai_import_commit', args=[batch.pk]),
            {
                'commit_options_submitted': '1',
                'commit_scheme_id': str(self.scheme.pk),
            },
        )
        self.assertIn(resp.status_code, (200, 302))
        pol = Policy.objects.get(scheme=self.scheme, policy_number='SFSF999001')
        self.assertEqual(pol.plan, self.plan_fam20)
        self.assertEqual(pol.cover_amount, Decimal('20000.00'))
        self.assertEqual(pol.premium_amount, Decimal('125.00'))

    def test_clone_policy_sub_dry_run_apply_and_idempotency(self):
        member = Member.objects.create(
            first_name='Nomsa',
            last_name='Zulu',
            id_number='8501010009089',
            gender='Female',
            date_of_birth=date(1985, 1, 1),
            phone_number='0823334444',
            spouse_first_name='Sipho',
            spouse_last_name='Zulu',
            spouse_date_of_birth=date(1983, 6, 15),
            spouse_gender='Male',
        )
        base_pol = Policy.objects.create(
            member=member,
            scheme=self.scheme,
            plan=self.plan_fam30,
            policy_number='SFSF0000237361',
            membership_number='SFSF0000237361',
            unique_policy_number='SFSF0000237361',
            status='active',
            inception_date=date(2026, 5, 1),
            start_date=date(2026, 5, 1),
            # Intentionally wrong stale values on base policy
            cover_amount=Decimal('50000.00'),
            premium_amount=Decimal('999.00'),
        )
        Dependent.objects.create(
            policy=base_pol,
            relationship='Child',
            first_name='Lethabo',
            last_name='Zulu',
            gender='Male',
            date_of_birth=date(2016, 4, 8),
        )
        Beneficiary.objects.create(
            policy=base_pol,
            relationship_to_main_member='Child',
            first_name='Lethabo',
            last_name='Zulu',
            share=100,
        )

        # Dry-run creates nothing and leaves base untouched
        call_command('clone_policy_sub', policy='SFSF0000237361', cover=20000, plan_group='FAMILY')
        self.assertFalse(Policy.objects.filter(scheme=self.scheme, policy_number='SFSF0000237361-1').exists())
        base_pol.refresh_from_db()
        self.assertEqual(base_pol.premium_amount, Decimal('999.00'))

        # Apply clones policy + repairs base policy
        call_command('clone_policy_sub', policy='SFSF0000237361', cover=20000, plan_group='FAMILY', apply=True)
        base_pol.refresh_from_db()
        self.assertEqual(base_pol.cover_amount, Decimal('30000.00'))
        self.assertEqual(base_pol.premium_amount, Decimal('183.00'))

        sub = Policy.objects.get(scheme=self.scheme, policy_number='SFSF0000237361-1')
        self.assertEqual(sub.parent_policy, base_pol)
        self.assertEqual(sub.base_policy_number, 'SFSF0000237361')
        self.assertEqual(sub.plan, self.plan_fam20)
        self.assertEqual(sub.cover_amount, Decimal('20000.00'))
        self.assertEqual(sub.premium_amount, Decimal('125.00'))
        self.assertEqual(sub.member.spouse_first_name, 'Sipho')
        self.assertEqual(sub.dependents.count(), 1)
        self.assertEqual(sub.beneficiaries.count(), 1)

        # Re-running is idempotent
        call_command('clone_policy_sub', policy='SFSF0000237361', cover=20000, plan_group='FAMILY', apply=True)
        self.assertEqual(Policy.objects.filter(scheme=self.scheme, policy_number='SFSF0000237361-1').count(), 1)
        sub.refresh_from_db()
        self.assertEqual(sub.dependents.count(), 1)
        self.assertEqual(sub.beneficiaries.count(), 1)
