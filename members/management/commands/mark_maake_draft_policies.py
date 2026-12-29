"""
Idempotent Django management command to mark the 129 unpaid January Maake (TFSG)
policies from Maake_active_book_draft.xlsx as status='draft' and lapse_warning='none'.

Policies keep their existing `is_complete` value so they remain visible in Find Policy
and Make a Payment, and will automatically transition to 'active' once a qualifying
COMPLETED payment is recorded (or can be manually activated via Reinstate / Activate).

Usage (dry-run by default):
  python manage.py mark_maake_draft_policies
  python manage.py mark_maake_draft_policies --apply
  python manage.py mark_maake_draft_policies --scheme Maake --branch TFSG --apply
"""

from __future__ import annotations

from collections import Counter

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from members.management.commands.update_maake_deceased_and_lapsed import (
    _clean_digits,
    _norm_name,
    _resolve_scheme,
)
from members.models import Policy, PolicyNote


# (policy_number, first_name, last_name, id_number)
MAAKE_DRAFT_POLICIES: tuple[tuple[str, str, str, str], ...] = (
    ('MSFC-2025-083', 'Martha Mohwele', 'Moganedi', '6206160647084'),
    ('MSFC-2025-084', 'Ramadimetja Catherine', 'Mnguni', '7502020210082'),
    ('MSFC-2025-085', 'Dimakatso Emily', 'Mokwena', '7805180302080'),
    ('MSFC-2025-089', 'Winne', 'Difutso', '9208051193084'),
    ('MSFC-2025-090', 'Tlou', 'Mokwele', '9309150452080'),
    ('MSFC-2025-091', 'Nokuzola', 'Ngomane', '9402210922083'),
    ('MSFC-2025-092', 'Bongiwe', 'Ntshalintshali', '8507141172086'),
    ('MSFC-2025-094', 'Anna Mapule', 'Baloyi', '9111120690082'),
    ('MSFC-2025-097', 'Anna Mapule', 'Baloyi', '9111120690082'),
    ('MSFC-2025-100', 'Caroline', 'Selaloke', '7710150632088'),
    ('MSFC-2025-108', 'Thembisile', 'Mathebula', '8006030664089'),
    ('MSFC-2025-109', 'Violet', 'Hlole', '08/25/2026'),
    ('MSFC-2025-110', 'Violet', 'Hlole', '08/25/2026'),
    ('MSFC-2025-113', 'Rosinah', 'Robertson', '9602090993084'),
    ('MSFC-2025-116', 'Mmakwena Johanna', 'Mahlangu', '8404230750081'),
    ('MSFC-2025-119', 'Martha Nomvula', 'Ngwenya', '7701011754088'),
    ('MSFC-2025-120', 'Thabo Petrus', 'Mophatlane', '8412255704081'),
    ('MSFC-2025-124', 'Eunice Duduzile', 'Nkwanyana', '6703170264082'),
    ('MSFC-2025-125', 'Eunice Duduzile', 'Nkwanyana', '6703170264082'),
    ('MSFC-2025-126', 'Ndazi Francina', 'Mbonambi', '6901030377082'),
    ('MSFC-2025-129', 'Thembi Stephenie', 'Mabasa Khumalo', '8206181001087'),
    ('MSFC-2025-130', 'Newley Beauty', 'Mfundisi', '8202090572086'),
    ('MSFC-2025-134', 'Lizzy', 'Makhura', '7908160623085'),
    ('MSFC-2025-136', 'Lizzy', 'Makhura', '7908160623085'),
    ('MSFC-2025-138', 'Dipuo Malicate', 'Mathosi', '8303230702086'),
    ('MSFC-2025-142', 'Patricia Mmadijeng', 'Mocumi', '8909251245084'),
    ('MSFC-2025-145', 'Maria', 'Mahlaba', '7405070711084'),
    ('MSFC-2025-148', 'Sophie Lekgantoba', 'Molatlhegi', '7803020783080'),
    ('MSFC-2025-149', 'Rothe', 'Musia', '8911090528084'),
    ('MSFC-2025-150', 'Elizabeth', 'Pushuli', '8505251566089'),
    ('MSFC-2025-151', 'Olerato', 'Bulling', '9005190380089'),
    ('MSFC-2025-156', 'Dimpho', 'Mmakurwane', '9604030931083'),
    ('MSFC-2025-159', 'Lucrycia Audrey', 'Von', '8504110175083'),
    ('MSFC-2025-160', 'Caroline', 'Motaung', '6510300733088'),
    ('MSFC-2025-162', 'Mmathokgwe Hermina', 'Dikobe', '7103240344080'),
    ('MSFC-2025-165', 'Tebogo Sarah', 'Khosa', '9004210055086'),
    ('MSFC-2025-170', 'Akanyang Christopher', 'Tlhapi', '7708045851087'),
    ('MSFC-2025-177', 'Portia Caroline', 'Susan', '8403130323080'),
    ('MSFC-2025-178', 'Lebogang', 'Kelepang', '8106131101088'),
    ('MSFC-2025-179', 'Lebogang', 'Kelepang', '8106131101088'),
    ('MSFC-2025-180', 'Portia Caroline', 'Susan', '8403130323080'),
    ('MSFC-2025-181', 'Jabulisiwe Veronica', 'Zondo', '5706300807085'),
    ('MSFC-2025-182', 'Teboho Eldrich', 'Kegorilwe', '7504275470080'),
    ('MSFC-2025-183', 'Lindiwe Linah', 'Mamooe', '7312250770080'),
    ('MSFC-2025-185', 'Mmakoma Maria', 'Kapa', '9805030773082'),
    ('MSFC-2025-191', 'Mduduzi Abel', 'Kumalo', '8206246094085'),
    ('MSFC-2025-196', 'Tieho Jan', 'Ramatsebe', '9305015150083'),
    ('MSFC-2025-198', 'Jeanette', 'Roberts', '7202190232087'),
    ('MSFC-2025-209', 'Samolapo Rosary', 'Senwedi', '4103160389084'),
    ('MSFC-2025-210', 'Maserame', 'Gaborone', '6305130217083'),
    ('MSFC-2025-211', 'Keledile', 'Dire', '6108245817080'),
    ('MSFC-2025-212', 'Lucas Moraka', 'Mmotlana', '6408065871088'),
    ('MSFC-2025-213', 'Daniel Moleko', 'Segosapelo', '7004245681080'),
    ('MSFC-2025-214', 'Daniel Moleko', 'Segosapelo', '7004245681080'),
    ('MSFC-2025-215', 'Delisile Queen', 'Matshika', '7905220733086'),
    ('MSFC-2025-218', 'Joyce', 'Mohlala', '9103150113085'),
    ('MSFC-2025-219', 'Zandile Mavis', 'Mbatha', '9111280688082'),
    ('MSFC-2025-224', 'Matlatse Maria', 'Nemukula', '9807160943089'),
    ('MSFC-2025-230', 'Dikeledi Maria', 'Motshai', '9709231484087'),
    ('MSFC-2025-235', 'Patrick jnr Monty', 'Mononyane', '8612115769089'),
    ('MSFC-2025-238', 'Dimakatso Adinah', 'Phintsi', '7404150413083'),
    ('MSFC-2025-239', 'Selloane Alina', 'Monnamorwa', '7209271057085'),
    ('MSFC-2025-240', 'Selloane Alina', 'Monnamorwa', '7209271057085'),
    ('MSFC-2025-241', 'Kereeditse Sylvia', 'Monare', '6609110814086'),
    ('MSFC-2025-247', 'Batshegi', 'Moshoeu', '5902270239082'),
    ('MSFC-2025-253', 'Makhuduga Rosinah', 'Ratshefola', '6011160919081'),
    ('MSFC-2025-254', 'Christina', 'Mfete', '7902150868081'),
    ('MSFC-2025-256', 'Tumelo Laurence', 'Mogale', '8705075747085'),
    ('MSFC-2025-257', 'Tumelo Laurence', 'Mogale', '8705075747085'),
    ('MSFC-2025-258', 'Thandiwe M', 'Pakentsi', '7710180581081'),
    ('MSFC-2025-259', 'Thandiwe M', 'Pakentsi', '7710180581081'),
    ('MSFC-2025-260', 'Lesibana France', 'Mokwele', '6309175623080'),
    ('MSFC-2025-268', 'Ramatong Ephraim', 'Maimane', '8204105616080'),
    ('MSFC-2025-270', 'Selina Nobelungu', 'Lebitsa', '8204130642085'),
    ('MSFC-2025-271', 'Maria', 'Siwa', '7904131075083'),
    ('MSFC-2025-272', 'Maria', 'Siwa', '7904131075083'),
    ('MSFC-2025-274', 'Refilwe Theresa Mpotli', 'Machaka', '7403030407083'),
    ('MSFC-2025-276', 'Neo', 'Ndebele', '8903145086085'),
    ('MSFC-2025-277', 'Ntombizonke Yuvone', 'Mpatho', '6808250504081'),
    ('MSFC-2025-278', 'Nchedi Margaret', 'Matlou', '6211190394087'),
    ('MSFC-2025-279', 'Matome France', 'Mathobela', '7512235994081'),
    ('MSFC-2025-285', 'Sarah Lucy', 'Mofokeng', '7204061467081'),
    ('MSFC-2025-286', 'Ramatsobane Salome', 'Tjale', '5302120370080'),
    ('MSFC-2025-287', 'Nosakhiwo', 'Buhlungu', '8308130648081'),
    ('MSFC-2025-289', 'Refiloe Jeanet', 'Nkwenja', '8504141056088'),
    ('MSFC-2025-290', 'Sihle', 'Sithole', '8404265737086'),
    ('MSFC-2025-291', 'Lindiwe', 'Makena', '9106170710087'),
    ('MSFC-2025-292', 'Boikarabelo', 'Makhoere', '8407060614087'),
    ('MSFC-2025-294', 'Bethuel Mthokozisi', 'Mthabela', '8004015744083'),
    ('MSFC-2025-296', 'Siyabonga Shadrack', 'Mtshali', '7608035390080'),
    ('MSFC-2025-297', 'Siyabonga Shadrack', 'Mtshali', '7608035390080'),
    ('MSFC-2025-298', 'Refilwe', 'Truwa', '8107090408084'),
    ('MSFC-2025-300', 'Theresa', 'Masango', '9505080685083'),
    ('MSFC-2025-301', 'Sellwane Alina', 'Jonta', '7901280345085'),
    ('MSFC-2025-314', 'Granny Matsatsi', 'Mashehla', '7906180810088'),
    ('MSFC-2025-319', 'Nicholas Thabang', 'Booysen', '8009165420080'),
    ('MSFC-2025-320', 'Thandeka', 'Made', '8504061208081'),
    ('MSFC-2025-323', 'Mary', 'Memela', '8309301106081'),
    ('MSFC-2025-328', 'Mahomola Rimus', 'More', '8307315620089'),
    ('MSFC-2025-330', 'Nokuzama', 'Mnyamana', '8506101300083'),
    ('MSFC-2025-331', 'Matome France', 'Mathobela', '7512235994081'),
    ('MSFC-2025-332', 'Refilwe', 'Truwa', '8107090408084'),
    ('MSFC-2025-333', 'Elizabeth Noni', 'Matlabe', '6611230059089'),
    ('MSFC-2025-334', 'Mildred Mamiki', 'Makhetha', '8404050494083'),
    ('MSFC-2025-335', 'Sandile Ignatius', 'Manana', '8906175207083'),
    ('MSFC-2025-336', 'Butibuti Walter', 'Tlou', '7802145676088'),
    ('MSFC-2025-338', 'Glenda', 'Segola', '9410070950086'),
    ('MSFC-2025-339', 'Thandi Patricia', 'Lehomo', '6310290451084'),
    ('MSFC-2025-340', 'Palisa Clementine', 'Hlatshwayo', '8406020349081'),
    ('MSFC-2025-341', 'Elizabeth', 'Brown', '7511020923081'),
    ('MSFC-2025-342', 'Elena', 'Mpete', '9401070721080'),
    ('MSFC-2025-344', 'Mekinya Elsie', 'Thukubi', '3008160395083'),
    ('MSFC-2025-345', 'Sbongile Carol', 'Nyembe', '9204110661088'),
    ('MSFC-2025-347', 'Dimakatso', 'Shiburi', '9012260559089'),
    ('MSFC-2025-348', 'Mamphakiseng Salamina', 'Mokoena', '6610190367086'),
    ('MSFC-2025-349', 'Vusi', 'Mkhwanazi', '8105016000084'),
    ('MSFC-2025-350', 'Precious', 'Mahlatsi', '8912180959080'),
    ('MSFC-2025-352', 'Portia', 'Modiba', '8708300508082'),
    ('MSFC-2025-353', 'Motalane Elizabeth', 'Marumo', '6005090774087'),
    ('MSFC-2025-354', 'Motalane Elizabeth', 'Marumo', '6005090774087'),
    ('MSFC-2025-355', 'Kokomma Truddy', 'Mokebe', '8012130307082'),
    ('MSFC-2025-363', 'Lindiwe Margaret', 'Nkosi', '7504230491080'),
    ('MSFC-2025-365', 'Koketso', 'Maboe', '8209050854081'),
    ('MSFC-2025-366', 'Matseleng', 'Khubai', '9602071181089'),
    ('MSFC-2025-367', 'Matseleng', 'Khubai', '9602071181089'),
    ('MSFC-2025-368', 'Wandisile', 'Delityala', '8912305767087'),
    ('MSFC-2025-369', 'Kokomma Truddy', 'Mokebe', '8012130307082'),
    ('MSFC-2025-370', 'Pontsho Rebecca', 'Molise', '8008300228082'),
    ('MSFC-2025-371', 'Cynthia Gaelebale', 'Makgale', '7902010304087'),
)


class _DryRunRollback(Exception):
    pass


def _find_policies_by_number(policies: list[Policy], policy_no: str) -> list[Policy]:
    target = policy_no.strip().lower()
    matched = []
    for pol in policies:
        candidates = (
            pol.policy_number,
            pol.membership_number,
            pol.unique_policy_number,
            pol.base_policy_number,
        )
        if any((val or '').strip().lower() == target for val in candidates):
            matched.append(pol)
    return matched


def _find_unmatched_hints(policies: list[Policy], first_name: str, last_name: str, id_number: str) -> list[Policy]:
    id_digits = _clean_digits(id_number)
    fn_norm = _norm_name(first_name)
    ln_norm = _norm_name(last_name)
    hints = []
    for pol in policies:
        member = pol.member
        if not member:
            continue
        m_digits = _clean_digits(member.id_number)
        if len(id_digits) == 13 and m_digits == id_digits:
            hints.append(pol)
        elif fn_norm and ln_norm and _norm_name(member.first_name) == fn_norm and _norm_name(member.last_name) == ln_norm:
            hints.append(pol)
    return hints


def _status_summary(scheme) -> dict[str, int]:
    counts = Counter(Policy.objects.filter(scheme=scheme).values_list('status', flat=True))
    return dict(sorted(counts.items()))


class Command(BaseCommand):
    help = 'Mark the 129 unpaid January Maake (TFSG) policies as draft (not active).'

    def add_arguments(self, parser):
        parser.add_argument('--scheme', default='Maake', help='Scheme name substring (default: Maake).')
        parser.add_argument('--branch', default='TFSG', help='Branch name substring (default: TFSG).')
        parser.add_argument('--apply', action='store_true', help='Persist changes (default is dry-run).')

    def handle(self, *args, **options):
        scheme_query = options['scheme']
        branch_query = options['branch']
        apply_changes = options['apply']
        mode = 'APPLY' if apply_changes else 'DRY-RUN'

        scheme = _resolve_scheme(scheme_query, branch_query)
        branch_name = scheme.branch.name if scheme.branch_id else None
        self.stdout.write(
            f'=== Maake Draft Policies Update ({mode}) | Scheme: {scheme.name} (id={scheme.pk}, branch={branch_name}) ==='
        )
        self.stdout.write(f'Listed draft policy numbers: {len(MAAKE_DRAFT_POLICIES)}')

        before_counts = _status_summary(scheme)
        self.stdout.write(f'Before status breakdown: {before_counts}')

        updated_count = 0
        already_draft_count = 0
        matched_rows = 0
        unmatched_rows = 0
        seen_policy_ids: set[int] = set()

        try:
            with transaction.atomic():
                all_policies = list(
                    Policy.objects.select_related('member').filter(scheme=scheme).order_by('id')
                )

                for pol_no, first_name, last_name, id_number in MAAKE_DRAFT_POLICIES:
                    matches = _find_policies_by_number(all_policies, pol_no)
                    if not matches:
                        unmatched_rows += 1
                        hints = _find_unmatched_hints(all_policies, first_name, last_name, id_number)
                        hint_txt = ''
                        if hints:
                            hint_items = ', '.join(
                                f'{h.effective_policy_number} ({h.member.full_name}, status={h.status})'
                                for h in hints[:3]
                            )
                            hint_txt = f' | Hints: {hint_items}'
                        self.stdout.write(
                            self.style.WARNING(
                                f'  [UNMATCHED] {pol_no} ({first_name} {last_name}, id={id_number}){hint_txt}'
                            )
                        )
                        continue

                    matched_rows += 1
                    for pol in matches:
                        if pol.pk in seen_policy_ids:
                            continue
                        seen_policy_ids.add(pol.pk)

                        if pol.status == 'draft' and pol.lapse_warning == 'none':
                            already_draft_count += 1
                            continue

                        old_status = pol.status
                        old_warning = pol.lapse_warning
                        pol.status = 'draft'
                        pol.lapse_warning = 'none'
                        pol.updated_at = timezone.now()
                        pol.save(update_fields=['status', 'lapse_warning', 'updated_at'])
                        PolicyNote.objects.create(
                            policy=pol,
                            category='status_change',
                            priority='medium',
                            tags='maake-draft,pending-january-payment',
                            content=(
                                f'Status changed: {old_status} -> draft '
                                f'(lapse_warning: {old_warning} -> none). '
                                f'Pending January payment (Maake_active_book_draft.xlsx row {pol_no}).'
                            ),
                        )
                        updated_count += 1
                        member_name = pol.member.full_name if pol.member_id else 'Unknown'
                        self.stdout.write(
                            f'  [DRAFT] {pol.effective_policy_number} ({member_name}): '
                            f'{old_status} -> draft'
                        )

                after_counts = _status_summary(scheme)
                self.stdout.write(f'After status breakdown: {after_counts}')
                self.stdout.write(
                    f'Summary: matched_rows={matched_rows}/{len(MAAKE_DRAFT_POLICIES)}, '
                    f'unmatched_rows={unmatched_rows}, '
                    f'policies_updated={updated_count}, '
                    f'already_draft={already_draft_count}'
                )

                if not apply_changes:
                    raise _DryRunRollback()
        except _DryRunRollback:
            self.stdout.write(
                self.style.WARNING('DRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.')
            )
            return

        self.stdout.write(
            self.style.SUCCESS(
                f'APPLIED: {updated_count} policies marked as draft on "{scheme.name}" '
                f'({already_draft_count} already draft, {unmatched_rows} unmatched rows).'
            )
        )
