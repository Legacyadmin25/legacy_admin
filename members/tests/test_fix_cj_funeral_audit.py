from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Beneficiary, Dependent, Member, Policy
from schemes.models import Plan, PlanTier, Scheme


class FixCJFuneralAuditCommandTests(TestCase):
    def setUp(self):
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
            name='CJ Funeral Undertakers',
            prefix='CJ',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='cj@lggs.test',
            phone='0810000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )

        # Create scheme plans (and master templates for a couple pulled dynamically)
        self.p_sm_1864_10k = self._make_plan('CNT SINGLE MEMBER - (18 - 64) - R10 000', 'CNTSM1864R10K', 10000, 33)
        self.p_sm_1864_15k = self._make_plan('CNT SINGLE MEMBER - (18 - 64) - R15 000', 'CNTSM1864R15K', 15000, 49)
        self.p_sm_1864_20k = self._make_plan('CNT SINGLE MEMBER - (18 - 64) - R20 000', 'CNTSM1864R20K', 20000, 67)
        self.p_sm_1864_25k = self._make_plan('CNT SINGLE MEMBER - (18 - 64) - R25 000', 'CNTSM1864R25K', 25000, 83)
        self.p_sm_1864_30k = self._make_plan('CNT SINGLE MEMBER - (18 - 64) - R30 000', 'CNTSM1864R30K', 30000, 99)

        self.p_sm_6574_15k = self._make_plan('CNT SINGLE MEMBER - (65 - 74) - R15 000', 'CNTSM6574R15K', 15000, 76, age_lo=65, age_hi=74)
        self.p_sm_6574_20k = self._make_plan('CNT SINGLE MEMBER - (65 - 74) - R20 000', 'CNTSM6574R20K', 20000, 101, age_lo=65, age_hi=74)
        self.p_sm_6574_30k = self._make_plan('CNT SINGLE MEMBER - (65 - 74) - R30 000', 'CNTSM6574R30K', 30000, 151, age_lo=65, age_hi=74)

        self.p_ms_1864_30k = self._make_plan('CNT MEMBER + SPOUSE PLAN - (18 - 64) - R30 000', 'CNTMS1864R30K', 30000, 173, spouses=1)
        self.p_mc_1864_10k = self._make_plan('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R10 000', 'CNTMC1864R10K', 10000, 46, children=6)
        self.p_mc_1864_15k = self._make_plan('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R15 000', 'CNTMC1864R15K', 15000, 62, children=6, with_tiers=True)
        self.p_mc_1864_20k = self._make_plan('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R20 000', 'CNTMC1864R20K', 20000, 92, children=6)
        self.p_mc_1864_30k = self._make_plan('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R30 000', 'CNTMC1864R30K', 30000, 136, children=6)

        self.p_m6_1864_15k = self._make_plan(
            'CNT MEMBER + 6 PLAN - (18 - 64) - R15 000', 'CNTM61864R15K', 15000, 209,
            spouses=1, children=6, extended=6, with_tiers=True,
        )
        self.p_m6_1864_20k = self._make_plan(
            'CNT MEMBER + 6 PLAN - (18 - 64) - R20 000', 'CNTM61864R20K', 20000, 274,
            spouses=1, children=6, extended=6, with_tiers=True,
        )
        self.p_m6_1864_30k = self._make_plan(
            'CNT MEMBER + 6 PLAN - (18 - 64) - R30 000', 'CNTM61864R30K', 30000, 405,
            spouses=1, children=6, extended=6, with_tiers=True,
        )
        self.p_m6_7589_30k = self._make_plan(
            'CNT MEMBER + 6 PLAN - (75 - 89) - R30 000', 'CNTM67584R30K', 30000, 536,
            age_lo=75, age_hi=89, spouses=1, children=6, extended=6, with_tiers=True,
        )

        # Phase 1: CJFU129 (Single with 3 Extended lives)
        self.cjfu129 = self._make_policy('CJFU129', 'Johan', 'Sidomu', '8609136222080', date(1986, 9, 13), 'Male', self.p_sm_1864_15k)
        for fn, ln, idn, dob in (
            ('Dominique', 'Smit', '9211215209085', date(1992, 11, 21)),
            ('Gerhardus Cohen', 'Visser', '8602095190083', date(1986, 2, 9)),
            ('Johnas', 'Visser', '8701316015085', date(1987, 1, 31)),
        ):
            Dependent.objects.create(
                policy=self.cjfu129, relationship='Extended Family',
                first_name=fn, last_name=ln, id_number=idn, date_of_birth=dob, gender='Male',
            )

        # Phase 2: Empty M+6 / M+Children downgrades
        self.cfu27 = self._make_policy('CFU000027', 'Andries', 'Van Rooyen', '7208036090084', date(1972, 8, 3), 'Male', self.p_m6_1864_30k)
        self.cjfu78 = self._make_policy('CJFU78', 'Macnel', 'Lesala', '0803256475085', date(2008, 3, 25), 'Male', self.p_mc_1864_30k)
        self.cjfu78_1 = self._make_policy('CJFU78-1', 'Macnel', 'Lesala', '0803256475085', date(2008, 3, 25), 'Male', self.p_mc_1864_20k)
        self.cjfu82 = self._make_policy('CJFU82', 'Hendrike', 'Eland', '6501065106081', date(1965, 1, 6), 'Male', self.p_mc_1864_30k)
        self.cjfu82_1 = self._make_policy('CJFU82-1', 'Hendrike', 'Eland', '6501065106081', date(1965, 1, 6), 'Male', self.p_mc_1864_10k)

        # Phase 3: CFU000013 (0 deps currently, has beneficiary Conrad Joey Guys)
        self.cfu13 = self._make_policy('CFU000013', 'Tollie Kenneth', 'Dlwati', '5003125721083', date(1950, 3, 12), 'Male', self.p_m6_7589_30k)
        Beneficiary.objects.create(
            policy=self.cfu13, relationship_to_main_member='Uncle',
            first_name='Conrad Joey', last_name='Guys', id_number='7411125276081',
            date_of_birth=date(1974, 11, 12), gender='Male', share=Decimal('100.00'),
        )

        # Phase 4: CFU000036 (currently M+Spouse R30k with 0 spouse/deps, has beneficiary Conrad Guys)
        self.cfu36 = self._make_policy('CFU000036', 'Derick', 'Links', '7302265161086', date(1973, 2, 26), 'Male', self.p_ms_1864_30k)
        Beneficiary.objects.create(
            policy=self.cfu36, relationship_to_main_member='Brother',
            first_name='Conrad', last_name='Guys', id_number='7411125276081',
            date_of_birth=date(1974, 11, 12), gender='Male', share=Decimal('100.00'),
        )

        # Phase 5: Pieter Goodwill Nero (5 policies on 18-64) + CJFU90
        self.abc63 = self._make_policy('ABC63', 'Pieter Goodwill', 'Nero', '6112205090084', date(1961, 12, 20), 'Male', self.p_sm_1864_20k)
        self.abc64 = self._make_policy('ABC64', 'Pieter Goodwill', 'Nero', '6112205090084', date(1961, 12, 20), 'Male', self.p_sm_1864_30k)
        self.cjfu62 = self._make_policy('CJFU62', 'Pieter Goodwill', 'Nero', '6112205090084', date(1961, 12, 20), 'Male', self.p_sm_1864_30k)
        self.cjfu62_1 = self._make_policy('CJFU62-1', 'Pieter Goodwill', 'Nero', '6112205090084', date(1961, 12, 20), 'Male', self.p_sm_1864_20k)
        self.cjfu66 = self._make_policy('CJFU66', 'Pieter Goodwill', 'Nero', '6112205090084', date(1961, 12, 20), 'Male', self.p_sm_1864_15k)
        self.cjfu90 = self._make_policy('CJFU90', 'Phete', 'Fransina', '720704025908', date(1972, 7, 4), 'Male', self.p_sm_1864_25k)

        # Phase 6: 4 remaining R45k over-splits
        self.cjfu139_1 = self._make_policy('CJFU139-1', 'Sonete Austin', 'Gqiba', '0312176161080', date(2003, 12, 17), 'Male', self.p_sm_1864_20k)
        self.cjfu140_1 = self._make_policy('CJFU140-1', 'Jan', 'Boer', '7203037581082', date(1972, 3, 3), 'Male', self.p_sm_1864_20k)
        self.cjfu161_1 = self._make_policy('CJFU161-1', 'Abram', 'Klip', '6210275144086', date(1962, 10, 2), 'Male', self.p_sm_1864_20k)
        self.cjfu168_1 = self._make_policy('CJFU168-1', 'Toy', 'Sandy', '6504155229086', date(1965, 4, 15), 'Male', self.p_sm_1864_20k)

        # Phase 7: Under-covered single policies
        self.cfu20 = self._make_policy('CFU000020', 'Magdeline', 'Eland', '6804160146089', date(1968, 4, 16), 'Female', self.p_sm_1864_30k)
        self.cjfu106 = self._make_policy('CJFU106', 'Liza', 'Pieterse', '8104230927081', date(1981, 4, 23), 'Female', self.p_sm_1864_25k)

    def _make_plan(
        self, name, code, cover, prem, age_lo=18, age_hi=64,
        spouses=0, children=0, extended=0, with_tiers=False,
    ):
        plan = Plan.objects.create(
            scheme=self.scheme,
            name=name,
            template_code=code,
            underwriter='CLIENTELE',
            main_cover=Decimal(cover),
            main_uw_cover=Decimal(cover),
            main_uw_premium=Decimal(prem) / Decimal('2'),
            wholesale_rate=Decimal(prem),
            premium=Decimal(prem),
            main_premium=Decimal(prem),
            min_age=age_lo,
            max_age=age_hi,
            spouses_allowed=spouses,
            children_allowed=children,
            extended_allowed=extended,
            is_active=True,
        )
        if with_tiers:
            PlanTier.objects.create(
                plan=plan, user_type='spouse', age_from=18, age_to=74,
                cover_amount=Decimal(cover), premium_amount=Decimal('0.00'),
            )
            PlanTier.objects.create(
                plan=plan, user_type='child', age_from=0, age_to=21,
                cover_amount=Decimal(cover), premium_amount=Decimal('0.00'),
            )
            PlanTier.objects.create(
                plan=plan, user_type='extended', age_from=18, age_to=89,
                cover_amount=Decimal(cover), premium_amount=Decimal('0.00'),
            )
        return plan

    def _make_policy(self, pol_no, fn, ln, idn, dob, gender, plan):
        member = Member.objects.create(
            first_name=fn,
            last_name=ln,
            id_number=idn,
            date_of_birth=dob,
            gender=gender,
            phone_number='0820000000',
        )
        return Policy.objects.create(
            member=member,
            scheme=self.scheme,
            plan=plan,
            policy_number=pol_no,
            membership_number=pol_no,
            unique_policy_number=pol_no,
            base_policy_number=pol_no,
            status='Active',
            payment_method='Cash',
            inception_date=date(2026, 1, 1),
            start_date=date(2026, 1, 1),
            cover_date=date(2026, 1, 1),
            cover_amount=plan.main_cover,
            premium_amount=plan.premium,
            is_complete=True,
        )

    def test_dry_run_makes_no_database_changes(self):
        before_count = Policy.objects.count()
        out = StringIO()
        call_command('fix_cj_funeral_audit', stdout=out)
        self.assertIn('DRY_RUN', out.getvalue())
        self.assertEqual(Policy.objects.count(), before_count)
        self.cjfu129.refresh_from_db()
        self.assertEqual(self.cjfu129.plan, self.p_sm_1864_15k)
        self.assertEqual(self.cfu13.dependents.count(), 0)
        self.assertEqual(self.cfu36.dependents.count(), 0)
        self.cjfu90.member.refresh_from_db()
        self.assertEqual(self.cjfu90.member.id_number, '720704025908')

    def test_apply_executes_all_phases_and_is_idempotent(self):
        out = StringIO()
        call_command('fix_cj_funeral_audit', '--apply', stdout=out)
        self.assertIn('APPLIED', out.getvalue())

        # Phase 1: CJFU129
        self.cjfu129.refresh_from_db()
        self.assertEqual(self.cjfu129.plan, self.p_m6_1864_15k)
        self.assertEqual(self.cjfu129.premium_amount, Decimal('209.00'))
        for dep in self.cjfu129.dependents.all():
            self.assertEqual(dep.cover_amount, Decimal('15000.00'))

        # Phase 2: empty downgrades
        for pol, expected_plan in (
            (self.cfu27, self.p_sm_1864_30k),
            (self.cjfu78, self.p_sm_1864_30k),
            (self.cjfu78_1, self.p_sm_1864_15k),
            (self.cjfu82, self.p_sm_1864_30k),
            (self.cjfu82_1, self.p_sm_1864_10k),
        ):
            pol.refresh_from_db()
            self.assertEqual(pol.plan, expected_plan)

        # Phase 3: CFU000013 active classified dependents (beneficiary NOT added as dep)
        self.cfu13.refresh_from_db()
        self.assertEqual(self.cfu13.plan, self.p_m6_7589_30k)
        deps13 = list(self.cfu13.dependents.order_by('id_number'))
        self.assertEqual(len(deps13), 3)
        dep13_ids = {d.id_number for d in deps13}
        self.assertEqual(dep13_ids, {'5910070190082', '9702040341085', '2408100673089'})
        self.assertNotIn('7411125276081', dep13_ids)
        self.assertNotIn('5003125721083', dep13_ids)
        # Child aged 2 gets statutory 25% of R30k = R7500; Extended get R30k
        by_id13 = {d.id_number: d for d in deps13}
        self.assertEqual(by_id13['5910070190082'].cover_amount, Decimal('30000.00'))
        self.assertEqual(by_id13['9702040341085'].cover_amount, Decimal('30000.00'))
        self.assertGreater(by_id13['2408100673089'].cover_amount, Decimal('0.00'))

        # Phase 4: CFU000036 + clone CFU000036-1
        self.cfu36.refresh_from_db()
        self.cfu36.member.refresh_from_db()
        self.assertEqual(self.cfu36.plan, self.p_m6_1864_30k)
        self.assertEqual(self.cfu36.member.spouse_first_name, 'Roseline')
        self.assertEqual(self.cfu36.member.spouse_last_name, 'Links')
        self.assertEqual(self.cfu36.member.spouse_id_number, '8004070478080')
        dep36_ids = {d.id_number for d in self.cfu36.dependents.all()}
        self.assertEqual(dep36_ids, {'0901225875086', '9603245536083'})
        self.assertNotIn('7411125276081', dep36_ids)

        cfu36_1 = Policy.objects.get(scheme=self.scheme, policy_number='CFU000036-1')
        self.assertEqual(cfu36_1.parent_policy_id, self.cfu36.id)
        self.assertEqual(cfu36_1.plan, self.p_m6_1864_30k)
        self.assertEqual(cfu36_1.cover_amount, Decimal('30000.00'))
        self.assertEqual(cfu36_1.member.spouse_first_name, 'Roseline')
        self.assertEqual(cfu36_1.member.spouse_id_number, '8004070478080')
        self.assertEqual({d.id_number for d in cfu36_1.dependents.all()}, {'0901225875086', '9603245536083'})
        self.assertEqual(cfu36_1.beneficiaries.count(), 1)
        self.assertEqual(cfu36_1.beneficiaries.first().id_number, '7411125276081')

        # Phase 5: Nero age band + CJFU90
        for pol, expected_plan in (
            (self.abc63, self.p_sm_6574_20k),
            (self.abc64, self.p_sm_6574_30k),
            (self.cjfu62, self.p_sm_6574_30k),
            (self.cjfu62_1, self.p_sm_6574_15k),
            (self.cjfu66, self.p_sm_6574_15k),
        ):
            pol.refresh_from_db()
            self.assertEqual(pol.plan, expected_plan)

        self.cjfu90.member.refresh_from_db()
        self.assertEqual(self.cjfu90.member.first_name, 'Fransina')
        self.assertEqual(self.cjfu90.member.last_name, 'Phete')
        self.assertEqual(self.cjfu90.member.id_number, '7207040259081')
        self.assertEqual(self.cjfu90.member.date_of_birth, date(1972, 7, 4))
        self.assertEqual(self.cjfu90.member.gender, 'Female')

        # Phase 6: 4 remaining R45k over-splits
        for pol in (self.cjfu139_1, self.cjfu140_1, self.cjfu161_1, self.cjfu168_1):
            pol.refresh_from_db()
            self.assertEqual(pol.plan, self.p_sm_1864_15k)

        # Phase 7: CFU000020-1 & CJFU106-1
        self.cfu20.refresh_from_db()
        self.assertEqual(self.cfu20.plan, self.p_sm_1864_30k)
        cfu20_1 = Policy.objects.get(scheme=self.scheme, policy_number='CFU000020-1')
        self.assertEqual(cfu20_1.plan, self.p_sm_1864_20k)
        self.assertEqual(cfu20_1.parent_policy_id, self.cfu20.id)
        self.assertEqual(cfu20_1.dependents.count(), 0)

        self.cjfu106.refresh_from_db()
        self.assertEqual(self.cjfu106.plan, self.p_sm_1864_30k)
        cjfu106_1 = Policy.objects.get(scheme=self.scheme, policy_number='CJFU106-1')
        self.assertEqual(cjfu106_1.plan, self.p_sm_1864_15k)
        self.assertEqual(cjfu106_1.parent_policy_id, self.cjfu106.id)
        self.assertEqual(cjfu106_1.dependents.count(), 0)

        # Re-run --apply: must be completely idempotent
        pol_total = Policy.objects.count()
        dep_total = Dependent.objects.count()
        ben_total = Beneficiary.objects.count()
        out2 = StringIO()
        call_command('fix_cj_funeral_audit', '--apply', stdout=out2)
        self.assertEqual(Policy.objects.count(), pol_total)
        self.assertEqual(Dependent.objects.count(), dep_total)
        self.assertEqual(Beneficiary.objects.count(), ben_total)
        self.assertIn('clone=UNCHANGED', out2.getvalue())

    def test_phase2_skips_downgrade_if_policy_has_dependents(self):
        Dependent.objects.create(
            policy=self.cfu27, relationship='Extended Family',
            first_name='Keep', last_name='Me', id_number='8001015009087',
            date_of_birth=date(1980, 1, 1), gender='Male',
        )
        out = StringIO()
        call_command('fix_cj_funeral_audit', '--apply', stdout=out)
        self.cfu27.refresh_from_db()
        self.assertEqual(self.cfu27.plan, self.p_m6_1864_30k)
        self.assertIn('SKIP CFU000027: has dependents', out.getvalue())

    def test_phase8_restores_swapped_main_members_and_removes_cancelled_extendeds(self):
        # 8A: CJFU 0000022 (Marhel Eland cancelled -> Syndey Sokhwena active Single R30k)
        p22 = self._make_policy('CJFU 0000022', 'Marhel', 'Eland', '8606040154086', date(1986, 6, 4), 'Female', self.p_m6_1864_30k)
        Dependent.objects.create(
            policy=p22, relationship='Extended Family',
            first_name='Syndey', last_name='Sokhwena', id_number='8407035061083',
            date_of_birth=date(1984, 7, 3), gender='Male',
        )

        # 8A: CJFU 0000024 (Eric Kasper cancelled -> Mafha Louw active Single R15k)
        p24 = self._make_policy('CJFU 0000024', 'Eric', 'Kasper', '8212106346086', date(1982, 12, 10), 'Male', self.p_m6_1864_15k)
        for fn, ln, idn, dob, g in (
            ('Mafha', 'Louw', '0509256439084', date(2005, 9, 25), 'Female'),
            ('Africa', 'Frederiks', '8411105163084', date(1984, 11, 10), 'Male'),
            ('Bet', 'Kasper', '9507141161088', date(1995, 7, 14), 'Male'),
        ):
            Dependent.objects.create(
                policy=p24, relationship='Extended Family',
                first_name=fn, last_name=ln, id_number=idn, date_of_birth=dob, gender=g,
            )

        # 8A: CJFU 0000027 (Petrus Kakora cancelled -> Marisha Kakora + 3 Active children on M+Children R15k)
        p27 = self._make_policy('CJFU 0000027', 'Petrus', 'Kakora', '8701265554084', date(1987, 1, 26), 'Male', self.p_m6_1864_15k)
        for fn, ln, idn, dob, g in (
            ('Macdrick', 'Steenkamp', '0804175938088', date(2008, 4, 17), 'Male'),
            ('Karisha', 'Kakora', '2506110398082', date(2025, 6, 11), 'Female'),
            ('Luaren', 'Kakora', '1502265657084', date(2015, 2, 26), 'Male'),
        ):
            Dependent.objects.create(
                policy=p27, relationship='Child',
                first_name=fn, last_name=ln, id_number=idn, date_of_birth=dob, gender=g,
            )
        for fn, ln, idn, dob, g in (
            ('Marisha', 'Kakora', '9202050165086', date(1992, 2, 5), 'Female'),
            ('Eunice', 'Steenkamp', '8804240388089', date(1988, 4, 24), 'Female'),
        ):
            Dependent.objects.create(
                policy=p27, relationship='Extended Family',
                first_name=fn, last_name=ln, id_number=idn, date_of_birth=dob, gender=g,
            )

        # 8B: Spouse swaps (CFU000012, CJFU 0000016, CJOM0023)
        p12 = self._make_policy('CFU000012', 'Ben', 'Baartman', '6703265699085', date(1967, 3, 26), 'Male', self.p_ms_1864_30k)
        p12.member.spouse_first_name = 'Maria'
        p12.member.spouse_last_name = 'Baartman'
        p12.member.spouse_id_number = '6303060157080'
        p12.member.spouse_date_of_birth = date(1963, 3, 6)
        p12.member.spouse_gender = 'Female'
        p12.member.phone_number = '0000000000'
        p12.member.save()

        p16 = self._make_policy('CJFU 0000016', 'Lya', 'Top', '7201020634082', date(1972, 1, 2), 'Female', self.p_ms_1864_30k)
        p16.member.spouse_first_name = 'Jacob'
        p16.member.spouse_last_name = 'Top'
        p16.member.spouse_id_number = '6505126073081'
        p16.member.spouse_date_of_birth = date(1965, 5, 12)
        p16.member.spouse_gender = 'Male'
        p16.member.phone_number = '0000000000'
        p16.member.save()

        p23 = self._make_policy('CJOM0023', 'Lya', 'Top', '7201020634082', date(1972, 1, 2), 'Female', self.p_ms_1864_30k)
        Dependent.objects.create(
            policy=p23, relationship='Spouse',
            first_name='Jacob', last_name='Top', id_number='6505126073081',
            date_of_birth=date(1965, 5, 12), gender='Male',
        )

        # 8C: CJFU91 (Ronel Sandy <-> Toy Sandy)
        p91 = self._make_policy('CJFU91', 'Ronel', 'Sandy', '9803100327087', date(1998, 3, 10), 'Female', self.p_m6_1864_20k)
        for rel, fn, ln, idn, dob, g in (
            ('Child', 'Draylen', 'Joseph', '2305175482083', date(2023, 5, 17), 'Male'),
            ('Child', 'Elmin', 'Mahosi', '2103180489080', date(2021, 3, 18), 'Female'),
            ('Child', 'Malukai', 'Jacobs', '2109305575083', date(2021, 9, 30), 'Male'),
            ('Extended Family', 'Toy', 'Sandy', '6504155229086', date(1965, 4, 15), 'Male'),
            ('Extended Family', 'Marian', 'Jacobs', '8711070334085', date(1987, 11, 7), 'Female'),
            ('Extended Family', 'Noel Celinia', 'Kakora', '9105185584081', date(1991, 5, 18), 'Male'),
        ):
            Dependent.objects.create(
                policy=p91, relationship=rel,
                first_name=fn, last_name=ln, id_number=idn, date_of_birth=dob, gender=g,
            )

        # Dry-run must make zero changes
        out_dry = StringIO()
        call_command('fix_cj_funeral_audit', stdout=out_dry)
        p22.refresh_from_db()
        p22.member.refresh_from_db()
        self.assertEqual(p22.member.id_number, '8606040154086')
        self.assertEqual(p22.plan, self.p_m6_1864_30k)
        self.assertEqual(p24.dependents.count(), 3)
        self.assertEqual(p27.dependents.count(), 5)
        p91.member.refresh_from_db()
        self.assertEqual(p91.member.id_number, '9803100327087')

        # Apply fixes
        out = StringIO()
        call_command('fix_cj_funeral_audit', '--apply', stdout=out)
        self.assertIn('Phase 8 mains/-deps/plans   : 7 / -6 / 3', out.getvalue())

        p22.refresh_from_db()
        p22.member.refresh_from_db()
        self.assertEqual(p22.member.first_name, 'Syndey')
        self.assertEqual(p22.member.last_name, 'Sokhwena')
        self.assertEqual(p22.member.id_number, '8407035061083')
        self.assertEqual(p22.dependents.count(), 0)
        self.assertEqual(p22.plan, self.p_sm_1864_30k)

        p24.refresh_from_db()
        p24.member.refresh_from_db()
        self.assertEqual(p24.member.first_name, 'Mafha')
        self.assertEqual(p24.member.last_name, 'Louw')
        self.assertEqual(p24.member.id_number, '0509256439084')
        self.assertEqual(p24.dependents.count(), 0)
        self.assertEqual(p24.plan, self.p_sm_1864_15k)

        p27.refresh_from_db()
        p27.member.refresh_from_db()
        self.assertEqual(p27.member.first_name, 'Marisha')
        self.assertEqual(p27.member.last_name, 'Kakora')
        self.assertEqual(p27.member.id_number, '9202050165086')
        self.assertEqual(
            {d.id_number for d in p27.dependents.all()},
            {'0804175938088', '2506110398082', '1502265657084'},
        )
        self.assertEqual(p27.plan, self.p_mc_1864_15k)

        p12.refresh_from_db()
        p12.member.refresh_from_db()
        self.assertEqual(p12.member.id_number, '6303060157080')
        self.assertEqual(p12.member.spouse_id_number, '6703265699085')
        self.assertEqual(p12.member.phone_number, '0799104846')
        self.assertEqual(p12.dependents.count(), 0)

        for sp_pol in (p16, p23):
            sp_pol.refresh_from_db()
            sp_pol.member.refresh_from_db()
            self.assertEqual(sp_pol.member.first_name, 'Jacob')
            self.assertEqual(sp_pol.member.id_number, '6505126073081')
            self.assertEqual(sp_pol.member.spouse_first_name, 'Lya')
            self.assertEqual(sp_pol.member.spouse_id_number, '7201020634082')
            self.assertEqual(sp_pol.dependents.count(), 0)

        p91.refresh_from_db()
        p91.member.refresh_from_db()
        self.assertEqual(p91.member.first_name, 'Toy')
        self.assertEqual(p91.member.id_number, '6504155229086')
        p91_dep_ids = {d.id_number for d in p91.dependents.all()}
        self.assertIn('9803100327087', p91_dep_ids)
        self.assertNotIn('6504155229086', p91_dep_ids)
        self.assertEqual(len(p91_dep_ids), 6)

        # Idempotent second apply
        out2 = StringIO()
        call_command('fix_cj_funeral_audit', '--apply', stdout=out2)
        self.assertIn('Phase 8 mains/-deps/plans   : 0 / -0 / 0', out2.getvalue())
