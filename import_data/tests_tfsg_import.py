import os
import tempfile
from decimal import Decimal

import openpyxl
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from branches.models import Bank, Branch
from import_data.services_tfsg_import import (
    execute_tfsg_import,
    parse_tfsg_workbook,
    write_tfsg_audit_workbook,
)
from members.models import Dependent, Member, Policy
from schemes.models import Plan, PlanTier, Scheme


HEADERS = [
    'Scheme Name', 'Member Branch', 'Policy Number', 'Inception Date', 'Start Date',
    'Cover Date', 'Relationship Type', 'Surname', 'Full Names', 'Date Of Birth',
    'ID Number', 'Passport', 'Age', 'Gender', 'Address 1', 'Address 2',
    'Address 3', 'Address 4', 'Area Code', 'Policy Status', 'Cellphone',
    'Plan Name', 'Underwriter Cover', 'Underwriter Premium', 'Notes',
]


def _make_test_workbook(path: str) -> None:
    wb = openpyxl.Workbook()
    ws0 = wb.active
    ws0.title = 'Clientele rates Wholesale'
    ws0.append([' ', 'Policy Type Name', 'Policy Type Code', 'Underwriter Premium', 'Monthly Premium'])
    ws0.append(['', 'CNT SINGLE MEMBER - (18 - 64) - R30 000', 'CNTSM1864R30K', 55, 99])
    ws0.append(['', 'CNT MEMBER + 6 PLAN - (18 - 64) - R10 000', 'CNTM61864R10K', 98, 143])

    # 1. BMN_TFSG + Lerato_TFSG sharing LFS0025 (cross-scheme collision)
    ws_bmn = wb.create_sheet('BMN_TFSG')
    ws_bmn.append(HEADERS)
    ws_bmn.append([
        'BMN', 'Head Office', 'LFS0025', '2027-01-01', '2027-01-01', '2027-01-01',
        'Main Member', 'Lushozi', 'Thulani', '1964-09-15', '6409155477083', '', 62, 'Male',
        '1 Main St', '', '', '', '', 'Active', '0821112222',
        'CNT SINGLE MEMBER - (18 - 64) - R30 000', 30000, 99, '',
    ])

    ws_ler = wb.create_sheet('Lerato_TFSG')
    ws_ler.append(HEADERS)
    ws_ler.append([
        'Lerato Funeral Services', 'Head Office', 'LFS0025', '2027-01-01', '2027-01-01', '2027-01-01',
        'A Main member', 'Roman', 'Lena', '1957-11-14', '5711140131084', '', 69, 'Female',
        '', '', '', '', '', 'Deceased', '0822223333',
        'CNT SINGLE MEMBER - (18 - 64) - R30 000', 30000, 99, '',
    ])

    # 2. Songiwe_TFSG: within-scheme collision SG0000152 + spouse + float ID + stripped zero ID
    ws_sng = wb.create_sheet('Songiwe_TFSG')
    ws_sng.append(HEADERS)
    ws_sng.append([
        'Songiwe', 'GP Office', 'SG0000152', '2027-01-01', '2027-01-01', '2027-01-01',
        'Main Member', 'Sitetyana', 'Nonceba Mercy', '1942-07-08', '4207080463083.0', '', 84, 'Female',
        '', '', '', '', '', 'draft', '',
        'CNT MEMBER + 6 PLAN - (18 - 64) - R10 000', 10000, 143, '',
    ])
    ws_sng.append([
        'Songiwe', 'GP Office', 'SG0000152', '2027-01-01', '2027-01-01', '2027-01-01',
        'Spouse', 'Sitetyana', 'John', '1945-01-02', '4501025000083', '', 81, 'Male',
        '', '', '', '', '', 'draft', '', '', None, None, '',
    ])
    ws_sng.append([
        'Songiwe', 'GP Office', 'SG0000152', '2027-01-01', '2027-01-01', '2027-01-01',
        'Child', 'Sitetyana', 'Lethabo', '2012-01-01', '1201015000087', '', 14, 'Male',
        '', '', '', '', '', 'draft', '', '', None, None, '',
    ])
    # Second family reusing SG0000152
    ws_sng.append([
        'Songiwe', 'GP Office', 'SG0000152', '2027-01-01', '2027-01-01', '2027-01-01',
        'Main Member', 'Zongwana', 'Templeton', '1943-06-06', '4306065527084', '', 83, 'Male',
        '', '', '', '', '', 'Active', '',
        'CNT SINGLE MEMBER - (18 - 64) - R30 000', 30000, 99, '',
    ])

    # 3. Raise_TFSG: self-duplicate main/dependent + OM Single Member fallback plan
    ws_rai = wb.create_sheet('Raise_TFSG')
    ws_rai.append(HEADERS)
    ws_rai.append([
        'Raise', 'Koster', 'RUC000032', '2027-01-01', '2027-01-01', '2027-01-01',
        'Main Member', 'Madikologa', 'Sarah', '1979-11-05', '7911051100080', '', 47, 'Female',
        '', '', '', '', '', 'Active', '',
        'OM SINGLE MEMBER - (18 - 64) - R60 000', 60000, 120, '',
    ])
    ws_rai.append([
        'Raise', 'Koster', 'RUC000032', '2027-01-01', '2027-01-01', '2027-01-01',
        'Dependent', 'Madikologa', 'Sarah', '1979-11-05', '7911051100080', '', 47, 'Female',
        '', '', '', '', '', 'Active', '', '', None, None, '',
    ])

    # 4. Maake_TFSG: blank plan name + different-person shared ID dep + passport + 6-digit DOB
    ws_maa = wb.create_sheet('Maake_TFSG')
    ws_maa.append(HEADERS)
    ws_maa.append([
        'Maake', 'Head office', 'MSFC-2025-115', '2027-01-01', '2027-01-01', '2027-01-01',
        'Main Member', 'Motaka', 'Hasani David', '1975-02-15', '7502155657081', '', 51, 'Male',
        '', '', '', '', '', 'Active', '',
        '', None, None, '',
    ])
    ws_maa.append([
        'Maake', 'Head office', 'MSFC-2025-115', '2027-01-01', '2027-01-01', '2027-01-01',
        'Extended', 'Vezi', 'Rukie Elsie', '1943-11-25', '4311255281088', '', 83, 'Female',
        '', '', '', '', '', 'Active', '', '', None, None, '',
    ])
    ws_maa.append([
        'Maake', 'Head office', 'MSFC-2025-115', '2027-01-01', '2027-01-01', '2027-01-01',
        'Extended', 'Vezi', 'Enoch Michael', '1943-11-25', '4311255281088', '', 83, 'Male',
        '', '', '', '', '', 'Active', '', '', None, None, '',
    ])

    # 5. Maxxi_TFSG: shifted cellphone in Policy Status + 6-digit ID
    ws_max = wb.create_sheet('Maxxi_TFSG')
    ws_max.append(HEADERS)
    ws_max.append([
        'Maxxi', 'MAXXI FUNERALS', 'MX001', '2027-01-01', '2027-01-01', '2027-01-01',
        'Main Member', 'Ndlovu', 'Sipho', '', '880624', '', 38, 'Male',
        '', '', '', '', '', '0825015401', '',
        'CNT SINGLE MEMBER - (18 - 64) - R30 000', 30000, 99, '',
    ])

    # 6. Dandelion + TFI Brokers + empty skipped tab
    ws_dan = wb.create_sheet('Dandelion_TFGS')
    ws_dan.append(HEADERS)
    ws_dan.append([
        'Dandelion', 'Head Office', 'DAN001', '2027-01-01', '2027-01-01', '2027-01-01',
        'Main Member', 'Moyo', 'Grace', '1980-01-01', '8001015000080', '', 46, 'Female',
        '', '', '', '', '', 'Active', '', 'CNT SINGLE MEMBER - (18 - 64) - R30 000', 30000, 99, '',
    ])

    ws_tfi = wb.create_sheet('TFIBrokers_TFSG')
    ws_tfi.append(HEADERS)
    ws_tfi.append([
        'TFBrokers', 'TFI Brokers Head Office', 'TFI001', '2027-01-01', '2027-01-01', '2027-01-01',
        'Main Member', 'Dlamini', 'Bongani', '1982-02-02', '8202025000082', '', 44, 'Male',
        '', '', '', '', '', 'Active', '', 'CNT SINGLE MEMBER - (18 - 64) - R30 000', 30000, 99, '',
    ])

    ws_skip = wb.create_sheet('TFI Umbrella_TFSG')
    ws_skip.append(HEADERS)

    wb.save(path)


class TFSGImportTests(TestCase):
    def setUp(self):
        self.bank = Bank.objects.create(name='FNB', branch_code='250655')
        self.branch = Branch.objects.create(name='TFSG', code='TFSG', bank=self.bank)
        self.master_scheme = Scheme.objects.create(
            branch=self.branch,
            name='TFSG — Master Templates',
            prefix='TFSGM',
            registration_no='PENDING',
            fsp_number='PENDING',
            email='master@tfsg.local',
            phone='0000000000',
            debit_order_no='PENDING',
            account_no='PENDING',
        )
        self.master_sm = Plan.objects.create(
            scheme=self.master_scheme,
            name='CNT SINGLE MEMBER - (18 - 64) - R30 000',
            template_code='CNTSM1864R30K',
            is_master_template=True,
            catalog_scope='branch',
            master_branch=self.branch,
            underwriter='CLIENTELE',
            main_cover=Decimal('30000.00'),
            main_uw_cover=Decimal('30000.00'),
            premium=Decimal('99.00'),
            main_premium=Decimal('99.00'),
            main_uw_premium=Decimal('55.00'),
            wholesale_rate=Decimal('65.00'),
            binder_rate=Decimal('55.00'),
            is_active=True,
        )
        self.master_m6 = Plan.objects.create(
            scheme=self.master_scheme,
            name='CNT MEMBER + 6 PLAN - (18 - 64) - R10 000',
            template_code='CNTM61864R10K',
            is_master_template=True,
            catalog_scope='branch',
            master_branch=self.branch,
            underwriter='CLIENTELE',
            extended_allowed=5,
            children_allowed=6,
            spouses_allowed=1,
            max_members=7,
            main_cover=Decimal('10000.00'),
            main_uw_cover=Decimal('10000.00'),
            premium=Decimal('143.00'),
            main_premium=Decimal('143.00'),
            main_uw_premium=Decimal('98.00'),
            wholesale_rate=Decimal('110.00'),
            binder_rate=Decimal('98.00'),
            is_active=True,
        )
        PlanTier.objects.create(
            plan=self.master_m6,
            user_type='Child',
            age_from=0,
            age_to=21,
            cover_amount=Decimal('5000.00'),
            premium_amount=Decimal('0.00'),
        )

        self.schemes = {}
        for sname in (
            'BMN Funerals',
            'Lerato Funeral Services',
            'Songiwe Group',
            'Raise Up Cover',
            'Maake',
            'Maxxi Funerals',
            'Dandelion',
            'TFI Brokers',
        ):
            self.schemes[sname] = Scheme.objects.create(
                branch=self.branch,
                name=sname,
                prefix=sname[:4].upper(),
                registration_no='PENDING',
                fsp_number='PENDING',
                email=f'{sname[:3].lower()}@tfsg.local',
                phone='0000000000',
                debit_order_no='PENDING',
                account_no='PENDING',
            )

        self.tmpdir = tempfile.TemporaryDirectory()
        self.xlsx_path = os.path.join(self.tmpdir.name, 'tfsg_test.xlsx')
        self.audit_path = os.path.join(self.tmpdir.name, 'tfsg_audit.xlsx')
        _make_test_workbook(self.xlsx_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_parse_cleaning_and_collisions(self):
        parsed = parse_tfsg_workbook(self.xlsx_path)
        self.assertEqual(len(parsed.skipped_tabs), 1)
        self.assertEqual(parsed.skipped_tabs[0]['sheet_name'], 'TFI Umbrella_TFSG')

        bmn_pols = [b.policy_number for b in parsed.policies_by_scheme['BMN Funerals']]
        ler_pols = [b.policy_number for b in parsed.policies_by_scheme['Lerato Funeral Services']]
        self.assertEqual(bmn_pols, ['BMN-LFS0025'])
        self.assertEqual(ler_pols, ['LFS0025'])

        sng_blks = parsed.policies_by_scheme['Songiwe Group']
        self.assertEqual([b.policy_number for b in sng_blks], ['SG0000152', 'SG0000152-2'])
        self.assertEqual(sng_blks[0].main_member.id_number, '4207080463083')
        self.assertEqual(sng_blks[0].status, 'waiting')

        rai_blks = parsed.policies_by_scheme['Raise Up Cover']
        self.assertEqual(len(rai_blks[0].dependents), 0)  # self-duplicate dropped

        maa_blks = parsed.policies_by_scheme['Maake']
        self.assertEqual(len(maa_blks[0].dependents), 2)
        self.assertEqual(maa_blks[0].dependents[0].id_number, '4311255281088')
        self.assertEqual(maa_blks[0].dependents[1].id_number, '')  # blanked for safety

        max_blks = parsed.policies_by_scheme['Maxxi Funerals']
        self.assertEqual(max_blks[0].status, 'active')
        self.assertEqual(max_blks[0].main_member.phone_number, '0825015401')
        self.assertEqual(max_blks[0].main_member.id_number, '')
        self.assertEqual(max_blks[0].main_member.date_of_birth.isoformat(), '1988-06-24')

    def test_dry_run_and_idempotent_apply(self):
        parsed = parse_tfsg_workbook(self.xlsx_path)
        dry_summary = execute_tfsg_import(parsed, branch_name='TFSG', apply=False)
        self.assertEqual(dry_summary['mode'], 'DRY_RUN')
        self.assertEqual(Policy.objects.count(), 0)
        self.assertEqual(dry_summary['totals']['policies_created'], 9)

        # Write audit report smoke check
        out = write_tfsg_audit_workbook(parsed, dry_summary, self.audit_path)
        self.assertTrue(os.path.exists(out))

        # Apply
        apply_summary = execute_tfsg_import(parsed, branch_name='TFSG', apply=True)
        self.assertEqual(apply_summary['mode'], 'APPLIED')
        self.assertEqual(apply_summary['totals']['policies_created'], 9)
        self.assertEqual(Policy.objects.count(), 9)
        self.assertEqual(Dependent.objects.count(), 3)  # Lethabo Sitetyana + 2 Vezi on Maake
        self.assertEqual(
            Policy.objects.get(membership_number='SG0000152').member.spouse_first_name,
            'John',
        )
        self.assertEqual(Policy.objects.get(membership_number='LFS0025').status, 'claimed')
        self.assertIsNone(Policy.objects.get(membership_number='MSFC-2025-115').plan)
        self.assertIsNotNone(Policy.objects.get(membership_number='RUC000032').plan)

        # Re-run apply to verify 100% idempotency
        reapply = execute_tfsg_import(parsed, branch_name='TFSG', apply=True)
        self.assertEqual(reapply['totals']['policies_created'], 0)
        self.assertEqual(reapply['totals']['policies_updated'], 9)
        self.assertEqual(reapply['totals']['dependents_created'], 0)
        self.assertEqual(Policy.objects.count(), 9)
        self.assertEqual(Dependent.objects.count(), 3)

    def test_filter_dandelion_and_tfibrokers_only(self):
        parsed = parse_tfsg_workbook(self.xlsx_path, allowed_schemes={'Dandelion', 'TFI Brokers'})
        self.assertEqual(parsed.schemes, ['Dandelion', 'TFI Brokers'])
        summary = execute_tfsg_import(parsed, branch_name='TFSG', apply=True)
        self.assertEqual(summary['totals']['policies_created'], 2)
        self.assertEqual(Policy.objects.count(), 2)

    def test_missing_scheme_fails_fast(self):
        self.schemes['Maxxi Funerals'].delete()
        parsed = parse_tfsg_workbook(self.xlsx_path)
        with self.assertRaises(ValueError) as ctx:
            execute_tfsg_import(parsed, branch_name='TFSG', apply=False)
        self.assertIn('Maxxi Funerals', str(ctx.exception))
        self.assertEqual(Policy.objects.count(), 0)

    def test_management_command_dry_run(self):
        call_command(
            'import_tfsg_master',
            file=self.xlsx_path,
            output_report=self.audit_path,
        )
        self.assertEqual(Policy.objects.count(), 0)
        self.assertTrue(os.path.exists(self.audit_path))

        # Missing file raises CommandError
        with self.assertRaises(CommandError):
            call_command('import_tfsg_master', file=self.xlsx_path + '.missing')

    def test_same_policy_duplicate_blank_id_dependent_does_not_fail_bulk_create(self):
        dup_path = os.path.join(self.tmpdir.name, 'tfsg_blank_id_dup.xlsx')
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Maake_TFSG'
        ws.append(HEADERS)
        ws.append([
            'Maake', 'Head office', 'MSFC-DUP-1', '2027-01-01', '2027-01-01', '2027-01-01',
            'Main Member', 'Mokoena', 'Thabo', '1980-01-01', '8001015000080', '', 46, 'Male',
            '', '', '', '', '', 'Active', '', 'CNT SINGLE MEMBER - (18 - 64) - R30 000', 30000, 99, '',
        ])
        for _ in range(2):
            ws.append([
                'Maake', 'Head office', 'MSFC-DUP-1', '2027-01-01', '2027-01-01', '2027-01-01',
                'Child', 'Mokoena', 'Junior', '2015-05-05', '', '', 11, 'Male',
                '', '', '', '', '', 'Active', '', '', None, None, '',
            ])
        wb.save(dup_path)

        parsed = parse_tfsg_workbook(dup_path)
        summary = execute_tfsg_import(parsed, branch_name='TFSG', apply=True)
        self.assertEqual(summary['totals']['policies_created'], 1)
        self.assertEqual(summary['totals']['dependents_created'], 1)
        self.assertEqual(summary['totals']['dependents_updated'], 0)
        self.assertEqual(Dependent.objects.filter(policy__membership_number='MSFC-DUP-1').count(), 1)

    def test_fix_tfsg_maake_and_raise_command(self):
        from datetime import date

        # Seed Master Templates needed by Maake R15 000 plans
        for name, code, prem in (
            ('CNT SINGLE MEMBER - (18 - 64) - R15 000', 'CNTSM1864R15K', Decimal('49.00')),
            ('CNT MEMBER + 6 PLAN - (18 - 64) - R15 000', 'CNTM61864R15K', Decimal('209.00')),
            ('CNT MEMBER + 9 PLAN - (18 - 64) - R15 000', 'CNTM91864R15K', Decimal('260.00')),
            ('CNT MEMBER + 13 PLAN - (18 - 64) - R15 000', 'CNTM131864R15K', Decimal('300.00')),
        ):
            Plan.objects.create(
                scheme=self.master_scheme,
                name=name,
                template_code=code,
                is_master_template=True,
                catalog_scope='branch',
                master_branch=self.branch,
                underwriter='CLIENTELE',
                extended_allowed=12 if '13' in code else (8 if '9' in code else (5 if '6' in code else 0)),
                children_allowed=6 if 'SM' not in code else 0,
                main_cover=Decimal('15000.00'),
                main_uw_cover=Decimal('15000.00'),
                premium=prem,
                main_premium=prem,
                main_uw_premium=prem,
                wholesale_rate=prem,
                binder_rate=prem,
                is_active=True,
            )

        maake_scheme = self.schemes['Maake']
        raise_scheme = self.schemes['Raise Up Cover']
        om_plan = Plan.objects.create(
            scheme=raise_scheme,
            name='OM SINGLE MEMBER - (18 - 64) - R60 000',
            main_cover=Decimal('60000.00'),
            premium=Decimal('224.00'),
            main_premium=Decimal('224.00'),
            is_active=True,
        )

        # Create the 8 blank-plan Maake policies
        for idx, pol_no in enumerate((
            'MSFC-2025-115', 'MSFC-2025-121', 'MSFC-2025-126', 'MSFC-2025-127',
            'MSFC-2025-128', 'MSFC-2025-129', 'MSFC-2025-130', 'MSFC-2025-131',
        )):
            m = Member.objects.create(
                first_name=f'Test{idx}',
                last_name='Maake',
                id_number=f'800101500008{idx % 10}',
                gender='Male',
                date_of_birth=date(1980, 1, 1),
                phone_number='0820000000',
            )
            p = Policy.objects.create(
                member=m,
                scheme=maake_scheme,
                plan=None,
                policy_number=pol_no,
                membership_number=pol_no,
                unique_policy_number=pol_no,
                status='active',
            )
            if pol_no == 'MSFC-2025-115':
                Dependent.objects.create(
                    policy=p,
                    relationship='Child',
                    first_name='Kid',
                    last_name='Maake',
                    gender='Male',
                    date_of_birth=date(2015, 1, 1),
                )

        # Create the 2 Raise OM R60 000 policies
        for idx, (pol_no, fn) in enumerate((('2.PH00165', 'Hloniphile'), ('3.PH00108', 'Jeanett'))):
            m = Member.objects.create(
                first_name=fn,
                last_name='Raise',
                id_number=f'810101500008{idx}',
                gender='Female',
                date_of_birth=date(1981, 1, 1),
                phone_number='0821111111',
            )
            Policy.objects.create(
                member=m,
                scheme=raise_scheme,
                plan=om_plan,
                policy_number=pol_no,
                membership_number=pol_no,
                unique_policy_number=pol_no,
                cover_amount=Decimal('60000.00'),
                premium_amount=Decimal('224.00'),
                status='active',
            )

        # 1. Dry run leaves DB untouched
        call_command('fix_tfsg_maake_and_raise')
        self.assertEqual(Policy.objects.filter(scheme=maake_scheme, plan__isnull=True).count(), 8)
        self.assertEqual(Policy.objects.filter(scheme=raise_scheme).count(), 2)
        self.assertTrue(Plan.objects.filter(pk=om_plan.pk).exists())

        # 2. Apply resolves all 8 Maake + splits 2 Raise -> 4 policies & cleans OM plan
        call_command('fix_tfsg_maake_and_raise', apply=True)
        self.assertEqual(Policy.objects.filter(scheme=maake_scheme, plan__isnull=True).count(), 0)
        self.assertEqual(
            Policy.objects.get(membership_number='MSFC-2025-115').plan.template_code,
            'CNTM91864R15K',
        )
        self.assertEqual(
            Policy.objects.get(membership_number='MSFC-2025-128').plan.template_code,
            'CNTSM1864R15K',
        )
        self.assertEqual(
            Policy.objects.get(membership_number='MSFC-2025-131').plan.template_code,
            'CNTM131864R15K',
        )

        self.assertEqual(Policy.objects.filter(scheme=raise_scheme).count(), 4)
        self.assertFalse(Plan.objects.filter(pk=om_plan.pk).exists())
        for base_no in ('2.PH00165', '3.PH00108'):
            base_p = Policy.objects.get(membership_number=base_no)
            sub_p = Policy.objects.get(membership_number=f'{base_no}-1')
            self.assertEqual(base_p.plan.template_code, 'CNTSM1864R30K')
            self.assertEqual(sub_p.plan.template_code, 'CNTSM1864R30K')
            self.assertEqual(sub_p.parent_policy_id, base_p.pk)
            self.assertEqual(base_p.cover_amount, Decimal('30000.00'))
            self.assertEqual(sub_p.cover_amount, Decimal('30000.00'))
            self.assertNotEqual(base_p.member_id, sub_p.member_id)

        # 3. Re-running --apply is idempotent
        call_command('fix_tfsg_maake_and_raise', apply=True)
        self.assertEqual(Policy.objects.filter(scheme=raise_scheme).count(), 4)
