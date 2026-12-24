from django.contrib import admin
from django.urls import path, include, re_path
from django.contrib.auth import views as auth_views
from django.conf import settings
from django.conf.urls.static import static
from django.views.generic import RedirectView, TemplateView
from dashboard.views import index as dashboard_home
from members.views_short_links import diy_join_redirect
from .health import health_check, readiness_probe, liveness_probe
from .metrics import metrics_view
from .pwa import manifest_json, service_worker_js
from .security import protected_media_serve

urlpatterns = [
    # PWA Manifest & Service Worker (root scope for mobile Home Screen install)
    path('manifest.json', manifest_json, name='pwa_manifest'),
    path('sw.js', service_worker_js, name='pwa_service_worker'),

    # Public Legal Pages (Privacy Policy, Terms of Service, Data Deletion — required by Meta & POPIA)
    path('privacy/', TemplateView.as_view(template_name='legal/privacy_policy.html'), name='privacy_policy'),
    path('terms/', TemplateView.as_view(template_name='legal/terms_of_service.html'), name='terms_of_service'),
    path('data-deletion/', TemplateView.as_view(template_name='legal/data_deletion.html'), name='data_deletion'),

    # Health checks and monitoring
    path('health/', health_check, name='health_check'),
    path('health/readiness/', readiness_probe, name='readiness_probe'),
    path('health/liveness/', liveness_probe, name='liveness_probe'),
    path('metrics/', metrics_view, name='metrics'),
    
    # Admin - Application Management MUST come before Django admin's catch-all 'admin/' route
    path('admin/applications/', include(('members.urls_admin', 'app_admin'), namespace='app_admin')),

    # Admin
    path('admin/', admin.site.urls),

    # Root → dashboard (Ensure the home URL is linked to the index view)
    path('', dashboard_home, name='index'),
    
    # Authentication - Using custom accounts app
    path('accounts/', include('accounts.urls', namespace='accounts')),
    # Django built-in auth URLs (login, logout, password_change, etc.)
    path('accounts/', include('django.contrib.auth.urls')),

    # Dashboard
    path('dashboard/', include(('dashboard.urls', 'dashboard'), namespace='dashboard')),

    # Branded Agent DIY Join Links (e.g. https://legacyadmin.co.za/join/<agent_code>/)
    path('join/<slug:agent_ref>/', diy_join_redirect, name='diy_join'),

    # Public Enrollment (No auth required)
    path('apply/', include(('members.urls_public_enrollment', 'public_enrollment'), namespace='public_enrollment')),

    # Meta WhatsApp Cloud API Webhook (CSRF-exempt, HMAC-SHA256 verified)
    path('webhooks/whatsapp/', include(('whatsapp_gateway.urls', 'whatsapp_gateway'), namespace='whatsapp_gateway')),

    # Other apps
    path('settings/', include(('settings_app.urls', 'settings'), namespace='settings')),
    path('members/communications/', include(('members.communications.urls', 'communications'), namespace='communications')),
    path('members/', include(('members.urls', 'members'), namespace='members')),
    path('branches/', include(('branches.urls', 'branches'), namespace='branches')),
    path('schemes/', include(('schemes.urls', 'schemes'), namespace='schemes')),
    path('payments/', include(('payments.urls', 'payments'), namespace='payments')),
    path('supplements/', include(('supplements.urls', 'supplements'), namespace='supplements')),
    path('sms-templates/', include(('sms_templates.urls', 'sms_templates'), namespace='sms_templates')),
    path('claims/', include(('claims.urls', 'claims'), namespace='claims')),
    path('import_data/', include(('import_data.urls', 'import_data'), namespace='import_data')),
    path('import-data/<path:subpath>', RedirectView.as_view(url='/import_data/%(subpath)s', query_string=True)),
    path('import-data/', RedirectView.as_view(url='/import_data/', query_string=True)),
    path('reports/', include(('reports.urls', 'reports'), namespace='reports')),
]

if settings.FEATURE_FLAGS.get('SCHEME_SELF_ONBOARDING', False):
    urlpatterns += [
        path('scheme-onboarding/', include(('schemes.onboarding.urls', 'scheme_onboarding'), namespace='scheme_onboarding')),
    ]

# Serve uploaded media files. Shared hosting does not provide a separate media
# alias, so Django needs to expose MEDIA_URL in production as well.
urlpatterns += [
    re_path(r'^media/(?P<path>.*)$', protected_media_serve),
]
