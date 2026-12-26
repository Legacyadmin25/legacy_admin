"""
Match all active Agape policies from the HOA - AGAPE BOOK UIS report to Agape's
23 Old Mutual (OMCNT) plans, and split the 4 active extended members into separate
linked OMCNT Single Member policies.

Usage:
  python manage.py match_agape_old_mutual_policies            # dry-run (rolls back)
  python manage.py match_agape_old_mutual_policies --apply    # persist to DB
  python manage.py match_agape_old_mutual_policies --scheme 16 --apply
"""

from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from members.models import Dependent, Member, Policy
from members.services_policy_pricing import build_statutory_child_tier_specs
from schemes.management.commands.import_agape_old_mutual_plans import _resolve_target_scheme
from schemes.models import Plan


def _derive_sa_id_dob(raw_id):
    """Return (id13, dob) from a valid (possibly zero-stripped) SA ID, else (None, None)."""
    digits = ''.join(ch for ch in str(raw_id or '') if ch.isdigit())
    if not (10 <= len(digits) <= 13):
        return (None, None)
    id13 = digits.zfill(13)

    # SA ID Luhn checksum
    total = 0
    for i, ch in enumerate(reversed(id13)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    if total % 10 != 0:
        return (None, None)

    yy, mm, dd = int(id13[0:2]), int(id13[2:4]), int(id13[4:6])
    today = date.today()
    year = (2000 + yy) if yy <= (today.year % 100) else (1900 + yy)
    try:
        dob = date(year, mm, dd)
    except ValueError:
        return (None, None)
    if dob > today:
        try:
            dob = date(1900 + yy, mm, dd)
        except ValueError:
            return (None, None)
    return (id13, dob)


# All R10 000 UIS plans are upgraded to R15 000 Agape OMCNT plans as requested.
UIS_TO_OMCNT_PLAN = {
    'Member Only (18-64) 10000': 'OMCNT SINGLE MEMBER - (18 - 64) - R15 000',
    'Member Only (18-64) 15000': 'OMCNT SINGLE MEMBER - (18 - 64) - R15 000',
    'Member Only (18-64) 20000': 'OMCNT SINGLE MEMBER - (18 - 64) - R20 000',
    'Member Only (18-64) 30000': 'OMCNT SINGLE MEMBER - (18 - 64) - R30 000',
    'Member Only (65-74) 15000': 'OMCNT SINGLE MEMBER - (65 - 74) - R15 000',
    'Member and Child (18-64) 10000': 'OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R15 000',
    'Member and Child (18-64) 15000': 'OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R15 000',
    'Member and Child (18-64) 20000': 'OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R20 000',
    'Member and Child (18-64) 30000': 'OMCNT MEMBER + CHILDREN PLAN - (18 - 64) - R30 000',
    'Member and Child (65-74) 15000': 'OMCNT MEMBER + CHILDREN PLAN - (65 - 74) - R15 000',
    'Member and Spouse (18-64) 10000': 'OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R15 000',
    'Member and Spouse (18-64) 15000': 'OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R15 000',
    'Member and Spouse (18-64) 20000': 'OMCNT MEMBER + SPOUSE PLAN - (18 - 64) - R20 000',
    'Member and Spouse (65-74) 15000': 'OMCNT MEMBER + SPOUSE PLAN - (65 - 74) - R15 000',
    'Family (18-64) 10000': 'OMCNT FAMILY PLAN - (18 - 64) - R15 000',
    'Family (18-64) 15000': 'OMCNT FAMILY PLAN - (18 - 64) - R15 000',
    'Family (18-64) 20000': 'OMCNT FAMILY PLAN - (18 - 64) - R20 000',
    'Family (18-64) 30000': 'OMCNT FAMILY PLAN - (18 - 64) - R30 000',
}

# 276 active main-member policies from HOA - AGAPE BOOK + ABS00052 (Mariana Ghal re-added)
# with confirmed overrides for ABS00073 (Margaret Fourie) & ABS000092 (Phillipa Moses).
AGAPE_POLICY_PLAN_MAP = {
    'ABS000003': 'Member and Child (18-64) 15000',
    'ABS000017': 'Member Only (18-64) 15000',
    'ABS000018': 'Member Only (18-64) 10000',
    'ABS000019': 'Family (18-64) 15000',
    'ABS000020': 'Member Only (18-64) 15000',
    'ABS000021': 'Member Only (18-64) 15000',
    'ABS000022': 'Member and Child (18-64) 15000',
    'ABS000023': 'Member and Child (18-64) 15000',
    'ABS000024': 'Member Only (18-64) 15000',
    'ABS000025': 'Family (18-64) 15000',
    'ABS000026': 'Member Only (18-64) 15000',
    'ABS000027': 'Member Only (18-64) 15000',
    'ABS000029': 'Member Only (18-64) 15000',
    'ABS000030': 'Member Only (18-64) 15000',
    'ABS000033': 'Family (18-64) 15000',
    'ABS000035': 'Member Only (18-64) 15000',
    'ABS000036': 'Member and Spouse (18-64) 20000',
    'ABS000039': 'Family (18-64) 10000',
    'ABS000040': 'Member Only (18-64) 15000',
    'ABS000041': 'Member Only (18-64) 15000',
    'ABS000042': 'Member Only (18-64) 15000',
    'ABS000043': 'Member Only (18-64) 15000',
    'ABS000047': 'Member and Spouse (18-64) 10000',
    'ABS000048': 'Family (18-64) 10000',
    'ABS000049': 'Member Only (18-64) 10000',
    'ABS000050': 'Member and Child (18-64) 15000',
    'ABS000051': 'Member and Spouse (18-64) 20000',
    'ABS000052': 'Family (18-64) 15000',
    'ABS000053': 'Member and Child (18-64) 15000',
    'ABS000054': 'Member Only (18-64) 10000',
    'ABS000055': 'Member Only (18-64) 10000',
    'ABS000056': 'Member Only (18-64) 10000',
    'ABS000058': 'Member and Child (18-64) 20000',
    'ABS000064': 'Member Only (18-64) 15000',
    'ABS000065': 'Member and Spouse (18-64) 15000',
    'ABS000066': 'Family (18-64) 20000',
    'ABS000067': 'Member Only (18-64) 30000',
    'ABS000068': 'Member and Child (18-64) 30000',
    'ABS000069': 'Member Only (18-64) 30000',
    'ABS000070': 'Family (18-64) 30000',
    'ABS000073': 'Member Only (18-64) 20000',
    'ABS000074': 'Member and Spouse (18-64) 15000',
    'ABS000075': 'Member Only (18-64) 15000',
    'ABS000076': 'Member Only (18-64) 15000',
    'ABS000077': 'Family (18-64) 15000',
    'ABS000078': 'Member Only (18-64) 15000',
    'ABS000079': 'Family (18-64) 15000',
    'ABS000081': 'Member and Spouse (18-64) 15000',
    'ABS000083': 'Member and Child (18-64) 15000',
    'ABS000084': 'Member and Child (18-64) 15000',
    'ABS000085': 'Member Only (18-64) 15000',
    'ABS000086': 'Member and Child (18-64) 15000',
    'ABS000088': 'Family (18-64) 15000',
    'ABS000089': 'Family (18-64) 20000',
    'ABS000090': 'Family (18-64) 15000',
    'ABS000092': 'Member and Child (18-64) 10000',
    'ABS000093': 'Member and Child (18-64) 15000',
    'ABS000095': 'Member Only (18-64) 15000',
    'ABS000096': 'Member Only (18-64) 20000',
    'ABS000097': 'Member Only (18-64) 10000',
    'ABS000098': 'Family (18-64) 15000',
    'ABS000099': 'Family (18-64) 15000',
    'ABS0001': 'Member Only (18-64) 15000',
    'ABS00010': 'Member Only (18-64) 15000',
    'ABS000101': 'Member and Child (18-64) 15000',
    'ABS000102': 'Member and Child (18-64) 15000',
    'ABS000103': 'Member Only (18-64) 15000',
    'ABS000104': 'Member Only (18-64) 15000',
    'ABS000105': 'Family (18-64) 10000',
    'ABS000106': 'Member and Child (18-64) 15000',
    'ABS000107': 'Member and Child (18-64) 15000',
    'ABS000108': 'Member Only (18-64) 15000',
    'ABS000109': 'Member and Child (18-64) 10000',
    'ABS00011': 'Family (18-64) 15000',
    'ABS000110': 'Member Only (18-64) 15000',
    'ABS000111': 'Member Only (18-64) 15000',
    'ABS00012': 'Member Only (18-64) 10000',
    'ABS00014': 'Member and Child (18-64) 15000',
    'ABS00015': 'Family (18-64) 15000',
    'ABS00016': 'Member Only (18-64) 15000',
    'ABS00017': 'Member Only (18-64) 10000',
    'ABS00019': 'Member Only (18-64) 10000',
    'ABS0002': 'Member Only (18-64) 15000',
    'ABS00020': 'Member Only (18-64) 10000',
    'ABS00021': 'Member and Child (18-64) 10000',
    'ABS00022': 'Family (18-64) 15000',
    'ABS00024': 'Member Only (18-64) 15000',
    'ABS00025': 'Member Only (18-64) 15000',
    'ABS00028': 'Family (18-64) 10000',
    'ABS00029': 'Family (18-64) 15000',
    'ABS00030': 'Member Only (18-64) 10000',
    'ABS00032': 'Family (18-64) 15000',
    'ABS00034': 'Member and Spouse (18-64) 15000',
    'ABS00036': 'Member and Child (18-64) 10000',
    'ABS00037': 'Member and Spouse (18-64) 15000',
    'ABS00038': 'Member and Child (18-64) 10000',
    'ABS00039': 'Member and Spouse (18-64) 10000',
    'ABS0004': 'Family (18-64) 15000',
    'ABS00040': 'Member Only (18-64) 15000',
    'ABS00041': 'Member and Child (18-64) 20000',
    'ABS00043': 'Member Only (18-64) 10000',
    'ABS00044': 'Member Only (18-64) 10000',
    'ABS00045': 'Family (18-64) 15000',
    'ABS00049': 'Member Only (18-64) 15000',
    'ABS0005': 'Member Only (18-64) 15000',
    'ABS00050': 'Member Only (18-64) 15000',
    'ABS00051': 'Member Only (18-64) 15000',
    'ABS00052': 'Member and Child (18-64) 10000',
    'ABS00054': 'Member and Child (18-64) 10000',
    'ABS00055': 'Member Only (18-64) 10000',
    'ABS00057': 'Member Only (18-64) 10000',
    'ABS00058': 'Member and Child (18-64) 10000',
    'ABS00059': 'Family (18-64) 10000',
    'ABS00064': 'Member and Child (18-64) 10000',
    'ABS00066': 'Member Only (18-64) 15000',
    'ABS00067': 'Member Only (18-64) 10000',
    'ABS00068': 'Member Only (18-64) 15000',
    'ABS00069': 'Member Only (18-64) 10000',
    'ABS0007': 'Member and Child (18-64) 15000',
    'ABS00071': 'Member and Child (18-64) 10000',
    'ABS00073': 'Member Only (18-64) 15000',
    'ABS00075': 'Family (18-64) 10000',
    'ABS00076': 'Member and Spouse (65-74) 15000',
    'ABS0008': 'Member Only (18-64) 15000',
    'ABS00083': 'Member Only (18-64) 10000',
    'ABS00084': 'Member and Spouse (18-64) 15000',
    'ABS00086': 'Member Only (18-64) 10000',
    'ABS00087': 'Member and Spouse (18-64) 10000',
    'ABS00089': 'Member Only (18-64) 10000',
    'ABS0009': 'Member and Child (18-64) 15000',
    'ABS00090': 'Member and Child (18-64) 15000',
    'ABS00092': 'Member and Child (18-64) 15000',
    'ABS00093': 'Family (18-64) 10000',
    'ABS00098': 'Member Only (18-64) 15000',
    'ABS00099': 'Member and Child (18-64) 10000',
    'ABS00101': 'Member Only (18-64) 10000',
    'ABS00103': 'Member Only (18-64) 15000',
    'ABS00104': 'Member and Child (18-64) 10000',
    'ABS00107': 'Member Only (18-64) 10000',
    'ABS00108': 'Family (18-64) 10000',
    'ABS00112': 'Member Only (18-64) 15000',
    'ABS00114': 'Family (18-64) 15000',
    'ABS00117': 'Family (18-64) 15000',
    'ABS00121': 'Member and Child (18-64) 10000',
    'ABS00122': 'Member and Spouse (18-64) 10000',
    'ABS00125': 'Member and Child (18-64) 10000',
    'ABS00128': 'Member Only (18-64) 15000',
    'ABS00134': 'Family (18-64) 10000',
    'ABS00135': 'Family (18-64) 10000',
    'ABS00139': 'Member Only (18-64) 15000',
    'ABS00140': 'Member Only (18-64) 10000',
    'ABS00141': 'Member and Child (18-64) 10000',
    'ABS00143': 'Member Only (18-64) 10000',
    'ABS00149': 'Family (18-64) 15000',
    'ABS00151': 'Member Only (18-64) 15000',
    'ABS00152': 'Member and Child (18-64) 10000',
    'ABS00154': 'Member Only (18-64) 10000',
    'ABS00155': 'Member and Spouse (18-64) 15000',
    'ABS00157': 'Member and Child (18-64) 10000',
    'ABS00159': 'Member Only (18-64) 15000',
    'ABS00160': 'Member and Spouse (18-64) 10000',
    'ABS00162': 'Member and Spouse (18-64) 15000',
    'ABS00164': 'Family (18-64) 10000',
    'ABS00168': 'Member Only (18-64) 15000',
    'ABS00170': 'Member Only (18-64) 15000',
    'ABS00171': 'Member and Spouse (18-64) 10000',
    'ABS00173': 'Member Only (18-64) 15000',
    'ABS00174': 'Member Only (18-64) 15000',
    'ABS00175': 'Family (18-64) 15000',
    'ABS00179': 'Member and Child (18-64) 10000',
    'ABS00181': 'Family (18-64) 10000',
    'ABS00182': 'Member and Child (18-64) 10000',
    'ABS00185': 'Member and Child (18-64) 20000',
    'ABS00188': 'Member Only (18-64) 15000',
    'ABS00189': 'Member Only (18-64) 15000',
    'ABS00190': 'Member Only (18-64) 10000',
    'ABS00191': 'Member Only (18-64) 15000',
    'ABS00192': 'Member Only (18-64) 10000',
    'ABS00193': 'Member and Child (18-64) 10000',
    'ABS00194': 'Member Only (18-64) 20000',
    'ABS00195': 'Member Only (65-74) 15000',
    'ABS00198': 'Member Only (18-64) 15000',
    'ABS00199': 'Member Only (18-64) 15000',
    'ABS00200': 'Family (18-64) 10000',
    'ABS00203': 'Member and Child (18-64) 10000',
    'ABS00207': 'Member and Child (18-64) 15000',
    'ABS00210': 'Member Only (18-64) 15000',
    'ABS00212': 'Family (18-64) 10000',
    'ABS00217': 'Family (18-64) 15000',
    'ABS00222': 'Member Only (18-64) 15000',
    'ABS00223': 'Member and Child (18-64) 10000',
    'ABS00225': 'Member and Child (18-64) 15000',
    'ABS00227': 'Member and Spouse (18-64) 15000',
    'ABS00228': 'Member Only (18-64) 10000',
    'ABS00230': 'Family (18-64) 10000',
    'ABS00233': 'Member Only (18-64) 10000',
    'ABS00234': 'Member Only (18-64) 10000',
    'ABS00235': 'Member and Spouse (18-64) 15000',
    'ABS00237': 'Member and Child (18-64) 10000',
    'ABS00239': 'Member Only (18-64) 15000',
    'ABS00240': 'Member Only (18-64) 15000',
    'ABS00242': 'Member and Spouse (18-64) 15000',
    'ABS00244': 'Family (18-64) 10000',
    'ABS00252': 'Member and Child (18-64) 15000',
    'ABS00256': 'Family (18-64) 15000',
    'ABS00258': 'Family (18-64) 15000',
    'ABS00259': 'Member Only (18-64) 10000',
    'ABS00260': 'Member Only (18-64) 15000',
    'ABS00261': 'Member Only (18-64) 10000',
    'ABS00262': 'Member Only (18-64) 10000',
    'ABS00263': 'Member Only (18-64) 10000',
    'ABS00264': 'Family (18-64) 10000',
    'ABS00267': 'Member Only (18-64) 15000',
    'ABS00268': 'Member Only (18-64) 10000',
    'ABS00270': 'Member Only (18-64) 10000',
    'ABS00271': 'Member and Child (18-64) 10000',
    'ABS00273': 'Family (18-64) 15000',
    'ABS00276': 'Member and Child (18-64) 15000',
    'ABS00280': 'Member and Spouse (18-64) 15000',
    'ABS00282': 'Member Only (18-64) 10000',
    'ABS00285': 'Member and Child (18-64) 10000',
    'ABS00288': 'Member Only (18-64) 10000',
    'ABS1080': 'Member and Spouse (18-64) 15000',
    'ABS1167': 'Member Only (18-64) 10000',
    'ABS1379': 'Member and Child (18-64) 15000',
    'ABS1381': 'Member Only (18-64) 10000',
    'ABS1382': 'Member Only (18-64) 10000',
    'ABS1383': 'Member and Child (18-64) 10000',
    'ABS1385': 'Member and Spouse (18-64) 15000',
    'ABS1386': 'Member Only (18-64) 15000',
    'ABS1389': 'Member Only (18-64) 10000',
    'ABS1390': 'Member and Spouse (18-64) 15000',
    'ABS1392': 'Member and Child (18-64) 10000',
    'ABS1393': 'Member Only (18-64) 10000',
    'ABS1395': 'Member and Spouse (18-64) 20000',
    'ABS1396': 'Family (18-64) 15000',
    'ABS1397': 'Member Only (18-64) 15000',
    'ABS1399': 'Member Only (18-64) 30000',
    'ABS1400': 'Member Only (18-64) 30000',
    'ABS1401': 'Member Only (18-64) 30000',
    'ABS1402': 'Member Only (18-64) 15000',
    'ABS1403': 'Member Only (18-64) 15000',
    'ABS1404': 'Member Only (18-64) 10000',
    'ABS1405': 'Member and Child (18-64) 10000',
    'ABS1406': 'Member Only (18-64) 10000',
    'ABS1407': 'Member and Child (18-64) 15000',
    'ABS1408': 'Member Only (18-64) 15000',
    'ABS1409': 'Member Only (18-64) 15000',
    'ABS1410': 'Member Only (18-64) 15000',
    'ABS1412': 'Member and Child (18-64) 15000',
    'ABS1414': 'Member Only (18-64) 15000',
    'ABS1416': 'Member Only (65-74) 15000',
    'ABS1417': 'Member and Child (18-64) 15000',
    'ABS1419': 'Member Only (18-64) 15000',
    'ABS1421': 'Member Only (18-64) 15000',
    'ABS1426': 'Member Only (18-64) 15000',
    'ABS1427': 'Member Only (18-64) 10000',
    'ABS1428': 'Member and Child (18-64) 15000',
    'ABS1429': 'Member and Child (18-64) 15000',
    'ABS1430': 'Member Only (18-64) 15000',
    'ABS1618': 'Member Only (18-64) 15000',
    'AGA00093': 'Member Only (18-64) 10000',
    'AGA00165': 'Member Only (18-64) 10000',
    'AGA00169': 'Family (18-64) 15000',
    'AGA00181': 'Member Only (18-64) 10000',
    'AGA00191': 'Member Only (18-64) 10000',
    'AGA00192': 'Member Only (65-74) 15000',
    'TFH1440': 'Member Only (18-64) 20000',
    'TFH1441': 'Member Only (18-64) 20000',
    'TFH1442': 'Member and Child (18-64) 20000',
    'TFH1443': 'Member and Child (18-64) 15000',
    'TFH1444': 'Member and Child (18-64) 20000',
    'TFH1445': 'Member Only (18-64) 20000',
    'TFH1446': 'Member Only (18-64) 20000',
    'TFH1447': 'Member Only (18-64) 20000',
    'TFH1448': 'Member Only (18-64) 20000',
    'TFH1449': 'Member and Spouse (18-64) 20000',
}

# 4 active Extended members from HOA - AGAPE BOOK split into separate linked OMCNT policies.
AGAPE_EXTENDED_SPLITS = [
    {
        'parent_no': 'ABS1389',
        'new_policy_number': 'ABS1389-1',
        'first_name': 'Salome',
        'last_name': 'Constable',
        'id_number': '5706300136089',
        'alt_id_numbers': ('5706300136089',),
        'dob': date(1957, 6, 30),
        'gender': 'Female',
        'phone': '0823543036',
        'address': '24 Berg St',
        'postal': '7234',
        'plan_name': 'OMCNT SINGLE MEMBER - (65 - 74) - R15 000',
        'inception': date(2026, 8, 1),
        'cover_date': date(2027, 2, 1),
    },
    {
        'parent_no': 'ABS1400',
        'new_policy_number': 'ABS1400-1',
        'first_name': 'Allister Andre',
        'last_name': 'Neelse',
        'id_number': '8301125174080',
        'alt_id_numbers': ('8301125174080',),
        'dob': date(1983, 1, 12),
        'gender': 'Male',
        'phone': '0764535485',
        'address': '2906 Madiba Laan',
        'postal': '7234',
        'plan_name': 'OMCNT SINGLE MEMBER - (18 - 64) - R30 000',
        'inception': date(2026, 8, 1),
        'cover_date': date(2027, 2, 1),
    },
    {
        'parent_no': 'ABS1407',
        'new_policy_number': 'ABS1407-1',
        'first_name': 'Ismail',
        'last_name': 'Edson',
        'id_number': '8811115178081',
        'alt_id_numbers': ('8811115178081',),
        'dob': date(1988, 11, 11),
        'gender': 'Male',
        'phone': '0686846279',
        'address': '34 Aster Laan',
        'postal': '7233',
        'plan_name': 'OMCNT SINGLE MEMBER - (18 - 64) - R15 000',
        'inception': date(2026, 8, 1),
        'cover_date': date(2027, 2, 1),
    },
    {
        'parent_no': 'ABS1407',
        'new_policy_number': 'ABS1407-2',
        'first_name': 'Keanan Quinton',
        'last_name': 'Davids',
        'id_number': '0609096296080',
        'alt_id_numbers': ('0609096296080', '609096296080'),
        'dob': date(2006, 9, 9),
        'gender': 'Male',
        'phone': '0686846279',
        'address': '34 Aster Laan',
        'postal': '7233',
        'plan_name': 'OMCNT SINGLE MEMBER - (18 - 64) - R15 000',
        'inception': date(2026, 8, 1),
        'cover_date': date(2027, 2, 1),
    },
]


class Command(BaseCommand):
    help = 'Match active Agape policies to OMCNT plans and split active extended members into separate policies.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            type=str,
            default='Agape',
            help='Target scheme name or numeric ID (default: Agape).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist updates to the database (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        scheme = _resolve_target_scheme(options['scheme'])
        apply = bool(options['apply'])
        mode = 'APPLY' if apply else 'DRY-RUN'
        branch_label = scheme.branch.name if scheme.branch_id else 'No Branch'

        self.stdout.write(
            self.style.NOTICE(
                f'=== Match Agape Policies to OMCNT ({mode}) | '
                f'Scheme: {scheme.name} (id={scheme.pk}, branch={branch_label}) ==='
            )
        )

        omcnt_by_name = {
            (p.name or '').strip(): p
            for p in Plan.objects.filter(
                scheme=scheme,
                is_master_template=False,
                name__startswith='OMCNT ',
            )
        }
        required_names = sorted(
            set(UIS_TO_OMCNT_PLAN.values()) | {s['plan_name'] for s in AGAPE_EXTENDED_SPLITS}
        )
        missing_plans = [n for n in required_names if n not in omcnt_by_name]
        if missing_plans:
            raise CommandError(
                'Missing OMCNT plan(s) on Agape: '
                + ', '.join(missing_plans)
                + '. Run "python manage.py import_agape_old_mutual_plans --apply" first.'
            )

        def _execute():
            updated = 0
            already_ok = 0
            dep_covers_updated = 0
            dep_prems_zeroed = 0
            dobs_fixed = 0
            ids_padded = 0
            missing_pols = []
            plan_counts = {}

            # Repair placeholder (<=1905) / missing DOBs and zero-stripped SA IDs across ALL Agape policies
            seen_member_ids = set()
            for mem in (
                Member.objects.filter(policies__scheme=scheme)
                .distinct()
            ):
                if mem.pk in seen_member_ids:
                    continue
                seen_member_ids.add(mem.pk)
                member_updates = {}
                raw_mem_id = (mem.id_number or '').strip()
                id13, dob = _derive_sa_id_dob(raw_mem_id)
                if dob and (mem.date_of_birth is None or mem.date_of_birth.year <= 1905):
                    member_updates['date_of_birth'] = dob
                    dobs_fixed += 1
                if id13 and raw_mem_id.isdigit() and len(raw_mem_id) < 13:
                    member_updates['id_number'] = id13
                    ids_padded += 1

                raw_sp_id = (mem.spouse_id_number or '').strip()
                sp_id13, sp_dob = _derive_sa_id_dob(raw_sp_id)
                if sp_dob and (mem.spouse_date_of_birth is None or mem.spouse_date_of_birth.year <= 1905):
                    member_updates['spouse_date_of_birth'] = sp_dob
                    dobs_fixed += 1
                if sp_id13 and raw_sp_id.isdigit() and len(raw_sp_id) < 13:
                    member_updates['spouse_id_number'] = sp_id13
                    ids_padded += 1

                if member_updates:
                    Member.objects.filter(pk=mem.pk).update(**member_updates)

            for dep in Dependent.objects.filter(policy__scheme=scheme):
                raw_dep_id = (dep.id_number or '').strip()
                dep_id13, dep_dob = _derive_sa_id_dob(raw_dep_id)
                dep_updates = {}
                if dep_dob and (dep.date_of_birth is None or dep.date_of_birth.year <= 1905):
                    dep_updates['date_of_birth'] = dep_dob
                    dobs_fixed += 1
                if dep_id13 and raw_dep_id.isdigit() and len(raw_dep_id) < 13:
                    dep_updates['id_number'] = dep_id13
                    ids_padded += 1
                if dep_updates:
                    Dependent.objects.filter(pk=dep.pk).update(**dep_updates)

            for pol_no, uis_plan in sorted(AGAPE_POLICY_PLAN_MAP.items()):
                omcnt_name = UIS_TO_OMCNT_PLAN[uis_plan]
                target_plan = omcnt_by_name[omcnt_name]
                target_cover = Decimal(target_plan.main_cover or 0).quantize(Decimal('0.01'))
                target_prem = Decimal(
                    target_plan.main_premium or target_plan.premium or target_plan.wholesale_rate or 0
                ).quantize(Decimal('0.01'))

                pol = (
                    Policy.objects.select_related('plan', 'member')
                    .filter(scheme=scheme)
                    .filter(Q(policy_number__iexact=pol_no) | Q(membership_number__iexact=pol_no))
                    .first()
                )
                if not pol:
                    missing_pols.append(pol_no)
                    continue

                cur_cover = Decimal(pol.cover_amount or 0).quantize(Decimal('0.01'))
                cur_prem = Decimal(pol.premium_amount or 0).quantize(Decimal('0.01'))
                if pol.plan_id == target_plan.pk and cur_cover == target_cover and cur_prem == target_prem:
                    already_ok += 1
                else:
                    pol.plan = target_plan
                    pol.cover_amount = target_cover
                    pol.premium_amount = target_prem
                    pol.save(update_fields=['plan', 'cover_amount', 'premium_amount'])
                    updated += 1
                    plan_counts[omcnt_name] = plan_counts.get(omcnt_name, 0) + 1

                # Normalize 'A Spouse' -> 'Spouse' and zero out stale premiums on included Spouse / Child dependents
                Dependent.objects.filter(policy=pol, relationship__iexact='A Spouse').update(relationship='Spouse')
                dep_prems_zeroed += (
                    Dependent.objects.filter(policy=pol)
                    .filter(
                        Q(relationship__icontains='spouse')
                        | Q(relationship__icontains='partner')
                        | Q(relationship__icontains='wife')
                        | Q(relationship__icontains='husband')
                        | (Q(relationship__icontains='child') & ~Q(relationship__icontains='extended'))
                    )
                    .exclude(premium_amount=Decimal('0.00'))
                    .update(premium_amount=Decimal('0.00'))
                )

                # Rescale Spouse & Child dependent covers for policies upgraded from R10k -> R15k
                if uis_plan.endswith('10000'):
                    child_specs = build_statutory_child_tier_specs(target_cover)
                    for dep in pol.dependents.all():
                        rel_low = (dep.relationship or '').strip().lower()
                        new_dep_cov = None
                        if rel_low == 'spouse':
                            new_dep_cov = target_cover
                        elif rel_low == 'child':
                            age = dep.age if dep.age is not None else 14
                            matched_spec = next(
                                (s for s in child_specs if s['age_from'] <= age <= s['age_to']),
                                None,
                            )
                            new_dep_cov = (
                                matched_spec['cover_decimal']
                                if matched_spec
                                else target_cover
                            ).quantize(Decimal('0.01'))
                        if new_dep_cov is not None:
                            cur_dep_cov = Decimal(dep.cover_amount or 0).quantize(Decimal('0.01'))
                            if cur_dep_cov != new_dep_cov:
                                Dependent.objects.filter(pk=dep.pk).update(cover_amount=new_dep_cov)
                                dep_covers_updated += 1

            ext_created = 0
            ext_updated = 0
            ext_deps_removed = 0
            ext_details = []

            for spec in AGAPE_EXTENDED_SPLITS:
                target_plan = omcnt_by_name[spec['plan_name']]
                target_cover = Decimal(target_plan.main_cover or 0).quantize(Decimal('0.01'))
                target_prem = Decimal(
                    target_plan.main_premium or target_plan.premium or target_plan.wholesale_rate or 0
                ).quantize(Decimal('0.01'))

                parent_pol = (
                    Policy.objects.filter(scheme=scheme)
                    .filter(
                        Q(policy_number__iexact=spec['parent_no'])
                        | Q(membership_number__iexact=spec['parent_no'])
                    )
                    .first()
                )

                existing_pol = (
                    Policy.objects.filter(scheme=scheme)
                    .filter(
                        Q(policy_number__iexact=spec['new_policy_number'])
                        | Q(membership_number__iexact=spec['new_policy_number'])
                    )
                    .first()
                )
                if existing_pol:
                    existing_pol.plan = target_plan
                    existing_pol.cover_amount = target_cover
                    existing_pol.premium_amount = target_prem
                    existing_pol.parent_policy = parent_pol
                    existing_pol.base_policy_number = spec['parent_no']
                    existing_pol.save(update_fields=[
                        'plan', 'cover_amount', 'premium_amount', 'parent_policy', 'base_policy_number',
                    ])
                    ext_updated += 1
                    ext_details.append(
                        f"  [UPDATED] {spec['new_policy_number']} ({spec['first_name']} {spec['last_name']}) "
                        f"-> {target_plan.name} (R{target_prem})"
                    )
                else:
                    member = (
                        Member.objects.filter(
                            first_name__iexact=spec['first_name'],
                            last_name__iexact=spec['last_name'],
                        )
                        .order_by('-id')
                        .first()
                    )
                    if not member:
                        member = Member.objects.create(
                            first_name=spec['first_name'],
                            last_name=spec['last_name'],
                            id_number=spec['id_number'],
                            date_of_birth=spec['dob'],
                            gender=spec['gender'],
                            phone_number=spec['phone'],
                            physical_address_line_1=spec['address'],
                            physical_address_postal_code=spec['postal'],
                        )

                    new_pol = Policy.objects.create(
                        member=member,
                        scheme=scheme,
                        plan=target_plan,
                        policy_number=spec['new_policy_number'],
                        membership_number=spec['new_policy_number'],
                        unique_policy_number=spec['new_policy_number'],
                        base_policy_number=spec['parent_no'],
                        parent_policy=parent_pol,
                        member_branch=(parent_pol.member_branch if parent_pol else ''),
                        inception_date=spec['inception'],
                        start_date=spec['inception'],
                        cover_date=spec['cover_date'],
                        status='active',
                        is_complete=True,
                        payment_method=(
                            parent_pol.payment_method
                            if parent_pol and parent_pol.payment_method
                            else 'EFT'
                        ),
                        cover_amount=target_cover,
                        premium_amount=target_prem,
                    )
                    ext_created += 1
                    ext_details.append(
                        f"  [CREATED] id={new_pol.pk} {spec['new_policy_number']} ({member.full_name}) "
                        f"-> {target_plan.name} (R{target_prem}) | "
                        f"parent={parent_pol.policy_number if parent_pol else 'None'}"
                    )

                if parent_pol:
                    dep_ids = [
                        d.pk
                        for d in parent_pol.dependents.all()
                        if (
                            (d.first_name or '').strip().lower() == spec['first_name'].lower()
                            and (d.last_name or '').strip().lower() == spec['last_name'].lower()
                        )
                        or (d.id_number or '').replace(' ', '') in spec['alt_id_numbers']
                    ]
                    if dep_ids:
                        removed, _ = Dependent.objects.filter(pk__in=dep_ids).delete()
                        ext_deps_removed += removed

            remaining_non_omcnt = list(
                Policy.objects.filter(scheme=scheme, status='active')
                .exclude(plan__name__startswith='OMCNT ')
                .order_by('policy_number')
                .values_list('policy_number', flat=True)
            )
            remaining_ext_deps = list(
                Dependent.objects.select_related('policy')
                .filter(
                    policy__scheme=scheme,
                    policy__status='active',
                    relationship__icontains='extended',
                )
                .values_list('policy__policy_number', 'first_name', 'last_name')
            )

            self.stdout.write(
                f'Policy matching: updated={updated}, already_ok={already_ok}, '
                f'missing_in_db={len(missing_pols)}, dep_covers_updated={dep_covers_updated}, '
                f'dep_prems_zeroed={dep_prems_zeroed}, dobs_fixed={dobs_fixed}, ids_padded={ids_padded}'
            )
            if plan_counts:
                self.stdout.write('Updated breakdown:')
                for pname, cnt in sorted(plan_counts.items()):
                    self.stdout.write(f'  {cnt:3d} x {pname}')
            if missing_pols:
                self.stdout.write(
                    f'Missing policy numbers ({len(missing_pols)}): {missing_pols[:30]}'
                )

            self.stdout.write(
                f'Extended member splits: created={ext_created}, updated={ext_updated}, '
                f'dependent_rows_removed={ext_deps_removed}'
            )
            for line in ext_details:
                self.stdout.write(line)

            self.stdout.write(
                f'Remaining active non-OMCNT policies: {len(remaining_non_omcnt)}'
                + (f' (sample: {remaining_non_omcnt[:15]})' if remaining_non_omcnt else '')
            )
            self.stdout.write(
                f'Remaining Extended dependents on active policies: {len(remaining_ext_deps)}'
                + (f' ({remaining_ext_deps[:10]})' if remaining_ext_deps else '')
            )

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(self.style.SUCCESS(
                '\nAPPLIED: Active Agape policies matched to OMCNT plans and extended members split.'
            ))
        else:
            with transaction.atomic():
                _execute()
                transaction.set_rollback(True)
            self.stdout.write(self.style.WARNING(
                '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
            ))
