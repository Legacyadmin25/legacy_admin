import io
from datetime import date
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Dependent, Member, Policy, PolicyNote
from schemes.models import Plan, Scheme


class FixShepstoneAuditCommandTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='KZN Branch', bank=self.bank, code='KZN01')
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name='SHEPSTONE FUNERAL SERVICE',
            prefix='SFS',
            registration_no='REG-100',
            fsp_number='FSP-100',
            email='shepstone@example.com',
            phone='0390001111',
            debit_order_no='DO-100',
            account_no='620001111',
        )

        self.plan_single_18_64 = self._make_plan('CNT SINGLE MEMBER - (18 - 64) - R30 000', 45, 30000, 18, 64)
        self.plan_single_75_89 = self._make_plan('CNT SINGLE MEMBER - (75 - 89) - R30 000', 106, 30000, 75, 99)
        self.plan_ms_18_64 = self._make_plan('CNT MEMBER + SPOUSE PLAN - (18 - 64) - R30 000', 115, 30000, 18, 64, spouses=1)
        self.plan_mc_18_64 = self._make_plan('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R30 000', 62, 30000, 18, 64, children=6)
        self.plan_fam_18_64 = self._make_plan('CNT FAMILY PLAN - (18 - 64) - R30 000', 95, 30000, 18, 64, spouses=1, children=6)
        self.plan_fam_65_74 = self._make_plan('CNT FAMILY PLAN - (65 - 74) - R30 000', 162, 30000, 65, 74, spouses=1, children=6)
        self.plan_fam_75_89 = self._make_plan('CNT FAMILY PLAN - (75 - 89) - R30 000', 162, 30000, 75, 99, spouses=1, children=6)
        self.plan_mc_65_74 = self._make_plan('CNT MEMBER + CHILDREN PLAN - (65 - 74) - R30 000', 186, 30000, 65, 74, children=6)
        self.plan_m6_18_64 = self._make_plan('CNT MEMBER + 6 PLAN - (18 - 64) - R30 000', 215, 30000, 18, 64, spouses=1, children=6, extended=6)
        self.plan_m6_65_74 = self._make_plan('CNT MEMBER + 6 PLAN - (65 - 74) - R30 000', 230, 30000, 65, 74, spouses=1, children=6, extended=6)
        self.plan_m6_75_89 = self._make_plan('CNT MEMBER + 6 PLAN - (75 - 89) - R30 000', 230, 30000, 75, 99, spouses=1, children=6, extended=6)
        self.plan_m9_18_64 = self._make_plan('CNT MEMBER + 9 PLAN - (18 - 64) - R30 000', 318, 30000, 18, 64, spouses=1, children=6, extended=9)

        # LGS000205: missing Aiden Pillay + Mala Devi Persad DOB/ID fix
        self.pol_205 = self._create_policy('LGS000205', 'Patricia', 'Pillay', '7403250268082', date(1974, 3, 25), 'Female', self.plan_m6_18_64)
        Dependent.objects.create(
            policy=self.pol_205, relationship='Extended Family', first_name='Mala Devi', last_name='Persad',
            id_number='', date_of_birth=date(1964, 8, 9), gender='Female', cover_amount=30000,
        )

        # LGS000298: missing Joash & Isabella Solomon
        self.pol_298 = self._create_policy('LGS000298', 'Jonathan', 'Solomon', '8306235123083', date(1983, 6, 23), 'Male', self.plan_m6_18_64)

        # 4 spouse fixes
        self.pol_gfs188 = self._create_policy(
            'GFS188', 'Pershan', 'Heera', '9602075082085', date(1996, 2, 7), 'Male', self.plan_fam_18_64,
            spouse=('Yasheeka', 'Manilal', '2090311081', date(2000, 2, 9), 'Female'),
        )
        self.pol_sfs920 = self._create_policy(
            'SFS920', 'Premnath', 'Matura', '5410235071087', date(1954, 10, 23), 'Male', self.plan_fam_65_74,
            spouse=('Premnath', 'Umawathie', '6305230832088', date(1963, 5, 23), 'Female'),
        )
        self.pol_sfs761 = self._create_policy(
            'SFS761', 'Rufus Michael', 'Michael', '5608035146088', date(1956, 8, 3), 'Male', self.plan_fam_65_74,
            spouse=('Muniamah', 'Michael', '', date(1956, 8, 3), 'Female'),
        )

        # SFS945: Single Member (75-89) with adult Child & missing-zero Child -> Member + 6
        self.pol_sfs945 = self._create_policy(
            'SFS945', 'Isabel Sandra', 'Stephen', '4909020177083', date(1949, 9, 2), 'Female', self.plan_single_75_89,
            spouse=('Nirenjeni', 'Naidoo', '6806120244086', date(1968, 6, 12), 'Female'),
        )
        Dependent.objects.create(
            policy=self.pol_sfs945, relationship='Child', first_name='Viyal', last_name='Naidoo',
            id_number='9402185158085', date_of_birth=date(1994, 2, 18), gender='Male', cover_amount=30000,
        )
        Dependent.objects.create(
            policy=self.pol_sfs945, relationship='Child', first_name='Sarncia Kria', last_name='Naidoo',
            id_number='11140396083', date_of_birth=date(2011, 11, 14), gender='Female', cover_amount=30000,
        )

        # SFSF0000200: Member + 9 with 5 young kids stored as Extended Family
        self.pol_200 = self._create_policy(
            'SFSF0000200', 'Zaine', 'Gouws', '7810135223084', date(1978, 10, 13), 'Male', self.plan_m9_18_64,
            spouse=('Elma', 'Gouws', '7703100252081', date(1977, 3, 10), 'Female'),
        )
        Dependent.objects.create(
            policy=self.pol_200, relationship='Extended Family', first_name='Zaneal', last_name='Byrne',
            id_number='1609081276088', date_of_birth=date(2016, 9, 8), gender='Female', cover_amount=30000,
        )
        Dependent.objects.create(
            policy=self.pol_200, relationship='Extended Family', first_name='Zairon Anele', last_name='Gouws',
            id_number='2603306069088', date_of_birth=date(2026, 3, 30), gender='Male', cover_amount=30000,
        )

        # GFS170: adult Child 46 on Member + Children -> Member + 6 & Extended Family
        self.pol_gfs170 = self._create_policy('GFS170', 'Nonhlanhla Happy', 'Gumede', '5304120314084', date(1953, 4, 12), 'Female', self.plan_mc_65_74)
        Dependent.objects.create(
            policy=self.pol_gfs170, relationship='Child', first_name='Melokuhle Pinky', last_name='Gumede',
            id_number='8012050511085', date_of_birth=date(1980, 12, 5), gender='Female', cover_amount=30000,
        )

        # SFSF0000237: 77yo on 18-64 + swapped name
        self.pol_237 = self._create_policy('SFSF0000237', 'Robertson', 'Siegfried Elizabeth', '4911210143081', date(1949, 11, 21), 'Female', self.plan_single_18_64)

        # SFS9611111: duplicate policy cancelled by default
        self.pol_dup = self._create_policy('SFS9611111', 'Michendran', 'Govender', '9802125302083', date(1998, 2, 12), 'Male', self.plan_single_18_64)

        # SFS000825: upgrade Member+Spouse -> Family & add Kiara Naidu with follow-up PolicyNote
        self.pol_825 = self._create_policy(
            'SFS000825', 'Tickvalloo', 'Naidu', '7403065128083', date(1974, 3, 6), 'Male', self.plan_ms_18_64,
            spouse=('Venolla', 'Naidu', '7903090148089', date(1979, 3, 9), 'Female'),
        )

        # GFS184: upgrade Single Member -> Member + Children & add Leche + Aiden Naicker
        self.pol_gfs184 = self._create_policy('GFS184', 'Narainsamy Perumal', 'Naicker', '7207165239082', date(1972, 7, 16), 'Male', self.plan_single_18_64)

        # Cross-referenced Luhn-valid ID fixes
        self.pol_270 = self._create_policy('LGS000270', 'Kistamma', 'Moodley', '6402120049208', date(1964, 2, 12), 'Female', self.plan_single_18_64)
        self.pol_031 = self._create_policy('LGS000031', 'Ramasamy', 'Naicker', '6001015009087', date(1960, 1, 1), 'Male', self.plan_m6_18_64)
        Dependent.objects.create(
            policy=self.pol_031, relationship='Extended Family', first_name='Sodhala', last_name='Naicker',
            id_number='6504033188085', date_of_birth=date(1965, 4, 3), gender='Female', cover_amount=30000,
        )
        self.pol_800 = self._create_policy(
            'SFS000800', 'Moorgase', 'Ramdhun', '4801015009087', date(1948, 1, 1), 'Male', self.plan_fam_75_89,
            spouse=('Aadiamah', 'Ramdhun', '', date(1950, 3, 26), 'Female'),
        )
        self.pol_894 = self._create_policy('SFS000894', 'Brandon', 'Van Vollenhoven', '9001015009087', date(1990, 1, 1), 'Male', self.plan_m6_18_64)
        Dependent.objects.create(
            policy=self.pol_894, relationship='Extended Family', first_name='Vigia', last_name='Van Vollenhoven',
            id_number='651015', date_of_birth=date(1965, 10, 15), gender='Female', cover_amount=30000,
        )

    def _make_plan(self, name, prem, cover, amin, amax, spouses=0, children=0, extended=0):
        return Plan.objects.create(
            name=name,
            scheme=self.scheme,
            underwriter='Clientele',
            policy_type='cash',
            premium=Decimal(prem),
            main_premium=Decimal(prem),
            main_cover=Decimal(cover),
            main_uw_cover=Decimal(cover),
            main_uw_premium=Decimal(prem),
            main_age_from=amin,
            main_age_to=amax,
            spouses_allowed=spouses,
            children_allowed=children,
            extended_allowed=extended,
        )

    def _create_policy(self, pol_no, fname, lname, idn, dob, gender, plan, spouse=None):
        kwargs = dict(
            first_name=fname,
            last_name=lname,
            id_number=idn,
            date_of_birth=dob,
            gender=gender,
            phone_number='0712345678',
        )
        if spouse:
            kwargs.update(
                spouse_first_name=spouse[0],
                spouse_last_name=spouse[1],
                spouse_id_number=spouse[2],
                spouse_date_of_birth=spouse[3],
                spouse_gender=spouse[4],
            )
        m = Member.objects.create(**kwargs)
        return Policy.objects.create(
            member=m,
            scheme=self.scheme,
            plan=plan,
            policy_number=pol_no,
            membership_number=pol_no,
            cover_amount=plan.main_cover,
            premium_amount=plan.premium,
            status='active',
        )

    def test_dry_run_does_not_modify_and_apply_is_idempotent(self):
        # 1. Dry-run leaves DB untouched
        out_dry = io.StringIO()
        call_command('fix_shepstone_audit', stdout=out_dry)
        self.assertIn('DRY_RUN', out_dry.getvalue())
        self.assertEqual(self.pol_298.dependents.count(), 0)
        self.pol_sfs945.refresh_from_db()
        self.assertEqual(self.pol_sfs945.plan, self.plan_single_75_89)

        # 2. Apply persists all fixes (cancels SFS9611111 by default)
        out_apply = io.StringIO()
        call_command('fix_shepstone_audit', '--apply', stdout=out_apply)
        text = out_apply.getvalue()
        self.assertIn('APPLIED', text)

        # Added dependents
        self.assertTrue(
            any(d.first_name == 'Aiden' and d.relationship == 'Extended Family' for d in self.pol_205.dependents.all())
        )
        self.assertEqual(self.pol_298.dependents.filter(relationship='Child').count(), 2)

        # Spouse fixes
        self.pol_gfs188.member.refresh_from_db()
        self.pol_sfs920.member.refresh_from_db()
        self.pol_sfs761.member.refresh_from_db()
        self.assertEqual(self.pol_gfs188.member.spouse_id_number, '0002090311081')
        self.assertEqual(self.pol_sfs920.member.spouse_first_name, 'Umawathie')
        self.assertEqual(self.pol_sfs920.member.spouse_last_name, 'Matura')
        self.assertEqual(self.pol_sfs761.member.spouse_id_number, '6204250074087')
        self.assertEqual(self.pol_sfs761.member.spouse_date_of_birth, date(1962, 4, 25))

        # SFS945 plan & dependents
        self.pol_sfs945.refresh_from_db()
        self.assertEqual(self.pol_sfs945.plan, self.plan_m6_75_89)
        self.assertEqual(self.pol_sfs945.premium_amount, Decimal('230.00'))
        sarncia = next(d for d in self.pol_sfs945.dependents.all() if d.first_name == 'Sarncia Kria')
        self.assertEqual(sarncia.relationship, 'Extended Family')
        self.assertEqual(sarncia.id_number, '0011140396083')

        # SFSF0000200 children reclassified & statutory child cover applied
        zaneal = next(d for d in self.pol_200.dependents.all() if d.first_name == 'Zaneal')
        zairon = next(d for d in self.pol_200.dependents.all() if d.first_name == 'Zairon Anele')
        self.assertEqual(zaneal.relationship, 'Child')
        self.assertEqual(zaneal.cover_amount, Decimal('15000.00'))
        self.assertEqual(zairon.relationship, 'Child')
        self.assertEqual(zairon.cover_amount, Decimal('3750.00'))

        # GFS170 plan + adult Child
        self.pol_gfs170.refresh_from_db()
        self.assertEqual(self.pol_gfs170.plan, self.plan_m6_65_74)
        self.assertEqual(self.pol_gfs170.dependents.first().relationship, 'Extended Family')

        # SFSF0000237 plan + unswapped name + repriced premium
        self.pol_237.refresh_from_db()
        self.pol_237.member.refresh_from_db()
        self.assertEqual(self.pol_237.plan, self.plan_single_75_89)
        self.assertEqual(self.pol_237.premium_amount, Decimal('106.00'))
        self.assertEqual(self.pol_237.member.first_name, 'Siegfried Elizabeth')
        self.assertEqual(self.pol_237.member.last_name, 'Robertson')

        # SFS9611111 cancelled
        self.pol_dup.refresh_from_db()
        self.assertEqual(self.pol_dup.status, 'cancelled')

        # SFS000825 upgraded & Kiara Naidu added + PolicyNote logged
        self.pol_825.refresh_from_db()
        self.assertEqual(self.pol_825.plan, self.plan_fam_18_64)
        self.assertEqual(self.pol_825.premium_amount, Decimal('95.00'))
        kiara = next(d for d in self.pol_825.dependents.all() if d.first_name == 'Kiara')
        self.assertEqual(kiara.relationship, 'Child')
        self.assertEqual(kiara.cover_amount, Decimal('30000.00'))
        self.assertEqual(PolicyNote.objects.filter(policy=self.pol_825, tags__icontains='kiara-id-verify').count(), 1)

        # GFS184 upgraded & Leche + Aiden Naicker added
        self.pol_gfs184.refresh_from_db()
        self.assertEqual(self.pol_gfs184.plan, self.plan_mc_18_64)
        self.assertEqual(self.pol_gfs184.premium_amount, Decimal('62.00'))
        self.assertEqual(self.pol_gfs184.dependents.filter(relationship='Child').count(), 2)

        # 4 cross-referenced Luhn-valid ID fixes
        self.pol_270.member.refresh_from_db()
        self.assertEqual(self.pol_270.member.id_number, '6402120049087')
        self.assertEqual(self.pol_031.dependents.first().id_number, '6504030188085')
        self.pol_800.member.refresh_from_db()
        self.assertEqual(self.pol_800.member.spouse_id_number, '5003260693089')
        vigia = self.pol_894.dependents.first()
        self.assertEqual(vigia.id_number, '5509180196086')
        self.assertEqual(vigia.date_of_birth, date(1955, 9, 18))

        # 3. Second run is completely idempotent (changed=0, PolicyNote count still 1)
        out_second = io.StringIO()
        call_command('fix_shepstone_audit', '--apply', stdout=out_second)
        self.assertIn('changed=0,', out_second.getvalue())
        self.assertIn('repriced_items=0', out_second.getvalue())
        self.assertEqual(PolicyNote.objects.filter(policy=self.pol_825, tags__icontains='kiara-id-verify').count(), 1)
