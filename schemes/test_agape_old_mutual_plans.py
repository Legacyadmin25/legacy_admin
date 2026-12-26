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
from schemes.management.commands.import_agape_old_mutual_plans import AGAPE_OLD_MUTUAL_PLANS
from schemes.management.commands.match_agape_old_mutual_policies import _derive_sa_id_dob
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


class AgapeOldMutualPlansTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.lggs = Branch.objects.create(name='LGGS', code='LGGS', bank=self.bank)

        self.master_scheme = Scheme.objects.create(
            branch=self.lggs,
            name='LGGS — Master Templates',
            prefix='LGGS-MT',
            registration_no='MASTER-CATALOG',
            fsp_number='MASTER-CATALOG',
            email='master@example.com',
            phone='0110000000',
            debit_order_no='MASTER',
            account_no='1000000',
        )
        self.agape = Scheme.objects.create(
            branch=self.lggs,
            name='Agape Funeral Services',
            prefix='AGP',
            registration_no='REG-AGP',
            fsp_number='FSP-AGP',
            email='agape@example.com',
            phone='0110000001',
            debit_order_no='DO-AGP',
            account_no='1000001',
        )
        self.other = Scheme.objects.create(
            branch=self.lggs,
            name='Other Parlour',
            prefix='OTH',
            registration_no='REG-OTH',
            fsp_number='FSP-OTH',
            email='other@example.com',
            phone='0110000002',
            debit_order_no='DO-OTH',
            account_no='1000002',
        )

        # Standard Clientele Master plan + regular linked Agape CNT plan
        self.lggs_master = Plan.objects.create(
            scheme=self.master_scheme,
            master_branch=self.lggs,
            is_master_template=True,
            catalog_scope='branch',
            plan_type_group='CLIENTELE SINGLE MEMBERS',
            template_code='CNTSM1864R10K',
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('20.00'),
            binder_rate=Decimal('20.00'),
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('33.00'),
            main_premium=Decimal('33.00'),
            is_active=True,
        )
        self.agape_regular_cnt = Plan.objects.create(
            scheme=self.agape,
            master_plan=self.lggs_master,
            master_branch=self.lggs,
            is_master_template=False,
            catalog_scope='branch',
            plan_type_group='CLIENTELE SINGLE MEMBERS',
            template_code='CNTSM1864R10K',
            name='CNT SINGLE MEMBER - (18 - 64) - R10 000',
            underwriter='CLIENTELE',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('20.00'),
            binder_rate=Decimal('20.00'),
            wholesale_rate=Decimal('33.00'),
            premium=Decimal('50.00'),
            main_premium=Decimal('50.00'),
            is_active=True,
        )

    def test_direct_to_scheme_2tab_does_not_overwrite_regular_clientele_plans(self):
        self.assertEqual(len(AGAPE_OLD_MUTUAL_PLANS), 23)

        legacy_om = Plan.objects.create(
            scheme=self.agape,
            is_master_template=False,
            catalog_scope='branch',
            plan_type_group='OLD MUTUAL LEGACY',
            template_code='OMLEGACY10K',
            name='Old Mutual Funeral Plan',
            underwriter='Old Mutual',
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            main_uw_premium=Decimal('20.00'),
            binder_rate=Decimal('20.00'),
            wholesale_rate=Decimal('30.00'),
            premium=Decimal('45.00'),
            main_premium=Decimal('45.00'),
            is_active=True,
            is_diy_visible=True,
        )

        # Dry-run writes nothing
        out_dry = io.StringIO()
        call_command('import_agape_old_mutual_plans', stdout=out_dry)
        self.assertIn('DRY-RUN COMPLETE', out_dry.getvalue())
        self.assertEqual(Plan.objects.filter(scheme=self.agape, name__startswith='OMCNT').count(), 0)

        # Apply imports 23 standalone OMCNT plans ONLY onto Agape and deactivates all Old Mutual plans
        call_command('import_agape_old_mutual_plans', apply=True, stdout=io.StringIO())

        omcnt_agape = Plan.objects.filter(scheme=self.agape, name__startswith='OMCNT')
        self.assertEqual(omcnt_agape.count(), 23)
        self.assertEqual(Plan.objects.filter(scheme=self.other, name__startswith='OMCNT').count(), 0)
        self.assertEqual(Plan.objects.filter(is_master_template=True, name__startswith='OMCNT').count(), 0)
        self.assertTrue(all(p.master_plan_id is None and not p.is_master_template and p.underwriter == 'CLIENTELE' for p in omcnt_agape))
        self.assertTrue(all(not p.is_active and not p.is_diy_visible for p in omcnt_agape))

        legacy_om.refresh_from_db()
        self.assertFalse(legacy_om.is_active)
        self.assertFalse(legacy_om.is_diy_visible)

        # New 3 Member + Spouse (18-64) plans use cheaper CNTFAM1864* codes with Spouse-only rules
        for cover_lbl, code, uw, ws in (
            ('R10 000', 'CNTFAM1864R10K', '29.00', '48.00'),
            ('R15 000', 'CNTFAM1864R15K', '46.00', '72.00'),
            ('R20 000', 'CNTFAM1864R20K', '65.00', '96.00'),
        ):
            ms18 = Plan.objects.get(
                scheme=self.agape,
                name=f'OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - {cover_lbl}',
            )
            self.assertEqual(ms18.template_code, code)
            self.assertEqual(ms18.spouses_allowed, 1)
            self.assertEqual(ms18.children_allowed, 0)
            self.assertEqual(ms18.main_uw_premium, Decimal(uw))
            self.assertEqual(ms18.wholesale_rate, Decimal(ws))

        # Regular Clientele CNT plan on Agape is completely untouched
        self.agape_regular_cnt.refresh_from_db()
        self.assertEqual(self.agape_regular_cnt.name, 'CNT SINGLE MEMBER - (18 - 64) - R10 000')
        self.assertEqual(self.agape_regular_cnt.master_plan_id, self.lggs_master.pk)
        self.assertEqual(self.agape_regular_cnt.main_uw_premium, Decimal('20.00'))
        self.assertEqual(self.agape_regular_cnt.wholesale_rate, Decimal('33.00'))
        self.assertEqual(self.agape_regular_cnt.premium, Decimal('50.00'))
        self.assertTrue(self.agape_regular_cnt.is_active)

        # Row 15 (Member + Spouse) intentionally stays on CNTFAM6574R15K with Spouse-only rules
        ms_plan = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT MEMBER + SPOUSE PLAN - (65 - 74) - R15 000',
        )
        self.assertEqual(ms_plan.template_code, 'CNTFAM6574R15K')
        self.assertEqual(ms_plan.spouses_allowed, 1)
        self.assertEqual(ms_plan.children_allowed, 0)
        self.assertEqual(ms_plan.main_uw_premium, Decimal('98.00'))
        self.assertEqual(ms_plan.wholesale_rate, Decimal('214.00'))

        # Row 20 (Family) keeps CNTFAM6574R15K and Family rules
        fam_plan = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT FAMILY PLAN - (65 - 74) - R15 000',
        )
        self.assertEqual(fam_plan.template_code, 'CNTFAM6574R15K')
        self.assertEqual(fam_plan.spouses_allowed, 1)
        self.assertEqual(fam_plan.children_allowed, 6)
        self.assertEqual(fam_plan.main_uw_premium, Decimal('83.00'))
        self.assertEqual(fam_plan.wholesale_rate, Decimal('227.00'))

        # Set custom retail price on one OMCNT plan, then re-run -> idempotent & retail preserved
        sm10 = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT SINGLE MEMBER - (18 - 64) - R10 000',
        )
        sm10.premium = Decimal('49.00')
        sm10.main_premium = Decimal('49.00')
        sm10.save(update_fields=['premium', 'main_premium'])

        out_re = io.StringIO()
        call_command('import_agape_old_mutual_plans', apply=True, stdout=out_re)
        self.assertIn('created=0, updated=23', out_re.getvalue())
        self.assertEqual(Plan.objects.filter(scheme=self.agape, name__startswith='OMCNT').count(), 23)
        sm10.refresh_from_db()
        self.assertEqual(sm10.premium, Decimal('49.00'))
        self.assertEqual(sm10.main_premium, Decimal('49.00'))

    def test_master_clientele_sync_and_allocation_do_not_overwrite_agape_omcnt_plans(self):
        call_command('import_agape_old_mutual_plans', apply=True, stdout=io.StringIO())

        # Standard LGGS Clientele master update updates regular CNT plan, NOT Agape OMCNT plan
        call_command('update_lggs_clientele_rates', apply=True, stdout=io.StringIO())

        omcnt_sm10 = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT SINGLE MEMBER - (18 - 64) - R10 000',
        )
        self.assertIsNone(omcnt_sm10.master_plan_id)
        self.assertEqual(omcnt_sm10.main_uw_premium, Decimal('15.00'))
        self.assertEqual(omcnt_sm10.wholesale_rate, Decimal('25.00'))

        self.agape_regular_cnt.refresh_from_db()
        self.assertEqual(self.agape_regular_cnt.main_uw_premium, Decimal('15.00'))
        self.assertEqual(self.agape_regular_cnt.wholesale_rate, Decimal('33.00'))

        # Master allocation must NOT link Agape OMCNT plan to LGGS CNT master plan
        call_command(
            'allocate_branch_master_plans',
            branch='LGGS',
            underwriter='CLIENTELE',
            apply=True,
            stdout=io.StringIO(),
        )
        omcnt_sm10.refresh_from_db()
        self.assertIsNone(omcnt_sm10.master_plan_id)
        self.assertEqual(omcnt_sm10.main_uw_premium, Decimal('15.00'))
        self.assertEqual(omcnt_sm10.wholesale_rate, Decimal('25.00'))

    def test_match_agape_old_mutual_policies_and_split_extended_members(self):
        call_command('import_agape_old_mutual_plans', apply=True, stdout=io.StringIO())

        samples = [
            ('ABS000017', 'Johanna', 'Holland', '6207040100088'),
            ('ABS000036', 'Walter', 'Potberg', '7104085152083'),
            ('ABS000043', 'Coleen', 'Gertse', '6901270154084'),
            ('ABS000047', 'Micala', 'Julies', '0201010000081'),
            ('ABS000054', 'Delecia', 'Pretorius', '9001010000082'),
            ('ABS000064', 'Rollien', 'Viljoen', '8501010000083'),
            ('ABS00073', 'Margaret', 'Fourie', '6307110191080'),
            ('ABS000092', 'Phillipa', 'Moses', '7408060255088'),
            ('ABS1389', 'Chanel', 'Neelse', '8701270149086'),
            ('ABS1400', 'Arceda', 'Neelse', '6508170214080'),
            ('ABS1407', 'Berenice', 'Davids', '8803111205083'),
        ]
        pol_objs = {}
        for pol_no, fn, ln, idn in samples:
            m = Member.objects.create(
                first_name=fn,
                last_name=ln,
                id_number=idn,
                date_of_birth=date(1980, 1, 1),
                gender='Female',
                phone_number='0710000000',
            )
            pol_objs[pol_no] = Policy.objects.create(
                member=m,
                scheme=self.agape,
                plan=self.agape_regular_cnt,
                policy_number=pol_no,
                membership_number=pol_no,
                status='active',
                is_complete=True,
                cover_amount=Decimal('10000.00'),
                premium_amount=Decimal('50.00'),
            )

        # Both Family and Member+Spouse plans have an included R0.00 Spouse PlanMemberTier
        for plan_name in (
            'OMCNT FAMILY PLAN - (18 - 64) - R15 000',
            'OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R15 000',
        ):
            p = Plan.objects.get(scheme=self.agape, name=plan_name)
            sp_tier = PlanMemberTier.objects.get(plan=p, user_type='Spouse')
            self.assertEqual(sp_tier.premium, Decimal('0.00'))
            self.assertEqual(sp_tier.wholesale_rate, Decimal('0.00'))
            self.assertEqual(sp_tier.underwriter_premium, Decimal('0.00'))
            self.assertEqual(sp_tier.cover, Decimal('15000.00'))

        # Member+Spouse plans must NOT have Child PlanMemberTier rows
        ms15 = Plan.objects.get(scheme=self.agape, name='OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R15 000')
        self.assertFalse(PlanMemberTier.objects.filter(plan=ms15, user_type='Child').exists())

        # Verify SA ID -> DOB derivation including zero-stripped IDs
        self.assertEqual(_derive_sa_id_dob('602190414089'), ('0602190414089', date(2006, 2, 19)))
        self.assertEqual(_derive_sa_id_dob('1005310342082'), ('1005310342082', date(2010, 5, 31)))

        # Extra active non-OMCNT policy (not in AGAPE_POLICY_PLAN_MAP) with placeholder 1900-01-01 DOB
        non_omcnt_member = Member.objects.create(
            first_name='Rodrick',
            last_name='Klink',
            id_number='7409245075086',
            date_of_birth=date(1900, 1, 1),
            gender='Male',
            phone_number='0710000099',
        )
        non_omcnt_pol = Policy.objects.create(
            member=non_omcnt_member,
            scheme=self.agape,
            plan=self.agape_regular_cnt,
            policy_number='1055',
            membership_number='1055',
            status='active',
            is_complete=True,
            cover_amount=Decimal('10000.00'),
            premium_amount=Decimal('50.00'),
        )

        # Simulate placeholder 1900-01-02 DOB on ABS1400 main member (SA ID 6508170214080 -> 1965-08-17)
        Member.objects.filter(pk=pol_objs['ABS1400'].member_id).update(date_of_birth=date(1900, 1, 2))

        # Add the 4 active extended dependents + 1 child on ABS000092 (R10k -> R15k upgrade)
        # + 1 stale Spouse dependent on ABS000047 (R10k -> R15k upgrade) with non-zero premium R31.35
        # + Shakira Davids on ABS1407 with placeholder DOB 1900-01-02 and stale R79.00 premium
        Dependent.objects.bulk_create([
            Dependent(
                policy=pol_objs['ABS1389'], relationship='Extended Family',
                first_name='Salome', last_name='Constable', id_number='5706300136089',
                gender='Female', date_of_birth=date(1957, 6, 30),
                cover_amount=Decimal('10000.00'), premium_amount=Decimal('58.00'),
            ),
            Dependent(
                policy=pol_objs['ABS1407'], relationship='Child',
                first_name='Shakira', last_name='Davids', id_number='1005310342082',
                gender='Female', date_of_birth=date(1900, 1, 2),
                cover_amount=Decimal('15000.00'), premium_amount=Decimal('79.00'),
            ),
            Dependent(
                policy=pol_objs['ABS000047'], relationship='A Spouse',
                first_name='Test', last_name='Spouse', id_number='8503190147084',
                gender='Female', date_of_birth=date(1985, 3, 19),
                cover_amount=Decimal('10000.00'), premium_amount=Decimal('31.35'),
            ),
            Dependent(
                policy=pol_objs['ABS000092'], relationship='Child',
                first_name='James', last_name='Andries', id_number='1606015000081',
                gender='Male', date_of_birth=date(2016, 6, 1),
                cover_amount=Decimal('5000.00'), premium_amount=Decimal('0.00'),
            ),
            Dependent(
                policy=pol_objs['ABS1400'], relationship='Extended',
                first_name='Allister Andre', last_name='Neelse', id_number='8301125174080',
                gender='Male', date_of_birth=date(1983, 1, 12),
                cover_amount=Decimal('30000.00'), premium_amount=Decimal('68.00'),
            ),
            Dependent(
                policy=pol_objs['ABS1407'], relationship='Extended',
                first_name='Ismail', last_name='Edson', id_number='8811115178081',
                gender='Male', date_of_birth=date(1988, 11, 11),
                cover_amount=Decimal('15000.00'), premium_amount=Decimal('34.00'),
            ),
            Dependent(
                policy=pol_objs['ABS1407'], relationship='Extended',
                first_name='Keanan Quinton', last_name='Davids', id_number='609096296080',
                gender='Male', date_of_birth=date(2006, 9, 9),
                cover_amount=Decimal('15000.00'), premium_amount=Decimal('34.00'),
            ),
        ])

        # Dry-run rolls back cleanly
        out_dry = io.StringIO()
        call_command('match_agape_old_mutual_policies', stdout=out_dry)
        self.assertIn('DRY-RUN COMPLETE', out_dry.getvalue())
        pol_objs['ABS000017'].refresh_from_db()
        self.assertEqual(pol_objs['ABS000017'].plan_id, self.agape_regular_cnt.pk)
        self.assertEqual(Policy.objects.filter(scheme=self.agape, policy_number='ABS1400-1').count(), 0)

        # Apply matches all 11 policies and creates the 4 linked extended policies
        out_apply = io.StringIO()
        call_command('match_agape_old_mutual_policies', apply=True, stdout=out_apply)
        self.assertIn('updated=11', out_apply.getvalue())
        self.assertIn('dep_covers_updated=2', out_apply.getvalue())
        self.assertIn('dep_prems_zeroed=2', out_apply.getvalue())
        self.assertIn('dobs_fixed=3', out_apply.getvalue())
        self.assertIn('created=4', out_apply.getvalue())
        self.assertIn('dependent_rows_removed=4', out_apply.getvalue())

        sp_dep = Dependent.objects.get(policy=pol_objs['ABS000047'], relationship='Spouse')
        self.assertEqual(sp_dep.premium_amount, Decimal('0.00'))
        self.assertEqual(sp_dep.cover_amount, Decimal('15000.00'))

        # Placeholder 1900-01-02 DOBs repaired from SA ID numbers
        arceda = Member.objects.get(pk=pol_objs['ABS1400'].member_id)
        self.assertEqual(arceda.date_of_birth, date(1965, 8, 17))
        shakira = Dependent.objects.get(policy=pol_objs['ABS1407'], first_name='Shakira')
        self.assertEqual(shakira.date_of_birth, date(2010, 5, 31))
        self.assertEqual(shakira.premium_amount, Decimal('0.00'))

        # Non-OMCNT policy member also has placeholder DOB repaired without altering their plan
        non_omcnt_member.refresh_from_db()
        non_omcnt_pol.refresh_from_db()
        self.assertEqual(non_omcnt_member.date_of_birth, date(1974, 9, 24))
        self.assertEqual(non_omcnt_pol.plan_id, self.agape_regular_cnt.pk)

        expected = {
            'ABS000017': ('OMCNT SINGLE MEMBER - (18 - 64) - R15 000', Decimal('38.00')),
            'ABS000036': ('OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R20 000', Decimal('96.00')),
            'ABS000043': ('OMCNT SINGLE MEMBER - (18 - 64) - R15 000', Decimal('38.00')),
            'ABS000047': ('OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R15 000', Decimal('72.00')),
            'ABS000054': ('OMCNT SINGLE MEMBER - (18 - 64) - R15 000', Decimal('38.00')),
            'ABS000064': ('OMCNT SINGLE MEMBER - (18 - 64) - R15 000', Decimal('38.00')),
            'ABS00073': ('OMCNT SINGLE MEMBER - (18 - 64) - R15 000', Decimal('38.00')),
            'ABS000092': ('OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R15 000', Decimal('51.00')),
            'ABS1389': ('OMCNT SINGLE MEMBER - (18 - 64) - R15 000', Decimal('38.00')),
            'ABS1400': ('OMCNT SINGLE MEMBER - (18 - 64) - R30 000', Decimal('76.00')),
            'ABS1407': ('OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R15 000', Decimal('51.00')),
        }
        for pol_no, (exp_name, exp_prem) in expected.items():
            p = Policy.objects.select_related('plan').get(scheme=self.agape, policy_number=pol_no)
            self.assertEqual(p.plan.name, exp_name)
            self.assertEqual(p.premium_amount, exp_prem)
        self.assertEqual(
            Policy.objects.get(scheme=self.agape, policy_number='ABS000092').cover_amount,
            Decimal('15000.00'),
        )
        # Child on upgraded R10k -> R15k policy (age ~10 -> 50% band) scaled from R5 000 -> R7 500
        child_dep = Dependent.objects.get(policy=pol_objs['ABS000092'], relationship='Child')
        self.assertEqual(child_dep.cover_amount, Decimal('7500.00'))

        ext0 = Policy.objects.select_related('plan').get(scheme=self.agape, policy_number='ABS1389-1')
        self.assertEqual(ext0.parent_policy_id, pol_objs['ABS1389'].pk)
        self.assertEqual(ext0.plan.name, 'OMCNT SINGLE MEMBER - (65 - 74) - R15 000')
        self.assertEqual(ext0.premium_amount, Decimal('107.00'))

        ext1 = Policy.objects.select_related('plan').get(scheme=self.agape, policy_number='ABS1400-1')
        self.assertEqual(ext1.parent_policy_id, pol_objs['ABS1400'].pk)
        self.assertEqual(ext1.plan.name, 'OMCNT SINGLE MEMBER - (18 - 64) - R30 000')
        self.assertEqual(ext1.premium_amount, Decimal('76.00'))

        ext2 = Policy.objects.select_related('plan').get(scheme=self.agape, policy_number='ABS1407-1')
        self.assertEqual(ext2.parent_policy_id, pol_objs['ABS1407'].pk)
        self.assertEqual(ext2.plan.name, 'OMCNT SINGLE MEMBER - (18 - 64) - R15 000')
        self.assertEqual(ext2.premium_amount, Decimal('38.00'))

        ext3 = Policy.objects.select_related('plan').get(scheme=self.agape, policy_number='ABS1407-2')
        self.assertEqual(ext3.parent_policy_id, pol_objs['ABS1407'].pk)
        self.assertEqual(ext3.plan.name, 'OMCNT SINGLE MEMBER - (18 - 64) - R15 000')
        self.assertEqual(ext3.premium_amount, Decimal('38.00'))

        # Active child on ABS000092, Shakira on ABS1407, and included Spouse on ABS000047 remain; all 4 extended dependents removed
        self.assertEqual(Dependent.objects.filter(policy__scheme=self.agape).count(), 3)
        self.assertEqual(
            Dependent.objects.filter(policy__scheme=self.agape, relationship__icontains='extended').count(),
            0,
        )

        # Re-run is idempotent
        out_re = io.StringIO()
        call_command('match_agape_old_mutual_policies', apply=True, stdout=out_re)
        self.assertIn('updated=0, already_ok=11', out_re.getvalue())
        self.assertIn('dobs_fixed=0', out_re.getvalue())
        self.assertIn('created=0, updated=4', out_re.getvalue())

    def test_scheme_manager_cannot_reactivate_closed_old_mutual_plan(self):
        call_command('import_agape_old_mutual_plans', apply=True, stdout=io.StringIO())
        omcnt_plan = Plan.objects.get(
            scheme=self.agape,
            name='OMCNT SINGLE MEMBER - (18 - 64) - R15 000',
        )
        self.assertFalse(omcnt_plan.is_active)
        self.assertFalse(omcnt_plan.is_diy_visible)

        scheme_group, _ = Group.objects.get_or_create(name='Scheme Manager')
        User = get_user_model()
        scheme_user = User.objects.create_user(username='agape_scheme_mgr', password='Password123!')
        scheme_user.groups.add(scheme_group)
        scheme_user.assigned_schemes.add(self.agape)

        self.client.force_login(scheme_user)
        toggle_url = reverse('schemes:toggle_plan_visibility', args=[self.agape.pk, omcnt_plan.pk])

        r_active = self.client.post(toggle_url, {'toggle_field': 'is_active'})
        self.assertEqual(r_active.status_code, 302)
        r_diy = self.client.post(toggle_url, {'toggle_field': 'is_diy_visible'})
        self.assertEqual(r_diy.status_code, 302)

        omcnt_plan.refresh_from_db()
        self.assertFalse(omcnt_plan.is_active)
        self.assertFalse(omcnt_plan.is_diy_visible)
