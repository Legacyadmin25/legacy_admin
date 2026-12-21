"""
Idempotent Django management command to clean up doubled policy numbers
(e.g. PKGF00010PKGF00010 -> PKGF00010, PkGF00013PkGF00013 -> PKGF00013)
on a scheme (default: PELO YO KGOMO FUNERALS) without changing covers or premiums.

Usage (dry-run by default):
  python manage.py fix_doubled_policy_numbers
  python manage.py fix_doubled_policy_numbers --scheme "PELO YO KGOMO FUNERALS" --apply
"""

from __future__ import annotations

import re

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from members.models import Policy
from schemes.models import Scheme

_SUFFIX_RE = re.compile(r'^(.*?)(-\d+)$')


def _deduplicate_doubled_token(value: str | None) -> str | None:
    """
    If `value` is a policy token duplicated back-to-back (case-insensitively),
    with an optional trailing `-N` sub-policy suffix, return the single uppercase
    token (preserving the suffix). Otherwise return None.
    """
    raw = (value or '').strip()
    if not raw:
        return None
    m = _SUFFIX_RE.match(raw)
    if m:
        core, suffix = m.group(1), m.group(2)
    else:
        core, suffix = raw, ''

    if len(core) >= 6 and len(core) % 2 == 0:
        half = len(core) // 2
        left, right = core[:half], core[half:]
        if (
            left.upper() == right.upper()
            and re.search(r'[A-Za-z]', left)
            and re.search(r'\d', left)
        ):
            return f'{left.upper()}{suffix}'
    return None


class Command(BaseCommand):
    help = 'Clean up doubled policy numbers (e.g. PKGF00010PKGF00010 -> PKGF00010) on a scheme.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--scheme',
            default='PELO YO KGOMO FUNERALS',
            help='Scheme name (exact iexact, fallback icontains). Default: PELO YO KGOMO FUNERALS',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist all changes to the database (default is dry-run with zero DB writes).',
        )

    def handle(self, *args, **options):
        scheme_query = (options['scheme'] or '').strip()
        apply = bool(options['apply'])
        mode = 'APPLIED' if apply else 'DRY_RUN'
        now_ts = timezone.now()

        scheme = (
            Scheme.objects.select_related('branch').filter(name__iexact=scheme_query).first()
            or Scheme.objects.select_related('branch').filter(name__icontains=scheme_query).first()
        )
        if not scheme:
            raise CommandError(f'Scheme matching "{scheme_query}" not found.')

        policies = list(
            Policy.objects.select_related('member', 'plan', 'scheme')
            .filter(scheme=scheme)
            .order_by('id')
        )
        used_policy_numbers = {
            pn.strip().upper()
            for pn in Policy.objects.exclude(policy_number__isnull=True).values_list('policy_number', flat=True)
            if pn and pn.strip()
        }

        scanned = 0
        updated = 0
        skipped_collisions = 0

        self.stdout.write(f'Running fix_doubled_policy_numbers ({mode}) on scheme "{scheme.name}" ...')

        def _process():
            nonlocal scanned, updated, skipped_collisions
            for pol in policies:
                scanned += 1
                old_pno = (pol.policy_number or '').strip()
                old_mem = (pol.membership_number or '').strip()
                old_uniq = (pol.unique_policy_number or '').strip()
                old_base = (pol.base_policy_number or '').strip()

                new_pno = _deduplicate_doubled_token(old_pno)
                new_mem = _deduplicate_doubled_token(old_mem)
                new_uniq = _deduplicate_doubled_token(old_uniq)
                new_base = _deduplicate_doubled_token(old_base)

                # Handle 20-char truncation edge case on policy_number
                if new_mem and not new_pno and old_pno:
                    prefix_check = new_mem.upper() + new_mem[:2].upper()
                    if old_pno.upper().startswith(prefix_check):
                        new_pno = new_mem[:20]

                changes: list[str] = []
                update_fields: list[str] = []

                if new_pno and new_pno.upper() != old_pno.upper():
                    if new_pno.upper() in used_policy_numbers:
                        self.stdout.write(
                            self.style.WARNING(
                                f'  [SKIP_COLLISION] id={pol.pk} ({pol.member.full_name}): '
                                f'{old_pno} -> {new_pno} already exists.'
                            )
                        )
                        skipped_collisions += 1
                        continue
                    changes.append(f'policy_number: {old_pno} -> {new_pno}')
                    update_fields.append('policy_number')

                if new_mem and new_mem != old_mem:
                    changes.append(f'membership_number: {old_mem} -> {new_mem}')
                    update_fields.append('membership_number')

                if new_uniq and new_uniq != old_uniq:
                    changes.append(f'unique_policy_number: {old_uniq} -> {new_uniq}')
                    update_fields.append('unique_policy_number')

                if new_base and new_base != old_base:
                    changes.append(f'base_policy_number: {old_base} -> {new_base}')
                    update_fields.append('base_policy_number')

                if not update_fields:
                    continue

                if new_pno and 'policy_number' in update_fields:
                    used_policy_numbers.discard(old_pno.upper())
                    used_policy_numbers.add(new_pno.upper())

                self.stdout.write(
                    f'  [FIX] id={pol.pk} ({pol.member.full_name}): ' + ' | '.join(changes)
                )
                updated += 1

                if apply:
                    if 'policy_number' in update_fields:
                        pol.policy_number = new_pno
                    if 'membership_number' in update_fields:
                        pol.membership_number = new_mem
                    if 'unique_policy_number' in update_fields:
                        pol.unique_policy_number = new_uniq
                    if 'base_policy_number' in update_fields:
                        pol.base_policy_number = new_base
                    pol.updated_at = now_ts
                    update_fields.append('updated_at')
                    pol.save(update_fields=update_fields)

        if apply:
            with transaction.atomic():
                _process()
        else:
            _process()

        label = 'Updated' if apply else 'Would update'
        self.stdout.write(self.style.SUCCESS(f'fix_doubled_policy_numbers finished ({mode})'))
        self.stdout.write(
            f'  Scanned            : {scanned}\n'
            f'  {label:<19}: {updated}\n'
            f'  Skipped collisions : {skipped_collisions}'
        )
