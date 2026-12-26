from datetime import date
from decimal import Decimal
import io

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from branches.models import Bank, Branch
from members.models import Dependent, Member, Policy
from members.services_policy_pricing import (
    recalculate_policy_pricing,
    resolve_dependent_addition,
)
from schemes.management.commands.import_rma3_catalog import (
    RMA3_UNDERWRITER,
    build_rma3_workbook_bytes,
)
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier

User = get_user_model()


class RMA3CatalogImportAndChildOverflowTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.lggs = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)
        self.tfsg = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)

        self.lggs_scheme = Scheme.objects.create(
            branch=self.lggs,
            name='LGGS Funeral Parlour',
            prefix='LGF',
            registration_no='REG-LGF',
            fsp_number='FSP-LGF',
            email='lgf@example.com',
            phone='0111000001',
            debit_order_no='DO-LGF',
            account_no='1000001',
        )
        self.tfsg_scheme = Scheme.objects.create(
            branch=self.tfsg,
            name='TFSG Funeral Parlour',
            prefix='TFF',
            registration_no='REG-TFF',
            fsp_number='FSP-TFF',
            email='tff@example.com',
            phone='0111000002',
            debit_order_no='DO-TFF',
            account_no='1000002',
        )

        self.admin_group, _ = Group.objects.get_or_create(name='Administrator')
        self.admin_user = User.objects.create_superuser(
            username='rma_admin', email='rma_admin@example.com', password='Password123!'
        )
        self.admin_user.groups.add(self.admin_group)

    def test_import_rma3_catalog_dry_run_and_apply_across_lggs_and_tfsg(self):
        # 1. Dry-run persists nothing
        out_dry = io.StringIO()
        call_command('import_rma3_catalog', branches='LGGS,TFSG', stdout=out_dry)
        self.assertEqual(Plan.objects.filter(underwriter=RMA3_UNDERWRITER).count(), 0)
        self.assertIn('DRY-RUN COMPLETE', out_dry.getvalue())

        # 2. Apply imports 72 master plans per branch + allocates 72 plans to each sellable scheme
        out_apply = io.StringIO()
        call_command('import_rma3_catalog', branches='LGGS,TFSG', apply=True, stdout=out_apply)

        lggs_masters = Plan.objects.filter(
            underwriter=RMA3_UNDERWRITER,
            is_master_template=True,
            master_branch=self.lggs,
        )
        tfsg_masters = Plan.objects.filter(
            underwriter=RMA3_UNDERWRITER,
            is_master_template=True,
            master_branch=self.tfsg,
        )
        self.assertEqual(lggs_masters.count(), 72)
        self.assertEqual(tfsg_masters.count(), 72)

        lggs_scheme_plans = Plan.objects.filter(
            scheme=self.lggs_scheme,
            underwriter=RMA3_UNDERWRITER,
            is_master_template=False,
        )
        tfsg_scheme_plans = Plan.objects.filter(
            scheme=self.tfsg_scheme,
            underwriter=RMA3_UNDERWRITER,
            is_master_template=False,
        )
        self.assertEqual(lggs_scheme_plans.count(), 72)
        self.assertEqual(tfsg_scheme_plans.count(), 72)

        # Spot-check rates (UW == Binder, Wholesale == UW + 30% branch rate) & Sheet 2 rules on each plan group
        sm = lggs_masters.get(template_code='RMA3SM1864R10K')
        self.assertEqual(sm.main_uw_premium, Decimal('26.50'))
        self.assertEqual(sm.binder_rate, Decimal('26.50'))
        self.assertEqual(sm.wholesale_rate, Decimal('34.00'))
        self.assertEqual((sm.spouses_allowed, sm.children_allowed, sm.extended_allowed), (0, 0, 20))
        self.assertEqual(sm.waiting_period, 3)
        self.assertEqual(sm.lapse_period, 2)

        sp = lggs_masters.get(template_code='RMA3SP6574R50K')
        self.assertEqual(sp.main_uw_premium, Decimal('545.32'))
        self.assertEqual(sp.binder_rate, Decimal('545.32'))
        self.assertEqual(sp.wholesale_rate, Decimal('709.00'))
        self.assertEqual((sp.spouses_allowed, sp.children_allowed, sp.extended_allowed), (0, 6, 20))

        ms = lggs_masters.get(template_code='RMA3MS6574R30K')
        self.assertEqual(ms.main_uw_premium, Decimal('349.00'))
        self.assertEqual(ms.binder_rate, Decimal('349.00'))
        self.assertEqual(ms.wholesale_rate, Decimal('454.00'))
        self.assertEqual((ms.spouses_allowed, ms.children_allowed, ms.extended_allowed), (1, 0, 20))

        fam10 = lggs_masters.get(template_code='RMA3FAM1864R10K')
        self.assertEqual(fam10.main_uw_premium, Decimal('63.59'))
        self.assertEqual(fam10.binder_rate, Decimal('63.59'))
        self.assertEqual(fam10.wholesale_rate, Decimal('83.00'))
        self.assertEqual((fam10.spouses_allowed, fam10.children_allowed, fam10.extended_allowed), (1, 6, 20))

        # Extended tiers on R10k plan are capped at R10k (5 age bands x 1 cover = 5 extended tiers)
        ext_tiers_10k = PlanMemberTier.objects.filter(
            plan=fam10,
            user_type__in=['Extended', 'Extended Child'],
        )
        self.assertEqual(ext_tiers_10k.count(), 5)
        ext_child_10k = ext_tiers_10k.get(user_type='Extended Child', age_from=0, age_to=17)
        self.assertEqual(ext_child_10k.underwriter_premium, Decimal('5.88'))
        self.assertEqual(ext_child_10k.binder_rate, Decimal('5.88'))
        self.assertEqual(ext_child_10k.wholesale_rate, Decimal('8.00'))
        self.assertEqual(ext_child_10k.premium, Decimal('8.00'))

        # Extended tiers on R50k plan include all 25 extended tiers (R10k..R30k across 5 age bands)
        fam50 = lggs_masters.get(template_code='RMA3FAM1864R50K')
        ext_tiers_50k = PlanMemberTier.objects.filter(
            plan=fam50,
            user_type__in=['Extended', 'Extended Child'],
        )
        self.assertEqual(ext_tiers_50k.count(), 25)

        # Simulate stale derived scheme plan + extended tier on TFSG with custom retail price
        tfsg_sm = tfsg_scheme_plans.get(template_code='RMA3SM1864R10K')
        tfsg_sm.binder_rate = Decimal('34.00')
        tfsg_sm.main_premium = Decimal('45.00')
        tfsg_sm.premium = Decimal('45.00')
        tfsg_sm.save(update_fields=['binder_rate', 'main_premium', 'premium'])
        tfsg_ext = PlanMemberTier.objects.get(
            plan=tfsg_sm, user_type='Extended Child', age_from=0, age_to=17
        )
        tfsg_ext.binder_rate = Decimal('8.00')
        tfsg_ext.save(update_fields=['binder_rate'])

        # 3. Re-running --apply is idempotent, repairs stale binder_rate, and preserves custom retail
        call_command('import_rma3_catalog', branches='LGGS,TFSG', apply=True, stdout=io.StringIO())
        self.assertEqual(lggs_masters.count(), 72)
        self.assertEqual(lggs_scheme_plans.count(), 72)
        self.assertEqual(tfsg_scheme_plans.count(), 72)

        tfsg_sm.refresh_from_db()
        self.assertEqual(tfsg_sm.binder_rate, Decimal('26.50'))
        self.assertEqual(tfsg_sm.wholesale_rate, Decimal('34.00'))
        self.assertEqual(tfsg_sm.main_premium, Decimal('45.00'))
        self.assertEqual(tfsg_sm.premium, Decimal('45.00'))
        tfsg_ext.refresh_from_db()
        self.assertEqual(tfsg_ext.binder_rate, Decimal('5.88'))
        self.assertEqual(tfsg_ext.wholesale_rate, Decimal('8.00'))

    def test_seventh_and_eighth_child_overflow_to_extended_rates_by_age(self):
        call_command('import_rma3_catalog', branches='LGGS', apply=True, stdout=io.StringIO())
        fam10 = Plan.objects.get(
            scheme=self.lggs_scheme,
            template_code='RMA3FAM1864R10K',
            is_master_template=False,
        )

        today = date.today()
        member = Member.objects.create(
            first_name='Thabo',
            last_name='Mokoena',
            id_number='8501015009087',
            date_of_birth=date(today.year - 40, 1, 1),
            phone_number='0821112222',
        )
        policy = Policy.objects.create(
            member=member,
            scheme=self.lggs_scheme,
            plan=fam10,
            premium_amount=fam10.effective_retail_rate,
            cover_amount=fam10.main_cover,
            start_date=today,
            is_complete=False,
        )

        # Add 6 included children (ages 5..10) -> all R0.00/mo
        for idx in range(6):
            Dependent.objects.create(
                policy=policy,
                first_name=f'Child{idx + 1}',
                last_name='Mokoena',
                relationship='Child',
                date_of_birth=date(today.year - (5 + idx), 1, 1),
                cover_amount=Decimal('5000.00'),
                premium_amount=Decimal('0.00'),
            )
        base_pricing = recalculate_policy_pricing(policy, save=True)
        self.assertEqual(base_pricing['total_premium'], Decimal('83.00'))

        # 7th child aged 10 (0-17) -> overflows to Extended Family at Extended Child rate (R8.00/mo)
        tier7 = resolve_dependent_addition(policy, 'Child', 10)
        self.assertTrue(tier7['overflowed_from_child'])
        self.assertEqual(tier7['effective_relationship'], 'Extended Family')
        self.assertEqual(tier7['premium_amount'], Decimal('8.00'))
        self.assertEqual(tier7['cover_amount'], Decimal('10000.00'))

        # Verify via Step 4 POST endpoint as well (7th child aged 10)
        self.client.force_login(self.admin_user)
        sess = self.client.session
        sess['policy_creation_pk'] = policy.pk
        sess.save()
        resp7 = self.client.post(
            reverse('members:step4_children_info', kwargs={'pk': policy.pk}),
            {
                'add_child': '1',
                'relationship': 'Child',
                'first_name': 'Lerato',
                'last_name': 'Mokoena',
                'gender': 'Female',
                'date_of_birth': date(today.year - 10, 1, 1).isoformat(),
            },
        )
        self.assertRedirects(resp7, reverse('members:step4_children_info', kwargs={'pk': policy.pk}))
        dep7 = Dependent.objects.get(policy=policy, first_name='Lerato')
        self.assertEqual(dep7.relationship, 'Extended Family')
        self.assertEqual(dep7.premium_amount, Decimal('8.00'))
        self.assertEqual(dep7.cover_amount, Decimal('10000.00'))

        # 8th child aged 19 (18-64) -> overflows to Extended Family at Extended 18-64 rate (R42.00/mo)
        resp8 = self.client.post(
            reverse('members:step4_children_info', kwargs={'pk': policy.pk}),
            {
                'add_child': '1',
                'relationship': 'Child',
                'first_name': 'Kabelo',
                'last_name': 'Mokoena',
                'gender': 'Male',
                'date_of_birth': date(today.year - 19, 1, 1).isoformat(),
            },
        )
        self.assertEqual(resp8.status_code, 302)
        dep8 = Dependent.objects.get(policy=policy, first_name='Kabelo')
        self.assertEqual(dep8.relationship, 'Extended Family')
        self.assertEqual(dep8.premium_amount, Decimal('42.00'))
        self.assertEqual(dep8.cover_amount, Decimal('10000.00'))

        policy.refresh_from_db()
        # Base R83 + R8 (0-17 ext child) + R42 (18-64 ext) = R133.00
        self.assertEqual(policy.premium_amount, Decimal('133.00'))

    def test_policy_detail_enforces_plan_dependent_allowances(self):
        today = date.today()
        ms_plan = Plan.objects.create(
            scheme=self.lggs_scheme,
            name='CNT MEMBER + SPOUSE - (18 - 64) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            premium=Decimal('90.00'),
            main_premium=Decimal('90.00'),
            spouses_allowed=1,
            children_allowed=0,
            extended_allowed=0,
            is_active=True,
        )
        mc_plan = Plan.objects.create(
            scheme=self.lggs_scheme,
            name='CNT MEMBER + CHILDREN - (18 - 64) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            premium=Decimal('70.00'),
            main_premium=Decimal('70.00'),
            spouses_allowed=0,
            children_allowed=6,
            extended_allowed=0,
            is_active=True,
        )

        # 1. Member & Spouse plan: blocks Child and Extended Family, allows 1 Spouse, blocks 2nd Spouse
        member_ms = Member.objects.create(
            first_name='Sipho',
            last_name='Dlamini',
            id_number='8502025009081',
            date_of_birth=date(today.year - 40, 2, 2),
            phone_number='0821113333',
        )
        pol_ms = Policy.objects.create(
            member=member_ms,
            scheme=self.lggs_scheme,
            plan=ms_plan,
            premium_amount=Decimal('90.00'),
            cover_amount=Decimal('10000.00'),
            start_date=today,
        )
        self.client.force_login(self.admin_user)
        detail_url_ms = reverse('members:policy_detail', args=[pol_ms.pk])

        # Child blocked on Member & Spouse
        self.client.post(detail_url_ms, {
            'save_dependent': '1',
            'dep-first_name': 'Junior',
            'dep-last_name': 'Dlamini',
            'dep-relationship': 'Child',
            'dep-gender': 'Male',
            'dep-date_of_birth': date(today.year - 8, 1, 1).isoformat(),
        })
        self.assertEqual(pol_ms.dependents.count(), 0)

        # Extended blocked on Member & Spouse (extended_allowed=0)
        self.client.post(detail_url_ms, {
            'save_dependent': '1',
            'dep-first_name': 'Gogo',
            'dep-last_name': 'Dlamini',
            'dep-relationship': 'Extended Family',
            'dep-gender': 'Female',
            'dep-date_of_birth': date(today.year - 68, 1, 1).isoformat(),
        })
        self.assertEqual(pol_ms.dependents.count(), 0)

        # 1st Spouse allowed, 2nd Spouse blocked
        self.client.post(detail_url_ms, {
            'save_dependent': '1',
            'dep-first_name': 'Nomsa',
            'dep-last_name': 'Dlamini',
            'dep-relationship': 'Spouse',
            'dep-gender': 'Female',
            'dep-date_of_birth': date(today.year - 38, 3, 3).isoformat(),
        })
        member_ms.refresh_from_db()
        self.assertEqual(member_ms.spouse_first_name, 'Nomsa')

        self.client.post(detail_url_ms, {
            'save_dependent': '1',
            'dep-first_name': 'SecondSpouse',
            'dep-last_name': 'Dlamini',
            'dep-relationship': 'Spouse',
            'dep-gender': 'Female',
            'dep-date_of_birth': date(today.year - 35, 3, 3).isoformat(),
        })
        member_ms.refresh_from_db()
        self.assertEqual(member_ms.spouse_first_name, 'Nomsa')

        # 2. Member + Children plan (spouses_allowed=0, children_allowed=6, extended_allowed=0):
        #    blocks Spouse and blocks 7th Child
        member_mc = Member.objects.create(
            first_name='Zanele',
            last_name='Nkosi',
            id_number='8603030009082',
            date_of_birth=date(today.year - 39, 3, 3),
            phone_number='0821114444',
        )
        pol_mc = Policy.objects.create(
            member=member_mc,
            scheme=self.lggs_scheme,
            plan=mc_plan,
            premium_amount=Decimal('70.00'),
            cover_amount=Decimal('10000.00'),
            start_date=today,
        )
        detail_url_mc = reverse('members:policy_detail', args=[pol_mc.pk])

        # Spouse blocked via save_spouse
        self.client.post(detail_url_mc, {
            'save_spouse': '1',
            'spouse-spouse_first_name': 'Bongani',
            'spouse-spouse_last_name': 'Nkosi',
            'spouse-spouse_gender': 'Male',
            'spouse-spouse_date_of_birth': date(today.year - 40, 1, 1).isoformat(),
        })
        member_mc.refresh_from_db()
        self.assertEqual(member_mc.spouse_first_name, '')

        # Add 6 children -> 7th Child blocked since extended_allowed=0
        for idx in range(6):
            Dependent.objects.create(
                policy=pol_mc,
                first_name=f'Kid{idx + 1}',
                last_name='Nkosi',
                relationship='Child',
                date_of_birth=date(today.year - (4 + idx), 1, 1),
            )
        self.client.post(detail_url_mc, {
            'save_dependent': '1',
            'dep-first_name': 'KidSeven',
            'dep-last_name': 'Nkosi',
            'dep-relationship': 'Child',
            'dep-gender': 'Female',
            'dep-date_of_birth': date(today.year - 12, 1, 1).isoformat(),
        })
        self.assertEqual(pol_mc.dependents.count(), 6)
