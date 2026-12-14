import gzip
import hashlib
import io
import os
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings


class RunBackupCommandTests(TestCase):
    def test_sqlite_and_media_backup_creates_valid_archives_checksums_and_prunes_old(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / 'source.sqlite3'
            media_dir = root / 'media'
            backup_dir = root / 'backups'
            media_dir.mkdir()
            backup_dir.mkdir()

            # Seed an actual SQLite database file + sample media file
            conn = sqlite3.connect(str(db_path))
            conn.execute('CREATE TABLE sample (id INTEGER PRIMARY KEY, label TEXT)')
            conn.execute("INSERT INTO sample (label) VALUES ('client-policy-row')")
            conn.commit()
            conn.close()

            (media_dir / 'policies').mkdir()
            (media_dir / 'policies' / 'cert.pdf').write_bytes(b'%PDF-1.4 test content')

            # Create expired files (> 30 days) and recent file (< 30 days)
            old_db = backup_dir / 'db_2025-01-01_020000.sql.gz'
            old_sha = backup_dir / 'db_2025-01-01_020000.sql.gz.sha256'
            recent_keep = backup_dir / 'db_recent_keep.sql.gz'
            old_db.write_bytes(b'old-gz')
            old_sha.write_text('old-sha', encoding='utf-8')
            recent_keep.write_bytes(b'keep-gz')

            old_time = time.time() - (45 * 86400)
            os.utime(old_db, (old_time, old_time))
            os.utime(old_sha, (old_time, old_time))

            out = io.StringIO()
            with override_settings(
                DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(db_path)}},
                MEDIA_ROOT=str(media_dir),
            ):
                call_command(
                    'run_backup',
                    backup_dir=str(backup_dir),
                    keep_days=30,
                    notify_email='alerts@legacyadmin.co.za',
                    always_notify=True,
                    stdout=out,
                )

            output = out.getvalue()
            self.assertIn('2 old file(s) pruned', output)
            self.assertFalse(old_db.exists())
            self.assertFalse(old_sha.exists())
            self.assertTrue(recent_keep.exists())

            db_backups = [p for p in backup_dir.glob('db_*.sqlite3.gz') if p != recent_keep]
            media_backups = list(backup_dir.glob('media_*.tar.gz'))
            self.assertEqual(len(db_backups), 1)
            self.assertEqual(len(media_backups), 1)

            # Verify SQLite gzip + SHA-256 sidecar
            db_gz = db_backups[0]
            db_sha_file = Path(f'{db_gz}.sha256')
            self.assertTrue(db_sha_file.exists())
            expected_db_sha = hashlib.sha256(db_gz.read_bytes()).hexdigest()
            self.assertTrue(db_sha_file.read_text(encoding='utf-8').startswith(expected_db_sha))

            restored_db = root / 'restored.sqlite3'
            with gzip.open(db_gz, 'rb') as f_in:
                restored_db.write_bytes(f_in.read())
            rconn = sqlite3.connect(str(restored_db))
            rows = rconn.execute('SELECT label FROM sample').fetchall()
            rconn.close()
            self.assertEqual(rows, [('client-policy-row',)])

            # Verify Media tar.gz + SHA-256 sidecar
            media_tgz = media_backups[0]
            media_sha_file = Path(f'{media_tgz}.sha256')
            self.assertTrue(media_sha_file.exists())
            with tarfile.open(media_tgz, 'r:gz') as tar:
                names = tar.getnames()
            self.assertTrue(any(n.endswith('policies/cert.pdf') for n in names))

            # Verify success summary email
            self.assertEqual(len(mail.outbox), 1)
            self.assertIn('Backup Succeeded', mail.outbox[0].subject)
            self.assertEqual(mail.outbox[0].to, ['alerts@legacyadmin.co.za'])

    def test_mysql_backup_uses_env_password_single_transaction_and_alerts_on_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            backup_dir = root / 'backups'
            fake_mysql = {
                'ENGINE': 'django.db.backends.mysql',
                'NAME': 'legacybi_prod',
                'USER': 'legacybi_user',
                'PASSWORD': 'SuperSecretPassword!',
                'HOST': 'localhost',
                'PORT': '3306',
            }

            # 1. Successful mysqldump stream
            proc_ok = MagicMock()
            proc_ok.stdout = io.BytesIO(b'-- MySQL dump\nCREATE TABLE test (id INT);\n')
            proc_ok.communicate.return_value = (b'', b'')
            proc_ok.returncode = 0

            with override_settings(DATABASES={'default': fake_mysql}, MEDIA_ROOT=str(root / 'missing_media')):
                with patch('settings_app.management.commands.run_backup._find_mysqldump', return_value='/usr/bin/mysqldump'):
                    with patch('settings_app.management.commands.run_backup.subprocess.Popen', return_value=proc_ok) as mock_popen:
                        call_command('run_backup', backup_dir=str(backup_dir), skip_media=True, stdout=io.StringIO())

            called_cmd = mock_popen.call_args.args[0]
            called_env = mock_popen.call_args.kwargs['env']
            self.assertIn('--single-transaction', called_cmd)
            self.assertIn('--quick', called_cmd)
            self.assertIn('--no-tablespaces', called_cmd)
            self.assertNotIn('SuperSecretPassword!', ' '.join(called_cmd))
            self.assertEqual(called_env.get('MYSQL_PWD'), 'SuperSecretPassword!')

            sql_gz_files = list(backup_dir.glob('db_*.sql.gz'))
            self.assertEqual(len(sql_gz_files), 1)
            with gzip.open(sql_gz_files[0], 'rb') as gz_in:
                self.assertIn(b'CREATE TABLE test', gz_in.read())

            # 2. Failed mysqldump cleans up partial file and sends failure alert email
            mail.outbox.clear()
            proc_fail = MagicMock()
            proc_fail.stdout = io.BytesIO(b'')
            proc_fail.communicate.return_value = (b'', b'Access denied for user')
            proc_fail.returncode = 2

            with override_settings(DATABASES={'default': fake_mysql}):
                with patch('settings_app.management.commands.run_backup._find_mysqldump', return_value='/usr/bin/mysqldump'):
                    with patch('settings_app.management.commands.run_backup.subprocess.Popen', return_value=proc_fail):
                        with self.assertRaises(CommandError):
                            call_command(
                                'run_backup',
                                backup_dir=str(backup_dir),
                                skip_media=True,
                                notify_email='alerts@legacyadmin.co.za',
                                stdout=io.StringIO(),
                            )

            # Only the 1 successful archive from step 1 should remain (no broken .tmp or overwritten file)
            self.assertEqual(len(list(backup_dir.glob('db_*.sql.gz'))), 1)
            self.assertEqual(len(list(backup_dir.glob('*.tmp'))), 0)
            self.assertEqual(len(mail.outbox), 1)
            self.assertIn('Backup FAILED', mail.outbox[0].subject)
            self.assertIn('Access denied for user', mail.outbox[0].body)
