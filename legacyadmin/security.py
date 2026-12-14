"""
Security hardening utilities, protected media serving, rate limiting,
login brute-force protection, and security response headers.
"""

import hashlib
import ipaddress
import logging
import posixpath
import time

from django.conf import settings
from django.core.cache import cache
from django.http import Http404, HttpResponse
from django.views.static import serve

from config.permissions import user_has_role

logger = logging.getLogger(__name__)

PUBLIC_MEDIA_PREFIXES = ('logos/', 'underwriter_logos/', 'plan_terms/')
ALLOWED_MEDIA_ROLES = (
    'Administrator',
    'Branch Owner',
    'Scheme Manager',
    'Internal Admin',
    'Finance Officer',
    'Claims Officer',
    'Compliance Auditor',
)

NOINDEX_PATH_PREFIXES = (
    '/admin/',
    '/accounts/',
    '/members/',
    '/payments/',
    '/claims/',
    '/reports/',
    '/import_data/',
    '/settings/',
    '/branches/',
    '/schemes/',
    '/dashboard/',
)


def get_client_ip(request):
    """Extract normalized client IP from X-Forwarded-For or REMOTE_ADDR."""
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
    if xff:
        first = xff.split(',')[0].strip()
        if first:
            return first
    return (request.META.get('REMOTE_ADDR') or '').strip() or '127.0.0.1'


def _valid_ip_or_none(ip_str):
    try:
        ipaddress.ip_address((ip_str or '').strip())
        return (ip_str or '').strip()
    except ValueError:
        return None


def _rate_key(scope, identifier):
    digest = hashlib.sha256(f'{scope}:{identifier}'.encode('utf-8')).hexdigest()[:32]
    return f'rl:{scope}:{digest}'


def check_rate_limit(scope, identifier, limit, window_seconds):
    """
    Fixed-window cache-backed rate limiter.
    Returns (allowed: bool, remaining: int, retry_after: int).
    """
    if not limit or limit <= 0:
        return True, 0, 0

    key = _rate_key(scope, identifier)
    now = time.time()
    entry = cache.get(key)

    if not isinstance(entry, dict) or now >= entry.get('reset_at', 0):
        reset_at = now + window_seconds
        cache.set(key, {'count': 1, 'reset_at': reset_at}, timeout=window_seconds)
        return True, max(0, limit - 1), window_seconds

    count = int(entry.get('count', 0)) + 1
    reset_at = float(entry.get('reset_at', now + window_seconds))
    ttl = max(1, int(reset_at - now))
    cache.set(key, {'count': count, 'reset_at': reset_at}, timeout=ttl)

    allowed = count <= limit
    remaining = max(0, limit - count)
    return allowed, remaining, ttl


def is_honeypot_tripped(request, field_name='website_url'):
    """Return True if an automated bot filled the hidden honeypot field."""
    return bool((request.POST.get(field_name) or '').strip())


def protected_media_serve(request, path):
    """
    Serve public branding assets directly while blocking unauthenticated or
    unauthorized access to private client/document folders under MEDIA_ROOT.
    """
    raw = str(path or '').replace('\\', '/').lstrip('/')
    raw_parts = [part for part in raw.split('/') if part]
    if not raw_parts or '..' in raw_parts:
        raise Http404('Media file not found.')

    normalized = posixpath.normpath('/'.join(raw_parts))
    if normalized in ('', '.') or normalized.startswith('../') or '/..' in normalized:
        raise Http404('Media file not found.')

    if not normalized.startswith(PUBLIC_MEDIA_PREFIXES):
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            raise Http404('Media file not found.')
        is_allowed = (
            user.is_superuser
            or user.is_staff
            or user_has_role(user, *ALLOWED_MEDIA_ROLES)
        )
        if not is_allowed:
            raise Http404('Media file not found.')

    return serve(request, normalized, document_root=settings.MEDIA_ROOT)


class SecurityHeadersMiddleware:
    """Attach Permissions-Policy and noindex headers on internal app paths."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault('Permissions-Policy', 'geolocation=(), microphone=(), camera=()')
        if request.path.startswith(NOINDEX_PATH_PREFIXES):
            response.setdefault('X-Robots-Tag', 'noindex, nofollow')
        return response


class LoginBruteForceMiddleware:
    """
    Rate-limit repeated failed POST logins on /accounts/login/ and /admin/login/
    and record AuditLog security alerts when lockouts trigger.
    """

    LOGIN_PATHS = ('/accounts/login/', '/admin/login/')

    def __init__(self, get_response):
        self.get_response = get_response

    def _increment_counter(self, key, window_seconds):
        now = time.time()
        entry = cache.get(key)
        if not isinstance(entry, dict) or now >= entry.get('reset_at', 0):
            reset_at = now + window_seconds
            cache.set(key, {'count': 1, 'reset_at': reset_at}, timeout=window_seconds)
            return 1, window_seconds
        count = int(entry.get('count', 0)) + 1
        reset_at = float(entry.get('reset_at', now + window_seconds))
        ttl = max(1, int(reset_at - now))
        cache.set(key, {'count': count, 'reset_at': reset_at}, timeout=ttl)
        return count, ttl

    def _get_active_count(self, key):
        now = time.time()
        entry = cache.get(key)
        if not isinstance(entry, dict) or now >= entry.get('reset_at', 0):
            return 0, 0
        return int(entry.get('count', 0)), max(1, int(entry['reset_at'] - now))

    def __call__(self, request):
        if request.method != 'POST' or request.path not in self.LOGIN_PATHS:
            return self.get_response(request)

        ip = get_client_ip(request)
        username = (request.POST.get('username') or request.POST.get('login') or '').strip().lower()
        max_attempts = int(getattr(settings, 'LOGIN_MAX_ATTEMPTS', 5))
        ip_max_attempts = int(getattr(settings, 'LOGIN_IP_MAX_ATTEMPTS', 15))
        window_seconds = int(getattr(settings, 'LOGIN_LOCKOUT_SECONDS', 900))

        user_key = _rate_key('login_user', f'{ip}:{username}')
        ip_key = _rate_key('login_ip', ip)

        user_count, user_ttl = self._get_active_count(user_key) if username else (0, 0)
        ip_count, ip_ttl = self._get_active_count(ip_key)

        if (username and user_count >= max_attempts) or ip_count >= ip_max_attempts:
            retry_after = max(user_ttl, ip_ttl, 60)
            resp = HttpResponse(
                '<html><body style="font-family:sans-serif;padding:2rem;">'
                '<h2>Too Many Failed Login Attempts</h2>'
                '<p>Too many failed login attempts. Please wait before trying again.</p>'
                '</body></html>',
                status=429,
                content_type='text/html; charset=utf-8',
            )
            resp['Retry-After'] = str(retry_after)
            return resp

        response = self.get_response(request)

        if getattr(request, 'user', None) and request.user.is_authenticated:
            if username:
                cache.delete(user_key)
        elif response.status_code == 200:
            new_user_count = 0
            if username:
                new_user_count, _ = self._increment_counter(user_key, window_seconds)
            new_ip_count, _ = self._increment_counter(ip_key, window_seconds)

            if new_user_count == max_attempts or new_ip_count == ip_max_attempts:
                logger.warning(
                    'Login lockout triggered for username=%s ip=%s path=%s',
                    username or '<empty>',
                    ip,
                    request.path,
                )
                try:
                    from audit.models import AuditLog

                    AuditLog.objects.create(
                        username=(username or '')[:150],
                        action='security_alert',
                        ip_address=_valid_ip_or_none(ip),
                        user_agent=(request.META.get('HTTP_USER_AGENT') or '')[:500],
                        object_repr=f'Login lockout: {username or ip}'[:255],
                        data={
                            'event': 'login_lockout',
                            'path': request.path,
                            'ip': ip,
                            'user_attempts': new_user_count,
                            'ip_attempts': new_ip_count,
                        },
                    )
                except Exception:
                    pass

        return response
