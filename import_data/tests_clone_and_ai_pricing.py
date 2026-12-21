from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from branches.models import Bank, Branch
from import_data.models import BranchAIImportBatch, BranchAIImportRow
from import_data.views.ai_branch_import import (
    _fuzzy_match_plan,
    _revalidate_staged_row,
    _stage_normalized_row,
)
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

    def test_clone_policy_sub_backfills_missing_spouse_dependents_and_beneficiaries_on_existing_sub(self):
        cj_scheme = Scheme.objects.create(
            branch=self.branch,
            name='CJ Funeral Undertakers',
            prefix='CJFU',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='cj@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        m6_master = Plan.objects.create(
            scheme=self.master_scheme,
            master_branch=self.branch,
            is_master_template=True,
            catalog_scope='branch',
            name='CNT MEMBER + 6 PLAN - (18 - 64) - R10 000',
            template_code='CNTM61864R10K',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('60.00'),
            wholesale_rate=Decimal('110.00'),
            premium=Decimal('110.00'),
            main_premium=Decimal('110.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=1,
            children_allowed=6,
            is_active=True,
        )
        m6_plan = Plan.objects.create(
            scheme=cj_scheme,
            master_plan=m6_master,
            name='CNT MEMBER + 6 PLAN - (18 - 64) - R10 000',
            template_code='CNTM61864R10K',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('60.00'),
            wholesale_rate=Decimal('110.00'),
            premium=Decimal('110.00'),
            main_premium=Decimal('110.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=1,
            children_allowed=6,
            is_active=True,
        )
        base_member = Member.objects.create(
            first_name='John',
            last_name='Dlamini',
            id_number='8501015009086',
            gender='Male',
            date_of_birth=date(1985, 1, 1),
            phone_number='0823334444',
            spouse_first_name='Mary',
            spouse_last_name='Dlamini',
            spouse_date_of_birth=date(1987, 3, 12),
            spouse_gender='Female',
        )
        base_pol = Policy.objects.create(
            member=base_member,
            scheme=cj_scheme,
            plan=m6_plan,
            policy_number='CJFU117',
            membership_number='CJFU117',
            unique_policy_number='CJFU117',
            status='active',
            inception_date=date(2026, 5, 1),
            start_date=date(2026, 5, 1),
            cover_amount=Decimal('10000.00'),
            premium_amount=Decimal('110.00'),
        )
        Dependent.objects.create(
            policy=base_pol,
            relationship='Child',
            first_name='Junior',
            last_name='Dlamini',
            gender='Male',
            date_of_birth=date(2015, 2, 10),
        )
        Dependent.objects.create(
            policy=base_pol,
            relationship='Extended Family',
            first_name='Gogo',
            last_name='Dlamini',
            gender='Female',
            date_of_birth=date(1955, 8, 22),
        )
        Beneficiary.objects.create(
            policy=base_pol,
            relationship_to_main_member='Spouse',
            first_name='Mary',
            last_name='Dlamini',
            share=100,
        )

        # Pre-existing CJFU117-1 created with ONLY the main member (no spouse, no deps, no bens)
        sub_member = Member.objects.create(
            first_name='John',
            last_name='Dlamini',
            id_number='8501015009086',
            gender='Male',
            date_of_birth=date(1985, 1, 1),
            phone_number='0823334444',
        )
        sub_pol = Policy.objects.create(
            member=sub_member,
            scheme=cj_scheme,
            plan=m6_plan,
            policy_number='CJFU117-1',
            membership_number='CJFU117-1',
            unique_policy_number='CJFU117-1',
            base_policy_number='CJFU117',
            parent_policy=base_pol,
            status='active',
            cover_amount=Decimal('10000.00'),
            premium_amount=Decimal('110.00'),
        )

        call_command(
            'clone_policy_sub',
            scheme='CJ Funeral Undertakers',
            policy='CJFU117',
            plan_group='MEMBER + 6',
            cover=10000,
            apply=True,
        )
        sub_pol.refresh_from_db()
        sub_pol.member.refresh_from_db()
        self.assertEqual(sub_pol.plan, m6_plan)
        self.assertEqual(sub_pol.cover_amount, Decimal('10000.00'))
        self.assertEqual(sub_pol.premium_amount, Decimal('110.00'))
        self.assertEqual(sub_pol.member.spouse_first_name, 'Mary')
        self.assertEqual(sub_pol.member.spouse_last_name, 'Dlamini')
        self.assertEqual(sub_pol.dependents.count(), 2)
        self.assertEqual(sub_pol.beneficiaries.count(), 1)

        # Second --apply run must be idempotent (no duplicate deps/bens)
        call_command(
            'clone_policy_sub',
            scheme='CJ Funeral Undertakers',
            policy='CJFU117',
            plan_group='MEMBER + 6',
            cover=10000,
            apply=True,
        )
        self.assertEqual(sub_pol.dependents.count(), 2)
        self.assertEqual(sub_pol.beneficiaries.count(), 1)

    def test_clone_policy_sub_single_member_omits_spouse_and_dependents_and_keeps_beneficiaries(self):
        cj_scheme = Scheme.objects.create(
            branch=self.branch,
            name='CJ Funeral Undertakers',
            prefix='CJFU',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='cj@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        sm5_master = Plan.objects.create(
            scheme=self.master_scheme,
            master_branch=self.branch,
            is_master_template=True,
            catalog_scope='branch',
            name='CNT SINGLE MEMBER - (18 - 64) - R5 000',
            template_code='CNTSM1864R5K',
            underwriter='CLIENTELE',
            main_cover=Decimal('5000.00'),
            main_uw_cover=Decimal('5000.00'),
            main_uw_premium=Decimal('8.00'),
            wholesale_rate=Decimal('16.00'),
            premium=Decimal('16.00'),
            main_premium=Decimal('16.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=0,
            children_allowed=0,
            is_active=True,
        )
        sm5_plan = Plan.objects.create(
            scheme=cj_scheme,
            master_plan=sm5_master,
            name='CNT SINGLE MEMBER - (18 - 64) - R5 000',
            template_code='CNTSM1864R5K',
            underwriter='CLIENTELE',
            main_cover=Decimal('5000.00'),
            main_uw_cover=Decimal('5000.00'),
            main_uw_premium=Decimal('8.00'),
            wholesale_rate=Decimal('16.00'),
            premium=Decimal('16.00'),
            main_premium=Decimal('16.00'),
            main_age_from=18,
            main_age_to=64,
            spouses_allowed=0,
            children_allowed=0,
            is_active=True,
        )
        base_member = Member.objects.create(
            first_name='Sipho',
            last_name='Mokoena',
            id_number='8501015009086',
            gender='Male',
            date_of_birth=date(1985, 1, 1),
            phone_number='0823334444',
            spouse_first_name='Thandi',
            spouse_last_name='Mokoena',
            spouse_id_number='8703120009081',
            spouse_date_of_birth=date(1987, 3, 12),
            spouse_gender='Female',
        )
        base_pol = Policy.objects.create(
            member=base_member,
            scheme=cj_scheme,
            plan=self.plan_fam20,
            policy_number='CJFU101',
            membership_number='CJFU101',
            unique_policy_number='CJFU101',
            status='active',
            inception_date=date(2026, 5, 1),
            start_date=date(2026, 5, 1),
            cover_amount=Decimal('20000.00'),
            premium_amount=Decimal('125.00'),
        )
        Dependent.objects.create(
            policy=base_pol,
            relationship='Child',
            first_name='Kabelo',
            last_name='Mokoena',
            gender='Male',
            date_of_birth=date(2015, 2, 10),
        )
        Dependent.objects.create(
            policy=base_pol,
            relationship='Child',
            first_name='Lerato',
            last_name='Mokoena',
            gender='Female',
            date_of_birth=date(2018, 6, 4),
        )
        Beneficiary.objects.create(
            policy=base_pol,
            relationship_to_main_member='Spouse',
            first_name='Thandi',
            last_name='Mokoena',
            share=100,
        )

        call_command(
            'clone_policy_sub',
            scheme='CJ Funeral Undertakers',
            policy='CJFU101',
            plan_group='SINGLE MEMBER',
            cover=5000,
            apply=True,
        )

        # New sub-policy is main-member only (no spouse, no dependents), beneficiaries preserved
        sub = Policy.objects.get(scheme=cj_scheme, policy_number='CJFU101-1')
        self.assertEqual(sub.parent_policy, base_pol)
        self.assertEqual(sub.base_policy_number, 'CJFU101')
        self.assertEqual(sub.plan, sm5_plan)
        self.assertEqual(sub.cover_amount, Decimal('5000.00'))
        self.assertEqual(sub.premium_amount, Decimal('16.00'))
        self.assertEqual(sub.member.first_name, 'Sipho')
        self.assertEqual(sub.member.spouse_first_name, '')
        self.assertEqual(sub.member.spouse_last_name, '')
        self.assertIsNone(sub.member.spouse_id_number)
        self.assertEqual(sub.dependents.count(), 0)
        self.assertEqual(sub.beneficiaries.count(), 1)

        # Base policy remains active with spouse and dependents intact
        base_pol.refresh_from_db()
        base_pol.member.refresh_from_db()
        self.assertEqual(base_pol.status, 'active')
        self.assertEqual(base_pol.member.spouse_first_name, 'Thandi')
        self.assertEqual(base_pol.dependents.count(), 2)


class FuzzyMatchCoverGuardAndR50kFixTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.lggs = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)
        self.tfsg = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)

        self.lggs_master = Scheme.objects.create(
            branch=self.lggs,
            name='LGGS — Master Templates',
            prefix='LGGSM',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='master@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self.tfsg_master = Scheme.objects.create(
            branch=self.tfsg,
            name='TFSG — Master Templates',
            prefix='TFSGM',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='master@tfsg.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self.shepstone = Scheme.objects.create(
            branch=self.lggs,
            name='SHEPSTONE FUNERAL SERVICE',
            prefix='SFS',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='shepstone@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self.koena = Scheme.objects.create(
            branch=self.lggs,
            name='Koena',
            prefix='KOE',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='koena@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self.tumi = Scheme.objects.create(
            branch=self.tfsg,
            name='Tumi Funeral Home',
            prefix='TUM',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='tumi@tfsg.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )

        # Create LGGS master & scheme plans (R5k, R20k, R30k across Single & Family, plus Single 65-74)
        self.lggs_plans = {}
        specs = [
            ('CNT SINGLE MEMBER - (18 - 64) - R5 000', 'CNTSM1864R5K', '5000.00', '16.00', '8.00', 18, 64, 0, 0),
            ('CNT SINGLE MEMBER - (18 - 64) - R20 000', 'CNTSM1864R20K', '20000.00', '66.00', '33.00', 18, 64, 0, 0),
            ('CNT SINGLE MEMBER - (18 - 64) - R30 000', 'CNTSM1864R30K', '30000.00', '99.00', '50.00', 18, 64, 0, 0),
            ('CNT SINGLE MEMBER - (65 - 74) - R5 000', 'CNTSM6574R5K', '5000.00', '41.00', '20.00', 65, 74, 0, 0),
            ('CNT SINGLE MEMBER - (65 - 74) - R20 000', 'CNTSM6574R20K', '20000.00', '101.00', '60.00', 65, 74, 0, 0),
            ('CNT SINGLE MEMBER - (65 - 74) - R30 000', 'CNTSM6574R30K', '30000.00', '151.00', '90.00', 65, 74, 0, 0),
            ('CNT FAMILY PLAN - (18 - 64) - R5 000', 'CNTFAM1864R5K', '5000.00', '33.00', '15.00', 18, 64, 1, 6),
            ('CNT FAMILY PLAN - (18 - 64) - R20 000', 'CNTFAM1864R20K', '20000.00', '125.00', '65.00', 18, 64, 1, 6),
            ('CNT FAMILY PLAN - (18 - 64) - R30 000', 'CNTFAM1864R30K', '30000.00', '183.00', '95.00', 18, 64, 1, 6),
        ]
        for name, code, cov, prem, uw_prem, a_from, a_to, sp_al, ch_al in specs:
            mp = Plan.objects.create(
                scheme=self.lggs_master,
                master_branch=self.lggs,
                is_master_template=True,
                catalog_scope='branch',
                name=name,
                template_code=code,
                underwriter='CLIENTELE',
                main_cover=Decimal(cov),
                main_uw_cover=Decimal(cov),
                main_uw_premium=Decimal(uw_prem),
                wholesale_rate=Decimal(prem),
                premium=Decimal(prem),
                main_premium=Decimal(prem),
                main_age_from=a_from,
                main_age_to=a_to,
                spouses_allowed=sp_al,
                children_allowed=ch_al,
                is_active=True,
            )
            self.lggs_plans[code] = Plan.objects.create(
                scheme=self.shepstone,
                master_plan=mp,
                name=name,
                template_code=code,
                underwriter='CLIENTELE',
                main_cover=Decimal(cov),
                main_uw_cover=Decimal(cov),
                main_uw_premium=Decimal(uw_prem),
                wholesale_rate=Decimal(prem),
                premium=Decimal(prem),
                main_premium=Decimal(prem),
                main_age_from=a_from,
                main_age_to=a_to,
                spouses_allowed=sp_al,
                children_allowed=ch_al,
                is_active=True,
            )
            Plan.objects.create(
                scheme=self.koena,
                master_plan=mp,
                name=name,
                template_code=code,
                underwriter='CLIENTELE',
                main_cover=Decimal(cov),
                main_uw_cover=Decimal(cov),
                main_uw_premium=Decimal(uw_prem),
                wholesale_rate=Decimal(prem),
                premium=Decimal(prem),
                main_premium=Decimal(prem),
                main_age_from=a_from,
                main_age_to=a_to,
                spouses_allowed=sp_al,
                children_allowed=ch_al,
                is_active=True,
            )

        # Create TFSG master & Tumi scheme plans
        self.tumi_plans = {}
        for name, code, cov, prem, uw_prem in [
            ('CNT SINGLE MEMBER - (18 - 64) - R20 000', 'CNTSM1864R20K', '20000.00', '66.00', '33.00'),
            ('CNT SINGLE MEMBER - (18 - 64) - R30 000', 'CNTSM1864R30K', '30000.00', '99.00', '50.00'),
        ]:
            mp = Plan.objects.create(
                scheme=self.tfsg_master,
                master_branch=self.tfsg,
                is_master_template=True,
                catalog_scope='branch',
                name=name,
                template_code=code,
                underwriter='CLIENTELE',
                main_cover=Decimal(cov),
                main_uw_cover=Decimal(cov),
                main_uw_premium=Decimal(uw_prem),
                wholesale_rate=Decimal(prem),
                premium=Decimal(prem),
                main_premium=Decimal(prem),
                main_age_from=18,
                main_age_to=64,
                is_active=True,
            )
            self.tumi_plans[code] = Plan.objects.create(
                scheme=self.tumi,
                master_plan=mp,
                name=name,
                template_code=code,
                underwriter='CLIENTELE',
                main_cover=Decimal(cov),
                main_uw_cover=Decimal(cov),
                main_uw_premium=Decimal(uw_prem),
                wholesale_rate=Decimal(prem),
                premium=Decimal(prem),
                main_premium=Decimal(prem),
                main_age_from=18,
                main_age_to=64,
                is_active=True,
            )

    def test_fuzzy_match_plan_blocks_r50k_and_r45k_from_matching_r5k(self):
        plans = list(self.lggs_plans.values())
        bespoke = Plan.objects.create(
            scheme=self.shepstone,
            name='Golden Dignity Special',
            template_code='GDS01',
            underwriter='CLIENTELE',
            main_cover=Decimal('15000.00'),
            main_uw_cover=Decimal('15000.00'),
            main_uw_premium=Decimal('45.00'),
            wholesale_rate=Decimal('80.00'),
            premium=Decimal('80.00'),
            main_premium=Decimal('80.00'),
            main_age_from=18,
            main_age_to=64,
            is_active=True,
        )
        plans.append(bespoke)
        plans_by_lower = {p.name.lower(): p for p in plans}
        plan_keys = list(plans_by_lower.keys())
        match_cache = {}

        # R50 000 and R45 000 inputs must NEVER fuzzy-match onto R5 000
        for raw_name, cov in [
            ('CNT SINGLE MEMBER - (18 - 64) - R50 000', Decimal('50000.00')),
            ('RMA3 SINGLE MEMBER - (18 - 64) - R50 000', Decimal('50000.00')),
            ('CNT FAMILY PLAN - (18 - 64) - R50 000', Decimal('50000.00')),
            ('RMA3 FAMILY PLAN - (18 - 64) - R50 000', Decimal('50000.00')),
            ('RMA3 SINGLE MEMBER - (18 - 64) - R45 000', Decimal('45000.00')),
            ('CNT SINGLE MEMBER - (18 - 64) - R50 000', Decimal('5000.00')),  # stale cover_amount
            ('CNT SINGLE MEMBER - (18 - 64) - R50 000', None),
        ]:
            matched = _fuzzy_match_plan(
                raw_name,
                plans_by_lower,
                plan_keys,
                member_age=35,
                cover_amount=cov,
                candidate_plans=plans,
                match_cache=match_cache,
            )
            self.assertIsNone(matched, f'Expected None for {raw_name!r} (cov={cov}), got {matched}')

        # Exact R5 000 still matches R5 000
        matched_5k = _fuzzy_match_plan(
            'CNT SINGLE MEMBER - (18 - 64) - R5 000',
            plans_by_lower,
            plan_keys,
            member_age=35,
            cover_amount=Decimal('5000.00'),
            candidate_plans=plans,
            match_cache=match_cache,
        )
        self.assertEqual(matched_5k, self.lggs_plans['CNTSM1864R5K'])

        # Explicit R20 000 in plan name wins over stale cover_amount=50000
        matched_20k = _fuzzy_match_plan(
            'RMA3 FAMILY PLAN - (18 - 64) - R20 000',
            plans_by_lower,
            plan_keys,
            member_age=35,
            cover_amount=Decimal('50000.00'),
            candidate_plans=plans,
            match_cache=match_cache,
        )
        self.assertEqual(matched_20k, self.lggs_plans['CNTFAM1864R20K'])

        # Bespoke plan name without embedded cover still matches via cover_amount
        matched_bespoke = _fuzzy_match_plan(
            'Golden Dignity Special',
            plans_by_lower,
            plan_keys,
            member_age=35,
            cover_amount=Decimal('15000.00'),
            candidate_plans=plans,
            match_cache=match_cache,
        )
        self.assertEqual(matched_bespoke, bespoke)

        # Caching must not corrupt cover filtering across calls with same norm text & different cover_amount
        self.assertIsNone(
            _fuzzy_match_plan(
                'Golden Dignity',
                plans_by_lower,
                plan_keys,
                member_age=35,
                cover_amount=Decimal('50000.00'),
                candidate_plans=plans,
                match_cache=match_cache,
            )
        )
        self.assertEqual(
            _fuzzy_match_plan(
                'Golden Dignity',
                plans_by_lower,
                plan_keys,
                member_age=35,
                cover_amount=Decimal('15000.00'),
                candidate_plans=plans,
                match_cache=match_cache,
            ),
            bespoke,
        )

    def test_fix_r50k_misclassified_policies_dry_run_apply_and_idempotency(self):
        def _make_pol(scheme, pol_no, first, last, dob, plan, cov, prem, id_no=''):
            m = Member.objects.create(
                first_name=first,
                last_name=last,
                id_number=id_no,
                gender='Male',
                date_of_birth=dob,
                phone_number='0820001111',
            )
            return Policy.objects.create(
                member=m,
                scheme=scheme,
                plan=plan,
                policy_number=pol_no,
                membership_number=pol_no,
                unique_policy_number=pol_no,
                status='active',
                inception_date=date(2026, 5, 1),
                start_date=date(2026, 5, 1),
                cover_amount=Decimal(cov),
                premium_amount=Decimal(prem),
            )

        # Tumi (under-split R30k only)
        tumi_pol = _make_pol(
            self.tumi, 'tumi00024', 'Adries', 'Meyer', date(1980, 3, 1),
            self.tumi_plans['CNTSM1864R30K'], '30000.00', '99.00',
        )
        # Shepstone single (misclassified R5k with R50k/R234)
        shep_single = _make_pol(
            self.shepstone, 'SFSF0000237356', 'Joash', 'Naidoo', date(1985, 2, 10),
            self.lggs_plans['CNTSM1864R5K'], '50000.00', '234.00',
        )
        # Shepstone family (base on R5k + existing -1 on R20k with stale R547 premium)
        shep_fam = _make_pol(
            self.shepstone, 'SFSF0000237361', 'Raymond', 'Rajoo', date(1982, 7, 20),
            self.lggs_plans['CNTFAM1864R5K'], '50000.00', '547.00',
        )
        shep_fam_sub = _make_pol(
            self.shepstone, 'SFSF0000237361-1', 'Raymond', 'Rajoo', date(1982, 7, 20),
            self.lggs_plans['CNTFAM1864R20K'], '50000.00', '547.00',
        )
        # Koena 65-74 (age 68)
        koena_65 = _make_pol(
            self.koena, 'KKL00013', 'Pinky', 'Masoleng', date(1958, 1, 1),
            Plan.objects.get(scheme=self.koena, template_code='CNTSM6574R5K'), '5000.00', '356.00',
        )
        # Koena 18-64 (age 40)
        koena_18 = _make_pol(
            self.koena, 'KSG00014', 'Lungile', 'Mehlomakulu', date(1986, 1, 1),
            Plan.objects.get(scheme=self.koena, template_code='CNTSM1864R5K'), '5000.00', '167.00',
        )

        # Dry-run makes zero DB writes
        call_command('fix_r50k_misclassified_policies')
        self.assertFalse(Policy.objects.filter(scheme=self.tumi, policy_number='tumi00024-1').exists())
        self.assertFalse(Policy.objects.filter(scheme=self.shepstone, policy_number='SFSF0000237356-1').exists())
        self.assertFalse(Policy.objects.filter(scheme=self.koena, policy_number='KKL00013-1').exists())
        shep_fam_sub.refresh_from_db()
        self.assertEqual(shep_fam_sub.premium_amount, Decimal('547.00'))

        # Apply fixes all present target policies
        call_command('fix_r50k_misclassified_policies', apply=True)

        # Verify Tumi
        tumi_pol.refresh_from_db()
        tumi_sub = Policy.objects.get(scheme=self.tumi, policy_number='tumi00024-1')
        self.assertEqual(tumi_pol.cover_amount, Decimal('30000.00'))
        self.assertEqual(tumi_pol.premium_amount, Decimal('99.00'))
        self.assertEqual(tumi_sub.parent_policy, tumi_pol)
        self.assertEqual(tumi_sub.cover_amount, Decimal('20000.00'))
        self.assertEqual(tumi_sub.premium_amount, Decimal('66.00'))

        # Verify Shepstone single
        shep_single.refresh_from_db()
        shep_single_sub = Policy.objects.get(scheme=self.shepstone, policy_number='SFSF0000237356-1')
        self.assertEqual(shep_single.plan.template_code, 'CNTSM1864R30K')
        self.assertEqual(shep_single.cover_amount, Decimal('30000.00'))
        self.assertEqual(shep_single.premium_amount, Decimal('99.00'))
        self.assertEqual(shep_single_sub.parent_policy, shep_single)
        self.assertEqual(shep_single_sub.plan.template_code, 'CNTSM1864R20K')
        self.assertEqual(shep_single_sub.cover_amount, Decimal('20000.00'))
        self.assertEqual(shep_single_sub.premium_amount, Decimal('66.00'))

        # Verify Shepstone family (both base & existing -1 repaired to authoritative prices)
        shep_fam.refresh_from_db()
        shep_fam_sub.refresh_from_db()
        self.assertEqual(shep_fam.plan.template_code, 'CNTFAM1864R30K')
        self.assertEqual(shep_fam.cover_amount, Decimal('30000.00'))
        self.assertEqual(shep_fam.premium_amount, Decimal('183.00'))
        self.assertEqual(shep_fam_sub.parent_policy, shep_fam)
        self.assertEqual(shep_fam_sub.plan.template_code, 'CNTFAM1864R20K')
        self.assertEqual(shep_fam_sub.cover_amount, Decimal('20000.00'))
        self.assertEqual(shep_fam_sub.premium_amount, Decimal('125.00'))

        # Verify Koena 65-74
        koena_65.refresh_from_db()
        koena_65_sub = Policy.objects.get(scheme=self.koena, policy_number='KKL00013-1')
        self.assertEqual(koena_65.plan.template_code, 'CNTSM6574R30K')
        self.assertEqual(koena_65.cover_amount, Decimal('30000.00'))
        self.assertEqual(koena_65.premium_amount, Decimal('151.00'))
        self.assertEqual(koena_65_sub.plan.template_code, 'CNTSM6574R20K')
        self.assertEqual(koena_65_sub.cover_amount, Decimal('20000.00'))
        self.assertEqual(koena_65_sub.premium_amount, Decimal('101.00'))

        # Verify Koena 18-64
        koena_18.refresh_from_db()
        koena_18_sub = Policy.objects.get(scheme=self.koena, policy_number='KSG00014-1')
        self.assertEqual(koena_18.plan.template_code, 'CNTSM1864R30K')
        self.assertEqual(koena_18.cover_amount, Decimal('30000.00'))
        self.assertEqual(koena_18.premium_amount, Decimal('99.00'))
        self.assertEqual(koena_18_sub.plan.template_code, 'CNTSM1864R20K')
        self.assertEqual(koena_18_sub.cover_amount, Decimal('20000.00'))
        self.assertEqual(koena_18_sub.premium_amount, Decimal('66.00'))

        # Idempotent on second run
        call_command('fix_r50k_misclassified_policies', apply=True)
        self.assertEqual(Policy.objects.filter(scheme=self.tumi, policy_number='tumi00024-1').count(), 1)
        self.assertEqual(Policy.objects.filter(scheme=self.shepstone, policy_number='SFSF0000237356-1').count(), 1)
        self.assertEqual(Policy.objects.filter(scheme=self.shepstone, policy_number='SFSF0000237361-1').count(), 1)
        self.assertEqual(Policy.objects.filter(scheme=self.koena, policy_number='KKL00013-1').count(), 1)
        self.assertEqual(Policy.objects.filter(scheme=self.koena, policy_number='KSG00014-1').count(), 1)


class FixDoubledPolicyNumbersTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='PELO YO KGOMO FUNERALS',
            prefix='PKGF',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='pelo@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self.plan = Plan.objects.create(
            scheme=self.scheme,
            name='CNT SINGLE MEMBER - (18 - 64) - R5 000',
            template_code='CNTSM1864R5K',
            underwriter='CLIENTELE',
            main_cover=Decimal('5000.00'),
            main_uw_cover=Decimal('5000.00'),
            main_uw_premium=Decimal('8.00'),
            wholesale_rate=Decimal('16.00'),
            premium=Decimal('16.00'),
            main_premium=Decimal('16.00'),
            main_age_from=18,
            main_age_to=64,
            is_active=True,
        )

    def _make_pol(self, pno, mem=None, uniq=None, base=None, first='Test', last='Member'):
        m = Member.objects.create(
            first_name=first,
            last_name=last,
            gender='Female',
            date_of_birth=date(1990, 1, 1),
            phone_number='0820001111',
        )
        return Policy.objects.create(
            member=m,
            scheme=self.scheme,
            plan=self.plan,
            policy_number=pno,
            membership_number=mem if mem is not None else pno,
            unique_policy_number=uniq if uniq is not None else pno,
            base_policy_number=base if base is not None else pno,
            status='active',
            cover_amount=Decimal('5000.00'),
            premium_amount=Decimal('16.00'),
        )

    def test_deduplicate_doubled_token_helper(self):
        from members.management.commands.fix_doubled_policy_numbers import _deduplicate_doubled_token

        self.assertEqual(_deduplicate_doubled_token('PKGF00010PKGF00010'), 'PKGF00010')
        self.assertEqual(_deduplicate_doubled_token('PkGF00013PkGF00013'), 'PKGF00013')
        self.assertEqual(_deduplicate_doubled_token('PKGF0001PKGF0001-1'), 'PKGF0001-1')
        self.assertIsNone(_deduplicate_doubled_token('PKGF00010'))
        self.assertIsNone(_deduplicate_doubled_token('121212'))
        self.assertIsNone(_deduplicate_doubled_token('ABCDEF'))
        self.assertIsNone(_deduplicate_doubled_token(''))
        self.assertIsNone(_deduplicate_doubled_token(None))

    def test_fix_doubled_policy_numbers_dry_run_apply_collision_and_idempotency(self):
        p_norm = self._make_pol('PKGF00010PKGF00010', first='Bettie', last='Booysen')
        p_case = self._make_pol('PkGF00013PkGF00013', first='Wilfred', last='Kortman')
        p_clean = self._make_pol('PKGF00099', first='Clean', last='Policy')
        # Collision: PKGF00001 already exists, so PKGF00001PKGF00001 must be skipped safely
        p_existing = self._make_pol('PKGF00001', first='Existing', last='Owner')
        p_collide = self._make_pol('PKGF00001PKGF00001', first='Collide', last='Owner')

        # Dry-run makes zero DB writes
        call_command('fix_doubled_policy_numbers')
        p_norm.refresh_from_db()
        p_case.refresh_from_db()
        self.assertEqual(p_norm.policy_number, 'PKGF00010PKGF00010')
        self.assertEqual(p_case.policy_number, 'PkGF00013PkGF00013')

        # Apply cleans non-colliding doubled numbers and skips collisions safely
        call_command('fix_doubled_policy_numbers', apply=True)
        p_norm.refresh_from_db()
        p_case.refresh_from_db()
        p_clean.refresh_from_db()
        p_existing.refresh_from_db()
        p_collide.refresh_from_db()

        self.assertEqual(p_norm.policy_number, 'PKGF00010')
        self.assertEqual(p_norm.membership_number, 'PKGF00010')
        self.assertEqual(p_norm.unique_policy_number, 'PKGF00010')
        self.assertEqual(p_norm.base_policy_number, 'PKGF00010')

        self.assertEqual(p_case.policy_number, 'PKGF00013')
        self.assertEqual(p_case.membership_number, 'PKGF00013')
        self.assertEqual(p_case.unique_policy_number, 'PKGF00013')
        self.assertEqual(p_case.base_policy_number, 'PKGF00013')

        self.assertEqual(p_clean.policy_number, 'PKGF00099')
        self.assertEqual(p_existing.policy_number, 'PKGF00001')
        self.assertEqual(p_collide.policy_number, 'PKGF00001PKGF00001')

        # Second --apply run is idempotent
        call_command('fix_doubled_policy_numbers', apply=True)
        p_norm.refresh_from_db()
        p_case.refresh_from_db()
        self.assertEqual(p_norm.policy_number, 'PKGF00010')
        self.assertEqual(p_case.policy_number, 'PKGF00013')
