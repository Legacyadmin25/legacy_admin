from django.conf import settings
from django.contrib import admin
from django.utils.html import format_html

from .models import WhatsAppMessageLog, WhatsAppOptInLog


class _WhatsAppFeatureGateAdminMixin:
    def has_module_permission(self, request):
        if not getattr(settings, 'META_WA_ENABLED', False):
            return False
        return super().has_module_permission(request)


@admin.register(WhatsAppOptInLog)
class WhatsAppOptInLogAdmin(_WhatsAppFeatureGateAdminMixin, admin.ModelAdmin):
    list_display = (
        'phone_e164',
        'member',
        'scheme_name',
        'source',
        'otp_verified',
        'opted_out',
        'opted_in_at',
        'opted_out_at',
        'updated_at',
    )
    list_filter = ('opted_out', 'otp_verified', 'source', 'scheme')
    search_fields = ('phone_e164', 'scheme_name', 'member__first_name', 'member__last_name', 'member__id_number')
    readonly_fields = ('created_at', 'updated_at')
    raw_id_fields = ('member', 'scheme')
    date_hierarchy = 'opted_in_at'


@admin.register(WhatsAppMessageLog)
class WhatsAppMessageLogAdmin(_WhatsAppFeatureGateAdminMixin, admin.ModelAdmin):
    list_display = (
        'created_at',
        'template_name',
        'category',
        'client_phone',
        'branch',
        'scheme_name',
        'policy',
        'status_badge',
        'billing_cycle',
        'wamid_short',
        'error_code',
    )
    list_filter = ('status', 'category', 'template_name', 'billing_cycle', 'branch', 'scheme')
    search_fields = ('wamid', 'client_phone', 'scheme_name', 'policy__policy_number', 'error_code', 'error_message')
    readonly_fields = ('created_at', 'updated_at', 'payload_json')
    raw_id_fields = ('policy', 'branch', 'scheme')
    date_hierarchy = 'created_at'

    @admin.display(description='Status', ordering='status')
    def status_badge(self, obj):
        colors = {
            'queued': '#64748b',
            'sent': '#2563eb',
            'delivered': '#059669',
            'read': '#0d9488',
            'failed': '#dc2626',
            'skipped_opt_out': '#d97706',
        }
        color = colors.get(obj.status, '#475569')
        return format_html(
            '<span style="display:inline-block;padding:2px 8px;border-radius:999px;font-weight:600;'
            'font-size:11px;color:#fff;background:{};">{}</span>',
            color,
            obj.get_status_display(),
        )

    @admin.display(description='WAMID')
    def wamid_short(self, obj):
        if not obj.wamid:
            return '-'
        return f'{obj.wamid[:22]}...' if len(obj.wamid) > 25 else obj.wamid
