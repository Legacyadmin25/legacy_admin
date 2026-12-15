from django.contrib import admin
from .models import Scheme, SchemeSubBranch, Plan, RetailMarkupRequest

@admin.register(Scheme)
class SchemeAdmin(admin.ModelAdmin):
    list_display = ('name', 'owner_first_name', 'owner_last_name', 'fsp_number', 'email', 'phone', 'allow_direct_retail_pricing', 'active')
    list_filter = ('allow_direct_retail_pricing', 'active')
    search_fields = ('name', 'owner_first_name', 'owner_last_name', 'fsp_number', 'email')

@admin.register(SchemeSubBranch)
class SchemeSubBranchAdmin(admin.ModelAdmin):
    list_display = ('name', 'scheme', 'code', 'city', 'phone', 'is_active')
    list_filter = ('scheme', 'is_active')
    search_fields = ('name', 'code', 'city', 'scheme__name')

@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ('template_code', 'name', 'underwriter', 'catalog_scope', 'master_branch', 'scheme', 'premium', 'wholesale_rate', 'is_master_template', 'is_active')
    list_filter = ('is_master_template', 'catalog_scope', 'master_branch', 'underwriter', 'is_wholesale', 'is_active', 'scheme')
    search_fields = ('template_code', 'name', 'plan_type_group', 'description')

@admin.register(RetailMarkupRequest)
class RetailMarkupRequestAdmin(admin.ModelAdmin):
    list_display = (
        'plan', 'scheme', 'current_wholesale_rate', 'current_retail_rate',
        'requested_retail_rate', 'requested_markup', 'status', 'created_at',
    )
    list_filter = ('status', 'scheme')
    search_fields = ('plan__name', 'scheme__name', 'reason')
