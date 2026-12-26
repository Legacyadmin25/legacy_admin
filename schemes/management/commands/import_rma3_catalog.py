"""
Django management command to import the canonical 72-plan + 25-extended-tier
RMA3 (Rand Mutual Assurance) workbook into the Central Plan Catalog for the
target branches (default: LGGS and TFSG) and allocate those master plans to
all existing sellable schemes in each branch.

Usage (dry-run by default):
  python manage.py import_rma3_catalog
  python manage.py import_rma3_catalog --apply
  python manage.py import_rma3_catalog --branches "LGGS,TFSG" --apply
  python manage.py import_rma3_catalog --workbook /path/to/rma3.xlsx --apply
"""

from __future__ import annotations

import io
from decimal import Decimal

import openpyxl
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from branches.models import Branch
from schemes.models import Plan
from schemes.services_plan_excel import import_executive_master_workbook
from settings_app.models import PlanMemberTier


RMA3_UNDERWRITER = 'RAND MUTUAL ASSURANCE'

RMA3_COVERS = [
    (10000, 'R10 000', 'R10K'),
    (15000, 'R15 000', 'R15K'),
    (20000, 'R20 000', 'R20K'),
    (25000, 'R25 000', 'R25K'),
    (30000, 'R30 000', 'R30K'),
    (35000, 'R35 000', 'R35K'),
    (40000, 'R40 000', 'R40K'),
    (45000, 'R45 000', 'R45K'),
    (50000, 'R50 000', 'R50K'),
]

# 25 Extended Member Add-on rows: (age_from, age_to, code_age, cover_rows[(cover, label, code_suffix, uw, branch)])
RMA3_EXTENDED_ADDONS = [
    (0, 17, '017', [
        (10000, 'R10 000', 'R10k', Decimal('5.88'), Decimal('8')),
        (15000, 'R15 000', 'R15k', Decimal('8.82'), Decimal('11')),
        (20000, 'R20 000', 'R20k', Decimal('11.76'), Decimal('15')),
        (25000, 'R25 000', 'R25K', Decimal('14.70'), Decimal('19')),
        (30000, 'R30 000', 'R30k', Decimal('17.64'), Decimal('23')),
    ]),
    (18, 64, '1864', [
        (10000, 'R10 000', 'R10k', Decimal('32.06'), Decimal('42')),
        (15000, 'R15 000', 'R15k', Decimal('48.09'), Decimal('63')),
        (20000, 'R20 000', 'R20k', Decimal('64.12'), Decimal('83')),
        (25000, 'R25 000', 'R25K', Decimal('80.15'), Decimal('104')),
        (30000, 'R30 000', 'R30k', Decimal('96.18'), Decimal('125')),
    ]),
    (65, 74, '6574', [
        (10000, 'R10 000', 'R10k', Decimal('87.43'), Decimal('114')),
        (15000, 'R15 000', 'R15k', Decimal('131.15'), Decimal('170')),
        (20000, 'R20 000', 'R20k', Decimal('174.87'), Decimal('227')),
        (25000, 'R25 000', 'R25k', Decimal('218.58'), Decimal('284')),
        (30000, 'R30 000', 'R30k', Decimal('262.30'), Decimal('341')),
    ]),
    (75, 80, '7580', [
        (10000, 'R10 000', 'R10k', Decimal('199.39'), Decimal('259')),
        (15000, 'R15 000', 'R15k', Decimal('299.09'), Decimal('389')),
        (20000, 'R20 000', 'R20k', Decimal('398.79'), Decimal('518')),
        (25000, 'R25 000', 'R25k', Decimal('498.49'), Decimal('648')),
        (30000, 'R30 000', 'R30k', Decimal('598.18'), Decimal('778')),
    ]),
    (81, 85, '8185', [
        (10000, 'R10 000', 'R10k', Decimal('313.96'), Decimal('408')),
        (15000, 'R15 000', 'R15k', Decimal('470.94'), Decimal('612')),
        (20000, 'R20 000', 'R20k', Decimal('627.92'), Decimal('816')),
        (25000, 'R25 000', 'R25k', Decimal('784.90'), Decimal('1020')),
        (30000, 'R30 000', 'R30k', Decimal('941.88'), Decimal('1224')),
    ]),
]

# 4 Plan Groups x 2 Age Bands (18-64, 65-74) x 9 Covers (R10k..R50k) = 72 Base Plans
RMA3_BASE_GROUPS = [
    {
        'plan_type': 'RMA3 SINGLE MEMBERS',
        'name_prefix': 'RMA3 SINGLE MEMBER',
        'code_prefix': 'RMA3SM',
        'max_members': 1,
        'dep_min_age': 0,
        'dep_max_age': 0,
        'allow_spouse': False,
        'allow_children': False,
        'allow_extended': True,
        'spouse_included': 'n/a',
        'children_included': 'n/a',
        'extended_included': 'no',
        'spouses_allowed': 0,
        'children_allowed': 0,
        'extended_allowed': 20,
        'rates': {
            '1864': [
                ('26.50', '34'), ('39.75', '52'), ('52.99', '69'),
                ('66.24', '86'), ('79.49', '103'), ('92.74', '121'),
                ('105.99', '138'), ('119.24', '155'), ('132.49', '172'),
            ],
            '6574': [
                ('72.71', '95'), ('109.06', '142'), ('145.42', '189'),
                ('181.77', '236'), ('218.13', '284'), ('254.48', '331'),
                ('290.84', '378'), ('327.19', '425'), ('363.55', '473'),
            ],
        },
    },
    {
        'plan_type': 'RMA3 SINGLE PARENT',
        'name_prefix': 'RMA3 SINGLE PARENT PLAN',
        'code_prefix': 'RMA3SP',
        'max_members': 7,
        'dep_min_age': 0,
        'dep_max_age': 21,
        'allow_spouse': False,
        'allow_children': True,
        'allow_extended': True,
        'spouse_included': 'n/a',
        'children_included': 'yes',
        'extended_included': 'no',
        'spouses_allowed': 0,
        'children_allowed': 6,
        'extended_allowed': 20,
        'rates': {
            '1864': [
                ('39.75', '52'), ('59.62', '78'), ('79.49', '103'),
                ('99.36', '129'), ('119.24', '155'), ('139.11', '181'),
                ('158.98', '207'), ('178.86', '233'), ('198.73', '258'),
            ],
            '6574': [
                ('109.06', '142'), ('163.60', '213'), ('218.13', '284'),
                ('272.66', '354'), ('327.19', '425'), ('381.72', '496'),
                ('436.25', '567'), ('490.79', '638'), ('545.32', '709'),
            ],
        },
    },
    {
        'plan_type': 'RMA3 MEMBER & SPOUSE',
        'name_prefix': 'RMA3 MEMBER & SPOUSE PLAN',
        'code_prefix': 'RMA3MS',
        'max_members': 2,
        'dep_min_age': 18,
        'dep_max_age': 84,
        'allow_spouse': True,
        'allow_children': False,
        'allow_extended': True,
        'spouse_included': 'yes',
        'children_included': 'n/a',
        'extended_included': 'no',
        'spouses_allowed': 1,
        'children_allowed': 0,
        'extended_allowed': 20,
        'rates': {
            '1864': [
                ('42.40', '55'), ('63.59', '83'), ('84.79', '110'),
                ('105.99', '138'), ('127.19', '165'), ('148.38', '193'),
                ('169.58', '220'), ('190.78', '248'), ('211.98', '276'),
            ],
            '6574': [
                ('116.33', '151'), ('174.50', '227'), ('232.67', '302'),
                ('290.84', '378'), ('349.00', '454'), ('407.17', '529'),
                ('465.34', '605'), ('523.51', '681'), ('581.67', '756'),
            ],
        },
    },
    {
        'plan_type': 'RMA3 FAMILY',
        'name_prefix': 'RMA3 FAMILY PLAN',
        'code_prefix': 'RMA3FAM',
        'max_members': 8,
        'dep_min_age': 0,
        'dep_max_age': 84,
        'allow_spouse': True,
        'allow_children': True,
        'allow_extended': True,
        'spouse_included': 'yes',
        'children_included': 'yes',
        'extended_included': 'no',
        'spouses_allowed': 1,
        'children_allowed': 6,
        'extended_allowed': 20,
        'rates': {
            '1864': [
                ('63.59', '83'), ('95.39', '124'), ('127.19', '165'),
                ('158.98', '207'), ('190.78', '248'), ('222.58', '289'),
                ('254.37', '331'), ('286.17', '372'), ('317.97', '413'),
            ],
            '6574': [
                ('174.50', '227'), ('261.75', '340'), ('349.00', '454'),
                ('436.25', '567'), ('523.51', '681'), ('610.76', '794'),
                ('698.01', '907'), ('785.26', '1021'), ('872.51', '1134'),
            ],
        },
    },
]

RMA3_AGE_BANDS = [
    ('1864', 18, 64, '(18 - 64)'),
    ('6574', 65, 74, '(65 - 74)'),
]


def build_rma3_workbook_bytes() -> bytes:
    """Build the canonical 2-tab RMA3 workbook ('Policy Fields' + 'Sheet1') in memory."""
    wb = openpyxl.Workbook()
    ws_fields = wb.active
    ws_fields.title = 'Policy Fields'
    ws_rules = wb.create_sheet('Sheet1')

    ws_fields.append([
        'Plan Type',
        'Policy Type Name',
        'Policy Type Code',
        'Underwriter Premium',
        'Binder / Branch Rate',
        'Wholesale Rate',
        'Joining Fee',
        'Waiting Period (months)',
        'Maximum Members',
        'Payout Type',
        'Underwritter Cover Amount',
        'Cover Amount',
        'Policy Holder Minimum Age',
        'Policy Holder Maximum Age',
        'Dependent Minimum Age',
        'Dependent Holder Maximum Age',
        'Selective Enabled',
        'Enforce Selective',
        'Age Range Enabled',
        'Base Premium Age Limit',
        'Underwriter',
        'Enable for Extended Members',
        'Enable for Online Applications',
        'Terms and Conditions (Optional)',
        'Custom Policy Number Prefix',
        'Admin Fee',
        'Agent Commission',
        'Scheme Fee',
        'Manager Fee',
        'Office Fee',
        'Loyalty Programme Fee',
        'Other Fees',
        'Service Fee',
        'Penalty Fee',
        'Cash Payout',
        'Lapse Period',
    ])

    ws_rules.append([
        'Plan Type',
        'Policy Type Name',
        'Policy Type Code',
        'Allow Spouse',
        'Allow Children',
        'Allow Extended',
        'Spouse rate included in main premium',
        'Children Rate included in the main premium',
        'Extended member included in main rate',
        'Spouse allowed',
        'Children allowed',
        'Extended allowed',
    ])

    # 1. Extended Member Add-on rows (25 rows)
    for age_from, age_to, code_age, tiers in RMA3_EXTENDED_ADDONS:
        for cover_amt, cover_label, code_suffix, uw_prem, branch_prem in tiers:
            ws_fields.append([
                'RMA3 EXTENDED MEMBERS',
                f'RMA3 EXTENDED MEMBER ({age_from} - {age_to}) {cover_label}',
                f'RMA3EXT{code_age}{code_suffix}',
                float(uw_prem),
                float(uw_prem),
                float(branch_prem),
                0, 3, 1, 'STANDARD',
                cover_amt, cover_amt,
                age_from, age_to, 0, 0,
                'NO', 'NO', 'NO', 18,
                RMA3_UNDERWRITER, 'YES', 'YES', '', '',
                0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2,
            ])

    # 2. Base plans (72 rows) + Rules sheet rows (72 rows)
    for grp in RMA3_BASE_GROUPS:
        for band_key, age_from, age_to, age_label in RMA3_AGE_BANDS:
            band_rates = grp['rates'][band_key]
            for (cover_amt, cover_label, code_suffix), (uw_str, br_str) in zip(RMA3_COVERS, band_rates):
                plan_name = f"{grp['name_prefix']} - {age_label} - {cover_label}"
                plan_code = f"{grp['code_prefix']}{band_key}{code_suffix}"
                ws_fields.append([
                    grp['plan_type'],
                    plan_name,
                    plan_code,
                    float(Decimal(uw_str)),
                    float(Decimal(uw_str)),
                    float(Decimal(br_str)),
                    0, 3, grp['max_members'], 'STANDARD',
                    cover_amt, cover_amt,
                    age_from, age_to,
                    grp['dep_min_age'], grp['dep_max_age'],
                    'NO', 'NO', 'NO', 18,
                    RMA3_UNDERWRITER, 'NO', 'YES', '', '',
                    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2,
                ])
                ws_rules.append([
                    grp['plan_type'],
                    plan_name,
                    plan_code,
                    'yes' if grp['allow_spouse'] else 'no',
                    'yes' if grp['allow_children'] else 'no',
                    'yes' if grp['allow_extended'] else 'no',
                    grp['spouse_included'],
                    grp['children_included'],
                    grp['extended_included'],
                    grp['spouses_allowed'],
                    grp['children_allowed'],
                    grp['extended_allowed'],
                ])

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


class Command(BaseCommand):
    help = (
        'Import RMA3 (Rand Mutual Assurance) master plans into the Central Plan Catalog '
        'for LGGS & TFSG and allocate them to all existing schemes in each branch.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--branches',
            default='LGGS,TFSG',
            help='Comma-separated target branch names (default: LGGS,TFSG).',
        )
        parser.add_argument(
            '--workbook',
            default='',
            help='Optional path to a custom RMA3 .xlsx workbook (defaults to built-in canonical RMA3 dataset).',
        )
        parser.add_argument(
            '--skip-allocate',
            action='store_true',
            help='Only import Central Plan Catalog master templates without allocating to branch schemes.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all changes to the database (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        branch_names = [b.strip() for b in (options['branches'] or '').split(',') if b.strip()]
        if not branch_names:
            raise CommandError('Please specify at least one branch via --branches.')

        workbook_path = (options['workbook'] or '').strip()
        skip_allocate = bool(options['skip_allocate'])
        apply = bool(options['apply'])

        resolved_branches = []
        for bname in branch_names:
            branch = Branch.objects.filter(name__iexact=bname).first()
            if not branch:
                branch = Branch.objects.filter(code__iexact=bname).first()
            if not branch:
                available = list(Branch.objects.values_list('name', flat=True).order_by('name'))
                raise CommandError(
                    f'Branch "{bname}" not found. Available branches: {available}'
                )
            resolved_branches.append(branch)

        if workbook_path:
            with open(workbook_path, 'rb') as fh:
                wb_bytes = fh.read()
        else:
            wb_bytes = build_rma3_workbook_bytes()

        mode_label = 'APPLY' if apply else 'DRY-RUN'
        self.stdout.write(self.style.NOTICE(
            f'=== RMA3 Central Plan Catalog Import ({mode_label}) ==='
        ))

        def _execute():
            for branch in resolved_branches:
                self.stdout.write(f'\n--- Branch: {branch.name} (id={branch.pk}) ---')
                result = import_executive_master_workbook(
                    io.BytesIO(wb_bytes),
                    target_branch=branch,
                    catalog_scope='branch',
                    update_existing=True,
                )
                self.stdout.write(
                    f"Catalog Master Import ({result['container_scheme'].name}): "
                    f"created={result['created']}, updated={result['updated']}, "
                    f"rules_matched={result['rules_matched']}, "
                    f"extended_addons={result['extended_addon_rows']}, "
                    f"tiers_created={result['tiers_created']}, "
                    f"errors={len(result['errors'])}"
                )
                if result['errors']:
                    for err in result['errors'][:10]:
                        self.stderr.write(f'  ERROR: {err}')
                    raise CommandError(
                        f"Aborting due to {len(result['errors'])} import error(s) for branch {branch.name}."
                    )

                if not skip_allocate:
                    call_command(
                        'allocate_branch_master_plans',
                        branch=branch.name,
                        underwriter=RMA3_UNDERWRITER,
                        apply=True,
                        stdout=self.stdout,
                        stderr=self.stderr,
                    )

                # Propagate updated UW / Binder / Wholesale rates from RMA3 master plans onto derived
                # scheme plans and extended tiers while preserving any custom retail selling prices.
                derived_plans = list(
                    Plan.objects.select_related('master_plan')
                    .filter(
                        is_master_template=False,
                        master_plan__isnull=False,
                        underwriter__iexact=RMA3_UNDERWRITER,
                        scheme__branch=branch,
                    )
                )
                plans_to_update = []
                master_ids = set()
                for dp in derived_plans:
                    mp = dp.master_plan
                    master_ids.add(mp.pk)
                    m_uw = Decimal(mp.main_uw_premium or 0).quantize(Decimal('0.01'))
                    m_bnd = Decimal(mp.binder_rate or 0).quantize(Decimal('0.01'))
                    m_ws = Decimal(mp.wholesale_rate or 0).quantize(Decimal('0.01'))
                    d_uw = Decimal(dp.main_uw_premium or 0).quantize(Decimal('0.01'))
                    d_bnd = Decimal(dp.binder_rate or 0).quantize(Decimal('0.01'))
                    d_ws = Decimal(dp.wholesale_rate or 0).quantize(Decimal('0.01'))
                    d_ret = Decimal(dp.main_premium or dp.premium or 0).quantize(Decimal('0.01'))
                    new_ret = d_ret if d_ret >= m_ws else m_ws
                    if d_uw != m_uw or d_bnd != m_bnd or d_ws != m_ws or d_ret != new_ret:
                        dp.main_uw_premium = m_uw
                        dp.binder_rate = m_bnd
                        dp.wholesale_rate = m_ws
                        dp.main_premium = new_ret
                        dp.premium = new_ret
                        plans_to_update.append(dp)
                if plans_to_update:
                    Plan.objects.bulk_update(
                        plans_to_update,
                        ['main_uw_premium', 'binder_rate', 'wholesale_rate', 'main_premium', 'premium'],
                        batch_size=200,
                    )

                tiers_to_update = []
                if master_ids:
                    master_tier_map = {}
                    for mt in PlanMemberTier.objects.filter(plan_id__in=master_ids):
                        cov_key = Decimal(mt.cover or 0).quantize(Decimal('0.01'))
                        key = (mt.plan_id, (mt.user_type or '').strip(), mt.age_from, mt.age_to, cov_key)
                        master_tier_map[key] = mt

                    dp_to_mp = {dp.pk: dp.master_plan_id for dp in derived_plans}
                    for dt in PlanMemberTier.objects.filter(plan_id__in=list(dp_to_mp.keys())):
                        mp_id = dp_to_mp.get(dt.plan_id)
                        cov_key = Decimal(dt.cover or 0).quantize(Decimal('0.01'))
                        mt = master_tier_map.get((mp_id, (dt.user_type or '').strip(), dt.age_from, dt.age_to, cov_key))
                        if not mt:
                            continue
                        m_uw = Decimal(mt.underwriter_premium or 0).quantize(Decimal('0.01'))
                        m_bnd = Decimal(mt.binder_rate or 0).quantize(Decimal('0.01'))
                        m_ws = Decimal(mt.wholesale_rate or 0).quantize(Decimal('0.01'))
                        d_uw = Decimal(dt.underwriter_premium or 0).quantize(Decimal('0.01'))
                        d_bnd = Decimal(dt.binder_rate or 0).quantize(Decimal('0.01'))
                        d_ws = Decimal(dt.wholesale_rate or 0).quantize(Decimal('0.01'))
                        d_prem = Decimal(dt.premium or 0).quantize(Decimal('0.01'))
                        new_prem = d_prem if d_prem >= m_ws else m_ws
                        if d_uw != m_uw or d_bnd != m_bnd or d_ws != m_ws or d_prem != new_prem:
                            dt.underwriter_premium = m_uw
                            dt.binder_rate = m_bnd
                            dt.wholesale_rate = m_ws
                            dt.premium = new_prem
                            tiers_to_update.append(dt)
                    if tiers_to_update:
                        PlanMemberTier.objects.bulk_update(
                            tiers_to_update,
                            ['underwriter_premium', 'binder_rate', 'wholesale_rate', 'premium'],
                            batch_size=500,
                        )

                self.stdout.write(
                    f'Synced derived RMA3 scheme plans: plans_updated={len(plans_to_update)}, '
                    f'tiers_updated={len(tiers_to_update)}'
                )

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(self.style.SUCCESS(
                '\nAPPLIED: RMA3 master plans imported into Central Plan Catalog and allocated to all schemes.'
            ))
        else:
            with transaction.atomic():
                _execute()
                transaction.set_rollback(True)
            self.stdout.write(self.style.WARNING(
                '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
            ))
