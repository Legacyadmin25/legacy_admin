"""
Management command to create compressed, checksummed backups of the database
(MySQL/MariaDB via mysqldump or SQLite via sqlite3 online backup) and MEDIA_ROOT,
prune old backups beyond a retention window, and send optional email alerts.
"""

import gzip
import hashlib
import os
import shutil
import sqlite3
import subprocess
import tarfile
import time
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError


BACKUP_PATTERNS = (
    'db_*.sql.gz',
    'db_*.sqlite3.gz',
    'media_*.tar.gz',
    '*.sha256',
)


def _restrict_permissions(path_obj, mode):
    """Apply restrictive POSIX permissions when supported by the OS."""
    try:
        if os.name == 'posix':
            os.chmod(path_obj, mode)
    except OSError:
        pass


def _write_sha256_sidecar(target_path):
    """Compute SHA-256 of target_path and write `<target_path>.sha256`."""
    digest = hashlib.sha256()
    with open(target_path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(65536), b''):
            digest.update(chunk)
    hex_digest = digest.hexdigest()
    sidecar = Path(f'{target_path}.sha256')
    sidecar.write_text(f'{hex_digest}  {target_path.name}\n', encoding='utf-8')
    _restrict_permissions(sidecar, 0o600)
    return hex_digest


def _find_mysqldump():
    """Locate the mysqldump binary across PATH and standard cPanel/Linux locations."""
    found = shutil.which('mysqldump')
    if found:
        return found
    for candidate in ('/usr/bin/mysqldump', '/usr/local/bin/mysqldump'):
        if Path(candidate).exists():
            return candidate
    return None


def _backup_mysql(db_config, dest_gz_path):
    """Stream mysqldump output directly into a gzip file using MYSQL_PWD in env."""
    mysqldump_bin = _find_mysqldump()
    if not mysqldump_bin:
        raise CommandError('mysqldump binary not found in PATH or standard locations.')

    db_name = db_config.get('NAME') or ''
    db_user = db_config.get('USER') or ''
    db_password = db_config.get('PASSWORD') or ''
    db_host = db_config.get('HOST') or 'localhost'
    db_port = str(db_config.get('PORT') or '3306')

    if not db_name:
        raise CommandError('Database NAME is not configured.')

    cmd = [
        mysqldump_bin,
        '--single-transaction',
        '--quick',
        '--no-tablespaces',
        '-h', db_host,
        '-P', db_port,
        '-u', db_user,
        db_name,
    ]
    proc_env = os.environ.copy()
    if db_password:
        proc_env['MYSQL_PWD'] = str(db_password)

    tmp_gz_path = Path(f'{dest_gz_path}.tmp')
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=proc_env,
        )
        with gzip.open(tmp_gz_path, 'wb') as gz_out:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                gz_out.write(chunk)
        _, stderr_bytes = proc.communicate()
        if proc.returncode != 0:
            err_msg = (stderr_bytes or b'').decode('utf-8', errors='replace').strip()[:400]
            raise CommandError(f'mysqldump failed (exit {proc.returncode}): {err_msg}')
        if not tmp_gz_path.exists() or tmp_gz_path.stat().st_size == 0:
            raise CommandError('mysqldump produced an empty backup archive.')
        tmp_gz_path.replace(dest_gz_path)
    except CommandError:
        if tmp_gz_path.exists():
            tmp_gz_path.unlink()
        raise
    except Exception as exc:
        if tmp_gz_path.exists():
            tmp_gz_path.unlink()
        raise CommandError(f'MySQL backup failed: {exc}') from exc


def _backup_sqlite(db_config, dest_gz_path):
    """Create an atomic online SQLite copy via sqlite3.Connection.backup and gzip it."""
    db_name = str(db_config.get('NAME') or '')
    if not db_name or db_name == ':memory:':
        raise CommandError('Cannot back up an in-memory or unconfigured SQLite database.')

    src_path = Path(db_name)
    if not src_path.exists():
        raise CommandError(f'SQLite database file not found: {src_path}')

    temp_copy = dest_gz_path.with_suffix('')
    src_conn = sqlite3.connect(str(src_path))
    dst_conn = sqlite3.connect(str(temp_copy))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    try:
        with open(temp_copy, 'rb') as f_in, gzip.open(dest_gz_path, 'wb') as gz_out:
            shutil.copyfileobj(f_in, gz_out)
    finally:
        if temp_copy.exists():
            temp_copy.unlink()


def _backup_media(media_root, dest_tar_path):
    """Archive MEDIA_ROOT directory into a gzip-compressed tar archive."""
    media_path = Path(media_root)
    if not media_path.exists():
        return False
    with tarfile.open(dest_tar_path, 'w:gz') as tar:
        tar.add(media_path, arcname=media_path.name or 'media')
    return True


def _prune_old_backups(backup_dir, keep_days):
    """Delete backup artifacts and checksums older than keep_days."""
    if keep_days is None or keep_days <= 0:
        return 0
    cutoff = time.time() - (keep_days * 86400)
    removed = 0
    seen = set()
    for pattern in BACKUP_PATTERNS:
        for path_obj in backup_dir.glob(pattern):
            if path_obj in seen or not path_obj.is_file():
                continue
            seen.add(path_obj)
            if path_obj.stat().st_mtime < cutoff:
                path_obj.unlink()
                removed += 1
    return removed


class Command(BaseCommand):
    help = 'Creates a compressed backup of the database and media directory and rotates old archives.'

    def add_arguments(self, parser):
        default_dir = str(Path(settings.BASE_DIR).parent / 'backups')
        parser.add_argument(
            '--backup-dir',
            default=default_dir,
            help=f'Destination directory for backups (default: {default_dir})',
        )
        parser.add_argument(
            '--keep-days',
            type=int,
            default=30,
            help='Delete backup files older than this many days (default: 30).',
        )
        parser.add_argument(
            '--skip-media',
            action='store_true',
            help='Skip backing up MEDIA_ROOT.',
        )
        parser.add_argument(
            '--notify-email',
            default='',
            help='Email address to notify on failure (or also on success with --always-notify).',
        )
        parser.add_argument(
            '--always-notify',
            action='store_true',
            help='Send summary email to --notify-email even when the backup succeeds.',
        )

    def handle(self, *args, **options):
        backup_dir = Path(options['backup_dir']).resolve()
        keep_days = options['keep_days']
        skip_media = options['skip_media']
        notify_email = (options.get('notify_email') or '').strip()
        always_notify = options.get('always_notify', False)

        timestamp = datetime.now().strftime('%Y-%m-%d_%H%M%S')
        artifacts = []

        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            _restrict_permissions(backup_dir, 0o700)

            db_config = settings.DATABASES['default']
            engine = db_config.get('ENGINE', '')

            if 'mysql' in engine:
                db_archive = backup_dir / f'db_{timestamp}.sql.gz'
                _backup_mysql(db_config, db_archive)
            elif 'sqlite3' in engine:
                db_archive = backup_dir / f'db_{timestamp}.sqlite3.gz'
                _backup_sqlite(db_config, db_archive)
            else:
                raise CommandError(f'Unsupported database engine for backup: {engine}')

            _restrict_permissions(db_archive, 0o600)
            db_sha = _write_sha256_sidecar(db_archive)
            artifacts.append((db_archive, db_sha))
            self.stdout.write(
                f'Database backup saved: {db_archive.name} ({db_archive.stat().st_size} bytes, sha256={db_sha[:12]}...)'
            )

            if not skip_media and getattr(settings, 'MEDIA_ROOT', None):
                media_archive = backup_dir / f'media_{timestamp}.tar.gz'
                created_media = _backup_media(settings.MEDIA_ROOT, media_archive)
                if created_media:
                    _restrict_permissions(media_archive, 0o600)
                    media_sha = _write_sha256_sidecar(media_archive)
                    artifacts.append((media_archive, media_sha))
                    self.stdout.write(
                        f'Media backup saved: {media_archive.name} ({media_archive.stat().st_size} bytes, sha256={media_sha[:12]}...)'
                    )
                else:
                    self.stdout.write('Media directory not found; skipped media backup.')

            pruned = _prune_old_backups(backup_dir, keep_days)
            self.stdout.write(
                self.style.SUCCESS(
                    f'Backup completed in {backup_dir} ({len(artifacts)} archive(s), {pruned} old file(s) pruned).'
                )
            )

            if notify_email and always_notify:
                lines = [
                    f'Legacy Admin backup succeeded at {timestamp}.',
                    f'Backup directory: {backup_dir}',
                    f'Pruned files (>{keep_days}d): {pruned}',
                    '',
                    'Artifacts:',
                ]
                for path_obj, sha_hex in artifacts:
                    lines.append(f'- {path_obj.name} ({path_obj.stat().st_size} bytes) sha256:{sha_hex}')
                send_mail(
                    subject=f'[Legacy Admin] Backup Succeeded ({timestamp})',
                    message='\n'.join(lines),
                    from_email=None,
                    recipient_list=[notify_email],
                    fail_silently=True,
                )

        except Exception as exc:
            if notify_email:
                send_mail(
                    subject=f'[Legacy Admin] Backup FAILED ({timestamp})',
                    message=f'Backup failed in {backup_dir}.\n\nError: {exc}',
                    from_email=None,
                    recipient_list=[notify_email],
                    fail_silently=True,
                )
            if isinstance(exc, CommandError):
                raise
            raise CommandError(str(exc)) from exc
