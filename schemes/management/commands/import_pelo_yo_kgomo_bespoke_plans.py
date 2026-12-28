"""
Idempotent management command to create/update all 54 bespoke Pelo yo Kgomo plans
(26 Clientele-backed + 28 RMA3-backed) ONLY on the "Pelo yo Kgomo" scheme with
the scheme's exact plan names, client payouts, retail rates, joining fees,
waiting periods, and confirmed Clientele / RMA3 mappings.

Because these plans are standalone scheme plans (is_master_template=False, master_plan=None):
  - They do NOT appear on any other scheme or in the Central Master Catalog.
  - They are NOT overwritten by allocate_branch_master_plans or
    update_lggs_clientele_rates / update_tfsg_clientele_rates.

Usage (dry-run by default):
  python manage.py import_pelo_yo_kgomo_bespoke_plans
  python manage.py import_pelo_yo_kgomo_bespoke_plans --apply
  python manage.py import_pelo_yo_kgomo_bespoke_plans --scheme <id_or_name> --apply
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Q

from members.models import Policy
from members.services_policy_pricing import build_statutory_child_tier_specs
from schemes.management.commands.import_rma3_catalog import (
    RMA3_BASE_GROUPS,
    RMA3_COVERS,
    RMA3_EXTENDED_ADDONS,
    RMA3_UNDERWRITER,
)
from schemes.management.commands.update_lggs_clientele_rates import LGGS_CLIENTELE_RATES
from schemes.management.commands.update_tfsg_clientele_rates import TFSG_CLIENTELE_RATES
from schemes.models import Plan, Scheme
from settings_app.models import PlanMemberTier


CLIENTELE_GROUP = 'PELO YO KGOMO BESPOKE'
RMA3_GROUP = 'PELO YO KGOMO RMA3 BESPOKE'


@dataclass(frozen=True)
class BespokePlanSpec:
    name: str
    template_code: str
    underwriter: str
    plan_type_group: str
    client_cover: Decimal
    uw_cover: Decimal
    retail_rate: Decimal
    joining_fee: Decimal = Decimal('0.00')
    waiting_period: int = 6
    min_age: int = 18
    max_age: int = 64
    max_members: int = 1
    spouses_allowed: int = 0
    children_allowed: int = 0
    extended_allowed: int = 0
    total_extended_and_spouse_allowed: int = 0
    spouse_counts_as_extended: bool = False
    extended_included_in_main: bool = False


def _cnt(
    name: str,
    code: str,
    client_cover: str | int,
    uw_cover: str | int,
    retail_rate: str | int,
    *,
    joining_fee: str | int = 0,
    min_age: int = 18,
    max_age: int = 64,
    max_members: int = 1,
    spouses: int = 0,
    children: int = 0,
    extended: int = 0,
    total_es: int = 0,
    spouse_as_ext: bool = False,
    ext_included: bool = False,
    waiting_period: int = 6,
) -> BespokePlanSpec:
    return BespokePlanSpec(
        name=name,
        template_code=code,
        underwriter='CLIENTELE',
        plan_type_group=CLIENTELE_GROUP,
        client_cover=Decimal(str(client_cover)).quantize(Decimal('0.01')),
        uw_cover=Decimal(str(uw_cover)).quantize(Decimal('0.01')),
        retail_rate=Decimal(str(retail_rate)).quantize(Decimal('0.01')),
        joining_fee=Decimal(str(joining_fee)).quantize(Decimal('0.01')),
        waiting_period=waiting_period,
        min_age=min_age,
        max_age=max_age,
        max_members=max_members,
        spouses_allowed=spouses,
        children_allowed=children,
        extended_allowed=extended,
        total_extended_and_spouse_allowed=total_es,
        spouse_counts_as_extended=spouse_as_ext,
        extended_included_in_main=ext_included,
    )


def _rma(
    name: str,
    code: str,
    client_cover: str | int,
    uw_cover: str | int,
    retail_rate: str | int,
    *,
    joining_fee: str | int = 0,
    waiting_period: int = 3,
    min_age: int = 18,
    max_age: int = 64,
    max_members: int = 1,
    spouses: int = 0,
    children: int = 0,
    extended: int = 0,
) -> BespokePlanSpec:
    return BespokePlanSpec(
        name=name,
        template_code=code,
        underwriter=RMA3_UNDERWRITER,
        plan_type_group=RMA3_GROUP,
        client_cover=Decimal(str(client_cover)).quantize(Decimal('0.01')),
        uw_cover=Decimal(str(uw_cover)).quantize(Decimal('0.01')),
        retail_rate=Decimal(str(retail_rate)).quantize(Decimal('0.01')),
        joining_fee=Decimal(str(joining_fee)).quantize(Decimal('0.01')),
        waiting_period=waiting_period,
        min_age=min_age,
        max_age=max_age,
        max_members=max_members,
        spouses_allowed=spouses,
        children_allowed=children,
        extended_allowed=extended,
        total_extended_and_spouse_allowed=0,
        spouse_counts_as_extended=False,
        extended_included_in_main=False,
    )


PELO_YO_KGOMO_BESPOKE_PLANS: tuple[BespokePlanSpec, ...] = (
    # ── Batch 1: Original 9 Clientele Bespoke Plans ───────────────────────────
    _cnt('BRONS FAMILY CASH PLAN - (18 - 64) - R10 000', 'CNTFAM1864R10K', 10000, 10000, 135, max_members=8, spouses=1, children=6),
    _cnt('INKOMO FAMILY CASH PLAN - (18 - 64) - R14 000', 'CNTFAM1864R20K', 14000, 20000, 185, max_members=8, spouses=1, children=6),
    _cnt('INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R30 000', 'CNTSM1864R30K', 30000, 30000, 350, max_members=1),
    _cnt('OM BRONS SINGLE PARENT CASH PLAN - (18 - 64) - R10 000', 'CNTFAM1864R10K', 10000, 10000, 85, max_members=7, children=6),
    _cnt('OM INKOMO SINGLE MEMBER CASH PLAN - (18 - 64) - R40 000', 'CNTSM1864R30K+CNTSM1864R10K', 40000, 40000, 450, max_members=1),
    _cnt('OM INKOMO SINGLE PARENT CASH PLAN - (18 - 64) - R14 000', 'CNTFAM1864R20K', 14000, 20000, 186, max_members=7, children=6),
    _cnt('OM SINGLE MEMBER PENSIONER F1 GROCERY - (85+) - R7 500', 'CNTSM7584R10K', 7500, 10000, 200, min_age=85, max_age=99, max_members=1),
    _cnt('YSTER FAMILY CASH PLAN - (18 - 64) - R8 000', 'CNTFAM1864R10K', 8000, 10000, 85, max_members=8, spouses=1, children=6),
    _cnt('YSTER SINGLE PARENT CASH PLAN - (18 - 64) - R8 000', 'CNTFAM1864R10K', 8000, 10000, 75, max_members=7, children=6),

    # ── Batch 2: 16 LOA + 1 Kgomo Cash Clientele Plans (6m waiting) ───────────
    _cnt('LOA F1 GROCERY SCHEME M+5 PLAN - (18-64) - R8 000', 'CNTM61864R10K', 8000, 10000, 190, max_members=13, spouses=1, children=6, extended=6, total_es=6, spouse_as_ext=True, ext_included=True),
    _cnt('LOA F2 GROCERY SCHEME M+5 PLAN - (18-64) - R8 000', 'CNTM61864R10K', 8000, 10000, 190, max_members=13, spouses=1, children=6, extended=6, total_es=6, spouse_as_ext=True, ext_included=True),
    _cnt('LOA FUNERAL CASH PLAN-SINGLE-18-64R15K', 'CNTSM1864R15K', 15000, 15000, 130, max_members=1),
    _cnt('LOA FUNERAL CASH PLAN-SINGLE-18-64R20KK', 'CNTSM1864R20K', 20000, 20000, 170, max_members=1),
    _cnt('LOA GOLD PLAN FUNERAL M+9 PLAN - (18-64)', 'CNTM91864R15K', 0, 15000, 280, max_members=16, spouses=1, children=6, extended=9, total_es=9, spouse_as_ext=True, ext_included=True),
    _cnt('LOA GROCERY PACKAGE M+9 PLAN - (18-64)', 'CNTM91864R10K', 1000, 10000, 185, max_members=16, spouses=1, children=6, extended=9, total_es=9, spouse_as_ext=True, ext_included=True),
    _cnt('LOA INKOMO M+13 PLAN - (18-64)', 'CNTM131864R10K', 4500, 10000, 310, max_members=20, spouses=1, children=6, extended=13, total_es=13, spouse_as_ext=True, ext_included=True),
    _cnt('LOA PENSIONER FAMILY CASH PLAN - (75 - 84) - R8 000', 'CNTFAM7584R10K', 8000, 10000, 180, min_age=75, max_age=84, max_members=8, spouses=1, children=6),
    _cnt('LOA PENSIONER FAMILY FUNERAL PLAN - (65 - 74)', 'CNTFAM6574R10K', 0, 10000, 160, min_age=65, max_age=74, max_members=8, spouses=1, children=6),
    _cnt('LOA SINGLE MEMBER PENSIONER CASH PLAN - (65 - 74) - R10 000', 'CNTSM6574R10K', 10000, 10000, 270, min_age=65, max_age=74, max_members=1),
    _cnt('LOA SINGLE MEMBER PENSIONER CASH PLAN - (75 - 84) - R5000.00', 'CNTSM7584R10K', 5000, 10000, 110, min_age=75, max_age=84, max_members=1),
    _cnt('LOA SINGLE MEMBER PENSIONER CASH PLAN (65-74)R15K', 'CNTSM6574R15K', 15000, 15000, 250, min_age=65, max_age=74, max_members=1),
    _cnt('LOA SINGLE MEMBER PENSIONER F1 GROCERY PLAN - (65 - 74) - R7 500', 'CNTSM6574R10K', 7500, 10000, 140, min_age=65, max_age=74, max_members=1),
    _cnt('LOA SINGLE MEMBER PENSIONER F1 GROCERY PLAN - (75 - 84) - R7 500', 'CNTSM7584R10K', 7500, 10000, 200, min_age=75, max_age=84, max_members=1),
    _cnt('LOA TOMBSTONE & INKOMO M+5 PLAN - (18-64)', 'CNTM61864R15K', 15000, 15000, 300, max_members=13, spouses=1, children=6, extended=6, total_es=6, spouse_as_ext=True, ext_included=True),
    _cnt('LOA TOMBSTONE SCHEME M+9 PLAN - (18-64)', 'CNTM91864R20K', 1500, 20000, 370, max_members=16, spouses=1, children=6, extended=9, total_es=9, spouse_as_ext=True, ext_included=True),
    _cnt('KGOMO CASH PLAN 2026 - MAIN MEMBER (18-64)', 'CNTSM1864R20K', 20000, 20000, 210, max_members=1),

    # ── Batch 3: 4 Combo + 2 Bespoke Family + 22 Three-Month RMA3 Plans ───────
    _rma('COMBO PLAN 2026 - EXTENDED (75-84)', 'RMA3EXT7580R20K', 12500, 20000, 260, waiting_period=6, min_age=75, max_age=84, max_members=1, extended=20),
    _rma('COMBO PLAN 2026 - MAIN MEMBER (18-64)', 'RMA3SM1864R20K', 12500, 20000, 100, waiting_period=6, min_age=18, max_age=64, max_members=1),
    _rma('COMBO PLAN 2026 - MAIN MEMBER (65-74)', 'RMA3SM6574R15K', 12500, 15000, 110, waiting_period=3, min_age=65, max_age=74, max_members=1),
    _rma('HAMPER & 2 SHEEP - MAIN MEMBER (18-64)', 'RMA3SM1864R25K', 15000, 25000, 130, waiting_period=3, min_age=18, max_age=64, max_members=1),
    _rma('Family Members 3 Months cash Tom', 'RMA3MS1864R35K', 25000, 35000, 270, waiting_period=3, min_age=18, max_age=64, max_members=2, spouses=1),
    _rma('Family Members EXTRA BENEFITS - (18 - 64) - R15 000', 'RMA3FAM1864R25K', 15000, 25000, 250, waiting_period=3, min_age=18, max_age=64, max_members=8, spouses=1, children=6),
    _rma('3 MONTHS CASH KGOMO GROCERIES - (65 - 74) - R30 000', 'RMA3SM6574R30K', 30000, 30000, 320, joining_fee=40, waiting_period=3, min_age=65, max_age=74, max_members=10, extended=20),
    _rma('3 MONTHS CASH KGOMO GROCERIES - (18 - 64) - R25 000', 'RMA3SM1864R25K', 25000, 25000, 190, joining_fee=40, waiting_period=3, min_age=18, max_age=64, max_members=10, extended=20),
    _rma('3 MONTHS CASH KGOMO PLAN BROWN - (65 - 74) - R25 000', 'RMA3SM6574R25K', 25000, 25000, 260, joining_fee=40, waiting_period=3, min_age=65, max_age=74, max_members=10, extended=20),
    _rma('3 MONTHS CASH KGOMO PLAN BROWN - (18 - 64) - R25 000', 'RMA3SM1864R25K', 25000, 25000, 125, joining_fee=40, waiting_period=3, min_age=18, max_age=64, max_members=1),
    _rma('3 MONTHS CASH TOMBSTONE GEEL - (18 - 64) - R35 000', 'RMA3SM1864R35K', 35000, 35000, 160, waiting_period=3, min_age=18, max_age=64, max_members=10, extended=20),
    _rma('3 MONTHS CASH TOMBSTONE GEEL - (18 - 64) - R50 000', 'RMA3SM1864R50K', 50000, 50000, 260, joining_fee=40, waiting_period=3, min_age=18, max_age=64, max_members=10, extended=20),
    _rma('3 MONTHS CASH TOMBSTONE GEEL - (65 - 74) - R25 000', 'RMA3SM6574R25K', 25000, 25000, 290, waiting_period=3, min_age=65, max_age=74, max_members=10, extended=20),
    _rma('3 MONTHS EXTENDED PLAN', 'RMA3EXT1864R10K', 30000, 10000, 50, waiting_period=3, min_age=18, max_age=64, max_members=10, extended=20),
    _rma('Family Members 10 Sheep R10 000', 'RMA3FAM1864R15K', 20000, 15000, 150, joining_fee=40, waiting_period=3, min_age=18, max_age=64, max_members=10, spouses=1, children=6, extended=20),
    _rma('Family Members 10 Sheep R15 000', 'RMA3FAM1864R20K', 20000, 20000, 200, waiting_period=3, min_age=18, max_age=64, max_members=10, spouses=1, children=6, extended=20),
    _rma('Family Members 3 Months Cash Tomb - (18 - 64) - R35 000', 'RMA3FAM1864R25K', 35000, 25000, 240, waiting_period=6, min_age=18, max_age=64, max_members=10, spouses=1, children=6, extended=20),
    _rma('Family Members 3 Months Cash Tomb - (18 - 64) - R30 000', 'RMA3FAM1864R30K', 30000, 30000, 270, waiting_period=6, min_age=18, max_age=64, max_members=10, spouses=1, children=6, extended=20),
    _rma('Family Members EXTRA BENEFITS - (18 - 64) - R25 000', 'RMA3FAM1864R25K', 25000, 25000, 250, waiting_period=6, min_age=18, max_age=64, max_members=10, spouses=1, children=6, extended=20),
    _rma('Member & Children 3 MONTHS CASH T', 'RMA3SP1864R35K', 35000, 35000, 240, waiting_period=6, min_age=18, max_age=64, max_members=10, children=6, extended=20),
    _rma('Member & Children EXTRA BENEFITS', 'RMA3SP1864R25K', 25000, 25000, 180, waiting_period=6, min_age=18, max_age=64, max_members=10, children=6, extended=20),
    _rma('Single Member 10 SHEEP R15 000 - (65 - 74) - R20 000', 'RMA3SM6574R20K', 20000, 20000, 220, waiting_period=6, min_age=65, max_age=74, max_members=10, extended=20),
    _rma('Single Member 10 SHEEP R15 000 - (18 - 64) - R30 000', 'RMA3SM1864R30K', 30000, 30000, 150, waiting_period=6, min_age=18, max_age=64, max_members=10, extended=20),
    _rma('Single Member 5 SHEEP R10 000 - (65 - 74) - R20 000', 'RMA3SM6574R15K', 20000, 15000, 160, waiting_period=6, min_age=65, max_age=74, max_members=10, extended=20),
    _rma('Single Member 5 SHEEP R10 000 - (18 - 64) - R10 000', 'RMA3SM1864R20K', 10000, 20000, 80, waiting_period=3, min_age=18, max_age=64, max_members=1),
    _rma('Single Member Beef (18-64) R20 000', 'RMA3SM1864R30K', 30000, 30000, 200, waiting_period=3, min_age=18, max_age=64, max_members=10, extended=20),
    _rma('SINGLE Members EXTRA BENEFITS R15 000', 'RMA3SM1864R25K', 15000, 25000, 160, waiting_period=6, min_age=18, max_age=64, max_members=1),
    _rma('Tent, Chairs, Tables, Pots, Burial Benefit, Tombstone', 'RMA3SM6574R25K', 15000, 25000, 280, waiting_period=3, min_age=65, max_age=74, max_members=1),

    # ── Batch 4: After Tears (3), Extra Benefits (1), Single Parent (2), Livestock (15) ──
    _cnt('After Tears Plan 2026 - Extended (75-84)', 'CNTSM7584R10K', 8000, 10000, 180, joining_fee=40, min_age=75, max_age=84, max_members=1),
    _cnt('After Tears Plan 2026 - Main Member (18-64)', 'CNTSM1864R10K', 6000, 10000, 80, joining_fee=40, min_age=18, max_age=64, max_members=1),
    _cnt('After Tears Plan 2026 - Main Member (65-74)', 'CNTSM6574R10K', 6000, 10000, 95, joining_fee=40, min_age=65, max_age=74, max_members=1),
    _cnt('Extra Benefits plan 2026', 'CNTSM1864R5K', 5000, 5000, 16, joining_fee=0, min_age=18, max_age=64, max_members=1),
    _rma('Member & Children 3 MONTHS CASH Tombstone', 'RMA3SP1864R35K', 25000, 35000, 240, joining_fee=40, waiting_period=3, min_age=18, max_age=64, max_members=7, children=6),
    _rma('Member & Children EXTRA BENEFITS - (18 - 64) - R15 000', 'RMA3SP1864R25K', 15000, 25000, 180, joining_fee=0, waiting_period=3, min_age=18, max_age=64, max_members=7, children=6),
    _rma('Decor, Catering Equip, Burial & tombstone', 'RMA3SM6574R25K', 15000, 25000, 280, waiting_period=3, min_age=65, max_age=74, max_members=1),
    _rma('Family Members 10 Sheep R10 000 (18 - 64)', 'RMA3FAM1864R20K', 10000, 20000, 150, waiting_period=3, min_age=18, max_age=64, max_members=8, spouses=1, children=6),
    _rma('Family Members 10 Sheep R15 000 (18 - 64)', 'RMA3FAM1864R20K', 15000, 20000, 200, waiting_period=3, min_age=18, max_age=64, max_members=8, spouses=1, children=6),
    _rma('Family Tombstone Cash (18 - 64) R25 000', 'RMA3FAM1864R30K', 25000, 30000, 270, waiting_period=3, min_age=18, max_age=64, max_members=8, spouses=1, children=6),
    _rma('Member and Spouse Tombstone Cash (18 - 64) R20 000', 'RMA3MS1864R35K', 20000, 35000, 240, waiting_period=3, min_age=18, max_age=64, max_members=2, spouses=1),
    _rma('RMA3 MEMBER & SPOUSE PLAN - (18 - 64) - R15 000 Extra Benefits', 'RMA3MS1864R25K', 15000, 25000, 250, waiting_period=3, min_age=18, max_age=64, max_members=2, spouses=1),
    _rma('RMA3 SINGLE PARENT PLAN - (18 - 64) - R15 000 Extra Benefits', 'RMA3SP1864R25K', 15000, 25000, 180, waiting_period=3, min_age=18, max_age=64, max_members=7, children=6),
    _rma('Single Member 10 SHEEP R15 000 (18 - 64)', 'RMA3SM1864R30K', 15000, 30000, 150, waiting_period=3, min_age=18, max_age=64, max_members=1),
    _rma('Single Member 10 SHEEP R15 000 (65 - 74)', 'RMA3SM6574R20K', 15000, 20000, 220, waiting_period=3, min_age=65, max_age=74, max_members=1),
    _rma('Single Member 5 SHEEP R10 000 (18 - 64)', 'RMA3SM1864R20K', 10000, 20000, 80, waiting_period=3, min_age=18, max_age=64, max_members=1),
    _rma('Single Member 5 SHEEP R10 000 (65 - 74)', 'RMA3SM6574R15K', 10000, 15000, 160, waiting_period=3, min_age=65, max_age=74, max_members=1),
    _rma('Single Member Tombstone Geel R20 000 (18 - 64)', 'RMA3SM1864R35K', 20000, 35000, 160, waiting_period=3, min_age=18, max_age=64, max_members=1),
    _rma('Single Member Tombstone Geel R20 000 (65 - 74)', 'RMA3SM6574R25K', 20000, 25000, 290, waiting_period=3, min_age=65, max_age=74, max_members=1),
    _rma('Single Member Tombstone Geel R35 000 (18 - 64)', 'RMA3SM1864R50K', 35000, 50000, 260, waiting_period=3, min_age=18, max_age=64, max_members=1),
    _rma('SINGLE PARENT PLAN Tombstone Cash (18 - 64) R25 000', 'RMA3SP1864R35K', 25000, 35000, 240, waiting_period=3, min_age=18, max_age=64, max_members=7, children=6),
)


# Standard 97 RMA3 plans on Pelo yo Kgomo: CODE -> (expected_payout_cover, retail_rate)
PELO_STANDARD_RMA3_RETAIL: dict[str, tuple[Decimal, Decimal]] = {
    # RMA3 FAMILY (18)
    'RMA3FAM1864R10K': (Decimal('10000.00'), Decimal('125.00')),
    'RMA3FAM1864R15K': (Decimal('15000.00'), Decimal('186.00')),
    'RMA3FAM1864R20K': (Decimal('20000.00'), Decimal('248.00')),
    'RMA3FAM1864R25K': (Decimal('25000.00'), Decimal('311.00')),
    'RMA3FAM1864R30K': (Decimal('30000.00'), Decimal('372.00')),
    'RMA3FAM1864R35K': (Decimal('35000.00'), Decimal('434.00')),
    'RMA3FAM1864R40K': (Decimal('40000.00'), Decimal('497.00')),
    'RMA3FAM1864R45K': (Decimal('45000.00'), Decimal('558.00')),
    'RMA3FAM1864R50K': (Decimal('50000.00'), Decimal('620.00')),
    'RMA3FAM6574R10K': (Decimal('10000.00'), Decimal('341.00')),
    'RMA3FAM6574R15K': (Decimal('15000.00'), Decimal('510.00')),
    'RMA3FAM6574R20K': (Decimal('20000.00'), Decimal('681.00')),
    'RMA3FAM6574R25K': (Decimal('25000.00'), Decimal('851.00')),
    'RMA3FAM6574R30K': (Decimal('30000.00'), Decimal('1022.00')),
    'RMA3FAM6574R35K': (Decimal('35000.00'), Decimal('1191.00')),
    'RMA3FAM6574R40K': (Decimal('40000.00'), Decimal('1361.00')),
    'RMA3FAM6574R45K': (Decimal('45000.00'), Decimal('1532.00')),
    'RMA3FAM6574R50K': (Decimal('50000.00'), Decimal('1701.00')),
    # RMA3 SINGLE PARENT (18)
    'RMA3SP1864R10K': (Decimal('10000.00'), Decimal('78.00')),
    'RMA3SP1864R15K': (Decimal('15000.00'), Decimal('117.00')),
    'RMA3SP1864R20K': (Decimal('20000.00'), Decimal('155.00')),
    'RMA3SP1864R25K': (Decimal('25000.00'), Decimal('194.00')),
    'RMA3SP1864R30K': (Decimal('30000.00'), Decimal('233.00')),
    'RMA3SP1864R35K': (Decimal('35000.00'), Decimal('272.00')),
    'RMA3SP1864R40K': (Decimal('40000.00'), Decimal('311.00')),
    'RMA3SP1864R45K': (Decimal('45000.00'), Decimal('350.00')),
    'RMA3SP1864R50K': (Decimal('50000.00'), Decimal('387.00')),
    'RMA3SP6574R10K': (Decimal('10000.00'), Decimal('213.00')),
    'RMA3SP6574R15K': (Decimal('15000.00'), Decimal('320.00')),
    'RMA3SP6574R20K': (Decimal('20000.00'), Decimal('426.00')),
    'RMA3SP6574R25K': (Decimal('25000.00'), Decimal('531.00')),
    'RMA3SP6574R30K': (Decimal('30000.00'), Decimal('638.00')),
    'RMA3SP6574R35K': (Decimal('35000.00'), Decimal('744.00')),
    'RMA3SP6574R40K': (Decimal('40000.00'), Decimal('851.00')),
    'RMA3SP6574R45K': (Decimal('45000.00'), Decimal('957.00')),
    'RMA3SP6574R50K': (Decimal('50000.00'), Decimal('1064.00')),
    # RMA3 SINGLE MEMBER (18)
    'RMA3SM1864R10K': (Decimal('10000.00'), Decimal('51.00')),
    'RMA3SM1864R15K': (Decimal('15000.00'), Decimal('78.00')),
    'RMA3SM1864R20K': (Decimal('20000.00'), Decimal('170.00')),
    'RMA3SM1864R25K': (Decimal('25000.00'), Decimal('129.00')),
    'RMA3SM1864R30K': (Decimal('30000.00'), Decimal('155.00')),
    'RMA3SM1864R35K': (Decimal('35000.00'), Decimal('182.00')),
    'RMA3SM1864R40K': (Decimal('40000.00'), Decimal('207.00')),
    'RMA3SM1864R45K': (Decimal('45000.00'), Decimal('233.00')),
    'RMA3SM1864R50K': (Decimal('50000.00'), Decimal('258.00')),
    'RMA3SM6574R10K': (Decimal('10000.00'), Decimal('143.00')),
    'RMA3SM6574R15K': (Decimal('15000.00'), Decimal('213.00')),
    'RMA3SM6574R20K': (Decimal('20000.00'), Decimal('284.00')),
    'RMA3SM6574R25K': (Decimal('25000.00'), Decimal('354.00')),
    'RMA3SM6574R30K': (Decimal('30000.00'), Decimal('426.00')),
    'RMA3SM6574R35K': (Decimal('35000.00'), Decimal('497.00')),
    'RMA3SM6574R40K': (Decimal('40000.00'), Decimal('567.00')),
    'RMA3SM6574R45K': (Decimal('45000.00'), Decimal('638.00')),
    'RMA3SM6574R50K': (Decimal('50000.00'), Decimal('710.00')),
    # RMA3 MEMBER & SPOUSE (18)
    'RMA3MS1864R10K': (Decimal('10000.00'), Decimal('83.00')),
    'RMA3MS1864R15K': (Decimal('15000.00'), Decimal('125.00')),
    'RMA3MS1864R20K': (Decimal('20000.00'), Decimal('165.00')),
    'RMA3MS1864R25K': (Decimal('25000.00'), Decimal('207.00')),
    'RMA3MS1864R30K': (Decimal('30000.00'), Decimal('248.00')),
    'RMA3MS1864R35K': (Decimal('35000.00'), Decimal('290.00')),
    'RMA3MS1864R40K': (Decimal('40000.00'), Decimal('330.00')),
    'RMA3MS1864R45K': (Decimal('45000.00'), Decimal('372.00')),
    'RMA3MS1864R50K': (Decimal('50000.00'), Decimal('414.00')),
    'RMA3MS6574R10K': (Decimal('10000.00'), Decimal('227.00')),
    'RMA3MS6574R15K': (Decimal('15000.00'), Decimal('341.00')),
    'RMA3MS6574R20K': (Decimal('20000.00'), Decimal('453.00')),
    'RMA3MS6574R25K': (Decimal('25000.00'), Decimal('567.00')),
    'RMA3MS6574R30K': (Decimal('30000.00'), Decimal('681.00')),
    'RMA3MS6574R35K': (Decimal('35000.00'), Decimal('794.00')),
    'RMA3MS6574R40K': (Decimal('40000.00'), Decimal('908.00')),
    'RMA3MS6574R45K': (Decimal('45000.00'), Decimal('1022.00')),
    'RMA3MS6574R50K': (Decimal('50000.00'), Decimal('1134.00')),
    # RMA3 EXTENDED MEMBERS (25)
    'RMA3EXT017R10K': (Decimal('10000.00'), Decimal('12.00')),
    'RMA3EXT017R15K': (Decimal('15000.00'), Decimal('17.00')),
    'RMA3EXT017R20K': (Decimal('20000.00'), Decimal('23.00')),
    'RMA3EXT017R25K': (Decimal('25000.00'), Decimal('29.00')),
    'RMA3EXT017R30K': (Decimal('30000.00'), Decimal('35.00')),
    'RMA3EXT1864R10K': (Decimal('10000.00'), Decimal('63.00')),
    'RMA3EXT1864R15K': (Decimal('15000.00'), Decimal('95.00')),
    'RMA3EXT1864R20K': (Decimal('20000.00'), Decimal('125.00')),
    'RMA3EXT1864R25K': (Decimal('25000.00'), Decimal('156.00')),
    'RMA3EXT1864R30K': (Decimal('30000.00'), Decimal('188.00')),
    'RMA3EXT6574R10K': (Decimal('10000.00'), Decimal('171.00')),
    'RMA3EXT6574R15K': (Decimal('15000.00'), Decimal('255.00')),
    'RMA3EXT6574R20K': (Decimal('20000.00'), Decimal('341.00')),
    'RMA3EXT6574R25K': (Decimal('25000.00'), Decimal('426.00')),
    'RMA3EXT6574R30K': (Decimal('30000.00'), Decimal('512.00')),
    'RMA3EXT7580R10K': (Decimal('10000.00'), Decimal('389.00')),
    'RMA3EXT7580R15K': (Decimal('15000.00'), Decimal('584.00')),
    'RMA3EXT7580R20K': (Decimal('20000.00'), Decimal('777.00')),
    'RMA3EXT7580R25K': (Decimal('25000.00'), Decimal('972.00')),
    'RMA3EXT7580R30K': (Decimal('30000.00'), Decimal('1167.00')),
    'RMA3EXT8185R10K': (Decimal('10000.00'), Decimal('612.00')),
    'RMA3EXT8185R15K': (Decimal('15000.00'), Decimal('918.00')),
    'RMA3EXT8185R20K': (Decimal('20000.00'), Decimal('1224.00')),
    'RMA3EXT8185R25K': (Decimal('25000.00'), Decimal('1530.00')),
    'RMA3EXT8185R30K': (Decimal('30000.00'), Decimal('1836.00')),
}

# (age_from, age_to, cover_decimal) -> retail_rate for RMA3 extended add-on PlanMemberTier rows
PELO_RMA3_EXT_TIER_RETAIL: dict[tuple[int, int, Decimal], Decimal] = {
    (0, 17, Decimal('10000.00')): Decimal('12.00'),
    (0, 17, Decimal('15000.00')): Decimal('17.00'),
    (0, 17, Decimal('20000.00')): Decimal('23.00'),
    (0, 17, Decimal('25000.00')): Decimal('29.00'),
    (0, 17, Decimal('30000.00')): Decimal('35.00'),
    (18, 64, Decimal('10000.00')): Decimal('63.00'),
    (18, 64, Decimal('15000.00')): Decimal('95.00'),
    (18, 64, Decimal('20000.00')): Decimal('125.00'),
    (18, 64, Decimal('25000.00')): Decimal('156.00'),
    (18, 64, Decimal('30000.00')): Decimal('188.00'),
    (65, 74, Decimal('10000.00')): Decimal('171.00'),
    (65, 74, Decimal('15000.00')): Decimal('255.00'),
    (65, 74, Decimal('20000.00')): Decimal('341.00'),
    (65, 74, Decimal('25000.00')): Decimal('426.00'),
    (65, 74, Decimal('30000.00')): Decimal('512.00'),
    (75, 80, Decimal('10000.00')): Decimal('389.00'),
    (75, 80, Decimal('15000.00')): Decimal('584.00'),
    (75, 80, Decimal('20000.00')): Decimal('777.00'),
    (75, 80, Decimal('25000.00')): Decimal('972.00'),
    (75, 80, Decimal('30000.00')): Decimal('1167.00'),
    (81, 85, Decimal('10000.00')): Decimal('612.00'),
    (81, 85, Decimal('15000.00')): Decimal('918.00'),
    (81, 85, Decimal('20000.00')): Decimal('1224.00'),
    (81, 85, Decimal('25000.00')): Decimal('1530.00'),
    (81, 85, Decimal('30000.00')): Decimal('1836.00'),
}


def _quantize_money(value: Decimal) -> Decimal:
    return Decimal(value or 0).quantize(Decimal('0.01'))


def _build_canonical_rma3_rate_map() -> dict[str, tuple[Decimal, Decimal, Decimal]]:
    rate_map: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
    for grp in RMA3_BASE_GROUPS:
        for band, rows in grp['rates'].items():
            for (_cov, _label, suffix), (uw, ws) in zip(RMA3_COVERS, rows):
                code = f"{grp['code_prefix']}{band}{suffix}".upper()
                uw_dec = _quantize_money(Decimal(uw))
                ws_dec = _quantize_money(Decimal(ws))
                rate_map[code] = (uw_dec, uw_dec, ws_dec)
    for _age_from, _age_to, band, rows in RMA3_EXTENDED_ADDONS:
        for _cov, _label, suffix, uw, ws in rows:
            code = f'RMA3EXT{band}{suffix}'.upper()
            uw_dec = _quantize_money(uw)
            ws_dec = _quantize_money(ws)
            rate_map[code] = (uw_dec, uw_dec, ws_dec)
    return rate_map


CANONICAL_RMA3_RATES = _build_canonical_rma3_rate_map()


def _resolve_target_scheme(identifier: str) -> Scheme:
    raw = (identifier or 'Pelo yo Kgomo').strip()
    if raw.isdigit():
        scheme = Scheme.objects.select_related('branch').filter(pk=int(raw)).first()
        if not scheme:
            raise CommandError(f'No scheme found with ID={raw}.')
        return scheme

    exact_matches = list(
        Scheme.objects.select_related('branch').filter(name__iexact=raw).order_by('id')
    )
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        listing = ', '.join(
            f'{s.pk}: {s.name} ({s.branch.name if s.branch_id else "No Branch"})'
            for s in exact_matches
        )
        raise CommandError(
            f'Multiple schemes matched "{raw}" exactly ({listing}). Re-run with --scheme <id>.'
        )

    for needle in (raw, 'pelo'):
        partial_matches = list(
            Scheme.objects.select_related('branch').filter(name__icontains=needle).order_by('id')
        )
        if len(partial_matches) == 1:
            return partial_matches[0]
        if len(partial_matches) > 1:
            listing = ', '.join(
                f'{s.pk}: {s.name} ({s.branch.name if s.branch_id else "No Branch"})'
                for s in partial_matches
            )
            raise CommandError(
                f'Multiple schemes matched "{needle}" ({listing}). Re-run with --scheme <id>.'
            )

    raise CommandError(f'No scheme found matching "{raw}".')


def _resolve_clientele_cost_rates(branch, template_code: str) -> tuple[Decimal, Decimal, Decimal]:
    """
    Resolve summed (underwriter_premium, binder_rate, wholesale_rate) for `template_code`
    (supporting '+' combo codes such as 'CNTSM1864R30K+CNTSM1864R10K').
    """
    parts = [p.strip().upper() for p in (template_code or '').split('+') if p.strip()]
    if not parts:
        raise CommandError(f'Empty template_code supplied: {template_code!r}')

    branch_tag = f'{getattr(branch, "name", "") or ""} {getattr(branch, "code", "") or ""}'.upper()
    is_tfsg = 'TFSG' in branch_tag

    tot_uw = Decimal('0.00')
    tot_binder = Decimal('0.00')
    tot_ws = Decimal('0.00')

    for part in parts:
        mp = None
        if branch is not None:
            mp = (
                Plan.objects.filter(
                    is_master_template=True,
                    underwriter__iexact='CLIENTELE',
                    template_code__iexact=part,
                )
                .filter(Q(master_branch=branch) | Q(scheme__branch=branch))
                .order_by('id')
                .first()
            )
        if mp is not None:
            uw = _quantize_money(mp.main_uw_premium)
            binder = _quantize_money(mp.effective_binder_rate)
            ws = _quantize_money(mp.effective_wholesale_rate)
        elif is_tfsg:
            rates = TFSG_CLIENTELE_RATES.get(part)
            if not rates:
                raise CommandError(f'Clientele rate not found for TFSG code "{part}".')
            uw, binder, ws = (_quantize_money(v) for v in rates)
        else:
            rates = LGGS_CLIENTELE_RATES.get(part)
            if not rates:
                raise CommandError(f'Clientele rate not found for LGGS code "{part}".')
            uw, ws = (_quantize_money(v) for v in rates)
            binder = uw

        tot_uw += uw
        tot_binder += binder
        tot_ws += ws

    return _quantize_money(tot_uw), _quantize_money(tot_binder), _quantize_money(tot_ws)


def _resolve_rma3_cost_rates(branch, template_code: str) -> tuple[Decimal, Decimal, Decimal]:
    """
    Resolve (underwriter_premium, binder_rate, wholesale_rate) for an RMA3 code.
    Checks the branch's RMA3 master template first, falling back to the canonical RMA3 map.
    """
    code = (template_code or '').strip().upper()
    if not code:
        raise CommandError(f'Empty RMA3 template_code supplied: {template_code!r}')

    if branch is not None:
        mp = (
            Plan.objects.filter(
                is_master_template=True,
                underwriter__iexact=RMA3_UNDERWRITER,
                template_code__iexact=code,
            )
            .filter(Q(master_branch=branch) | Q(scheme__branch=branch))
            .order_by('id')
            .first()
        )
        if mp is not None:
            return (
                _quantize_money(mp.main_uw_premium),
                _quantize_money(mp.effective_binder_rate),
                _quantize_money(mp.effective_wholesale_rate),
            )

    rates = CANONICAL_RMA3_RATES.get(code)
    if not rates:
        raise CommandError(f'RMA3 rate not found for code "{code}".')
    return rates


def _resolve_cost_rates(branch, underwriter: str, template_code: str) -> tuple[Decimal, Decimal, Decimal]:
    if (underwriter or '').strip().upper() == RMA3_UNDERWRITER:
        return _resolve_rma3_cost_rates(branch, template_code)
    return _resolve_clientele_cost_rates(branch, template_code)


def _sync_plan_member_tiers(plan: Plan, spec: BespokePlanSpec) -> None:
    """Sync Spouse / Child / Extended PlanMemberTier rows cleanly for a bespoke plan."""
    if spec.spouses_allowed > 0:
        existing_spouses = list(
            PlanMemberTier.objects.filter(plan=plan, user_type='Spouse').order_by('id')
        )
        if existing_spouses:
            sp_tier = existing_spouses[0]
            if len(existing_spouses) > 1:
                PlanMemberTier.objects.filter(
                    pk__in=[t.pk for t in existing_spouses[1:]]
                ).delete()
            sp_tier.age_from = 18
            sp_tier.age_to = 99
            sp_tier.cover = plan.main_cover
            sp_tier.underwriter_cover = plan.main_uw_cover
            sp_tier.underwriter_premium = Decimal('0.00')
            sp_tier.binder_rate = Decimal('0.00')
            sp_tier.wholesale_rate = Decimal('0.00')
            sp_tier.premium = Decimal('0.00')
            sp_tier.save()
        else:
            PlanMemberTier.objects.create(
                plan=plan,
                user_type='Spouse',
                age_from=18,
                age_to=99,
                cover=plan.main_cover,
                underwriter_cover=plan.main_uw_cover,
                underwriter_premium=Decimal('0.00'),
                binder_rate=Decimal('0.00'),
                wholesale_rate=Decimal('0.00'),
                premium=Decimal('0.00'),
            )
    else:
        PlanMemberTier.objects.filter(plan=plan, user_type='Spouse').delete()

    PlanMemberTier.objects.filter(plan=plan, user_type='Child').delete()
    if spec.children_allowed > 0:
        child_specs = build_statutory_child_tier_specs(plan.main_cover, plan.main_uw_cover)
        PlanMemberTier.objects.bulk_create([
            PlanMemberTier(
                plan=plan,
                user_type='Child',
                age_from=child_spec['age_from'],
                age_to=child_spec['age_to'],
                cover=child_spec['cover_decimal'],
                underwriter_cover=child_spec['uw_cover_decimal'],
                underwriter_premium=Decimal('0.00'),
                binder_rate=Decimal('0.00'),
                wholesale_rate=Decimal('0.00'),
                premium=Decimal('0.00'),
            )
            for child_spec in child_specs
        ])

    PlanMemberTier.objects.filter(plan=plan, user_type__in=('Extended', 'Extended Child')).delete()
    if spec.extended_allowed > 0:
        if spec.extended_included_in_main:
            PlanMemberTier.objects.create(
                plan=plan,
                user_type='Extended',
                age_from=0,
                age_to=99,
                cover=plan.main_cover,
                underwriter_cover=plan.main_uw_cover,
                underwriter_premium=Decimal('0.00'),
                binder_rate=Decimal('0.00'),
                wholesale_rate=Decimal('0.00'),
                premium=Decimal('0.00'),
            )
        elif spec.underwriter == RMA3_UNDERWRITER:
            ext_objs: list[PlanMemberTier] = []
            max_uw_cov = _quantize_money(plan.main_uw_cover)
            for age_from, age_to, _band, rows in RMA3_EXTENDED_ADDONS:
                user_type = 'Extended Child' if age_to <= 17 else 'Extended'
                for cov_amt, _label, _suffix, uw_prem, ws_prem in rows:
                    cov_dec = _quantize_money(Decimal(cov_amt))
                    if max_uw_cov > Decimal('0.00') and cov_dec > max_uw_cov:
                        continue
                    uw_dec = _quantize_money(uw_prem)
                    ws_dec = _quantize_money(ws_prem)
                    retail_ext = PELO_RMA3_EXT_TIER_RETAIL.get((age_from, age_to, cov_dec), ws_dec)
                    ext_objs.append(
                        PlanMemberTier(
                            plan=plan,
                            user_type=user_type,
                            age_from=age_from,
                            age_to=age_to,
                            cover=cov_dec,
                            underwriter_cover=cov_dec,
                            underwriter_premium=uw_dec,
                            binder_rate=uw_dec,
                            wholesale_rate=ws_dec,
                            premium=retail_ext,
                        )
                    )
            if ext_objs:
                PlanMemberTier.objects.bulk_create(ext_objs)


def _sync_standard_rma3_retail_prices(scheme: Scheme) -> tuple[int, int, int]:
    """
    Update ONLY retail prices (premium, main_premium) on Pelo yo Kgomo's standard
    RMA3 plans where name starts with 'RMA3 ', template_code matches, and main_cover
    equals the expected payout cover. Also aligns extended add-on PlanMemberTier retail
    premiums on those plans. Cost rates (UW/Binder/WS) are never modified.
    """
    std_updated = 0
    std_unchanged = 0
    tiers_updated = 0

    candidates = Plan.objects.filter(
        scheme=scheme,
        is_master_template=False,
        underwriter__iexact=RMA3_UNDERWRITER,
    ).exclude(plan_type_group=RMA3_GROUP).order_by('id')

    for plan in candidates:
        name = (plan.name or '').strip()
        if not name.upper().startswith('RMA3 '):
            continue
        code = (plan.template_code or '').strip().upper()
        spec = PELO_STANDARD_RMA3_RETAIL.get(code)
        if not spec:
            continue
        expected_cover, target_retail = spec
        if _quantize_money(plan.main_cover) != expected_cover:
            continue

        cur_prem = _quantize_money(plan.premium)
        cur_main_prem = _quantize_money(plan.main_premium)
        if cur_prem != target_retail or cur_main_prem != target_retail:
            plan.premium = target_retail
            plan.main_premium = target_retail
            plan.save(update_fields=['premium', 'main_premium'])
            std_updated += 1
        else:
            std_unchanged += 1

        for tier in PlanMemberTier.objects.filter(plan=plan, user_type__in=('Extended', 'Extended Child')):
            tier_key = (int(tier.age_from), int(tier.age_to), _quantize_money(tier.cover))
            target_tier_retail = PELO_RMA3_EXT_TIER_RETAIL.get(tier_key)
            if target_tier_retail is not None and _quantize_money(tier.premium) != target_tier_retail:
                tier.premium = target_tier_retail
                tier.save(update_fields=['premium'])
                tiers_updated += 1

    return std_updated, std_unchanged, tiers_updated


class Command(BaseCommand):
    help = (
        'Create or update all 75 bespoke Pelo yo Kgomo plans (30 Clientele + 45 RMA3) '
        'and update retail prices on Pelo yo Kgomo standard RMA3 plans ONLY.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            type=str,
            default='Pelo yo Kgomo',
            help='Target scheme name or numeric ID (default: Pelo yo Kgomo).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes to the database (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        scheme = _resolve_target_scheme(options['scheme'])
        apply = bool(options['apply'])
        mode = 'APPLY' if apply else 'DRY-RUN'
        branch_label = scheme.branch.name if scheme.branch_id else 'No Branch'

        self.stdout.write(
            self.style.NOTICE(
                f'=== Pelo yo Kgomo Bespoke Plans Import ({mode}) | '
                f'Scheme: {scheme.name} (id={scheme.pk}, branch={branch_label}) ==='
            )
        )

        def _execute():
            created_count = 0
            updated_count = 0
            processed_plans: list[Plan] = []
            below_wholesale_warnings: list[str] = []
            bespoke_names_lower = {spec.name.strip().lower() for spec in PELO_YO_KGOMO_BESPOKE_PLANS}

            for spec in PELO_YO_KGOMO_BESPOKE_PLANS:
                uw_prem, binder_rate, ws_rate = _resolve_cost_rates(
                    scheme.branch, spec.underwriter, spec.template_code
                )
                if spec.retail_rate < ws_rate:
                    below_wholesale_warnings.append(
                        f'  [BELOW WS] {spec.name} ({spec.template_code}): '
                        f'Retail R{spec.retail_rate:.2f} < Wholesale R{ws_rate:.2f} '
                        f'(UW R{uw_prem:.2f}, gap -R{ws_rate - spec.retail_rate:.2f})'
                    )

                dep_max_age = (
                    99
                    if (spec.spouses_allowed > 0 or spec.children_allowed > 0 or spec.extended_allowed > 0)
                    else 0
                )
                fields = {
                    'scheme': scheme,
                    'name': spec.name,
                    'plan_type_group': spec.plan_type_group,
                    'template_code': spec.template_code,
                    'underwriter': spec.underwriter,
                    'is_master_template': False,
                    'master_plan': None,
                    'master_branch': scheme.branch,
                    'catalog_scope': 'branch',
                    'is_wholesale': False,
                    'is_active': True,
                    'is_diy_visible': True,
                    'policy_type': 'cash',
                    'main_cover': spec.client_cover,
                    'main_uw_cover': spec.uw_cover,
                    'main_uw_premium': uw_prem,
                    'binder_rate': binder_rate,
                    'wholesale_rate': ws_rate,
                    'premium': spec.retail_rate,
                    'main_premium': spec.retail_rate,
                    'joining_fee': spec.joining_fee,
                    'min_age': spec.min_age,
                    'max_age': spec.max_age,
                    'main_age_from': spec.min_age,
                    'main_age_to': spec.max_age,
                    'dependent_min_age': 0,
                    'dependent_max_age': dep_max_age,
                    'max_members': spec.max_members,
                    'spouses_allowed': spec.spouses_allowed,
                    'children_allowed': spec.children_allowed,
                    'extended_allowed': spec.extended_allowed,
                    'total_extended_and_spouse_allowed': spec.total_extended_and_spouse_allowed,
                    'spouse_counts_as_extended': spec.spouse_counts_as_extended,
                    'waiting_period': spec.waiting_period,
                    'lapse_period': 2,
                }

                existing = (
                    Plan.objects.filter(
                        scheme=scheme,
                        is_master_template=False,
                        name__iexact=spec.name,
                    )
                    .order_by('id')
                    .first()
                )
                if existing is not None:
                    for key, value in fields.items():
                        setattr(existing, key, value)
                    existing.save()
                    plan_obj = existing
                    updated_count += 1
                else:
                    plan_obj = Plan.objects.create(**fields)
                    created_count += 1

                _sync_plan_member_tiers(plan_obj, spec)
                processed_plans.append(plan_obj)

            active_counts = {
                row['plan_id']: row['cnt']
                for row in Policy.objects.filter(scheme=scheme, status='active', plan__in=processed_plans)
                .values('plan_id')
                .annotate(cnt=Count('id'))
            }

            cnt_total = sum(1 for p in processed_plans if p.underwriter == 'CLIENTELE')
            rma_total = sum(1 for p in processed_plans if p.underwriter == RMA3_UNDERWRITER)
            self.stdout.write(
                f'Plans processed: created={created_count}, updated={updated_count}, '
                f'total={len(processed_plans)} (Clientele={cnt_total}, RMA3={rma_total})'
            )
            self.stdout.write(
                f'{"UW":<5} | {"CODE":<28} | {"PLAN NAME":<64} | {"CLIENT COV":>10} | {"UW COV":>10} | '
                f'{"UW":>7} | {"BINDER":>7} | {"WS":>7} | {"RETAIL":>7} | {"MARKUP":>8} | {"JF":>5} | {"WP":>2} | {"S/C/E":<8} | {"ACTIVE":>6}'
            )
            for p in processed_plans:
                uw_tag = 'RMA3' if p.underwriter == RMA3_UNDERWRITER else 'CNT'
                uw = _quantize_money(p.main_uw_premium)
                binder = _quantize_money(p.binder_rate)
                ws = _quantize_money(p.wholesale_rate)
                retail = _quantize_money(p.premium)
                jf = _quantize_money(p.joining_fee)
                markup = retail - ws
                act_cnt = active_counts.get(p.pk, 0)
                sce = f'{p.spouses_allowed}/{p.children_allowed}/{p.extended_allowed}'
                self.stdout.write(
                    f'{uw_tag:<5} | {p.template_code:<28} | {p.name:<64} | '
                    f'R{Decimal(p.main_cover or 0):>9.2f} | R{Decimal(p.main_uw_cover or 0):>9.2f} | '
                    f'R{uw:>6.2f} | R{binder:>6.2f} | R{ws:>6.2f} | R{retail:>6.2f} | R{markup:>7.2f} | '
                    f'R{jf:>4.0f} | {p.waiting_period:>2} | {sce:<8} | {act_cnt:>6}'
                )

            if below_wholesale_warnings:
                self.stdout.write(
                    self.style.WARNING(
                        f'\nWARNING: {len(below_wholesale_warnings)} plan(s) have Retail < Wholesale '
                        '(imported with exact screenshot codes & retail rates for review):'
                    )
                )
                for line in below_wholesale_warnings:
                    self.stdout.write(self.style.WARNING(line))

            std_updated, std_unchanged, tiers_updated = _sync_standard_rma3_retail_prices(scheme)
            self.stdout.write(
                f'Standard RMA3 retail updates: updated={std_updated}, unchanged={std_unchanged}, '
                f'tiers_updated={tiers_updated}, matched={std_updated + std_unchanged}/{len(PELO_STANDARD_RMA3_RETAIL)}'
            )

            other_active_plans = [
                p
                for p in Plan.objects.filter(scheme=scheme, is_master_template=False)
                .annotate(active_cnt=Count('policy', filter=Q(policy__status='active')))
                .filter(active_cnt__gt=0)
                .order_by('name', 'id')
                if (p.name or '').strip().lower() not in bespoke_names_lower
            ]
            if other_active_plans:
                self.stdout.write(
                    f'\nOther existing plans on "{scheme.name}" with active policies ({len(other_active_plans)}):'
                )
                for op in other_active_plans:
                    self.stdout.write(
                        f'  id={op.pk:<5} | {op.template_code or "-":<28} | {op.name:<50} | '
                        f'active={op.active_cnt} | Retail R{_quantize_money(op.premium)}'
                    )

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(
                self.style.SUCCESS(
                    f'\nAPPLIED: {len(PELO_YO_KGOMO_BESPOKE_PLANS)} bespoke plans '
                    f'imported ONLY into "{scheme.name}".'
                )
            )
        else:
            with transaction.atomic():
                _execute()
                transaction.set_rollback(True)
            self.stdout.write(
                self.style.WARNING(
                    '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
                )
            )
