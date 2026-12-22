"""Lightweight PWA manifest and network-first service worker views for Legacy Core."""

import json

from django.conf import settings
from django.http import HttpResponse
from django.templatetags.static import static


def manifest_json(request):
    brand_name = getattr(settings, 'BRAND_NAME', 'Legacy Core') or 'Legacy Core'
    payload = {
        'name': brand_name,
        'short_name': brand_name,
        'description': f'{brand_name} — Insurance & Funeral Scheme Administration',
        'start_url': '/',
        'scope': '/',
        'display': 'standalone',
        'orientation': 'portrait-primary',
        'background_color': '#0F172A',
        'theme_color': '#0A2540',
        'icons': [
            {
                'src': static('images/pwa-icon-192.png'),
                'sizes': '192x192',
                'type': 'image/png',
                'purpose': 'any maskable',
            },
            {
                'src': static('images/pwa-icon-512.png'),
                'sizes': '512x512',
                'type': 'image/png',
                'purpose': 'any maskable',
            },
            {
                'src': static('images/legacy-core-mark.svg'),
                'sizes': 'any',
                'type': 'image/svg+xml',
                'purpose': 'any',
            },
        ],
    }
    resp = HttpResponse(
        json.dumps(payload, indent=2),
        content_type='application/manifest+json; charset=utf-8',
    )
    resp['Cache-Control'] = 'public, max-age=3600'
    return resp


def service_worker_js(request):
    """
    Minimal network-only service worker for PWA installability.
    Never caches authenticated pages or PII (POPIA-safe, always live data).
    """
    js = (
        "self.addEventListener('install', () => self.skipWaiting());\n"
        "self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));\n"
        "self.addEventListener('fetch', () => {});\n"
    )
    resp = HttpResponse(js, content_type='application/javascript; charset=utf-8')
    resp['Service-Worker-Allowed'] = '/'
    resp['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp
