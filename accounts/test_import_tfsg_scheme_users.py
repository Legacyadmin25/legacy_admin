import csv
import tempfile
from io import StringIO
from pathlib import Path

from django.contrib.auth import authenticate, get_user_model
from django.core.management import call_command
from django.test import TestCase

from branches.models import Bank, Branch
from schemes.models import Scheme
from settings_app.models import Agent, UserProfile


class ImportTfsgSchemeUsersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bank = Bank.objects.create(name='FNB', branch_code='250655')
        cls.tfsg = Branch.objects.create(
            name='TFSG',
            bank=cls.bank,
            code='TFSG',
            phone='0110000000',
            physical_address='1 Main St',
        )
        cls.lggs = Branch.objects.create(
            name='LGGS',
            bank=cls.bank,
            code='LGGS',
            phone='0110000001',
            physical_address='2 Main St',
        )
        tfsg_names = [
            'Guardian Wealth Hub',
            'Ecclesa Funeral Services',
            'Dandelion',
            'Kananelo Funeral Home',
            'Tumi Funeral House',
            'CJ Rhoda Funeral Services',
            'Umdeni',
            'Saralee',
            'Kwamohale Funeral Undertakers',
            'Bolokang Bahlakoana Funeral Home',
            'Kametse Funerals',
            'Lesiding Granite & tombstone',
            'Dignify Funeral Solutions',
            'Kimane Holdings',
            'Maxxi',
            'Infinite Growth',
            'Buhlebenkosi',
            'GFS Funeral Solutions',
            'Rabboni',
            'Sammys Funerals',
        ]
        cls.schemes = {}
        for idx, name in enumerate(tfsg_names, start=1):
            cls.schemes[name] = Scheme.objects.create(
                branch=cls.tfsg,
                name=name,
                registration_no=f'REG-{idx}',
                fsp_number='0',
                email=f's{idx}@example.com',
                phone='0110000000',
                debit_order_no=f'DO-{idx}',
                account_no=f'1000{idx}',
            )
        # Non-TFSG scheme matching screenshot name — must NOT be matched!
        cls.lggs_scheme = Scheme.objects.create(
            branch=cls.lggs,
            name='Legacy Light Funeral Home',
            registration_no='REG-LGGS',
            fsp_number='0',
            email='ll@example.com',
            phone='0110000000',
            debit_order_no='DO-LGGS',
            account_no='200001',
        )

    def test_dry_run_rolls_back_and_hides_passwords(self):
        User = get_user_model()
        out = StringIO()
        call_command('import_tfsg_scheme_users', stdout=out)
        text = out.getvalue()
        self.assertEqual(User.objects.count(), 0)
        self.assertIn('DRY-RUN COMPLETE', text)
        self.assertIn('<GENERATED ON --apply>', text)
        self.assertIn('Created=22, ExistingUpdated=0', text)
        # Legacy Light exists only on LGGS -> must be skipped
        self.assertIn('LEGACY LIGHT FUNERAL HOME', text)
        self.assertIn('Ambiguous=0', text)

    def test_apply_creates_users_csv_auth_and_is_idempotent(self):
        User = get_user_model()
        # Pre-create an extra scheme on an existing user to verify idempotency never strips it
        extra_scheme = Scheme.objects.create(
            branch=self.tfsg,
            name='Extra Unrelated Scheme',
            registration_no='REG-EXTRA',
            fsp_number='0',
            email='extra@example.com',
            phone='0110000000',
            debit_order_no='DO-EXTRA',
            account_no='300001',
        )
        existing = User.objects.create_user(
            username='sarahendriks65@gmail.com',
            email='sarahendriks65@gmail.com',
            password='KeepMyPassword1!',
            branch=self.tfsg,
        )
        existing.assigned_schemes.add(extra_scheme)

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / 'tfsg_users.csv'
            out1 = StringIO()
            call_command(
                'import_tfsg_scheme_users',
                apply=True,
                output_csv=str(csv_path),
                stdout=out1,
            )
            self.assertIn('Created=21, ExistingUpdated=1', out1.getvalue())
            self.assertTrue(csv_path.exists())

            with csv_path.open('r', encoding='utf-8') as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 22)

            created_passwords = [
                r['temporary_password'] for r in rows if r['status'] == 'CREATED'
            ]
            self.assertEqual(len(created_passwords), 21)
            # Every new user gets a unique strong password
            self.assertEqual(len(set(created_passwords)), 21)
            for pw in created_passwords:
                self.assertEqual(len(pw), 12)

            # Authenticate one newly created Scheme Manager using email
            chulu_row = next(r for r in rows if r['email'] == 'chulumanco@guardian.co.za')
            authed = authenticate(
                username=chulu_row['email'],
                password=chulu_row['temporary_password'],
            )
            self.assertIsNotNone(authed)
            self.assertEqual(authed.branch, self.tfsg)
            self.assertEqual(
                list(authed.assigned_schemes.values_list('name', flat=True)),
                ['Guardian Wealth Hub'],
            )
            self.assertTrue(authed.groups.filter(name='Scheme Manager').exists())
            self.assertTrue(UserProfile.objects.filter(user=authed).exists())

            # Both Tumi Funeral House users created
            tumi_emails = {
                'infonathanservices103@gmail.com',
                'sondanieenterprise@gmail.com',
            }
            for em in tumi_emails:
                u = User.objects.get(email=em)
                self.assertIn(self.schemes['Tumi Funeral House'], list(u.assigned_schemes.all()))

            # Mamotse Keepile created as Agent with Agent profile
            mamotse = User.objects.get(email='mamotsekeepile@gmail.com')
            self.assertTrue(mamotse.groups.filter(name='Agent').exists())
            agent = Agent.objects.get(user=mamotse)
            self.assertEqual(agent.scheme, self.schemes['Kananelo Funeral Home'])
            self.assertEqual(agent.contact_number, '0610073034')

            # LGGS scheme user NOT created
            self.assertFalse(User.objects.filter(email='info@legacylightfuneralhome.co.za').exists())
            # Skipped OBRIAN not created
            self.assertFalse(User.objects.filter(email='apexmemorialsolutions@gmail.com').exists())

            # Existing user kept original password and extra scheme
            existing.refresh_from_db()
            self.assertTrue(existing.check_password('KeepMyPassword1!'))
            assigned_names = set(existing.assigned_schemes.values_list('name', flat=True))
            self.assertEqual(assigned_names, {'Extra Unrelated Scheme', 'Saralee'})

            # Idempotent re-run: Created=0, no password change, no duplicate Agent/UserProfile
            sample_row = next(r for r in rows if r['email'] == 'kagisomarumo251@gmail.com')
            out2 = StringIO()
            call_command('import_tfsg_scheme_users', apply=True, stdout=out2)
            self.assertIn('Created=0, ExistingUpdated=22', out2.getvalue())
            kagiso = User.objects.get(email='kagisomarumo251@gmail.com')
            self.assertTrue(kagiso.check_password(sample_row['temporary_password']))
            self.assertEqual(Agent.objects.filter(user=mamotse).count(), 1)
            self.assertEqual(UserProfile.objects.filter(user=authed).count(), 1)
            self.assertEqual(User.objects.count(), 22)
