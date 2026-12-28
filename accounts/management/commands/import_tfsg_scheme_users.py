"""
Idempotent Django management command to create/sync TFSG scheme users
extracted from the 8 TFSG user screenshots (Active + Deleted Users,
excluding blank branch, NEW BVRANCH, crossed-out, DONE, and OBRIAN rows).

Usage (dry-run by default):
  python manage.py import_tfsg_scheme_users
  python manage.py import_tfsg_scheme_users --apply
  python manage.py import_tfsg_scheme_users --apply --output-csv /tmp/tfsg_users_credentials.csv
"""

from __future__ import annotations

import csv
import re
import secrets
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from branches.models import Branch
from schemes.models import Scheme
from settings_app.models import Agent, Branch as LegacyBranch, UserProfile


# (full_name, email, phone, raw_scheme_label, role_group, extra_aliases)
TFSG_SCREENSHOT_USERS: tuple[tuple[str, str, str, str, str, tuple[str, ...]], ...] = (
    ('Chulu', 'chulumanco@guardian.co.za', '0726691657', 'GUARDIAN WEALTH HUB (PTY) LTD', 'Scheme Manager', ('guardian wealth hub', 'guardian wealth')),
    ('Bonginkosi', 'bonginkosil828@gmail.com', '0794870789', 'Osizweni Funeral Services', 'Scheme Manager', ('osizweni funeral services', 'osizweni')),
    ('Tefo Leto', 'tgloeto@gmail.com', '0719000555', 'Prime Trading and projects Platinum Village', 'Scheme Manager', ('prime trading',)),
    ('Cordell Alli', 'info.mbfs@yahoo.com', '0782855848', 'Mont Blanc Funeral Home', 'Scheme Manager', ('mont blanc',)),
    ('Sara Hendriks', 'sarahendriks65@gmail.com', '0784951488', 'SARALIEE FUNERAL SERVICES', 'Scheme Manager', ('saraliee', 'saralee', 'saralie', 'sara lee', 'sara lie')),
    ('Johanna Hendriks', 'hannahendriks@gmail.com', '0606780068', 'Ecclesia Funeral Service (PTY)LTD', 'Scheme Manager', ('ecclesia', 'ecclesa', 'ecclisia')),
    ('Patrick', 'patricksfunerals@gmail.com', '0793103304', 'PATRICKS ROYAL FUNERAL SERVICES (PTY) LTD', 'Scheme Manager', ('patricks royal', "patrick's royal")),
    ('Tumi Funeral House', 'infonathanservices103@gmail.com', '0798054324', 'Tumi Funeral House', 'Scheme Manager', ('tumi funeral house', 'tumi')),
    ('Nohtlantla Kadi', 'kadintlantla@gmail.com', '0728551794', 'JH COVER PACKAGE ENTERPRISE PTY LTD', 'Scheme Manager', ('jh cover package', 'jh cover')),
    ('Sibahle Vuyile', 'mkanziavuyile@gmail.com', '0766939161', 'Green Grass FINANCE', 'Scheme Manager', ('green grass',)),
    ('Neo', 'neod.dikutle@gmail.com', '0780690417', 'KIMANE HOLDINGS', 'Scheme Manager', ('kimane holdings', 'kimane')),
    ('Michael Keepile', 'kananelo.funeralhome@gmail.com', '0693747197', 'Kananelo Funeral Home', 'Scheme Manager', ('kananelo funeral home', 'kananelo')),
    ('Dalubuhle Gegana', 'dignifyfuneralsolutions@gmail.com', '0730278136', 'DIGNIFY FUNERAL SOLUTIONS', 'Scheme Manager', ('dignify funeral solutions', 'dignify')),
    ('Ryaan Saal', 'rayraysaal1@gmail.com', '0663812729', 'HAMBA KAHLE BUIRIAL SOCIETY', 'Scheme Manager', ('hamba kahle',)),
    ('Kagiso Marumo', 'kagisomarumo251@gmail.com', '0822179228', 'Lesiding Granite & tombstone', 'Scheme Manager', ('lesiding granite', 'lesiding', 'lesideng')),
    ('Osizweni Eshowe', 'eshowe@tfibrokers.co.za', '0794870789', 'OSIZWENI FUNERALS', 'Scheme Manager', ('osizweni funerals', 'osizweni')),
    ('Hermanus Hugo', 'sondanieenterprise@gmail.com', '0798054324', 'Tumi Funeral House', 'Scheme Manager', ('tumi funeral house', 'tumi')),
    ('Mamotse Keepile', 'mamotsekeepile@gmail.com', '0610073034', 'Kananelo Funeral Home', 'Agent', ('kananelo funeral home', 'kananelo')),
    ('Thabo Mohale', 'thabomohale104@gmail.com', '0714895362', 'KWAMOHALE FUNERAL UNDERTAKERS', 'Scheme Manager', ('kwamohale', 'kwa mohale')),
    ('Mathuto Philpina Cheloane', 'mathutocheloane@gmail.com', '0834764469', 'Tlotliso Funeral Cover', 'Scheme Manager', ('tlotliso',)),
    ('Ayanda Cele', 'info@legacylightfuneralhome.co.za', '0738612684', 'LEGACY LIGHT FUNERAL HOME', 'Scheme Manager', ('legacy light',)),
    ('Eliza De Wee', 'dandilionfuneralservices16@gmail.com', '0671228751', 'DANDILION FUNERAL SERVICES', 'Scheme Manager', ('dandilion', 'dandelion')),
    ('Themba', 'umndenifuneralparlour@gmail.com', '0680023842', 'UMNDENI FUNERAL PARLOUR', 'Scheme Manager', ('umndeni', 'umdeni', 'omdeni')),
    ('Masentle Botsane', 'haggarmaditsebe@gmail.com', '0679840533', 'SENTLE CATERING SERVICES PTY LTD', 'Scheme Manager', ('sentle catering', 'sentle')),
    ('Simon Lethetsa', 'slethetsa@gmail.com', '0656318200', 'BOLOKANG BAHLAKOANA FUNERAL HOME', 'Scheme Manager', ('bolokang bahlakoana', 'bolokang')),
    ('Isaac Sekhoane', 'kametsefunerals@gmail.com', '0734054406', 'KAMETSE FUNERALS PTY LTD', 'Scheme Manager', ('kametse funerals', 'kametse')),
    ('Lucky Nkabinde', 'lucky@itologroup.co.za', '0685920617', 'ITOLO GROUP PTY LTD', 'Scheme Manager', ('itolo group', 'itolo')),
    ('Quinton Mac Pherson', 'maloyfuneral@gmail.com', '0643575538', 'MALOY FUNERAL PTY LTD', 'Scheme Manager', ('maloy funeral', 'maloy')),
    ('Mfundo', 'miasmiasbew@gmail.com', '0607118927', 'MIASBEW HOLDINGS', 'Scheme Manager', ('miasbew',)),
    ('Macdonald Moraldi', 'maxxifunerals140@gmail.com', '0825015401', 'MAXXI FUNERALS', 'Scheme Manager', ('maxxi funerals', 'maxxi')),
    ('Kagisano Gasetsiwe', 'bolenteng2020@gmail.com', '0614384453', 'BOLENTENG TRADING AND ENT', 'Scheme Manager', ('bolenteng',)),
    ('Menzi Daniels', 'menzidanielsss@gmail.com', '0794092784', 'INFINITE GROWTH', 'Scheme Manager', ('infinite growth',)),
    ('Bongumusa', 'dinangweinvest@gmail.com', '0715916053', 'MASIHLUTHU FUNERAL SERVICE', 'Scheme Manager', ('masihluthu',)),
    ('Musa Gcabashe', 'csbfuneralhome@gmail.com', '0658380201', 'CSB FUNERAL HOME', 'Scheme Manager', ('csb funeral', 'csb')),
    ('Sibusiso Nkosi', 'buhlebenkosifunerals@gmail.com', '0717949678', 'Buhlebenkosi Funeral Home', 'Scheme Manager', ('buhlebenkosi',)),
    ('Siyabonga Mbiko', 'siyabongambiko@gmail.com', '0826992181', 'GFS FUNERAL SOLUTIONS', 'Scheme Manager', ('gfs funeral', 'gfs')),
    ('Petrus Ngwenya', 'rabbonifuneralservices@gmail.com', '0734164106', 'RABBONI FUNERAL SERVICES', 'Scheme Manager', ('rabboni',)),
    ('Matshidiso Mokoatsi', 'tsaonebusiness@gmail.com', '0674969978', 'TSAONE BUSINESS ENTERPRISE', 'Scheme Manager', ('tsaone',)),
    ('Samuel Mpofu', 'sammysundertakers@gmail.com', '0710809499', 'SAMMYS FUNERALS', 'Scheme Manager', ('sammys funerals', "sammy's funerals", 'sammys', "sammy's")),
    ('Delsy Cindi', 'khethelomemorials@khethelomemorials.co.za', '0798479793', 'KHETHELO MEMORIALS', 'Scheme Manager', ('khethelo',)),
    ('Nancy Chabalala', 'chabalalanancy17@gmail.com', '0789066840', 'BF FINANCIAL SERVICES', 'Scheme Manager', ('bf financial',)),
    ('Corwin Rhoda', 'corwin.rhodafunerals@gmail.com', '0629560512', 'CJ Rhoda funeral services', 'Scheme Manager', ('cj rhoda', 'jc rhoda', 'rhoda')),
)

_UPPER = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
_LOWER = 'abcdefghjkmnpqrstuvwxyz'
_DIGITS = '23456789'
_SYMBOLS = '!@#$%'
_ALL_PW_CHARS = _UPPER + _LOWER + _DIGITS + _SYMBOLS


def _generate_temp_password(length: int = 12) -> str:
    """Generate a strong 12-char temporary password avoiding ambiguous characters."""
    rng = secrets.SystemRandom()
    chars = [
        secrets.choice(_UPPER),
        secrets.choice(_UPPER),
        secrets.choice(_LOWER),
        secrets.choice(_LOWER),
        secrets.choice(_DIGITS),
        secrets.choice(_DIGITS),
        secrets.choice(_SYMBOLS),
    ]
    while len(chars) < length:
        chars.append(secrets.choice(_ALL_PW_CHARS))
    rng.shuffle(chars)
    return ''.join(chars)


def _clean_digits(value: str) -> str:
    return re.sub(r'\D', '', str(value or '').strip())


def _title_word(part: str) -> str:
    return re.sub(
        r"([A-Za-zÀ-ÖØ-öø-ÿ])([A-Za-zÀ-ÖØ-öø-ÿ]*)",
        lambda m: m.group(1).upper() + m.group(2).lower(),
        part,
    )


def _split_full_name(full_name: str) -> tuple[str, str]:
    parts = [_title_word(p) for p in re.sub(r'\s+', ' ', (full_name or '').strip()).split(' ') if p]
    if not parts:
        return '', ''
    if len(parts) == 1:
        return parts[0], ''
    return parts[0], ' '.join(parts[1:])


def _norm(text: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', (text or '').lower())


def _strip_corp_suffix(norm_text: str) -> str:
    out = norm_text
    for suffix in ('ptyltd', 'pty', 'ltd', 'cc'):
        if out.endswith(suffix) and len(out) > len(suffix) + 2:
            out = out[: -len(suffix)]
    return out


def _match_scheme(
    schemes: list[Scheme],
    raw_label: str,
    aliases: tuple[str, ...],
) -> tuple[Scheme | None, list[Scheme]]:
    """
    Match a screenshot branch/scheme label against live schemes in the target branch.
    Priority: exact normalized -> prefix -> substring (alias len >= 3).
    Returns (matched_scheme, ambiguous_matches).
    """
    candidates_raw = [raw_label, *aliases]
    alias_norms: list[str] = []
    seen_alias: set[str] = set()
    for c in candidates_raw:
        n = _norm(c)
        for v in (n, _strip_corp_suffix(n)):
            if v and v not in seen_alias:
                alias_norms.append(v)
                seen_alias.add(v)

    normed = [(s, _norm(s.name), _strip_corp_suffix(_norm(s.name))) for s in schemes]

    def _run_matcher(match_fn):
        hits: list[Scheme] = []
        seen_ids: set[int] = set()
        for a in alias_norms:
            for s, s_norm, s_clean in normed:
                if s.pk in seen_ids:
                    continue
                if match_fn(s_norm, s_clean, a):
                    hits.append(s)
                    seen_ids.add(s.pk)
        return hits

    for match_fn in (
        lambda s_n, s_c, a: s_n == a or s_c == a,
        lambda s_n, s_c, a: len(a) >= 3 and (s_n.startswith(a) or s_c.startswith(a)),
        lambda s_n, s_c, a: len(a) >= 3 and (a in s_n or a in s_c),
    ):
        hits = _run_matcher(match_fn)
        if len(hits) == 1:
            return hits[0], []
        if len(hits) > 1:
            return None, hits

    return None, []


def _write_credentials_workbook(
    out_path: Path,
    matched_rows: list[dict[str, str]],
    skipped_rows: list[tuple[str, str, str, str, str]],
    ambiguous_rows: list[tuple[str, str, str, str, str, list[str]]],
    branch_name: str,
) -> None:
    wb = Workbook()

    # Sheet 1: Users & Credentials
    ws_users = wb.active
    ws_users.title = 'Users & Credentials'
    user_headers = [
        'Scheme', 'Role', 'Full Name', 'Username',
        'Email', 'Phone', 'Temporary Password', 'Status',
    ]
    user_fill = PatternFill(fill_type='solid', fgColor='1F4E78')
    header_font = Font(bold=True, color='FFFFFF')
    for col_idx, header in enumerate(user_headers, start=1):
        cell = ws_users.cell(row=1, column=col_idx, value=header)
        cell.fill = user_fill
        cell.font = header_font

    for row_idx, r in enumerate(matched_rows, start=2):
        values = [
            r['scheme'], r['role'], r['full_name'], r['username'],
            r['email'], r['phone'], r['temporary_password'], r['status'],
        ]
        for col_idx, val in enumerate(values, start=1):
            ws_users.cell(row=row_idx, column=col_idx, value=val)

    ws_users.freeze_panes = 'A2'
    for col_idx in range(1, len(user_headers) + 1):
        max_len = max(
            (len(str(ws_users.cell(row=r_i, column=col_idx).value or '')) for r_i in range(1, ws_users.max_row + 1)),
            default=10,
        )
        ws_users.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 3, 45)

    # Sheet 2: No Scheme Found
    ws_skip = wb.create_sheet(title='No Scheme Found')
    skip_headers = [
        'Screenshot Branch / Scheme', 'Full Name', 'Email', 'Phone', 'Role', 'Reason',
    ]
    skip_fill = PatternFill(fill_type='solid', fgColor='B45309')
    for col_idx, header in enumerate(skip_headers, start=1):
        cell = ws_skip.cell(row=1, column=col_idx, value=header)
        cell.fill = skip_fill
        cell.font = header_font

    skip_row_idx = 2
    for label, name, email, phone, role_name in skipped_rows:
        values = [label, name, email, phone, role_name, f'No matching {branch_name} scheme found']
        for col_idx, val in enumerate(values, start=1):
            ws_skip.cell(row=skip_row_idx, column=col_idx, value=val)
        skip_row_idx += 1

    for label, name, email, phone, role_name, hits in ambiguous_rows:
        values = [label, name, email, phone, role_name, f"Ambiguous match: {', '.join(hits)}"]
        for col_idx, val in enumerate(values, start=1):
            ws_skip.cell(row=skip_row_idx, column=col_idx, value=val)
        skip_row_idx += 1

    ws_skip.freeze_panes = 'A2'
    for col_idx in range(1, len(skip_headers) + 1):
        max_len = max(
            (len(str(ws_skip.cell(row=r_i, column=col_idx).value or '')) for r_i in range(1, ws_skip.max_row + 1)),
            default=10,
        )
        ws_skip.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 3, 50)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)


class Command(BaseCommand):
    help = 'Create or sync TFSG scheme users from the verified screenshot list (dry-run by default).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--branch',
            default='TFSG',
            help='Target branch name or code (default: TFSG).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist changes and print generated temporary passwords. Omit for dry-run.',
        )
        parser.add_argument(
            '--output-csv',
            default='',
            help='Optional file path to export credentials CSV.',
        )
        parser.add_argument(
            '--output-xlsx',
            default='',
            help='Optional file path to export a 2-tab Excel workbook (Users & Credentials + No Scheme Found).',
        )
        parser.add_argument(
            '--reset-existing-passwords',
            action='store_true',
            help='When combined with --apply, issue fresh temporary passwords for existing matched users too.',
        )

    def handle(self, *args, **options):
        branch_name = (options['branch'] or 'TFSG').strip()
        apply = bool(options['apply'])
        output_csv = (options['output_csv'] or '').strip()
        output_xlsx = (options['output_xlsx'] or '').strip()
        reset_existing_passwords = bool(options['reset_existing_passwords'])

        branch = (
            Branch.objects.filter(name__iexact=branch_name).first()
            or Branch.objects.filter(code__iexact=branch_name).first()
        )
        if not branch:
            available = list(Branch.objects.values_list('name', flat=True).order_by('name'))
            raise CommandError(f'Branch "{branch_name}" not found. Available branches: {available}')

        schemes = list(
            Scheme.objects.filter(branch=branch)
            .exclude(name__icontains='Master Templates')
            .order_by('name', 'id')
        )
        legacy_branch = LegacyBranch.objects.filter(name__iexact=branch.name).first()
        User = get_user_model()

        mode = 'APPLY' if apply else 'DRY-RUN'
        self.stdout.write(
            self.style.NOTICE(
                f'=== TFSG Scheme Users Import ({mode}) | Branch: {branch.name} (id={branch.pk}) '
                f'| Eligible schemes: {len(schemes)} ==='
            )
        )

        matched_rows: list[dict[str, str]] = []
        skipped_rows: list[tuple[str, str, str, str, str]] = []
        ambiguous_rows: list[tuple[str, str, str, str, str, list[str]]] = []
        created_count = 0
        updated_count = 0

        with transaction.atomic():
            for full_name, raw_email, raw_phone, raw_scheme_label, role_name, extra_aliases in TFSG_SCREENSHOT_USERS:
                email = raw_email.strip().lower()
                phone = _clean_digits(raw_phone)
                first_name, last_name = _split_full_name(full_name)

                matched_scheme, ambiguous = _match_scheme(schemes, raw_scheme_label, extra_aliases)
                if ambiguous:
                    ambiguous_rows.append(
                        (
                            raw_scheme_label,
                            full_name,
                            email,
                            phone,
                            role_name,
                            [f'{s.name} (id={s.pk})' for s in ambiguous],
                        )
                    )
                    continue
                if not matched_scheme:
                    skipped_rows.append((raw_scheme_label, full_name, email, phone, role_name))
                    continue

                group, _ = Group.objects.get_or_create(name=role_name)
                existing_user = (
                    User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email))
                    .order_by('id')
                    .first()
                )

                if existing_user:
                    user = existing_user
                    update_fields: list[str] = []
                    if not user.is_active:
                        user.is_active = True
                        update_fields.append('is_active')
                    if user.branch_id is None:
                        user.branch = branch
                        update_fields.append('branch')
                    if not (user.first_name or '').strip() and first_name:
                        user.first_name = first_name
                        update_fields.append('first_name')
                    if not (user.last_name or '').strip() and last_name:
                        user.last_name = last_name
                        update_fields.append('last_name')
                    if not (user.phone or '').strip() and phone:
                        user.phone = phone
                        update_fields.append('phone')
                    if reset_existing_passwords:
                        temp_pw = _generate_temp_password(12)
                        user.set_password(temp_pw)
                        update_fields.append('password')
                        temp_pw_display = temp_pw if apply else '<GENERATED ON --apply>'
                        status_label = 'PASSWORD RESET'
                    else:
                        temp_pw_display = '<UNCHANGED - EXISTING USER>'
                        status_label = 'UPDATED'
                    if update_fields:
                        user.save(update_fields=update_fields)
                    updated_count += 1
                else:
                    temp_pw = _generate_temp_password(12)
                    user = User(
                        username=email,
                        email=email,
                        first_name=first_name,
                        last_name=last_name,
                        phone=phone,
                        branch=branch,
                        is_active=True,
                    )
                    user.set_password(temp_pw)
                    user.save()
                    temp_pw_display = temp_pw if apply else '<GENERATED ON --apply>'
                    status_label = 'CREATED'
                    created_count += 1

                user.groups.add(group)
                user.assigned_schemes.add(matched_scheme)

                profile, _ = UserProfile.objects.get_or_create(user=user)
                if legacy_branch and profile.branch_id is None:
                    profile.branch = legacy_branch
                    profile.save(update_fields=['branch'])

                if role_name == 'Agent':
                    agent = Agent.objects.filter(user=user).first()
                    if not agent:
                        Agent.objects.create(
                            user=user,
                            scheme=matched_scheme,
                            full_name=first_name,
                            surname=last_name,
                            contact_number=phone[:10],
                            email=email,
                            address1='',
                            address2='',
                            address3='',
                        )
                    elif agent.scheme_id is None:
                        agent.scheme = matched_scheme
                        agent.save(update_fields=['scheme'])

                matched_rows.append({
                    'scheme': matched_scheme.name,
                    'role': role_name,
                    'full_name': f'{first_name} {last_name}'.strip(),
                    'username': user.username,
                    'email': user.email,
                    'phone': phone,
                    'temporary_password': temp_pw_display,
                    'status': status_label,
                })

            if not apply:
                transaction.set_rollback(True)

        self.stdout.write(f'\nMATCHED & {("CREATED / UPDATED" if apply else "WOULD CREATE / UPDATE")} ({len(matched_rows)}):')
        for r in matched_rows:
            self.stdout.write(
                f"  [{r['status']:<7}] {r['scheme']:<34} | {r['role']:<14} | "
                f"{r['full_name']:<26} | {r['email']:<38} | {r['phone']:<11} | {r['temporary_password']}"
            )

        if skipped_rows:
            self.stdout.write(f'\nSKIPPED - No matching {branch.name} scheme ({len(skipped_rows)}):')
            for label, name, email, phone, role_name in skipped_rows:
                self.stdout.write(f'  {label:<42} | {name:<26} | {email} | {phone} | {role_name}')

        if ambiguous_rows:
            self.stdout.write(self.style.WARNING(f'\nAMBIGUOUS - Skipped ({len(ambiguous_rows)}):'))
            for label, name, email, phone, role_name, hits in ambiguous_rows:
                self.stdout.write(
                    f"  {label:<42} | {name:<26} | {email} | {phone} | {role_name} | matches={', '.join(hits)}"
                )

        if output_csv:
            out_path = Path(output_csv)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open('w', newline='', encoding='utf-8') as fh:
                writer = csv.DictWriter(
                    fh,
                    fieldnames=[
                        'scheme', 'role', 'full_name', 'username',
                        'email', 'phone', 'temporary_password', 'status',
                    ],
                )
                writer.writeheader()
                writer.writerows(matched_rows)
            self.stdout.write(self.style.SUCCESS(f'\nCredentials CSV written to: {out_path}'))

        if output_xlsx:
            xlsx_path = Path(output_xlsx)
            _write_credentials_workbook(
                xlsx_path,
                matched_rows=matched_rows,
                skipped_rows=skipped_rows,
                ambiguous_rows=ambiguous_rows,
                branch_name=branch.name,
            )
            self.stdout.write(self.style.SUCCESS(f'\nCredentials Excel written to: {xlsx_path}'))

        self.stdout.write(
            f'\nSummary: Created={created_count}, ExistingUpdated={updated_count}, '
            f'SkippedNoScheme={len(skipped_rows)}, Ambiguous={len(ambiguous_rows)}'
        )
        if apply:
            self.stdout.write(self.style.SUCCESS(f'APPLIED: {created_count} created, {updated_count} updated on "{branch.name}".'))
        else:
            self.stdout.write(self.style.WARNING('DRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'))
