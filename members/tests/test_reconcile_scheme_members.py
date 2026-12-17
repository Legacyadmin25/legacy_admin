"""Tests for Legacy Core reconciliation service and management command."""

from datetime import date
from decimal import Decimal
from pathlib import Path
import tempfile

from django.core.management import call_command
from django.test import TestCase
import openpyxl
import pytest

from branches.models import Bank, Branch
from members.models import Dependent, Member, Policy, PolicyNote
from members.services_reconciliation import (
    REPORT_HEADERS,
    is_same_person_as_main,
    load_all_members_report,
    load_policy_insured,
    norm_id_13,
    norm_pol,
)
from schemes.models import Plan, PlanTier, Scheme


pytestmark = pytest.mark.django_db


def _build_policy_insured_xlsx(path: Path, rows: list[list]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Worksheet'
    headers = [
        'Branch', 'Policy Number', 'UW Policy Number', 'Start Date', 'Inception Date',
        'Cover Date', 'Easypay Number', 'Member Type', 'Fullnames', 'Surname',
        'ID Number', 'DOB', 'Gender', 'Cell', 'Email', 'Status',
        'Income Source', 'Payment Method', 'Citizenship', 'Resedence Country',
        'Address', 'Postal Code', 'Plan Name', 'Plan Code', 'Cover Amount', 'Premium',
    ]
    ws.append(headers)
    for row in rows:
        padded = list(row) + [None] * (len(headers) - len(row))
        ws.append(padded)
    wb.save(path)
    return path


def _build_all_members_xlsx(path: Path, rows: list[dict]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'All Members Report'
    ws.cell(1, 1, "Scheme Name: Thusho's Undertakers CC")
    ws.cell(3, 1, 'All Members Report')
    for idx, h in enumerate(REPORT_HEADERS, start=1):
        ws.cell(5, idx, h)
    for r_idx, row_dict in enumerate(rows, start=6):
        for c_idx, h in enumerate(REPORT_HEADERS, start=1):
            ws.cell(r_idx, c_idx, row_dict.get(h, ''))
    wb.save(path)
    return path


def _ins_row(pol, mtype, fullnames, surname, id_num, dob='1980-01-01', plan='OLD PLAN'):
    return [
        'Head Office', pol, None, '2025-09-01', '2025-09-01', '2026-03-01',
        '', mtype, fullnames, surname, id_num, dob, 'Male', '', '', 'Active',
        '', '', '', '', '', '', plan, '', 10000, 100,
    ]


class TestReconciliationUnitHelpers(TestCase):
    def test_normalization_and_same_person_detector(self):
        self.assertEqual(norm_pol('TH000094'), 'TH-94')
        self.assertEqual(norm_pol('TH00094'), 'TH-94')
        self.assertEqual(norm_id_13('9300145084'), '0009300145084')
        self.assertEqual(norm_id_13("'6107075153087"), '6107075153087')

        # Exact 13-digit ID match -> remove
        same, reason = is_same_person_as_main(
            'Kammies', 'Windvoel', '6107075153087', date(1961, 7, 7),
            'Windvoel', 'Kammies', '6107075153087', date(1961, 7, 7),
        )
        self.assertTrue(same)
        self.assertEqual(reason, 'exact_full_id_match')

        # 6-digit prefix + name match -> remove
        same, reason = is_same_person_as_main(
            'Shane', 'Brown', '610625', date(1961, 6, 25),
            'Brown', 'Shane', '6106255118084', date(1961, 6, 25),
        )
        self.assertTrue(same)
        self.assertEqual(reason, 'id_prefix_and_name_match')

        # Blank ID + equal DOB + matching name -> remove
        same, reason = is_same_person_as_main(
            'Eva', 'Nel', '', date(1975, 5, 5),
            'Nel', 'Eva', '', date(1975, 5, 5),
        )
        self.assertTrue(same)
        self.assertEqual(reason, 'dob_and_name_match_no_id')

        # Father/son same name with DISTINCT 13-digit IDs -> MUST NOT remove
        same, reason = is_same_person_as_main(
            'Mosito', 'John', '7104235355081', date(1971, 4, 23),
            'Mosito', 'John', '0703085102084', date(2007, 3, 8),
        )
        self.assertFalse(same)
        self.assertEqual(reason, 'distinct_full_ids_keep')


class TestReconcileSchemeMembersCommand(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='Test Bank', branch_code='123456')
        self.branch = Branch.objects.create(name='LGGS', bank=self.bank)
        self.scheme = Scheme.objects.create(
            branch=self.branch,
            name="Thusho's Undertakers CC",
            registration_no='REG001',
            fsp_number='49872',
            email='scheme@test.local',
            phone='0823006969',
            debit_order_no='DO1',
            account_no='ACC1',
        )
        self.plan_old = Plan.objects.create(
            name='CNT MEMBER + 9 PLAN - (18 - 64) - R10 000',
            scheme=self.scheme,
            premium=Decimal('200.00'),
            main_cover=Decimal('10000.00'),
            main_premium=Decimal('200.00'),
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=9,
            is_active=True,
        )
        self.plan_new = Plan.objects.create(
            name='CNT MEMBER + 13 PLAN - (18 - 64) - R10 000',
            scheme=self.scheme,
            premium=Decimal('320.00'),
            main_cover=Decimal('10000.00'),
            main_premium=Decimal('320.00'),
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=13,
            is_active=True,
        )
        PlanTier.objects.create(
            plan=self.plan_new,
            user_type='child',
            age_from=0,
            age_to=21,
            cover_amount=Decimal('5000.00'),
            premium_amount=Decimal('0.00'),
        )
        self.plan_family_65 = Plan.objects.create(
            name='CNT FAMILY PLAN - (65 - 74) - R30 000',
            scheme=self.scheme,
            premium=Decimal('450.00'),
            main_cover=Decimal('30000.00'),
            main_premium=Decimal('450.00'),
            spouses_allowed=1,
            children_allowed=6,
            extended_allowed=0,
            is_active=True,
        )
        PlanTier.objects.create(
            plan=self.plan_family_65,
            user_type='spouse',
            age_from=18,
            age_to=74,
            cover_amount=Decimal('30000.00'),
            premium_amount=Decimal('0.00'),
        )

    def _create_policy_bundle(self):
        # 1. TH00011: Swapped names + main-member-as-dependent (exact ID) + R2 plan change m+13 18-64 R10000
        m11 = Member.objects.create(
            first_name='Fredericks',
            last_name='Elroy',
            id_number='8110175108082',
            gender='Male',
            date_of_birth=date(1981, 10, 17),
            phone_number='0820000011',
        )
        p11 = Policy.objects.create(
            member=m11, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH00011', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )
        dep11_main_dup = Dependent.objects.create(
            policy=p11, relationship='Extended Family',
            first_name='Fredericks', last_name='Elroy',
            id_number='8110175108082', gender='Male', date_of_birth=date(1981, 10, 17),
        )
        dep11_child = Dependent.objects.create(
            policy=p11, relationship='Child',
            first_name='Young', last_name='Christian',
            id_number='1408225373087', gender='Male', date_of_birth=date(2014, 8, 22),
        )

        # 2. TH000117 & TH000118 sharing ONE Member (Jacob Meas) + Extended -> Spouse + R2 plan change
        m117 = Member.objects.create(
            first_name='Meas',
            last_name='Jacob',
            id_number='5205025973082',
            gender='Male',
            date_of_birth=date(1952, 5, 2),
            phone_number='0820000117',
        )
        p117 = Policy.objects.create(
            member=m117, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH000117', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )
        dep117_spouse = Dependent.objects.create(
            policy=p117, relationship='Extended Family',
            first_name='Meas', last_name='Boitumelo',
            id_number='620423', gender='Female', date_of_birth=date(1962, 4, 23),
        )
        # Main member dup with 6-digit prefix ID
        dep117_main_dup = Dependent.objects.create(
            policy=p117, relationship='Extended Family',
            first_name='Jacob', last_name='Meas',
            id_number='520502', gender='Male', date_of_birth=date(1952, 5, 2),
        )
        p118 = Policy.objects.create(
            member=m117, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH000118', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )

        # 3. TH00020: Father/son same name with DISTINCT 13-digit IDs -> dep must NOT be deleted!
        m20 = Member.objects.create(
            first_name='Mosito', last_name='John',
            id_number='7104235355081', gender='Male',
            date_of_birth=date(1971, 4, 23), phone_number='0820000020',
        )
        p20 = Policy.objects.create(
            member=m20, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH00020', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )
        dep20_son = Dependent.objects.create(
            policy=p20, relationship='Extended Family',
            first_name='Mosito', last_name='John',
            id_number='0703085102084', gender='Male', date_of_birth=date(2007, 3, 8),
        )

        # 4. TH00013: Blank-ID duplicate child (Junior Ernes) + surviving ID child (130302)
        m13 = Member.objects.create(
            first_name='Bangani', last_name='Lili Sam',
            id_number='6607105759084', gender='Male',
            date_of_birth=date(1966, 7, 10), phone_number='0820000013',
        )
        p13 = Policy.objects.create(
            member=m13, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH00013', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )
        dep13_blank = Dependent.objects.create(
            policy=p13, relationship='Child',
            first_name='Bangani', last_name='Junior Ernes',
            id_number='', gender='Male', date_of_birth=date(2013, 3, 2),
        )
        dep13_id = Dependent.objects.create(
            policy=p13, relationship='Child',
            first_name='Bangani', last_name='Junior Ernes',
            id_number='130302', gender='Male', date_of_birth=date(2013, 3, 2),
        )

        # 5. TH00062: Leading-zero ID normalization (3135173080? Wait: 10 digits zero-padded -> 0009300145084)
        # + non-swap diff member on TH00023 + deceased flag on TH000106 + Reatlegile Senoko R2 reversal conflict
        m62 = Member.objects.create(
            first_name='Matthews', last_name='Muriel',
            id_number='9300145084', gender='Female',
            date_of_birth=date(2000, 9, 30), phone_number='0820000062',
        )
        p62 = Policy.objects.create(
            member=m62, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH00062', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )

        # 6. TH00023: Non-swap diff (Dineo Richards vs Rene Richards) -> must NOT overwrite
        m23 = Member.objects.create(
            first_name='Richards', last_name='Rene',
            id_number='0710311122083', gender='Female',
            date_of_birth=date(2007, 10, 31), phone_number='0820000023',
        )
        p23 = Policy.objects.create(
            member=m23, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH00023', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )

        # 7. TH000106: Deceased flag in R2 Plan column -> must NOT touch plan
        m106 = Member.objects.create(
            first_name='Kok', last_name='Frans',
            id_number='4511175149089', gender='Male',
            date_of_birth=date(1945, 11, 17), phone_number='0820000106',
        )
        p106 = Policy.objects.create(
            member=m106, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH000106', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )

        # 8. TH000128: Plan change to a plan that does NOT exist on scheme -> flagged PLAN_NOT_FOUND_IN_DB
        m128 = Member.objects.create(
            first_name='Swarts', last_name='Kurt',
            id_number='0206295057080', gender='Male',
            date_of_birth=date(2002, 6, 29), phone_number='0820000128',
        )
        p128 = Policy.objects.create(
            member=m128, scheme=self.scheme, plan=self.plan_old,
            policy_number='TH000128', premium_amount=Decimal('200.00'), cover_amount=Decimal('10000.00'),
        )
        # Blank-ID + equal DOB main-member-as-dependent duplicate -> removed
        dep128_blank_dup = Dependent.objects.create(
            policy=p128, relationship='Extended Family',
            first_name='Kurt', last_name='Swarts',
            id_number='', gender='Male', date_of_birth=date(2002, 6, 29),
        )

        return {
            'm11': m11, 'p11': p11, 'dep11_main_dup': dep11_main_dup, 'dep11_child': dep11_child,
            'm117': m117, 'p117': p117, 'p118': p118, 'dep117_spouse': dep117_spouse, 'dep117_main_dup': dep117_main_dup,
            'm20': m20, 'p20': p20, 'dep20_son': dep20_son,
            'm13': m13, 'p13': p13, 'dep13_blank': dep13_blank, 'dep13_id': dep13_id,
            'm62': m62, 'p62': p62,
            'm23': m23, 'p23': p23,
            'm106': m106, 'p106': p106,
            'm128': m128, 'p128': p128, 'dep128_blank_dup': dep128_blank_dup,
        }

    def _create_fixture_workbooks(self, tmp_dir: Path):
        p_ins = _build_policy_insured_xlsx(tmp_dir / 'ins.xlsx', [
            _ins_row('TH00011', 'Main Member', 'Elroy', 'Fredericks', '8110175108082'),
            _ins_row('TH00011', 'Dependent', 'Christian', 'Young', '1408225373087'),
            _ins_row('TH000117', 'Main Member', 'Jacob', 'Meas', '5205025973082'),
            _ins_row('TH000117', 'Dependent', 'Boitumelo', 'Meas', '620423'),
            _ins_row('TH00020', 'Main Member', 'John', 'Mosito', '7104235355081'),
            _ins_row('TH00020', 'Dependent', 'John', 'Mosito', '0703085102084'),
            _ins_row('TH00013', 'Main Member', 'Lili Sam', 'Bangani', '6607105759084'),
            _ins_row('TH00013', 'Dependent', 'Junior Ernes', 'Bangani', '130302'),
            _ins_row('TH00062', 'Main Member', 'Muriel', 'Matthews', '0009300145084'),
            _ins_row('TH00023', 'Main Member', 'Dineo', 'Richards', '0710311122083'),
            _ins_row('TH000106', 'Main Member', 'Frans', 'Kok', '4511175149089'),
            _ins_row('TH000128', 'Main Member', 'Kurt', 'Swarts', '0206295057080'),
        ])

        r3_rows = [
            {'Policy Number': 'TH00011', 'Relationship Type': 'A Main member', 'Client Name': 'Fredericks', 'Client Surname': 'Elroy', 'ID Number': '8110175108082', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH00011', 'Relationship Type': 'Child', 'Client Name': 'Young', 'Client Surname': 'Christian', 'ID Number': '1408225373087', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH000117', 'Relationship Type': 'A Main member', 'Client Name': 'Meas', 'Client Surname': 'Jacob', 'ID Number': '520502', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH000117', 'Relationship Type': 'Extended Family', 'Client Name': 'Meas', 'Client Surname': 'Boitumelo', 'ID Number': '620423', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH00013', 'Relationship Type': 'A Main member', 'Client Name': 'Bangani', 'Client Surname': 'Lili Sam', 'ID Number': '6607105759084', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH00013', 'Relationship Type': 'Child', 'Client Name': 'Bangani', 'Client Surname': 'Junior Ernes', 'ID Number': '', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH00013', 'Relationship Type': 'Child', 'Client Name': 'Bangani', 'Client Surname': 'Junior Ernes', 'ID Number': '130302', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH000106', 'Relationship Type': 'A Main member', 'Client Name': 'Kok', 'Client Surname': 'Frans', 'ID Number': '4511175149089', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH000128', 'Relationship Type': 'A Main member', 'Client Name': 'Swarts', 'Client Surname': 'Kurt', 'ID Number': '0206295057080', 'Plan': self.plan_old.name},
        ]
        # R2 edits: TH00011 plan -> m+13 18-64 R10000; TH000117 rel -> Spouse & plan -> family - (65 - 74) - R30 000;
        # TH00013 blank-ID Junior Ernes removed; TH000106 marked deceased; TH00020 R2 alters name vs Policy 12; TH000128 non-existent plan
        r3_rows.append({'Policy Number': 'TH00020', 'Relationship Type': 'A Main member', 'Client Name': 'Mosito', 'Client Surname': 'John', 'ID Number': '7104235355081', 'Plan': self.plan_old.name})
        r3_rows.append({'Policy Number': 'TH00020', 'Relationship Type': 'Extended Family', 'Client Name': 'Mosito', 'Client Surname': 'John', 'ID Number': '0703085102084', 'Plan': self.plan_old.name})

        r2_rows = [
            {'Policy Number': 'TH00011', 'Relationship Type': 'A Main member', 'Client Name': 'Elroy', 'Client Surname': 'Fredericks', 'ID Number': '8110175108082', 'Plan': 'm+13 18-64 R10000'},
            {'Policy Number': 'TH00011', 'Relationship Type': 'Child', 'Client Name': 'Christian', 'Client Surname': 'Young', 'ID Number': '1408225373087', 'Plan': 'm+13 18-64 R10000'},
            {'Policy Number': 'TH000117', 'Relationship Type': 'A Main member', 'Client Name': 'Jacob', 'Client Surname': 'Meas', 'ID Number': '520502', 'Plan': 'family - (65 - 74) - R30 000'},
            {'Policy Number': 'TH000117', 'Relationship Type': 'Spouse', 'Client Name': 'Boitumelo', 'Client Surname': 'Meas', 'ID Number': '620423', 'Plan': 'family - (65 - 74) - R30 000'},
            {'Policy Number': 'TH00013', 'Relationship Type': 'A Main member', 'Client Name': 'Lili Sam', 'Client Surname': 'Bangani', 'ID Number': '6607105759084', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH00013', 'Relationship Type': 'Child', 'Client Name': 'Junior Ernes', 'Client Surname': 'Bangani', 'ID Number': '130302', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH000106', 'Relationship Type': 'A Main member', 'Client Name': 'Frans', 'Client Surname': 'Kok', 'ID Number': '4511175149089', 'Plan': 'deceased'},
            {'Policy Number': 'TH000128', 'Relationship Type': 'A Main member', 'Client Name': 'Kurt', 'Client Surname': 'Swarts', 'ID Number': '0206295057080', 'Plan': 'CNT MEMBER + Children - (18 - 64) - R10 000'},
            # Intentional conflict: R2 changed name to Johnny Mosito instead of Policy 12's John Mosito
            {'Policy Number': 'TH00020', 'Relationship Type': 'A Main member', 'Client Name': 'Johnny', 'Client Surname': 'Mosito', 'ID Number': '7104235355081', 'Plan': self.plan_old.name},
            {'Policy Number': 'TH00020', 'Relationship Type': 'Extended Family', 'Client Name': 'Mosito', 'Client Surname': 'John', 'ID Number': '0703085102084', 'Plan': self.plan_old.name},
        ]

        p_r3 = _build_all_members_xlsx(tmp_dir / 'r3.xlsx', r3_rows)
        p_r2 = _build_all_members_xlsx(tmp_dir / 'r2.xlsx', r2_rows)
        return p_ins, p_r2, p_r3

    def test_dry_run_apply_and_idempotency(self):
        objs = self._create_policy_bundle()
        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td)
            p_ins, p_r2, p_r3 = self._create_fixture_workbooks(tmp_dir)
            out_dry = tmp_dir / 'dry.xlsx'
            out_apply = tmp_dir / 'apply.xlsx'
            out_idem = tmp_dir / 'idem.xlsx'
            out_offline = tmp_dir / 'offline.xlsx'

            # 1. Offline report-only produces valid 5-tab workbook
            call_command(
                'reconcile_scheme_members',
                policy_insured=str(p_ins),
                report2=str(p_r2),
                report3=str(p_r3),
                output_report=str(out_offline),
                offline_report_only=True,
            )
            wb_off = openpyxl.load_workbook(out_offline)
            self.assertEqual(
                wb_off.sheetnames,
                ['Summary', 'Auto_Fixes', 'Manual_Review_Exceptions', 'Main_As_Dependent_Audit', 'Cleaned_All_Members_Report'],
            )

            # 2. Dry-run makes zero DB writes
            call_command(
                'reconcile_scheme_members',
                policy_insured=str(p_ins),
                report2=str(p_r2),
                report3=str(p_r3),
                scheme="Thusho's Undertakers CC",
                output_report=str(out_dry),
            )
            objs['m11'].refresh_from_db()
            self.assertEqual((objs['m11'].first_name, objs['m11'].last_name), ('Fredericks', 'Elroy'))
            self.assertTrue(Dependent.objects.filter(pk=objs['dep11_main_dup'].pk).exists())
            self.assertTrue(Dependent.objects.filter(pk=objs['dep13_blank'].pk).exists())

            # 3. Apply persists safe swaps, deletions, relationships, plan updates & notes
            call_command(
                'reconcile_scheme_members',
                policy_insured=str(p_ins),
                report2=str(p_r2),
                report3=str(p_r3),
                scheme="Thusho's Undertakers CC",
                output_report=str(out_apply),
                apply=True,
            )

            # Swaps fixed
            objs['m11'].refresh_from_db()
            self.assertEqual((objs['m11'].first_name, objs['m11'].last_name), ('Elroy', 'Fredericks'))
            objs['dep11_child'].refresh_from_db()
            self.assertEqual((objs['dep11_child'].first_name, objs['dep11_child'].last_name), ('Christian', 'Young'))

            # Shared member across TH000117 & TH000118 swapped ONCE (Jacob Meas, not Meas Jacob)
            objs['m117'].refresh_from_db()
            self.assertEqual((objs['m117'].first_name, objs['m117'].last_name), ('Jacob', 'Meas'))

            # Leading-zero ID match fixed TH00062
            objs['m62'].refresh_from_db()
            self.assertEqual((objs['m62'].first_name, objs['m62'].last_name), ('Muriel', 'Matthews'))

            # Main-member-as-dependent removed (exact ID, 6-digit prefix, and blank-ID+DOB)
            self.assertFalse(Dependent.objects.filter(pk=objs['dep11_main_dup'].pk).exists())
            self.assertFalse(Dependent.objects.filter(pk=objs['dep117_main_dup'].pk).exists())
            self.assertFalse(Dependent.objects.filter(pk=objs['dep128_blank_dup'].pk).exists())

            # Father/son distinct IDs preserved & both swapped to John Mosito
            self.assertTrue(Dependent.objects.filter(pk=objs['dep20_son'].pk).exists())
            objs['m20'].refresh_from_db()
            objs['dep20_son'].refresh_from_db()
            self.assertEqual((objs['m20'].first_name, objs['m20'].last_name), ('John', 'Mosito'))
            self.assertEqual((objs['dep20_son'].first_name, objs['dep20_son'].last_name), ('John', 'Mosito'))

            # Report 2 blank-ID duplicate child removed, ID-bearing child kept & swapped
            self.assertFalse(Dependent.objects.filter(pk=objs['dep13_blank'].pk).exists())
            objs['dep13_id'].refresh_from_db()
            self.assertEqual((objs['dep13_id'].first_name, objs['dep13_id'].last_name), ('Junior Ernes', 'Bangani'))

            # Report 2 relationship change & plan changes applied + pricing recalculated
            objs['dep117_spouse'].refresh_from_db()
            self.assertEqual(objs['dep117_spouse'].relationship, 'Spouse')
            objs['p11'].refresh_from_db()
            self.assertEqual(objs['p11'].plan_id, self.plan_new.pk)
            self.assertEqual(objs['p11'].premium_amount, Decimal('320.00'))
            objs['dep11_child'].refresh_from_db()
            self.assertEqual(objs['dep11_child'].cover_amount, Decimal('5000.00'))
            objs['p117'].refresh_from_db()
            self.assertEqual(objs['p117'].plan_id, self.plan_family_65.pk)
            self.assertEqual(objs['p117'].premium_amount, Decimal('450.00'))

            # Non-swap diff untouched, deceased policy plan untouched, missing plan untouched
            objs['m23'].refresh_from_db()
            self.assertEqual((objs['m23'].first_name, objs['m23'].last_name), ('Richards', 'Rene'))
            objs['p106'].refresh_from_db()
            self.assertEqual(objs['p106'].plan_id, self.plan_old.pk)
            objs['p128'].refresh_from_db()
            self.assertEqual(objs['p128'].plan_id, self.plan_old.pk)

            # Exceptions workbook contains non-swap diff, deceased flag, R2 name conflict & missing plan
            wb_app = openpyxl.load_workbook(out_apply)
            rev_categories = [r[0] for r in wb_app['Manual_Review_Exceptions'].iter_rows(min_row=2, values_only=True)]
            self.assertIn('REVIEW_ID_MATCH_NAME_DIFF', rev_categories)
            self.assertIn('DECEASED_FLAG', rev_categories)
            self.assertIn('R2_NAME_CONFLICT', rev_categories)
            self.assertIn('PLAN_NOT_FOUND_IN_DB', rev_categories)

            # PolicyNotes written
            self.assertTrue(PolicyNote.objects.filter(policy=objs['p11'], tags='reconciliation').exists())

            # 4. Second --apply run is idempotent (0 auto fixes)
            call_command(
                'reconcile_scheme_members',
                policy_insured=str(p_ins),
                report2=str(p_r2),
                report3=str(p_r3),
                scheme="Thusho's Undertakers CC",
                output_report=str(out_idem),
                apply=True,
            )
            wb_idem = openpyxl.load_workbook(out_idem)
            self.assertEqual(wb_idem['Auto_Fixes'].max_row, 1)
