"""
Django management command to update the LGGS CLIENTELE master templates
(and propagate Underwriter Premium + Wholesale Rate to derived LGGS scheme plans
without touching any scheme's client-facing Retail Selling Price).

Usage (dry-run by default):
  python manage.py update_lggs_clientele_rates
  python manage.py update_lggs_clientele_rates --apply
  python manage.py update_lggs_clientele_rates --master-only --apply
"""

from __future__ import annotations

from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from branches.models import Branch
from schemes.models import Plan


# Exact 144-row LGGS CLIENTELE rates: code -> (underwriter_premium, wholesale_rate)
LGGS_CLIENTELE_RATES: dict[str, tuple[Decimal, Decimal]] = {
    # CLIENTELE SINGLE MEMBERS
    'CNTSM1864R5K': (Decimal('9.00'), Decimal('16.00')),
    'CNTSM1864R10K': (Decimal('15.00'), Decimal('33.00')),
    'CNTSM1864R15K': (Decimal('22.00'), Decimal('49.00')),
    'CNTSM1864R20K': (Decimal('30.00'), Decimal('67.00')),
    'CNTSM1864R25K': (Decimal('35.00'), Decimal('78.00')),
    'CNTSM1864R30K': (Decimal('45.00'), Decimal('99.00')),
    'CNTSM6574R5K': (Decimal('17.00'), Decimal('41.00')),
    'CNTSM6574R10K': (Decimal('35.00'), Decimal('58.00')),
    'CNTSM6574R15K': (Decimal('53.00'), Decimal('80.00')),
    'CNTSM6574R20K': (Decimal('72.00'), Decimal('106.00')),
    'CNTSM6574R25K': (Decimal('88.00'), Decimal('126.00')),
    'CNTSM6574R30K': (Decimal('106.00'), Decimal('151.00')),
    'CNTSM7584R5K': (Decimal('17.00'), Decimal('54.00')),
    'CNTSM7584R10K': (Decimal('35.00'), Decimal('62.00')),
    'CNTSM7584R15K': (Decimal('53.00'), Decimal('87.00')),
    'CNTSM7584R20K': (Decimal('72.00'), Decimal('115.00')),
    'CNTSM7584R25K': (Decimal('88.00'), Decimal('137.00')),
    'CNTSM7584R30K': (Decimal('106.00'), Decimal('164.00')),
    # CLIENTELE MEMBER + CHILDREN
    'CNTMC1864R5K': (Decimal('12.00'), Decimal('18.00')),
    'CNTMC1864R10K': (Decimal('21.00'), Decimal('46.00')),
    'CNTMC1864R15K': (Decimal('28.00'), Decimal('62.00')),
    'CNTMC1864R20K': (Decimal('42.00'), Decimal('92.00')),
    'CNTMC1864R25K': (Decimal('50.00'), Decimal('110.00')),
    'CNTMC1864R30K': (Decimal('62.00'), Decimal('136.00')),
    'CNTMC6574R5K': (Decimal('32.00'), Decimal('48.00')),
    'CNTMC6574R10K': (Decimal('62.00'), Decimal('112.00')),
    'CNTMC6574R15K': (Decimal('96.00'), Decimal('173.00')),
    'CNTMC6574R20K': (Decimal('123.00'), Decimal('265.00')),
    'CNTMC6574R25K': (Decimal('160.00'), Decimal('320.00')),
    'CNTMC6574R30K': (Decimal('186.00'), Decimal('372.00')),
    'CNTMC7584R5K': (Decimal('32.00'), Decimal('60.00')),
    'CNTMC7584R10K': (Decimal('62.00'), Decimal('136.00')),
    'CNTMC7584R15K': (Decimal('96.00'), Decimal('211.00')),
    'CNTMC7584R20K': (Decimal('123.00'), Decimal('271.00')),
    'CNTMC7584R25K': (Decimal('160.00'), Decimal('355.00')),
    'CNTMC7584R30K': (Decimal('186.00'), Decimal('475.00')),
    # CLIENTELE MEMBER + SPOUSE
    'CNTMS1864R5K': (Decimal('18.00'), Decimal('36.00')),
    'CNTMS1864R10K': (Decimal('45.00'), Decimal('68.00')),
    'CNTMS1864R15K': (Decimal('55.00'), Decimal('83.00')),
    'CNTMS1864R20K': (Decimal('73.00'), Decimal('110.00')),
    'CNTMS1864R25K': (Decimal('99.00'), Decimal('149.00')),
    'CNTMS1864R30K': (Decimal('115.00'), Decimal('173.00')),
    'CNTMS6574R5K': (Decimal('42.00'), Decimal('63.00')),
    'CNTMS6574R10K': (Decimal('65.00'), Decimal('105.00')),
    'CNTMS6574R15K': (Decimal('98.00'), Decimal('163.00')),
    'CNTMS6574R20K': (Decimal('125.00'), Decimal('245.00')),
    'CNTMS6574R25K': (Decimal('135.00'), Decimal('313.00')),
    'CNTMS6574R30K': (Decimal('143.00'), Decimal('338.00')),
    'CNTMS7584R5K': (Decimal('42.00'), Decimal('76.00')),
    'CNTMS7584R10K': (Decimal('65.00'), Decimal('126.00')),
    'CNTMS7584R15K': (Decimal('98.00'), Decimal('195.00')),
    'CNTMS7584R20K': (Decimal('125.00'), Decimal('294.00')),
    'CNTMS7584R25K': (Decimal('135.00'), Decimal('375.00')),
    'CNTMS7584R30K': (Decimal('143.00'), Decimal('405.00')),
    # CLIENTELE FAMILY
    'CNTFAM1864R5K': (Decimal('15.00'), Decimal('33.00')),
    'CNTFAM1864R10K': (Decimal('29.00'), Decimal('68.00')),
    'CNTFAM1864R15K': (Decimal('46.00'), Decimal('97.00')),
    'CNTFAM1864R20K': (Decimal('65.00'), Decimal('125.00')),
    'CNTFAM1864R25K': (Decimal('79.00'), Decimal('153.00')),
    'CNTFAM1864R30K': (Decimal('95.00'), Decimal('183.00')),
    'CNTFAM6574R5K': (Decimal('35.00'), Decimal('77.00')),
    'CNTFAM6574R10K': (Decimal('54.00'), Decimal('80.00')),
    'CNTFAM6574R15K': (Decimal('83.00'), Decimal('117.00')),
    'CNTFAM6574R20K': (Decimal('108.00'), Decimal('152.00')),
    'CNTFAM6574R25K': (Decimal('135.00'), Decimal('186.00')),
    'CNTFAM6574R30K': (Decimal('162.00'), Decimal('223.00')),
    'CNTFAM7584R5K': (Decimal('35.00'), Decimal('83.00')),
    'CNTFAM7584R10K': (Decimal('54.00'), Decimal('87.00')),
    'CNTFAM7584R15K': (Decimal('83.00'), Decimal('127.00')),
    'CNTFAM7584R20K': (Decimal('108.00'), Decimal('166.00')),
    'CNTFAM7584R25K': (Decimal('135.00'), Decimal('203.00')),
    'CNTFAM7584R30K': (Decimal('162.00'), Decimal('243.00')),
    # CLIENTELE MEMBER + 6
    'CNTM61864R5K': (Decimal('59.00'), Decimal('118.00')),
    'CNTM61864R10K': (Decimal('89.00'), Decimal('143.00')),
    'CNTM61864R15K': (Decimal('121.00'), Decimal('209.00')),
    'CNTM61864R20K': (Decimal('159.00'), Decimal('274.00')),
    'CNTM61864R25K': (Decimal('190.00'), Decimal('338.00')),
    'CNTM61864R30K': (Decimal('215.00'), Decimal('405.00')),
    'CNTM66574R5K': (Decimal('64.00'), Decimal('128.00')),
    'CNTM66574R10K': (Decimal('102.00'), Decimal('165.00')),
    'CNTM66574R15K': (Decimal('128.00'), Decimal('245.00')),
    'CNTM66574R20K': (Decimal('165.00'), Decimal('323.00')),
    'CNTM66574R25K': (Decimal('196.00'), Decimal('422.00')),
    'CNTM66574R30K': (Decimal('230.00'), Decimal('506.00')),
    'CNTM67584R5K': (Decimal('64.00'), Decimal('160.00')),
    'CNTM67584R10K': (Decimal('102.00'), Decimal('184.00')),
    'CNTM67584R15K': (Decimal('128.00'), Decimal('273.00')),
    'CNTM67584R20K': (Decimal('165.00'), Decimal('360.00')),
    'CNTM67584R25K': (Decimal('196.00'), Decimal('447.00')),
    'CNTM67584R30K': (Decimal('230.00'), Decimal('536.00')),
    # CLIENTELE MEMBER + 9
    'CNTM91864R5K': (Decimal('95.00'), Decimal('143.00')),
    'CNTM91864R10K': (Decimal('140.00'), Decimal('177.00')),
    'CNTM91864R15K': (Decimal('180.00'), Decimal('260.00')),
    'CNTM91864R20K': (Decimal('241.00'), Decimal('341.00')),
    'CNTM91864R25K': (Decimal('308.00'), Decimal('413.00')),
    'CNTM91864R30K': (Decimal('318.00'), Decimal('495.00')),
    'CNTM96574R5K': (Decimal('108.00'), Decimal('180.00')),
    'CNTM96574R10K': (Decimal('153.00'), Decimal('205.00')),
    'CNTM96574R15K': (Decimal('193.00'), Decimal('305.00')),
    'CNTM96574R20K': (Decimal('239.00'), Decimal('402.00')),
    'CNTM96574R25K': (Decimal('325.00'), Decimal('499.00')),
    'CNTM96574R30K': (Decimal('354.00'), Decimal('599.00')),
    'CNTM97584R5K': (Decimal('108.00'), Decimal('192.00')),
    'CNTM97584R10K': (Decimal('153.00'), Decimal('229.00')),
    'CNTM97584R15K': (Decimal('193.00'), Decimal('341.00')),
    'CNTM97584R20K': (Decimal('239.00'), Decimal('449.00')),
    'CNTM97584R25K': (Decimal('325.00'), Decimal('558.00')),
    'CNTM97584R30K': (Decimal('354.00'), Decimal('670.00')),
    # CLIENTELE MEMBER + 13
    'CNTM131864R5K': (Decimal('125.00'), Decimal('188.00')),
    'CNTM131864R10K': (Decimal('167.00'), Decimal('251.00')),
    'CNTM131864R15K': (Decimal('200.00'), Decimal('300.00')),
    'CNTM131864R20K': (Decimal('275.00'), Decimal('413.00')),
    'CNTM131864R25K': (Decimal('360.00'), Decimal('540.00')),
    'CNTM131864R30K': (Decimal('423.00'), Decimal('635.00')),
    'CNTM136574R5K': (Decimal('126.00'), Decimal('210.00')),
    'CNTM136574R10K': (Decimal('174.00'), Decimal('278.00')),
    'CNTM136574R15K': (Decimal('243.00'), Decimal('389.00')),
    'CNTM136574R20K': (Decimal('296.00'), Decimal('474.00')),
    'CNTM136574R25K': (Decimal('364.00'), Decimal('582.00')),
    'CNTM136574R30K': (Decimal('446.00'), Decimal('714.00')),
    'CNTM137584R5K': (Decimal('126.00'), Decimal('258.00')),
    'CNTM137584R10K': (Decimal('174.00'), Decimal('296.00')),
    'CNTM137584R15K': (Decimal('243.00'), Decimal('413.00')),
    'CNTM137584R20K': (Decimal('296.00'), Decimal('503.00')),
    'CNTM137584R25K': (Decimal('364.00'), Decimal('619.00')),
    'CNTM137584R30K': (Decimal('446.00'), Decimal('758.00')),
    # CLIENTELE MEMBER + 15
    'CNTM151864R5K': (Decimal('160.00'), Decimal('240.00')),
    'CNTM151864R10K': (Decimal('238.00'), Decimal('357.00')),
    'CNTM151864R15K': (Decimal('289.00'), Decimal('434.00')),
    'CNTM151864R20K': (Decimal('414.00'), Decimal('621.00')),
    'CNTM151864R25K': (Decimal('509.00'), Decimal('764.00')),
    'CNTM151864R30K': (Decimal('608.00'), Decimal('912.00')),
    'CNTM156574R5K': (Decimal('186.00'), Decimal('279.00')),
    'CNTM156574R10K': (Decimal('300.00'), Decimal('450.00')),
    'CNTM156574R15K': (Decimal('386.00'), Decimal('579.00')),
    'CNTM156574R20K': (Decimal('446.00'), Decimal('669.00')),
    'CNTM156574R25K': (Decimal('541.00'), Decimal('812.00')),
    'CNTM156574R30K': (Decimal('640.00'), Decimal('960.00')),
    'CNTM157584R5K': (Decimal('220.00'), Decimal('330.00')),
    'CNTM157584R10K': (Decimal('436.00'), Decimal('654.00')),
    'CNTM157584R15K': (Decimal('472.00'), Decimal('708.00')),
    'CNTM157584R20K': (Decimal('522.00'), Decimal('783.00')),
    'CNTM157584R25K': (Decimal('620.00'), Decimal('930.00')),
    'CNTM157584R30K': (Decimal('721.00'), Decimal('1082.00')),
}


class Command(BaseCommand):
    help = (
        'Update Underwriter Premium and Wholesale Rate on LGGS CLIENTELE master templates '
        'and sync those cost rates to derived LGGS scheme plans without altering scheme retail prices.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--branch',
            default='LGGS',
            help='Target branch name (default: LGGS).',
        )
        parser.add_argument(
            '--master-only',
            action='store_true',
            help='Only update master templates; do not sync cost rates to derived scheme plans.',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Persist updates to the database (default is dry-run with rollback).',
        )

    def handle(self, *args, **options):
        branch_name = (options['branch'] or 'LGGS').strip()
        master_only = bool(options['master_only'])
        apply = bool(options['apply'])

        branch = Branch.objects.filter(name__iexact=branch_name).first()
        if not branch:
            branch = Branch.objects.filter(code__iexact=branch_name).first()
        if not branch:
            raise CommandError(f'Branch "{branch_name}" not found.')

        mode = 'APPLY' if apply else 'DRY-RUN'
        self.stdout.write(self.style.NOTICE(
            f'=== LGGS CLIENTELE Rate Update ({mode}) | Branch: {branch.name} (id={branch.pk}) ==='
        ))

        def _execute():
            masters = list(
                Plan.objects.filter(
                    is_master_template=True,
                    underwriter__iexact='CLIENTELE',
                )
                .filter(Q(master_branch=branch) | Q(scheme__branch=branch))
                .order_by('template_code', 'id')
            )
            masters_by_code = {(p.template_code or '').strip().upper(): p for p in masters}

            master_updated = 0
            master_unchanged = 0
            missing_codes = []
            wholesale_diffs = []

            for code, (new_uw, new_ws) in LGGS_CLIENTELE_RATES.items():
                mp = masters_by_code.get(code)
                if not mp:
                    missing_codes.append(code)
                    continue

                old_uw = Decimal(mp.main_uw_premium or 0).quantize(Decimal('0.01'))
                old_ws = Decimal(mp.wholesale_rate or 0).quantize(Decimal('0.01'))
                old_prem = Decimal(mp.premium or 0).quantize(Decimal('0.01'))

                changed = (old_uw != new_uw) or (old_ws != new_ws)
                if not changed:
                    master_unchanged += 1
                    continue

                if old_ws != new_ws:
                    wholesale_diffs.append(f'  {code}: UW {old_uw}->{new_uw} | Wholesale {old_ws}->{new_ws}')

                mp.main_uw_premium = new_uw
                mp.wholesale_rate = new_ws
                if old_prem == old_ws or old_prem == Decimal('0.00'):
                    mp.premium = new_ws
                    mp.main_premium = new_ws
                mp.save(update_fields=['main_uw_premium', 'wholesale_rate', 'premium', 'main_premium'])
                master_updated += 1

            self.stdout.write(
                f'Master templates: checked={len(LGGS_CLIENTELE_RATES)}, '
                f'updated={master_updated}, unchanged={master_unchanged}, missing={len(missing_codes)}'
            )
            if wholesale_diffs:
                self.stdout.write(f'Wholesale rate changes ({len(wholesale_diffs)}):')
                for line in wholesale_diffs:
                    self.stdout.write(line)
            if missing_codes:
                self.stderr.write(f'Missing master codes ({len(missing_codes)}): {missing_codes[:10]}')

            if not master_only:
                scheme_plans = list(
                    Plan.objects.select_related('scheme')
                    .filter(
                        is_master_template=False,
                        master_plan__isnull=False,
                        scheme__branch=branch,
                        underwriter__iexact='CLIENTELE',
                    )
                    .exclude(template_code='')
                )
                scheme_updated = 0
                scheme_unchanged = 0
                for sp in scheme_plans:
                    code = (sp.template_code or '').strip().upper()
                    rates = LGGS_CLIENTELE_RATES.get(code)
                    if not rates:
                        continue
                    new_uw, new_ws = rates
                    old_uw = Decimal(sp.main_uw_premium or 0).quantize(Decimal('0.01'))
                    old_ws = Decimal(sp.wholesale_rate or 0).quantize(Decimal('0.01'))
                    if old_uw == new_uw and old_ws == new_ws:
                        scheme_unchanged += 1
                        continue
                    # Preserve scheme client-facing retail price (`premium` / `main_premium`)!
                    sp.main_uw_premium = new_uw
                    sp.wholesale_rate = new_ws
                    sp.save(update_fields=['main_uw_premium', 'wholesale_rate'])
                    scheme_updated += 1

                self.stdout.write(
                    f'Derived {branch.name} scheme plans (retail prices preserved): '
                    f'updated={scheme_updated}, unchanged={scheme_unchanged}'
                )

        if apply:
            with transaction.atomic():
                _execute()
            self.stdout.write(self.style.SUCCESS(
                '\nAPPLIED: LGGS CLIENTELE Underwriter & Wholesale rates updated.'
            ))
        else:
            with transaction.atomic():
                _execute()
                transaction.set_rollback(True)
            self.stdout.write(self.style.WARNING(
                '\nDRY-RUN COMPLETE (all changes rolled back). Re-run with --apply to persist.'
            ))
