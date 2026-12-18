from datetime import date
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from members.models import Dependent, Member, Policy
from schemes.models import Plan, Scheme


class FixTfsgAuditIssuesTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='Test Bank', branch_code='123456')
        self.branch = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)
        self.master_scheme = Scheme.objects.create(
            name='TFSG — Master Templates',
            branch=self.branch,
            prefix='TFSGM',
            registration_no='PENDING',
            fsp_number='PENDING',
            phone='0810000000',
            email='master@tfsg.test',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self._scheme_seq = 0

        # Target schemes touched by the command
        self.lesiding = self._make_scheme('Lesiding Granite & tombstone')
        self.buh = self._make_scheme('Buhlebenkosi')
        self.songiwe = self._make_scheme('Songiwe Group')
        self.marwane = self._make_scheme('Marwane')
        self.rabboni = self._make_scheme('Rabboni Funeral Services')
        self.kobo = self._make_scheme('Kobo ya Makoti Burial Society')
        self.sodinga = self._make_scheme('Sodinga Funeral')
        self.bmn = self._make_scheme('BMN Funerals')
        self.dandelion = self._make_scheme('Dandelion')
        self.dignify = self._make_scheme('Dignify Funeral Solutions')
        self.manase = self._make_scheme('Manase')
        self.amabinda = self._make_scheme('Amabinda')
        self.maake = self._make_scheme('Maake')
        self.patrick = self._make_scheme('Patrick Royal Funeral')

        # Build Clientele master templates needed across all tests
        master_defs = [
            ('CNT SINGLE MEMBER - (18 - 64) - R10 000', 'CNTSM1864R10K', 10000, 33),
            ('CNT SINGLE MEMBER - (65 - 74) - R10 000', 'CNTSM6574R10K', 10000, 50),
            ('CNT SINGLE MEMBER - (75 - 89) - R10 000', 'CNTSM7584R10K', 10000, 80),
            ('CNT MEMBER + SPOUSE PLAN - (18 - 64) - R10 000', 'CNTMS1864R10K', 10000, 60),
            ('CNT MEMBER + CHILDREN PLAN - (18 - 64) - R10 000', 'CNTMC1864R10K', 10000, 55),
            ('CNT FAMILY PLAN - (18 - 64) - R10 000', 'CNTFAM1864R10K', 10000, 68),
            ('CNT MEMBER + 6 PLAN - (18 - 64) - R10 000', 'CNTM61864R10K', 10000, 143),
            ('CNT MEMBER + 9 PLAN - (18 - 64) - R10 000', 'CNTM91864R10K', 10000, 177),
            ('CNT MEMBER + 13 PLAN - (18 - 64) - R10 000', 'CNTM131864R10K', 10000, 251),
            ('CNT MEMBER + 6 PLAN - (65 - 74) - R20 000', 'CNTM66574R20K', 20000, 340),
            ('CNT MEMBER + 6 PLAN - (75 - 89) - R20 000', 'CNTM67584R20K', 20000, 420),
            ('CNT MEMBER + 9 PLAN - (65 - 74) - R30 000', 'CNTM96574R30K', 30000, 520),
        ]
        self.master_plans = {}
        for name, code, cover, prem in master_defs:
            self.master_plans[code] = Plan.objects.create(
                scheme=self.master_scheme,
                master_branch=self.branch,
                is_master_template=True,
                catalog_scope='branch',
                name=name,
                template_code=code,
                main_cover=Decimal(str(cover)),
                premium=Decimal(str(prem)),
                main_premium=Decimal(str(prem)),
                is_active=True,
            )

    def _make_scheme(self, name: str) -> Scheme:
        self._scheme_seq += 1
        return Scheme.objects.create(
            name=name,
            branch=self.branch,
            prefix=f'T{self._scheme_seq:03d}',
            registration_no='PENDING',
            fsp_number='PENDING',
            phone='0810000000',
            email=f'{name.lower().replace(" ", "")[:20]}@tfsg.test',
            debit_order_no='PENDING',
            account_no='PENDING',
        )

    def _make_scheme_plan(self, scheme: Scheme, code: str) -> Plan:
        m = self.master_plans[code]
        return Plan.objects.create(
            scheme=scheme,
            master_plan_id=m.pk,
            name=m.name,
            template_code=m.template_code,
            main_cover=m.main_cover,
            premium=m.premium,
            main_premium=m.main_premium,
            is_active=True,
        )

    def _make_policy(
        self,
        scheme: Scheme,
        plan: Plan,
        policy_no: str,
        first_name: str,
        last_name: str,
        dob: date,
        id_number: str = '',
        passport: str = '',
        gender: str = 'Female',
        spouse_first: str = '',
        spouse_last: str = '',
    ) -> Policy:
        member = Member.objects.create(
            first_name=first_name,
            last_name=last_name,
            id_number=id_number,
            passport_number=passport,
            gender=gender,
            date_of_birth=dob,
            phone_number='0820000000',
            spouse_first_name=spouse_first,
            spouse_last_name=spouse_last,
            spouse_date_of_birth=date(1985, 1, 1) if spouse_first else None,
            spouse_gender='Male' if spouse_first else '',
        )
        return Policy.objects.create(
            member=member,
            scheme=scheme,
            plan=plan,
            policy_number=policy_no,
            membership_number=policy_no,
            status='Active',
            cover_amount=plan.main_cover,
            premium_amount=plan.premium,
        )

    def test_dry_run_makes_no_database_changes(self):
        sm18 = self._make_scheme_plan(self.songiwe, 'CNTSM1864R10K')
        self._make_policy(self.songiwe, sm18, 'SG000001', 'Mboniso', 'Nozibele', date(1993, 10, 1), '9310016017083')
        self._make_policy(self.songiwe, sm18, 'u000001', 'Mboniso', 'Nozibele', date(1993, 10, 1), '9310016017083')

        call_command('fix_tfsg_audit_issues')

        self.assertFalse(Policy.objects.filter(scheme=self.lesiding, policy_number='LGS002').exists())
        self.assertTrue(Policy.objects.filter(scheme=self.songiwe, policy_number='u000001').exists())

    def test_all_seven_phases_and_idempotency(self):
        # Phase 2: Buhlebenkosi F023 with Female twin, missing Male twin
        m6_buh = self._make_scheme_plan(self.buh, 'CNTM61864R10K')
        f023 = self._make_policy(self.buh, m6_buh, 'F023', 'Sifiso Robertson', 'Mokgatla', date(1980, 8, 21), '8008215640082', gender='Male')
        Dependent.objects.create(
            policy=f023,
            relationship='Child',
            first_name='M',
            last_name='Mokgatla',
            id_number='1604081161083',
            date_of_birth=date(2016, 4, 8),
            gender='Female',
        )

        # Phase 3: Songiwe SG000024 + duplicate u000024 + unique u000022 & u000032
        m6_sng = self._make_scheme_plan(self.songiwe, 'CNTM61864R10K')
        sm18_sng = self._make_scheme_plan(self.songiwe, 'CNTSM1864R10K')
        sm75_sng = self._make_scheme_plan(self.songiwe, 'CNTSM7584R10K')
        sg24 = self._make_policy(self.songiwe, m6_sng, 'SG000024', 'Nosipho', 'Madosi', date(1988, 5, 5), '8805050000086')
        Dependent.objects.create(
            policy=sg24,
            relationship='Extended Family',
            first_name='Cebo',
            last_name='Tom',
            id_number='',
            date_of_birth=date(1977, 12, 22),
            gender='Male',
        )
        self._make_policy(self.songiwe, m6_sng, 'u000024', 'Nosipho', 'Madosi', date(1988, 5, 5), '8805050000086')
        self._make_policy(self.songiwe, sm18_sng, 'u000022', 'Lindiwe', 'Madonsela', date(1986, 8, 17), '8608170216082')
        self._make_policy(self.songiwe, sm75_sng, 'u000032', 'Simanga Joseph', 'Phika', date(1946, 7, 27), '4607275443081', gender='Male')

        # Phase 4: Recovered IDs
        sm75_mar = self._make_scheme_plan(self.marwane, 'CNTSM7584R10K')
        self._make_policy(self.marwane, sm75_mar, 'MAR00043', 'Motlagomang', 'Mothobi', date(1948, 10, 8), '4810080528088')
        m6_rab = self._make_scheme_plan(self.rabboni, 'CNTM61864R10K')
        rfs42 = self._make_policy(self.rabboni, m6_rab, 'RFS0000042', 'Test', 'Main', date(1982, 1, 1), '8201015000085')
        Dependent.objects.create(policy=rfs42, relationship='Extended Family', first_name='Monki', last_name='Mohlakoana', id_number='', date_of_birth=date(2005, 12, 5), gender='Female')
        m6_sod = self._make_scheme_plan(self.sodinga, 'CNTM61864R10K')
        sfs12 = self._make_policy(self.sodinga, m6_sod, 'SFS12', 'Test', 'Sod', date(1980, 1, 1), '8001015000089')
        Dependent.objects.create(policy=sfs12, relationship='Extended Family', first_name='Ndomelela', last_name='Mejana', id_number='', date_of_birth=date(1998, 10, 24), gender='Male')

        # Phase 5: Fake placeholder 0000000 & corrupt Dandelion passport
        m6_bmn = self._make_scheme_plan(self.bmn, 'CNTM61864R10K')
        bmn9 = self._make_policy(self.bmn, m6_bmn, 'BMN00009', 'Main', 'BMN', date(1980, 1, 1), '8001015000089')
        Dependent.objects.create(policy=bmn9, relationship='Extended Family', first_name='Thandiwe', last_name='Buthelezi', id_number='7607230000000', date_of_birth=date(1976, 7, 23), gender='Female')
        sm65_dan = self._make_scheme_plan(self.dandelion, 'CNTSM6574R10K')
        dan4 = self._make_policy(self.dandelion, sm65_dan, 'DAN2_04', 'Katriena', 'Boekhouer', date(1953, 8, 12), id_number='', passport='5.30812E+12(CheckID)')

        # Phase 6: POL-* renames
        sm65_dig = self._make_scheme_plan(self.dignify, 'CNTSM6574R10K')
        dig14 = self._make_policy(self.dignify, sm65_dig, 'POL-546B396B', 'Nonkosi Catherine', 'Siyobi', date(1975, 10, 11), '7510110537082')
        sm18_man = self._make_scheme_plan(self.manase, 'CNTSM1864R10K')
        man2 = self._make_policy(self.manase, sm18_man, 'POL-98E9ADEE', 'Thapelo', 'Tsolo', date(1982, 7, 12), '8207125758089', gender='Male')

        # Phase 7: Plan & Age-Band repairs
        # 7a: Single Member (18-64) with Spouse + Child -> Family (18-64)
        sm18_pat = self._make_scheme_plan(self.patrick, 'CNTSM1864R10K')
        pat_fam = self._make_policy(self.patrick, sm18_pat, 'PRF_FAM', 'SingleWith', 'Fam', date(1985, 5, 5), spouse_first='Sp', spouse_last='Fam')
        Dependent.objects.create(policy=pat_fam, relationship='Child', first_name='Kid', last_name='Fam', id_number='', date_of_birth=date(2015, 1, 1), gender='Male')
        # 7b: Single Member (18-64) with 1 Spouse only -> Member + Spouse
        pat_sp = self._make_policy(self.patrick, sm18_pat, 'PRF_SP', 'SingleWith', 'Sp', date(1985, 5, 5), spouse_first='Only', spouse_last='Sp')
        # 7c: M+9 (18-64) with 11 Extended -> M+13 (18-64)
        m9_ama = self._make_scheme_plan(self.amabinda, 'CNTM91864R10K')
        ama11 = self._make_policy(self.amabinda, m9_ama, 'AMANV8260', 'Slindile', 'Madondela', date(1990, 1, 1))
        for i in range(11):
            Dependent.objects.create(policy=ama11, relationship='Extended Family', first_name=f'Ext{i}', last_name='Madondela', id_number='', date_of_birth=date(1975, 1, 1), gender='Female')
        # 7d: Over 89 (age 95) on 75-89 stays on 75-89; age 75 on 65-74 moves to 75-89; age 64 on 65-74 moves to 18-64
        sm75_ama = self._make_scheme_plan(self.amabinda, 'CNTSM7584R10K')
        ama95 = self._make_policy(self.amabinda, sm75_ama, 'AMANV8432', 'Flora', 'Kumalo', date(1931, 1, 1))
        m6_65_buh = self._make_scheme_plan(self.buh, 'CNTM66574R20K')
        buh75 = self._make_policy(self.buh, m6_65_buh, 'F008', 'Thebu Emily', 'Thobela', date(1951, 1, 1))
        sm65_pat = self._make_scheme_plan(self.patrick, 'CNTSM6574R10K')
        pat64 = self._make_policy(self.patrick, sm65_pat, 'PRF00013', 'Sophia', 'Matroos', date(1962, 6, 16))
        # 7e: Underage / corrupt age-0 / blank-ID 1980-01-01 default DOB skipped safely
        m6_maa = self._make_scheme_plan(self.maake, 'CNTM61864R10K')
        maa0 = self._make_policy(self.maake, m6_maa, 'MSFC-2025-110', 'Violet', 'Hlole', date(2026, 8, 25))
        m9_65_rab = self._make_scheme_plan(self.rabboni, 'CNTM96574R30K')
        rab_def = self._make_policy(self.rabboni, m9_65_rab, 'RFS0000025', 'Nobelongo', 'Nhlapo', date(1980, 1, 1), id_number='')

        # Run apply
        call_command('fix_tfsg_audit_issues', '--apply')

        # Assert Phase 1: LGS002 created with 6 named dependents
        lgs2 = Policy.objects.get(scheme=self.lesiding, policy_number='LGS002')
        self.assertEqual(lgs2.member.first_name, 'Mano')
        self.assertEqual(lgs2.member.id_number, '8104120542084')
        self.assertEqual(lgs2.plan.template_code, 'CNTM61864R10K')
        self.assertEqual(lgs2.dependents.count(), 6)

        # Assert Phase 2: Buhlebenkosi F023 now has both Female and Male twins
        self.assertEqual(f023.dependents.filter(first_name='M', last_name='Mokgatla').count(), 2)
        self.assertTrue(f023.dependents.filter(first_name='M', gender='Male', date_of_birth=date(2016, 4, 8)).exists())

        # Assert Phase 3: Songiwe u000024 deleted, SG000024 + u000022 + u000032 preserved
        self.assertFalse(Policy.objects.filter(scheme=self.songiwe, policy_number='u000024').exists())
        self.assertTrue(Policy.objects.filter(scheme=self.songiwe, policy_number='SG000024').exists())
        self.assertTrue(Policy.objects.filter(scheme=self.songiwe, policy_number='u000022').exists())
        self.assertTrue(Policy.objects.filter(scheme=self.songiwe, policy_number='u000032').exists())

        # Assert Phase 4: Recovered IDs synced
        mar43 = Policy.objects.get(scheme=self.marwane, policy_number='MAR00043')
        self.assertEqual(mar43.member.id_number, '4810040578088')
        self.assertEqual(mar43.member.date_of_birth, date(1948, 10, 4))
        self.assertEqual(rfs42.dependents.get(first_name='Monki').id_number, '0512051176083')
        self.assertEqual(sfs12.dependents.get(first_name='Ndomelela').id_number, '9810245972081')
        self.assertEqual(sg24.dependents.get(first_name='Cebo').id_number, '7712225715088')

        # Assert Phase 5: Placeholder ID & corrupt passport cleared
        self.assertEqual(bmn9.dependents.get(first_name='Thandiwe').id_number, '')
        dan4.member.refresh_from_db()
        self.assertEqual(dan4.member.passport_number, '')

        # Assert Phase 6: POL-* renamed
        dig14.refresh_from_db()
        man2.refresh_from_db()
        self.assertEqual(dig14.policy_number, 'DFS-TFSG-000014')
        self.assertEqual(man2.policy_number, 'MAN-ABC2')

        # Assert Phase 7: Plans repaired accurately
        pat_fam.refresh_from_db()
        pat_sp.refresh_from_db()
        ama11.refresh_from_db()
        ama95.refresh_from_db()
        buh75.refresh_from_db()
        pat64.refresh_from_db()
        maa0.refresh_from_db()
        rab_def.refresh_from_db()

        self.assertEqual(pat_fam.plan.template_code, 'CNTFAM1864R10K')
        self.assertEqual(pat_sp.plan.template_code, 'CNTMS1864R10K')
        self.assertEqual(ama11.plan.template_code, 'CNTM131864R10K')
        self.assertEqual(ama95.plan.template_code, 'CNTSM7584R10K')
        self.assertEqual(buh75.plan.template_code, 'CNTM67584R20K')
        self.assertEqual(pat64.plan.template_code, 'CNTSM1864R10K')
        self.assertEqual(maa0.plan.template_code, 'CNTM61864R10K')
        self.assertEqual(rab_def.plan.template_code, 'CNTM96574R30K')

        # Idempotency check: second run adds 0 duplicates and changes nothing
        call_command('fix_tfsg_audit_issues', '--apply')
        self.assertEqual(Policy.objects.filter(scheme=self.lesiding, policy_number='LGS002').count(), 1)
        self.assertEqual(f023.dependents.filter(first_name='M', last_name='Mokgatla').count(), 2)
