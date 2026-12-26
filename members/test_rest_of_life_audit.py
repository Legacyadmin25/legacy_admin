from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Dependent, Member, Policy
from schemes.models import Plan, Scheme


class RestOfLifeAuditCommandTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(
            name='LGGS',
            bank=self.bank,
            code='LGGS',
            phone='0110000000',
            physical_address='1 Main St',
        )
        self.master_scheme = Scheme.objects.create(
            branch=self.branch,
            name='LGGS Master Templates',
            registration_no='REG-M',
            fsp_number='12345',
            email='master@example.com',
            phone='0110000001',
            debit_order_no='DO-M',
            account_no='100001',
        )
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='Rest of Life',
            registration_no='REG-ROL',
            fsp_number='0',
            email='none@none.co.za',
            phone='0',
            debit_order_no='DO-ROL',
            account_no='100002',
        )

        # Master catalog templates needed by the command (including retail != wholesale on master
        # to verify the command sets scheme retail == wholesale).
        self.master_specs = {
            'CNTSM1864R10K': ('CNT SINGLE MEMBER - (18 - 64) - R10 000', 10000, '15.00', '33.00'),
            'CNTSM1864R15K': ('CNT SINGLE MEMBER - (18 - 64) - R15 000', 15000, '22.00', '49.00'),
            'CNTSM1864R20K': ('CNT SINGLE MEMBER - (18 - 64) - R20 000', 20000, '30.00', '67.00'),
            'CNTSM1864R25K': ('CNT SINGLE MEMBER - (18 - 64) - R25 000', 25000, '35.00', '78.00'),
            'CNTSM6574R15K': ('CNT SINGLE MEMBER - (65 - 74) - R15 000', 15000, '53.00', '80.00'),
            'CNTSM7584R15K': ('CNT SINGLE MEMBER - (75 - 89) - R15 000', 15000, '53.00', '87.00'),
            'CNTMC1864R10K': ('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R10 000', 10000, '21.00', '46.00'),
            'CNTMC1864R15K': ('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R15 000', 15000, '28.00', '62.00'),
            'CNTMC1864R20K': ('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R20 000', 20000, '42.00', '92.00'),
            'CNTMC1864R25K': ('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R25 000', 25000, '50.00', '110.00'),
            'CNTMC6574R10K': ('CNT MEMBER + CHILDREN PLAN - (65 - 74) - R10 000', 10000, '62.00', '112.00'),
            'CNTM61864R10K': ('CNT MEMBER + 6 PLAN - (18 - 64) - R10 000', 10000, '89.00', '143.00'),
            'CNTM61864R15K': ('CNT MEMBER + 6 PLAN - (18 - 64) - R15 000', 15000, '121.00', '209.00'),
            'CNTM61864R20K': ('CNT MEMBER + 6 PLAN - (18 - 64) - R20 000', 20000, '159.00', '274.00'),
            'CNTM61864R25K': ('CNT MEMBER + 6 PLAN - (18 - 64) - R25 000', 25000, '190.00', '338.00'),
            'CNTM66574R10K': ('CNT MEMBER + 6 PLAN - (65 - 74) - R10 000', 10000, '102.00', '165.00'),
            'CNTM66574R15K': ('CNT MEMBER + 6 PLAN - (65 - 74) - R15 000', 15000, '128.00', '245.00'),
            'CNTM66574R20K': ('CNT MEMBER + 6 PLAN - (65 - 74) - R20 000', 20000, '165.00', '323.00'),
            'CNTM67584R15K': ('CNT MEMBER + 6 PLAN - (75 - 89) - R15 000', 15000, '128.00', '273.00'),
            'CNTM67584R20K': ('CNT MEMBER + 6 PLAN - (75 - 89) - R20 000', 20000, '165.00', '360.00'),
            'CNTM91864R15K': ('CNT MEMBER + 9 PLAN - (18 - 64) - R15 000', 15000, '180.00', '260.00'),
            'CNTM91864R20K': ('CNT MEMBER + 9 PLAN - (18 - 64) - R20 000', 20000, '241.00', '341.00'),
            'CNTM96574R15K': ('CNT MEMBER + 9 PLAN - (65 - 74) - R15 000', 15000, '193.00', '305.00'),
            'CNTM131864R20K': ('CNT MEMBER + 13 PLAN - (18 - 64) - R20 000', 20000, '275.00', '413.00'),
        }
        self.masters = {}
        for code, (name, cov, uw, ws) in self.master_specs.items():
            uw_d = Decimal(uw)
            ws_d = Decimal(ws)
            self.masters[code] = Plan.objects.create(
                scheme=self.master_scheme,
                master_branch=self.branch,
                catalog_scope='branch',
                is_master_template=True,
                underwriter='CLIENTELE',
                template_code=code,
                name=name,
                main_cover=Decimal(cov),
                main_uw_cover=Decimal(cov),
                main_uw_premium=uw_d,
                binder_rate=uw_d,
                wholesale_rate=ws_d,
                main_premium=ws_d + Decimal('50.00'),
                premium=ws_d + Decimal('50.00'),
            )

        # Pre-create ONLY the existing M+ plans on Rest of Life so split SM/MC plans
        # must be auto-pulled from master templates.
        self.scheme_plans = {}
        for code in (
            'CNTM61864R10K', 'CNTM61864R15K', 'CNTM61864R20K', 'CNTM61864R25K',
            'CNTM66574R15K', 'CNTM66574R20K', 'CNTM67584R15K',
            'CNTM91864R15K', 'CNTM91864R20K',
        ):
            mp = self.masters[code]
            self.scheme_plans[code] = Plan.objects.create(
                scheme=self.scheme,
                master_branch=self.branch,
                master_plan=mp,
                catalog_scope='branch',
                is_master_template=False,
                underwriter='CLIENTELE',
                template_code=code,
                name=mp.name,
                main_cover=mp.main_cover,
                main_uw_cover=mp.main_uw_cover,
                main_uw_premium=mp.main_uw_premium,
                binder_rate=mp.binder_rate,
                wholesale_rate=mp.wholesale_rate,
                main_premium=mp.wholesale_rate,
                premium=mp.wholesale_rate,
            )

        # Phase 1: malformed policy number 2020-01-01
        self.pol_2020 = self._make_policy(
            '2020-01-01', 'Roselinah', 'Hlatshwayo', '8004200499089', date(1980, 4, 20), 'Female', 'CNTM91864R20K'
        )

        # Phase 2: 7 children who turned 21 + untouched Prince Masombuka & under-21 overflow
        self.p_10035 = self._make_policy('10035/23', 'Pretty', 'Madonsela', '8001010001081', date(1980, 1, 1), 'Female', 'CNTM91864R15K')
        self._add_dep(self.p_10035, 'Child', 'Vusi.P', 'Manganye', '0512185583089', date(2005, 12, 18), 'Male', prem='10.00')

        self.p_1051b = self._make_policy('1051/24-B', 'Main', 'Mlangeni', '6001010001081', date(1960, 1, 1), 'Female', 'CNTM66574R20K')
        self._add_dep(self.p_1051b, 'Child', 'Surprise', 'Mlangeni', '0505226223087', date(2005, 5, 22), 'Male')
        self._add_dep(self.p_1051b, 'Child', 'Dimkatso', 'Mahlangu', '0509181015082', date(2005, 9, 18), 'Female')

        self.p_872 = self._make_policy('872/2', 'Ndazi', 'Skosana', '5501010001081', date(1955, 1, 1), 'Female', 'CNTM66574R15K')
        self._add_dep(self.p_872, 'Child', 'Sphiwe', 'Sambo', '0512185756081', date(2005, 12, 18), 'Male')

        self.p_130 = self._make_policy('130/24', 'Sesana.Selina', 'Skosana', '8001010002081', date(1980, 1, 1), 'Female', 'CNTM91864R20K')
        self._add_dep(self.p_130, 'Child', 'Pearl', 'Masango', '0512180389086', date(2005, 12, 18), 'Female')

        self.p_00470 = self._make_policy('00470/22', 'Lilly', 'Mnguni', '7406280343080', date(1974, 6, 28), 'Female', 'CNTM91864R15K')
        self._add_dep(self.p_00470, 'Child', 'Ntokozo', 'Mnguni', '0512265855084', date(2005, 12, 26), 'Male')

        self.p_963 = self._make_policy('963/23', 'Annah', 'Nyathikazi', '5112180482083', date(1951, 12, 18), 'Female', 'CNTM66574R20K')
        self._add_dep(self.p_963, 'Child', 'Mthokozisi', 'Nyathikazi', '0512235314089', date(2005, 12, 23), 'Male')

        # Untouched: Prince Masombuka (invalid ID) & under-21 extended overflow & 85+ extended
        self.p_00504 = self._make_policy('00504/24', 'Johanna.Thoko', 'Masombuka', '6412190570086', date(1964, 12, 19), 'Female', 'CNTM61864R15K')
        self._add_dep(self.p_00504, 'Child', 'Prince', 'Masombuka', '0691235990087', date(2000, 1, 1), 'Male')
        self.p_2024 = self._make_policy('2024/25', 'Thembi', 'Maphanga', '8501010001081', date(1985, 1, 1), 'Female', 'CNTM61864R20K')
        self._add_dep(self.p_2024, 'Extended Family', 'Amugelang', 'Maphanga', '1903121065084', date(2019, 3, 12), 'Female')
        self.p_1093 = self._make_policy('1093/24', 'Main', 'Mashiane', '8001010003081', date(1980, 1, 1), 'Female', 'CNTM61864R20K')
        self._add_dep(self.p_1093, 'Extended Family', 'Tani', 'Mashiane', '2909090550088', date(1929, 9, 9), 'Female')

        # Phase 3: 4 over-tiered CNTM9 -> CNTM6 downgrades
        self.p_10025 = self._make_policy('10025/23', 'Elizabeth.Sara', 'Masango', '8001010004081', date(1980, 1, 1), 'Female', 'CNTM91864R15K')
        self.p_742 = self._make_policy('742/21', 'Johannah', 'Buda', '7701010001081', date(1977, 1, 1), 'Female', 'CNTM91864R15K')
        self.p_311 = self._make_policy('311/18', 'Lindiwe', 'Masuku', '8201010001081', date(1982, 1, 1), 'Female', 'CNTM91864R15K')
        self.p_870 = self._make_policy('870/21', 'Sesi.Johannah', 'Mabena', '7901010001081', date(1979, 1, 1), 'Female', 'CNTM91864R20K')
        self._add_dep(self.p_870, 'Extended Family', 'Daniel', 'Mabena', '4108275428081', date(1941, 8, 27), 'Male')

        # Phase 4 sample splits:
        # 1-extended, 0 children
        self.p_956 = self._make_policy('956/23', 'Angeline', 'Mafulako', '6501010001081', date(1965, 1, 1), 'Female', 'CNTM61864R15K')
        self._add_dep(self.p_956, 'Extended Family', 'Sello', 'Mafulako', '8405205404083', date(1984, 5, 20), 'Male')

        # 1-extended, 2 children
        self.p_1087 = self._make_policy('1087/25', 'Jessie.S', 'Kheswa', '7901010002081', date(1979, 1, 1), 'Female', 'CNTM61864R10K')
        self._add_dep(self.p_1087, 'Child', 'Child', 'One', '1501015000081', date(2015, 1, 1), 'Male')
        self._add_dep(self.p_1087, 'Child', 'Child', 'Two', '1801010000081', date(2018, 1, 1), 'Female')
        self._add_dep(self.p_1087, 'Extended Family', 'Ndleleni.E', 'Dlamini', '7906095504081', date(1979, 6, 9), 'Male')

        # 2-extended, 0 children (75-89 main member)
        self.p_062 = self._make_policy('062/16', 'Kgomotso', 'Baloyi', '4205095278082', date(1942, 5, 9), 'Male', 'CNTM67584R15K')
        self._add_dep(self.p_062, 'Extended Family', 'Jackie.Sello', 'Baloyi', '8802205373088', date(1988, 2, 20), 'Male')
        self._add_dep(self.p_062, 'Extended Family', 'Micheal', 'Thapelo', '9012015396084', date(1990, 12, 1), 'Male')

        # 2-extended, 1 child, with 81yo Pulane.M Magana -> CNTSM7584R15K
        self.p_1083 = self._make_policy('1083/25', 'France.M', 'Magana', '7501010001081', date(1975, 1, 1), 'Male', 'CNTM61864R15K')
        self._add_dep(self.p_1083, 'Child', 'Kid', 'Magana', '1601015000081', date(2016, 1, 1), 'Male')
        self._add_dep(self.p_1083, 'Extended Family', 'Petrus.L', 'Magana', '8304095329080', date(1983, 4, 9), 'Male')
        self._add_dep(self.p_1083, 'Extended Family', 'Pulane.M', 'Magana', '4501130192084', date(1945, 1, 13), 'Female')

    def _make_policy(self, pol_no, first, last, id_no, dob, gender, plan_code):
        plan = self.scheme_plans[plan_code]
        member = Member.objects.create(
            first_name=first,
            last_name=last,
            id_number=id_no,
            date_of_birth=dob,
            gender=gender,
            phone_number='0000000000',
            physical_address_line_1='1 Test Rd',
            physical_address_city='Bronkhorstspruit',
        )
        return Policy.objects.create(
            member=member,
            scheme=self.scheme,
            plan=plan,
            policy_number=pol_no,
            membership_number=pol_no,
            unique_policy_number=pol_no,
            member_branch='BRONKHORSTSPRUIT',
            inception_date=date(2027, 1, 1),
            start_date=date(2027, 1, 1),
            cover_date=date(2027, 1, 1),
            payment_method='EFT',
            status='active',
            is_complete=True,
            cover_amount=plan.main_cover,
            premium_amount=plan.effective_retail_rate,
        )

    def _add_dep(self, policy, rel, first, last, id_no, dob, gender, prem='0.00'):
        return Dependent.objects.create(
            policy=policy,
            relationship=rel,
            first_name=first,
            last_name=last,
            id_number=id_no,
            date_of_birth=dob,
            gender=gender,
            cover_amount=policy.cover_amount,
            premium_amount=Decimal(prem),
        )

    def test_dry_run_rolls_back_all_changes(self):
        before_pol_count = Policy.objects.filter(scheme=self.scheme).count()
        before_plan_count = Plan.objects.filter(scheme=self.scheme, is_master_template=False).count()

        out = StringIO()
        call_command('fix_rest_of_life_audit', stdout=out)

        self.assertIn('DRY-RUN COMPLETE', out.getvalue())
        self.assertEqual(Policy.objects.filter(scheme=self.scheme).count(), before_pol_count)
        self.assertEqual(Plan.objects.filter(scheme=self.scheme, is_master_template=False).count(), before_plan_count)
        self.assertTrue(Policy.objects.filter(scheme=self.scheme, policy_number='2020-01-01').exists())
        self.assertFalse(Policy.objects.filter(scheme=self.scheme, policy_number='2020/1').exists())
        self.assertEqual(
            self.p_10035.dependents.first().relationship,
            'Child',
        )

    def test_apply_fixes_all_phases_and_is_idempotent(self):
        out = StringIO()
        call_command('fix_rest_of_life_audit', '--apply', stdout=out)
        output = out.getvalue()
        self.assertIn('APPLIED:', output)

        # Phase 1: 2020-01-01 renamed -> 2020/1
        self.assertFalse(Policy.objects.filter(scheme=self.scheme, policy_number='2020-01-01').exists())
        renamed = Policy.objects.get(scheme=self.scheme, policy_number='2020/1')
        self.assertEqual(renamed.membership_number, '2020/1')

        # Phase 2: 7 children reclassified, untouched rows stay unchanged
        for pol in (self.p_10035, self.p_1051b, self.p_872, self.p_130, self.p_00470, self.p_963):
            for dep in pol.dependents.all():
                self.assertEqual(dep.relationship, 'Extended Family')
                self.assertEqual(dep.premium_amount, Decimal('0.00'))

        self.assertEqual(self.p_00504.dependents.first().relationship, 'Child')
        self.assertEqual(self.p_2024.dependents.first().relationship, 'Extended Family')
        self.assertEqual(self.p_1093.dependents.first().relationship, 'Extended Family')
        self.assertEqual(self.p_870.dependents.first().relationship, 'Extended Family')

        # Phase 3: direct plan corrections
        for pol, expected_code in (
            (self.p_10025, 'CNTM61864R15K'),
            (self.p_742, 'CNTM61864R15K'),
            (self.p_311, 'CNTM61864R15K'),
            (self.p_870, 'CNTM61864R20K'),
            (self.p_963, 'CNTM67584R20K'),
            (self.p_872, 'CNTM96574R15K'),
            (self.p_130, 'CNTM131864R20K'),
        ):
            pol.refresh_from_db()
            self.assertEqual(pol.plan.template_code, expected_code)
            self.assertEqual(pol.premium_amount, pol.plan.wholesale_rate)

        # Phase 4: splits & auto-pulled scheme plans (retail == wholesale)
        self.p_956.refresh_from_db()
        self.assertEqual(self.p_956.plan.template_code, 'CNTSM1864R15K')
        self.assertEqual(self.p_956.premium_amount, Decimal('49.00'))
        self.assertEqual(self.p_956.dependents.count(), 0)
        s_956_1 = Policy.objects.get(scheme=self.scheme, policy_number='956/23-1')
        self.assertEqual(s_956_1.parent_policy_id, self.p_956.pk)
        self.assertEqual(s_956_1.plan.template_code, 'CNTSM1864R15K')
        self.assertEqual(s_956_1.premium_amount, Decimal('49.00'))

        self.p_1087.refresh_from_db()
        self.assertEqual(self.p_1087.plan.template_code, 'CNTMC1864R10K')
        self.assertEqual(self.p_1087.dependents.count(), 2)
        self.assertTrue(all(d.relationship == 'Child' for d in self.p_1087.dependents.all()))
        s_1087_1 = Policy.objects.get(scheme=self.scheme, policy_number='1087/25-1')
        self.assertEqual(s_1087_1.plan.template_code, 'CNTSM1864R10K')
        self.assertEqual(s_1087_1.premium_amount, Decimal('33.00'))

        self.p_062.refresh_from_db()
        self.assertEqual(self.p_062.plan.template_code, 'CNTSM7584R15K')
        self.assertEqual(self.p_062.dependents.count(), 0)
        for sub_no in ('062/16-1', '062/16-2'):
            sub = Policy.objects.get(scheme=self.scheme, policy_number=sub_no)
            self.assertEqual(sub.parent_policy_id, self.p_062.pk)
            self.assertEqual(sub.plan.template_code, 'CNTSM1864R15K')

        self.p_1083.refresh_from_db()
        self.assertEqual(self.p_1083.plan.template_code, 'CNTMC1864R15K')
        self.assertEqual(self.p_1083.dependents.count(), 1)
        self.assertEqual(self.p_1083.dependents.first().relationship, 'Child')
        s_1083_1 = Policy.objects.get(scheme=self.scheme, policy_number='1083/25-1')
        s_1083_2 = Policy.objects.get(scheme=self.scheme, policy_number='1083/25-2')
        self.assertEqual(s_1083_1.plan.template_code, 'CNTSM1864R15K')
        self.assertEqual(s_1083_2.plan.template_code, 'CNTSM7584R15K')
        self.assertEqual(s_1083_2.premium_amount, Decimal('87.00'))

        # Verify pulled plans kept retail == wholesale (not master's +50 markup)
        pulled_sm = Plan.objects.get(scheme=self.scheme, template_code='CNTSM7584R15K', is_master_template=False)
        self.assertEqual(pulled_sm.effective_retail_rate, pulled_sm.wholesale_rate)
        self.assertEqual(pulled_sm.effective_retail_rate, Decimal('87.00'))

        # Re-run --apply: must be 100% idempotent
        count_after_first = Policy.objects.filter(scheme=self.scheme).count()
        out2 = StringIO()
        call_command('fix_rest_of_life_audit', '--apply', stdout=out2)
        output2 = out2.getvalue()
        self.assertEqual(Policy.objects.filter(scheme=self.scheme).count(), count_after_first)
        self.assertIn('Phase 1 renamed (2020-01-01 -> 2020/1): 0', output2)
        self.assertIn('updated=0, already_ok=7', output2)
        self.assertIn('splits_created=0, splits_synced=6', output2)
        self.assertIn('dependent_rows_removed=0', output2)
        self.assertIn('R+0.00', output2)
